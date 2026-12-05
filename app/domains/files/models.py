from __future__ import annotations

# app/domains/files/models.py: 定义独立文件资产的元数据记录和 OSS 引用字段。

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictInt

from app.domains.resources.models import utc_now


DocumentFileType = Literal[
    "source_pdf",
    "mineru_raw_result",
    "document_ir",
    "image_asset",
    "image_assets_archive",
    "generated_word",
    "word_preview_pdf",
    "word_preview_page",
    "word_preview_manifest",
    "quality_report",
    "translation_batch_result",
    "ai_call_log",
    "ai_debug_archive",
    "template_docx",
    "template_config",
    "term_file",
]
WORD_PREVIEW_FILE_TYPES = frozenset({"word_preview_pdf", "word_preview_page", "word_preview_manifest"})


DocumentFileStatus = Literal["pending_upload", "uploaded", "expired", "deleted"]
# 与 DocumentFileStatus 严格闭合的活跃状态集合，供数据库覆盖索引聚合与到期过滤共用。
ACTIVE_DOCUMENT_FILE_STATUSES: tuple[DocumentFileStatus, ...] = ("pending_upload", "uploaded", "expired")
DocumentFileStorageProvider = Literal["local_file", "local_object", "s3"]
DocumentFileArtifactLifecycle = Literal["staging", "registered", "expired", "deleting", "deleted"]


class DocumentFileRecord(BaseModel):
    """独立文件资产元数据；二进制只通过 object_key 指向文件存储。"""

    id: str
    tenant_id: str
    company_id: str
    file_type: DocumentFileType
    storage_provider: DocumentFileStorageProvider
    bucket: str
    object_key: str
    original_filename: str
    mime_type: str
    size_bytes: int
    job_id: str | None = None
    checksum_sha256: str | None = None
    etag: str | None = None
    status: DocumentFileStatus = "pending_upload"
    expires_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    deletion_claim: str | None = None
    review_source_revision: StrictInt = Field(default=0, ge=0)
    created_by: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @property
    def artifact_lifecycle(self) -> DocumentFileArtifactLifecycle:
        """只读派生对象生命周期态，不污染既有 metadata 字典契约。"""
        if self.status == "deleted":
            return "deleted"
        if self.deletion_claim is not None:
            return "deleting"
        if self.status == "pending_upload":
            return "staging"
        if self.status == "expired":
            return "expired"
        return "registered"
