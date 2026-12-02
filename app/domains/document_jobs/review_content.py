"""QA-603 专用授权内容读取；只消费现有产物，私有观察不进入 DTO。"""
from __future__ import annotations

import hashlib
import html
import json
import math
import re
from contextlib import contextmanager
from dataclasses import dataclass, field

from bs4 import BeautifulSoup

from app.core.errors import ApplicationError
from app.domains.document_jobs.preview_evidence import is_preview_storage_error, PreviewUnavailable, read_artifact, read_current_preview_evidence
from app.domains.document_jobs.quality_review_projection import (
    ReviewBlocksCursor, ReviewBlockContentCursor, encode_cursor, project_source, project_table_item,
)
from app.domains.document_jobs.review import digest
from app.domains.document_jobs.review_manifest import (
    CachedReviewManifest,
    ReviewManifestKey,
    capture_local_stat_fingerprints,
)
from app.domains.document_jobs.views.quality_review import (
    DocumentReviewComponentResponse as Component,
    DocumentReviewContentSnapshotResponse as Snapshot,
    DocumentReviewSourceSpanResponse as Span,
    DocumentReviewLocationResponse as Location,
    DocumentReviewBlockItemResponse as Block,
    DocumentReviewBlockFlagResponse as Flag,
    DocumentReviewBlocksResponse,
    DocumentReviewBlockLocateResponse,
    DocumentReviewBlockDetailResponse,
    DocumentReviewContentPartResponse as Part,
    DocumentReviewTermResponse as Term,
    DocumentReviewBatchResponse as Batch,
    DocumentReviewTokenCountsResponse as TokenCounts,
)
from app.domains.document_jobs.workflow import reduce_translation_generation
from app.domains.resources.models import utc_now
from app.domains.translation.document_ir_translator import DocumentIRTranslationService
from app.domains.translation.integrity import items_sha256
from app.domains.translation.models import TRANSLATION_ANNOTATION_FIELDS, TranslationTextItem, annotation_item_id
from app.domains.translation.modes import is_translation_document_job_mode, spec_for_document_job_mode
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.layout_signals import pdf_point_bbox
from app.services.document_ir.models import DocumentIR, TableStructureReview
from app.services.document_ir.source_item_ledger import validate_ledger_source_identity
from app.services.document_ir.table_annotations import preserves_annotation_positions
from app.services.preview.models import PreviewPolicy
from app.services.preview.page_mapping import PageMapping
from app.services.renderer.render_event_summary import controlled_quality_flags

MAX_IR_BYTES = 64 * 1024 * 1024
MAX_BLOCKS = 100000
MAX_LOG_BYTES = 8 * 1024 * 1024
MAX_LOG_TOTAL_BYTES = 64 * 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_TABLE_PART_BYTES = 256 * 1024
COMPACT_TABLE_MAX_FINDINGS = 50
COMPACT_TABLE_MAX_FLAGS = 50
TEXT_CHARS = 4096
HTML_SUMMARY_CHARS = 2048
MAX_DEGRADATION_CHAIN_HOPS = 32
_OBJECT_DEGRADATION_METADATA_KEYS = frozenset({
    "logical_table_groups",
    "missing_asset_notices",
    "table_structure_reviews",
    "pdf_value_column_unresolved",
    "table_placeholders",
    "table_placeholders_version",
})


class _ContentLimit(Exception):
    """固定阅读预算耗尽，不能返回看似完整的部分证据。"""


def _conflict(reason="quality_evidence_conflict"):
    return ApplicationError("conflict", "审核内容来源无法确认，请刷新后核对。", reason_code=reason)


def _changed():
    return _conflict("quality_source_changed")


@contextmanager
def _storage():
    """仅归一化已知存储故障；程序错误仍交安全路由记录。"""
    try:
        yield
    except Exception as exc:
        if is_preview_storage_error(exc):
            raise ApplicationError("service_unavailable", "审核内容存储暂不可用。",
                           reason_code="quality_storage_unavailable") from None
        raise


def _job_identity(job):
    return digest(job.model_dump(mode="json", include={
        "id", "tenant_id", "company_id", "created_by", "retry_count", "source_file_id",
        "source_document_ir_file_id", "document_ir_file_id", "result_file_id", "prepared_result",
        "word_preview_state", "request_snapshot", "mode", "status", "stage", "deleted_at", "deletion_state",
    }))


def _batch_identity(job, batches):
    # 覆盖所有当前代记录，未被本页采用的重试/split 同样影响下一次证据资格。
    fields = {"id", "job_id", "generation", "job_retry_count", "source_document_ir_file_id",
              "root_batch_id", "parent_batch_id", "item_ids", "item_count", "status", "attempt_count",
              "result_file_id", "ai_call_log_file_ids", "language_pair", "term_version_id",
              "term_snapshot_hash", "retryable", "max_attempts", "provider_call_budget"}
    return digest({"job": _job_identity(job), "batches": [
        batch.model_dump(mode="json", include=fields) for batch in sorted(batches, key=lambda value: value.id)]})


@dataclass
class _Read:
    service: object
    user: object
    job: object
    result: object
    batches: list = field(default_factory=list)
    batch_identity: str | None = None
    observed: dict = field(default_factory=dict)
    live_files: list = field(default_factory=list)
    source_ir: DocumentIR | None = None
    final_ir: DocumentIR | None = None
    target_content_ir: DocumentIR | None = None
    degraded_target_source_ir_file_id: str | None = None
    degraded_target_block_ids: set = field(default_factory=set)
    missing_notice_block_ids: set = field(default_factory=set)
    render_degradation_by_block: dict = field(default_factory=dict)
    basis: DocumentIR | None = None
    mapping: object | None = None
    tables: list = field(default_factory=list)
    references: list = field(default_factory=list)
    terms: list = field(default_factory=list)
    batch_evidence: list = field(default_factory=list)
    source_units: dict = field(default_factory=dict)
    target_units: dict = field(default_factory=dict)
    components: dict = field(default_factory=dict)
    snapshot: Snapshot | None = None
    limited: bool = False
    mapping_by_id: dict = field(default_factory=dict)
    pages_by_index: dict = field(default_factory=dict)
    fragments_by_block: dict = field(default_factory=dict)
    tables_by_block: dict = field(default_factory=dict)
    manifest: CachedReviewManifest | None = None

    def observe(self, file_id):
        if file_id not in self.observed:
            with _storage():
                self.observed[file_id] = self.service.file_repository.get_document_file(file_id)
        return self.observed[file_id]

    def read_ir(self, file_id, *, required=False):
        if file_id is None:
            return None
        record = self.observe(file_id)
        if record is None:
            if required:
                raise ApplicationError("not_found", "当前文档内容不存在。", reason_code="review_content_missing")
            return None
        if (record.tenant_id, record.company_id, record.job_id) != (
                self.job.tenant_id, self.job.company_id, self.job.id):
            raise ApplicationError("forbidden", "文档内容与任务归属不匹配。", reason_code="review_access_denied")
        if record.file_type != "document_ir" or record.mime_type != "application/json":
            raise _conflict()
        if record.status != "uploaded" or record.expires_at is not None and record.expires_at <= utc_now():
            if required:
                raise _conflict("review_content_unavailable")
            return None
        generation = record.metadata.get("retry_count")
        if generation is not None and (type(generation) is not int or not 0 <= generation <= self.job.retry_count):
            raise _conflict()
        if record.metadata.get("source_file_id", self.job.source_file_id) != self.job.source_file_id:
            raise _conflict()
        if record.size_bytes > MAX_IR_BYTES:
            raise _ContentLimit()
        raw = self.read_bytes(record, required=required)
        if raw is None:
            return None
        if len(raw) > MAX_IR_BYTES:
            raise _ContentLimit()
        try:
            document = DocumentIR.model_validate_json(raw)
        except (DocumentIntegrityError, ValueError, TypeError):
            raise _conflict() from None
        if (document.metadata.job_id, document.metadata.source_file_id) != (self.job.id, self.job.source_file_id):
            raise _conflict()
        if len(document.blocks) > MAX_BLOCKS:
            raise _ContentLimit()
        ids = [block.id for block in document.blocks]
        if len(ids) != len(set(ids)) or any(block.order < 0 for block in document.blocks):
            raise _conflict()
        return document

    def read_bytes(self, record, *, required=False):
        if self.service.file_upload_service is None:
            raise ApplicationError("service_unavailable", "审核内容存储暂不可用。", reason_code="quality_storage_unavailable")
        try:
            with _storage():
                raw = read_artifact(record, self.service.file_upload_service)
        except PreviewUnavailable:
            if required:
                raise ApplicationError("not_found", "当前文档内容不存在。", reason_code="review_content_missing") from None
            return None
        except ValueError:
            raise _conflict() from None
        self.live_files.append(record)
        return raw

    def finish(self):
        with _storage():
            current = self.service.review_api_job(self.job.id, self.user)
            if _job_identity(current) != _job_identity(self.job):
                raise _changed()
            self.service.finish_review_read(self.job, self.result, self.user, preview=True)
            for file_id, record in self.observed.items():
                if self.service.file_repository.get_document_file(file_id) != record:
                    raise _changed()
            if any(record.expires_at is not None and record.expires_at <= utc_now() for record in self.live_files):
                raise _changed()
            if self.batch_identity is not None:
                current_job, batches = self.service.queries.get_translation_batch_snapshot(self.job.id, user=self.user)
                if _batch_identity(current_job, batches) != self.batch_identity:
                    raise _changed()


def _component(availability, reason=None):
    return Component(availability=availability, reason_code=reason)


