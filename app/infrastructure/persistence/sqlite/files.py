from __future__ import annotations

# app/infrastructure/persistence/sqlite/files.py: sqlite backend的正式文档文件仓储。

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import datetime
import json
from typing import Any

from app.domains.files.models import DocumentFileRecord
from app.domains.files.repository import DocumentFileReaderProtocol
from app.domains.document_jobs.list_query import document_file_review_storage_from_raw
from app.infrastructure.persistence.sqlite.backend import SqlitePersistenceBackend
from app.domains.files.result_registration import (
    document_file_index_columns, expired_file, json_string_like_patterns, materialized_file,
    normalize_document_file_object_key,
    patched_file, ensure_file_mutation_allowed,
    reserved_file_deletion, reclaimed_file_deletion, finished_file_deletion,
    ensure_new_file_identity, ensure_result_descriptor_matches,
)


class SqliteDocumentFileRepository:
    """在同一文件序列化点维护候选身份、物化和不可逆生命周期。"""

    def __init__(self, backend: SqlitePersistenceBackend) -> None:
        self.backend = backend

    def read_session(self) -> AbstractContextManager[DocumentFileReaderProtocol]:
        return nullcontext(self)

    @contextmanager
    def _locked_file(self, file_id: str) -> Iterator[tuple[Any, DocumentFileRecord | None]]:
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT payload FROM document_files WHERE file_id = ?", (file_id,)).fetchone()
            record = DocumentFileRecord.model_validate_json(row["payload"]) if row is not None else None
            if record is not None and record.id != file_id:
                raise ValueError("文件寻址与 payload 的 id 不一致。")
            yield connection, record

    def _write_file(self, connection: Any, record: DocumentFileRecord, *, create: bool = False) -> None:
        payload = self.backend.dump_payload(record)
        projection = document_file_review_storage_from_raw(payload)
        index_cols = document_file_index_columns(record)
        if create:
            query = (
                "INSERT INTO document_files (file_id, payload, created_at, updated_at, "
                "job_id, file_type, normalized_object_key, status, size_bytes, expires_at_utc_us, has_deletion_claim, "
                "review_query_json, review_descriptor_key, review_receipt_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            params = (
                record.id, payload, record.created_at.isoformat(), record.updated_at.isoformat(),
                *index_cols, *projection,
            )
        else:
            query = (
                "UPDATE document_files SET payload = ?, created_at = ?, updated_at = ?, "
                "job_id = ?, file_type = ?, normalized_object_key = ?, "
                "status = ?, size_bytes = ?, expires_at_utc_us = ?, has_deletion_claim = ?, "
                "review_query_json = ?, review_descriptor_key = ?, review_receipt_key = ? WHERE file_id = ?"
            )
            params = (
                payload, record.created_at.isoformat(), record.updated_at.isoformat(),
                *index_cols, *projection, record.id,
            )
        connection.execute(query, params)

    def is_document_file_protected(self, file_id: str) -> bool:
        with self.backend.connect() as connection:
            return self._is_protected(connection, file_id)

    def _is_protected(self, connection: Any, file_id: str) -> bool:
        # 使用单字符 ESCAPE '!' 预筛并始终对命中行执行 json.loads 校验，保留损坏 JSON 必抛异常回滚契约。
        patterns = json_string_like_patterns(file_id)
        like_clause = " OR ".join("protected_file_ids LIKE ? ESCAPE '!'" for _ in patterns)
        rows = connection.execute(
            f"SELECT protected_file_ids FROM document_job_publications "
            f"WHERE result_file_id = ? OR source_file_id = ? OR {like_clause}",
            (file_id, file_id, *patterns),
        ).fetchall()
        return any(file_id in json.loads(row["protected_file_ids"]) for row in rows)

    def list_protected_file_ids(self, file_ids: Sequence[str]) -> set[str]:
        """分批窄查受不可变发布保护的 file_id 子集，消除保留期与任务删除循环中的 O(F×P) 扫描。"""

        unique_ids = tuple(dict.fromkeys(fid for fid in file_ids if fid))
        if not unique_ids:
            return set()
        protected: set[str] = set()
        with self.backend.connect() as connection:
            for offset in range(0, len(unique_ids), 100):
                chunk = unique_ids[offset : offset + 100]
                chunk_set = set(chunk)
                placeholders = ", ".join(["?"] * len(chunk))
                patterns = tuple(dict.fromkeys(p for fid in chunk for p in json_string_like_patterns(fid)))
                like_clause = " OR ".join("protected_file_ids LIKE ? ESCAPE '!'" for _ in patterns)
                rows = connection.execute(
                    f"SELECT protected_file_ids FROM document_job_publications "
                    f"WHERE result_file_id IN ({placeholders}) "
                    f"OR source_file_id IN ({placeholders}) "
                    f"OR {like_clause}",
                    (*chunk, *chunk, *patterns),
                ).fetchall()
                for row in rows:
                    protected_ids = json.loads(row["protected_file_ids"])
                    protected.update(chunk_set.intersection(protected_ids))
        return protected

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
        with self.backend.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM document_files WHERE file_id = ?",
                (file_id,),
            ).fetchone()
        if row is None:
            return None
        record = DocumentFileRecord.model_validate_json(row["payload"])
        if record.id != file_id:
            raise ValueError("文件寻址与 payload 的 id 不一致。")
        return record

    def list_document_files(self) -> list[DocumentFileRecord]:
        with self.backend.connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM document_files ORDER BY created_at, file_id"
            ).fetchall()
        return [DocumentFileRecord.model_validate_json(row["payload"]) for row in rows]

    def sum_active_document_file_bytes(self) -> int:
        """数据库端直接聚合非 deleted 文件元数据字节数，避免全表反序列化 DocumentFileRecord。"""

        with self.backend.connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(SUM("
                "CASE WHEN CAST(json_extract(payload, '$.size_bytes') AS INTEGER) > 0 "
                "THEN CAST(json_extract(payload, '$.size_bytes') AS INTEGER) ELSE 0 END"
                "), 0) AS total_bytes "
                "FROM document_files "
                "WHERE COALESCE(json_extract(payload, '$.status'), 'pending_upload') != 'deleted'"
            ).fetchone()
        return int(row["total_bytes"]) if row is not None and row["total_bytes"] is not None else 0

    def list_document_files_for_job(
        self,
        job_id: str,
        *,
        include_file_ids: Sequence[str] = (),
        file_types: Sequence[str] | None = None,
    ) -> list[DocumentFileRecord]:
        """按 job_id 索引与附加 file_id 主键精准读取任务关联文件。"""

        records_by_id: dict[str, DocumentFileRecord] = {}
        allowed_types = tuple(dict.fromkeys(file_types)) if file_types is not None else None
        extra_ids = tuple(dict.fromkeys(fid for fid in include_file_ids if fid))
        with self.backend.connect() as connection:
            if allowed_types is not None:
                if not allowed_types:
                    return []
                placeholders = ", ".join(["?"] * len(allowed_types))
                rows = connection.execute(
                    f"SELECT payload FROM document_files WHERE job_id = ? AND file_type IN ({placeholders}) "
                    "ORDER BY created_at, file_id",
                    (job_id, *allowed_types),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT payload FROM document_files WHERE job_id = ? ORDER BY created_at, file_id",
                    (job_id,),
                ).fetchall()
            for row in rows:
                record = DocumentFileRecord.model_validate_json(row["payload"])
                records_by_id[record.id] = record
            missing_extra = [fid for fid in extra_ids if fid not in records_by_id]
            for file_id in missing_extra:
                row = connection.execute("SELECT payload FROM document_files WHERE file_id = ?", (file_id,)).fetchone()
                if row is None:
                    continue
                record = DocumentFileRecord.model_validate_json(row["payload"])
                if allowed_types is None or record.file_type in allowed_types:
                    records_by_id[record.id] = record
        return sorted(records_by_id.values(), key=lambda item: (item.created_at, item.id))

    def list_document_files_by_normalized_object_keys(
        self,
        normalized_keys: Sequence[str],
        *,
        include_null_keys: bool = False,
    ) -> list[DocumentFileRecord]:
        """按规范化 object_key 索引查重，可选包含历史未回填的 NULL 索引行。"""

        deduped = tuple(dict.fromkeys(normalize_document_file_object_key(key) for key in normalized_keys if key))
        if not deduped and not include_null_keys:
            return []
        with self.backend.connect() as connection:
            if deduped:
                placeholders = ", ".join(["?"] * len(deduped))
                where = f"normalized_object_key IN ({placeholders})"
                if include_null_keys:
                    where += " OR normalized_object_key IS NULL"
                rows = connection.execute(
                    f"SELECT payload FROM document_files WHERE {where} ORDER BY created_at, file_id",
                    deduped,
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT payload FROM document_files WHERE normalized_object_key IS NULL ORDER BY created_at, file_id"
                ).fetchall()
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
