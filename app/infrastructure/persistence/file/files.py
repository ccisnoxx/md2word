from __future__ import annotations

# app/infrastructure/persistence/file/files.py: file backend的正式文档文件仓储。

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import datetime
from typing import Any

from app.domains.files.models import ACTIVE_DOCUMENT_FILE_STATUSES, DocumentFileRecord
from app.domains.files.repository import DocumentFileReaderProtocol
from app.infrastructure.persistence.file.backend import FilePersistenceBackend
from app.domains.files.result_registration import (
    expired_file, materialized_file, normalize_document_file_object_key, normalize_expires_at_utc_us,
    patched_file, ensure_file_mutation_allowed,
    reserved_file_deletion, reclaimed_file_deletion, finished_file_deletion,
    ensure_new_file_identity, ensure_result_descriptor_matches,
)
from app.infrastructure.persistence.file.record_lock import record_lock


class FileDocumentFileRepository:
    """在同一文件序列化点维护候选身份、物化和不可逆生命周期。"""

    def __init__(self, backend: FilePersistenceBackend) -> None:
        self.backend = backend

    def read_session(self) -> AbstractContextManager[DocumentFileReaderProtocol]:
        return nullcontext(self)

    @contextmanager
    def _locked_file(self, file_id: str) -> Iterator[tuple[Any, DocumentFileRecord | None]]:
        with self.backend.publication_lifecycle_lock(), record_lock(self.backend.document_files_dir / f"{file_id}.lock"):
            yield None, self.get_document_file(file_id)

    def _write_file(self, connection: Any, record: DocumentFileRecord, *, create: bool = False) -> None:
        self.backend.write_json(self.backend.document_files_dir / f"{record.id}.json", record.model_dump(mode="json"))

    def is_document_file_protected(self, file_id: str) -> bool:
        return any(file_id in record.protected_file_ids for record in self.backend.list_publication_records())

    def list_protected_file_ids(self, file_ids: Sequence[str]) -> set[str]:
        """批量判断给定 file_id 集合中受不可变发布保护的子集，避免外层循环重复扫描。"""

        targets = {fid for fid in file_ids if fid}
        if not targets:
            return set()
        protected: set[str] = set()
        for record in self.backend.list_publication_records():
            protected.update(targets.intersection(record.protected_file_ids))
        return protected

    def _is_protected(self, connection: Any, file_id: str) -> bool:
        return any(file_id in record.protected_file_ids for record in self.backend.list_publication_records())

    def create_document_file(self, record: DocumentFileRecord) -> DocumentFileRecord:
        with self._locked_file(record.id) as (connection, existing):
            if existing is not None:
                if existing != record:
                    raise ValueError("文件 ID 已存在，不能覆盖生命周期或证据。")
                return existing
            ensure_new_file_identity(record)
            record = record.model_copy(update={"review_source_revision": 0})
            self._write_file(connection, record, create=True)
            return record

    def get_document_file(self, file_id: str) -> DocumentFileRecord | None:
        path = self.backend.document_files_dir / f"{file_id}.json"
        if not path.exists():
            return None
        record = DocumentFileRecord.model_validate(self.backend.read_json(path, {}))
        if record.id != file_id:
            raise ValueError("文件寻址与 payload 的 id 不一致。")
        return record

    def list_document_files(self) -> list[DocumentFileRecord]:
        records: list[DocumentFileRecord] = []
        for path in sorted(self.backend.document_files_dir.glob("*.json")):
            records.append(DocumentFileRecord.model_validate(self.backend.read_json(path, {})))
        return sorted(records, key=lambda record: (record.created_at, record.id))

    def sum_active_document_file_bytes(self) -> int:
        """按全局非 deleted 口径汇总文件元数据字节数，等价于配额与用量统计口径。"""

        return sum(
            max(0, record.size_bytes)
            for record in self.list_document_files()
            if record.status != "deleted"
        )

    def supports_indexed_retention_queries(self) -> bool:
        """文件后端无数据库二级索引，保留期计划继续单次扫盘避免重复遍历磁盘目录。"""

        return False

    def summarize_document_file_retention_counts(self) -> dict[str, int]:
        """对称实现文件后端保留期汇总计数，与 SQLite/MySQL 索引计数端口语义完全一致。"""

        records = self.list_document_files()
        protected_ids: set[str] = set()
        for pub in self.backend.list_publication_records():
            protected_ids.update(pub.protected_file_ids)
        files_seen = len(records)
        already_deleted = sum(1 for r in records if r.status == "deleted")
        expirable = sum(
            1
            for r in records
            if r.status != "deleted"
            and r.id not in protected_ids
            and r.deletion_claim is None
            and r.expires_at is not None
        )
        return {
            "files_seen": files_seen,
            "already_deleted_files": already_deleted,
            "files_with_expires_at": expirable,
        }

    def list_expired_document_file_candidates(self, *, now_utc_us: int) -> list[DocumentFileRecord]:
        """按 UTC 微秒阈值筛选文件后端已到期且未删除/无删除声明的文件候选。"""

        cutoff = int(now_utc_us)
        return [
            record
            for record in self.list_document_files()
            if record.status in ACTIVE_DOCUMENT_FILE_STATUSES
            and record.deletion_claim is None
            and record.expires_at is not None
            and (normalize_expires_at_utc_us(record.expires_at) or 0) <= cutoff
        ]

    def list_document_files_for_job(
        self,
        job_id: str,
        *,
        include_file_ids: Sequence[str] = (),
        file_types: Sequence[str] | None = None,
    ) -> list[DocumentFileRecord]:
        allowed_types = set(file_types) if file_types is not None else None
        extra_ids = {fid for fid in include_file_ids if fid}
        return [
            record
            for record in self.list_document_files()
            if (record.job_id == job_id or record.id in extra_ids)
            and (allowed_types is None or record.file_type in allowed_types)
        ]

    def list_document_files_by_normalized_object_keys(
        self,
        normalized_keys: Sequence[str],
        *,
        include_null_keys: bool = False,
    ) -> list[DocumentFileRecord]:
        del include_null_keys
        key_set = {normalize_document_file_object_key(key) for key in normalized_keys if key}
        if not key_set:
            return []
        return [
            record
            for record in self.list_document_files()
            if normalize_document_file_object_key(record.object_key) in key_set
        ]

    def update_document_file(self, file_id: str, **patch: Any) -> DocumentFileRecord:
        with self._locked_file(file_id) as (connection, existing):
            if existing is None:
                raise FileNotFoundError(f"文件不存在: {file_id}")
            updated = patched_file(existing, patch)
            if any(getattr(updated, key) != getattr(existing, key) for key in ("object_key", "storage_provider", "bucket")):
                ensure_new_file_identity(updated)
            ensure_file_mutation_allowed(existing, updated, protected=self._is_protected(connection, file_id))
            self._write_file(connection, updated)
            return updated

    def materialize_prepared_result(self, descriptor: DocumentFileRecord) -> DocumentFileRecord:
        with self._locked_file(descriptor.id) as (connection, existing):
            if existing is None:
                raise FileNotFoundError(f"结果候选不存在: {descriptor.id}")
            if self._is_protected(connection, descriptor.id):
                ensure_result_descriptor_matches(existing, descriptor)
                return existing
            updated = materialized_file(existing, descriptor)
            ensure_file_mutation_allowed(existing, updated, protected=False)
            self._write_file(connection, updated)
            return updated

    def expire_document_file(self, file_id: str, *, now: datetime) -> DocumentFileRecord:
        with self._locked_file(file_id) as (connection, existing):
            if existing is None:
                raise FileNotFoundError(f"文件不存在: {file_id}")
            if self._is_protected(connection, file_id) or existing.deletion_claim is not None:
                return existing
            updated = expired_file(existing, now=now)
            self._write_file(connection, updated)
            return updated

    def reserve_document_file_deletion(self, file_id: str, *, claim_id: str, now: datetime) -> DocumentFileRecord:
        with self._locked_file(file_id) as (connection, existing):
            if existing is None:
                raise FileNotFoundError(f"文件不存在: {file_id}")
            if self._is_protected(connection, file_id):
                raise ValueError("文件被不可变发布记录引用，不能删除。")
            updated = reserved_file_deletion(existing, claim_id=claim_id, now=now)
            self._write_file(connection, updated)
            return updated

    def reclaim_document_file_deletion(
        self,
        file_id: str,
        *,
        new_claim_id: str,
        now: datetime,
        expected_claim_id: str | None = None,
        lease_seconds: int = 300,
        allow_pending_upload: bool = False,
    ) -> DocumentFileRecord:
        with self._locked_file(file_id) as (connection, existing):
            if existing is None:
                raise FileNotFoundError(f"文件不存在: {file_id}")
            if self._is_protected(connection, file_id):
                raise ValueError("文件被不可变发布记录引用，不能删除。")
            updated = reclaimed_file_deletion(
                existing,
                new_claim_id=new_claim_id,
                now=now,
                expected_claim_id=expected_claim_id,
                lease_seconds=lease_seconds,
                allow_pending_upload=allow_pending_upload,
            )
            self._write_file(connection, updated)
            return updated

    def finish_document_file_deletion(
        self,
        file_id: str,
        *,
        claim_id: str,
        now: datetime,
        metadata_patch: dict[str, Any] | None = None,
    ) -> DocumentFileRecord:
        with self._locked_file(file_id) as (connection, existing):
            if existing is None:
                raise FileNotFoundError(f"文件不存在: {file_id}")
            if self._is_protected(connection, file_id):
                raise ValueError("文件被不可变发布记录引用，不能删除。")
            updated = finished_file_deletion(existing, claim_id=claim_id, now=now, metadata_patch=metadata_patch)
            self._write_file(connection, updated)
            return updated
