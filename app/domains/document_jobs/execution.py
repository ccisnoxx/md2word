from __future__ import annotations

# app/domains/document_jobs/execution.py: 提供 document_jobs Worker 投递端口和幂等执行骨架。

import logging
import json
import os
import tempfile
from threading import Lock
import zipfile
from datetime import timedelta
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Protocol
from uuid import uuid4

from app.core.config import Settings
from app.domains.document_jobs import _failure_policy as failure_policy
from app.domains.document_jobs.event_telemetry import JobEventFailureTracker
from app.domains.document_jobs.execution_support import (
    DocumentJobLifecycle,
    build_document_job_task_id,
    build_translation_batch_task_id,
    document_ir_layout_metadata,
    enqueue_with_task_id,
    require_uploaded_file,
)
from app.domains.document_jobs.preview import DocumentJobPreviewService
from app.domains.document_jobs.mineru_execution import MinerUExecution
from app.domains.document_jobs.render_execution import WordRenderExecution
from app.domains.document_jobs.stage_lease import StageLeaseGuard, has_active_stage_lease, to_utc
from app.domains.files.result_registration import supports_keyword_argument
from app.domains.document_jobs.table_value_column_sources import (
    ensure_table_value_mineru_result_current,
    export_table_value_mineru_result_to_path,
    table_value_page_lineage,
)
from app.domains.document_jobs.translation_execution import (
    DocumentTranslationBatchTaskQueueProtocol,
    TranslationBatchExecution,
)
from app.domains.jobs.resource_snapshots import JobResourceSnapshotService
from app.domains.document_jobs.models import DocumentJobRecord
from app.services.document_ir.models import DocumentIR
from app.services.document_ir.artifact_validator import MinerUArtifactValidationError
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.table_reference_assets import (
    RASTER_EXTENSIONS, TABLE_REFERENCE_ROLE, decode_table_references,
)
from app.services.document_ir.table_placeholder import TablePlaceholderError, decode_placeholders
from app.services.document_ir.table_value_column_review import TableValueColumnReviewError
from app.domains.files import FileUploadService
from app.domains.files.models import DocumentFileRecord
from app.domains.files.repository import DocumentFileRepositoryProtocol
from app.domains.mineru.config import EffectiveMinerUConfig
from app.domains.resources.models import utc_now
from app.domains.document_jobs.repository import (
    DocumentJobCallbackMessageStoreProtocol,
    DocumentJobEventRepositoryProtocol,
    DocumentJobRepositoryProtocol,
    DocumentJobTranslationBatchRepositoryProtocol,
)
from app.services.document_ir import MinerUToDocumentIRService
from app.services.renderer import DocumentIRWordRenderer
from app.services.renderer.layout_plan import is_single_column_strategy, normalize_layout_strategy
from app.domains.translation.audit import TranslationAuditService
from app.domains.translation.modes import is_translation_document_job_mode
from app.domains.translation.document_ir_translator import DocumentIRTranslationService


_VALUE_COLUMN_OBSERVATION_SECONDS = 60.0


class DocumentJobTaskQueueProtocol(Protocol):
    """document_jobs 后台任务投递端口；业务幂等性由 job_id 执行骨架保证。"""

    def enqueue(
        self,
        job_id: str,
        *,
        trace_id: str | None,
        run_inline: bool = True,
        task_id: str | None = None,
    ) -> str | None:
        """投递一个按 job_id 执行的后台任务，返回底层队列任务 ID。"""


