"""Word 渲染执行：渲染编排、页面降级与质量检查；占位图来源与结果收尾见 render_placeholders / render_result。"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from billiard.exceptions import SoftTimeLimitExceeded

from app.core.config import Settings
from app.domains.document_jobs import _failure_policy as failure_policy
from app.domains.document_jobs.execution_support import DocumentJobLifecycle, document_ir_layout_metadata
from app.domains.document_jobs.models import DocumentJobRecord
from app.domains.document_jobs.preview import DocumentJobPreviewService
from app.domains.document_jobs.publication_provenance import (
    capture_render_publication_provenance,
    read_private_provenance,
)
from app.domains.document_jobs.render_placeholders import RenderPlaceholderSource
from app.domains.document_jobs.render_result import WordResultFinalizer
from app.domains.document_jobs.repository import DocumentJobRepositoryProtocol
from app.domains.document_jobs.stage_lease import StageLeaseGuard
from app.domains.document_jobs.table_evidence import save_report, validate_candidate_binding, verify_report
from app.domains.files import FileUploadService
from app.domains.files.models import DocumentFileRecord
from app.domains.files.repository import DocumentFileRepositoryProtocol
from app.domains.files.result_registration import is_result_candidate
from app.domains.jobs.models import JobResourceSnapshot
from app.domains.jobs.paths import build_job_paths
from app.domains.jobs.resource_snapshots import (
    JobResourceSnapshotError, JobResourceSnapshotService, MaterializedRenderResources,
)
from app.domains.resources.models import utc_now
from app.domains.templates.read_service import TemplateVersionSelection
from app.domains.translation.modes import is_translation_document_job_mode
from app.services.document_ir import MinerUToDocumentIRService
from app.services.document_ir.integrity import is_visible_body_block
from app.services.document_ir.models import DocumentIR, MissingAssetNotice, TableStructureReview
from app.services.document_ir.page_degradation import (
    PAGE_RASTER_SOURCE_PATH,
    degradation_closure,
    drop_degraded_table_groups,
    replace_degraded_pages,
)
from app.services.document_ir.table_figure import TABLE_FIGURE_FIELD
from app.services.document_ir.table_placeholder import TablePlaceholderError, checksum as placeholder_checksum
from app.services.renderer import DocumentIRRenderOptions, DocumentIRWordRenderer, image_evidence
from app.services.renderer.errors import (
    RECOVERABLE_OBJECT_RENDER_ERRORS,
    RECOVERABLE_PAGE_RENDER_ERRORS,
)
from app.services.renderer.layout_plan import (
    build_layout_plan, is_single_column_strategy, normalize_layout_strategy,
)
from app.services.renderer.render_event_summary import build_renderer_event_summary
from app.services.renderer.render_evidence import build_renderer_evidence
from app.services.renderer.render_evidence_validation import ensure_renderer_integrity
from app.services.renderer.render_preparation import preflight_single_column_render_objects
from app.services.renderer.resource_identity import RenderResourceInputs, renderer_implementation_identity
from app.services.tables.evidence import TableEvidenceError


def _is_table_block_already_missing_notice(block: Any) -> bool:
    """仅当表块已清空 HTML 且标记缺失提示时视为已降级；带原生 HTML 的续表宿主仍允许降级。"""
    return block.metadata.get("missing_asset_notice") is True and not (block.html or "").strip()


def _find_single_logical_table_group(document_ir: DocumentIR, block_ids: list[str]) -> Any | None:
    """确认多块异常全部归属同一个 LogicalTableGroup，跨组或无组时返回 None 失败关闭。"""
    target_set = set(block_ids)
    matched = [
        group
        for group in document_ir.metadata.logical_table_groups
        if target_set <= {
            bid
            for fragment in group.fragments
            for bid in (fragment.block_id, fragment.render_owner_block_id)
            if bid is not None
        }
    ]
    return matched[0] if len(matched) == 1 else None


def _degrade_table_blocks_to_missing_notice(candidate: DocumentIR, target_block_ids: list[str]) -> None:
    """将目标表格块（单块或同逻辑表整组）统一降级：含可读文本优先落可编辑转录，空表落缺失提示，并清理失效上游覆盖。"""
    from app.services.renderer.table_renderer import extract_editable_table_transcript

    blocks_by_id = {block.id: block for block in candidate.blocks}
    target_id_set = set(target_block_ids)
    reviews_by_pointer = {
        review.source_pointer: review for review in candidate.metadata.table_structure_reviews
    }
    notices_by_block = {
        notice.block_id: notice for notice in candidate.metadata.missing_asset_notices
    }
    transcript_block_ids: set[str] = set()

    for block_id in target_block_ids:
        block = blocks_by_id[block_id]
        transcript_lines = extract_editable_table_transcript(block.html)
        block.html = None
        block.metadata["missing_asset_notice"] = True
        if transcript_lines:
            block.text = "\n".join(transcript_lines)
            block.metadata["editable_table_transcript"] = True
            transcript_block_ids.add(block_id)
        else:
            block.metadata.pop("editable_table_transcript", None)

    matched_fragments = []
    degraded_fids: set[str] = set()
    for group in candidate.metadata.logical_table_groups:
        for fragment in group.fragments:
            if fragment.block_id in target_id_set or fragment.render_owner_block_id in target_id_set:
                matched_fragments.append(fragment)
                degraded_fids.add(fragment.fragment_id)

    # 若主片被降级，依赖该主片上游覆盖的空续片必须同步解除 upstream_coverage 并转入 missing_notice。
    if degraded_fids:
        for group in candidate.metadata.logical_table_groups:
            for fragment in group.fragments:
                if (
                    fragment.fragment_id not in degraded_fids
                    and fragment.upstream_coverage is not None
                    and fragment.upstream_coverage.primary_fragment_id in degraded_fids
                ):
                    matched_fragments.append(fragment)
                    degraded_fids.add(fragment.fragment_id)

    for fragment in matched_fragments:
        fragment.value_column_review = None
        span = fragment.source_span
        owner_id = fragment.render_owner_block_id
        owner_block = blocks_by_id[owner_id]
        existing_review = reviews_by_pointer.get(span.json_pointer)
        if (
            fragment.block_id is None
            and fragment.upstream_coverage is None
            and existing_review is not None
            and existing_review.preserved_as == "missing_notice"
            and fragment.structure_recovery == existing_review.reason
        ):
            owner_block.metadata["missing_asset_notice"] = True
            if owner_id not in notices_by_block:
                notices_by_block[owner_id] = MissingAssetNotice(
                    block_id=owner_id,
                    object_kind="table",
                    source_pointer=span.json_pointer,
                    page_index=owner_block.page_index,
                    reason=existing_review.reason,
                )
            continue

        if fragment.upstream_coverage is not None:
            fragment.upstream_coverage = None
        fragment.structure_recovery = "render_failed"
        owner_block.metadata["missing_asset_notice"] = True
        preserved_as = (
            "editable_transcript"
            if fragment.block_id is not None and fragment.block_id in transcript_block_ids
            else "missing_notice"
        )
        reviews_by_pointer[span.json_pointer] = TableStructureReview(
            source_pointer=span.json_pointer,
            page_index=span.page_index,
            block_id=owner_id,
            reason="render_failed",
            preserved_as=preserved_as,
        )
        if owner_id not in notices_by_block:
            notices_by_block[owner_id] = MissingAssetNotice(
                block_id=owner_id,
                object_kind="table",
                source_pointer=span.json_pointer,
                page_index=owner_block.page_index,
                reason="render_failed",
            )

    for block_id in target_block_ids:
        if block_id not in notices_by_block:
            block = blocks_by_id[block_id]
            source_pointer = (
                block.metadata.get("mineru_source", {}).get("json_pointer")
                if isinstance(block.metadata.get("mineru_source"), dict) else None
            )
            notices_by_block[block_id] = MissingAssetNotice(
                block_id=block_id,
                object_kind="table",
                source_pointer=source_pointer,
                page_index=block.page_index,
                reason="render_failed",
            )

    candidate.metadata.missing_asset_notices = list(notices_by_block.values())
    if matched_fragments:
        candidate.metadata.table_structure_reviews = list(reviews_by_pointer.values())
        candidate.metadata.pdf_value_column_unresolved = tuple(
            item for item in candidate.metadata.pdf_value_column_unresolved
            if item.fragment_id not in degraded_fids
        )

    removed_bindings = [
        binding for binding in candidate.metadata.table_placeholders
        if binding.fragment_id in degraded_fids or binding.owner_block_id in target_id_set
    ]
    if removed_bindings:
        removed_ids = {binding.fragment_id for binding in removed_bindings}
        candidate.metadata.table_placeholders = [
            binding for binding in candidate.metadata.table_placeholders
            if binding.fragment_id not in removed_ids and binding.owner_block_id not in target_id_set
        ]
        if not candidate.metadata.table_placeholders:
            candidate.metadata.table_placeholders_version = None
        retained_assets = {binding.asset_ref for binding in candidate.metadata.table_placeholders}
        dropped_assets = {
            binding.asset_ref for binding in removed_bindings
            if binding.asset_ref.startswith("table-placeholder:") and binding.asset_ref not in retained_assets
        }
        if dropped_assets:
            candidate.assets = [asset for asset in candidate.assets if asset.id not in dropped_assets]


def _degrade_image_blocks_to_missing_notice(candidate: DocumentIR, target_block_ids: list[str]) -> None:
    """将目标图片块统一转为可见缺失提示并去重登记，不修改同页正文。"""
    blocks_by_id = {block.id: block for block in candidate.blocks}
    existing_notice_ids = {notice.block_id for notice in candidate.metadata.missing_asset_notices}
    for target_block_id in target_block_ids:
        block = blocks_by_id[target_block_id]
        source_pointer = (
            block.metadata.get("mineru_source", {}).get("json_pointer")
            if isinstance(block.metadata.get("mineru_source"), dict) else None
        )
        block.asset_ref = None
        block.metadata["missing_asset_notice"] = True
        if block.id not in existing_notice_ids:
            candidate.metadata.missing_asset_notices.append(
                MissingAssetNotice(
                    block_id=block.id,
                    object_kind="image",
                    source_pointer=source_pointer,
                    page_index=block.page_index,
                    reason="render_failed",
                )
            )
            existing_notice_ids.add(block.id)


def _count_recoverable_render_objects(document_ir: DocumentIR) -> int:
    """统计文档内尚未降级的可见正文表/图数量，用于动态计算写期对象降级轮数上限。"""
    count = 0
    for block in document_ir.blocks:
        if not is_visible_body_block(block) or TABLE_FIGURE_FIELD in block.metadata:
            continue
        if block.type == "table" and not _is_table_block_already_missing_notice(block):
            count += 1
        elif block.type == "image" and block.metadata.get("missing_asset_notice") is not True:
            count += 1
    return count


def _sha256_bytes(content: bytes | None) -> str | None:
    if content is None:
        return None
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


def _sha256_file_or_bytes(content: bytes | None, path: Path | None) -> str | None:
    if content is not None:
        return _sha256_bytes(content)
    if path is None:
        return None
    return _sha256_bytes(path.read_bytes())


def build_result_artifact_identity_key(
    *,
    job: DocumentJobRecord,
    ir_file: DocumentFileRecord,
    template_selection: TemplateVersionSelection,
    render_resources: MaterializedRenderResources | None,
    subscript_config_path: Path | None,
    logo_content: bytes | None,
    layout_strategy: str,
    wide_table_landscape_enabled: bool,
    image_budget: Any,
    resources_publishable: bool,
    legacy_internal_only: bool,
    renderer_implementation_sha256: str | None = None,
) -> str:
    """计算与代次、IR、实际物化模板/规则/Logo 字节、版式参数及渲染器实现强绑定的候选产物身份键。"""

    template_docx_sha256 = _sha256_file_or_bytes(
        render_resources.template_content if render_resources is not None else None,
        template_selection.template_path,
    )
    layout_config_sha256 = _sha256_file_or_bytes(
        render_resources.layout_config_content if render_resources is not None else None,
        template_selection.layout_config_path,
    )
    effective_subscript_path = (
        subscript_config_path
        if subscript_config_path is not None and subscript_config_path.is_file()
        else None
    )
    symbol_rules_sha256 = _sha256_file_or_bytes(
        render_resources.subscript_content if render_resources is not None else None,
        effective_subscript_path,
    )
    budget_payload = (
        asdict(image_budget)
        if hasattr(image_budget, "__dataclass_fields__")
        else image_budget
    )
    impl_sha256 = (
        renderer_implementation_sha256
        if renderer_implementation_sha256 is not None
        else renderer_implementation_identity()["implementation_sha256"]
    )
    payload = {
        "schema_version": "result-artifact-identity/v1",
        "job_id": job.id,
        "generation": job.retry_count,
        "document_ir_file_id": ir_file.id,
        "document_ir_sha256": ir_file.checksum_sha256,
        "template_version_id": template_selection.template_version_id,
        "template_docx_sha256": template_docx_sha256,
        "layout_config_sha256": layout_config_sha256,
        "expected_layout_config_sha256": job.request_snapshot.get("template_layout_config_sha256"),
        "symbol_rules_sha256": symbol_rules_sha256,
        "logo_sha256": _sha256_bytes(logo_content),
        "layout_strategy": layout_strategy,
        "wide_table_landscape_enabled": bool(wide_table_landscape_enabled),
        "image_budget": budget_payload,
        "resources_publishable": bool(resources_publishable),
        "legacy_internal_only": bool(legacy_internal_only),
        "renderer_implementation_sha256": impl_sha256,
    }
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


class WordRenderExecution:
    """Word 渲染执行：由 DocumentJobExecutionService 构造并持有，负责渲染编排与页面降级。

    任务级状态推进与事件记录统一经注入的 DocumentJobLifecycle 完成；settings、job_repository 等共用依赖
    与宿主引用同一对象，在构造时显式注入。

    占位图来源核验由 ``placeholders``（RenderPlaceholderSource）负责；结果身份认证与上传收尾由
    ``results``（WordResultFinalizer）负责。宿主只调用 render_and_save_word 与 placeholders.load_source。
    """

    def __init__(
        self,
        *,
        settings: Settings,
        job_repository: DocumentJobRepositoryProtocol,
        file_repository: DocumentFileRepositoryProtocol,
        file_service: FileUploadService,
        document_ir_service: MinerUToDocumentIRService,
        job_resource_snapshot_service: JobResourceSnapshotService | None,
        lifecycle: DocumentJobLifecycle,
        template_read_service: Any,
        word_renderer: DocumentIRWordRenderer,
        word_preview_service: DocumentJobPreviewService,
    ) -> None:
        self.settings = settings
        self.job_repository = job_repository
        self.file_repository = file_repository
        self.file_service = file_service
        self.document_ir_service = document_ir_service
        self.job_resource_snapshot_service = job_resource_snapshot_service
        self.lifecycle = lifecycle
        self.template_read_service = template_read_service
        self.word_renderer = word_renderer
        self.logger = logging.getLogger("business")
        self.placeholders = RenderPlaceholderSource(
            job_repository=job_repository, file_repository=file_repository, file_service=file_service)
        self.results = WordResultFinalizer(
            job_repository=job_repository, file_repository=file_repository, file_service=file_service,
            lifecycle=lifecycle, word_preview_service=word_preview_service, placeholders=self.placeholders)

    def _resolve_render_resources(
        self, job: DocumentJobRecord,
    ) -> tuple[TemplateVersionSelection, MaterializedRenderResources | None]:
        raw = job.request_snapshot.get("resources")
        if raw is None:
            return self.template_read_service.resolve_template_version(job.template_version_id), None
        if not isinstance(raw, dict):
            raise JobResourceSnapshotError("任务资源快照格式非法。", category="conflict")
        service = self.job_resource_snapshot_service
        if service is None:
            raise JobResourceSnapshotError(
                "当前 Worker 无法认证任务资源快照。", category="service_unavailable", code="resource_snapshot_unavailable",
            )
        try:
            # 渲染只需要模板和格式规则；direct 的历史惰性翻译字段不参与。
            snapshot = JobResourceSnapshot.model_validate({
                key: raw[key] for key in ("template", "term_rule_set", "term_rule_department_id") if key in raw
            })
        except ValueError:
            raise JobResourceSnapshotError("任务资源快照格式非法。", category="conflict") from None
        template = snapshot.template
        if template is None:
            raise JobResourceSnapshotError(
                "任务资源快照缺少模板版本。", category="conflict", code="resource_snapshot_missing_template",
            )
        if (
            not template.version.isdecimal() or job.template_version_id != f"{template.resource_id}@{template.version}"
        ):
            raise JobResourceSnapshotError(
                "任务模板版本与绑定资源不一致。", category="conflict", code="resource_snapshot_template_version_mismatch",
            )
        resources = service.materialize_render_resources(snapshot, build_job_paths(self.settings.data_path, job.id))
        return TemplateVersionSelection(
            template_id=template.resource_id,
            version=int(template.version),
            template_version_id=job.template_version_id,
            template_path=resources.template_path,
            layout_config_path=resources.layout_config_path,
            render_policy={},
        ), resources

    def _resolve_logo_content(
        self,
        job: DocumentJobRecord,
        document_ir: DocumentIR,
        template_selection: TemplateVersionSelection,
        render_resources: MaterializedRenderResources | None,
        verified_inputs: RenderResourceInputs | None,
        *,
        layout_strategy: str,
        wide_table_landscape_enabled: bool,
        image_budget: Any,
    ) -> bytes | None:
        """按与正式渲染一致的规则读取页眉 Logo 字节，供候选身份键计算复用。"""

        load_resources = getattr(self.word_renderer, "load_template_resources", None)
        if not callable(load_resources):
            return None
        try:
            options = DocumentIRRenderOptions(
                subscript_config_path=(
                    render_resources.subscript_config_path
                    if render_resources is not None else self.settings.subscript_config_path
                ),
                document_language=document_ir.metadata.document_language,
                template_version_id=template_selection.template_version_id,
                resource_inputs=verified_inputs,
                layout_asset_dir=render_resources.layout_asset_dir if render_resources is not None else None,
                expected_layout_config_sha256=job.request_snapshot.get("template_layout_config_sha256"),
                layout_strategy=layout_strategy,
                wide_table_landscape_enabled=wide_table_landscape_enabled,
                image_budget=image_budget,
            )
            _, logo_path = load_resources(
                document_ir,
                template_selection.layout_config_path,
                options,
                content=(
                    render_resources.layout_config_content
                    if render_resources is not None else None
                ),
            )
        except Exception:
            return None
        if logo_path is not None and logo_path.exists():
            # 磁盘 Logo 读取异常向上抛出，促使外层跳过复用而非误算 logo_sha256=None。
            return logo_path.read_bytes()
        return None

    def _compute_result_artifact_identity_key(
        self,
        *,
        job: DocumentJobRecord,
        ir_file: DocumentFileRecord,
        template_selection: TemplateVersionSelection,
        render_resources: MaterializedRenderResources | None,
        logo_content: bytes | None,
        layout_strategy: str,
        wide_table_landscape_enabled: bool,
        image_budget: Any,
        resources_publishable: bool,
        legacy_internal_only: bool,
    ) -> str | None:
        """在全部物化输入可读时计算候选身份键；任一磁盘输入不可读时返回 None 跳过复用。"""

        subscript_config_path = (
            render_resources.subscript_config_path
            if render_resources is not None else self.settings.subscript_config_path
        )
        try:
            return build_result_artifact_identity_key(
                job=job,
                ir_file=ir_file,
                template_selection=template_selection,
                render_resources=render_resources,
                subscript_config_path=subscript_config_path,
                logo_content=logo_content,
                layout_strategy=layout_strategy,
                wide_table_landscape_enabled=wide_table_landscape_enabled,
                image_budget=image_budget,
                resources_publishable=resources_publishable,
                legacy_internal_only=legacy_internal_only,
            )
        except OSError:
            return None

    def _list_unmaterialized_result_candidates(self, job: DocumentJobRecord) -> list[DocumentFileRecord]:
        """仅按 job_id + generated_word 窄查询读取同代未物化候选记录，禁止全表扫描。"""

        if job.document_ir_file_id is None:
            return []
        list_for_job = getattr(self.file_repository, "list_document_files_for_job", None)
        job_files = (
            list_for_job(job.id, file_types=("generated_word",))
            if callable(list_for_job)
            else self.file_repository.list_document_files()
        )
        candidates = [
            record
            for record in job_files
            if (record.tenant_id, record.company_id, record.job_id) == (job.tenant_id, job.company_id, job.id)
            and record.status == "pending_upload"
            and record.deletion_claim is None
            and is_result_candidate(record)
            and type(record.metadata.get("retry_count")) is int
            and record.metadata["retry_count"] == job.retry_count
            and record.metadata.get("document_ir_file_id") == job.document_ir_file_id
            and isinstance(record.metadata.get("artifact_identity_key"), str)
            and bool(record.metadata["artifact_identity_key"])
        ]
        candidates.sort(key=lambda item: (item.created_at, item.id), reverse=True)
        return candidates

    def _select_verified_reusable_candidate(
        self,
        job: DocumentJobRecord,
        candidates: list[DocumentFileRecord],
        *,
        ir_file: DocumentFileRecord,
        template_selection: TemplateVersionSelection,
        expected_identity_key: str,
    ) -> DocumentFileRecord | None:
        """执行 6 步完整核验门禁，仅当物理对象、渲染完整性、表格证据、发布溯源与绑定声明全部通过时返回复用候选。"""

        current_renderer = renderer_implementation_identity()
        for candidate in candidates:
            if candidate.metadata.get("artifact_identity_key") != expected_identity_key:
                continue
            try:
                # 1) 物理对象完整性 + 真实存储 ETag 提取（拒绝已过期/预留删除/字节篡改/缺 ETag）
                etag = self.file_service.verify_result_candidate_object(candidate)
                if not etag:
                    continue
                verified_candidate = candidate.model_copy(update={"status": "uploaded", "etag": etag})
                # 2) 模板版本与质量证据必备字段校验
                if verified_candidate.metadata.get("template_version_id") != template_selection.template_version_id:
                    continue
                if (
                    not isinstance(verified_candidate.metadata.get("docx_quality"), dict)
                    or not isinstance(verified_candidate.metadata.get("source_integrity"), dict)
                    or not isinstance(verified_candidate.metadata.get("blocking_quality_flags"), list)
                ):
                    continue
                # 3) 渲染器完整性校验
                ensure_renderer_integrity(verified_candidate.metadata)
                # 4) 表格证据实物与声明双侧核验（严格要求非 None，拒绝缺 evidence 的半成品）
                verified_report = verify_report(
                    job,
                    verified_candidate,
                    file_repository=self.file_repository,
                    file_service=self.file_service,
                    job_repository=self.job_repository,
                )
                if verified_report is None:
                    continue
                # 5) 私有 publication provenance 实物完整性与绑定一致性校验
                provenance_file_id = verified_candidate.metadata.get("publication_provenance_file_id")
                if not isinstance(provenance_file_id, str) or not provenance_file_id:
                    continue
                _, provenance_payload = read_private_provenance(
                    provenance_file_id,
                    job,
                    file_repository=self.file_repository,
                    file_service=self.file_service,
                )
                if (
                    provenance_payload.get("schema_version") != "publication-render/v1"
                    or provenance_payload.get("document_ir_file_id") != ir_file.id
                    or provenance_payload.get("document_ir_sha256") != ir_file.checksum_sha256
                    or provenance_payload.get("result_sha256") != verified_candidate.checksum_sha256
                    or provenance_payload.get("renderer") != current_renderer
                ):
                    continue
                # 6) 候选绑定声明闭合校验
                validate_candidate_binding(job, verified_candidate)
                return verified_candidate
            except Exception:
                continue
        return None

    def render_and_save_word(self, job: DocumentJobRecord, *, trace_id: str | None) -> DocumentJobRecord:
        current = self.job_repository.get_document_job(job.id) or job
        if current.retry_count != job.retry_count or current.status != "running":
            return current
        job = current
        if job.prepared_result is not None:
            return self.results.finish_prepared_result(job, trace_id=trace_id)

        validating_legacy = False
        finish_prepared_after_lease: DocumentJobRecord | None = None
        finish_selected_after_lease: DocumentJobRecord | None = None
        with StageLeaseGuard(
            self.job_repository,
            job,
            allowed_stages={"rendering", "quality_checking", "uploading"},
            subphase="rendering",
            ttl_seconds=self.settings.document_job_stage_lease_seconds,
            renew_interval_seconds=self.settings.document_job_stage_lease_renew_interval_seconds,
            trace_id=trace_id,
        ) as lease_guard:
            if not lease_guard.acquired:
                latest = lease_guard.job
                if (
                    latest.status == "running"
                    and latest.retry_count == job.retry_count
                    and latest.prepared_result is not None
                ):
                    finish_prepared_after_lease = latest
                else:
                    return latest
            else:
                job = lease_guard.job
                attempt = job
                lease_token = lease_guard.lease_token
                if lease_guard.should_abort():
                    return self.job_repository.get_document_job(job.id) or job
                if job.prepared_result is not None:
                    finish_prepared_after_lease = job
                else:
                    try:
                        # 明确历史指针优先保留；legacy 扫描必须唯一且可验证。
                        if job.stage != "quality_checking":
                            validating_legacy = True
                            existing_result = self.results.get_existing_result_file(job)
                            validating_legacy = False
                            if existing_result is not None:
                                uploading = self.job_repository.update_document_job_if_current(
                                    job.id,
                                    allowed_statuses={"running"},
                                    allowed_stages={"rendering", "uploading"},
                                    expected_retry_count=job.retry_count,
                                    expected_document_ir_file_id=job.document_ir_file_id,
                                    expected_stage_lease_token=lease_token,
                                    require_no_prepared_result=True,
                                    keep_stage_lease=True,
                                    stage="uploading",
                                    updated_at=utc_now(),
                                )
                                if uploading is None:
                                    finish_selected_after_lease = job
                                elif job.result_file_id is not None:
                                    attempt = uploading
                                    completed = self.lifecycle.mark_succeeded(
                                        uploading,
                                        trace_id=trace_id,
                                        expected_stage_lease_token=lease_token,
                                    )
                                    if completed.status == "succeeded":
                                        lease_guard.mark_released()
                                    return completed
                                else:
                                    prepared = self.job_repository.prepare_document_job_result(
                                        job.id,
                                        expected_retry_count=job.retry_count,
                                        expected_document_ir_file_id=job.document_ir_file_id,
                                        expected_stage_lease_token=lease_token,
                                        candidate=existing_result,
                                    )
                                    if prepared is None:
                                        finish_selected_after_lease = job
                                    else:
                                        lease_guard.mark_released()
                                        finish_prepared_after_lease = prepared
                        if finish_prepared_after_lease is None and finish_selected_after_lease is None:
                            result_job, outcome = self._render_and_prepare_new_result(
                                job,
                                trace_id=trace_id,
                                lease_guard=lease_guard,
                            )
                            if outcome == "prepared":
                                finish_prepared_after_lease = result_job
                            elif outcome == "finish_selected":
                                finish_selected_after_lease = result_job
                            else:
                                return result_job
                    except SoftTimeLimitExceeded:
                        timed_out = self.lifecycle.mark_timed_out(
                            attempt,
                            trace_id=trace_id,
                            expected_stage_lease_token=lease_token,
                        )
                        if timed_out.status == "failed":
                            lease_guard.mark_released()
                        if (
                            timed_out.status == "running"
                            and timed_out.retry_count == attempt.retry_count
                            and timed_out.prepared_result is not None
                        ):
                            finish_prepared_after_lease = timed_out
                        else:
                            return timed_out
                    except Exception as exc:
                        failed_stage, error_code, unexpected_log_stage = failure_policy.render_failure(
                            exc, attempt.stage, validating_legacy=validating_legacy,
                        )
                        if unexpected_log_stage is not None:
                            self.logger.exception(
                                "[trace_id=%s job_id=%s stage=%s status=unexpected_error]",
                                trace_id,
                                job.id,
                                unexpected_log_stage,
                            )
                        failed = self.lifecycle.mark_failed(
                            attempt,
                            failed_stage=failed_stage,
                            error_code=error_code,
                            error_message=failure_policy.worker_failure_message(exc),
                            trace_id=trace_id,
                            expected_stage_lease_token=lease_token,
                            failure_evidence=failure_policy.worker_failure_evidence(exc),
                        )
                        if failed.status == "failed":
                            lease_guard.mark_released()
                        if (
                            failed.status == "running"
                            and failed.retry_count == attempt.retry_count
                            and failed.prepared_result is not None
                        ):
                            finish_prepared_after_lease = failed
                        else:
                            return failed
        # 已选定 prepared_result 的最终收尾在退出 StageLeaseGuard 与渲染 try/except 后执行，避免最终 DB 抖动触发二次完整验件。
        if finish_prepared_after_lease is not None:
            return self.results.finish_prepared_result(finish_prepared_after_lease, trace_id=trace_id)
        if finish_selected_after_lease is not None:
            return self.results.finish_selected_or_current(finish_selected_after_lease, trace_id=trace_id)
        return self.job_repository.get_document_job(job.id) or job

    def _load_render_inputs(
        self, job: DocumentJobRecord,
    ) -> tuple[
        DocumentFileRecord,
        bytes,
        DocumentIR,
        TemplateVersionSelection,
        MaterializedRenderResources | None,
        RenderResourceInputs | None,
        str,
        bool,
        Any,
        bool,
        bool,
        bytes | None,
    ]:
        ir_file = self.results.get_document_ir_file(job)
        try:
            ir_bytes = self.file_service.read_file_content(ir_file)
            document_ir = DocumentIR.model_validate_json(ir_bytes)
        except ValueError:
            raise TablePlaceholderError("table_placeholder_integrity_failed") from None
        template_selection, render_resources = self._resolve_render_resources(job)
        verified_inputs = (
            RenderResourceInputs(
                template_docx=render_resources.template_content,
                template_config=render_resources.layout_config_content,
                symbol_rules=render_resources.subscript_content,
            )
            if render_resources is not None else None
        )
        layout_strategy = normalize_layout_strategy(job.request_snapshot.get("layout_strategy"))
        wide_table_landscape_enabled = bool(job.request_snapshot.get("wide_table_landscape_enabled", False))
        image_budget = self.settings.image_resource_budget()
        resources_publishable = render_resources is not None and render_resources.publishable
        legacy_internal_only = (
            template_selection.layout_config_path is None
            or (render_resources is not None and render_resources.legacy_internal_only)
        )
        logo_content = self._resolve_logo_content(
            job,
            document_ir,
            template_selection,
            render_resources,
            verified_inputs,
            layout_strategy=layout_strategy,
            wide_table_landscape_enabled=wide_table_landscape_enabled,
            image_budget=image_budget,
        )
        return (
            ir_file,
            ir_bytes,
            document_ir,
            template_selection,
            render_resources,
            verified_inputs,
            layout_strategy,
            wide_table_landscape_enabled,
            image_budget,
            resources_publishable,
            legacy_internal_only,
            logo_content,
        )

    def _render_and_prepare_new_result(
        self,
        job: DocumentJobRecord,
        *,
        trace_id: str | None,
        lease_guard: StageLeaseGuard,
    ) -> tuple[DocumentJobRecord, str]:
        attempt = job
        lease_token = lease_guard.lease_token
        if lease_guard.should_abort():
            return self.job_repository.get_document_job(job.id) or job, "done"
        try:
            # 在 recovery_from 回退前优先核验既有未物化候选，命中则跳过重渲染且不发虚假回退事件。
            preloaded_inputs = None
            raw_candidates = self._list_unmaterialized_result_candidates(job)
            if raw_candidates:
                try:
                    preloaded_inputs = self._load_render_inputs(job)
                except SoftTimeLimitExceeded:
                    raise
                except Exception:
                    # 输入读取/资源异常交由后续标准回退路径按原阶段合同分类失败。
                    preloaded_inputs = None
                if preloaded_inputs is not None:
                    (
                        ir_file,
                        ir_bytes,
                        document_ir,
                        template_selection,
                        render_resources,
                        verified_inputs,
                        layout_strategy,
                        wide_table_landscape_enabled,
                        image_budget,
                        resources_publishable,
                        legacy_internal_only,
                        logo_content,
                    ) = preloaded_inputs
                    expected_identity_key = self._compute_result_artifact_identity_key(
                        job=job,
                        ir_file=ir_file,
                        template_selection=template_selection,
                        render_resources=render_resources,
                        logo_content=logo_content,
                        layout_strategy=layout_strategy,
                        wide_table_landscape_enabled=wide_table_landscape_enabled,
                        image_budget=image_budget,
                        resources_publishable=resources_publishable,
                        legacy_internal_only=legacy_internal_only,
                    )
                    if expected_identity_key is not None:
                        reused_candidate = self._select_verified_reusable_candidate(
                            job,
                            raw_candidates,
                            ir_file=ir_file,
                            template_selection=template_selection,
                            expected_identity_key=expected_identity_key,
                        )
                        if reused_candidate is not None:
                            if lease_guard.should_abort():
                                return attempt, ("finish_selected" if lease_guard.lease_lost.is_set() else "done")
                            uploading = job
                            if job.stage != "uploading":
                                uploading = self.job_repository.update_document_job_if_current(
                                    job.id,
                                    allowed_statuses={"running"},
                                    allowed_stages={job.stage},
                                    expected_retry_count=job.retry_count,
                                    expected_document_ir_file_id=ir_file.id,
                                    expected_stage_lease_token=lease_token,
                                    require_no_prepared_result=True,
                                    keep_stage_lease=True,
                                    pending_events=lambda updated_job: (
                                        self.lifecycle.build_event(
                                            updated_job,
                                            event_type="stage_started",
                                            stage="uploading",
                                            message="已复核既有 Word 候选产物，跳过重复渲染并进入上传选定。",
                                            payload={
                                                "document_ir_file_id": ir_file.id,
                                                "template_version_id": template_selection.template_version_id,
                                                "reused_result_candidate_file_id": reused_candidate.id,
                                            },
                                            trace_id=trace_id,
                                        ),
                                    ),
                                    stage="uploading",
                                    progress=max(job.progress, 85),
                                    template_version_id=template_selection.template_version_id,
                                    updated_at=utc_now(),
                                )
                                if uploading is None:
                                    return job, "finish_selected"
                                attempt = uploading
                            self.logger.info(
                                "[trace_id=%s job_id=%s stage=uploading candidate_file_id=%s] 已复核既有 Word 候选产物，跳过重复渲染。",
                                trace_id,
                                uploading.id,
                                reused_candidate.id,
                            )
                            try:
                                prepared = self.job_repository.prepare_document_job_result(
                                    uploading.id,
                                    expected_retry_count=uploading.retry_count,
                                    expected_document_ir_file_id=ir_file.id,
                                    expected_stage_lease_token=lease_token,
                                    candidate=reused_candidate,
                                )
                            except (ValueError, TableEvidenceError) as reuse_exc:
                                # 候选在 6 步核验与锁内选定窗口间临期失效时 fail-closed 回退标准重渲染，不直接判任务失败。
                                self.logger.info(
                                    "[trace_id=%s job_id=%s stage=uploading candidate_file_id=%s error_type=%s] 候选复用提交前失效，回退标准重新渲染。",
                                    trace_id,
                                    uploading.id,
                                    reused_candidate.id,
                                    type(reuse_exc).__name__,
                                )
                                job = uploading
                                attempt = uploading
                            else:
                                if prepared is None:
                                    return uploading, "finish_selected"
                                lease_guard.mark_released()
                                return prepared, "prepared"

            recovery_from = job.stage if job.stage in {"quality_checking", "uploading"} else None
            rendering = job
            if recovery_from is not None:
                rendering = self.job_repository.update_document_job_if_current(
                    job.id,
                    allowed_statuses={"running"},
                    allowed_stages={recovery_from},
                    expected_retry_count=job.retry_count,
                    expected_document_ir_file_id=job.document_ir_file_id,
                    expected_stage_lease_token=lease_token,
                    require_no_prepared_result=True,
                    keep_stage_lease=True,
                    pending_events=lambda updated_job: (
                        self.lifecycle.build_event(
                            updated_job,
                            event_type="stage_started",
                            stage="rendering",
                            message="内存中的 Word 内容已丢失，重新渲染并校验。",
                            payload={
                                "document_ir_file_id": updated_job.document_ir_file_id,
                                "template_version_id": updated_job.template_version_id,
                                "recovery_from": recovery_from,
                            },
                            trace_id=trace_id,
                        ),
                    ),
                    stage="rendering",
                    updated_at=utc_now(),
                )
                if rendering is None:
                    return job, "finish_selected"
                attempt = rendering
            else:
                attempt = rendering
                self.lifecycle.record_event(
                    rendering,
                    event_type="stage_started",
                    stage="rendering",
                    message="Word 渲染已开始。",
                    payload={
                        "document_ir_file_id": rendering.document_ir_file_id,
                        "template_version_id": rendering.template_version_id,
                    },
                    trace_id=trace_id,
                )
            render_started_at = time.perf_counter()

            if preloaded_inputs is not None and preloaded_inputs[0].id == rendering.document_ir_file_id:
                (
                    ir_file,
                    ir_bytes,
                    document_ir,
                    template_selection,
                    render_resources,
                    verified_inputs,
                    layout_strategy,
                    wide_table_landscape_enabled,
                    image_budget,
                    resources_publishable,
                    legacy_internal_only,
                    logo_content,
                ) = preloaded_inputs
            else:
                (
                    ir_file,
                    ir_bytes,
                    document_ir,
                    template_selection,
                    render_resources,
                    verified_inputs,
                    layout_strategy,
                    wide_table_landscape_enabled,
                    image_budget,
                    resources_publishable,
                    legacy_internal_only,
                    logo_content,
                ) = self._load_render_inputs(rendering)

            def render(job: DocumentJobRecord, document: DocumentIR):
                return self.word_renderer.render_to_result(
                    document,
                    template_path=template_selection.template_path,
                    config_path=template_selection.layout_config_path,
                    image_loader=self.placeholders.build_image_loader(job, document),
                    options=DocumentIRRenderOptions(
                        subscript_config_path=(
                            render_resources.subscript_config_path
                            if render_resources is not None else self.settings.subscript_config_path
                        ),
                        document_language=document.metadata.document_language,
                        template_version_id=template_selection.template_version_id,
                        resource_inputs=verified_inputs,
                        layout_asset_dir=render_resources.layout_asset_dir if render_resources is not None else None,
                        expected_layout_config_sha256=job.request_snapshot.get("template_layout_config_sha256"),
                        layout_strategy=layout_strategy,
                        wide_table_landscape_enabled=wide_table_landscape_enabled,
                        image_budget=image_budget,
                    ),
                )

            degradation_deadline = render_started_at + self.settings.render_degradation_time_budget_seconds
            # 阶段一（单遍只读对象预检）：单栏策略开启降级时一次性收敛全部可预测坏表/坏图，单跳写 IR 并单次正式渲染。
            if (
                is_single_column_strategy(layout_strategy)
                and self.settings.render_degradation_max_attempts > 0
                and document_ir.metadata.legacy_value_column_replay is None
            ):
                preflight = preflight_single_column_render_objects(
                    document_ir,
                    layout_strategy=layout_strategy,
                    image_loader=self.placeholders.build_image_loader(rendering, document_ir),
                    deadline_monotonic=degradation_deadline,
                    image_budget=image_budget,
                )
                if preflight.has_degradations and not preflight.budget_exceeded:
                    if not lease_guard.ensure_lease_active():
                        return rendering, ("finish_selected" if lease_guard.lease_lost.is_set() else "done")
                    all_preflight_ids = [*preflight.table_block_ids, *preflight.image_block_ids]
                    preflight_context = {
                        "operation_kind": "table_plan" if preflight.table_block_ids else "block",
                        "reason_code": "table_render_failed" if preflight.table_block_ids else "image_decode_failed",
                        "block_ids": all_preflight_ids[:20],
                    }
                    degraded = self._commit_object_degradation(
                        rendering,
                        ir_file,
                        document_ir,
                        table_block_ids=list(preflight.table_block_ids),
                        image_block_ids=list(preflight.image_block_ids),
                        failure_context=preflight_context,
                        trace_id=trace_id,
                        preflight_batch=True,
                        expected_stage_lease_token=lease_token,
                    )
                    if isinstance(degraded, DocumentJobRecord):
                        return degraded, "finish_selected"
                    if degraded is not None:
                        rendering, ir_file, ir_bytes, document_ir = degraded
                        attempt = rendering

            # 阶段二（正式写入 + 动态有界写期兜底）：对象级上限按剩余候选对象数动态放大并受硬上限与耗时预算约束。
            recoverable_object_count = _count_recoverable_render_objects(document_ir)
            object_max_rounds = (
                0
                if self.settings.render_degradation_max_attempts == 0
                else min(
                    max(self.settings.render_degradation_max_attempts, recoverable_object_count),
                    self.settings.render_object_degradation_max_rounds,
                )
            )
            page_max_rounds = self.settings.render_degradation_max_attempts
            object_degradation_rounds = 0
            page_degradation_rounds = 0
            while True:
                if not lease_guard.ensure_lease_active():
                    return rendering, ("finish_selected" if lease_guard.lease_lost.is_set() else "done")
                try:
                    render_result = render(rendering, document_ir)
                    break
                except SoftTimeLimitExceeded:
                    raise
                except Exception as exc:
                    if time.perf_counter() > degradation_deadline:
                        raise
                    degraded = None
                    used_object_degradation = False
                    if is_single_column_strategy(layout_strategy) and object_degradation_rounds < object_max_rounds:
                        degraded = self._degrade_render_failure_object(
                            rendering,
                            ir_file,
                            document_ir,
                            exc,
                            trace_id=trace_id,
                            expected_stage_lease_token=lease_token,
                        )
                        used_object_degradation = degraded is not None
                    if degraded is None and page_degradation_rounds < page_max_rounds:
                        degraded = self._degrade_render_failure_page(
                            rendering,
                            ir_file,
                            document_ir,
                            exc,
                            trace_id=trace_id,
                            expected_stage_lease_token=lease_token,
                        )
                    if degraded is None:
                        raise
                    if isinstance(degraded, DocumentJobRecord):
                        return degraded, "finish_selected"
                    # 降级后的新 IR 已成为任务权威指针；后续失败基于它继续判断，不回到旧 IR。
                    rendering, ir_file, ir_bytes, document_ir = degraded
                    attempt = rendering
                    if used_object_degradation:
                        object_degradation_rounds += 1
                    else:
                        page_degradation_rounds += 1
            if verified_inputs is not None and (
                render_result.resource_inputs is None
                or replace(render_result.resource_inputs, logo=None) != verified_inputs
            ):
                raise JobResourceSnapshotError("渲染未使用本次认证的任务资源。", category="conflict")
            if lease_guard.should_abort():
                return rendering, ("finish_selected" if lease_guard.lease_lost.is_set() else "done")
            layout_plan = build_layout_plan(document_ir, layout_strategy=layout_strategy)
            word_content = render_result.content
            render_duration_ms = int((time.perf_counter() - render_started_at) * 1000)
            checking = self.job_repository.update_document_job_if_current(
                rendering.id,
                allowed_statuses={"running"},
                allowed_stages={"rendering"},
                expected_retry_count=rendering.retry_count,
                expected_document_ir_file_id=rendering.document_ir_file_id,
                expected_stage_lease_token=lease_token,
                require_no_prepared_result=True,
                keep_stage_lease=True,
                pending_events=lambda updated_job: (
                    self.lifecycle.build_event(
                        updated_job,
                        event_type="stage_succeeded",
                        stage="rendering",
                        message="Word 渲染已完成。",
                        payload={
                            "document_ir_file_id": ir_file.id,
                            "template_version_id": template_selection.template_version_id,
                            "block_count": len(document_ir.blocks),
                        },
                        trace_id=trace_id,
                        duration_ms=render_duration_ms,
                    ),
                    self.lifecycle.build_event(
                        updated_job,
                        event_type="stage_started",
                        stage="quality_checking",
                        message="Word 文档质量检查已开始。",
                        payload={"document_ir_file_id": ir_file.id},
                        trace_id=trace_id,
                    ),
                ),
                status="running",
                stage="quality_checking",
                progress=max(rendering.progress, 80),
                template_version_id=template_selection.template_version_id,
                updated_at=utc_now(),
            )
            if checking is None:
                return rendering, "finish_selected"
            attempt = checking
            quality_started_at = time.perf_counter()
            try:
                renderer_metadata = build_renderer_evidence(
                    document_ir, word_content, layout_plan, render_result=render_result, formula_report=render_result.formula_report,
                    image_layout_report=render_result.image_layout_report,
                    renderer_content_contract_version=render_result.renderer_content_contract_version,
                    formula_source_coverage=render_result.formula_source_coverage,
                    expected_template_version_id=template_selection.template_version_id,
                    expected_generation_policy=image_evidence.IMAGE_GENERATION_POLICY,
                )
                ensure_renderer_integrity(renderer_metadata)
            except SoftTimeLimitExceeded:
                raise
            except Exception as exc:
                failed = self.lifecycle.mark_failed(
                    checking,
                    failed_stage="quality_checking",
                    error_code="render_failed",
                    error_message=failure_policy.worker_failure_message(exc),
                    trace_id=trace_id,
                    expected_stage_lease_token=lease_token,
                    failure_evidence=failure_policy.worker_failure_evidence(exc),
                    duration_ms=int((time.perf_counter() - quality_started_at) * 1000),
                )
                if failed.status == "failed":
                    lease_guard.mark_released()
                if failed.status == "running" and failed.retry_count == checking.retry_count and failed.prepared_result is not None:
                    return failed, "prepared"
                return failed, "done"
            quality_duration_ms = int((time.perf_counter() - quality_started_at) * 1000)
            if lease_guard.should_abort():
                return checking, ("finish_selected" if lease_guard.lease_lost.is_set() else "done")
            uploading = self.job_repository.update_document_job_if_current(
                checking.id,
                allowed_statuses={"running"},
                allowed_stages={"quality_checking"},
                expected_retry_count=checking.retry_count,
                expected_document_ir_file_id=checking.document_ir_file_id,
                expected_stage_lease_token=lease_token,
                require_no_prepared_result=True,
                keep_stage_lease=True,
                pending_events=lambda updated_job: (
                    self.lifecycle.build_event(
                        updated_job,
                        event_type="stage_succeeded",
                        stage="quality_checking",
                        message="Word 文档质量检查已通过。",
                        payload={"document_ir_file_id": ir_file.id, **build_renderer_event_summary(renderer_metadata)},
                        trace_id=trace_id,
                        duration_ms=quality_duration_ms,
                    ),
                    self.lifecycle.build_event(
                        updated_job,
                        event_type="stage_started",
                        stage="uploading",
                        message="生成 Word 上传登记已开始。",
                        payload={"template_version_id": template_selection.template_version_id},
                        trace_id=trace_id,
                    ),
                ),
                stage="uploading",
                progress=max(checking.progress, 85),
                updated_at=utc_now(),
            )
            if uploading is None:
                return checking, "finish_selected"
            attempt = uploading
            if not lease_guard.ensure_lease_active():
                return uploading, ("finish_selected" if lease_guard.lease_lost.is_set() else "done")
            renderer_metadata, preparation = save_report(uploading, ir_file, ir_bytes, renderer_metadata, self.file_service)
            publication_provenance = capture_render_publication_provenance(
                uploading, ir_file, render_result,
                resources_publishable=resources_publishable,
                legacy_internal_only=legacy_internal_only,
                file_service=self.file_service,
            )
            renderer_metadata["publication_provenance_file_id"] = publication_provenance.id
            # 基于最终生效的 ir_file（可能已经历降级替换）与实际 Logo 字节重新计算产物身份键。
            final_logo_content = (
                render_result.resource_inputs.logo
                if render_result.resource_inputs is not None
                else logo_content
            )
            final_artifact_identity_key = self._compute_result_artifact_identity_key(
                job=uploading,
                ir_file=ir_file,
                template_selection=template_selection,
                render_resources=render_resources,
                logo_content=final_logo_content,
                layout_strategy=layout_strategy,
                wide_table_landscape_enabled=wide_table_landscape_enabled,
                image_budget=image_budget,
                resources_publishable=resources_publishable,
                legacy_internal_only=legacy_internal_only,
            )
            candidate_metadata = {
                "source_file_id": uploading.source_file_id,
                "document_ir_file_id": ir_file.id,
                "template_version_id": template_selection.template_version_id,
                "template_id": template_selection.template_id,
                "template_version": template_selection.version,
                "block_count": len(document_ir.blocks),
                "image_asset_file_ids": uploading.image_asset_file_ids,
                "retry_count": uploading.retry_count,
                **renderer_metadata,
            }
            if final_artifact_identity_key is not None:
                candidate_metadata["artifact_identity_key"] = final_artifact_identity_key
            word_file = self.file_service.register_result_candidate(
                tenant_id=uploading.tenant_id,
                company_id=uploading.company_id,
                job_id=uploading.id,
                created_by=uploading.created_by,
                filename=self._result_filename(uploading),
                content=word_content,
                expires_at=preparation.docx_expires_at,
                metadata=candidate_metadata,
            )
            verify_report(uploading, word_file, file_repository=self.file_repository,
                          file_service=self.file_service, job_repository=self.job_repository)
            prepared = self.job_repository.prepare_document_job_result(
                uploading.id,
                expected_retry_count=uploading.retry_count,
                expected_document_ir_file_id=ir_file.id,
                expected_stage_lease_token=lease_token,
                candidate=word_file,
            )
            if prepared is None:
                return uploading, "finish_selected"
            lease_guard.mark_released()
            return prepared, "prepared"
        except SoftTimeLimitExceeded:
            timed_out = self.lifecycle.mark_timed_out(
                attempt,
                trace_id=trace_id,
                expected_stage_lease_token=lease_token,
            )
            if timed_out.status == "failed":
                lease_guard.mark_released()
            if timed_out.status == "running" and timed_out.retry_count == attempt.retry_count and timed_out.prepared_result is not None:
                return timed_out, "prepared"
            return timed_out, "done"
        except Exception as exc:
            failed_stage, error_code, unexpected_log_stage = failure_policy.render_failure(
                exc, attempt.stage, validating_legacy=False,
            )
            if unexpected_log_stage is not None:
                self.logger.exception(
                    "[trace_id=%s job_id=%s stage=%s status=unexpected_error]",
                    trace_id,
                    job.id,
                    unexpected_log_stage,
                )
            failed = self.lifecycle.mark_failed(
                attempt,
                failed_stage=failed_stage,
                error_code=error_code,
                error_message=failure_policy.worker_failure_message(exc),
                trace_id=trace_id,
                expected_stage_lease_token=lease_token,
                failure_evidence=failure_policy.worker_failure_evidence(exc),
            )
            if failed.status == "failed":
                lease_guard.mark_released()
            if failed.status == "running" and failed.retry_count == attempt.retry_count and failed.prepared_result is not None:
                return failed, "prepared"
            return failed, "done"

    def _degrade_render_failure_object(
        self,
        job: DocumentJobRecord,
        ir_file: DocumentFileRecord,
        document_ir: DocumentIR,
        error: Exception,
        *,
        trace_id: str | None,
        expected_stage_lease_token: str | None = None,
    ) -> tuple[DocumentJobRecord, DocumentFileRecord, bytes, DocumentIR] | DocumentJobRecord | None:
        """单栏对象级容错：支持单块（表/图）及同逻辑表多片段整组转为可见缺失提示并重新渲染。

        同时适用于直转与翻译模式，不拖垮同页正常正文，也不重调上游解析或翻译模型。
        """
        context = failure_policy.worker_failure_evidence(error).get("failure_context")
        # 严格白名单：仅允许受控可恢复内容/排版异常进入对象级降级，内部程序缺陷一律失败关闭。
        if not isinstance(context, dict) or not isinstance(error, RECOVERABLE_OBJECT_RENDER_ERRORS):
            return None
        raw_block_ids = context.get("block_ids") or []
        unique_block_ids = list(dict.fromkeys(
            item for item in raw_block_ids if isinstance(item, str) and item
        ))
        if not unique_block_ids:
            return None
        blocks_by_id = {block.id: block for block in document_ir.blocks}
        if len(unique_block_ids) == 1:
            target_block_id = unique_block_ids[0]
            target_block = blocks_by_id.get(target_block_id)
            if (target_block is None or target_block.type not in {"table", "image"}
                    or TABLE_FIGURE_FIELD in target_block.metadata):
                return None
            if target_block.type == "image" and target_block.metadata.get("missing_asset_notice") is True:
                return None
            if target_block.type == "table" and (
                _is_table_block_already_missing_notice(target_block)
                or document_ir.metadata.legacy_value_column_replay is not None
            ):
                return None
            target_kind = target_block.type
            degrade_block_ids = [target_block_id]
        else:
            # 多块异常仅允许单栏逻辑表且全部成员属于同一 LogicalTableGroup 时整组局部降级。
            if (context.get("operation_kind") != "logical_table"
                    or document_ir.metadata.legacy_value_column_replay is not None):
                return None
            for block_id in unique_block_ids:
                block = blocks_by_id.get(block_id)
                if block is None or block.type != "table" or TABLE_FIGURE_FIELD in block.metadata:
                    return None
            if all(_is_table_block_already_missing_notice(blocks_by_id[block_id]) for block_id in unique_block_ids):
                return None
            group = _find_single_logical_table_group(document_ir, unique_block_ids)
            if group is None:
                return None
            group_member_ids = list(dict.fromkeys(
                bid
                for fragment in group.fragments
                for bid in (fragment.block_id, fragment.render_owner_block_id)
                if bid is not None
            ))
            degrade_block_ids = []
            for member_id in group_member_ids:
                member = blocks_by_id.get(member_id)
                if member is None or member.type != "table" or TABLE_FIGURE_FIELD in member.metadata:
                    return None
                if not _is_table_block_already_missing_notice(member):
                    degrade_block_ids.append(member_id)
            if not degrade_block_ids:
                return None
            target_kind = "table"

        return self._commit_object_degradation(
            job,
            ir_file,
            document_ir,
            table_block_ids=degrade_block_ids if target_kind == "table" else [],
            image_block_ids=degrade_block_ids if target_kind == "image" else [],
            failure_context=context,
            trace_id=trace_id,
            preflight_batch=False,
            expected_stage_lease_token=expected_stage_lease_token,
        )

    def _commit_object_degradation(
        self,
        job: DocumentJobRecord,
        ir_file: DocumentFileRecord,
        document_ir: DocumentIR,
        *,
        table_block_ids: list[str],
        image_block_ids: list[str],
        failure_context: dict[str, Any],
        trace_id: str | None,
        preflight_batch: bool,
        expected_stage_lease_token: str | None = None,
    ) -> tuple[DocumentJobRecord, DocumentFileRecord, bytes, DocumentIR] | DocumentJobRecord | None:
        """统一提交单对象或预检批量对象级降级：单次校验 IR、登记新文件并条件切换指针。"""
        all_block_ids = [*table_block_ids, *image_block_ids]
        if not all_block_ids:
            return None
        try:
            candidate = document_ir.model_copy(deep=True)
            if table_block_ids:
                _degrade_table_blocks_to_missing_notice(candidate, table_block_ids)
            if image_block_ids:
                _degrade_image_blocks_to_missing_notice(candidate, image_block_ids)
            candidate = DocumentIR.model_validate(candidate.model_dump(mode="python"))
        except (TablePlaceholderError, ValueError):
            return None
        ir_content = candidate.model_dump_json(indent=2).encode("utf-8")
        new_ir_file = self.file_service.register_generated_content(
            tenant_id=job.tenant_id, company_id=job.company_id, job_id=job.id, created_by=job.created_by,
            file_type="document_ir", filename=ir_file.original_filename,
            object_version=f"g{job.retry_count}_{uuid4().hex}", mime_type="application/json", content=ir_content,
            metadata={**ir_file.metadata, **document_ir_layout_metadata(candidate),
                      "degraded_from_document_ir_file_id": ir_file.id},
        )
        if preflight_batch:
            message = f"渲染预检发现 {len(all_block_ids)} 个可恢复异常对象，已批量切换为可见缺失提示并开始正式渲染。"
        else:
            object_label = "跨页表格" if len(table_block_ids) > 1 else ("表格" if table_block_ids else "图片")
            message = f"{object_label}块渲染失败，已切换为对象级缺失提示并重新渲染。"
        switched = self.job_repository.update_document_job_if_current(
            job.id,
            allowed_statuses={"running"},
            allowed_stages={"rendering"},
            expected_retry_count=job.retry_count,
            expected_document_ir_file_id=ir_file.id,
            expected_stage_lease_token=expected_stage_lease_token,
            require_no_prepared_result=True,
            keep_stage_lease=True,
            pending_events=lambda updated_job: (
                self.lifecycle.build_event(
                    updated_job,
                    event_type="file_registered",
                    stage="rendering",
                    message=message,
                    payload={
                        "file_id": new_ir_file.id,
                        "file_type": "document_ir",
                        "document_ir_file_id": new_ir_file.id,
                        "degraded_from_document_ir_file_id": ir_file.id,
                        "missing_notice_block_id": all_block_ids[0],
                        "missing_notice_block_ids": all_block_ids,
                        "preflight_degraded_count": len(all_block_ids) if preflight_batch else 0,
                        "failure_context": failure_context,
                    },
                    trace_id=trace_id,
                ),
            ),
            document_ir_file_id=new_ir_file.id,
            updated_at=utc_now(),
        )
        if switched is None:
            return job
        return switched, new_ir_file, ir_content, candidate

    def _degrade_render_failure_page(
        self,
        job: DocumentJobRecord,
        ir_file: DocumentFileRecord,
        document_ir: DocumentIR,
        error: Exception,
        *,
        trace_id: str | None,
        expected_stage_lease_token: str | None = None,
    ) -> tuple[DocumentJobRecord, DocumentFileRecord, bytes, DocumentIR] | DocumentJobRecord | None:
        """第三批 C3：带页定位的渲染失败把该页（及表格依赖页）降级为整页图像，另存新 IR 并条件切换任务指针。

        返回 None 表示不满足降级前提，调用方按原错误失败；返回任务记录表示指针切换落败（已被并发推进）。
        """
        context = failure_policy.worker_failure_evidence(error).get("failure_context")
        rasterizer = getattr(self.document_ir_service, "page_rasterizer", None)
        # 严格白名单：仅允许显式可恢复渲染异常触发页级降级，内部缺陷不得伪装为降级草稿。
        if (not isinstance(context, dict) or context.get("source_page_index") is None or rasterizer is None
                or is_translation_document_job_mode(job.mode)
                or not isinstance(error, RECOVERABLE_PAGE_RENDER_ERRORS)):
            return None
        page_index = context["source_page_index"]
        already = {record.get("page_index") for record in document_ir.metadata.degraded_pages}
        degraded = degradation_closure(document_ir.metadata.logical_table_groups, {page_index})
        if (degraded is None or degraded & already
                or not self.document_ir_service.degradation_policy.allows(len(degraded | already), len(document_ir.pages))):
            return None
        try:
            source = self.placeholders.load_source(job)
            if source.file_id != job.source_file_id or placeholder_checksum(source.content) != source.checksum_sha256:
                return None
            rasters = {page: rasterizer.rasterize(source, page) for page in sorted(degraded)}
            candidate = document_ir.model_copy(deep=True)
            reason = {"reason_codes": ["render_failed"], "operation_kind": context.get("operation_kind"),
                      "render_reason_code": context.get("reason_code")}
            removed_ids, pending = replace_degraded_pages(
                candidate, rasters, {page_index: reason}, source_pdf_sha256=source.checksum_sha256,
                dpi=getattr(rasterizer, "DPI", None), trigger="render")
            drop_degraded_table_groups(candidate, removed_ids)
            candidate = DocumentIR.model_validate(candidate.model_dump(mode="python"))
        except (TablePlaceholderError, ValueError):
            # 栅格失败或替换后 IR 不再自洽（如保留组的续表诊断指向被删片段）：放弃降级。
            return None
        raster_file_ids: list[str] = []
        for item in pending:
            image_file = self.file_service.register_generated_content(
                tenant_id=job.tenant_id, company_id=job.company_id, job_id=job.id, created_by=job.created_by,
                file_type="image_asset", filename=f"{item.asset_id}_page.png", mime_type="image/png",
                content=item.content, object_version=f"g{job.retry_count}_{uuid4().hex}",
                metadata={"source_file_id": job.source_file_id,
                          "mineru_raw_result_file_id": ir_file.metadata.get("mineru_raw_result_file_id"),
                          "source_path": PAGE_RASTER_SOURCE_PATH, "asset_id": item.asset_id, "block_id": item.block_id,
                          "retry_count": job.retry_count, "origin": "pdf_page_raster", "page_raster": item.page_raster},
            )
            raster_file_ids.append(image_file.id)
            asset = next(asset for asset in candidate.assets if asset.id == item.asset_id)
            asset.file_id, asset.object_key = image_file.id, image_file.object_key
            asset.mime_type, asset.checksum_sha256 = image_file.mime_type, image_file.checksum_sha256
        ir_content = candidate.model_dump_json(indent=2).encode("utf-8")
        new_ir_file = self.file_service.register_generated_content(
            tenant_id=job.tenant_id, company_id=job.company_id, job_id=job.id, created_by=job.created_by,
            file_type="document_ir", filename=ir_file.original_filename,
            object_version=f"g{job.retry_count}_{uuid4().hex}", mime_type="application/json", content=ir_content,
            metadata={**ir_file.metadata, **document_ir_layout_metadata(candidate),
                      "degraded_from_document_ir_file_id": ir_file.id},
        )
        switched = self.job_repository.update_document_job_if_current(
            job.id,
            allowed_statuses={"running"},
            allowed_stages={"rendering"},
            expected_retry_count=job.retry_count,
            expected_document_ir_file_id=ir_file.id,
            expected_stage_lease_token=expected_stage_lease_token,
            require_no_prepared_result=True,
            keep_stage_lease=True,
            pending_events=lambda updated_job: (
                self.lifecycle.build_event(
                    updated_job,
                    event_type="file_registered",
                    stage="rendering",
                    message=f"第 {', '.join(str(page + 1) for page in sorted(degraded))} 页渲染失败，已按原 PDF 页面图像降级并重新渲染。",
                    payload={
                        "file_id": new_ir_file.id,
                        "file_type": "document_ir",
                        "document_ir_file_id": new_ir_file.id,
                        "degraded_from_document_ir_file_id": ir_file.id,
                        "degraded_page_indexes": sorted(degraded),
                        "image_asset_file_ids": raster_file_ids,
                        "failure_context": context,
                    },
                    trace_id=trace_id,
                ),
            ),
            document_ir_file_id=new_ir_file.id,
            image_asset_file_ids=[*job.image_asset_file_ids, *raster_file_ids],
            updated_at=utc_now(),
        )
        if switched is None:
            return job
        return switched, new_ir_file, ir_content, candidate

    def _result_filename(self, job: DocumentJobRecord) -> str:
        source_file = self.file_repository.get_document_file(job.source_file_id)
        if source_file is None:
            return f"{job.id}.docx"
        source_stem = Path(source_file.original_filename).stem.strip() or job.id
        return f"{source_stem}.docx"