def _preview(read):
    policy = read.job.request_snapshot.get("word_preview")
    if policy is None or PreviewPolicy.model_validate(policy).backend == "disabled":
        return _component("disabled", "disabled"), _component("unavailable", "preview_unavailable")
    from app.domains.document_jobs.preview_state import _confirmed
    state = read.job.word_preview_state
    if state is None or not _confirmed(state.current_run):
        return _component("not_ready", "not_ready"), _component("unavailable", "preview_unavailable")
    if read.service.file_upload_service is None:
        raise ApplicationError("service_unavailable", "审核内容存储暂不可用。", reason_code="quality_storage_unavailable")
    try:
        with _storage():
            evidence = read_current_preview_evidence(read.job, read.service.file_repository,
                read.service.file_upload_service, include_mapping=True, verify_page_images=False)
    except (DocumentIntegrityError, ValueError):
        raise _conflict() from None
    for record in evidence.observation.files:
        read.observed[record.id] = record
        read.live_files.append(record)
    if not evidence.observation.available or state.current_run.status != "succeeded":
        return _component("unavailable", "preview_artifact_unavailable"), _component("unavailable", "preview_unavailable")
    read.mapping = PageMapping.model_validate(evidence.page_mapping) if evidence.page_mapping is not None else None
    return _component("available"), _component(
        "available" if read.mapping and read.mapping.status != "unavailable" else "unavailable",
        read.mapping.reason_code if read.mapping else "legacy_evidence_missing")


def _units(document):
    if document is None:
        return {}
    targets, items = DocumentIRTranslationService.extract_translation_items(document)
    return {target.item_id: (target, item.text) for target, item in zip(targets, items)}


def _verify_object_degradation_diff(pre_ir: DocumentIR, final_ir: DocumentIR) -> set[str]:
    """严格白名单核验降级前译文 IR 与最终 IR 的差异，仅允许已登记的对象级缺失提示降级。"""
    if (pre_ir.schema_version != final_ir.schema_version
            or pre_ir.quality_flags != final_ir.quality_flags
            or pre_ir.pages != final_ir.pages
            or len(pre_ir.blocks) != len(final_ir.blocks)):
        raise _conflict()

    degraded_table_block_ids: set[str] = set()
    transcript_table_block_ids: set[str] = set()
    degraded_image_block_ids: set[str] = set()
    from app.services.renderer.table_renderer import extract_editable_table_transcript
    for pre_block, final_block in zip(pre_ir.blocks, final_ir.blocks, strict=True):
        if pre_block.id != final_block.id:
            raise _conflict()
        pre_dump = pre_block.model_dump(mode="python")
        final_dump = final_block.model_dump(mode="python")
        if pre_dump == final_dump:
            continue
        if (pre_block.type == "table" and pre_block.html is not None and final_block.html is None
                and final_block.metadata.get("missing_asset_notice") is True):
            if final_block.metadata.get("editable_table_transcript") is True:
                expected_lines = extract_editable_table_transcript(pre_block.html)
                if not expected_lines:
                    raise _conflict()
                expected = pre_block.model_copy(update={
                    "html": None,
                    "text": "\n".join(expected_lines),
                    "metadata": {
                        **pre_block.metadata,
                        "missing_asset_notice": True,
                        "editable_table_transcript": True,
                    },
                }).model_dump(mode="python")
                if expected != final_dump:
                    raise _conflict()
                degraded_table_block_ids.add(pre_block.id)
                transcript_table_block_ids.add(pre_block.id)
            else:
                expected = pre_block.model_copy(update={
                    "html": None,
                    "metadata": {**pre_block.metadata, "missing_asset_notice": True},
                }).model_dump(mode="python")
                if expected != final_dump:
                    raise _conflict()
                degraded_table_block_ids.add(pre_block.id)
        elif (pre_block.type == "image" and pre_block.asset_ref is not None and final_block.asset_ref is None
              and final_block.metadata.get("missing_asset_notice") is True):
            expected = pre_block.model_copy(update={
                "asset_ref": None,
                "metadata": {**pre_block.metadata, "missing_asset_notice": True},
            }).model_dump(mode="python")
            if expected != final_dump:
                raise _conflict()
            degraded_image_block_ids.add(pre_block.id)
        else:
            raise _conflict()

    degraded_all_block_ids = degraded_table_block_ids | degraded_image_block_ids
    if not degraded_all_block_ids:
        raise _conflict()

    pre_meta_rest = {
        key: value for key, value in pre_ir.metadata.model_dump(mode="python").items()
        if key not in _OBJECT_DEGRADATION_METADATA_KEYS
    }
    final_meta_rest = {
        key: value for key, value in final_ir.metadata.model_dump(mode="python").items()
        if key not in _OBJECT_DEGRADATION_METADATA_KEYS
    }
    if pre_meta_rest != final_meta_rest:
        raise _conflict()

    # 计算本次降级涉及的逻辑表片段及其 upstream_coverage 依赖空续片闭包。
    degraded_fids: set[str] = set()
    for group in pre_ir.metadata.logical_table_groups:
        for fragment in group.fragments:
            if fragment.block_id in degraded_table_block_ids or fragment.render_owner_block_id in degraded_table_block_ids:
                degraded_fids.add(fragment.fragment_id)
    changed = bool(degraded_fids)
    while changed:
        changed = False
        for group in pre_ir.metadata.logical_table_groups:
            for fragment in group.fragments:
                if (fragment.fragment_id not in degraded_fids
                        and fragment.upstream_coverage is not None
                        and fragment.upstream_coverage.primary_fragment_id in degraded_fids):
                    degraded_fids.add(fragment.fragment_id)
                    changed = True

    pre_notices = {notice.block_id: notice for notice in pre_ir.metadata.missing_asset_notices}
    final_notices = {notice.block_id: notice for notice in final_ir.metadata.missing_asset_notices}
    if (len(pre_notices) != len(pre_ir.metadata.missing_asset_notices)
            or len(final_notices) != len(final_ir.metadata.missing_asset_notices)):
        raise _conflict()
    for block_id, notice in pre_notices.items():
        if final_notices.get(block_id) != notice:
            raise _conflict()
    added_notice_ids = set(final_notices) - set(pre_notices)
    if not added_notice_ids.issubset(degraded_all_block_ids):
        raise _conflict()
    for block_id in degraded_image_block_ids:
        notice = final_notices.get(block_id)
        if block_id in pre_notices or notice is None or notice.object_kind != "image" or notice.reason != "render_failed":
            raise _conflict()

    pre_reviews = {review.source_pointer: review for review in pre_ir.metadata.table_structure_reviews}
    final_reviews = {review.source_pointer: review for review in final_ir.metadata.table_structure_reviews}
    if (len(pre_reviews) != len(pre_ir.metadata.table_structure_reviews)
            or len(final_reviews) != len(final_ir.metadata.table_structure_reviews)):
        raise _conflict()

    pre_groups = pre_ir.metadata.logical_table_groups
    final_groups = final_ir.metadata.logical_table_groups
    if len(pre_groups) != len(final_groups):
        raise _conflict()

    degraded_pointers: set[str] = set()
    render_failed_table_blocks: set[str] = set()
    for pre_group, final_group in zip(pre_groups, final_groups, strict=True):
        if (pre_group.logical_group_id != final_group.logical_group_id
                or pre_group.continuation_relations != final_group.continuation_relations
                or pre_group.diagnostics != final_group.diagnostics
                or len(pre_group.fragments) != len(final_group.fragments)):
            raise _conflict()
        for pre_frag, final_frag in zip(pre_group.fragments, final_group.fragments, strict=True):
            if pre_frag.fragment_id != final_frag.fragment_id:
                raise _conflict()
            if pre_frag.fragment_id not in degraded_fids:
                if pre_frag != final_frag:
                    raise _conflict()
                continue
            pointer = pre_frag.source_span.json_pointer
            degraded_pointers.add(pointer)
            existing_review = pre_reviews.get(pointer)
            if (pre_frag.block_id is None
                    and pre_frag.upstream_coverage is None
                    and existing_review is not None
                    and existing_review.preserved_as == "missing_notice"
                    and pre_frag.structure_recovery == existing_review.reason):
                if final_frag != pre_frag.model_copy(update={"value_column_review": None}):
                    raise _conflict()
                if final_reviews.get(pointer) != existing_review:
                    raise _conflict()
            else:
                expected_frag = pre_frag.model_copy(update={
                    "value_column_review": None,
                    "upstream_coverage": None,
                    "structure_recovery": "render_failed",
                })
                if final_frag != expected_frag:
                    raise _conflict()
                expected_review = TableStructureReview(
                    source_pointer=pointer,
                    page_index=pre_frag.source_span.page_index,
                    block_id=pre_frag.render_owner_block_id,
                    reason="render_failed",
                    preserved_as=(
                        "editable_transcript"
                        if pre_frag.block_id is not None and pre_frag.block_id in transcript_table_block_ids
                        else "missing_notice"
                    ),
                )
                if final_reviews.get(pointer) != expected_review:
                    raise _conflict()
                if pre_frag.block_id is not None:
                    render_failed_table_blocks.add(pre_frag.block_id)

    for pointer in set(pre_reviews) | set(final_reviews):
        if pointer not in degraded_pointers and pre_reviews.get(pointer) != final_reviews.get(pointer):
            raise _conflict()

    for block_id in degraded_table_block_ids:
        notice = final_notices.get(block_id)
        if notice is None or notice.object_kind != "table":
            raise _conflict()
        if block_id in added_notice_ids:
            if notice.reason != "render_failed":
                raise _conflict()
        elif block_id not in render_failed_table_blocks:
            # 复用既有空续片 owner 的 MissingAssetNotice 时，该主表自身片段必须明确登记为 render_failed。
            raise _conflict()

    expected_unresolved = tuple(
        item for item in pre_ir.metadata.pdf_value_column_unresolved
        if item.fragment_id not in degraded_fids
    )
    if final_ir.metadata.pdf_value_column_unresolved != expected_unresolved:
        raise _conflict()

    removed_bindings = [
        binding for binding in pre_ir.metadata.table_placeholders
        if binding.fragment_id in degraded_fids or binding.owner_block_id in degraded_table_block_ids
    ]
    removed_fids = {binding.fragment_id for binding in removed_bindings}
    expected_placeholders = [
        binding for binding in pre_ir.metadata.table_placeholders
        if binding.fragment_id not in removed_fids and binding.owner_block_id not in degraded_table_block_ids
    ]
    if final_ir.metadata.table_placeholders != expected_placeholders:
        raise _conflict()
    expected_placeholder_version = (
        None if removed_bindings and not expected_placeholders else pre_ir.metadata.table_placeholders_version
    )
    if final_ir.metadata.table_placeholders_version != expected_placeholder_version:
        raise _conflict()

    retained_assets = {binding.asset_ref for binding in expected_placeholders}
    dropped_assets = {
        binding.asset_ref for binding in removed_bindings
        if binding.asset_ref.startswith("table-placeholder:") and binding.asset_ref not in retained_assets
    }
    expected_assets = [asset for asset in pre_ir.assets if asset.id not in dropped_assets]
    if final_ir.assets != expected_assets:
        raise _conflict()

    return degraded_table_block_ids


