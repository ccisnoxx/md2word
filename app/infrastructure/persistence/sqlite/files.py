from __future__ import annotations

# app/infrastructure/persistence/sqlite/files.py: sqlite backend的正式文档文件仓储。

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import datetime
from typing import Any

from app.domains.files.models import ACTIVE_DOCUMENT_FILE_STATUSES, DocumentFileRecord
from app.domains.files.repository import DocumentFileReaderProtocol
from app.domains.document_jobs.list_query import document_file_review_storage_from_raw
from app.infrastructure.persistence.sqlite.backend import SqlitePersistenceBackend
from app.domains.files.result_registration import (
    document_file_index_columns, expired_file, materialized_file,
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
        row = connection.execute(
            "SELECT 1 AS protected FROM document_job_publication_protected_files "
            "WHERE file_id = ? LIMIT 1",
            (file_id,),
        ).fetchone()
        return row is not None

    def list_protected_file_ids(self, file_ids: Sequence[str]) -> set[str]:
        """分批窄查发布保护映射表，消除保留期与任务删除循环中的全表扫与 JSON 反序列化。"""

        unique_ids = tuple(dict.fromkeys(fid for fid in file_ids if fid))
        if not unique_ids:
            return set()
        protected: set[str] = set()
        with self.backend.connect() as connection:
            for offset in range(0, len(unique_ids), 100):
                chunk = unique_ids[offset : offset + 100]
                placeholders = ", ".join(["?"] * len(chunk))
                rows = connection.execute(
                    f"SELECT DISTINCT file_id FROM document_job_publication_protected_files "
                    f"WHERE file_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    protected.add(str(row["file_id"]))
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
        """通过覆盖索引 idx_document_files_status_size 直接聚合非 deleted 文件字节数。"""

        placeholders = ", ".join(["?"] * len(ACTIVE_DOCUMENT_FILE_STATUSES))
        with self.backend.connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(SUM(CASE WHEN size_bytes > 0 THEN size_bytes ELSE 0 END), 0) AS total_bytes "
                f"FROM document_files WHERE status IN ({placeholders})",
                ACTIVE_DOCUMENT_FILE_STATUSES,
            ).fetchone()
        return int(row["total_bytes"]) if row is not None and row["total_bytes"] is not None else 0

    def summarize_document_file_retention_counts(self) -> dict[str, int]:
        """在单一只读事务快照内利用覆盖索引汇总保留期计数，零 payload 反序列化。"""

        active_placeholders = ", ".join(["?"] * len(ACTIVE_DOCUMENT_FILE_STATUSES))
        with self.backend.connect() as connection:
            connection.execute("BEGIN")
            files_seen = 0
            already_deleted = 0
            for row in connection.execute("SELECT status, COUNT(*) AS cnt FROM document_files GROUP BY status").fetchall():
                cnt = int(row["cnt"] or 0)
                files_seen += cnt
                if row["status"] == "deleted":
                    already_deleted += cnt
            expirable_row = connection.execute(
                f"SELECT COUNT(*) AS cnt FROM document_files "
                f"WHERE status IN ({active_placeholders}) "
                f"AND has_deletion_claim = 0 AND expires_at_utc_us IS NOT NULL",
                ACTIVE_DOCUMENT_FILE_STATUSES,
            ).fetchone()
            total_expirable = int(expirable_row["cnt"] or 0) if expirable_row is not None else 0
            protected_expirable = 0
            file_cursor: str | None = None
            batch_size = 500
            while True:
                if file_cursor is not None:
                    mapped_rows = connection.execute(
                        "SELECT DISTINCT file_id FROM document_job_publication_protected_files "
                        "WHERE file_id > ? ORDER BY file_id LIMIT ?",
                        (file_cursor, batch_size),
                    ).fetchall()
                else:
                    mapped_rows = connection.execute(
                        "SELECT DISTINCT file_id FROM document_job_publication_protected_files "
                        "ORDER BY file_id LIMIT ?",
                        (batch_size,),
                    ).fetchall()
                if not mapped_rows:
                    break
                batch_ids = [str(r["file_id"]) for r in mapped_rows]
                file_cursor = batch_ids[-1]
                id_placeholders = ", ".join(["?"] * len(batch_ids))
                matched_rows = connection.execute(
                    f"SELECT file_id FROM document_files "
                    f"WHERE file_id IN ({id_placeholders}) "
                    f"AND status IN ({active_placeholders}) "
                    f"AND has_deletion_claim = 0 AND expires_at_utc_us IS NOT NULL",
                    (*batch_ids, *ACTIVE_DOCUMENT_FILE_STATUSES),
                ).fetchall()
                batch_set = set(batch_ids)
                protected_expirable += sum(1 for row in matched_rows if str(row["file_id"]) in batch_set)
                if len(batch_ids) < batch_size:
                    break
        return {
            "files_seen": files_seen,
            "already_deleted_files": already_deleted,
            "files_with_expires_at": max(0, total_expirable - protected_expirable),
        }

    def list_expired_document_file_candidates(self, *, now_utc_us: int) -> list[DocumentFileRecord]:
        """仅按到期索引加载已到期文件候选（不带 ORDER BY created_at，由服务层排序）。"""

        active_placeholders = ", ".join(["?"] * len(ACTIVE_DOCUMENT_FILE_STATUSES))
        with self.backend.connect() as connection:
            rows = connection.execute(
                f"SELECT payload FROM document_files "
                f"WHERE status IN ({active_placeholders}) "
                f"AND has_deletion_claim = 0 "
                f"AND expires_at_utc_us IS NOT NULL "
                f"AND expires_at_utc_us <= ?",
                (*ACTIVE_DOCUMENT_FILE_STATUSES, int(now_utc_us)),
            ).fetchall()
        return [DocumentFileRecord.model_validate_json(row["payload"]) for row in rows]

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
