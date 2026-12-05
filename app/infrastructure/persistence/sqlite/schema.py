# File: app/infrastructure/persistence/sqlite/schema.py
# Purpose: 定义 sqlite metadata backend 的 schema bootstrap SQL。

from __future__ import annotations

import json
import posixpath
import sqlite3


SQLITE_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS job_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_job_events_job_id_id
    ON job_events (job_id, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        audit_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_audit_events_created_at
    ON audit_events (created_at, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS internal_users (
        user_id TEXT PRIMARY KEY,
        normalized_username TEXT NOT NULL UNIQUE,
        role TEXT NOT NULL,
        status TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_internal_users_role_status
    ON internal_users (role, status, normalized_username)
    """,
    """
    CREATE TABLE IF NOT EXISTS acceptance_runs (
        run_id TEXT PRIMARY KEY,
        tier TEXT NOT NULL,
        status TEXT NOT NULL,
        decision TEXT NULL,
        payload TEXT NOT NULL,
        started_at TEXT NULL,
        finished_at TEXT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_acceptance_runs_tier_status_updated
    ON acceptance_runs (tier, status, updated_at, run_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS document_files (
        file_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        job_id TEXT NULL,
        file_type TEXT NOT NULL DEFAULT '',
        normalized_object_key TEXT NULL,
        review_query_json TEXT NULL,
        review_descriptor_key TEXT NULL,
        review_receipt_key TEXT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_files_created_at
    ON document_files (created_at, file_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS file_retention_policies (
        policy_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_file_retention_policies_created_at
    ON file_retention_policies (created_at, policy_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS file_retention_cleanup_runs (
        run_id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_file_retention_cleanup_runs_updated_at
    ON file_retention_cleanup_runs (updated_at, run_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS file_retention_cleanup_locks (
        lock_name TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        fencing_token INTEGER NOT NULL,
        expires_at TEXT NOT NULL,
        payload TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_file_retention_cleanup_locks_status_expires
    ON file_retention_cleanup_locks (status, expires_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS document_jobs (
        job_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT '',
        archived INTEGER NOT NULL DEFAULT 0,
        mineru_data_id TEXT NULL,
        mineru_batch_id TEXT NULL,
        quality_status TEXT NOT NULL DEFAULT 'pending',
        review_status TEXT NOT NULL DEFAULT 'unreviewed',
        delivery_status TEXT NOT NULL DEFAULT 'internal_draft',
        quality_summary_json TEXT NULL,
        list_query_json TEXT NULL,
        list_descriptor_key TEXT NULL,
        list_receipt_key TEXT NULL,
        list_table_snapshot_key TEXT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_jobs_created_at
    ON document_jobs (created_at, job_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS document_job_publications (
        publication_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        generation INTEGER NOT NULL,
        source_file_id TEXT NOT NULL,
        result_file_id TEXT NOT NULL UNIQUE,
        result_sha256 TEXT NOT NULL,
        request_id TEXT NOT NULL,
        published_at TEXT NOT NULL,
        protected_file_ids TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE(job_id, generation),
        UNIQUE(job_id, request_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS document_job_review_records (
        record_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        result_file_id TEXT NULL,
        result_sha256 TEXT NULL,
        origin TEXT NOT NULL,
        import_version TEXT NULL,
        payload TEXT NOT NULL,
        UNIQUE(job_id, sequence)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_job_reviews_scope
    ON document_job_review_records (tenant_id, company_id, job_id, sequence)
    """,
    """
    CREATE TABLE IF NOT EXISTS document_job_callback_messages (
        message_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        status TEXT NOT NULL,
        dedupe_key TEXT NOT NULL UNIQUE,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_job_callback_messages_status_created_at
    ON document_job_callback_messages (status, created_at, message_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_job_callback_messages_job_id
    ON document_job_callback_messages (job_id, status, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS document_job_translation_batches (
        batch_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        generation INTEGER NOT NULL,
        status TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_job_translation_batches_job_generation
    ON document_job_translation_batches (job_id, generation, status, created_at, batch_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS saved_views (
        view_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        owner_user_id TEXT NOT NULL,
        page_key TEXT NOT NULL,
        position INTEGER NOT NULL,
        is_default INTEGER NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_saved_views_owner_page_position
    ON saved_views (tenant_id, company_id, owner_user_id, page_key, position, view_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS terminology_releases (
        release_id TEXT NOT NULL,
        version TEXT NOT NULL,
        status TEXT NOT NULL,
        project TEXT NOT NULL,
        language_pair TEXT NOT NULL,
        content_type TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (release_id, version)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_terminology_releases_scope_status
    ON terminology_releases (status, project, language_pair, content_type)
    """,
)

DOCUMENT_JOB_STATE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("quality_status", "TEXT NOT NULL DEFAULT 'pending'"),
    ("review_status", "TEXT NOT NULL DEFAULT 'unreviewed'"),
    ("delivery_status", "TEXT NOT NULL DEFAULT 'internal_draft'"),
    ("quality_summary_json", "TEXT NULL"),
)


DOCUMENT_JOB_LIST_QUERY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("list_query_json", "TEXT NULL"),
    ("list_descriptor_key", "TEXT NULL"),
    ("list_receipt_key", "TEXT NULL"),
    ("list_table_snapshot_key", "TEXT NULL"),
)
DOCUMENT_FILE_REVIEW_QUERY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("review_query_json", "TEXT NULL"),
    ("review_descriptor_key", "TEXT NULL"),
    ("review_receipt_key", "TEXT NULL"),
)


DOCUMENT_JOB_INDEX_COLUMNS: tuple[tuple[str, str], ...] = (
    ("status", "TEXT NOT NULL DEFAULT ''"),
    ("archived", "INTEGER NOT NULL DEFAULT 0"),
    ("mineru_data_id", "TEXT NULL"),
    ("mineru_batch_id", "TEXT NULL"),
)
DOCUMENT_FILE_INDEX_COLUMNS: tuple[tuple[str, str], ...] = (
    ("job_id", "TEXT NULL"),
    ("file_type", "TEXT NOT NULL DEFAULT ''"),
    ("normalized_object_key", "TEXT NULL"),
)
SQLITE_POST_COLUMN_INDEX_STATEMENTS: tuple[str, ...] = (
    """
    CREATE INDEX IF NOT EXISTS idx_document_jobs_archived_status
    ON document_jobs (archived, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_jobs_mineru_data_id
    ON document_jobs (mineru_data_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_jobs_mineru_batch_id
    ON document_jobs (mineru_batch_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_files_job_id
    ON document_files (job_id, file_type, file_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_document_files_norm_object_key
    ON document_files (normalized_object_key)
    """,
)


def _backfill_sqlite_index_columns(connection: sqlite3.Connection) -> None:
    """对既有 SQLite 表中尚未填充的新索引列执行一次性幂等回填。"""

    stale_jobs = connection.execute(
        "SELECT job_id, payload FROM document_jobs WHERE status = ''"
    ).fetchall()
    for row in stale_jobs:
        job_id, raw_payload = row[0], row[1]
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        connection.execute(
            "UPDATE document_jobs SET status = ?, archived = ?, mineru_data_id = ?, mineru_batch_id = ? "
            "WHERE job_id = ?",
            (
                str(payload.get("status") or "pending"),
                int(payload.get("archived_at") is not None),
                payload.get("mineru_data_id"),
                payload.get("mineru_batch_id"),
                job_id,
            ),
        )
    stale_files = connection.execute(
        "SELECT file_id, payload FROM document_files WHERE file_type = ''"
    ).fetchall()
    for row in stale_files:
        file_id, raw_payload = row[0], row[1]
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        object_key = str(payload.get("object_key") or "")
        normalized_key = posixpath.normpath(object_key) if object_key else ""
        connection.execute(
            "UPDATE document_files SET job_id = ?, file_type = ?, normalized_object_key = ? WHERE file_id = ?",
            (
                payload.get("job_id"),
                str(payload.get("file_type") or ""),
                normalized_key,
                file_id,
            ),
        )


def initialize_schema(connection: sqlite3.Connection) -> None:
    """创建表和索引，幂等补充任务/文件派生列与索引列；列表查询历史回填由显式工具执行。"""

    for statement in SQLITE_SCHEMA_STATEMENTS:
        connection.execute(statement)
    existing_columns = {row[1] for row in connection.execute("PRAGMA table_info(document_jobs)")}
    for name, definition in (*DOCUMENT_JOB_STATE_COLUMNS, *DOCUMENT_JOB_LIST_QUERY_COLUMNS, *DOCUMENT_JOB_INDEX_COLUMNS):
        if name not in existing_columns:
            connection.execute(f"ALTER TABLE document_jobs ADD COLUMN {name} {definition}")
    file_columns = {row[1] for row in connection.execute("PRAGMA table_info(document_files)")}
    for name, definition in (*DOCUMENT_FILE_REVIEW_QUERY_COLUMNS, *DOCUMENT_FILE_INDEX_COLUMNS):
        if name not in file_columns:
            connection.execute(f"ALTER TABLE document_files ADD COLUMN {name} {definition}")
    _backfill_sqlite_index_columns(connection)
    for statement in SQLITE_POST_COLUMN_INDEX_STATEMENTS:
        connection.execute(statement)