def _resolve_pre_degradation_ir(read: _Read, final_file) -> tuple[DocumentIR, str | None, set[str]]:
    """当最终译文 IR 经渲染期对象级降级产生时，沿降级链核验并读取降级前根译文 IR。"""
    if final_file is None or "degraded_from_document_ir_file_id" not in final_file.metadata:
        return read.final_ir, None, set()
    first_parent_id = final_file.metadata.get("degraded_from_document_ir_file_id")
    if first_parent_id is None:
        return read.final_ir, None, set()

    final_translation = final_file.metadata.get("translation")
    final_retry = final_file.metadata.get("retry_count")
    final_source_ir_id = final_file.metadata.get("source_document_ir_file_id")
    if (not isinstance(final_translation, dict)
            or final_translation.get("applied") is not True
            or final_translation.get("source_document_ir_file_id") != read.job.source_document_ir_file_id):
        raise _conflict()
    if final_retry is not None and (type(final_retry) is not int or not 0 <= final_retry <= read.job.retry_count):
        raise _conflict()

    seen = {final_file.id}
    current_file = final_file
    hops = 0
    while True:
        parent_id = current_file.metadata.get("degraded_from_document_ir_file_id")
        if parent_id is None:
            break
        if not isinstance(parent_id, str) or not parent_id or parent_id in seen:
            raise _conflict()
        hops += 1
        if hops > MAX_DEGRADATION_CHAIN_HOPS:
            raise _conflict()
        seen.add(parent_id)
        parent_file = read.observe(parent_id)
        if parent_file is None:
            raise _conflict("review_content_unavailable")
        if (parent_file.tenant_id, parent_file.company_id, parent_file.job_id) != (
                read.job.tenant_id, read.job.company_id, read.job.id):
            raise ApplicationError("forbidden", "文档内容与任务归属不匹配。", reason_code="review_access_denied")
        if parent_file.file_type != "document_ir" or parent_file.mime_type != "application/json":
            raise _conflict()
        if parent_file.status != "uploaded" or (parent_file.expires_at is not None and parent_file.expires_at <= utc_now()):
            raise _conflict("review_content_unavailable")
        if (parent_file.metadata.get("source_file_id", read.job.source_file_id) != read.job.source_file_id
                or parent_file.metadata.get("source_document_ir_file_id") != final_source_ir_id
                or parent_file.metadata.get("retry_count") != final_retry
                or parent_file.metadata.get("translation") != final_translation):
            raise _conflict()
        read.live_files.append(parent_file)
        current_file = parent_file

    root_ir = read.read_ir(current_file.id, required=True)
    if root_ir is None:
        raise _conflict("review_content_unavailable")
    if (read.source_ir.metadata.translation_item_scope != root_ir.metadata.translation_item_scope
            or (read.source_ir.metadata.translation_item_scope is not None
                and root_ir.metadata.translation_items_applied is not True)):
        raise _conflict()
    try:
        validate_ledger_source_identity(read.source_ir, root_ir)
    except DocumentIntegrityError:
        raise _conflict() from None
    degraded_table_block_ids = _verify_object_degradation_diff(root_ir, read.final_ir)
    return root_ir, current_file.id, degraded_table_block_ids


def _translation(read):
    if not is_translation_document_job_mode(read.job.mode):
        return _component("not_applicable")
    if read.source_ir is None:
        return _component("unavailable", "source_content_unavailable")
    scope = read.source_ir.metadata.translation_item_scope
    if read.source_ir.metadata.translation_items_applied is not None:
        raise _conflict()
    final_file = read.observe(read.job.document_ir_file_id) if read.job.document_ir_file_id else None
    if read.final_ir is not None:
        final_metadata = read.final_ir.metadata
        if scope != final_metadata.translation_item_scope or (
                scope is not None and final_metadata.translation_items_applied is not True):
            raise _conflict()
        try:
            validate_ledger_source_identity(read.source_ir, read.final_ir)
        except DocumentIntegrityError:
            raise _conflict() from None
        read.target_content_ir, read.degraded_target_source_ir_file_id, read.degraded_target_block_ids = (
            _resolve_pre_degradation_ir(read, final_file)
        )
    else:
        read.target_content_ir = None
        read.degraded_target_source_ir_file_id = None
        read.degraded_target_block_ids = set()
    read.source_units = _units(read.source_ir)
    read.target_units = _units(read.target_content_ir)
    if read.target_content_ir is not None:
        # 稳定 target 归属和索引必须一致；不按文本、相似位置或重新拆句配对。
        if set(read.source_units) != set(read.target_units) or any(
                read.source_units[key][0] != read.target_units[key][0] for key in read.source_units):
            raise _conflict()
        if scope is not None:
            source_aliases = {block.id: block.caption_text_alias_index for block in read.source_ir.blocks
                              if block.caption_text_alias_index is not None}
            final_aliases = {block.id: block.caption_text_alias_index for block in read.final_ir.blocks
                             if block.caption_text_alias_index is not None}
            target_aliases = {block.id: block.caption_text_alias_index for block in read.target_content_ir.blocks
                              if block.caption_text_alias_index is not None}
            if source_aliases != final_aliases or source_aliases != target_aliases:
                raise _conflict()
    source_record = read.observe(read.job.source_document_ir_file_id)
    role = source_record.metadata.get("translation") if source_record else None
    if role is not None and (not isinstance(role, dict) or role.get("role") != "source" or role.get("applied") is not False):
        raise _conflict()
    if read.job.status not in {"succeeded", "failed", "canceled"}:
        # 原运行中 tree owner 要求权威 source/config 计划；GET 不加载资源重建。
        return _component("unavailable", "translation_binding_unavailable")
    summary = reduce_translation_generation(job_id=read.job.id, job_status=read.job.status,
        job_stage=read.job.stage, generation=read.job.retry_count, expected_plans=(), batches=read.batches)
    leaves = {row.batch_id for row in summary.rows if row.is_effective_leaf}
    if final_file is not None and final_file.metadata.get("retry_count", read.job.retry_count) < read.job.retry_count:
        # 权威指针允许复用旧代 IR；它不证明本代翻译日志的资格。
        return _component("unavailable", "translation_binding_unavailable")
    metadata = final_file.metadata.get("translation") if final_file is not None else None
    if not isinstance(metadata, dict) or metadata.get("applied") is not True:
        return _component("unavailable", "translation_binding_unavailable")
    if (metadata.get("source_document_ir_file_id") != read.job.source_document_ir_file_id
            or set(metadata.get("batch_ids", [])) != {batch.id for batch in read.batches if batch.status == "succeeded" and batch.id in leaves}
            or set(metadata.get("ai_call_log_file_ids", [])) != {
                log_id for batch in read.batches if batch.status == "succeeded" and batch.id in leaves
                for log_id in batch.ai_call_log_file_ids}):
        raise _conflict()
    source_file = read.observe(read.job.source_document_ir_file_id)
    covered, total_log_bytes = set(), 0
    try:
        for batch in read.batches:
            if batch.id not in leaves or batch.status not in {"succeeded", "failed"}:
                continue
            if (batch.job_id != read.job.id or batch.generation != read.job.retry_count
                    or batch.job_retry_count != read.job.retry_count
                    or batch.source_document_ir_file_id != source_file.id
                    or batch.language_pair != spec_for_document_job_mode(read.job.mode).language_pair
                    or len(batch.item_ids) != len(set(batch.item_ids))
                    or batch.item_count != len(batch.item_ids)
                    or not set(batch.item_ids) <= read.source_units.keys()):
                raise _conflict()
            current_entries = []
            for log_id in batch.ai_call_log_file_ids:
                record = read.observe(log_id)
                if record is None or record.status in {"deleted", "expired"} or (
                        record.expires_at is not None and record.expires_at <= utc_now()):
                    continue
                if (record.tenant_id, record.company_id, record.job_id) != (
                        read.job.tenant_id, read.job.company_id, read.job.id):
                    raise ApplicationError("forbidden", "翻译证据与任务归属不匹配。", reason_code="review_access_denied")
                if record.file_type != "ai_call_log" or record.mime_type != "application/json" or record.status != "uploaded":
                    raise _conflict()
                if type(record.metadata.get("attempt")) is not int:
                    raise _conflict()
                if record.metadata.get("attempt") < batch.attempt_count:
                    # 领取新 attempt 后记录里仍保留旧日志；不把历史成功当当前证据。
                    continue
                if record.metadata.get("attempt") > batch.attempt_count:
                    raise _conflict()
                if any(record.metadata.get(key) != value for key, value in {
                        "batch_id": batch.id, "retry_count": read.job.retry_count}.items()):
                    raise _conflict()
                total_log_bytes += record.size_bytes
                if record.size_bytes > MAX_LOG_BYTES or total_log_bytes > MAX_LOG_TOTAL_BYTES:
                    raise _ContentLimit()
                raw = read.read_bytes(record)
                if raw is None:
                    continue
                if len(raw) > MAX_LOG_BYTES:
                    raise _ContentLimit()
                try:
                    payload = json.loads(raw)
                except (ValueError, TypeError):
                    raise _conflict() from None
                if not isinstance(payload, dict):
                    raise _conflict()
                current_entries.append((record, payload))

            try:
                if any("chunk_execution" in payload for _record, payload in current_entries):
                    _chunked_log_evidence(read, batch, current_entries, source_file)
                elif not current_entries and batch.status == "succeeded" and batch.result_file_id:
                    _preserved_source_evidence(read, batch, source_file)
                else:
                    for record, payload in current_entries:
                        _log_evidence(read, batch, record, payload, source_file)
            except (ValueError, TypeError, KeyError, AttributeError):
                raise _conflict() from None
            if any(entry[0] == batch.id for entry in read.batch_evidence):
                covered.update(batch.item_ids)
    except _ContentLimit:
        # 翻译调用日志累计超预算时仅局部降级 translation 组件，不连带清空源/译文、表格与预览。
        read.terms.clear()
        read.batch_evidence.clear()
        return _component("unavailable", "review_content_limit_exceeded")
    return _component("available" if covered == set(read.source_units) and read.batch_evidence else "unavailable",
                      None if covered == set(read.source_units) and read.batch_evidence else "translation_evidence_incomplete")


