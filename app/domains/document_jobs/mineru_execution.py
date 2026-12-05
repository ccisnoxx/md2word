"""MinerU 执行：解析提交与轮询、回调排队与重放、结果下载登记与客户端构造。"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import secrets
import socket
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from app.clients.mineru_client import MinerUClient, MinerUDownloadCanceledError, MinerUError
from app.core.config import Settings
from app.domains.document_jobs.callback_state import TERMINAL_CALLBACK_STATUSES
from app.domains.document_jobs.execution_support import DocumentJobLifecycle, require_uploaded_file
from app.domains.document_jobs.models import (
    DocumentJobCallbackMessage,
    DocumentJobMinerUUpload,
    DocumentJobRecord,
    DocumentJobStageLeaseSubphase,
)
from app.domains.document_jobs.repository import (
    DocumentJobCallbackMessageStoreProtocol,
    DocumentJobRepositoryProtocol,
)
from app.domains.document_jobs.stage_lease import StageLeaseGuard, has_active_stage_lease
from app.domains.document_jobs.table_value_column_sources import (
    MINERU_RESULT_IDENTITY_VERIFIED, MINERU_UPLOADED_SOURCE_SHA256,
)
from app.domains.files import FileUploadService
from app.domains.files.repository import DocumentFileRepositoryProtocol
from app.domains.mineru.config import EffectiveMinerUConfig
from app.domains.resources.models import utc_now
from app.domains.translation.modes import normalize_mineru_language, spec_for_document_job_mode


def _matches_mineru_result_identity(
    payload: Any, *, batch_id: str | None, data_id: str | None, full_zip_url: Any,
) -> bool:
    """仅认可服务端给出的同批唯一结果，兼容字段补值不能作为证明。"""
    if (not isinstance(payload, dict) or not batch_id or not data_id
            or not full_zip_url or payload.get("batch_id") != batch_id):
        return False
    items = payload.get("extract_result", [payload])
    if not isinstance(items, list):
        return False
    matched = [item for item in items if isinstance(item, dict) and str(item.get("data_id") or "") == data_id]
    return (len(matched) == 1 and matched[0].get("data_id") == data_id
            and matched[0].get("full_zip_url") == full_zip_url
            and str(matched[0].get("state") or "").lower() in {"done", "success", "succeeded"})


class MinerUExecution:
    """MinerU 执行：由 DocumentJobExecutionService 构造并持有，负责解析提交与轮询、回调排队与重放、结果下载登记。

    任务级状态推进与事件记录统一经注入的 DocumentJobLifecycle 完成；settings、job_repository 等共用依赖
    与宿主引用同一对象，在构造时显式注入。
    """

    def __init__(
        self,
        *,
        settings: Settings,
        job_repository: DocumentJobRepositoryProtocol,
        file_repository: DocumentFileRepositoryProtocol,
        file_service: FileUploadService,
        lifecycle: DocumentJobLifecycle,
        callback_message_store: DocumentJobCallbackMessageStoreProtocol,
        mineru_config_resolver: Callable[[], EffectiveMinerUConfig],
        mineru_client_factory: Callable[[], Any] | None,
    ) -> None:
        self.settings = settings
        self.job_repository = job_repository
        self.file_repository = file_repository
        self.file_service = file_service
        self.lifecycle = lifecycle
        self.callback_message_store = callback_message_store
        self.mineru_config_resolver = mineru_config_resolver
        self.mineru_client_factory = mineru_client_factory or self.build_mineru_client
        self.logger = logging.getLogger("business")

    def run_parse(self, job: DocumentJobRecord, *, trace_id: str | None) -> DocumentJobRecord:
        current, can_continue = self._refresh_mineru_parse_attempt(job, trace_id=trace_id)
        if not can_continue:
            return current
        job = current
        if job.mineru_raw_result_file_id:
            parsed = self.job_repository.update_document_job_if_current(
                job.id,
                allowed_statuses={"running"},
                allowed_stages={"parsing"},
                expected_retry_count=job.retry_count,
                status="running",
                stage="parsed",
                progress=max(job.progress, 30),
                updated_at=utc_now(),
            )
            return parsed or self.job_repository.get_document_job(job.id) or job

        with tempfile.TemporaryDirectory(prefix="document_job_mineru_") as temp_dir:
            client = self.mineru_client_factory()
            data_id = job.mineru_data_id or job.id
            batch_id = job.mineru_batch_id
            if not batch_id:
                with self._stage_lease_guard(
                    job,
                    allowed_stages={"parsing"},
                    subphase="mineru_upload",
                    trace_id=trace_id,
                ) as guard:
                    if not guard.acquired:
                        # 另一 Worker 正持有上传租约或阶段已推进，立刻让出，严禁以 batch_id=None 跌落轮询。
                        return guard.job
                    leased_job = guard.job
                    if leased_job.mineru_batch_id:
                        job = leased_job
                        batch_id = leased_job.mineru_batch_id
                        data_id = leased_job.mineru_data_id or data_id
                    else:
                        try:
                            source_file = require_uploaded_file(self.file_repository, leased_job.source_file_id)
                            safe_filename = Path(source_file.original_filename).name
                            if not safe_filename or safe_filename in {".", ".."}:
                                safe_filename = "source.pdf"
                            temp_root = Path(temp_dir).resolve()
                            source_path = (temp_root / safe_filename).resolve()
                            if source_path.parent != temp_root:
                                raise ValueError("源文件名非法，拒绝写入临时目录外路径。")
                            # 流式落盘并同步计量体积与摘要，避免将源 PDF 整包载入 Worker 内存。
                            source_size, source_sha256 = self.file_service.export_file_to_path(source_file, source_path)
                            # 发起不可逆 MinerU 上传前强制同步续租确认（fail-closed：DB 失联或失租零提交）。
                            if not guard.ensure_lease_active(force_renew=True):
                                try:
                                    return self.job_repository.get_document_job(leased_job.id) or leased_job
                                except Exception:
                                    return leased_job
                            upload_binding = (DocumentJobMinerUUpload(
                                source_file_id=source_file.id, source_pdf_sha256=source_sha256, parse_generation=leased_job.retry_count,
                            ) if (source_size, source_sha256) == (source_file.size_bytes, source_file.checksum_sha256) else None)
                            callback = self.settings.mineru_callback_url.strip() or None
                            callback_seed = self._build_callback_seed() if callback else None
                            batch_id, _file_urls = client.upload_files_batch(
                                [source_path],
                                task_uuids=[data_id],
                                enable_formula=self.settings.mineru_enable_formula,
                                enable_table=self.settings.mineru_enable_table,
                                language=self._mineru_language_for_job(leased_job),
                                callback=callback,
                                seed=callback_seed,
                            )
                            updated_job = self.job_repository.update_document_job_if_current(
                                leased_job.id,
                                allowed_statuses={"running"},
                                allowed_stages={"parsing"},
                                expected_retry_count=leased_job.retry_count,
                                expected_stage_lease_token=guard.lease_token,
                                pending_events=lambda saved_job: (
                                    self.lifecycle.build_event(
                                        saved_job,
                                        event_type="stage_succeeded",
                                        stage="parsing",
                                        message="MinerU 任务已提交。",
                                        payload={"mineru_batch_id": batch_id, "mineru_data_id": data_id},
                                        trace_id=trace_id,
                                    ),
                                ),
                                mineru_batch_id=batch_id,
                                mineru_data_id=data_id,
                                mineru_callback_seed=callback_seed,
                                mineru_upload_binding=upload_binding,
                                stage_lease=None,
                                progress=max(leased_job.progress, 15),
                                updated_at=utc_now(),
                            )
                            if updated_job is None:
                                return self.job_repository.get_document_job(leased_job.id) or leased_job
                            guard.mark_released()
                            job = updated_job
                        except Exception as exc:
                            failed = self.lifecycle.fail_stage_attempt(
                                leased_job,
                                exc,
                                trace_id=trace_id,
                                expected_stage_lease_token=guard.lease_token,
                            )
                            if failed.status == "failed":
                                guard.mark_released()
                            return failed

            latest_before_query = self.job_repository.get_document_job(job.id) or job
            if (
                latest_before_query.status != "running"
                or latest_before_query.stage != "parsing"
                or latest_before_query.retry_count != job.retry_count
            ):
                return latest_before_query
            if has_active_stage_lease(latest_before_query):
                # 已有另一 Worker 持有活跃解析/下载租约，直接让出省去冗余外部轮询。
                return latest_before_query
            job = latest_before_query

            try:
                payload = client.query_batch_extract_results(batch_id)
                current, can_continue = self._refresh_mineru_parse_attempt(job, trace_id=trace_id)
                if not can_continue:
                    return current
                result_item = self._select_mineru_result(payload, data_id, batch_id=batch_id)
            except Exception as exc:
                # 轮询查询期间若已有另一 Worker（如回调下载）接管活跃租约或推进阶段，绝不因瞬时轮询错误误杀在途执行。
                latest_on_error = self.job_repository.get_document_job(job.id) or job
                if (
                    latest_on_error.status != "running"
                    or latest_on_error.stage != "parsing"
                    or latest_on_error.retry_count != job.retry_count
                    or has_active_stage_lease(latest_on_error)
                ):
                    return latest_on_error
                return self.lifecycle.fail_stage_attempt(job, exc, trace_id=trace_id)
            state = str(result_item.get("state") or "").lower()
            if state == "failed":
                if has_active_stage_lease(current):
                    return current
                return self.lifecycle.mark_failed(
                    job, failed_stage="parsing", error_code="mineru_failed",
                    error_message="MinerU 查询返回解析失败。", trace_id=trace_id,
                )
            full_zip_url = result_item.get("full_zip_url")
            if state not in {"done", "success", "succeeded"} or not full_zip_url:
                waiting = self.job_repository.update_document_job_if_current(
                    job.id,
                    allowed_statuses={"running"},
                    allowed_stages={"parsing"},
                    expected_retry_count=job.retry_count,
                    status="running",
                    stage="parsing",
                    progress=max(job.progress, 20),
                    updated_at=utc_now(),
                )
                if waiting is None:
                    return self.job_repository.get_document_job(job.id) or job
                self.lifecycle.record_event(
                    waiting,
                    event_type="stage_started",
                    stage="parsing",
                    message="MinerU 结果尚未就绪，等待后续查询或回调。",
                    payload={"mineru_batch_id": batch_id, "mineru_state": state or "unknown"},
                    trace_id=trace_id,
                )
                return waiting

            parsed, _yielded = self._download_and_register_mineru_result(
                job,
                client=client,
                full_zip_url=str(full_zip_url),
                batch_id=str(batch_id),
                data_id=str(data_id),
                temp_dir=Path(temp_dir),
                trace_id=trace_id,
                expected_retry_count=job.retry_count,
                result_identity_verified=_matches_mineru_result_identity(
                    payload, batch_id=job.mineru_batch_id, data_id=job.mineru_data_id, full_zip_url=full_zip_url,
                ),
            )
            return parsed

    def find_job_for_mineru_callback(self, payload: dict[str, Any]) -> DocumentJobRecord | None:
        """按 MinerU callback 里的 data_id/batch_id 走索引查找 document_job，避免验签前扫全表。"""

        data_id = str(payload.get("data_id") or "").strip()
        batch_id = str(payload.get("batch_id") or "").strip()
        if not data_id and not batch_id:
            return None
        finder = getattr(self.job_repository, "find_document_job_by_mineru_reference", None)
        if callable(finder):
            return finder(data_id=data_id or None, batch_id=batch_id or None)
        jobs = self.job_repository.list_document_jobs()
        if data_id:
            for job in jobs:
                if job.mineru_data_id == data_id or job.id == data_id:
                    return job
        if batch_id:
            for job in jobs:
                if job.mineru_batch_id == batch_id:
                    return job
        return None

    def enqueue_mineru_callback_for_job(
        self,
        job: DocumentJobRecord,
        payload: dict[str, Any],
        *,
        trace_id: str | None,
    ) -> tuple[DocumentJobRecord, DocumentJobCallbackMessage, bool, bool]:
        """可信 MinerU callback 只落专用消息，并返回是否需要唤醒 Worker。"""

        normalized_payload = self._build_callback_message_payload(job, payload)
        message = DocumentJobCallbackMessage(
            id=f"doccb_{uuid4().hex[:12]}",
            job_id=job.id,
            job_retry_count=job.retry_count,
            dedupe_key=self._build_callback_dedupe_key(
                job_id=job.id,
                retry_count=job.retry_count,
                payload=normalized_payload,
            ),
            payload=normalized_payload,
            trace_id=trace_id,
        )
        stored_message, created = self.callback_message_store.put_or_get_callback_message(message)
        self.lifecycle.record_event(
            job,
            event_type="mineru_callback_received",
            stage=job.stage,
            message="MinerU callback 已接收并通过校验。",
            payload={
                "message_id": stored_message.id,
                "message_created": created,
                "mineru_batch_id": normalized_payload.get("batch_id"),
                "mineru_data_id": normalized_payload.get("data_id"),
                "mineru_state": normalized_payload.get("state") or "unknown",
            },
            trace_id=trace_id,
        )
        if job.status != "running" or job.stage != "parsing":
            should_record_ignored = stored_message.status == "ignored"
            if stored_message.status in {"pending", "running"}:
                now = utc_now()
                ignored = self.callback_message_store.mark_callback_message_ignored(
                    stored_message.id,
                    error_code="job_state_not_accepting_callback",
                    error_message=f"当前任务状态不消费 MinerU callback: status={job.status} stage={job.stage}",
                    updated_at=now,
                    allowed_statuses={"pending", "running"},
                    require_expired_lease_if_running=True,
                    now=now,
                )
                if ignored is not None:
                    stored_message = ignored
                    should_record_ignored = True
                else:
                    stored_message = self.callback_message_store.get_callback_message(stored_message.id) or stored_message
            if should_record_ignored:
                self._record_callback_ignored_event(job, stored_message, trace_id=trace_id)
            if job.status == "canceled" and stored_message.status in TERMINAL_CALLBACK_STATUSES:
                settled = self.lifecycle.settle_cancellation_if_ready(
                    job.id,
                    generation=job.retry_count,
                    completed_source="mineru_parse",
                    reason="mineru_callback_ignored_after_cancel",
                    trace_id=trace_id,
                )
                if settled is not None:
                    job = settled
            return job, stored_message, created, False

        self.lifecycle.record_event(
            job,
            event_type="mineru_callback_queued",
            stage="parsing",
            message="MinerU callback 已进入 document_jobs Worker 队列。",
            payload={
                "message_id": stored_message.id,
                "message_created": created,
                "callback_status": stored_message.status,
            },
            trace_id=trace_id,
        )
        return job, stored_message, created, stored_message.status in {"pending", "running"}

    def process_replayable_callback_messages(
        self,
        job: DocumentJobRecord,
        *,
        trace_id: str | None,
    ) -> DocumentJobRecord:
        latest = job
        for message in self.callback_message_store.list_replayable_callback_messages(job.id):
            refreshed = self.job_repository.get_document_job(job.id)
            if refreshed is None:
                return latest
            latest = self._process_callback_message(refreshed, message, trace_id=message.trace_id or trace_id)
        return latest

    def _stage_lease_guard(
        self,
        job: DocumentJobRecord,
        *,
        allowed_stages: set[str],
        subphase: DocumentJobStageLeaseSubphase,
        trace_id: str | None,
    ) -> StageLeaseGuard:
        return StageLeaseGuard(
            self.job_repository,
            job,
            allowed_stages=allowed_stages,
            subphase=subphase,
            ttl_seconds=self.settings.document_job_stage_lease_seconds,
            renew_interval_seconds=self.settings.document_job_stage_lease_renew_interval_seconds,
            trace_id=trace_id,
        )

    def _release_running_callback_for_stage_lease(
        self,
        job: DocumentJobRecord,
        running_message: DocumentJobCallbackMessage,
        *,
        trace_id: str | None,
    ) -> None:
        """因活跃阶段租约让出时，将 running 回调按租约 CAS 释放回 pending，绝不误标终态 ignored。"""

        try:
            self.callback_message_store.release_callback_message_lease(
                running_message.id,
                updated_at=utc_now(),
                expected_lease_owner=running_message.lease_owner,
                expected_lease_token=running_message.lease_token,
                expected_attempts=running_message.attempts,
            )
        except Exception as release_exc:
            self.logger.warning(
                "[trace_id=%s job_id=%s message_id=%s status=callback_release_error error_type=%s] "
                "释放让出中的 MinerU callback 租约异常，等待回调租约自然到期。",
                trace_id,
                job.id,
                running_message.id,
                type(release_exc).__name__,
            )

    def _callback_lease_owner(self) -> str:
        """生成实例/进程级唯一 callback 租约持有者标识，避免多 Worker 共用静态常量。"""

        configured = os.environ.get("JOBS_WORKER_ID", "").strip()
        if configured:
            return configured[:128]
        return f"worker:{socket.gethostname()}:{os.getpid()}"[:128]

    def _finish_running_callback_ignored(
        self,
        job: DocumentJobRecord,
        running_message: DocumentJobCallbackMessage,
        *,
        error_code: str,
        error_message: str,
        trace_id: str | None,
    ) -> DocumentJobCallbackMessage | None:
        ignored = self.callback_message_store.mark_callback_message_ignored(
            running_message.id,
            error_code=error_code,
            error_message=error_message,
            updated_at=utc_now(),
            expected_lease_owner=running_message.lease_owner,
            expected_lease_token=running_message.lease_token,
            expected_attempts=running_message.attempts,
            allowed_statuses={"running"},
        )
        if ignored is None:
            self.logger.warning(
                "[trace_id=%s job_id=%s message_id=%s attempts=%s target=ignored status=callback_lease_lost] "
                "MinerU callback 租约已失效或消息已落终态，跳过迟到忽略提交。",
                trace_id,
                job.id,
                running_message.id,
                running_message.attempts,
            )
            return None
        return ignored

    def _finish_running_callback_processed(
        self,
        job: DocumentJobRecord,
        running_message: DocumentJobCallbackMessage,
        *,
        trace_id: str | None,
    ) -> DocumentJobCallbackMessage | None:
        processed = self.callback_message_store.mark_callback_message_processed(
            running_message.id,
            updated_at=utc_now(),
            expected_lease_owner=running_message.lease_owner,
            expected_lease_token=running_message.lease_token,
            expected_attempts=running_message.attempts,
            allowed_statuses={"running"},
        )
        if processed is None:
            self.logger.warning(
                "[trace_id=%s job_id=%s message_id=%s attempts=%s target=processed status=callback_lease_lost] "
                "MinerU callback 租约已失效或消息已落终态，跳过迟到完成提交。",
                trace_id,
                job.id,
                running_message.id,
                running_message.attempts,
            )
            return None
        return processed

    def _finish_running_callback_failed(
        self,
        job: DocumentJobRecord,
        running_message: DocumentJobCallbackMessage,
        *,
        error: Exception,
        trace_id: str | None,
    ) -> None:
        """持租约消费异常时按租约 CAS 终结 callback，避免残留长时间未过期幽灵租约。"""

        error_type = type(error).__name__
        try:
            failed = self.callback_message_store.mark_callback_message_failed(
                running_message.id,
                error_code="mineru_callback_execution_failed",
                error_message=f"处理 MinerU callback 失败: {error_type}",
                updated_at=utc_now(),
                expected_lease_owner=running_message.lease_owner,
                expected_lease_token=running_message.lease_token,
                expected_attempts=running_message.attempts,
                allowed_statuses={"running"},
            )
            if failed is None:
                self.logger.warning(
                    "[trace_id=%s job_id=%s message_id=%s attempts=%s target=failed status=callback_lease_lost] "
                    "MinerU callback 租约已失效或消息已落终态，跳过失败回写。",
                    trace_id,
                    job.id,
                    running_message.id,
                    running_message.attempts,
                )
        except Exception as persist_exc:
            self.logger.warning(
                "[trace_id=%s job_id=%s message_id=%s status=callback_fail_persist_error error_type=%s] "
                "回写 MinerU callback 失败状态异常，保留原始业务异常传播。",
                trace_id,
                job.id,
                running_message.id,
                type(persist_exc).__name__,
            )

    def _process_callback_message(
        self,
        job: DocumentJobRecord,
        message: DocumentJobCallbackMessage,
        *,
        trace_id: str | None,
    ) -> DocumentJobRecord:
        now = utc_now()
        running_message = self.callback_message_store.mark_callback_message_running(
            message.id,
            attempts=None,
            lease_owner=self._callback_lease_owner(),
            lease_token=f"cbl_{uuid4().hex}",
            leased_at=now,
            lease_expires_at=now + timedelta(seconds=self.settings.stage_message_lease_seconds),
            updated_at=now,
            now=now,
        )
        if running_message is None:
            return job
        try:
            return self._consume_claimed_callback_message(job, running_message, trace_id=trace_id)
        except Exception as exc:
            self._finish_running_callback_failed(job, running_message, error=exc, trace_id=trace_id)
            raise

    def _consume_claimed_callback_message(
        self,
        job: DocumentJobRecord,
        running_message: DocumentJobCallbackMessage,
        *,
        trace_id: str | None,
    ) -> DocumentJobRecord:
        if job.status in {"succeeded", "failed", "canceled"}:
            ignored = self._finish_running_callback_ignored(
                job,
                running_message,
                error_code="job_terminal",
                error_message=f"任务已终态，不消费 callback: status={job.status}",
                trace_id=trace_id,
            )
            if ignored is None:
                return self.job_repository.get_document_job(job.id) or job
            self._record_callback_ignored_event(job, ignored, trace_id=trace_id)
            if job.status == "canceled":
                settled = self.lifecycle.settle_cancellation_if_ready(
                    job.id,
                    generation=job.retry_count,
                    completed_source="mineru_parse",
                    reason="mineru_callback_ignored_after_cancel",
                    trace_id=trace_id,
                )
                if settled is not None:
                    job = settled
            return job
        if job.retry_count != running_message.job_retry_count:
            ignored = self._finish_running_callback_ignored(
                job,
                running_message,
                error_code="job_retry_changed",
                error_message="任务 retry_count 已变化，旧 callback 已忽略。",
                trace_id=trace_id,
            )
            if ignored is None:
                return self.job_repository.get_document_job(job.id) or job
            self._record_callback_ignored_event(job, ignored, trace_id=trace_id)
            return job
        if job.status == "running" and job.stage == "parsing" and has_active_stage_lease(job):
            # 另一 Worker 正持有 mineru_upload 或 mineru_download 活跃租约：释放回调回 pending 以便续投重放。
            self._release_running_callback_for_stage_lease(job, running_message, trace_id=trace_id)
            return job
        if job.status != "running" or job.stage != "parsing":
            ignored = self._finish_running_callback_ignored(
                job,
                running_message,
                error_code="job_state_not_accepting_callback",
                error_message=f"当前任务状态不消费 MinerU callback: status={job.status} stage={job.stage}",
                trace_id=trace_id,
            )
            if ignored is None:
                return self.job_repository.get_document_job(job.id) or job
            self._record_callback_ignored_event(job, ignored, trace_id=trace_id)
            return job

        payload = running_message.payload
        state = str(payload.get("state") or "").lower()
        batch_id = str(payload.get("batch_id") or job.mineru_batch_id or "").strip()
        data_id = str(payload.get("data_id") or job.mineru_data_id or job.id).strip()
        if (job.mineru_batch_id and job.mineru_batch_id != batch_id
                or job.mineru_data_id and job.mineru_data_id != data_id):
            # 先固定上传建立的本代身份，迟到回调不能改写后续主动轮询的查询目标。
            ignored = self._finish_running_callback_ignored(
                job,
                running_message,
                error_code="mineru_callback_identity_mismatch",
                error_message="回调批次或数据标识与本代已登记的上传身份不一致。",
                trace_id=trace_id,
            )
            if ignored is None:
                return self.job_repository.get_document_job(job.id) or job
            self._record_callback_ignored_event(job, ignored, trace_id=trace_id)
            return job
        result_identity_verified = (
            payload.get(MINERU_RESULT_IDENTITY_VERIFIED) is True
            and (job.mineru_batch_id, job.mineru_data_id) == (batch_id, data_id)
        )
        job = self._sync_callback_ids(job, batch_id=batch_id, data_id=data_id, trace_id=trace_id)
        if job.status != "running" or job.stage != "parsing":
            ignored = self._finish_running_callback_ignored(
                job,
                running_message,
                error_code="job_state_not_accepting_callback",
                error_message=f"当前任务状态不消费 MinerU callback: status={job.status} stage={job.stage}",
                trace_id=trace_id,
            )
            if ignored is None:
                return self.job_repository.get_document_job(job.id) or job
            self._record_callback_ignored_event(job, ignored, trace_id=trace_id)
            return job
        if state == "failed":
            updated = self.lifecycle.mark_failed(
                job,
                failed_stage="parsing",
                error_code="mineru_failed",
                error_message="MinerU callback 返回 failed。",
                trace_id=trace_id,
            )
            self._finish_running_callback_processed(updated, running_message, trace_id=trace_id)
            return updated

        full_zip_url = payload.get("full_zip_url")
        if state not in {"done", "success", "succeeded"} or not full_zip_url:
            processed = self._finish_running_callback_processed(job, running_message, trace_id=trace_id)
            if processed is None:
                return self.job_repository.get_document_job(job.id) or job
            self.lifecycle.record_event(
                job,
                event_type="mineru_callback_processed",
                stage="parsing",
                message="MinerU callback 已消费，结果尚未就绪。",
                payload={
                    "message_id": running_message.id,
                    "mineru_batch_id": batch_id or None,
                    "mineru_state": state or "unknown",
                },
                trace_id=trace_id,
            )
            return job

        with tempfile.TemporaryDirectory(prefix="document_job_mineru_callback_") as temp_dir:
            parsed, yielded_for_active_lease = self._download_and_register_mineru_result(
                job,
                client=self.mineru_client_factory(),
                full_zip_url=str(full_zip_url),
                batch_id=batch_id or str(job.mineru_batch_id or ""),
                data_id=data_id or job.id,
                temp_dir=Path(temp_dir),
                trace_id=trace_id,
                expected_retry_count=running_message.job_retry_count,
                result_identity_verified=result_identity_verified,
                for_callback=True,
            )
        if yielded_for_active_lease or (
            parsed.status == "running"
            and parsed.stage == "parsing"
            and parsed.retry_count == running_message.job_retry_count
        ):
            # 命中阶段租约让出或同代解析竞争尚未收敛：释放回调租约回 pending，严禁毒化为不可逆终态 ignored。
            self._release_running_callback_for_stage_lease(parsed, running_message, trace_id=trace_id)
            return parsed
        if parsed.status != "running" or parsed.stage != "parsed":
            ignored = self._finish_running_callback_ignored(
                parsed,
                running_message,
                error_code="job_state_changed_before_callback_completed",
                error_message=f"callback 结果未应用，任务当前状态: status={parsed.status} stage={parsed.stage}",
                trace_id=trace_id,
            )
            if ignored is None:
                return self.job_repository.get_document_job(job.id) or parsed
            self._record_callback_ignored_event(parsed, ignored, trace_id=trace_id)
            return parsed
        processed = self._finish_running_callback_processed(parsed, running_message, trace_id=trace_id)
        if processed is None:
            return self.job_repository.get_document_job(job.id) or parsed
        self.lifecycle.record_event(
            parsed,
            event_type="mineru_callback_processed",
            stage="parsing",
            message="MinerU callback 已消费，解析结果已交给后续 Worker 阶段。",
            payload={"message_id": running_message.id, "mineru_raw_result_file_id": parsed.mineru_raw_result_file_id},
            trace_id=trace_id,
        )
        return parsed

    def _build_callback_message_payload(self, job: DocumentJobRecord, payload: dict[str, Any]) -> dict[str, Any]:
        state = str(payload.get("state") or "").lower()
        batch_id = str(payload.get("batch_id") or job.mineru_batch_id or "").strip() or None
        data_id = str(payload.get("data_id") or job.mineru_data_id or job.id).strip() or None
        full_zip_url = payload.get("full_zip_url")
        content = payload.get("content")
        content_hash = None
        if isinstance(content, str) and content.strip():
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        message = {
            "batch_id": batch_id,
            "data_id": data_id,
            "state": state or None,
            "full_zip_url": str(full_zip_url) if full_zip_url is not None else None,
            "content_hash": content_hash,
        }
        # 回调签名覆盖 content，外层补值和兼容别名不能替代签名内的结果身份。
        if (content_hash and (batch_id, data_id) == (job.mineru_batch_id, job.mineru_data_id)
                and _matches_mineru_result_identity(
                payload.get("data"), batch_id=job.mineru_batch_id, data_id=job.mineru_data_id,
                full_zip_url=full_zip_url,
        )):
            message[MINERU_RESULT_IDENTITY_VERIFIED] = True
        return message

    def _build_callback_dedupe_key(self, *, job_id: str, retry_count: int, payload: dict[str, Any]) -> str:
        stable_payload = {
            "job_id": job_id,
            "retry_count": retry_count,
            "batch_id": payload.get("batch_id"),
            "data_id": payload.get("data_id"),
            "state": payload.get("state"),
            "full_zip_url": payload.get("full_zip_url"),
            "content_hash": payload.get("content_hash"),
        }
        encoded = json.dumps(stable_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _sync_callback_ids(
        self,
        job: DocumentJobRecord,
        *,
        batch_id: str,
        data_id: str,
        trace_id: str | None,
    ) -> DocumentJobRecord:
        patch: dict[str, Any] = {}
        if batch_id and not job.mineru_batch_id:
            patch["mineru_batch_id"] = batch_id
        if data_id and not job.mineru_data_id:
            patch["mineru_data_id"] = data_id
        if not patch:
            return job
        updated = self.job_repository.update_document_job_if_current(
            job.id,
            allowed_statuses={"running"},
            allowed_stages={"parsing"},
            expected_retry_count=job.retry_count,
            **patch,
            updated_at=utc_now(),
        )
        if updated is None:
            latest = self.job_repository.get_document_job(job.id)
            if latest is not None:
                self.lifecycle.record_event(
                    latest,
                    event_type="mineru_callback_ignored",
                    stage=latest.stage,
                    message="MinerU callback 关联信息写入被跳过，任务状态已变化。",
                    payload={"previous_stage": job.stage, "previous_status": job.status},
                    trace_id=trace_id,
                    level="warning",
                )
                return latest
            return job
        return updated

    def _record_callback_ignored_event(
        self,
        job: DocumentJobRecord,
        message: DocumentJobCallbackMessage,
        *,
        trace_id: str | None,
    ) -> None:
        self.lifecycle.record_event(
            job,
            event_type="mineru_callback_ignored",
            stage=job.stage,
            message="MinerU callback 已忽略。",
            payload={
                "message_id": message.id,
                "error_code": message.error_code,
                "error_message": message.error_message,
                "callback_status": message.status,
            },
            trace_id=trace_id,
            level="warning",
        )

    def _download_and_register_mineru_result(
        self,
        job: DocumentJobRecord,
        *,
        client: Any,
        full_zip_url: str,
        batch_id: str,
        data_id: str,
        temp_dir: Path,
        trace_id: str | None,
        expected_retry_count: int | None = None,
        result_identity_verified: bool = False,
        for_callback: bool = False,
    ) -> tuple[DocumentJobRecord, bool]:
        """在 mineru_download 阶段租约保护下下载 MinerU 原始结果包并推进到 parsed。

        返回 (job, yielded_for_active_lease)；当且仅当因另一 Worker 持有活跃未过期租约让出时返回 True。
        """

        latest, can_continue = self._refresh_mineru_parse_attempt(job, trace_id=trace_id)
        if not can_continue:
            return latest, False
        if expected_retry_count is not None and latest.retry_count != expected_retry_count:
            return latest, False

        target_retry_count = expected_retry_count if expected_retry_count is not None else latest.retry_count

        def _still_retryable_in_parsing(current_job: DocumentJobRecord) -> bool:
            return has_active_stage_lease(current_job) or (
                current_job.status == "running"
                and current_job.stage == "parsing"
                and current_job.retry_count == target_retry_count
            )

        with self._stage_lease_guard(
            latest,
            allowed_stages={"parsing"},
            subphase="mineru_download",
            trace_id=trace_id,
        ) as guard:
            if not guard.acquired:
                return guard.job, guard.active_holder_expires_at is not None or _still_retryable_in_parsing(guard.job)
            latest = guard.job
            if latest.mineru_raw_result_file_id:
                updated = self.job_repository.update_document_job_if_current(
                    latest.id,
                    allowed_statuses={"running"},
                    allowed_stages={"parsing"},
                    expected_retry_count=target_retry_count,
                    expected_stage_lease_token=guard.lease_token,
                    status="running",
                    stage="parsed",
                    progress=max(latest.progress, 30),
                    updated_at=utc_now(),
                )
                if updated is not None:
                    guard.mark_released()
                    return updated, False
                current = self.job_repository.get_document_job(job.id) or latest
                return current, _still_retryable_in_parsing(current)
            raw_zip_path = temp_dir / "mineru_raw_result.zip"
            try:
                try:
                    self._invoke_download_result_zip(
                        client,
                        full_zip_url,
                        raw_zip_path,
                        should_cancel=lambda: guard.should_abort() or self._is_parse_attempt_canceled(latest),
                    )
                except MinerUDownloadCanceledError:
                    if guard.should_abort() and not self._is_parse_attempt_canceled(latest):
                        current = self.job_repository.get_document_job(latest.id) or latest
                        return current, _still_retryable_in_parsing(current)
                    settled = self.lifecycle.settle_cancellation_if_ready(
                        latest.id,
                        generation=latest.retry_count,
                        completed_source="mineru_parse",
                        reason="mineru_download_aborted",
                        trace_id=trace_id,
                    )
                    return settled or self.job_repository.get_document_job(latest.id) or latest, False
                if raw_zip_path.stat().st_size > self.settings.mineru_result_max_bytes:
                    raise MinerUError(f"下载 MinerU 结果失败：结果包大小超过上限 {self.settings.mineru_result_max_bytes} bytes")
                latest, can_continue = self._refresh_mineru_parse_attempt(latest, trace_id=trace_id)
                if not can_continue or not guard.ensure_lease_active():
                    try:
                        current = self.job_repository.get_document_job(latest.id) or latest
                    except Exception:
                        current = latest
                    return current, _still_retryable_in_parsing(current)
                upload_binding = latest.mineru_upload_binding
                metadata = {
                    "source_file_id": latest.source_file_id,
                    "mineru_batch_id": batch_id,
                    "mineru_data_id": data_id,
                    "full_zip_url": full_zip_url,
                    "retry_count": latest.retry_count,
                }
                if (
                    result_identity_verified and upload_binding is not None
                    and (upload_binding.source_file_id, upload_binding.parse_generation) == (latest.source_file_id, latest.retry_count)
                    and (latest.mineru_batch_id, latest.mineru_data_id) == (batch_id, data_id)
                ):
                    metadata[MINERU_RESULT_IDENTITY_VERIFIED] = True
                    metadata[MINERU_UPLOADED_SOURCE_SHA256] = upload_binding.source_pdf_sha256
                raw_file = self.file_service.register_generated_content(
                    tenant_id=latest.tenant_id,
                    company_id=latest.company_id,
                    job_id=latest.id,
                    created_by=latest.created_by,
                    file_type="mineru_raw_result",
                    filename="mineru_raw_result.zip",
                    mime_type="application/zip",
                    source_path=raw_zip_path,
                    metadata=metadata,
                )
                parsed = self.job_repository.update_document_job_if_current(
                    latest.id,
                    allowed_statuses={"running"},
                    allowed_stages={"parsing"},
                    expected_retry_count=target_retry_count,
                    expected_stage_lease_token=guard.lease_token,
                    pending_events=lambda parsed_job: (
                        self.lifecycle.build_event(
                            parsed_job,
                            event_type="file_registered",
                            stage="parsing",
                            message="MinerU 原始结果已保存。",
                            payload={"file_id": raw_file.id, "file_type": raw_file.file_type, "object_key": raw_file.object_key},
                            trace_id=trace_id,
                        ),
                        self.lifecycle.build_event(
                            parsed_job,
                            event_type="stage_succeeded",
                            stage="parsing",
                            message="解析阶段已完成。",
                            payload={"mineru_raw_result_file_id": raw_file.id},
                            trace_id=trace_id,
                        ),
                    ),
                    status="running",
                    stage="parsed",
                    progress=max(latest.progress, 30),
                    mineru_raw_result_file_id=raw_file.id,
                    updated_at=utc_now(),
                )
                if parsed is None:
                    current = self.job_repository.get_document_job(latest.id) or latest
                    return current, _still_retryable_in_parsing(current)
                guard.mark_released()
                self.logger.info(
                    "[trace_id=%s job_id=%s stage=parsing status=parsed] mineru_raw_result_file_id=%s",
                    trace_id,
                    latest.id,
                    raw_file.id,
                )
                return parsed, False
            except Exception as exc:
                failed = self.lifecycle.fail_stage_attempt(
                    latest,
                    exc,
                    trace_id=trace_id,
                    expected_stage_lease_token=guard.lease_token,
                )
                if failed.status == "failed":
                    guard.mark_released()
                    if for_callback:
                        raise
                    return failed, False
                # 租约已失效并被另一 Worker 接管：绝不误杀新持有者，若任务仍在同代 parsing 则保持回调可重放。
                return failed, _still_retryable_in_parsing(failed)

    def _mineru_language_for_job(self, job: DocumentJobRecord) -> str:
        """优先沿用提交时绑定的语言，兼容缺少字段的历史快照。"""
        language = job.bound_mineru_language
        if language is not None:
            return normalize_mineru_language(language)

        spec = spec_for_document_job_mode(job.mode)
        return spec.resolve_mineru_language(self.settings.mineru_language)

    def _refresh_mineru_parse_attempt(
        self, job: DocumentJobRecord, *, trace_id: str | None,
    ) -> tuple[DocumentJobRecord, bool]:
        """解析外端调用前后核对本次身份和固定期限，避免旧结果归入新代。"""

        latest = self.job_repository.get_document_job(job.id)
        if latest is None:
            return job, False
        if (latest.retry_count != job.retry_count or latest.status != "running" or latest.stage != "parsing"
                or latest.mineru_batch_id != job.mineru_batch_id or latest.mineru_data_id != job.mineru_data_id):
            if latest.status == "canceled" and latest.retry_count == job.retry_count:
                settled = self.lifecycle.settle_cancellation_if_ready(
                    latest.id,
                    generation=latest.retry_count,
                    completed_source="mineru_parse",
                    reason="mineru_poll_observed_canceled",
                    trace_id=trace_id,
                )
                if settled is not None:
                    latest = settled
            return latest, False
        if latest.timeout_at is None:
            # 旧新代可能已提交批次却未保存期限；只能沿本代稳定起点补齐，不能从每轮 now 续期。
            if latest.started_at is None:
                return self.lifecycle.mark_failed(
                    latest, failed_stage="parsing", error_code="document_job_timeout",
                    error_message="解析记录缺少本代开始时间，无法确定绝对截止期限，已停止执行。",
                    trace_id=trace_id,
                ), False
            updated = self.job_repository.update_document_job_if_current(
                latest.id, allowed_statuses={"running"}, allowed_stages={"parsing"},
                expected_retry_count=latest.retry_count,
                timeout_at=latest.started_at + timedelta(seconds=self.settings.p0_document_job_timeout_seconds),
                updated_at=utc_now(),
            )
            if updated is None:
                return self.job_repository.get_document_job(latest.id) or latest, False
            latest = updated
        timed_out = self.lifecycle.mark_timed_out_if_needed(latest, trace_id=trace_id)
        return (timed_out, False) if timed_out is not None else (latest, True)

    def _select_mineru_result(self, payload: dict, data_id: str, *, batch_id: str) -> dict:
        results = payload.get("extract_result") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            raise ValueError("MinerU 查询结果缺少 extract_result 数组。")
        if payload.get("batch_id") and str(payload["batch_id"]) != batch_id:
            raise MinerUError("MinerU 查询结果的 batch_id 与当前批次不一致。")
        for item in results:
            if isinstance(item, dict) and str(item.get("data_id") or "") == data_id:
                return item
        if not results:
            return {}
        # 历史单文件结果和既有适配器可能不回传 data_id；显式异身份不能借此兜底。
        if len(results) == 1 and isinstance(results[0], dict) and not results[0].get("data_id"):
            return results[0]
        raise MinerUError("MinerU 查询结果缺少匹配当前 data_id 的记录。")

    @staticmethod
    def _build_callback_seed(length: int = 32) -> str:
        """生成 MinerU checksum 使用的单任务 seed。"""

        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
        return "".join(secrets.choice(alphabet) for _ in range(length))

    def _is_parse_attempt_canceled(self, job: DocumentJobRecord) -> bool:
        """供流式下载分块间检查当前任务是否已取消或失效。"""
        latest = self.job_repository.get_document_job(job.id)
        return (
            latest is None
            or latest.status == "canceled"
            or latest.is_deleting_or_deleted
            or latest.retry_count != job.retry_count
        )

    @staticmethod
    def _invoke_download_result_zip(
        client: Any,
        full_zip_url: str,
        raw_zip_path: Path,
        *,
        should_cancel: Callable[[], bool],
    ) -> None:
        """仅当客户端显式声明 should_cancel 参数时透传，避免 MagicMock 等通配 **kwargs 包装器向旧 2 参数实现误传关键字。"""
        download_fn = client.download_result_zip
        try:
            params = inspect.signature(download_fn).parameters
            supports_cancel = "should_cancel" in params
        except (TypeError, ValueError):
            supports_cancel = False
        if supports_cancel:
            download_fn(full_zip_url, raw_zip_path, should_cancel=should_cancel)
        else:
            download_fn(full_zip_url, raw_zip_path)

    def build_mineru_client(self) -> MinerUClient:
        config = self.mineru_config_resolver()
        if not config.api_token:
            raise RuntimeError("MINERU_API_TOKEN 未配置，无法提交 MinerU。")
        return MinerUClient(
            api_token=config.api_token,
            result_host_allowlist=self.settings.allowed_mineru_result_hosts,
            upload_host_allowlist=self.settings.allowed_mineru_upload_hosts,
            upload_trust_env=self.settings.mineru_upload_trust_env,
            model_version=self.settings.mineru_model_version,
            user_token=config.uid or "",
            max_result_bytes=self.settings.mineru_result_max_bytes,
            download_total_timeout_seconds=self.settings.mineru_result_download_total_timeout_seconds,
        )
