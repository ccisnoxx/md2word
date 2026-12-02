from __future__ import annotations

# app/infrastructure/persistence/mysql/files.py: MySQL backend的正式文档文件仓储。

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
import json
from typing import Any

from app.domains.files.models import DocumentFileRecord
from app.domains.files.repository import DocumentFileReaderProtocol
from app.domains.document_jobs.list_query import document_file_review_storage_from_raw
from app.infrastructure.persistence.mysql.backend import MysqlPersistenceBackend
from app.domains.files.result_registration import (
    expired_file, materialized_file, patched_file, ensure_file_mutation_allowed,
    reserved_file_deletion, reclaimed_file_deletion, finished_file_deletion,
    ensure_new_file_identity, ensure_result_descriptor_matches,
)


class MysqlDocumentFileRepository:
    """在同一文件序列化点维护候选身份、物化和不可逆生命周期。"""

    def __init__(self, backend: MysqlPersistenceBackend, *,
                 read_connect: Callable[[], AbstractContextManager[Any]] | None = None) -> None:
        self.backend = backend
        self._read_connect = read_connect

    @contextmanager
    def read_session(self) -> Iterator[DocumentFileReaderProtocol]:
        with self.backend.read_session() as read_connect:
            yield MysqlDocumentFileRepository(self.backend, read_connect=read_connect)

    @contextmanager
    def _locked_file(self, file_id: str) -> Iterator[tuple[Any, DocumentFileRecord | None]]:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_files WHERE file_id = %s FOR UPDATE", (file_id,))
                row = cursor.fetchone()
            record = DocumentFileRecord.model_validate_json(row["payload"]) if row is not None else None
            if record is not None and record.id != file_id:
                raise ValueError("文件寻址与 payload 的 id 不一致。")
            yield connection, record

    def _write_file(self, connection: Any, record: DocumentFileRecord, *, create: bool = False) -> None:
        payload = self.backend.dump_payload(record)
        projection = document_file_review_storage_from_raw(payload)
        if create:
            query = "INSERT INTO document_files (file_id, payload, created_at, updated_at, review_query_json, review_descriptor_key, review_receipt_key) VALUES (%s, %s, %s, %s, %s, %s, %s)"
            params = (record.id, payload, record.created_at.isoformat(), record.updated_at.isoformat(), *projection)
        else:
            query = "UPDATE document_files SET payload = %s, created_at = %s, updated_at = %s, review_query_json = %s, review_descriptor_key = %s, review_receipt_key = %s WHERE file_id = %s"
            params = (payload, record.created_at.isoformat(), record.updated_at.isoformat(), *projection, record.id)
        with connection.cursor() as cursor:
            cursor.execute(query, params)

    def is_document_file_protected(self, file_id: str) -> bool:
        with (self._read_connect or self.backend.connect)() as connection:
            return self._is_protected(connection, file_id)

    def _is_protected(self, connection: Any, file_id: str) -> bool:
        # 写路径调用者已持有文件行锁；其首个一致读不能移到取锁之前。
        with connection.cursor() as cursor:
            cursor.execute("SELECT protected_file_ids FROM document_job_publications")
            rows = cursor.fetchall()
        return any(file_id in json.loads(row["protected_file_ids"]) for row in rows)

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
        with (self._read_connect or self.backend.connect)() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_files WHERE file_id = %s", (file_id,))
                row = cursor.fetchone()
        if row is None:
            return None
        record = DocumentFileRecord.model_validate_json(row["payload"])
        if record.id != file_id:
            raise ValueError("文件寻址与 payload 的 id 不一致。")
        return record

    def list_document_files(self) -> list[DocumentFileRecord]:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_files ORDER BY created_at, file_id")
                rows = cursor.fetchall()
        return [DocumentFileRecord.model_validate_json(row["payload"]) for row in rows]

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