def _expected_integrity_binding(read, batch, source_file) -> dict:
    expected = {
        "job_id": read.job.id, "batch_id": batch.id, "root_batch_id": batch.root_batch_id,
        "parent_batch_id": batch.parent_batch_id, "attempt": batch.attempt_count, "generation": read.job.retry_count,
        "source_document_ir_file_id": source_file.id, "source_document_ir_sha256": source_file.checksum_sha256,
        "term_snapshot_hash": batch.term_snapshot_hash,
    }
    resources = read.job.request_snapshot.get("resources")
    resources = resources if isinstance(resources, dict) else {}
    profile = resources.get("translation_profile")
    expected["profile_snapshot_hash"] = profile.get("snapshot_hash") if isinstance(profile, dict) else None
    expected["prompt_content_hash"] = resources.get("translation_prompt_content_hash")
    return expected


def _target_items_for_batch(read, batch) -> tuple[TranslationTextItem, ...]:
    blocks = {block.id: block for block in read.target_content_ir.blocks}
    html_nodes = {}
    target_items = []
    for item_id in batch.item_ids:
        target = read.target_units[item_id][0]
        block = blocks[target.block_id]
        # 提取器的文本用于展示会 strip；持久 hash 必须沿原 field/index 取实际回填值。
        if target.field == "text":
            text = block.text
        elif target.field == "html":
            if block.id not in html_nodes:
                html_nodes[block.id] = [str(node) for node in BeautifulSoup(block.html, "html.parser").find_all(string=True) if str(node).strip()]
            text = html_nodes[block.id][target.index]
        else:
            text = getattr(block, target.field)[target.index]
        target_items.append(TranslationTextItem(id=item_id, text=text))
    return tuple(target_items)


def _build_safe_batch_evidence(batch, *, status: str, integrity: dict, provider: dict) -> Batch:
    values = {name: integrity[name] for name in (
        "schema_version", "validator_version", "codec_version", "instruction_version", "instruction_sha256",
        "expected_item_count", "actual_item_count", "checked_item_count",
        "failed_item_count", "source_sha256", "restored_sha256") if name in integrity}
    values["integrity_status"] = integrity.get("status")
    # 错误码必须来自已有 Validator 受控集合，不回传 Provider 异常消息。
    from app.domains.translation.integrity import _MESSAGES
    values["error_code"] = integrity.get("error_code") if integrity.get("error_code") in _MESSAGES else None
    for name in ("expected_token_counts", "actual_token_counts"):
        values[name] = TokenCounts.model_validate(integrity[name]) if integrity.get(name) is not None else None
    backend = provider.get("backend") if isinstance(provider, dict) else None
    model = provider.get("model") if isinstance(provider, dict) else None
    if model is not None and (not isinstance(model, str) or "://" in model or model.startswith("/") or len(model) > 200):
        model = None
    return Batch(
        batch_id=batch.id,
        attempt=batch.attempt_count,
        status=status,
        provider_backend=backend if backend in {"fake", "openai_compatible"} else None,
        provider_model=model,
        **values,
    )


def _read_batch_result_payload(read, batch) -> dict | None:
    if not batch.result_file_id:
        return None
    record = read.observe(batch.result_file_id)
    if record is None or record.status in {"deleted", "expired"} or (
            record.expires_at is not None and record.expires_at <= utc_now()):
        return None
    if (record.tenant_id, record.company_id, record.job_id) != (
            read.job.tenant_id, read.job.company_id, read.job.id):
        raise ApplicationError("forbidden", "翻译批次结果与任务归属不匹配。", reason_code="review_access_denied")
    if record.file_type != "translation_batch_result" or record.status != "uploaded":
        raise _conflict()
    if record.size_bytes > MAX_LOG_BYTES:
        raise _ContentLimit()
    raw = read.read_bytes(record)
    if raw is None:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("schema_version") != "translation-batch-result/v1":
        raise _conflict()
    if payload.get("job_id") != read.job.id or payload.get("batch_id") != batch.id or payload.get("attempt") != batch.attempt_count:
        raise _conflict()
    return payload


def _validate_whole_batch_integrity(read, batch, integrity: dict, source_file, *, succeeded: bool) -> None:
    if not isinstance(integrity, dict) or not isinstance(integrity.get("binding"), dict):
        raise _conflict()
    binding = integrity["binding"]
    expected = _expected_integrity_binding(read, batch, source_file)
    if any(type(binding.get(key)) is not type(value) or binding.get(key) != value for key, value in expected.items()):
        raise _conflict()
    source_items = tuple(TranslationTextItem(id=item_id, text=read.source_units[item_id][1]) for item_id in batch.item_ids)
    if integrity.get("source_sha256") != items_sha256(source_items):
        raise _conflict()
    if succeeded and read.target_content_ir is not None and integrity.get("status") == "passed":
        if integrity.get("restored_sha256") != items_sha256(_target_items_for_batch(read, batch)):
            raise _conflict()


def _chunked_log_evidence(read, batch, entries: list, source_file) -> None:
    """聚合单条超长单元的多片调用日志并结合叶子批次结果校验整项完整性。"""
    if len(batch.item_ids) != 1:
        raise _conflict()
    parent_item_id = batch.item_ids[0]
    expected_binding = _expected_integrity_binding(read, batch, source_file)
    expected_chunk_count: int | None = None
    seen_indices: set[int] = set()
    provider_summary: dict = {}
    last_failed_integrity: dict | None = None
    seen_term_keys: set[tuple] = set()

    for record, payload in entries:
        if (payload.get("schema_version") != "ai-call-log/v1" or payload.get("job_id") != read.job.id
                or payload.get("batch", {}).get("batch_id") != batch.id
                or payload.get("batch", {}).get("attempt") != batch.attempt_count
                or payload.get("batch", {}).get("parent_batch_id") != batch.parent_batch_id
                or payload.get("language_pair") != batch.language_pair
                or payload.get("term_version_id") != batch.term_version_id
                or payload.get("term_snapshot_hash") != batch.term_snapshot_hash):
            raise _conflict()
        meta = payload.get("chunk_execution")
        if not isinstance(meta, dict):
            raise _conflict()
        chunk_index = meta.get("chunk_index")
        chunk_count = meta.get("chunk_count")
        if (meta.get("parent_item_id") != parent_item_id
                or type(chunk_index) is not int or type(chunk_count) is not int
                or chunk_count < 2 or not (0 <= chunk_index < chunk_count)):
            raise _conflict()
        if expected_chunk_count is None:
            expected_chunk_count = chunk_count
        elif chunk_count != expected_chunk_count:
            raise _conflict()
        if chunk_index in seen_indices:
            raise _conflict()
        seen_indices.add(chunk_index)

        items = payload.get("request", {}).get("redacted_items", [])
        if [item.get("id") for item in items] != [f"{parent_item_id}#c{chunk_index:04d}"]:
            raise _conflict()
        status = payload.get("status")
        if status not in {"succeeded", "failed"} or record.metadata.get("status") != status:
            raise _conflict()
        integrity = payload.get("integrity")
        if not isinstance(integrity, dict) or not isinstance(integrity.get("binding"), dict):
            raise _conflict()
        binding = integrity["binding"]
        if any(type(binding.get(key)) is not type(value) or binding.get(key) != value for key, value in expected_binding.items()):
            raise _conflict()
        if batch.status == "succeeded" and (status != "succeeded" or integrity.get("status") != "passed"):
            raise _conflict()
        if status == "failed":
            last_failed_integrity = integrity
        provider_summary = payload.get("provider") if isinstance(payload.get("provider"), dict) else provider_summary

        for trace in payload.get("glossary_trace", []):
            unit_id = trace.get("segment_id")
            if unit_id not in batch.item_ids or trace.get("batch_id") != batch.id:
                raise _conflict()
            term_key = (unit_id, batch.id, trace["source_term"], trace["target_term"], trace.get("translation_term_version"))
            if term_key in seen_term_keys:
                continue
            seen_term_keys.add(term_key)
            read.terms.append(Term(
                unit_id=unit_id, batch_id=batch.id,
                source_term=trace["source_term"], target_term=trace["target_term"],
                version=trace.get("translation_term_version"),
            ))

    if batch.status == "succeeded":
        if expected_chunk_count is None or seen_indices != set(range(expected_chunk_count)):
            raise _conflict()
        result_payload = _read_batch_result_payload(read, batch)
        if result_payload is None:
            return
        whole_integrity = result_payload.get("integrity")
        _validate_whole_batch_integrity(read, batch, whole_integrity, source_file, succeeded=True)
        safe = _build_safe_batch_evidence(batch, status="succeeded", integrity=whole_integrity, provider=provider_summary)
        read.batch_evidence.append((batch.id, set(batch.item_ids), safe))
    elif last_failed_integrity is not None:
        safe = _build_safe_batch_evidence(batch, status="failed", integrity=last_failed_integrity, provider=provider_summary)
        read.batch_evidence.append((batch.id, set(batch.item_ids), safe))


def _preserved_source_evidence(read, batch, source_file) -> None:
    """不可拆超限受保护单元按策略原样保留原文时，经批次结果完成整项证据闭合。"""
    result_payload = _read_batch_result_payload(read, batch)
    if result_payload is None:
        return
    preserved_ids = result_payload.get("preserved_source_item_ids")
    if not isinstance(preserved_ids, list) or preserved_ids != list(batch.item_ids):
        return
    whole_integrity = result_payload.get("integrity")
    _validate_whole_batch_integrity(read, batch, whole_integrity, source_file, succeeded=True)
    safe = _build_safe_batch_evidence(batch, status="succeeded", integrity=whole_integrity, provider={})
    read.batch_evidence.append((batch.id, set(batch.item_ids), safe))