class DocumentJobExecutionService:
    """按 job_id 幂等推进 document_jobs 的 P0 Worker 骨架。

    任务从 queued/pending 恢复后，会按顺序执行 MinerU raw result 保存、DocumentIR
    转换、图片资产保存、IR JSON 保存、Word 渲染和结果文件登记。
    """

    def __init__(
        self,
        settings: Settings,
        job_repository: DocumentJobRepositoryProtocol,
        event_repository: DocumentJobEventRepositoryProtocol,
        callback_message_store: DocumentJobCallbackMessageStoreProtocol,
        translation_batch_repository: DocumentJobTranslationBatchRepositoryProtocol,
        file_repository: DocumentFileRepositoryProtocol,
        file_service: FileUploadService,
        document_ir_service: MinerUToDocumentIRService,
        template_read_service: Any,
        word_renderer: DocumentIRWordRenderer,
        mineru_config_resolver: Callable[[], EffectiveMinerUConfig],
        document_ir_translation_service: DocumentIRTranslationService | None = None,
        term_version_service: Any | None = None,
        translation_audit_service: TranslationAuditService | None = None,
        job_resource_snapshot_service: JobResourceSnapshotService | None = None,
        translation_batch_task_queue: DocumentTranslationBatchTaskQueueProtocol | None = None,
        mineru_client_factory: Callable[[], Any] | None = None,
        word_preview_service: DocumentJobPreviewService | None = None,
        event_failure_tracker: JobEventFailureTracker | None = None,
    ) -> None:
        resolved_event_failure_tracker = event_failure_tracker or JobEventFailureTracker()
        word_preview_service = word_preview_service or DocumentJobPreviewService(
            settings,
            job_repository,
            event_repository,
            file_repository,
            file_service,
            event_failure_tracker=resolved_event_failure_tracker,
        )
        self.settings = settings
        self.job_repository = job_repository
        self.event_repository = event_repository
        self.file_repository = file_repository
        self.file_service = file_service
        self.document_ir_service = document_ir_service
        self.job_resource_snapshot_service = job_resource_snapshot_service
        self.logger = logging.getLogger("business")
        self.lifecycle = DocumentJobLifecycle(
            settings,
            job_repository,
            event_repository,
            self.logger,
            event_failure_tracker=resolved_event_failure_tracker,
        )
        # 协作者与宿主共享同一批依赖对象；状态推进与事件记录统一经 self.lifecycle。
        # 未传入 MinerU 客户端工厂时由协作者取默认构造。
        self.mineru = MinerUExecution(
            settings=settings,
            job_repository=job_repository,
            file_repository=file_repository,
            file_service=file_service,
            lifecycle=self.lifecycle,
            callback_message_store=callback_message_store,
            mineru_config_resolver=mineru_config_resolver,
            mineru_client_factory=mineru_client_factory,
        )
        self.rendering = WordRenderExecution(
            settings=settings,
            job_repository=job_repository,
            file_repository=file_repository,
            file_service=file_service,
            document_ir_service=document_ir_service,
            job_resource_snapshot_service=job_resource_snapshot_service,
            lifecycle=self.lifecycle,
            template_read_service=template_read_service,
            word_renderer=word_renderer,
            word_preview_service=word_preview_service,
        )
        self.translation_batches = TranslationBatchExecution(
            settings=settings,
            job_repository=job_repository,
            file_repository=file_repository,
            file_service=file_service,
            job_resource_snapshot_service=job_resource_snapshot_service,
            lifecycle=self.lifecycle,
            # 延迟到调用时再查找 execute_job，保证对宿主方法的替换（如测试 patch）作用到翻译收口后的续跑。
            resume_job=lambda job_id, *, trace_id: self.execute_job(job_id, trace_id=trace_id),
            translation_batch_repository=translation_batch_repository,
            document_ir_translation_service=document_ir_translation_service,
            translation_audit_service=translation_audit_service,
            term_version_service=term_version_service,
            translation_batch_task_queue=translation_batch_task_queue,
        )

    def execute_job(self, job_id: str, *, trace_id: str | None = None) -> DocumentJobRecord | None:
        """执行一个 document_job；重复投递时不会重复推进已完成的骨架阶段。"""

        job = self.job_repository.get_document_job(job_id)
        if job is None:
            return None
        latest = job
        try:
            job = self.mineru.process_replayable_callback_messages(job, trace_id=trace_id)
            latest = job
            if job.status in {"succeeded", "failed", "canceled"}:
                return job
            timed_out = self.lifecycle.mark_timed_out_if_needed(job, trace_id=trace_id)
            if timed_out is not None:
                return timed_out
            if job.status == "running" and job.stage == "parsing" and has_active_stage_lease(job):
                # 回调消费因活跃阶段租约让出，立即返回快照，避免跌落触发多余 MinerU 轮询。
                return job
            if job.status == "running" and job.stage not in {
                "parsing", "parsed", "ir_converting", "translating", "translation_validating",
                "rendering", "quality_checking", "uploading",
            }:
                return job
            if job.status == "pending":
                job = self._mark_queued_from_worker(job, trace_id=trace_id)
                latest = job
            if job.status == "queued":
                job = self._mark_parsing_started(job, trace_id=trace_id)
                latest = job

            latest = self.job_repository.get_document_job(job_id)
            if latest is None:
                return None
            if latest.status == "running" and latest.stage == "parsing":
                latest = self.mineru.run_parse(latest, trace_id=trace_id)
            if latest.status == "running" and latest.stage == "parsed":
                latest = self._mark_ir_converting_started(latest, trace_id=trace_id)
            if latest.status == "running" and latest.stage == "ir_converting":
                latest = self._convert_and_save_document_ir(latest, trace_id=trace_id)
            elif latest.status == "running" and latest.stage == "translating":
                latest = self.translation_batches.start_generation(latest, trace_id=trace_id)
            elif latest.status == "running" and latest.stage == "translation_validating":
                latest = self.translation_batches.finalize_generation(
                    latest.id, generation=latest.retry_count, trace_id=trace_id,
                )
            if latest.status == "running" and latest.stage in {"rendering", "quality_checking", "uploading"}:
                return self.rendering.render_and_save_word(latest, trace_id=trace_id)
            return latest
        except Exception as exc:
            # latest 是本次阶段调用实际接收的快照，不能拿事后读到的新代归属旧错误。
            return self.lifecycle.fail_stage_attempt(latest, exc, trace_id=trace_id)

    def mark_job_timed_out(
        self,
        job_id: str,
        *,
        trace_id: str | None = None,
        expected_retry_count: int | None = None,
        require_expired_timeout: bool = False,
    ) -> DocumentJobRecord | None:
        """供 Worker 超时保护调用，保证 Celery 超时时 MySQL/file 状态也落到 failed。"""

        job = self.job_repository.get_document_job(job_id)
        if job is None or job.status in {"succeeded", "failed", "canceled"}:
            return job
        if expected_retry_count is not None and job.retry_count != expected_retry_count:
            return job
        if require_expired_timeout and (
            job.timeout_at is None or to_utc(job.timeout_at) > to_utc(utc_now())
        ):
            return job
        return self.lifecycle.mark_timed_out(job, trace_id=trace_id)

    def _mark_queued_from_worker(self, job: DocumentJobRecord, *, trace_id: str | None) -> DocumentJobRecord:
        now = utc_now()
        queued = self.job_repository.update_document_job_if_current(
            job.id,
            allowed_statuses={"pending"},
            allowed_stages={"uploaded"},
            expected_retry_count=job.retry_count,
            pending_events=lambda updated_job: (
                self.lifecycle.build_event(
                    updated_job,
                    event_type="stage_started",
                    stage="uploaded",
                    message="Worker 收到未标记 queued 的任务，已按 job_id 补记队列状态。",
                    payload={"worker_backend": self.settings.document_jobs_worker_backend},
                    trace_id=trace_id,
                ),
            ),
            status="queued",
            stage="uploaded",
            progress=max(job.progress, 5),
            updated_at=now,
        )
        if queued is None:
            return self.job_repository.get_document_job(job.id) or job
        return queued

    def _mark_parsing_started(self, job: DocumentJobRecord, *, trace_id: str | None) -> DocumentJobRecord:
        now = utc_now()
        started_at = job.started_at or now
        running = self.job_repository.update_document_job_if_current(
            job.id,
            allowed_statuses={"queued"},
            allowed_stages={"uploaded"},
            expected_retry_count=job.retry_count,
            pending_events=lambda updated_job: (
                self.lifecycle.build_event(
                    updated_job,
                    event_type="stage_started",
                    stage="parsing",
                    message="Worker 已开始执行解析阶段骨架。",
                    payload={"worker_backend": self.settings.document_jobs_worker_backend},
                    trace_id=trace_id,
                ),
            ),
            status="running",
            stage="parsing",
            progress=max(job.progress, 10),
            started_at=started_at,
            timeout_at=job.timeout_at or started_at + timedelta(seconds=self.settings.p0_document_job_timeout_seconds),
            error_code=None,
            error_message=None,
            failed_stage=None,
            updated_at=now,
        )
        if running is None:
            return self.job_repository.get_document_job(job.id) or job
        return running

    def _mark_ir_converting_started(
        self,
        job: DocumentJobRecord,
        *,
        trace_id: str | None,
    ) -> DocumentJobRecord:
        now = utc_now()
        # 同包新代直接进入 parsed，此处补齐原解析入口原本会建立的时限。
        timing = {}
        if job.timeout_at is None:
            started_at = job.started_at or now
            timing = {"started_at": started_at, "timeout_at": started_at + timedelta(
                seconds=self.settings.p0_document_job_timeout_seconds,
            )}
        converting = self.job_repository.update_document_job_if_current(
            job.id,
            allowed_statuses={"running"},
            allowed_stages={"parsed"},
            expected_retry_count=job.retry_count,
            pending_events=lambda updated_job: (
                self.lifecycle.build_event(
                    updated_job,
                    event_type="stage_started",
                    stage="ir_converting",
                    message="DocumentIR 转换已开始。",
                    payload={"mineru_raw_result_file_id": updated_job.mineru_raw_result_file_id},
                    trace_id=trace_id,
                ),
            ),
            status="running",
            stage="ir_converting",
            progress=max(job.progress, 40),
            updated_at=now,
            **timing,
        )
        if converting is None:
            return self.job_repository.get_document_job(job.id) or job
        return converting

    def _convert_and_save_document_ir(self, job: DocumentJobRecord, *, trace_id: str | None) -> DocumentJobRecord:
        if job.document_ir_file_id:
            rendering = self.job_repository.update_document_job_if_current(
                job.id,
                allowed_statuses={"running"},
                allowed_stages={"ir_converting"},
                expected_retry_count=job.retry_count,
                status="running",
                stage="rendering",
                progress=max(job.progress, 60),
                updated_at=utc_now(),
            )
            return rendering or self.job_repository.get_document_job(job.id) or job
        if is_translation_document_job_mode(job.mode) and job.source_document_ir_file_id:
            return self.translation_batches.start_generation(job, trace_id=trace_id)

        translation_handoff: tuple[DocumentJobRecord, DocumentIR] | None = None
        with StageLeaseGuard(
            self.job_repository,
            job,
            allowed_stages={"ir_converting"},
            subphase="ir_converting",
            ttl_seconds=self.settings.document_job_stage_lease_seconds,
            renew_interval_seconds=self.settings.document_job_stage_lease_renew_interval_seconds,
            trace_id=trace_id,
        ) as guard:
            if not guard.acquired:
                return guard.job
            job = guard.job
            if job.document_ir_file_id:
                rendering = self.job_repository.update_document_job_if_current(
                    job.id,
                    allowed_statuses={"running"},
                    allowed_stages={"ir_converting"},
                    expected_retry_count=job.retry_count,
                    expected_stage_lease_token=guard.lease_token,
                    status="running",
                    stage="rendering",
                    progress=max(job.progress, 60),
                    updated_at=utc_now(),
                )
                if rendering is not None:
                    guard.mark_released()
                    return rendering
                return self.job_repository.get_document_job(job.id) or job
            if is_translation_document_job_mode(job.mode) and job.source_document_ir_file_id:
                # 先主动停心跳并释放 ir_converting 租约，再启动翻译批次，避免持锁同步重入或绕过外层错误处理。
                guard.close()
                latest_job = self.job_repository.get_document_job(job.id) or job
                return self.translation_batches.start_generation(latest_job, trace_id=trace_id)

            def _latest_job_after_abort() -> DocumentJobRecord:
                """租约失守或停机主动让出时安全回读最新任务，避免 DB 断连二次异常误入 fail_stage_attempt。"""

                try:
                    return self.job_repository.get_document_job(job.id) or job
                except Exception:
                    return job

            try:
                direct = not is_translation_document_job_mode(job.mode)
                replay = (self.job_repository.get_document_job_table_value_column_replay(job.id, job.retry_count)
                          if direct and job.retry_count else None)
                bind_values = direct and (
                    replay is not None or self.settings.allows_table_value_pdf_binding(job.tenant_id, job.company_id)
                )
                raw_file = self._get_mineru_raw_result_file(job)

                def load_source():
                    if bind_values:
                        source = self.rendering.placeholders.load_source(job, strict_identity=True)
                    else:
                        source = self.rendering.placeholders.load_source(job)
                    if replay is not None and (source.file_id, source.checksum_sha256) != (
                        replay.source_file_id, replay.source_file_sha256,
                    ):
                        raise TableValueColumnReviewError("source_binding")
                    return source

                with tempfile.TemporaryDirectory(prefix="document_job_ir_") as temp_dir:
                    raw_zip_path = Path(temp_dir) / "mineru_raw_result.zip"
                    validation_input = {
                        "mineru_raw_result_file_id": raw_file.id,
                        "mineru_raw_result_sha256": raw_file.checksum_sha256,
                        "retry_count": job.retry_count,
                    }
                    try:
                        if bind_values:
                            source_pair_eligible = export_table_value_mineru_result_to_path(
                                job, raw_file, target_path=raw_zip_path, job_repository=self.job_repository,
                                file_repository=self.file_repository, file_service=self.file_service,
                            )
                            if replay is not None and (
                                not source_pair_eligible or (raw_file.id, raw_file.checksum_sha256) != (
                                    replay.raw_file_id, replay.raw_sha256,
                                )
                            ):
                                raise TableValueColumnReviewError("source_binding")
                            frozen_equivalence = replay.page_equivalence if replay is not None else None
                            page_lineage = (table_value_page_lineage(
                                job, raw_file, frozen=frozen_equivalence.lineage if frozen_equivalence is not None else None,
                            ) if source_pair_eligible else None)
                            if frozen_equivalence is not None and page_lineage is None:
                                raise TableValueColumnReviewError("source_binding")
                            budget = _VALUE_COLUMN_OBSERVATION_SECONDS
                            if job.timeout_at is not None:
                                # 保留本代剩余时限的一半供正式渲染及登记使用。
                                budget = min(budget, max(0, (job.timeout_at - utc_now()).total_seconds() / 2))
                            value_column_options = {
                                "auto_table_value_columns": True,
                                "table_value_column_reviews": replay.reviews if replay is not None else (),
                                "value_column_source_pair_eligible": source_pair_eligible,
                                "value_column_observation_deadline": monotonic() + budget,
                            }
                            if replay is not None and replay.value_column_replay_mode is not None:
                                value_column_options["legacy_value_column_replay"] = replay.value_column_replay_mode
                            if page_lineage is not None:
                                value_column_options.update(
                                    value_column_page_lineage=page_lineage,
                                    value_column_frozen_page_equivalence=frozen_equivalence,
                                )
                        else:
                            self.file_service.export_file_to_path(raw_file, raw_zip_path)
                            value_column_options = {}
                        if guard.should_abort():
                            return _latest_job_after_abort()
                        single_column = is_single_column_strategy(
                            normalize_layout_strategy(job.request_snapshot.get("layout_strategy"))
                        )
                        result = self.document_ir_service.convert_zip(
                            raw_zip_path,
                            job_id=job.id,
                            source_file_id=job.source_file_id,
                            document_language=job.document_language,
                            placeholder_source_loader=load_source,
                            translation_item_scope=None if direct else "annotations-v1",
                            reviewable_table_structure=(direct or single_column) and replay is None,
                            table_structure_source_loader=lambda: self.rendering.placeholders.load_source(job, strict_identity=True),
                            allow_missing_asset_notices=single_column and replay is None,
                            **value_column_options,
                        )
                        if result.document.metadata.table_structure_reviews and (
                            result.validation_report is None
                            or "sha256:" + result.validation_report.package_sha256 != raw_file.checksum_sha256
                            or raw_zip_path.stat().st_size != raw_file.size_bytes
                        ):
                            raise TablePlaceholderError("table_placeholder_integrity_failed")
                        if bind_values:
                            ensure_table_value_mineru_result_current(
                                job, raw_file, job_repository=self.job_repository, file_repository=self.file_repository,
                            )
                    except (MinerUArtifactValidationError, DocumentIntegrityError, TablePlaceholderError,
                            TableValueColumnReviewError) as error:
                        error.mineru_validation_input = validation_input
                        failed = self.lifecycle.fail_stage_attempt(
                            job,
                            error,
                            trace_id=trace_id,
                            expected_stage_lease_token=guard.lease_token,
                        )
                        if failed.status == "failed":
                            guard.mark_released()
                        return failed
                    result.document.metadata.mineru_validation_input = validation_input

                image_file_ids: list[str] = []
                for image_asset in result.image_assets:
                    if not guard.ensure_lease_active():
                        return _latest_job_after_abort()
                    image_file = self.file_service.register_generated_content(
                        tenant_id=job.tenant_id,
                        company_id=job.company_id,
                        job_id=job.id,
                        created_by=job.created_by,
                        file_type="image_asset",
                        filename=f"{image_asset.asset_id}_{image_asset.stored_name}",
                        mime_type=image_asset.mime_type,
                        content=image_asset.content,
                        metadata={
                            "source_file_id": job.source_file_id,
                            "mineru_raw_result_file_id": raw_file.id,
                            "source_path": image_asset.source_path,
                            "asset_id": image_asset.asset_id,
                            "block_id": image_asset.block_id,
                            "retry_count": job.retry_count,
                            **({"normalized_from_format": image_asset.normalized_from[0],
                                "normalized_from_sha256": image_asset.normalized_from[1]} if image_asset.normalized_from else {}),
                            **({"origin": "pdf_region_crop", "pdf_fallback": image_asset.pdf_fallback}
                               if image_asset.pdf_fallback else {}),
                            **({"origin": "pdf_page_raster", "page_raster": image_asset.page_raster}
                               if image_asset.page_raster else {}),
                        },
                    )
                    image_file_ids.append(image_file.id)
                    for ir_asset in result.document.assets:
                        if ir_asset.id == image_asset.asset_id:
                            ir_asset.file_id = image_file.id
                            ir_asset.object_key = image_file.object_key
                            ir_asset.mime_type = image_file.mime_type
                            ir_asset.checksum_sha256 = image_file.checksum_sha256
                            break
                if not guard.ensure_lease_active():
                    return _latest_job_after_abort()
                image_archive_file = self._register_image_assets_archive(
                    job,
                    raw_file=raw_file,
                    image_assets=result.image_assets,
                    image_file_ids=image_file_ids,
                )

                # QA 图只由 IR 引用，不能混入渲染图片列表、资源包或主记录 image_asset_file_ids。
                assets_by_id = {asset.id: asset for asset in result.document.assets}
                for reference in result.table_reference_assets:
                    if not guard.ensure_lease_active():
                        return _latest_job_after_abort()
                    reference_file = self.file_service.register_generated_content(
                        tenant_id=job.tenant_id, company_id=job.company_id, job_id=job.id, created_by=job.created_by,
                        file_type="image_asset",
                        filename=f"table_reference_{reference.asset_id.split(':')[-1]}.{RASTER_EXTENSIONS[reference.mime_type]}",
                        mime_type=reference.mime_type, content=reference.content,
                        object_version=f"g{job.retry_count}_{uuid4().hex}",
                        metadata={
                            "asset_role": TABLE_REFERENCE_ROLE, "asset_id": reference.asset_id,
                            "block_id": reference.block_id, "fragment_id": reference.fragment_id,
                            "logical_group_id": reference.logical_group_id, "source_file_id": job.source_file_id,
                            "mineru_raw_result_file_id": raw_file.id, "source_path": reference.source_path,
                            "retry_count": job.retry_count,
                        },
                    )
                    asset = assets_by_id[reference.asset_id]
                    asset.file_id, asset.object_key = reference_file.id, reference_file.object_key
                    asset.mime_type, asset.checksum_sha256 = reference_file.mime_type, reference_file.checksum_sha256

                for pending in result.table_placeholder_assets:
                    if not guard.ensure_lease_active():
                        return _latest_job_after_abort()
                    binding = next(item for item in result.document.metadata.table_placeholders if item.asset_ref == pending.asset_id)
                    file = self.file_service.register_generated_content(
                        tenant_id=job.tenant_id, company_id=job.company_id, job_id=job.id, created_by=job.created_by,
                        file_type="image_asset", filename="table_placeholder.png", mime_type=pending.mime_type,
                        content=pending.content, object_version=f"g{job.retry_count}_{uuid4().hex}",
                        metadata={"asset_role": "table_placeholder", "asset_id": pending.asset_id,
                                  "source_file_id": job.source_file_id, "source_pdf_sha256": binding.source_pdf_sha256,
                                  "fragment_id": binding.fragment_id, "retry_count": job.retry_count},
                    )
                    asset = next(asset for asset in result.document.assets if asset.id == pending.asset_id)
                    asset.file_id, asset.object_key = file.id, file.object_key
                document_ir = result.document
                decode_table_references(document_ir, require_bound=True)
                decode_placeholders(document_ir, require_bound=True)
                if not guard.ensure_lease_active():
                    return _latest_job_after_abort()
                if is_translation_document_job_mode(job.mode):
                    registered = self._register_source_ir_record(
                        job,
                        raw_file=raw_file,
                        document_ir=document_ir,
                        image_file_ids=image_file_ids,
                        image_archive_file=image_archive_file,
                        trace_id=trace_id,
                        expected_stage_lease_token=guard.lease_token,
                    )
                    if registered is None:
                        return self.job_repository.get_document_job(job.id) or job
                    guard.mark_released()
                    translation_handoff = (registered, document_ir)
                else:
                    translation_metadata: dict[str, Any] = {"applied": False}
                    ir_content = document_ir.model_dump_json(indent=2).encode("utf-8")
                    ir_layout_metadata = document_ir_layout_metadata(document_ir)
                    ir_file = self.file_service.register_generated_content(
                        tenant_id=job.tenant_id,
                        company_id=job.company_id,
                        job_id=job.id,
                        created_by=job.created_by,
                        file_type="document_ir",
                        filename="document_ir_v2.json",
                        object_version=(f"g{job.retry_count}_{uuid4().hex}" if document_ir.metadata.table_references_version else None),
                        mime_type="application/json",
                        content=ir_content,
                        metadata={
                            "source_file_id": job.source_file_id,
                            "mineru_raw_result_file_id": raw_file.id,
                            "image_asset_count": len(image_file_ids),
                            "image_assets_archive_file_id": image_archive_file.id if image_archive_file is not None else None,
                            "retry_count": job.retry_count,
                            "translation": translation_metadata,
                            **ir_layout_metadata,
                        },
                    )
                    def _build_direct_ir_events(updated_job: DocumentJobRecord):
                        events = []
                        if image_file_ids:
                            events.append(
                                self.lifecycle.build_event(
                                    updated_job,
                                    event_type="file_registered",
                                    stage="ir_converting",
                                    message="DocumentIR 图片资产已保存。",
                                    payload={
                                        "file_ids": image_file_ids,
                                        "file_type": "image_asset",
                                        "image_assets_archive_file_id": image_archive_file.id if image_archive_file is not None else None,
                                    },
                                    trace_id=trace_id,
                                )
                            )
                        if image_archive_file is not None:
                            events.append(
                                self.lifecycle.build_event(
                                    updated_job,
                                    event_type="file_registered",
                                    stage="ir_converting",
                                    message="DocumentIR 图片资源包已保存。",
                                    payload={
                                        "file_id": image_archive_file.id,
                                        "file_type": image_archive_file.file_type,
                                        "image_asset_count": len(image_file_ids),
                                    },
                                    trace_id=trace_id,
                                )
                            )
                        events.append(
                            self.lifecycle.build_event(
                                updated_job,
                                event_type="file_registered",
                                stage="ir_converting",
                                message="DocumentIR 已保存。",
                                payload={
                                    "file_id": ir_file.id,
                                    "file_type": ir_file.file_type,
                                    "object_key": ir_file.object_key,
                                    **ir_layout_metadata,
                                },
                                trace_id=trace_id,
                            )
                        )
                        events.append(
                            self.lifecycle.build_event(
                                updated_job,
                                event_type="stage_succeeded",
                                stage="ir_converting",
                                message="DocumentIR 转换已完成，等待 Word 渲染。",
                                payload={
                                    "document_ir_file_id": ir_file.id,
                                    "image_asset_file_ids": image_file_ids,
                                    "image_assets_archive_file_id": image_archive_file.id if image_archive_file is not None else None,
                                    **ir_layout_metadata,
                                },
                                trace_id=trace_id,
                            )
                        )
                        return tuple(events)

                    updated = self.job_repository.update_document_job_if_current(
                        job.id,
                        allowed_statuses={"running"},
                        allowed_stages={"ir_converting"},
                        expected_retry_count=job.retry_count,
                        expected_stage_lease_token=guard.lease_token,
                        pending_events=_build_direct_ir_events,
                        status="running",
                        stage="rendering",
                        progress=max(job.progress, 60),
                        document_ir_file_id=ir_file.id,
                        image_asset_file_ids=image_file_ids,
                        updated_at=utc_now(),
                    )
                    if updated is None:
                        return self.job_repository.get_document_job(job.id) or job
                    guard.mark_released()
                    self.logger.info(
                        "[trace_id=%s job_id=%s stage=ir_converting status=rendering] document_ir_file_id=%s image_assets=%s",
                        trace_id,
                        job.id,
                        ir_file.id,
                        len(image_file_ids),
                    )
                    return updated
            except Exception as exc:
                failed = self.lifecycle.fail_stage_attempt(
                    job,
                    exc,
                    trace_id=trace_id,
                    expected_stage_lease_token=guard.lease_token,
                )
                if failed.status == "failed":
                    guard.mark_released()
                return failed
        # 退出 ir_converting 租约并停掉心跳后再启动翻译批次，避免 eager/空计划同步重入 execute_job 时死锁或心跳空转。
        assert translation_handoff is not None
        registered_job, source_ir = translation_handoff
        return self.translation_batches.start_generation(registered_job, source_ir, trace_id=trace_id)

    def _register_source_ir_record(
        self,
        job: DocumentJobRecord,
        *,
        raw_file: DocumentFileRecord,
        document_ir: DocumentIR,
        image_file_ids: list[str],
        image_archive_file: DocumentFileRecord | None,
        trace_id: str | None,
        expected_stage_lease_token: str | None = None,
    ) -> DocumentJobRecord | None:
        """在持锁期间落盘翻译 source IR 并原子清空 ir_converting 租约。"""

        decode_table_references(document_ir, require_bound=True)
        source_ir_file = self.file_service.register_generated_content(
            tenant_id=job.tenant_id,
            company_id=job.company_id,
            job_id=job.id,
            created_by=job.created_by,
            file_type="document_ir",
            filename="document_ir_source_v2.json",
            object_version=(f"g{job.retry_count}_{uuid4().hex}" if document_ir.metadata.table_references_version else None),
            mime_type="application/json",
            content=document_ir.model_dump_json(indent=2).encode("utf-8"),
            metadata={
                "source_file_id": job.source_file_id,
                "mineru_raw_result_file_id": raw_file.id,
                "image_asset_count": len(image_file_ids),
                "image_assets_archive_file_id": image_archive_file.id if image_archive_file is not None else None,
                "retry_count": job.retry_count,
                "translation": {"applied": False, "role": "source"},
                **document_ir_layout_metadata(document_ir),
            },
        )
        source_ir_layout_metadata = document_ir_layout_metadata(document_ir)
        return self.job_repository.update_document_job_if_current(
            job.id,
            allowed_statuses={"running"},
            allowed_stages={"ir_converting"},
            expected_retry_count=job.retry_count,
            expected_stage_lease_token=expected_stage_lease_token,
            pending_events=lambda updated_job: self._build_source_ir_events(
                updated_job,
                source_ir_file=source_ir_file,
                image_file_ids=image_file_ids,
                image_archive_file=image_archive_file,
                source_ir_layout_metadata=source_ir_layout_metadata,
                trace_id=trace_id,
            ),
            status="running",
            stage="ir_converting",
            progress=max(job.progress, 45),
            source_document_ir_file_id=source_ir_file.id,
            image_asset_file_ids=image_file_ids,
            stage_lease=None,
            updated_at=utc_now(),
        )

    def _register_source_ir_and_enqueue_translation(
        self,
        job: DocumentJobRecord,
        *,
        raw_file: DocumentFileRecord,
        document_ir: DocumentIR,
        image_file_ids: list[str],
        image_archive_file: DocumentFileRecord | None,
        trace_id: str | None,
    ) -> DocumentJobRecord:
        """登记 source IR 后立即启动当前代翻译批次；_convert_and_save_document_ir 则在释锁后再调用 start_generation。"""

        updated = self._register_source_ir_record(
            job,
            raw_file=raw_file,
            document_ir=document_ir,
            image_file_ids=image_file_ids,
            image_archive_file=image_archive_file,
            trace_id=trace_id,
        )
        if updated is None:
            return self.job_repository.get_document_job(job.id) or job
        return self.translation_batches.start_generation(updated, document_ir, trace_id=trace_id)

    def _build_source_ir_events(
        self,
        job: DocumentJobRecord,
        *,
        source_ir_file: DocumentFileRecord,
        image_file_ids: list[str],
        image_archive_file: DocumentFileRecord | None,
        source_ir_layout_metadata: dict[str, Any],
        trace_id: str | None,
    ):
        events = []
        if image_file_ids:
            events.append(
                self.lifecycle.build_event(
                    job,
                    event_type="file_registered",
                    stage="ir_converting",
                    message="DocumentIR 图片资产已保存。",
                    payload={
                        "file_ids": image_file_ids,
                        "file_type": "image_asset",
                        "image_assets_archive_file_id": image_archive_file.id if image_archive_file is not None else None,
                    },
                    trace_id=trace_id,
                )
            )
        if image_archive_file is not None:
            events.append(
                self.lifecycle.build_event(
                    job,
                    event_type="file_registered",
                    stage="ir_converting",
                    message="DocumentIR 图片资源包已保存。",
                    payload={
                        "file_id": image_archive_file.id,
                        "file_type": image_archive_file.file_type,
                        "image_asset_count": len(image_file_ids),
                    },
                    trace_id=trace_id,
                )
            )
        events.append(
            self.lifecycle.build_event(
                job,
                event_type="file_registered",
                stage="ir_converting",
                message="DocumentIR source 已保存，等待翻译批次完成。",
                payload={
                    "file_id": source_ir_file.id,
                    "file_type": source_ir_file.file_type,
                    "object_key": source_ir_file.object_key,
                    **source_ir_layout_metadata,
                },
                trace_id=trace_id,
            )
        )
        return tuple(events)

    def _register_image_assets_archive(
        self,
        job: DocumentJobRecord,
        *,
        raw_file: DocumentFileRecord,
        image_assets: list[Any],
        image_file_ids: list[str],
    ) -> DocumentFileRecord | None:
        """将图片渲染资产打包为落盘临时 ZIP 并流式登记为可下载产物，避免内存整包放大。"""

        if not image_assets:
            return None
        manifest = {
            "schema_version": "document-image-assets-archive/v1",
            "job_id": job.id,
            "source_file_id": job.source_file_id,
            "mineru_raw_result_file_id": raw_file.id,
            "retry_count": job.retry_count,
            "assets": [
                {
                    "asset_id": image_asset.asset_id,
                    "block_id": image_asset.block_id,
                    "source_path": image_asset.source_path,
                    "file_id": image_file_id,
                    "mime_type": image_asset.mime_type,
                }
                for image_asset, image_file_id in zip(image_assets, image_file_ids, strict=True)
            ],
        }
        configured_tmp_dir = getattr(self.settings, "tmp_dir", None)
        temp_parent: Path | None = None
        if isinstance(configured_tmp_dir, (Path, str)):
            candidate_dir = Path(configured_tmp_dir)
            if candidate_dir.exists() and candidate_dir.is_dir():
                temp_parent = candidate_dir
        archive_metadata = {
            "source_file_id": job.source_file_id,
            "mineru_raw_result_file_id": raw_file.id,
            "image_asset_count": len(image_assets),
            "image_asset_file_ids": image_file_ids,
            "retry_count": job.retry_count,
        }
        with tempfile.TemporaryDirectory(
            prefix="md2word-img-archive-",
            dir=str(temp_parent) if temp_parent is not None else None,
        ) as temp_dir:
            archive_path = Path(temp_dir) / "image_assets.zip"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                for image_asset in image_assets:
                    archive.writestr(f"images/{image_asset.asset_id}_{image_asset.stored_name}", image_asset.content)
            if supports_keyword_argument(self.file_service.register_generated_content, "source_path"):
                return self.file_service.register_generated_content(
                    tenant_id=job.tenant_id,
                    company_id=job.company_id,
                    job_id=job.id,
                    created_by=job.created_by,
                    file_type="image_assets_archive",
                    filename="image_assets.zip",
                    mime_type="application/zip",
                    source_path=archive_path,
                    metadata=archive_metadata,
                )
            return self.file_service.register_generated_content(
                tenant_id=job.tenant_id,
                company_id=job.company_id,
                job_id=job.id,
                created_by=job.created_by,
                file_type="image_assets_archive",
                filename="image_assets.zip",
                mime_type="application/zip",
                content=archive_path.read_bytes(),
                metadata=archive_metadata,
            )

    def _get_mineru_raw_result_file(self, job: DocumentJobRecord) -> DocumentFileRecord:
        if job.mineru_raw_result_file_id:
            return require_uploaded_file(self.file_repository, job.mineru_raw_result_file_id)
        job_files_loader = getattr(self.file_repository, "list_document_files_for_job", None)
        if callable(job_files_loader):
            raw_files = job_files_loader(job.id, file_types=("mineru_raw_result",))
        else:
            raw_files = self.file_repository.list_document_files()
        candidates = [
            file
            for file in raw_files
            if file.job_id == job.id and file.file_type == "mineru_raw_result" and file.status == "uploaded"
        ]
        if not candidates:
            raise FileNotFoundError(f"任务缺少 MinerU 原始结果文件: {job.id}")
        return sorted(candidates, key=lambda item: (item.created_at, item.id))[-1]


