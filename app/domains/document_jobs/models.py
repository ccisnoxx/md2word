from __future__ import annotations

# app/domains/document_jobs/models.py: 定义 PDF 到 Word 业务任务的状态机和事件模型。

from datetime import datetime
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt, model_validator

from app.domains.files.models import DocumentFileRecord
from app.domains.document_jobs.preview_state import WordPreviewState
from app.domains.document_jobs.review import ReviewBinding, ReviewStatus
from app.domains.resources.models import utc_now
from app.domains.translation.modes import DocumentJobMode, DocumentLanguage


DocumentJobStatus = Literal["pending", "queued", "running", "succeeded", "failed", "canceled"]
DocumentJobStage = Literal[
    "uploaded",
    "parsing",
    "parsed",
    "ir_converting",
    "translating",
    "translation_validating",
    "rendering",
    "quality_checking",
    "uploading",
    "completed",
    "failed",
    "canceled",
]
DocumentJobTranslationBatchStatus = Literal[
    "pending",
    "queued",
    "running",
    "succeeded",
    "failed",
    "split",
    "canceled",
]
DocumentJobEventLevel = Literal["info", "warning", "error"]
DocumentJobTranslationQaStatus = Literal["unreviewed", "approved", "needs_fix", "blocked"]
DocumentJobQualityStatus = Literal["pending", "passed", "warning", "blocked"]
DocumentJobReviewStatus = ReviewStatus
DocumentJobDeliveryStatus = Literal["internal_draft", "ready_to_publish", "published"]
DocumentJobTranslationQaIssueType = Literal[
    "translation",
    "terminology",
    "layout",
    "source_quality",
    "artifact_missing",
    "other",
]
DocumentJobEventType = Literal[
    "published",
    "preview_started",
    "preview_succeeded",
    "preview_failed",
    "preview_retry_requested",
    "job_created",
    "job_archived",
    "job_unarchived",
    "job_deleted",
    "job_delete_failed",
    "job_cloned",
    "job_canceled",
    "job_cancel_external_work_may_continue",
    "job_cancellation_settled",
    "stage_started",
    "stage_succeeded",
    "stage_failed",
    "file_registered",
    "retry_requested",
    "download_authorized",
    "ai_call_logged",
    "debug_archive_saved",
    "translation_batch_queued",
    "translation_batch_running",
    "translation_batch_succeeded",
    "translation_batch_split",
    "translation_batch_failed",
    "translation_qa_updated",
    "mineru_callback_received",
    "mineru_callback_queued",
    "mineru_callback_processed",
    "mineru_callback_ignored",
    "recovery_replay_queued",
    "recovery_callback_ignored",
]
DocumentJobCallbackMessageKind = Literal["mineru_result_callback"]
DocumentJobCallbackMessageStatus = Literal["pending", "running", "processed", "failed", "ignored"]


DOCUMENT_JOB_ALLOWED_STAGES_BY_STATUS: dict[DocumentJobStatus, set[DocumentJobStage]] = {
    "pending": {"uploaded"},
    "queued": {"uploaded"},
    "running": {
        "parsing", "parsed", "ir_converting", "translating", "translation_validating",
        "rendering", "quality_checking", "uploading",
    },
    "succeeded": {"completed"},
    "failed": {"failed"},
    "canceled": {"canceled"},
}


class DocumentJobPreparedResult(BaseModel):
    """已通过质量检查且写入完成的结果凭据；首次持久化后身份不可替换。"""

    protocol_version: StrictInt = Field(default=1, ge=1, le=1)
    generation: StrictInt = Field(ge=0)
    document_ir_file_id: str
    file: DocumentFileRecord

    @model_validator(mode="after")
    def _validate_descriptor(self) -> "DocumentJobPreparedResult":
        file = self.file
        if file.file_type != "generated_word" or file.status != "uploaded":
            raise ValueError("结果凭据必须描述已写入的主 DOCX。")
        if not file.checksum_sha256 or re.fullmatch(r"sha256:[0-9a-f]{64}", file.checksum_sha256) is None:
            raise ValueError("结果凭据缺少 SHA-256。")
        if file.size_bytes <= 0 or not file.object_key or file.expires_at is None:
            raise ValueError("结果凭据的对象描述不完整。")
        return self