def _log_evidence(read, batch, record, payload, source_file):
    if (payload.get("schema_version") != "ai-call-log/v1" or payload.get("job_id") != read.job.id
            or payload.get("batch", {}).get("batch_id") != batch.id
            or payload.get("batch", {}).get("attempt") != batch.attempt_count
            or payload.get("batch", {}).get("parent_batch_id") != batch.parent_batch_id
            or payload.get("language_pair") != batch.language_pair
            or payload.get("term_version_id") != batch.term_version_id
            or payload.get("term_snapshot_hash") != batch.term_snapshot_hash):
        raise _conflict()
    integrity = payload.get("integrity")
    if not isinstance(integrity, dict) or integrity.get("binding") is None:
        return
    binding = integrity["binding"]
    expected = {"job_id": read.job.id, "batch_id": batch.id, "root_batch_id": batch.root_batch_id,
        "parent_batch_id": batch.parent_batch_id, "attempt": batch.attempt_count, "generation": read.job.retry_count,
        "source_document_ir_file_id": source_file.id, "source_document_ir_sha256": source_file.checksum_sha256,
        "term_snapshot_hash": batch.term_snapshot_hash}
    resources = read.job.request_snapshot.get("resources")
    resources = resources if isinstance(resources, dict) else {}
    profile = resources.get("translation_profile")
    expected["profile_snapshot_hash"] = profile.get("snapshot_hash") if isinstance(profile, dict) else None
    expected["prompt_content_hash"] = resources.get("translation_prompt_content_hash")
    if any(type(binding.get(key)) is not type(value) or binding.get(key) != value for key, value in expected.items()):
        raise _conflict()
    items = payload.get("request", {}).get("redacted_items", [])
    if [item.get("id") for item in items] != batch.item_ids:
        raise _conflict()
    # redacted request 指向编码后的文本；只用已有 source 摘要核原文，不重跑 Codec 冒充历史验证。
    source_items = tuple(TranslationTextItem(id=item_id, text=read.source_units[item_id][1]) for item_id in batch.item_ids)
    if integrity.get("source_sha256") != items_sha256(source_items):
        raise _conflict()
    if read.target_content_ir is not None and integrity.get("status") == "passed" and payload.get("status") == "succeeded":
        blocks = {block.id: block for block in read.target_content_ir.blocks}
        html_nodes = {}
        target_items = []
        for item_id in batch.item_ids:
            target = read.target_units[item_id][0]
            block = blocks[target.block_id]
            # 提取器的文本用于展示会 strip；持久 hash 必须沿原 field/index 取实际回填值。
            if target.field == "text":
                text = block.text
            elif target.field == "html":
                if block.id not in html_nodes:
                    html_nodes[block.id] = [str(node) for node in BeautifulSoup(block.html, "html.parser").find_all(string=True) if str(node).strip()]
                text = html_nodes[block.id][target.index]
            else:
                text = getattr(block, target.field)[target.index]
            target_items.append(TranslationTextItem(id=item_id, text=text))
        if integrity.get("restored_sha256") != items_sha256(tuple(target_items)):
            raise _conflict()
    status = payload.get("status")
    if status not in {"succeeded", "failed"} or record.metadata.get("status") != status:
        raise _conflict()
    values = {name: integrity[name] for name in (
        "schema_version", "validator_version", "codec_version", "instruction_version", "instruction_sha256",
        "expected_item_count", "actual_item_count", "checked_item_count",
        "failed_item_count", "source_sha256", "restored_sha256") if name in integrity}
    values["integrity_status"] = integrity.get("status")
    # 错误码必须来自已有 Validator 受控集合，不回传 Provider 异常消息。
    from app.domains.translation.integrity import _MESSAGES
    values["error_code"] = integrity.get("error_code") if integrity.get("error_code") in _MESSAGES else None
    for name in ("expected_token_counts", "actual_token_counts"):
        values[name] = TokenCounts.model_validate(integrity[name]) if integrity.get(name) is not None else None
    provider = payload.get("provider", {})
    backend = provider.get("backend")
    model = provider.get("model")
    if model is not None and (not isinstance(model, str) or "://" in model or model.startswith("/") or len(model) > 200):
        model = None
    safe = Batch(batch_id=batch.id, attempt=batch.attempt_count, status=status,
        provider_backend=backend if backend in {"fake", "openai_compatible"} else None,
        provider_model=model, **values)
    read.batch_evidence.append((batch.id, set(batch.item_ids), safe))
    for trace in payload.get("glossary_trace", []):
        unit_id = trace.get("segment_id")
        if unit_id not in batch.item_ids or trace.get("batch_id") != batch.id:
            raise _conflict()
        read.terms.append(Term(unit_id=unit_id, batch_id=batch.id,
            source_term=trace["source_term"], target_term=trace["target_term"],
            version=trace.get("translation_term_version")))


def _build_manifest(read: _Read, key: ReviewManifestKey) -> CachedReviewManifest:
    """基于已完整验真的 _Read 构造不可变复核索引，供同身份连续翻页/定位/切块复用。"""
    ordered_blocks = tuple(
        _block(read, block)
        for block in (sorted(read.basis.blocks, key=lambda item: (item.order, item.id)) if read.basis else ())
    )
    blocks_by_id = {item.block_id: item for item in ordered_blocks}
    raw_blocks_by_id = {block.id: block for block in (read.basis.blocks if read.basis else ())}
    table_to_blocks: dict[str, list[str]] = {}
    pages_set: set[int] = set()
    flagged = blocker = warning = info = 0
    for item in ordered_blocks:
        for span in item.source_spans:
            if span.source_page_index is not None:
                pages_set.add(span.source_page_index)
        for tid in item.table_ids:
            table_to_blocks.setdefault(tid, []).append(item.block_id)
        if item.flags:
            flagged += 1
            severities = {flag.severity for flag in item.flags}
            if "blocker" in severities:
                blocker += 1
            if "warning" in severities:
                warning += 1
            if "info" in severities:
                info += 1
    problem_counts = {"flagged": flagged, "blocker": blocker, "warning": warning, "info": info}
    return CachedReviewManifest(
        key=key,
        manifest_sha256=read.snapshot.snapshot_id,
        snapshot=read.snapshot,
        source_ir=read.source_ir,
        final_ir=read.final_ir,
        target_content_ir=read.target_content_ir,
        degraded_target_source_ir_file_id=read.degraded_target_source_ir_file_id,
        degraded_target_block_ids=frozenset(read.degraded_target_block_ids),
        missing_notice_block_ids=frozenset(read.missing_notice_block_ids),
        render_degradation_by_block=dict(read.render_degradation_by_block),
        basis=read.basis,
        mapping=read.mapping,
        tables=tuple(read.tables),
        references=tuple(read.references),
        terms=tuple(read.terms),
        batch_evidence=tuple(read.batch_evidence),
        source_units=dict(read.source_units),
        target_units=dict(read.target_units),
        components=dict(read.components),
        limited=read.limited,
        mapping_by_id=dict(read.mapping_by_id),
        pages_by_index=dict(read.pages_by_index),
        fragments_by_block={k: tuple(v) for k, v in read.fragments_by_block.items()},
        tables_by_block={k: tuple(v) for k, v in read.tables_by_block.items()},
        ordered_blocks=ordered_blocks,
        blocks_by_id=blocks_by_id,
        raw_blocks_by_id=raw_blocks_by_id,
        table_to_block_ids={k: tuple(v) for k, v in table_to_blocks.items()},
        available_source_pages=tuple(sorted(pages_set)),
        problem_counts=problem_counts,
        observed_records=tuple(read.observed.items()),
        live_file_ids=tuple(dict.fromkeys(record.id for record in read.live_files)),
        local_stat_fingerprints=capture_local_stat_fingerprints(read.service.file_upload_service, read.live_files),
    )


def _read_from_manifest(service, user, job, result, batches, batch_identity, manifest: CachedReviewManifest) -> _Read:
    observed = dict(manifest.observed_records)
    live_files = [observed[file_id] for file_id in manifest.live_file_ids if observed.get(file_id) is not None]
    return _Read(
        service=service,
        user=user,
        job=job,
        result=result,
        batches=batches,
        batch_identity=batch_identity,
        observed=observed,
        live_files=live_files,
        source_ir=manifest.source_ir,
        final_ir=manifest.final_ir,
        target_content_ir=manifest.target_content_ir,
        degraded_target_source_ir_file_id=manifest.degraded_target_source_ir_file_id,
        degraded_target_block_ids=set(manifest.degraded_target_block_ids),
        missing_notice_block_ids=set(manifest.missing_notice_block_ids),
        render_degradation_by_block=dict(manifest.render_degradation_by_block),
        basis=manifest.basis,
        mapping=manifest.mapping,
        tables=list(manifest.tables),
        references=list(manifest.references),
        terms=list(manifest.terms),
        batch_evidence=list(manifest.batch_evidence),
        source_units=manifest.source_units,
        target_units=manifest.target_units,
        components=dict(manifest.components),
        snapshot=manifest.snapshot,
        limited=manifest.limited,
        mapping_by_id=manifest.mapping_by_id,
        pages_by_index=manifest.pages_by_index,
        fragments_by_block=manifest.fragments_by_block,
        tables_by_block=manifest.tables_by_block,
        manifest=manifest,
    )