class EagerDocumentJobTaskQueue:
    """测试/本地可用的同步队列 adapter，复用同一幂等执行骨架。"""

    def __init__(self, execution_service: DocumentJobExecutionService) -> None:
        self.execution_service = execution_service

    def enqueue(
        self,
        job_id: str,
        *,
        trace_id: str | None,
        run_inline: bool = True,
        task_id: str | None = None,
    ) -> str | None:
        if run_inline:
            self.execution_service.execute_job(job_id, trace_id=trace_id)
        return task_id or f"eager:{job_id}"

    def revoke(self, task_id: str) -> bool:
        """同步队列无待消费 Broker 排队任务，返回 False 表示无须撤回。"""
        return False


class EagerDocumentTranslationBatchTaskQueue:
    """测试/本地可用的同步 translation batch 队列 adapter。"""

    def __init__(self, execution_service: DocumentJobExecutionService) -> None:
        self.execution_service = execution_service

    def enqueue(
        self,
        batch_id: str,
        *,
        trace_id: str | None,
        run_inline: bool = True,
        task_id: str | None = None,
    ) -> str | None:
        if run_inline:
            self.execution_service.translation_batches.execute_translation_batch(batch_id, trace_id=trace_id)
        return task_id or f"eager-translation-batch:{batch_id}"

    def revoke(self, task_id: str) -> bool:
        """同步队列无待消费 Broker 排队批次，返回 False。"""
        return False


