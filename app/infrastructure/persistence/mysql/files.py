from __future__ import annotations

# app/infrastructure/persistence/mysql/files.py: MySQL backend的正式文档文件仓储。

from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
import json
from typing import Any

from app.domains.files.models import ACTIVE_DOCUMENT_FILE_STATUSES, DocumentFileRecord
from app.domains.files.repository import DocumentFileReaderProtocol
from app.domains.document_jobs.list_query import document_file_review_storage_from_raw
from app.infrastructure.persistence.mysql.backend import MysqlPersistenceBackend
from app.domains.files.result_registration import (
    document_file_index_columns, expired_file, json_string_like_patterns, materialized_file,
    normalize_document_file_object_key, normalize_expires_at_utc_us,
    patched_file, ensure_file_mutation_allowed,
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
        index_cols = document_file_index_columns(record)
        if create:
            query = (
                "INSERT INTO document_files (file_id, payload, created_at, updated_at, "
                "job_id, file_type, normalized_object_key, status, size_bytes, expires_at_utc_us, has_deletion_claim, "
                "review_query_json, review_descriptor_key, review_receipt_key) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            )
            params = (
                record.id, payload, record.created_at.isoformat(), record.updated_at.isoformat(),
                *index_cols, *projection,
            )
        else:
            query = (
                "UPDATE document_files SET payload = %s, created_at = %s, updated_at = %s, "
                "job_id = %s, file_type = %s, normalized_object_key = %s, "
                "status = %s, size_bytes = %s, expires_at_utc_us = %s, has_deletion_claim = %s, "
                "review_query_json = %s, review_descriptor_key = %s, review_receipt_key = %s WHERE file_id = %s"
            )
            params = (
                payload, record.created_at.isoformat(), record.updated_at.isoformat(),
                *index_cols, *projection, record.id,
            )
        with connection.cursor() as cursor:
            cursor.execute(query, params)

    def _indexed_reads_v2_enabled(self) -> bool:
        return bool(self.backend.config.indexed_reads_v2_enabled)

    def supports_indexed_retention_queries(self) -> bool:
        return self._indexed_reads_v2_enabled()

    def is_document_file_protected(self, file_id: str) -> bool:
        with (self._read_connect or self.backend.connect)() as connection:
            return self._is_protected(connection, file_id)

    def _is_protected(self, connection: Any, file_id: str) -> bool:
        # 写路径调用者已持有文件行锁；其首个一致读不能移到取锁之前。
        if self._indexed_reads_v2_enabled():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 AS protected FROM document_job_publication_protected_files "
                    "WHERE file_id = %s LIMIT 1",
                    (file_id,),
                )
                return cursor.fetchone() is not None
        # Dual-Write 过渡阶段保留旧 ESCAPE '!' 预筛并执行 json.loads 校验。
        patterns = json_string_like_patterns(file_id)
        like_clause = " OR ".join("protected_file_ids LIKE %s ESCAPE '!'" for _ in patterns)
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT protected_file_ids FROM document_job_publications "
                f"WHERE result_file_id = %s OR source_file_id = %s OR {like_clause}",
                (file_id, file_id, *patterns),
            )
            rows = cursor.fetchall()
        return any(file_id in json.loads(row["protected_file_ids"]) for row in rows)

    def list_protected_file_ids(self, file_ids: Sequence[str]) -> set[str]:
        """分批窄查受不可变发布保护的 file_id 子集，批上限 100（低于 eq_range_index_dive_limit）。"""

        unique_ids = tuple(dict.fromkeys(fid for fid in file_ids if fid))
        if not unique_ids:
            return set()
        protected: set[str] = set()
        if self._indexed_reads_v2_enabled():
            with (self._read_connect or self.backend.connect)() as connection:
                with connection.cursor() as cursor:
                    for offset in range(0, len(unique_ids), 100):
                        chunk = unique_ids[offset : offset + 100]
                        placeholders = ", ".join(["%s"] * len(chunk))
                        cursor.execute(
                            f"SELECT DISTINCT file_id FROM document_job_publication_protected_files "
                            f"WHERE file_id IN ({placeholders})",
                            chunk,
                        )
                        for row in cursor.fetchall():
                            protected.add(str(row["file_id"]))
            return protected
        with (self._read_connect or self.backend.connect)() as connection:
            with connection.cursor() as cursor:
                for offset in range(0, len(unique_ids), 100):
                    chunk = unique_ids[offset : offset + 100]
                    chunk_set = set(chunk)
                    placeholders = ", ".join(["%s"] * len(chunk))
                    patterns = tuple(dict.fromkeys(p for fid in chunk for p in json_string_like_patterns(fid)))
                    like_clause = " OR ".join("protected_file_ids LIKE %s ESCAPE '!'" for _ in patterns)
                    cursor.execute(
                        f"SELECT protected_file_ids FROM document_job_publications "
                        f"WHERE result_file_id IN ({placeholders}) "
                        f"OR source_file_id IN ({placeholders}) "
                        f"OR {like_clause}",
                        (*chunk, *chunk, *patterns),
                    )
                    for row in cursor.fetchall():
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

    def sum_active_document_file_bytes(self) -> int:
        """数据库端直接聚合非 deleted 文件元数据字节数；切流后命中覆盖索引 idx_document_files_status_size。"""

        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                if self._indexed_reads_v2_enabled():
                    placeholders = ", ".join(["%s"] * len(ACTIVE_DOCUMENT_FILE_STATUSES))
                    cursor.execute(
                        "SELECT COALESCE(SUM(CASE WHEN size_bytes > 0 THEN size_bytes ELSE 0 END), 0) AS total_bytes "
                        f"FROM document_files WHERE status IN ({placeholders})",
                        ACTIVE_DOCUMENT_FILE_STATUSES,
                    )
                else:
                    cursor.execute(
                        "SELECT COALESCE(SUM("
                        "CASE WHEN CAST(JSON_EXTRACT(payload, '$.size_bytes') AS SIGNED) > 0 "
                        "THEN CAST(JSON_EXTRACT(payload, '$.size_bytes') AS SIGNED) ELSE 0 END"
                        "), 0) AS total_bytes "
                        "FROM document_files "
                        "WHERE COALESCE(JSON_UNQUOTE(JSON_EXTRACT(payload, '$.status')), 'pending_upload') != 'deleted'"
                    )
                row = cursor.fetchone()
        return int(row["total_bytes"]) if row is not None and row.get("total_bytes") is not None else 0

    def summarize_document_file_retention_counts(self) -> dict[str, int]:
        """在单一只读一致快照内走覆盖索引汇总保留期计数，零 payload 读且避免跨 collation JOIN。"""

        if not self._indexed_reads_v2_enabled():
            records = self.list_document_files()
            protected = self.list_protected_file_ids([r.id for r in records if r.status != "deleted"])
            files_seen = len(records)
            already_deleted = sum(1 for r in records if r.status == "deleted")
            expirable = sum(
                1
                for r in records
                if r.status != "deleted"
                and r.id not in protected
                and r.deletion_claim is None
                and r.expires_at is not None
            )
            return {
                "files_seen": files_seen,
                "already_deleted_files": already_deleted,
                "files_with_expires_at": expirable,
            }

        active_placeholders = ", ".join(["%s"] * len(ACTIVE_DOCUMENT_FILE_STATUSES))
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
                cursor.execute("SELECT status, COUNT(*) AS cnt FROM document_files GROUP BY status")
                files_seen = 0
                already_deleted = 0
                for row in cursor.fetchall():
                    cnt = int(row["cnt"] or 0)
                    files_seen += cnt
                    if row.get("status") == "deleted":
                        already_deleted += cnt
                cursor.execute(
                    f"SELECT COUNT(*) AS cnt FROM document_files "
                    f"WHERE status IN ({active_placeholders}) "
                    f"AND has_deletion_claim = 0 AND expires_at_utc_us IS NOT NULL",
                    ACTIVE_DOCUMENT_FILE_STATUSES,
                )
                expirable_row = cursor.fetchone()
                total_expirable = int(expirable_row["cnt"] or 0) if expirable_row is not None else 0
                protected_expirable = 0
                file_cursor: str | None = None
                batch_size = 500
                while True:
                    if file_cursor is not None:
                        cursor.execute(
                            "SELECT DISTINCT file_id FROM document_job_publication_protected_files "
                            "WHERE file_id > %s ORDER BY file_id LIMIT %s",
                            (file_cursor, batch_size),
                        )
                    else:
                        cursor.execute(
                            "SELECT DISTINCT file_id FROM document_job_publication_protected_files "
                            "ORDER BY file_id LIMIT %s",
                            (batch_size,),
                        )
                    mapped_rows = list(cursor.fetchall() or ())
                    if not mapped_rows:
                        break
                    batch_ids = [str(r["file_id"]) for r in mapped_rows]
                    file_cursor = batch_ids[-1]
                    id_placeholders = ", ".join(["%s"] * len(batch_ids))
                    cursor.execute(
                        f"SELECT file_id FROM document_files "
                        f"WHERE file_id IN ({id_placeholders}) "
                        f"AND status IN ({active_placeholders}) "
                        f"AND has_deletion_claim = 0 AND expires_at_utc_us IS NOT NULL",
                        (*batch_ids, *ACTIVE_DOCUMENT_FILE_STATUSES),
                    )
                    batch_set = set(batch_ids)
                    # document_files.file_id 为 _ci，在 Python 侧与 _bin 集合精确大小写核对，防止重复扣除。
                    protected_expirable += sum(
                        1 for row in (cursor.fetchall() or ()) if str(row["file_id"]) in batch_set
                    )
                    if len(batch_ids) < batch_size:
                        break
        return {
            "files_seen": files_seen,
            "already_deleted_files": already_deleted,
            "files_with_expires_at": max(0, total_expirable - protected_expirable),
        }

    def list_expired_document_file_candidates(self, *, now_utc_us: int) -> list[DocumentFileRecord]:
        """仅按到期索引加载已到期文件候选（不带 ORDER BY created_at，由服务层排序）。"""

        if not self._indexed_reads_v2_enabled():
            return [
                record
                for record in self.list_document_files()
                if record.status in ACTIVE_DOCUMENT_FILE_STATUSES
                and record.deletion_claim is None
                and record.expires_at is not None
                and (normalize_expires_at_utc_us(record.expires_at) or 0) <= int(now_utc_us)
            ]
        active_placeholders = ", ".join(["%s"] * len(ACTIVE_DOCUMENT_FILE_STATUSES))
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT payload FROM document_files "
                    f"WHERE status IN ({active_placeholders}) "
                    f"AND has_deletion_claim = 0 "
                    f"AND expires_at_utc_us IS NOT NULL "
                    f"AND expires_at_utc_us <= %s",
                    (*ACTIVE_DOCUMENT_FILE_STATUSES, int(now_utc_us)),
                )
                rows = cursor.fetchall()
        return [DocumentFileRecord.model_validate_json(row["payload"]) for row in rows]

    def list_document_files_for_job(
        self,
        job_id: str,
        *,
        include_file_ids: Sequence[str] = (),
        file_types: Sequence[str] | None = None,
    ) -> list[DocumentFileRecord]:
        """按 job_id 索引与附加 file_id 主键精准读取任务关联文件，替代全表扫描。"""

        records_by_id: dict[str, DocumentFileRecord] = {}
        allowed_types = tuple(dict.fromkeys(file_types)) if file_types is not None else None
        extra_ids = tuple(dict.fromkeys(fid for fid in include_file_ids if fid))
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                if allowed_types is not None:
                    if not allowed_types:
                        return []
                    placeholders = ", ".join(["%s"] * len(allowed_types))
                    cursor.execute(
                        f"SELECT payload FROM document_files WHERE job_id = %s AND file_type IN ({placeholders}) "
                        "ORDER BY created_at, file_id",
                        (job_id, *allowed_types),
                    )
                else:
                    cursor.execute(
                        "SELECT payload FROM document_files WHERE job_id = %s ORDER BY created_at, file_id",
                        (job_id,),
                    )
                for row in cursor.fetchall():
                    record = DocumentFileRecord.model_validate_json(row["payload"])
                    records_by_id[record.id] = record
                missing_extra = [fid for fid in extra_ids if fid not in records_by_id]
                for file_id in missing_extra:
                    cursor.execute("SELECT payload FROM document_files WHERE file_id = %s", (file_id,))
                    row = cursor.fetchone()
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
            with connection.cursor() as cursor:
                if deduped:
                    placeholders = ", ".join(["%s"] * len(deduped))
                    where = f"normalized_object_key IN ({placeholders})"
                    if include_null_keys:
                        where += " OR normalized_object_key IS NULL"
                    cursor.execute(
                        f"SELECT payload FROM document_files WHERE {where} ORDER BY created_at, file_id",
                        deduped,
                    )
                else:
                    cursor.execute(
                        "SELECT payload FROM document_files WHERE normalized_object_key IS NULL ORDER BY created_at, file_id"
                    )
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