def _load(service, job_id, user):
    with _storage():
        job = service.review_api_job(job_id, user)
        service.access.ensure_job_not_deleted(job, reason_code="job_deleted")
        result = service.access.review_api_file(job)
    batches = []
    batch_identity = None
    if is_translation_document_job_mode(job.mode):
        with _storage():
            snapshot_job, batches = service.queries.get_translation_batch_snapshot(job.id, user=user)
        if _job_identity(snapshot_job) != _job_identity(job):
            raise _changed()
        batch_identity = _batch_identity(snapshot_job, batches)
    manifest_key = ReviewManifestKey(
        job_id=job.id,
        job_identity=_job_identity(job),
        batch_identity=batch_identity,
        result_file_id=result.id if result is not None else None,
        result_sha256=result.checksum_sha256 if result is not None else None,
        source_ir_file_id=job.source_document_ir_file_id,
        final_ir_file_id=job.document_ir_file_id,
    )
    cache = getattr(service, "review_manifest_cache", None)
    if cache is not None:
        with _storage():
            cached = cache.get_verified(manifest_key, file_repository=service.file_repository)
        if cached is not None:
            return _read_from_manifest(service, user, job, result, batches, batch_identity, cached)
    read = _Read(service, user, job, result, batches=batches, batch_identity=batch_identity)
    read.observe(job.source_file_id)
    source_pdf = read.observed[job.source_file_id]
    if source_pdf is not None and ((source_pdf.tenant_id, source_pdf.company_id) != (job.tenant_id, job.company_id)
            or not service.access.file_belongs_to_job(job, source_pdf) or source_pdf.file_type != "source_pdf"):
        raise ApplicationError("forbidden", "源 PDF 与任务归属不匹配。", reason_code="review_access_denied")
    basis_id = job.document_ir_file_id or job.source_document_ir_file_id
    try:
        read.basis = read.read_ir(basis_id, required=True)
        if is_translation_document_job_mode(job.mode):
            read.final_ir = read.basis if job.document_ir_file_id else None
            read.source_ir = (read.basis if basis_id == job.source_document_ir_file_id
                              else read.read_ir(job.source_document_ir_file_id))
        else:
            read.source_ir = read.basis
        read.components["source_content"] = _component("available" if read.source_ir else "unavailable", None if read.source_ir else "source_content_unavailable")
        read.components["target_content"] = _component("available" if read.final_ir else "not_applicable" if not is_translation_document_job_mode(job.mode) else "not_ready")
        read.components["translation"] = _translation(read)
        read.components["preview"], read.components["mapping"] = _preview(read)
        if read.basis is not None and any(block.type == "table" for block in read.basis.blocks):
            with _storage():
                evidence = service.get_table_evidence(job.id, user=user, generation=job.retry_count,
                    ir_file_id=job.document_ir_file_id, result_file_id=job.result_file_id)
                reference_snapshot = service.table_references.table_reference_snapshot(job, read.observe(basis_id), read.basis)
                references = service.table_references.list_table_references_snapshot(reference_snapshot, user=user)
            if evidence.report_file_id:
                read.observe(evidence.report_file_id)
            read.tables = [project_table_item(table) for table in evidence.tables]
            read.references = references.items
            for reference in read.references:
                if reference.file_id:
                    read.observe(reference.file_id)
            read.components["tables"] = _component("available" if evidence.evidence_status == "available" else "unavailable", None if evidence.evidence_status == "available" else "legacy_evidence_missing")
        else:
            read.components["tables"] = _component("not_applicable")
    except _ContentLimit:
        read.limited = True
        read.basis = None
        read.target_content_ir = None
        read.degraded_target_source_ir_file_id = None
        read.degraded_target_block_ids = set()
        read.missing_notice_block_ids = set()
        read.render_degradation_by_block = {}
        read.terms, read.batch_evidence, read.tables, read.references = [], [], [], []
        read.components = {key: _component("unavailable", "review_content_limit_exceeded") for key in (
            "source_content", "target_content", "translation", "preview", "mapping", "tables")}
        if not is_translation_document_job_mode(job.mode):
            read.components["translation"] = _component("not_applicable")
    if read.basis is not None:
        notice_ids = {notice.block_id for notice in read.basis.metadata.missing_asset_notices}
        degradation_map: dict[str, str] = {}
        for block in read.basis.blocks:
            if block.id not in notice_ids or block.metadata.get("missing_asset_notice") is not True:
                continue
            if block.type == "table" and block.html is None:
                degradation_map[block.id] = (
                    "editable_transcript"
                    if block.metadata.get("editable_table_transcript") is True
                    else "missing_notice"
                )
            elif block.type == "image" and block.asset_ref is None:
                degradation_map[block.id] = "missing_notice"
        read.render_degradation_by_block = degradation_map
        read.missing_notice_block_ids = set(degradation_map)
    state = job.word_preview_state
    run = state.current_run if state else None
    private_identity = {"job": _job_identity(job), "batch": read.batch_identity,
        "files": {key: value.model_dump(mode="json") if value else None for key, value in read.observed.items()},
        "degraded_target_source_ir_file_id": read.degraded_target_source_ir_file_id,
        "degraded_target_block_ids": sorted(read.degraded_target_block_ids),
        "mapping": read.mapping.mapping_sha256 if read.mapping else None,
        "tables": [table.model_dump(mode="json") for table in read.tables],
        "components": {key: value.model_dump() for key, value in read.components.items()}}
    read.snapshot = Snapshot(snapshot_id=digest(private_identity).removeprefix("sha256:"), source_pdf_file_id=job.source_file_id,
        source_ir_file_id=job.source_document_ir_file_id if is_translation_document_job_mode(job.mode) else basis_id,
        final_ir_file_id=job.document_ir_file_id if is_translation_document_job_mode(job.mode) else None,
        degraded_target_source_ir_file_id=read.degraded_target_source_ir_file_id,
        preview_run_id=run.run_id if run else None, preview_revision=state.revision if state else None,
        preview_attempt=run.attempt_count if run else None,
        basis="none" if not basis_id else "final" if job.document_ir_file_id else "source", **read.components)
    # 在同次不可变观察上建索引，列表不逐块重复扫描整份 mapping/fragment 集合。
    read.mapping_by_id = {entry.block_id: entry for entry in read.mapping.entries} if read.mapping else {}
    if read.basis is not None:
        read.pages_by_index = {page.index: page for page in read.basis.pages}
        for group in read.basis.metadata.logical_table_groups:
            for fragment in group.fragments:
                for block_id in {fragment.block_id, fragment.render_owner_block_id} - {None}:
                    read.fragments_by_block.setdefault(block_id, []).append(fragment)
    for table in read.tables:
        for block_id in table.member_block_ids:
            read.tables_by_block.setdefault(block_id, []).append(table)
    manifest = _build_manifest(read, manifest_key)
    read.manifest = manifest
    if cache is not None and not read.limited:
        cache.put(manifest)
    return read


def _spans(read, block, entry):
    spans = []
    if entry is not None:
        spans = [(span.get("page_index"), span.get("bbox"), span.get("fragment_id")) for span in entry.source.source_spans]
    if not spans:
        spans = [(fragment.source_span.page_index, fragment.source_span.bbox, fragment.fragment_id)
                 for fragment in read.fragments_by_block.get(block.id, ())]
    if not spans:
        spans = [(block.layout.page_index if block.layout else block.page_index, block.layout.bbox if block.layout else None, None)]
    result = []
    for page_index, bbox, fragment_id in spans:
        page = read.pages_by_index.get(page_index)
        raw_size = page.metadata.get("pdf_page_size") if page else None
        valid_bbox = (isinstance(bbox, (list, tuple)) and len(bbox) == 4 and all(
            type(value) in {int, float} and math.isfinite(value) for value in bbox)
            and 0 <= bbox[0] < bbox[2] and 0 <= bbox[1] < bbox[3])
        # 只有能换算为 PDF 点（归一化页或旧的点坐标页）且落在 PDF 页内时才视为已核实；返回值统一为 PDF 点。
        points = pdf_point_bbox(bbox, page) if valid_bbox else None
        verified = bool(points is not None and isinstance(raw_size, list) and len(raw_size) == 2
            and all(type(value) in {int, float} and math.isfinite(value) and value > 0 for value in raw_size)
            and points[2] <= raw_size[0] and points[3] <= raw_size[1])
        result.append(Span(source_page_index=page_index if type(page_index) is int and page_index >= 0 else None,
            bbox=points if verified else tuple(float(value) for value in bbox) if valid_bbox else None,
            page_width=raw_size[0] if verified else None, page_height=raw_size[1] if verified else None,
            coordinate_verified=verified, reason_code=None if verified else "coordinate_space_unverified", fragment_id=fragment_id))
    return result


def _block(read, block):
    entry = read.mapping_by_id.get(block.id)
    if entry is None:
        location = Location(kind="unavailable", preview_page_index=None, confidence="none",
            reason_code=read.components["mapping"].reason_code or "source_unavailable")
    else:
        location = Location(kind=entry.location.kind, preview_page_index=entry.location.preview_page_index,
            confidence=entry.location.confidence, reason_code=entry.location.reason_code,
            bookmark_label=entry.bookmark_name, disposition=entry.disposition,
            representative_block_id=entry.representative_block_id,
            fallback_page_index=entry.fallback.page_index if entry.fallback else None,
            fallback_block_id=entry.fallback.nearest_block_id if entry.fallback else None,
            provenance_status=entry.source.provenance_status)
    tables = read.tables_by_block.get(block.id, ())
    flags = [Flag(code=flag.code, severity=flag.severity, table_id=table.table_id) for table in tables for flag in table.flags]
    flags.extend(Flag(code=code, severity="warning") for code in controlled_quality_flags(block.metadata.get("quality_flags")))
    reconciliation = block.metadata.get("caption_reconciliation")
    # 题注裁决只在主源块展示，不复制私有原文证据，也不写回正式质量状态。
    if not block.metadata.get("source_block_id") and isinstance(reconciliation, dict):
        if reconciliation.get("status") == "uncertain":
            flags.append(Flag(code="caption_binding_uncertain", severity="warning"))
        elif reconciliation.get("status") == "rebound":
            flags.append(Flag(code="caption_reassociated", severity="info"))
    flags = list({(flag.code, flag.severity, flag.table_id): flag for flag in flags}.values())
    # source_type 仅公开解析器已有受控类型，不透传任意 metadata 文本。
    source_type = block.metadata.get("source_type")
    safe_types = {"text", "title", "paragraph", "table", "image", "equation", "formula", "list", "header", "footer", "page_header", "page_footer", "page_number"}
    text = block.text or " ".join(block.list_items or []) or block.latex or " ".join(block.captions)
    return Block(block_id=block.id, order=block.order, block_type=block.type,
        source_type=source_type if source_type in safe_types else None, excerpt=text[:240],
        source_spans=_spans(read, block, entry), location=location, flags=flags, table_ids=[table.table_id for table in tables],
        render_degradation=read.render_degradation_by_block.get(block.id))