class DocumentJobMinerUUpload(BaseModel):
    """实际送出的 PDF 字节绑定随本次批次一起持久化。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    source_file_id: str = Field(min_length=1)
    source_pdf_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    parse_generation: int = Field(ge=0)


DocumentJobDeletionState = Literal["active", "delete_requested", "deleting", "delete_failed", "deleted"]
DocumentJobStageLeaseSubphase = Literal["mineru_upload", "mineru_download", "ir_converting", "rendering"]
DocumentJobDeletionItemStatus = Literal["pending", "deleting", "deleted", "already_missing", "kept", "failed"]
DocumentJobDeletionKeepCategory = Literal[
    "already_deleted",
    "publication_protected",
    "shared_resource",
    "pending_upload",
    "unsupported_storage",
    "s3_kill_switch",
    "s3_dry_run",
    "missing_object_key",
]


class DocumentJobDeletionPlanItem(BaseModel):
    """持久化于任务 payload 内的单个文件删除计划条目与最近执行状态。"""

    model_config = ConfigDict(extra="forbid")

    file_id: str
    file_type: str | None = None
    storage_provider: str | None = None
    object_key: str | None = None
    expected_checksum: str | None = None
    version_id: str | None = None
    action: Literal["delete", "keep"]
    keep_category: DocumentJobDeletionKeepCategory | None = None
    delete_status: DocumentJobDeletionItemStatus = "pending"
    attempt_count: int = Field(default=0, ge=0)
    claim_id: str | None = None
    last_error_code: str | None = None
    reason: str = ""
    s3_receipt: dict[str, Any] | None = None


class DocumentJobDeletionPlanRecord(BaseModel):
    """持久化于任务 payload 内的可恢复删除状态机计划。"""

    model_config = ConfigDict(extra="forbid")

    plan_id: str
    requested_by: str
    delete_reason: str
    requested_at: datetime
    started_at: datetime | None = None
    updated_at: datetime
    completed_at: datetime | None = None
    attempt_count: int = Field(default=0, ge=0)
    last_error_code: str | None = None
    items: list[DocumentJobDeletionPlanItem] = Field(default_factory=list)


DocumentJobCancellationSettlementState = Literal["settled", "pending_settlement"]
DocumentJobCancellationExternalSource = Literal["mineru_parse", "translation_batch"]


class DocumentJobCancellationPropagationAction(BaseModel):
    """单条取消传播动作的脱敏记录（不伪造上游未支持的远端取消）。"""

    model_config = ConfigDict(extra="forbid")

    target_type: Literal["job_queue", "translation_batch", "mineru_provider", "translation_provider"]
    target_id: str | None = None
    outcome: Literal[
        "revoked",
        "canceled",
        "cooperative_abort_scheduled",
        "unsupported_by_provider",
        "not_applicable",
        "failed",
    ]
    detail: str = ""


class DocumentJobCancellationSettlement(BaseModel):
    """任务取消对账状态：区分“无外部在途工作已收敛”与“外部工作可能仍在继续待对账”。"""

    model_config = ConfigDict(extra="forbid")

    state: DocumentJobCancellationSettlementState = "settled"
    external_work_may_continue: bool = False
    requested_at: datetime
    settled_at: datetime | None = None
    settlement_reason: str | None = None
    pending_external_sources: list[DocumentJobCancellationExternalSource] = Field(default_factory=list)
    propagation_actions: list[DocumentJobCancellationPropagationAction] = Field(default_factory=list)


class DocumentJobStageLease(BaseModel):
    """主任务单阶段执行租约与 fencing token（仅内部持久化，不对外暴露）。"""

    generation: int = Field(ge=0)
    stage: DocumentJobStage
    subphase: DocumentJobStageLeaseSubphase
    lease_owner: str
    lease_token: str
    fencing_token: int = Field(ge=1)
    acquired_at: datetime
    heartbeat_at: datetime
    expires_at: datetime


class DocumentJobRecord(BaseModel):
    """一次 PDF 到 Word 业务任务；P0 先只作为 metadata 权威记录。"""

    id: str
    tenant_id: str
    company_id: str
    created_by: str
    source_file_id: str
    source_job_id: str | None = None
    mode: DocumentJobMode = "direct_pdf_to_word"
    document_language: DocumentLanguage = "auto"
    status: DocumentJobStatus = "pending"
    stage: DocumentJobStage = "uploaded"
    progress: int = Field(default=0, ge=0, le=100)
    template_version_id: str
    term_version_id: str | None = None
    result_file_id: str | None = None
    prepared_result: DocumentJobPreparedResult | None = None
    word_preview_state: WordPreviewState | None = None
    mineru_raw_result_file_id: str | None = None
    source_document_ir_file_id: str | None = None
    document_ir_file_id: str | None = None
    image_asset_file_ids: list[str] = Field(default_factory=list)
    debug_full_text_enabled: bool = False
    mineru_batch_id: str | None = None
    mineru_data_id: str | None = None
    mineru_upload_binding: DocumentJobMinerUUpload | None = None
    mineru_callback_seed: str | None = None
    failed_stage: DocumentJobStage | None = None
    error_code: str | None = None
    error_message: str | None = None
    retry_count: int = 0
    failure_retry_count: StrictInt | None = Field(default=None, ge=0)
    current_generation_retry_count: StrictInt | None = Field(default=None, ge=0)
    manual_generation_count: StrictInt | None = Field(default=None, ge=0)
    timeout_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    canceled_at: datetime | None = None
    cancellation_settlement: DocumentJobCancellationSettlement | None = None
    archived_at: datetime | None = None
    archived_by: str | None = None
    deleted_at: datetime | None = None
    deleted_by: str | None = None
    delete_reason: str | None = None
    deletion_state: DocumentJobDeletionState | None = None
    deletion_plan: DocumentJobDeletionPlanRecord | None = None
    quality_status: DocumentJobQualityStatus = "pending"
    current_publication_id: str | None = None
    current_review_record_id: str | None = None
    review_sequence: StrictInt = Field(default=0, ge=0)
    current_review_binding: ReviewBinding | None = None
    review_status: DocumentJobReviewStatus = "unreviewed"
    delivery_status: DocumentJobDeliveryStatus = "internal_draft"
    quality_summary: dict[str, JsonValue] = Field(default_factory=dict)
    translation_qa_status: DocumentJobTranslationQaStatus = "unreviewed"
    translation_qa_issue_type: DocumentJobTranslationQaIssueType | None = None
    translation_qa_note: str | None = None
    translation_qa_reviewed_by: str | None = None
    translation_qa_reviewed_at: datetime | None = None
    request_snapshot: dict[str, Any] = Field(default_factory=dict)
    stage_lease: DocumentJobStageLease | None = None
    stage_lease_sequence: int = Field(default=0, ge=0)
    dispatched_task_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @property
    def effective_deletion_state(self) -> DocumentJobDeletionState:
        """统一推导删除状态机当前态，兼容无 deletion_state 字段的历史记录。"""
        if self.deletion_state is not None:
            return self.deletion_state
        return "deleted" if self.deleted_at is not None else "active"

    @property
    def is_deleting_or_deleted(self) -> bool:
        """只要任务已进入删除流程或已删除，即对所有非删除动作与默认列表隔离。"""
        return self.effective_deletion_state != "active"

    @property
    def bound_mineru_language(self) -> str | None:
        """读取已绑定的原始语言值，供执行和历史追溯使用。"""
        resources = self.request_snapshot.get("resources")
        mineru = resources.get("mineru") if isinstance(resources, dict) else None
        if isinstance(mineru, dict):
            language = mineru.get("language")
            if isinstance(language, str) and language:
                return language
        language = self.request_snapshot.get("mineru_language")
        return language if isinstance(language, str) and language else None

    @model_validator(mode="after")
    def _validate_state(self) -> "DocumentJobRecord":
        if (self.current_review_record_id is None) != (self.current_review_binding is None):
            raise ValueError("当前复核引用与绑定必须同时存在或同时清空。")
        if self.current_review_record_id is not None and self.review_sequence == 0:
            raise ValueError("当前复核引用缺少正式序号。")
        allowed_stages = DOCUMENT_JOB_ALLOWED_STAGES_BY_STATUS[self.status]
        if self.stage not in allowed_stages:
            raise ValueError(f"document job 状态不允许阶段: status={self.status} stage={self.stage}")
        if self.review_status == "approved":
            if self.status != "succeeded" or not self.result_file_id or self.quality_status == "blocked":
                raise ValueError("批准复核要求执行成功、当前主件和非阻断质量。")
        if self.delivery_status in {"ready_to_publish", "published"}:
            if (self.quality_status not in {"passed", "warning"} or self.review_status != "approved"
                    or self.status != "succeeded" or not self.result_file_id):
                raise ValueError("交付晋升要求质量通过或警告、已批准复核及成功的当前主件。")
        receipt = self.prepared_result
        if receipt is not None:
            if self.stage not in {"uploading", "completed", "failed", "canceled"}:
                raise ValueError("结果凭据仅能保留在上传阶段或终态。")
            if receipt.generation != self.retry_count or receipt.document_ir_file_id != self.document_ir_file_id:
                raise ValueError("结果凭据与当前代或最终 IR 不一致。")
            if (receipt.file.tenant_id, receipt.file.company_id, receipt.file.job_id) != (self.tenant_id, self.company_id, self.id):
                raise ValueError("结果凭据与任务归属不一致。")
            if ((self.status == "succeeded" or self.result_file_id is not None)
                    and self.result_file_id != receipt.file.id):
                raise ValueError("任务主件与选定的结果凭据不一致。")
        lease = self.stage_lease
        if lease is not None:
            if self.status != "running":
                raise ValueError("阶段执行租约仅能保留在 running 状态。")
            if lease.generation != self.retry_count:
                raise ValueError("阶段执行租约代数与当前代不一致。")
            if lease.fencing_token > self.stage_lease_sequence:
                raise ValueError("阶段执行租约 fencing_token 不能超过单调序号。")
        return self


class DocumentJobEventRecord(BaseModel):
    """记录 document_job 阶段事件；payload 默认只放非敏感摘要。"""

    id: str
    tenant_id: str
    company_id: str
    job_id: str
    created_by: str
    stage: DocumentJobStage
    level: DocumentJobEventLevel = "info"
    event_type: DocumentJobEventType
    message: str
    payload: dict[str, Any] = Field(default_factory=dict)
    duration_ms: int | None = None
    trace_id: str | None = None
    created_at: datetime = Field(default_factory=utc_now)


class DocumentJobCallbackMessage(BaseModel):
    """document_jobs 专用 MinerU callback 消息；HTTP 只落消息，Worker 幂等消费。"""

    id: str
    job_id: str
    kind: DocumentJobCallbackMessageKind = "mineru_result_callback"
    status: DocumentJobCallbackMessageStatus = "pending"
    job_retry_count: int = 0
    dedupe_key: str
    payload: dict[str, Any] = Field(default_factory=dict)
    attempts: int = 0
    trace_id: str | None = None
    lease_owner: str | None = None
    lease_token: str | None = None
    leased_at: datetime | None = None
    lease_expires_at: datetime | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class DocumentJobTranslationBatchRecord(BaseModel):
    """Provider translation batch state for one DocumentIR translation generation."""

    id: str
    job_id: str
    job_retry_count: int = 0
    generation: int = 0
    root_batch_id: str
    parent_batch_id: str | None = None
    status: DocumentJobTranslationBatchStatus = "pending"
    page_start: int | None = None
    page_end: int | None = None
    item_ids: list[str] = Field(default_factory=list)
    item_count: int = 0
    char_count: int = 0
    split_level: int = 0
    attempt_count: int = 0
    max_attempts: int = 2
    deterministic_batch_count: int = 1
    provider_call_budget: int = 12
    source_document_ir_file_id: str
    language_pair: str
    term_version_id: str | None = None
    term_snapshot_hash: str | None = None
    lease_owner: str | None = None
    leased_at: datetime | None = None
    lease_expires_at: datetime | None = None
    dispatched_task_id: str | None = None
    result_file_id: str | None = None
    ai_call_log_file_ids: list[str] = Field(default_factory=list)
    debug_archive_file_ids: list[str] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    response_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False
    truncation_retry: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