class _BaseCeleryTaskQueue:
    """线程安全且 fork 隔离的 Celery 客户端单例基类，避免每次投递/撤回泄漏新连接池。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._lock = Lock()
        self._celery_app: Any | None = None
        self._owner_pid: int | None = None

    def _get_celery_app(self) -> Any:
        try:
            from app.workers.celery_app import create_celery_app
        except ModuleNotFoundError as exc:
            raise RuntimeError("Celery 依赖未安装，请先安装 requirements.txt。") from exc

        current_pid = os.getpid()
        with self._lock:
            if self._celery_app is not None and self._owner_pid != current_pid:
                # fork 子进程不得误关父进程已继承的底层 socket，直接丢弃引用重建实例。
                self._celery_app = None
                self._owner_pid = None
            if self._celery_app is None:
                self._celery_app = create_celery_app(self.settings)
                self._owner_pid = current_pid
            return self._celery_app

    def close(self) -> None:
        """在运行时关闭阶段释放已缓存 Celery 实例的 Broker 连接池。"""

        current_pid = os.getpid()
        with self._lock:
            app_instance = self._celery_app
            owner_pid = self._owner_pid
            self._celery_app = None
            self._owner_pid = None
        if app_instance is None or owner_pid != current_pid:
            return
        close_fn = getattr(app_instance, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


class CeleryDocumentJobTaskQueue(_BaseCeleryTaskQueue):
    """生产 Celery 队列 adapter；实际任务函数在 app.workers.document_tasks。"""

    def enqueue(
        self,
        job_id: str,
        *,
        trace_id: str | None,
        run_inline: bool = True,
        task_id: str | None = None,
    ) -> str | None:
        try:
            from celery.exceptions import CeleryError
            from kombu.exceptions import KombuError, OperationalError
        except ModuleNotFoundError as exc:
            raise RuntimeError("Celery 依赖未安装，请先安装 requirements.txt。") from exc

        resolved_task_id = task_id or build_document_job_task_id(job_id)
        try:
            celery_app = self._get_celery_app()
            task = celery_app.send_task(
                "document_jobs.run",
                args=(job_id,),
                kwargs={"trace_id": trace_id},
                queue=self.settings.document_jobs_celery_queue,
                task_id=resolved_task_id,
            )
        except (CeleryError, KombuError, OperationalError) as exc:
            raise RuntimeError(f"Celery 任务投递失败: {exc}") from exc
        return task.id

    def revoke(self, task_id: str) -> bool:
        """软撤回尚未开始消费的 Celery 任务（terminate=False，避免粗暴杀掉进程内共享状态）。"""
        try:
            from celery.exceptions import CeleryError
            from kombu.exceptions import KombuError, OperationalError
            celery_app = self._get_celery_app()
            celery_app.control.revoke(task_id, terminate=False)
            return True
        except (ModuleNotFoundError, RuntimeError, CeleryError, KombuError, OperationalError):
            return False


class CeleryDocumentTranslationBatchTaskQueue(_BaseCeleryTaskQueue):
    """生产 translation batch Celery 队列 adapter；任务函数在 app.workers.document_tasks。"""

    def enqueue(
        self,
        batch_id: str,
        *,
        trace_id: str | None,
        run_inline: bool = True,
        task_id: str | None = None,
    ) -> str | None:
        try:
            from celery.exceptions import CeleryError
            from kombu.exceptions import KombuError, OperationalError
        except ModuleNotFoundError as exc:
            raise RuntimeError("Celery 依赖未安装，请先安装 requirements.txt。") from exc

        resolved_task_id = task_id or build_translation_batch_task_id(batch_id)
        try:
            celery_app = self._get_celery_app()
            task = celery_app.send_task(
                "document_jobs.translate_batch",
                args=(batch_id,),
                kwargs={"trace_id": trace_id},
                queue=self.settings.document_jobs_translation_batch_celery_queue,
                task_id=resolved_task_id,
            )
        except (CeleryError, KombuError, OperationalError) as exc:
            raise RuntimeError(f"Celery 任务投递失败: {exc}") from exc
        return task.id

    def revoke(self, task_id: str) -> bool:
        """软撤回尚未开始消费的翻译批次 Celery 任务（terminate=False）。"""
        try:
            from celery.exceptions import CeleryError
            from kombu.exceptions import KombuError, OperationalError
            celery_app = self._get_celery_app()
            celery_app.control.revoke(task_id, terminate=False)
            return True
        except (ModuleNotFoundError, RuntimeError, CeleryError, KombuError, OperationalError):
            return False
