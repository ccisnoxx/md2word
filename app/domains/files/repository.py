from __future__ import annotations

# app/domains/files/repository.py: 定义 document_files metadata repository 端口。

from collections.abc import Sequence
from datetime import datetime
from contextlib import AbstractContextManager
from typing import Any, Protocol

from app.domains.files.models import DocumentFileRecord


class DocumentFileReaderProtocol(Protocol):
    """读取会话只提供主件与发布保护观察，不共享业务结果或事务快照。"""

    def get_document_file(self, file_id: str) -> DocumentFileRecord | None: ...
    def is_document_file_protected(self, file_id: str) -> bool: ...


class DocumentFileRepositoryProtocol(DocumentFileReaderProtocol, Protocol):
    """文件创建为 insert-if-absent-and-equal，物化和生命周期写入按 file 串行。"""

    def read_session(self) -> AbstractContextManager[DocumentFileReaderProtocol]: ...
    def reserve_document_file_deletion(self, file_id: str, *, claim_id: str, now: datetime) -> DocumentFileRecord: ...
    def reclaim_document_file_deletion(
        self,
        file_id: str,
        *,
        new_claim_id: str,
        now: datetime,
        expected_claim_id: str | None = None,
        lease_seconds: int = 300,
        allow_pending_upload: bool = False,
    ) -> DocumentFileRecord: ...
    def finish_document_file_deletion(
        self,
        file_id: str,
        *,
        claim_id: str,
        now: datetime,
        metadata_patch: dict[str, Any] | None = None,
    ) -> DocumentFileRecord: ...
    def create_document_file(self, record: DocumentFileRecord) -> DocumentFileRecord: ...
    def list_document_files(self) -> list[DocumentFileRecord]: ...
    def sum_active_document_file_bytes(self) -> int: ...
    def summarize_document_file_retention_counts(self) -> dict[str, int]: ...
    def list_expired_document_file_candidates(self, *, now_utc_us: int) -> list[DocumentFileRecord]: ...
    def list_protected_file_ids(self, file_ids: Sequence[str]) -> set[str]: ...
    def list_document_files_for_job(
        self,
        job_id: str,
        *,
        include_file_ids: Sequence[str] = (),
        file_types: Sequence[str] | None = None,
    ) -> list[DocumentFileRecord]: ...
    def list_document_files_by_normalized_object_keys(
        self,
        normalized_keys: Sequence[str],
        *,
        include_null_keys: bool = False,
    ) -> list[DocumentFileRecord]: ...
    def update_document_file(self, file_id: str, **patch: Any) -> DocumentFileRecord: ...
    def materialize_prepared_result(self, descriptor: DocumentFileRecord) -> DocumentFileRecord: ...
    def expire_document_file(self, file_id: str, *, now: datetime) -> DocumentFileRecord: ...