def _text_parts(kind, side, field_name, text, *, unit_id=None, index=None, fragment_id=None):
    for offset in range(0, len(text), TEXT_CHARS):
        yield Part(kind=kind, side=side, field=field_name, index=index, unit_id=unit_id,
            fragment_id=fragment_id, offset=offset, text=text[offset:offset + TEXT_CHARS], total_chars=len(text))


def _compact_table_part(table, *, max_part_bytes: int = MAX_TABLE_PART_BYTES):
    """对超出单 Part 预算的超大表格执行分层摘要瘦身，彻底避免单表明细触发 409 review_content_limit_exceeded。"""
    def _part_size(candidate) -> int:
        return len(Part(kind="table", side="shared", field="table", table=candidate).model_dump_json().encode())

    if _part_size(table) <= max_part_bytes:
        return table

    # 第 1 级瘦身：折叠 outputs[*].rows 单元格网格，保留表格结构摘要、列数、片段与参考图。
    omitted_rows = sum(len(output.rows) for output in table.outputs)
    compact_outputs = [output.model_copy(update={"rows": []}) for output in table.outputs]
    compacted = table.model_copy(update={
        "outputs": compact_outputs,
        "detail_truncated": True,
        "omitted_output_row_count": omitted_rows,
    })
    if _part_size(compacted) <= max_part_bytes:
        return compacted

    # 第 2 级瘦身：截断超量值列发现并同步收敛对应 bindings，保留首批 50 条供首屏核对。
    orig_findings = list(compacted.value_column_findings or [])
    orig_unresolved = list(compacted.unresolved_value_columns or [])
    orig_finding_ids = {item.finding_id for item in orig_findings} | {item.finding_id for item in orig_unresolved}
    kept_findings = orig_findings[:COMPACT_TABLE_MAX_FINDINGS] if compacted.value_column_findings is not None else None
    kept_unresolved = orig_unresolved[:COMPACT_TABLE_MAX_FINDINGS] if compacted.unresolved_value_columns is not None else None
    kept_ids = {item.finding_id for item in (kept_findings or ())} | {item.finding_id for item in (kept_unresolved or ())}
    omitted_findings = max(0, len(orig_finding_ids - kept_ids))
    kept_bindings = compacted.value_column_review_bindings
    if kept_bindings is not None:
        filtered_bindings = []
        for binding in kept_bindings:
            cells = [cell for cell in binding.cells if cell.finding_id in kept_ids]
            if cells:
                filtered_bindings.append(binding.model_copy(update={"cells": cells}))
        kept_bindings = filtered_bindings or None
    compacted = compacted.model_copy(update={
        "value_column_findings": kept_findings,
        "unresolved_value_columns": kept_unresolved,
        "value_column_review_bindings": kept_bindings,
        "detail_truncated": True,
        "omitted_findings_count": omitted_findings,
    })
    if _part_size(compacted) <= max_part_bytes:
        return compacted

    # 第 3 级保底瘦身：优先保留 blocker flags 至多 50 条，必要时进一步收敛超长跨页 span/fragment。
    if len(compacted.flags) > COMPACT_TABLE_MAX_FLAGS:
        ordered_flags = sorted(compacted.flags, key=lambda item: (0 if item.severity == "blocker" else 1))
        omitted_findings += len(ordered_flags) - COMPACT_TABLE_MAX_FLAGS
        compacted = compacted.model_copy(update={
            "flags": ordered_flags[:COMPACT_TABLE_MAX_FLAGS],
            "omitted_findings_count": omitted_findings,
        })
    if _part_size(compacted) <= max_part_bytes:
        return compacted
    return compacted.model_copy(update={
        "value_column_findings": (compacted.value_column_findings or [])[:10] if compacted.value_column_findings is not None else None,
        "unresolved_value_columns": (compacted.unresolved_value_columns or [])[:10] if compacted.unresolved_value_columns is not None else None,
        "value_column_review_bindings": None,
        "source_spans": compacted.source_spans[:20],
        "outputs": [output.model_copy(update={"fragments": output.fragments[:20]}) for output in compacted.outputs[:20]],
        "detail_truncated": True,
    })


def _parts(read, block):
    for side, document in (("source", read.source_ir), ("target", read.target_content_ir)):
        if document is None:
            continue
        current = next((item for item in document.blocks if item.id == block.id), None)
        if current is None:
            continue
        units = read.source_units if side == "source" else read.target_units
        has_caption_alias = preserves_annotation_positions(document) and current.caption_text_alias_index is not None
        if current.text and not has_caption_alias:
            unit = f"{block.id}.text"
            yield from _text_parts("text", side, "text", current.text, unit_id=unit if unit in units else None)
        for index, text in enumerate(current.list_items or []):
            unit = f"{block.id}.list_items.{index:04d}"
            yield from _text_parts("list_item", side, "list_items", text, index=index, unit_id=unit if unit in units else None)
        for field_name in TRANSLATION_ANNOTATION_FIELDS:
            kind = "caption" if field_name == "captions" else "footnote"
            for index, text in enumerate(getattr(current, field_name)):
                unit = annotation_item_id(block.id, field_name, index)
                yield from _text_parts(kind, side, field_name, text, index=index, unit_id=unit if unit in units else None)
        if current.latex:
            yield from _text_parts("latex", side, "latex", current.latex)
        if current.html:
            table_units = [(target, text) for target, text in units.values() if target.block_id == block.id and target.field == "html"]
            if table_units:
                for target, text in table_units:
                    yield from _text_parts("table_text", side, "html", text, index=target.index, unit_id=target.item_id)
            else:
                text = BeautifulSoup(current.html, "html.parser").get_text(" ", strip=True)
                yield from _text_parts("table_text", side, "html", text)
    # raw HTML 只消费原始来源账本；目标 normalized HTML 从不冒充 source raw。
    document = read.source_ir or read.basis
    for group in document.metadata.logical_table_groups:
        for fragment in group.fragments:
            if fragment.block_id != block.id and fragment.render_owner_block_id != block.id:
                continue
            raw = fragment.raw_html
            summary = html.escape(raw[:HTML_SUMMARY_CHARS])[:HTML_SUMMARY_CHARS] if raw is not None else None
            yield Part(kind="html_summary", side="source", field="raw_html", fragment_id=fragment.fragment_id,
                text=summary, total_chars=len(raw) if raw is not None else 0,
                truncated=raw is not None and (len(raw) > HTML_SUMMARY_CHARS or len(html.escape(raw[:HTML_SUMMARY_CHARS])) > HTML_SUMMARY_CHARS),
                html_state=fragment.html_state, sha256=hashlib.sha256(raw.encode()).hexdigest() if raw is not None else None)
    for term in read.terms:
        if read.source_units[term.unit_id][0].block_id == block.id:
            yield Part(kind="term", side="shared", field="glossary_trace", unit_id=term.unit_id, term=term)
    for _, item_ids, evidence in read.batch_evidence:
        block_item_ids = sorted(item_id for item_id in item_ids if read.source_units[item_id][0].block_id == block.id)
        if block_item_ids:
            yield Part(kind="batch", side="shared", field="integrity", batch=evidence)
        # 同块的注释可能分在不同批次；附上该注释的稳定 ID 供逐项核对。
        for item_id in block_item_ids:
            if read.source_units[item_id][0].field in TRANSLATION_ANNOTATION_FIELDS:
                yield Part(kind="batch", side="shared", field="integrity", unit_id=item_id, batch=evidence)
    for table in read.tables:
        if block.id in table.member_block_ids:
            yield Part(kind="table", side="shared", field="table", table=_compact_table_part(table))
    for reference in read.references:
        if reference.block_id == block.id:
            yield Part(kind="reference", side="shared", field="reference", reference=reference)


def _page(items, start, limit, *, reserve=65536):
    """按实际 JSON 字节控制页预算；超大结构不截断后冒充完整。"""
    if reserve > MAX_RESPONSE_BYTES:
        raise _ContentLimit()
    result, size, next_index, count = [], reserve, None, 0
    for index, item in enumerate(items):
        count = index + 1
        if index < start:
            continue
        length = len(item.model_dump_json().encode())
        if length + reserve > MAX_RESPONSE_BYTES:
            raise _ContentLimit()
        if len(result) >= limit or size + length > MAX_RESPONSE_BYTES:
            next_index = index
            break
        result.append(item)
        size += length
    if start and start >= count:
        raise ApplicationError("invalid_request", "分页游标位置无效。", reason_code="invalid_review_cursor")
    return result, next_index


def _normalize_query(q: str | None) -> str | None:
    if q is None:
        return None
    if not isinstance(q, str) or len(q) > 120:
        raise ApplicationError("validation_error", "搜索关键字长度无效。")
    normalized = q.strip()
    return normalized or None


def _filters_digest(*, source_page_index=None, block_type=None, problem="all", severity="all",
                    table_id=None, q=None) -> str:
    payload = dict(source_page_index=source_page_index, block_type=block_type, problem=problem, severity=severity)
    if table_id is not None:
        payload["table_id"] = table_id
    if q is not None:
        payload["q"] = q.lower()
    return digest(payload).removeprefix("sha256:")


def _block_matches_query(read: _Read, row: Block, needle: str) -> bool:
    if needle in row.block_id.lower() or needle in row.excerpt.lower():
        return True
    if any(needle in tid.lower() for tid in row.table_ids):
        return True
    if read.manifest is not None:
        raw = read.manifest.raw_blocks_by_id.get(row.block_id)
        if raw is not None:
            for text in (raw.text, raw.latex, *(raw.list_items or ()), *raw.captions, *raw.footnotes):
                if isinstance(text, str) and needle in text.lower():
                    return True
    for unit_map in (read.source_units, read.target_units):
        for target, text in unit_map.values():
            if target.block_id == row.block_id and needle in text.lower():
                return True
    return False


def _filter_blocks(read: _Read, *, source_page_index=None, block_type=None, problem="all",
                   severity="all", table_id=None, q=None) -> list[Block]:
    all_rows = list(read.manifest.ordered_blocks) if read.manifest is not None else (
        [_block(read, block) for block in sorted(read.basis.blocks, key=lambda item: (item.order, item.id))]
        if read.basis else []
    )
    needle = q.lower() if q else None
    return [
        row for row in all_rows
        if (source_page_index is None or any(span.source_page_index == source_page_index for span in row.source_spans))
        and (block_type is None or row.block_type == block_type)
        and (problem == "all" or row.flags)
        and (severity == "all" or any(flag.severity == severity for flag in row.flags))
        and (table_id is None or table_id in row.table_ids)
        and (needle is None or _block_matches_query(read, row, needle))
    ]


def list_blocks(service, job_id, *, user, limit=50, cursor=None, source_page_index=None,
                block_type=None, problem="all", severity="all", table_id=None, q=None):
    with _storage():
        service.review_api_job(job_id, user)
    parsed = service.review_cursor(cursor, "review_blocks", job_id, limit)
    q_norm = _normalize_query(q)
    if (source_page_index is not None and (type(source_page_index) is not int or source_page_index < 0)
            or block_type not in {None, "heading", "paragraph", "table", "image", "list", "formula"}
            or problem not in {"all", "flagged"} or severity not in {"all", "blocker", "warning", "info"}
            or (table_id is not None and (not isinstance(table_id, str) or not table_id.strip() or len(table_id) > 160))):
        raise ApplicationError("validation_error", "审核筛选条件无效。")
    filters = _filters_digest(
        source_page_index=source_page_index, block_type=block_type, problem=problem,
        severity=severity, table_id=table_id, q=q_norm,
    )
    if parsed and parsed.filter_sha256 != filters:
        raise ApplicationError("invalid_request", "分页筛选条件已变化。", reason_code="invalid_review_cursor")
    read = _load(service, job_id, user)
    if parsed and parsed.snapshot_id != read.snapshot.snapshot_id:
        raise _changed()
    rows = _filter_blocks(
        read, source_page_index=source_page_index, block_type=block_type,
        problem=problem, severity=severity, table_id=table_id, q=q_norm,
    )
    try:
        items, next_index = _page(iter(rows), parsed.next_index if parsed else 0, limit)
    except _ContentLimit:
        items, next_index, read.limited = [], None, True
    available_pages = list(read.manifest.available_source_pages) if read.manifest is not None and not read.limited else []
    problem_counts = dict(read.manifest.problem_counts) if read.manifest is not None and not read.limited and read.basis is not None else None
    manifest_sha256 = read.manifest.manifest_sha256 if read.manifest is not None and not read.limited and read.basis is not None else None
    response = DocumentReviewBlocksResponse(
        job_id=job_id,
        source=project_source(read.job, read.result),
        content_snapshot=read.snapshot,
        availability="unavailable" if read.limited else "available" if read.basis else "not_ready",
        reason_code="review_content_limit_exceeded" if read.limited else None,
        total=len(rows),
        items=items,
        next_cursor=encode_cursor(ReviewBlocksCursor(
            job_id=job_id,
            snapshot_id=read.snapshot.snapshot_id,
            filter_sha256=filters,
            next_index=next_index,
        )) if next_index is not None else None,
        available_source_pages=available_pages,
        problem_counts=problem_counts,
        review_manifest_sha256=manifest_sha256,
    )
    read.finish()
    return response


def locate_block(
    service,
    job_id,
    *,
    user,
    block_id=None,
    table_id=None,
    source_page_index=None,
    block_type=None,
    problem="all",
    severity="all",
    q=None,
    limit=50,
):
    """直接定位目标块/表/源页所在分页窗口，免去大文档前端从头翻页。"""
    with _storage():
        service.review_api_job(job_id, user)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ApplicationError("validation_error", "分页数量必须为 1 到 100 的整数。")
    q_norm = _normalize_query(q)
    if (source_page_index is not None and (type(source_page_index) is not int or source_page_index < 0)
            or block_type not in {None, "heading", "paragraph", "table", "image", "list", "formula"}
            or problem not in {"all", "flagged"} or severity not in {"all", "blocker", "warning", "info"}
            or (block_id is not None and (not isinstance(block_id, str) or not block_id.strip() or len(block_id) > 160))
            or (table_id is not None and (not isinstance(table_id, str) or not table_id.strip() or len(table_id) > 160))):
        raise ApplicationError("validation_error", "定位筛选条件无效。")
    if block_id is None and table_id is None and source_page_index is None and q_norm is None:
        raise ApplicationError("validation_error", "至少需要提供 block_id、table_id、source_page_index 或 q 之一。")

    read = _load(service, job_id, user)
    if read.limited:
        raise ApplicationError("conflict", "审核内容超出固定阅读预算。", reason_code="review_content_limit_exceeded")
    # 定位接口保留整篇/筛选流上下文（不把定位目标本身收窄为 filter_sha256），以便返回游标无缝续拉邻页。
    rows = _filter_blocks(
        read, source_page_index=None, block_type=block_type,
        problem=problem, severity=severity, table_id=None, q=q_norm,
    )
    target_idx: int | None = None
    if block_id is not None:
        target_idx = next((idx for idx, row in enumerate(rows) if row.block_id == block_id), None)
    elif table_id is not None:
        target_idx = next((idx for idx, row in enumerate(rows) if table_id in row.table_ids), None)
    elif source_page_index is not None:
        target_idx = next(
            (idx for idx, row in enumerate(rows) if any(span.source_page_index == source_page_index for span in row.source_spans)),
            None,
        )
    elif rows:
        target_idx = 0
    if target_idx is None:
        raise ApplicationError("not_found", "当前文档中不存在匹配的内容块。", reason_code="review_block_not_found")

    window_start = (target_idx // limit) * limit
    try:
        window_items, next_index = _page(iter(rows), window_start, limit)
    except _ContentLimit:
        raise ApplicationError("conflict", "目标内容块窗口超出固定阅读预算。", reason_code="review_content_limit_exceeded") from None
    # 若因单页字节预算收窄导致 target_idx 未落入 window_items，回退以 target_idx 为起点切片，确保命中块必在窗口内。
    if all(item.block_id != rows[target_idx].block_id for item in window_items):
        window_start = target_idx
        try:
            window_items, next_index = _page(iter(rows), window_start, limit)
        except _ContentLimit:
            raise ApplicationError("conflict", "目标内容块窗口超出固定阅读预算。", reason_code="review_content_limit_exceeded") from None

    filters = _filters_digest(
        source_page_index=None, block_type=block_type, problem=problem, severity=severity, table_id=None, q=q_norm,
    )
    page_cursor = (
        encode_cursor(ReviewBlocksCursor(
            job_id=job_id, snapshot_id=read.snapshot.snapshot_id, filter_sha256=filters, next_index=window_start,
        ))
        if window_start > 0 else None
    )
    next_cursor = (
        encode_cursor(ReviewBlocksCursor(
            job_id=job_id, snapshot_id=read.snapshot.snapshot_id, filter_sha256=filters, next_index=next_index,
        ))
        if next_index is not None else None
    )
    available_pages = list(read.manifest.available_source_pages) if read.manifest is not None else []
    problem_counts = dict(read.manifest.problem_counts) if read.manifest is not None and read.basis is not None else None
    manifest_sha256 = read.manifest.manifest_sha256 if read.manifest is not None and read.basis is not None else None
    response = DocumentReviewBlockLocateResponse(
        job_id=job_id,
        source=project_source(read.job, read.result),
        content_snapshot=read.snapshot,
        block=rows[target_idx],
        index_in_filtered=target_idx,
        total=len(rows),
        window_start=window_start,
        page_cursor=page_cursor,
        next_cursor=next_cursor,
        prev_block_id=rows[target_idx - 1].block_id if target_idx > 0 else None,
        next_block_id=rows[target_idx + 1].block_id if target_idx + 1 < len(rows) else None,
        available_source_pages=available_pages,
        problem_counts=problem_counts,
        review_manifest_sha256=manifest_sha256,
        window_items=window_items,
    )
    read.finish()
    return response


def get_block(service, job_id, block_id, *, user, snapshot_id, limit=20, cursor=None):
    with _storage():
        service.review_api_job(job_id, user)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ApplicationError("validation_error", "内容分页数量必须为 1 到 50 的整数。")
    parsed = service.review_cursor(cursor, "review_block_content", job_id, limit)
    if parsed and (parsed.block_id != block_id or parsed.snapshot_id != snapshot_id):
        raise ApplicationError("invalid_request", "内容分页游标不匹配。", reason_code="invalid_review_cursor")
    if not isinstance(snapshot_id, str) or re.fullmatch(r"[0-9a-f]{64}", snapshot_id) is None:
        raise ApplicationError("validation_error", "内容快照标识无效。")
    read = _load(service, job_id, user)
    if snapshot_id != read.snapshot.snapshot_id:
        raise _changed()
    if read.limited:
        raise ApplicationError("conflict", "审核内容超出固定阅读预算。", reason_code="review_content_limit_exceeded")
    block = next((block for block in read.basis.blocks if block.id == block_id), None) if read.basis else None
    if block is None:
        raise ApplicationError("not_found", "当前文档中不存在该内容块。", reason_code="review_block_not_found")
    projected = _block(read, block)
    try:
        items, next_index = _page(_parts(read, block), parsed.next_index if parsed else 0, limit,
            reserve=len(projected.model_dump_json().encode()) + 16384)
    except _ContentLimit:
        raise ApplicationError("conflict", "该内容块超出固定阅读预算。", reason_code="review_content_limit_exceeded") from None
    response = DocumentReviewBlockDetailResponse(job_id=job_id, source=project_source(read.job, read.result),
        content_snapshot=read.snapshot, block=projected, items=items, next_cursor=encode_cursor(ReviewBlockContentCursor(
            job_id=job_id, snapshot_id=snapshot_id, block_id=block_id, next_index=next_index)) if next_index is not None else None)
    read.finish()
    return response
