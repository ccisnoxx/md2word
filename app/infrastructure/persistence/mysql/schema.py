# 文件：app/infrastructure/persistence/mysql/schema.py
# 用途：定义 MySQL metadata backend 的 schema bootstrap SQL 与受控版本门禁。

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Callable, get_args

from app.domains.document_jobs.models import DocumentJobCancellationSettlementState, DocumentJobStatus
from app.domains.files.models import DocumentFileStatus, DocumentFileType
from app.domains.files.result_registration import (
    MAX_INDEXED_OBJECT_KEY_LENGTH,
    normalize_document_file_object_key,
    normalize_expires_at_utc_us,
)


MYSQL_SCHEMA_VERSION = "2026.12.05-v2"
MYSQL_SCHEMA_BACKFILL_VERSION = f"{MYSQL_SCHEMA_VERSION}:backfill_verified"
MYSQL_SCHEMA_MIGRATION_LOCK_NAME = "md2word_schema_migration"
MYSQL_SCHEMA_MIGRATION_LOCK_TIMEOUT_SECONDS = 30
MYSQL_SCHEMA_DDL_DEFAULT_TIMEOUT_SECONDS = 600
MYSQL_INDEX_BACKFILL_DEFAULT_BATCH_SIZE = 200
MYSQL_INDEX_BACKFILL_MAX_BATCH_SIZE = 2000

_VALID_DOCUMENT_JOB_STATUSES = frozenset(get_args(DocumentJobStatus))
_VALID_CANCELLATION_SETTLEMENT_STATES = frozenset(get_args(DocumentJobCancellationSettlementState))
_VALID_DOCUMENT_FILE_TYPES = frozenset(get_args(DocumentFileType))
_VALID_DOCUMENT_FILE_STATUSES = frozenset(get_args(DocumentFileStatus))
MYSQL_REQUIRED_TABLES: tuple[str, ...] = ("document_job_publication_protected_files",)
MYSQL_REQUIRED_INDEX_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "document_jobs",
        (
            "status",
            "archived",
            "mineru_data_id",
            "mineru_batch_id",
            "source_file_id",
            "cancellation_settlement_state",
        ),
    ),
    (
        "document_files",
        (
            "job_id",
            "file_type",
            "normalized_object_key",
            "status",
            "size_bytes",
            "expires_at_utc_us",
            "has_deletion_claim",
        ),
    ),
)


class MysqlIndexBackfillError(RuntimeError):
    """显式分批回填失败时携带脱敏断点游标与失败行标识，绝不回显原始 payload。"""

    def __init__(
        self,
        message: str,
        *,
        table: str,
        failed_id: str | None,
        reason: str,
        last_job_id: str = "",
        last_file_id: str = "",
        last_publication_id: str = "",
        committed_batches: int = 0,
        updated_rows: int = 0,
    ) -> None:
        super().__init__(message)
        self.table = table
        self.failed_id = failed_id
        self.reason = reason
        self.last_job_id = last_job_id
        self.last_file_id = last_file_id
        self.last_publication_id = last_publication_id
        self.committed_batches = committed_batches
        self.updated_rows = updated_rows

    def to_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "failed_id": self.failed_id,
            "reason": self.reason,
            "last_job_id": self.last_job_id,
            "last_file_id": self.last_file_id,
            "last_publication_id": self.last_publication_id,
            "committed_batches": self.committed_batches,
            "updated_rows": self.updated_rows,
        }


def mysql_schema_migration_lock_name(database: str | None = None) -> str:
    """按库名生成隔离的 MySQL GET_LOCK 命名锁（满足 ≤64 字符限制），避免同实例多库互锁。"""

    normalized = (database or "").strip()
    if not normalized:
        return MYSQL_SCHEMA_MIGRATION_LOCK_NAME
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"{MYSQL_SCHEMA_MIGRATION_LOCK_NAME}_{digest}"


TEMPLATE_CATALOG_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS template_catalog (
        template_id VARCHAR(128) NOT NULL PRIMARY KEY,
        enabled TINYINT(1) NOT NULL,
        deleted TINYINT(1) NOT NULL,
        payload LONGTEXT NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS template_catalog_defaults (
        singleton_id TINYINT UNSIGNED NOT NULL PRIMARY KEY,
        template_id VARCHAR(128) NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
)


MYSQL_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS job_events (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        job_id VARCHAR(128) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        KEY idx_job_events_job_id_id (job_id, id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS resource_versions (
        resource_type VARCHAR(64) NOT NULL,
        resource_id VARCHAR(128) NOT NULL,
        version VARCHAR(64) NOT NULL,
        status VARCHAR(32) NOT NULL,
        snapshot_hash VARCHAR(128) NOT NULL,
        payload_ref VARCHAR(512) NULL,
        payload LONGTEXT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (resource_type, resource_id, version),
        KEY idx_resource_versions_status (resource_type, status)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS resource_default_versions (
        resource_type VARCHAR(64) NOT NULL,
        resource_id VARCHAR(128) NOT NULL,
        version VARCHAR(64) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (resource_type, resource_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS resource_version_sequences (
        resource_type VARCHAR(64) NOT NULL,
        resource_id VARCHAR(128) NOT NULL,
        next_version BIGINT UNSIGNED NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (resource_type, resource_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    *TEMPLATE_CATALOG_SCHEMA_STATEMENTS,
    """
    CREATE TABLE IF NOT EXISTS term_rule_proposals (
        id VARCHAR(128) PRIMARY KEY,
        status VARCHAR(32) NOT NULL,
        intent VARCHAR(32) NOT NULL,
        created_by VARCHAR(128) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_term_rule_proposals_status_created_at (status, created_at, id),
        KEY idx_term_rule_proposals_created_by (created_by, created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS term_rule_categories (
        term_rule_set_id VARCHAR(128) NOT NULL,
        version VARCHAR(64) NOT NULL,
        category_id VARCHAR(128) NOT NULL,
        code VARCHAR(128) NOT NULL,
        name VARCHAR(255) NOT NULL,
        priority INT NOT NULL,
        enabled TINYINT(1) NOT NULL,
        description TEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (term_rule_set_id, version, category_id),
        KEY idx_term_rule_categories_code (term_rule_set_id, version, code)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS term_rules (
        term_rule_set_id VARCHAR(128) NOT NULL,
        version VARCHAR(64) NOT NULL,
        rule_id VARCHAR(128) NOT NULL,
        category_id VARCHAR(128) NOT NULL,
        source_term VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
        normalized_term VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
        scope_type VARCHAR(32) NOT NULL DEFAULT 'global',
        scope_id VARCHAR(128) NULL,
        scope_key VARCHAR(128) NOT NULL DEFAULT '',
        current_version INT NOT NULL DEFAULT 1,
        active TINYINT(1) NOT NULL DEFAULT 1,
        rule_mode VARCHAR(32) NOT NULL,
        apply_scope VARCHAR(32) NOT NULL,
        case_sensitive TINYINT(1) NOT NULL,
        enabled TINYINT(1) NOT NULL,
        priority INT NOT NULL,
        custom_html TEXT NULL,
        custom_markdown TEXT NULL,
        notes TEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (term_rule_set_id, version, rule_id),
        KEY idx_term_rules_scoped_source (term_rule_set_id, version, scope_type, scope_key, normalized_term),
        KEY idx_term_rules_category (term_rule_set_id, version, category_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS term_rule_segments (
        term_rule_set_id VARCHAR(128) NOT NULL,
        version VARCHAR(64) NOT NULL,
        rule_id VARCHAR(128) NOT NULL,
        seq INT NOT NULL,
        segment_text TEXT NOT NULL,
        render_type VARCHAR(32) NOT NULL,
        PRIMARY KEY (term_rule_set_id, version, rule_id, seq)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS term_rule_review_batches (
        id VARCHAR(128) PRIMARY KEY,
        submitted_by VARCHAR(128) NOT NULL,
        submitter_department_id VARCHAR(128) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_term_rule_review_batches_submitter (submitted_by, created_at, id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS term_rule_review_items (
        id VARCHAR(128) PRIMARY KEY,
        batch_id VARCHAR(128) NOT NULL,
        seq INT NOT NULL,
        status VARCHAR(32) NOT NULL,
        action VARCHAR(32) NOT NULL,
        scope_type VARCHAR(32) NOT NULL,
        scope_id VARCHAR(128) NULL,
        normalized_term VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_term_rule_review_items_batch (batch_id, seq),
        KEY idx_term_rule_review_items_status (status, created_at, id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS term_rule_versions (
        id VARCHAR(128) PRIMARY KEY,
        rule_id VARCHAR(128) NOT NULL,
        version INT NOT NULL,
        action VARCHAR(32) NOT NULL,
        scope_type VARCHAR(32) NOT NULL,
        scope_id VARCHAR(128) NULL,
        normalized_term VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
        review_item_id VARCHAR(128) NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        UNIQUE KEY uq_term_rule_versions_rule_version (rule_id, version),
        KEY idx_term_rule_versions_rule (rule_id, created_at, id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS translation_term_sets (
        set_id VARCHAR(128) PRIMARY KEY,
        language_pair VARCHAR(32) NOT NULL,
        default_version VARCHAR(64) NULL,
        draft_version VARCHAR(64) NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        UNIQUE KEY uq_translation_term_sets_language_pair (language_pair)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS translation_term_versions (
        set_id VARCHAR(128) NOT NULL,
        language_pair VARCHAR(32) NOT NULL,
        version VARCHAR(64) NOT NULL,
        status VARCHAR(32) NOT NULL,
        snapshot_hash VARCHAR(128) NOT NULL,
        term_count INT NOT NULL,
        published_by VARCHAR(128) NULL,
        published_at VARCHAR(40) NULL,
        release_note TEXT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (set_id, version),
        KEY idx_translation_term_versions_language_pair (language_pair, status, version)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS translation_terms (
        set_id VARCHAR(128) NOT NULL,
        language_pair VARCHAR(32) NOT NULL,
        version VARCHAR(64) NOT NULL,
        seq INT NOT NULL,
        source_term VARCHAR(512) NOT NULL,
        normalized_source_term VARCHAR(512) NOT NULL,
        target_term VARCHAR(512) NOT NULL,
        recommended_translations LONGTEXT NOT NULL,
        forbidden_translations LONGTEXT NOT NULL,
        synonyms LONGTEXT NOT NULL,
        case_sensitive TINYINT(1) NOT NULL,
        status VARCHAR(32) NOT NULL,
        priority INT NOT NULL,
        project VARCHAR(128) NULL,
        content_type VARCHAR(128) NULL,
        tags LONGTEXT NOT NULL,
        maintainer VARCHAR(128) NULL,
        domain VARCHAR(128) NULL,
        category VARCHAR(128) NULL,
        note TEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (set_id, version, seq),
        UNIQUE KEY uq_translation_terms_normalized (set_id, version, normalized_source_term),
        KEY idx_translation_terms_source (set_id, version, source_term),
        KEY idx_translation_terms_language_pair (language_pair, version)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS terminology_releases (
        release_id VARCHAR(128) NOT NULL,
        version VARCHAR(64) NOT NULL,
        status VARCHAR(32) NOT NULL,
        project VARCHAR(128) NOT NULL,
        language_pair VARCHAR(32) NOT NULL,
        content_type VARCHAR(128) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (release_id, version),
        KEY idx_terminology_releases_scope_status (status, project, language_pair, content_type)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS translation_term_proposals (
        id VARCHAR(128) PRIMARY KEY,
        status VARCHAR(32) NOT NULL,
        submitted_by VARCHAR(128) NOT NULL,
        source_job_id VARCHAR(128) NULL,
        source_file_id VARCHAR(128) NULL,
        observed_translation_term_set_id VARCHAR(128) NULL,
        observed_translation_term_version VARCHAR(64) NULL,
        reviewed_by VARCHAR(128) NULL,
        reviewed_at VARCHAR(40) NULL,
        review_note TEXT NULL,
        published_translation_term_set_id VARCHAR(128) NULL,
        published_translation_term_version VARCHAR(64) NULL,
        published_at VARCHAR(40) NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_translation_term_proposals_status_created_at (status, created_at, id),
        KEY idx_translation_term_proposals_submitted_by (submitted_by, created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS translation_term_proposal_changes (
        proposal_id VARCHAR(128) NOT NULL,
        seq INT NOT NULL,
        action VARCHAR(32) NOT NULL,
        source_term VARCHAR(512) NOT NULL,
        normalized_source_term VARCHAR(512) NOT NULL,
        target_term VARCHAR(512) NULL,
        case_sensitive TINYINT(1) NULL,
        term_status VARCHAR(32) NULL,
        priority INT NULL,
        domain VARCHAR(128) NULL,
        category VARCHAR(128) NULL,
        note TEXT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        PRIMARY KEY (proposal_id, seq),
        KEY idx_translation_term_proposal_changes_key (normalized_source_term)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS translation_term_match_traces (
        id VARCHAR(128) PRIMARY KEY,
        job_id VARCHAR(128) NOT NULL,
        segment_id VARCHAR(128) NULL,
        batch_id VARCHAR(128) NULL,
        translation_term_set_id VARCHAR(128) NOT NULL,
        translation_term_version VARCHAR(64) NOT NULL,
        source_term VARCHAR(512) NOT NULL,
        target_term VARCHAR(512) NOT NULL,
        match_start INT NULL,
        match_end INT NULL,
        context_snippet TEXT NULL,
        injected_to_glossary TINYINT(1) NOT NULL,
        provider_trace_id VARCHAR(128) NULL,
        created_at VARCHAR(40) NOT NULL,
        KEY idx_translation_term_match_traces_job (job_id, created_at, id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
        audit_id VARCHAR(128) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        KEY idx_audit_events_created_at (created_at, id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS internal_users (
        user_id VARCHAR(128) PRIMARY KEY,
        normalized_username VARCHAR(255) NOT NULL,
        role VARCHAR(32) NOT NULL,
        status VARCHAR(32) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        UNIQUE KEY uq_internal_users_normalized_username (normalized_username),
        KEY idx_internal_users_role_status (role, status, normalized_username)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS acceptance_runs (
        run_id VARCHAR(128) PRIMARY KEY,
        tier VARCHAR(8) NOT NULL,
        status VARCHAR(32) NOT NULL,
        decision VARCHAR(32) NULL,
        payload LONGTEXT NOT NULL,
        started_at VARCHAR(40) NULL,
        finished_at VARCHAR(40) NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_acceptance_runs_tier_status_updated (tier, status, updated_at, run_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS document_files (
        file_id VARCHAR(128) PRIMARY KEY,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        job_id VARCHAR(128) NULL,
        file_type VARCHAR(64) NOT NULL DEFAULT '',
        normalized_object_key VARCHAR(768) NULL,
        status VARCHAR(32) NOT NULL DEFAULT '',
        size_bytes BIGINT NOT NULL DEFAULT 0,
        expires_at_utc_us BIGINT NULL,
        has_deletion_claim TINYINT(1) NOT NULL DEFAULT 0,
        review_query_json LONGTEXT NULL,
        review_descriptor_key LONGTEXT NULL,
        review_receipt_key LONGTEXT NULL,
        KEY idx_document_files_created_at (created_at, file_id),
        KEY idx_document_files_job_id (job_id, file_type, file_id),
        KEY idx_document_files_norm_object_key (normalized_object_key),
        KEY idx_document_files_status_size (status, size_bytes),
        KEY idx_document_files_status_expires (status, has_deletion_claim, expires_at_utc_us, file_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS file_retention_policies (
        policy_id VARCHAR(128) PRIMARY KEY,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_file_retention_policies_created_at (created_at, policy_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS file_retention_cleanup_runs (
        run_id VARCHAR(128) PRIMARY KEY,
        status VARCHAR(32) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_file_retention_cleanup_runs_updated_at (updated_at, run_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS file_retention_cleanup_locks (
        lock_name VARCHAR(128) PRIMARY KEY,
        status VARCHAR(32) NOT NULL,
        owner_id VARCHAR(255) NOT NULL,
        fencing_token BIGINT NOT NULL,
        expires_at VARCHAR(40) NOT NULL,
        payload LONGTEXT NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_file_retention_cleanup_locks_status_expires (status, expires_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS document_jobs (
        job_id VARCHAR(128) PRIMARY KEY,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        status VARCHAR(32) NOT NULL DEFAULT '',
        archived TINYINT(1) NOT NULL DEFAULT 0,
        mineru_data_id VARCHAR(128) NULL,
        mineru_batch_id VARCHAR(128) NULL,
        source_file_id VARCHAR(128) NULL,
        cancellation_settlement_state VARCHAR(32) NULL,
        quality_status VARCHAR(32) NOT NULL DEFAULT 'pending',
        review_status VARCHAR(32) NOT NULL DEFAULT 'unreviewed',
        delivery_status VARCHAR(32) NOT NULL DEFAULT 'internal_draft',
        quality_summary_json LONGTEXT NULL,
        list_query_json LONGTEXT NULL,
        list_descriptor_key LONGTEXT NULL,
        list_receipt_key LONGTEXT NULL,
        list_table_snapshot_key LONGTEXT NULL,
        KEY idx_document_jobs_created_at (created_at, job_id),
        KEY idx_document_jobs_archived_status (archived, status),
        KEY idx_document_jobs_mineru_data_id (mineru_data_id),
        KEY idx_document_jobs_mineru_batch_id (mineru_batch_id),
        KEY idx_document_jobs_source_file_id (source_file_id, job_id),
        KEY idx_document_jobs_cancel_settlement (status, cancellation_settlement_state, created_at, job_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS document_job_publications (
        publication_id VARCHAR(128) PRIMARY KEY,
        job_id VARCHAR(128) NOT NULL,
        tenant_id VARCHAR(128) NOT NULL,
        company_id VARCHAR(128) NOT NULL,
        generation BIGINT NOT NULL,
        source_file_id VARCHAR(128) NOT NULL,
        result_file_id VARCHAR(128) NOT NULL,
        result_sha256 VARCHAR(71) NOT NULL,
        request_id VARCHAR(128) NOT NULL,
        published_at VARCHAR(40) NOT NULL,
        protected_file_ids LONGTEXT NOT NULL,
        payload LONGTEXT NOT NULL,
        UNIQUE KEY uniq_publication_result (result_file_id),
        UNIQUE KEY uniq_publication_job_generation (job_id, generation),
        UNIQUE KEY uniq_publication_job_request (job_id, request_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS document_job_publication_protected_files (
        file_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
        publication_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
        PRIMARY KEY (file_id, publication_id),
        KEY idx_pub_protected_files_publication_id (publication_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS document_job_review_records (
        record_id VARCHAR(128) PRIMARY KEY,
        job_id VARCHAR(128) NOT NULL,
        tenant_id VARCHAR(128) NOT NULL,
        company_id VARCHAR(128) NOT NULL,
        sequence BIGINT NOT NULL,
        result_file_id VARCHAR(128) NULL,
        result_sha256 VARCHAR(71) NULL,
        origin VARCHAR(32) NOT NULL,
        import_version VARCHAR(32) NULL,
        payload LONGTEXT NOT NULL,
        UNIQUE KEY uniq_document_job_review_sequence (job_id, sequence),
        KEY idx_document_job_reviews_scope (tenant_id, company_id, job_id, sequence)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS document_job_callback_messages (
        message_id VARCHAR(128) PRIMARY KEY,
        job_id VARCHAR(128) NOT NULL,
        status VARCHAR(32) NOT NULL,
        dedupe_key VARCHAR(128) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        UNIQUE KEY uniq_document_job_callback_messages_dedupe_key (dedupe_key),
        KEY idx_document_job_callback_messages_status_created_at (status, created_at, message_id),
        KEY idx_document_job_callback_messages_job_id (job_id, status, created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS document_job_translation_batches (
        batch_id VARCHAR(128) PRIMARY KEY,
        job_id VARCHAR(128) NOT NULL,
        generation INT NOT NULL,
        status VARCHAR(32) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_document_job_translation_batches_job_generation (job_id, generation, status, created_at, batch_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS saved_views (
        view_id VARCHAR(128) PRIMARY KEY,
        tenant_id VARCHAR(128) NOT NULL,
        company_id VARCHAR(128) NOT NULL,
        owner_user_id VARCHAR(128) NOT NULL,
        page_key VARCHAR(64) NOT NULL,
        position INT NOT NULL,
        is_default TINYINT(1) NOT NULL,
        payload LONGTEXT NOT NULL,
        created_at VARCHAR(40) NOT NULL,
        updated_at VARCHAR(40) NOT NULL,
        KEY idx_saved_views_owner_page_position (tenant_id, company_id, owner_user_id, page_key, position, view_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version VARCHAR(64) PRIMARY KEY,
        applied_at VARCHAR(64) NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
)

MYSQL_SCHEMA_MAINTENANCE_STATEMENTS: tuple[str, ...] = (
    """
    ALTER TABLE term_rules
    MODIFY source_term VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL
    """,
)

MYSQL_SCHEMA_POST_COLUMN_MAINTENANCE_STATEMENTS: tuple[str, ...] = (
    """
    UPDATE term_rules
    SET normalized_term = source_term
    WHERE normalized_term = ''
    """,
    """
    UPDATE term_rules
    SET scope_key = COALESCE(scope_id, '')
    WHERE scope_key = ''
    """,
)

MYSQL_SCHEMA_COLUMN_MAINTENANCE: tuple[tuple[str, str, str], ...] = (
    ("document_jobs", "status", "status VARCHAR(32) NOT NULL DEFAULT ''"),
    ("document_jobs", "archived", "archived TINYINT(1) NOT NULL DEFAULT 0"),
    ("document_jobs", "mineru_data_id", "mineru_data_id VARCHAR(128) NULL"),
    ("document_jobs", "mineru_batch_id", "mineru_batch_id VARCHAR(128) NULL"),
    ("document_jobs", "source_file_id", "source_file_id VARCHAR(128) NULL"),
    ("document_jobs", "cancellation_settlement_state", "cancellation_settlement_state VARCHAR(32) NULL"),
    ("document_jobs", "list_query_json", "list_query_json LONGTEXT NULL"),
    ("document_jobs", "list_descriptor_key", "list_descriptor_key LONGTEXT NULL"),
    ("document_jobs", "list_receipt_key", "list_receipt_key LONGTEXT NULL"),
    ("document_jobs", "list_table_snapshot_key", "list_table_snapshot_key LONGTEXT NULL"),
    ("document_files", "job_id", "job_id VARCHAR(128) NULL"),
    ("document_files", "file_type", "file_type VARCHAR(64) NOT NULL DEFAULT ''"),
    ("document_files", "normalized_object_key", "normalized_object_key VARCHAR(768) NULL"),
    ("document_files", "status", "status VARCHAR(32) NOT NULL DEFAULT ''"),
    ("document_files", "size_bytes", "size_bytes BIGINT NOT NULL DEFAULT 0"),
    ("document_files", "expires_at_utc_us", "expires_at_utc_us BIGINT NULL"),
    ("document_files", "has_deletion_claim", "has_deletion_claim TINYINT(1) NOT NULL DEFAULT 0"),
    ("document_files", "review_query_json", "review_query_json LONGTEXT NULL"),
    ("document_files", "review_descriptor_key", "review_descriptor_key LONGTEXT NULL"),
    ("document_files", "review_receipt_key", "review_receipt_key LONGTEXT NULL"),
    ("document_jobs", "quality_status", "quality_status VARCHAR(32) NOT NULL DEFAULT 'pending'"),
    ("document_jobs", "review_status", "review_status VARCHAR(32) NOT NULL DEFAULT 'unreviewed'"),
    ("document_jobs", "delivery_status", "delivery_status VARCHAR(32) NOT NULL DEFAULT 'internal_draft'"),
    ("document_jobs", "quality_summary_json", "quality_summary_json LONGTEXT NULL"),
    ("term_rules", "normalized_term", "normalized_term VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL DEFAULT ''"),
    ("term_rules", "scope_type", "scope_type VARCHAR(32) NOT NULL DEFAULT 'global'"),
    ("term_rules", "scope_id", "scope_id VARCHAR(128) NULL"),
    ("term_rules", "scope_key", "scope_key VARCHAR(128) NOT NULL DEFAULT ''"),
    ("term_rules", "current_version", "current_version INT NOT NULL DEFAULT 1"),
    ("term_rules", "active", "active TINYINT(1) NOT NULL DEFAULT 1"),
    ("translation_terms", "recommended_translations", "recommended_translations LONGTEXT NULL"),
    ("translation_terms", "forbidden_translations", "forbidden_translations LONGTEXT NULL"),
    ("translation_terms", "synonyms", "synonyms LONGTEXT NULL"),
    ("translation_terms", "project", "project VARCHAR(128) NULL"),
    ("translation_terms", "content_type", "content_type VARCHAR(128) NULL"),
    ("translation_terms", "tags", "tags LONGTEXT NULL"),
    ("translation_terms", "maintainer", "maintainer VARCHAR(128) NULL"),
)

MYSQL_SCHEMA_INDEX_DROP_MAINTENANCE: tuple[tuple[str, str], ...] = (
    ("term_rules", "uq_term_rules_source"),
    ("term_rules", "uq_term_rules_scoped_source"),
)

MYSQL_SCHEMA_INDEX_MAINTENANCE: tuple[tuple[str, str, str], ...] = (
    (
        "term_rules",
        "idx_term_rules_scoped_source",
        "ALTER TABLE term_rules ADD KEY idx_term_rules_scoped_source "
        "(term_rule_set_id, version, scope_type, scope_key, normalized_term)",
    ),
    (
        "document_jobs",
        "idx_document_jobs_archived_status",
        "ALTER TABLE document_jobs ADD KEY idx_document_jobs_archived_status (archived, status)",
    ),
    (
        "document_jobs",
        "idx_document_jobs_mineru_data_id",
        "ALTER TABLE document_jobs ADD KEY idx_document_jobs_mineru_data_id (mineru_data_id)",
    ),
    (
        "document_jobs",
        "idx_document_jobs_mineru_batch_id",
        "ALTER TABLE document_jobs ADD KEY idx_document_jobs_mineru_batch_id (mineru_batch_id)",
    ),
    (
        "document_jobs",
        "idx_document_jobs_source_file_id",
        "ALTER TABLE document_jobs ADD KEY idx_document_jobs_source_file_id (source_file_id, job_id)",
    ),
    (
        "document_jobs",
        "idx_document_jobs_cancel_settlement",
        "ALTER TABLE document_jobs ADD KEY idx_document_jobs_cancel_settlement "
        "(status, cancellation_settlement_state, created_at, job_id)",
    ),
    (
        "document_files",
        "idx_document_files_job_id",
        "ALTER TABLE document_files ADD KEY idx_document_files_job_id (job_id, file_type, file_id)",
    ),
    (
        "document_files",
        "idx_document_files_norm_object_key",
        "ALTER TABLE document_files ADD KEY idx_document_files_norm_object_key (normalized_object_key)",
    ),
    (
        "document_files",
        "idx_document_files_status_size",
        "ALTER TABLE document_files ADD KEY idx_document_files_status_size (status, size_bytes)",
    ),
    (
        "document_files",
        "idx_document_files_status_expires",
        "ALTER TABLE document_files ADD KEY idx_document_files_status_expires "
        "(status, has_deletion_claim, expires_at_utc_us, file_id)",
    ),
)


def initialize_schema(
    connection: Any,
    *,
    use_lock: bool = True,
    lock_timeout_seconds: int = MYSQL_SCHEMA_MIGRATION_LOCK_TIMEOUT_SECONDS,
    lock_name: str | None = None,
    register_version: bool = True,
) -> None:
    """在命名锁内仅执行 MySQL 表结构维护与可选版本登记；业务表索引列回填由显式分批工具执行。"""

    resolved_lock_name = (lock_name or "").strip() or MYSQL_SCHEMA_MIGRATION_LOCK_NAME
    lock_acquired = False
    primary_error: BaseException | None = None
    with connection.cursor() as cursor:
        if use_lock:
            cursor.execute(
                "SELECT GET_LOCK(%s, %s) AS lock_acquired",
                (resolved_lock_name, lock_timeout_seconds),
            )
            if _extract_lock_flag(cursor.fetchone(), key="lock_acquired") != 1:
                raise RuntimeError(
                    f"获取 MySQL schema 迁移锁超时或失败（锁名：{resolved_lock_name}）。"
                )
            lock_acquired = True
        try:
            for statement in MYSQL_SCHEMA_STATEMENTS:
                cursor.execute(statement)
            for statement in MYSQL_SCHEMA_MAINTENANCE_STATEMENTS:
                cursor.execute(statement)
            for table_name, column_name, column_definition in MYSQL_SCHEMA_COLUMN_MAINTENANCE:
                _ensure_column(cursor, table_name, column_name, column_definition)
            for statement in MYSQL_SCHEMA_POST_COLUMN_MAINTENANCE_STATEMENTS:
                cursor.execute(statement)
            for table_name, index_name in MYSQL_SCHEMA_INDEX_DROP_MAINTENANCE:
                _drop_index_if_exists(cursor, table_name, index_name)
            for table_name, index_name, statement in MYSQL_SCHEMA_INDEX_MAINTENANCE:
                _ensure_index(cursor, table_name, index_name, statement)
            if register_version:
                cursor.execute(
                    """
                    INSERT INTO schema_migrations (version, applied_at)
                    VALUES (%s, %s)
                    ON DUPLICATE KEY UPDATE applied_at = applied_at
                    """,
                    (MYSQL_SCHEMA_VERSION, datetime.now(timezone.utc).isoformat()),
                )
            # 先提交 DDL 伴随的 term_rules 小表维护及可选版本登记，再释放命名锁。
            if hasattr(connection, "commit"):
                connection.commit()
        except BaseException as exc:
            primary_error = exc
            if hasattr(connection, "rollback"):
                try:
                    connection.rollback()
                except Exception:
                    pass
            raise
        finally:
            if lock_acquired:
                if primary_error is not None:
                    try:
                        cursor.execute(
                            "SELECT RELEASE_LOCK(%s) AS lock_released",
                            (resolved_lock_name,),
                        )
                    except Exception:
                        # 迁移已失败且连接可能断开；MySQL 会随会话断开释放命名锁，此处不掩盖主异常。
                        pass
                else:
                    cursor.execute(
                        "SELECT RELEASE_LOCK(%s) AS lock_released",
                        (resolved_lock_name,),
                    )
                    if _extract_lock_flag(cursor.fetchone(), key="lock_released") != 1:
                        # 释放锁失败或返回非 1 时显式抛错，促使连接池销毁物理连接以免锁滞留空闲连接。
                        raise RuntimeError(
                            f"释放 MySQL schema 迁移锁失败（锁名：{resolved_lock_name}）。"
                        )


def record_schema_version(
    connection: Any,
    *,
    version: str = MYSQL_SCHEMA_VERSION,
) -> None:
    """在结构变更与存量回填归零后，幂等登记 schema_migrations 目标版本。"""

    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO schema_migrations (version, applied_at)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE applied_at = applied_at
            """,
            (version, datetime.now(timezone.utc).isoformat()),
        )
    if hasattr(connection, "commit"):
        connection.commit()


def verify_index_columns_exist(connection: Any) -> None:
    """只读校验 S2 所需映射表及 document_jobs / document_files 全部索引列均已就绪。"""

    missing_tables: list[str] = []
    missing_columns: list[str] = []
    with connection.cursor() as cursor:
        for table_name in MYSQL_REQUIRED_TABLES:
            if not _table_exists(cursor, table_name):
                missing_tables.append(table_name)
        for table_name, columns in MYSQL_REQUIRED_INDEX_COLUMNS:
            for column_name in columns:
                if not _column_exists(cursor, table_name, column_name):
                    missing_columns.append(f"{table_name}.{column_name}")
    if missing_tables or missing_columns:
        details = []
        if missing_tables:
            details.append("缺失表：" + ", ".join(missing_tables))
        if missing_columns:
            details.append("缺失列：" + ", ".join(missing_columns))
        raise RuntimeError(
            "MySQL 索引表结构尚未就绪（"
            + "；".join(details)
            + "）；请先执行 scripts/ops/migrate_mysql_schema.py 或 --schema-only 补齐表结构。"
        )


def count_unbackfilled_mysql_index_rows(connection: Any) -> dict[str, int]:
    """只读统计尚未完成索引列回填的 document_jobs 与 document_files 行数（拆分单索引计数避免 OR 毁索引）。"""

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) AS pending_count FROM document_jobs "
            "WHERE archived IN (0, 1) AND status = ''"
        )
        jobs_empty_status = _count(row=cursor.fetchone(), key="pending_count")
        cursor.execute(
            "SELECT COUNT(*) AS pending_count FROM document_jobs WHERE source_file_id IS NULL"
        )
        jobs_null_source = _count(row=cursor.fetchone(), key="pending_count")
        cursor.execute(
            "SELECT COUNT(*) AS pending_count FROM document_files WHERE status = ''"
        )
        files_empty_status = _count(row=cursor.fetchone(), key="pending_count")
        cursor.execute(
            "SELECT COUNT(*) AS pending_count FROM document_files WHERE file_type = ''"
        )
        files_empty_type = _count(row=cursor.fetchone(), key="pending_count")
    return {
        "document_jobs": jobs_empty_status + jobs_null_source,
        "document_files": files_empty_status + files_empty_type,
        "document_jobs_empty_status": jobs_empty_status,
        "document_jobs_null_source_file_id": jobs_null_source,
        "document_files_empty_status": files_empty_status,
        "document_files_empty_file_type": files_empty_type,
    }


def verify_schema_version(
    connection: Any,
    *,
    expected_version: str = MYSQL_SCHEMA_VERSION,
    require_backfill_verified: bool = False,
    expected_backfill_version: str = MYSQL_SCHEMA_BACKFILL_VERSION,
) -> None:
    """只读校验 schema_migrations 是否已登记目标结构版本（及可选回填校验里程碑），不执行任何 DDL。"""

    with connection.cursor() as cursor:
        try:
            cursor.execute(
                "SELECT version FROM schema_migrations WHERE version = %s",
                (expected_version,),
            )
            row = cursor.fetchone()
        except Exception as exc:
            raise RuntimeError(
                "MySQL schema 版本校验失败（schema_migrations 表缺失或不可读）；"
                f"请先执行 scripts/ops/migrate_mysql_schema.py 迁移至版本 {expected_version}。"
            ) from exc
        found = _extract_version(row)
        if found != expected_version:
            raise RuntimeError(
                f"MySQL schema 版本未就绪（期望 {expected_version}，实际 {found or '缺失'}）；"
                "请先执行 scripts/ops/migrate_mysql_schema.py。"
            )
        if require_backfill_verified:
            try:
                cursor.execute(
                    "SELECT version FROM schema_migrations WHERE version = %s",
                    (expected_backfill_version,),
                )
                backfill_row = cursor.fetchone()
            except Exception as exc:
                raise RuntimeError(
                    "MySQL 回填里程碑校验失败（schema_migrations 不可读）；"
                    f"请先执行 scripts/ops/migrate_mysql_schema.py --backfill-only 完成 {expected_backfill_version}。"
                ) from exc
            found_backfill = _extract_version(backfill_row)
            if found_backfill != expected_backfill_version:
                raise RuntimeError(
                    f"MySQL 索引回填校验里程碑未就绪（期望 {expected_backfill_version}，实际 {found_backfill or '缺失'}）；"
                    "请先关闭 JOBS_MYSQL_INDEXED_READS_V2_ENABLED 并执行 scripts/ops/migrate_mysql_schema.py --backfill-only。"
                )


def _extract_lock_flag(row: Any, *, key: str) -> int | None:
    if isinstance(row, dict):
        value = row.get(key)
        if value is None and len(row) == 1:
            value = next(iter(row.values()))
        return int(value) if value is not None else None
    if isinstance(row, (tuple, list)) and row:
        return int(row[0]) if row[0] is not None else None
    return None


def _extract_version(row: Any) -> str | None:
    if isinstance(row, dict):
        value = row.get("version")
        if value is None and len(row) == 1:
            value = next(iter(row.values()))
        return str(value) if value is not None else None
    if isinstance(row, (tuple, list)) and row and row[0] is not None:
        return str(row[0])
    return None


class _RowValidationError(ValueError):
    """内部解析异常，携带脱敏原因码以供分批回填统一封装断点信息。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _parse_json_object(raw_payload: Any, *, table: str, row_id: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw_payload)
    except (TypeError, ValueError) as exc:
        raise _RowValidationError("invalid_json", f"{table}({row_id}) payload JSON 非法。") from exc
    if not isinstance(payload, dict):
        raise _RowValidationError("invalid_payload_type", f"{table}({row_id}) payload 必须为 JSON 对象。")
    return payload


def _extract_document_job_index_values(
    job_id: str,
    raw_payload: Any,
) -> tuple[str, int, str | None, str | None, str, str | None]:
    """解析并严检 document_jobs 6 索引列投影，杜绝 PAD SPACE 空白哨兵死循环与列超长截断。"""

    payload = _parse_json_object(raw_payload, table="document_jobs", row_id=job_id)
    raw_status = payload.get("status")
    if raw_status is None or raw_status == "":
        status = "pending"
    elif (
        isinstance(raw_status, str)
        and raw_status == raw_status.strip()
        and 0 < len(raw_status) <= 32
        and raw_status in _VALID_DOCUMENT_JOB_STATUSES
    ):
        status = raw_status
    else:
        raise _RowValidationError("invalid_status", f"document_jobs({job_id}) status 值非法或含首尾空白。")

    raw_archived_at = payload.get("archived_at")
    if raw_archived_at is None:
        archived = 0
    elif isinstance(raw_archived_at, str) and raw_archived_at.strip():
        archived = 1
    else:
        raise _RowValidationError("invalid_archived_at", f"document_jobs({job_id}) archived_at 值非法。")

    mineru_data_id = payload.get("mineru_data_id")
    if mineru_data_id is not None and (not isinstance(mineru_data_id, str) or len(mineru_data_id) > 128):
        raise _RowValidationError("invalid_mineru_id", f"document_jobs({job_id}) mineru_data_id 类型或长度非法。")

    mineru_batch_id = payload.get("mineru_batch_id")
    if mineru_batch_id is not None and (not isinstance(mineru_batch_id, str) or len(mineru_batch_id) > 128):
        raise _RowValidationError("invalid_mineru_id", f"document_jobs({job_id}) mineru_batch_id 类型或长度非法。")

    raw_source_file_id = payload.get("source_file_id")
    if not (
        isinstance(raw_source_file_id, str)
        and raw_source_file_id == raw_source_file_id.strip()
        and 0 < len(raw_source_file_id) <= 128
    ):
        raise _RowValidationError("invalid_source_file_id", f"document_jobs({job_id}) source_file_id 缺失、含空白或超长。")

    raw_settlement = payload.get("cancellation_settlement")
    if raw_settlement is None:
        settlement_state: str | None = None
    elif isinstance(raw_settlement, dict):
        raw_state = raw_settlement.get("state")
        if isinstance(raw_state, str) and raw_state in _VALID_CANCELLATION_SETTLEMENT_STATES:
            settlement_state = raw_state
        else:
            raise _RowValidationError(
                "invalid_cancellation_settlement",
                f"document_jobs({job_id}) cancellation_settlement.state 值非法。",
            )
    else:
        raise _RowValidationError(
            "invalid_cancellation_settlement",
            f"document_jobs({job_id}) cancellation_settlement 类型非法。",
        )

    return (status, archived, mineru_data_id, mineru_batch_id, raw_source_file_id, settlement_state)


def _extract_document_file_index_values(
    file_id: str,
    raw_payload: Any,
) -> tuple[str | None, str, str, str, int, int | None, int]:
    """解析并严检 document_files 7 索引列投影，保证 POSIX normpath、时区微秒与长度上限 100% 一致。"""

    payload = _parse_json_object(raw_payload, table="document_files", row_id=file_id)
    raw_file_type = payload.get("file_type")
    if not (
        isinstance(raw_file_type, str)
        and raw_file_type == raw_file_type.strip()
        and 0 < len(raw_file_type) <= 64
        and raw_file_type in _VALID_DOCUMENT_FILE_TYPES
    ):
        raise _RowValidationError("invalid_file_type", f"document_files({file_id}) file_type 缺失、含空白或非法。")

    raw_job_id = payload.get("job_id")
    if raw_job_id is not None and (not isinstance(raw_job_id, str) or len(raw_job_id) > 128):
        raise _RowValidationError("invalid_job_id", f"document_files({file_id}) job_id 类型或长度非法。")

    raw_object_key = payload.get("object_key")
    if raw_object_key is not None and not isinstance(raw_object_key, str):
        raise _RowValidationError("invalid_object_key", f"document_files({file_id}) object_key 类型非法。")

    normalized_key = normalize_document_file_object_key(raw_object_key or "")
    if len(normalized_key) > MAX_INDEXED_OBJECT_KEY_LENGTH:
        raise _RowValidationError(
            "object_key_too_long",
            f"document_files({file_id}) 规范化 object_key 长度超过索引上限 {MAX_INDEXED_OBJECT_KEY_LENGTH} 字符。",
        )

    # 历史缺 "status" 键或 None 按模型默认归一化为 "pending_upload"；显式空串/纯空白/非法枚举直接阻断。
    if "status" not in payload or payload["status"] is None:
        status = "pending_upload"
    else:
        raw_status = payload["status"]
        if (
            isinstance(raw_status, str)
            and raw_status == raw_status.strip()
            and 0 < len(raw_status) <= 32
            and raw_status in _VALID_DOCUMENT_FILE_STATUSES
        ):
            status = raw_status
        else:
            raise _RowValidationError("invalid_status", f"document_files({file_id}) status 值非法或含首尾空白。")

    raw_size_bytes = payload.get("size_bytes")
    if raw_size_bytes is None:
        size_bytes = 0
    elif isinstance(raw_size_bytes, int) and not isinstance(raw_size_bytes, bool):
        size_bytes = raw_size_bytes
    else:
        raise _RowValidationError("invalid_size_bytes", f"document_files({file_id}) size_bytes 类型非法。")

    raw_expires_at = payload.get("expires_at")
    try:
        expires_at_utc_us = normalize_expires_at_utc_us(raw_expires_at)
    except (TypeError, ValueError) as exc:
        raise _RowValidationError("invalid_expires_at", f"document_files({file_id}) expires_at 格式非法。") from exc

    raw_claim = payload.get("deletion_claim")
    if raw_claim is None:
        has_deletion_claim = 0
    elif isinstance(raw_claim, str) and raw_claim.strip():
        has_deletion_claim = 1
    else:
        raise _RowValidationError("invalid_deletion_claim", f"document_files({file_id}) deletion_claim 类型或值非法。")

    return (raw_job_id, raw_file_type, normalized_key, status, size_bytes, expires_at_utc_us, has_deletion_claim)


def _extract_publication_protected_file_ids(
    publication_id: str,
    raw_protected_file_ids: Any,
) -> tuple[str, ...]:
    """解析并严检 document_job_publications.protected_file_ids JSON 数组，损坏 JSON 立即阻断。"""

    if not isinstance(publication_id, str) or not (0 < len(publication_id) <= 128):
        raise _RowValidationError(
            "invalid_publication_id",
            f"document_job_publications({publication_id!r}) publication_id 长度非法。",
        )
    try:
        parsed = json.loads(raw_protected_file_ids)
    except (TypeError, ValueError) as exc:
        raise _RowValidationError(
            "invalid_protected_file_ids_json",
            f"document_job_publications({publication_id}) protected_file_ids JSON 损坏。",
        ) from exc
    if not isinstance(parsed, list):
        raise _RowValidationError(
            "invalid_protected_file_ids",
            f"document_job_publications({publication_id}) protected_file_ids 必须为 JSON 数组。",
        )
    unique_ids: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, str) or not (0 < len(item) <= 128):
            raise _RowValidationError(
                "invalid_protected_file_ids",
                f"document_job_publications({publication_id}) protected_file_ids 包含非法元素。",
            )
        if item not in seen:
            seen.add(item)
            unique_ids.append(item)
    return tuple(unique_ids)


def _extract_row_pair(row: Any, *, id_key: str, value_key: str = "payload") -> tuple[str, Any]:
    if isinstance(row, dict):
        return (str(row.get(id_key) or ""), row.get(value_key))
    return (str(row[0] or ""), row[1])


def _validate_backfill_options(batch_size: int, max_batches: int | None) -> None:
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not (1 <= batch_size <= MYSQL_INDEX_BACKFILL_MAX_BATCH_SIZE):
        raise ValueError(
            f"batch_size 必须为 1..{MYSQL_INDEX_BACKFILL_MAX_BATCH_SIZE} 之间的整数，当前为 {batch_size!r}。"
        )
    if max_batches is not None and (isinstance(max_batches, bool) or not isinstance(max_batches, int) or max_batches < 1):
        raise ValueError(f"max_batches 必须为大于等于 1 的整数，当前为 {max_batches!r}。")


def _probe_table_guarded(
    connection_factory: Callable[[], Any],
    *,
    table: str,
    probe_sql: str,
    params: tuple[Any, ...] = (),
    last_job_id: str = "",
    last_file_id: str = "",
    last_publication_id: str = "",
    committed_batches: int = 0,
    updated_rows: int = 0,
) -> bool:
    """带断点游标封装的只读窄索引探针，探针故障时不丢失前序已提交进度。"""

    try:
        with connection_factory() as probe_connection:
            with probe_connection.cursor() as cursor:
                cursor.execute(probe_sql, params)
                return bool(cursor.fetchall())
    except MysqlIndexBackfillError:
        raise
    except Exception as exc:
        raise MysqlIndexBackfillError(
            f"{table} 探针存储异常（{type(exc).__name__}）。",
            table=table,
            failed_id=None,
            reason="storage_error",
            last_job_id=last_job_id,
            last_file_id=last_file_id,
            last_publication_id=last_publication_id,
            committed_batches=committed_batches,
            updated_rows=updated_rows,
        ) from exc


def _run_cursor_segment(
    connection_factory: Callable[[], Any],
    *,
    table: str,
    id_key: str,
    value_key: str,
    select_first_sql: str,
    select_after_sql: str,
    apply_row: Callable[[Any, str, Any], int],
    batch_size: int,
    start_cursor: str,
    max_batches: int | None,
    cursor_error_state: Callable[[str], tuple[str, str, str]],
    committed_batches_offset: int,
    updated_rows_offset: int,
) -> dict[str, Any]:
    """执行单段游标分页回填，每批独立提交，异常回滚且绝不推进失败批游标。"""

    cursor_id: str | None = start_cursor if start_cursor else None
    batches = 0
    scanned_rows = 0
    updated_rows = 0
    skipped_concurrent_rows = 0
    has_more = False

    while True:
        current_id: str | None = None
        batch_updated = 0
        batch_skipped = 0
        try:
            with connection_factory() as connection:
                with connection.cursor() as cursor:
                    if cursor_id is not None:
                        cursor.execute(select_after_sql, (cursor_id, batch_size + 1))
                    else:
                        cursor.execute(select_first_sql, (batch_size + 1,))
                    rows = list(cursor.fetchall() or ())
                    if not rows:
                        has_more = False
                        break
                    batch_has_more = len(rows) > batch_size
                    page = rows[:batch_size]
                    next_cursor = cursor_id
                    for row in page:
                        row_id, raw_value = _extract_row_pair(row, id_key=id_key, value_key=value_key)
                        current_id = row_id
                        affected = apply_row(cursor, row_id, raw_value)
                        if affected > 0:
                            batch_updated += affected
                        else:
                            batch_skipped += 1
                        next_cursor = row_id
        except MysqlIndexBackfillError:
            raise
        except _RowValidationError as exc:
            err_job_id, err_file_id, err_pub_id = cursor_error_state(cursor_id or "")
            raise MysqlIndexBackfillError(
                str(exc),
                table=table,
                failed_id=current_id,
                reason=exc.reason,
                last_job_id=err_job_id,
                last_file_id=err_file_id,
                last_publication_id=err_pub_id,
                committed_batches=committed_batches_offset + batches,
                updated_rows=updated_rows_offset + updated_rows,
            ) from exc
        except Exception as exc:
            err_job_id, err_file_id, err_pub_id = cursor_error_state(cursor_id or "")
            raise MysqlIndexBackfillError(
                f"{table} 回填存储异常（{type(exc).__name__}）。",
                table=table,
                failed_id=current_id,
                reason="storage_error",
                last_job_id=err_job_id,
                last_file_id=err_file_id,
                last_publication_id=err_pub_id,
                committed_batches=committed_batches_offset + batches,
                updated_rows=updated_rows_offset + updated_rows,
            ) from exc

        cursor_id = next_cursor
        batches += 1
        scanned_rows += len(page)
        updated_rows += batch_updated
        skipped_concurrent_rows += batch_skipped
        has_more = batch_has_more
        if not has_more or (max_batches is not None and batches >= max_batches):
            break

    return {
        "batches": batches,
        "scanned_rows": scanned_rows,
        "updated_rows": updated_rows,
        "skipped_concurrent_rows": skipped_concurrent_rows,
        "last_id": cursor_id or "",
        "has_more": has_more,
    }


def backfill_mysql_document_jobs_index_columns(
    connection_factory: Callable[[], Any],
    *,
    batch_size: int = MYSQL_INDEX_BACKFILL_DEFAULT_BATCH_SIZE,
    after_job_id: str = "",
    max_batches: int | None = None,
    last_file_id: str = "",
    last_publication_id: str = "",
    committed_batches_offset: int = 0,
    updated_rows_offset: int = 0,
) -> dict[str, Any]:
    """按两段定向索引扫描（段 A status='' -> 段 B source_file_id IS NULL）无锁分批回填 document_jobs 6 列。"""

    _validate_backfill_options(batch_size, max_batches)

    def _apply_job(cursor: Any, job_id: str, raw_payload: Any) -> int:
        status, archived, mineru_data_id, mineru_batch_id, source_file_id, settlement_state = (
            _extract_document_job_index_values(job_id, raw_payload)
        )
        cursor.execute(
            "UPDATE document_jobs "
            "SET status = %s, archived = %s, mineru_data_id = %s, mineru_batch_id = %s, "
            "source_file_id = %s, cancellation_settlement_state = %s "
            "WHERE job_id = %s AND (status = '' OR source_file_id IS NULL)",
            (status, archived, mineru_data_id, mineru_batch_id, source_file_id, settlement_state, job_id),
        )
        return int(getattr(cursor, "rowcount", 0) or 0)

    seg_a_has_rows = _probe_table_guarded(
        connection_factory,
        table="document_jobs",
        probe_sql="SELECT job_id FROM document_jobs WHERE archived IN (0, 1) AND status = '' LIMIT 1",
        last_job_id=after_job_id,
        last_file_id=last_file_id,
        last_publication_id=last_publication_id,
        committed_batches=committed_batches_offset,
        updated_rows=updated_rows_offset,
    )

    batches = 0
    scanned_rows = 0
    updated_rows = 0
    skipped_concurrent_rows = 0
    next_segment: str | None = None
    last_job_id_seen = after_job_id

    if seg_a_has_rows:
        seg_a = _run_cursor_segment(
            connection_factory,
            table="document_jobs",
            id_key="job_id",
            value_key="payload",
            select_first_sql=(
                "SELECT job_id, payload FROM document_jobs "
                "WHERE archived IN (0, 1) AND status = '' ORDER BY job_id LIMIT %s"
            ),
            select_after_sql=(
                "SELECT job_id, payload FROM document_jobs "
                "WHERE archived IN (0, 1) AND status = '' AND job_id > %s ORDER BY job_id LIMIT %s"
            ),
            apply_row=_apply_job,
            batch_size=batch_size,
            start_cursor=after_job_id,
            max_batches=max_batches,
            cursor_error_state=lambda cid: (cid, last_file_id, last_publication_id),
            committed_batches_offset=committed_batches_offset,
            updated_rows_offset=updated_rows_offset,
        )
        batches += seg_a["batches"]
        scanned_rows += seg_a["scanned_rows"]
        updated_rows += seg_a["updated_rows"]
        skipped_concurrent_rows += seg_a["skipped_concurrent_rows"]
        last_job_id_seen = seg_a["last_id"]
        if seg_a["has_more"]:
            return {
                "table": "document_jobs",
                "batches": batches,
                "scanned_rows": scanned_rows,
                "updated_rows": updated_rows,
                "skipped_concurrent_rows": skipped_concurrent_rows,
                "last_job_id": seg_a["last_id"],
                "next_segment": "segment_a",
                "has_more": True,
            }
        # 仅当段 A 真正清零时才将段 B 游标重置为 ""；若调用方用 --after-job-id 跳过了更早的段 A 残留/坏行，
        # 段 B 继续沿用调用方偏移，避免反向扫回被跳过的坏行。
        seg_a_cleared = True
        if after_job_id:
            seg_a_cleared = not _probe_table_guarded(
                connection_factory,
                table="document_jobs",
                probe_sql="SELECT job_id FROM document_jobs WHERE archived IN (0, 1) AND status = '' LIMIT 1",
                last_job_id=last_job_id_seen,
                last_file_id=last_file_id,
                last_publication_id=last_publication_id,
                committed_batches=committed_batches_offset + batches,
                updated_rows=updated_rows_offset + updated_rows,
            )
        seg_b_start = "" if seg_a_cleared else after_job_id
        remaining = None if max_batches is None else max(0, max_batches - batches)
        if remaining == 0:
            seg_b_pending = _probe_table_guarded(
                connection_factory,
                table="document_jobs",
                probe_sql=(
                    "SELECT job_id FROM document_jobs WHERE source_file_id IS NULL AND job_id > %s LIMIT 1"
                    if seg_b_start
                    else "SELECT job_id FROM document_jobs WHERE source_file_id IS NULL LIMIT 1"
                ),
                params=(seg_b_start,) if seg_b_start else (),
                last_job_id=seg_b_start,
                last_file_id=last_file_id,
                last_publication_id=last_publication_id,
                committed_batches=committed_batches_offset + batches,
                updated_rows=updated_rows_offset + updated_rows,
            )
            return {
                "table": "document_jobs",
                "batches": batches,
                "scanned_rows": scanned_rows,
                "updated_rows": updated_rows,
                "skipped_concurrent_rows": skipped_concurrent_rows,
                "last_job_id": seg_b_start if seg_b_pending else seg_a["last_id"],
                "next_segment": "segment_b" if seg_b_pending else None,
                "has_more": seg_b_pending,
            }
        seg_b_budget = remaining
    else:
        seg_b_start = after_job_id
        seg_b_budget = max_batches

    seg_b_has_rows = _probe_table_guarded(
        connection_factory,
        table="document_jobs",
        probe_sql=(
            "SELECT job_id FROM document_jobs WHERE source_file_id IS NULL AND job_id > %s LIMIT 1"
            if seg_b_start
            else "SELECT job_id FROM document_jobs WHERE source_file_id IS NULL LIMIT 1"
        ),
        params=(seg_b_start,) if seg_b_start else (),
        last_job_id=seg_b_start,
        last_file_id=last_file_id,
        last_publication_id=last_publication_id,
        committed_batches=committed_batches_offset + batches,
        updated_rows=updated_rows_offset + updated_rows,
    )
    if not seg_b_has_rows:
        return {
            "table": "document_jobs",
            "batches": batches,
            "scanned_rows": scanned_rows,
            "updated_rows": updated_rows,
            "skipped_concurrent_rows": skipped_concurrent_rows,
            "last_job_id": last_job_id_seen,
            "next_segment": next_segment,
            "has_more": False,
        }

    seg_b = _run_cursor_segment(
        connection_factory,
        table="document_jobs",
        id_key="job_id",
        value_key="payload",
        select_first_sql=(
            "SELECT job_id, payload FROM document_jobs "
            "WHERE source_file_id IS NULL ORDER BY job_id LIMIT %s"
        ),
        select_after_sql=(
            "SELECT job_id, payload FROM document_jobs "
            "WHERE source_file_id IS NULL AND job_id > %s ORDER BY job_id LIMIT %s"
        ),
        apply_row=_apply_job,
        batch_size=batch_size,
        start_cursor=seg_b_start,
        max_batches=seg_b_budget,
        cursor_error_state=lambda cid: (cid, last_file_id, last_publication_id),
        committed_batches_offset=committed_batches_offset + batches,
        updated_rows_offset=updated_rows_offset + updated_rows,
    )
    return {
        "table": "document_jobs",
        "batches": batches + seg_b["batches"],
        "scanned_rows": scanned_rows + seg_b["scanned_rows"],
        "updated_rows": updated_rows + seg_b["updated_rows"],
        "skipped_concurrent_rows": skipped_concurrent_rows + seg_b["skipped_concurrent_rows"],
        "last_job_id": seg_b["last_id"],
        "next_segment": "segment_b" if seg_b["has_more"] else None,
        "has_more": seg_b["has_more"],
    }


def backfill_mysql_document_files_index_columns(
    connection_factory: Callable[[], Any],
    *,
    batch_size: int = MYSQL_INDEX_BACKFILL_DEFAULT_BATCH_SIZE,
    after_file_id: str = "",
    max_batches: int | None = None,
    last_job_id: str = "",
    last_publication_id: str = "",
    committed_batches_offset: int = 0,
    updated_rows_offset: int = 0,
) -> dict[str, Any]:
    """按两段定向索引扫描（段 A status='' -> 段 B file_type=''）无锁分批回填 document_files 7 列。"""

    _validate_backfill_options(batch_size, max_batches)

    def _apply_file(cursor: Any, file_id: str, raw_payload: Any) -> int:
        job_id, file_type, normalized_key, status, size_bytes, expires_at_utc_us, has_deletion_claim = (
            _extract_document_file_index_values(file_id, raw_payload)
        )
        cursor.execute(
            "UPDATE document_files "
            "SET job_id = %s, file_type = %s, normalized_object_key = %s, "
            "status = %s, size_bytes = %s, expires_at_utc_us = %s, has_deletion_claim = %s "
            "WHERE file_id = %s AND (file_type = '' OR status = '')",
            (
                job_id,
                file_type,
                normalized_key,
                status,
                size_bytes,
                expires_at_utc_us,
                has_deletion_claim,
                file_id,
            ),
        )
        return int(getattr(cursor, "rowcount", 0) or 0)

    seg_a_has_rows = _probe_table_guarded(
        connection_factory,
        table="document_files",
        probe_sql="SELECT file_id FROM document_files WHERE status = '' LIMIT 1",
        last_job_id=last_job_id,
        last_file_id=after_file_id,
        last_publication_id=last_publication_id,
        committed_batches=committed_batches_offset,
        updated_rows=updated_rows_offset,
    )

    batches = 0
    scanned_rows = 0
    updated_rows = 0
    skipped_concurrent_rows = 0
    last_file_id_seen = after_file_id

    if seg_a_has_rows:
        seg_a = _run_cursor_segment(
            connection_factory,
            table="document_files",
            id_key="file_id",
            value_key="payload",
            select_first_sql=(
                "SELECT file_id, payload FROM document_files "
                "WHERE status = '' ORDER BY file_id LIMIT %s"
            ),
            select_after_sql=(
                "SELECT file_id, payload FROM document_files "
                "WHERE status = '' AND file_id > %s ORDER BY file_id LIMIT %s"
            ),
            apply_row=_apply_file,
            batch_size=batch_size,
            start_cursor=after_file_id,
            max_batches=max_batches,
            cursor_error_state=lambda cid: (last_job_id, cid, last_publication_id),
            committed_batches_offset=committed_batches_offset,
            updated_rows_offset=updated_rows_offset,
        )
        batches += seg_a["batches"]
        scanned_rows += seg_a["scanned_rows"]
        updated_rows += seg_a["updated_rows"]
        skipped_concurrent_rows += seg_a["skipped_concurrent_rows"]
        last_file_id_seen = seg_a["last_id"]
        if seg_a["has_more"]:
            return {
                "table": "document_files",
                "batches": batches,
                "scanned_rows": scanned_rows,
                "updated_rows": updated_rows,
                "skipped_concurrent_rows": skipped_concurrent_rows,
                "last_file_id": seg_a["last_id"],
                "next_segment": "segment_a",
                "has_more": True,
            }
        seg_a_cleared = True
        if after_file_id:
            seg_a_cleared = not _probe_table_guarded(
                connection_factory,
                table="document_files",
                probe_sql="SELECT file_id FROM document_files WHERE status = '' LIMIT 1",
                last_job_id=last_job_id,
                last_file_id=last_file_id_seen,
                last_publication_id=last_publication_id,
                committed_batches=committed_batches_offset + batches,
                updated_rows=updated_rows_offset + updated_rows,
            )
        seg_b_start = "" if seg_a_cleared else after_file_id
        remaining = None if max_batches is None else max(0, max_batches - batches)
        if remaining == 0:
            seg_b_pending = _probe_table_guarded(
                connection_factory,
                table="document_files",
                probe_sql=(
                    "SELECT file_id FROM document_files WHERE file_type = '' AND file_id > %s LIMIT 1"
                    if seg_b_start
                    else "SELECT file_id FROM document_files WHERE file_type = '' LIMIT 1"
                ),
                params=(seg_b_start,) if seg_b_start else (),
                last_job_id=last_job_id,
                last_file_id=seg_b_start,
                last_publication_id=last_publication_id,
                committed_batches=committed_batches_offset + batches,
                updated_rows=updated_rows_offset + updated_rows,
            )
            return {
                "table": "document_files",
                "batches": batches,
                "scanned_rows": scanned_rows,
                "updated_rows": updated_rows,
                "skipped_concurrent_rows": skipped_concurrent_rows,
                "last_file_id": seg_b_start if seg_b_pending else seg_a["last_id"],
                "next_segment": "segment_b" if seg_b_pending else None,
                "has_more": seg_b_pending,
            }
        seg_b_budget = remaining
    else:
        seg_b_start = after_file_id
        seg_b_budget = max_batches

    seg_b_has_rows = _probe_table_guarded(
        connection_factory,
        table="document_files",
        probe_sql=(
            "SELECT file_id FROM document_files WHERE file_type = '' AND file_id > %s LIMIT 1"
            if seg_b_start
            else "SELECT file_id FROM document_files WHERE file_type = '' LIMIT 1"
        ),
        params=(seg_b_start,) if seg_b_start else (),
        last_job_id=last_job_id,
        last_file_id=seg_b_start,
        last_publication_id=last_publication_id,
        committed_batches=committed_batches_offset + batches,
        updated_rows=updated_rows_offset + updated_rows,
    )
    if not seg_b_has_rows:
        return {
            "table": "document_files",
            "batches": batches,
            "scanned_rows": scanned_rows,
            "updated_rows": updated_rows,
            "skipped_concurrent_rows": skipped_concurrent_rows,
            "last_file_id": last_file_id_seen,
            "next_segment": None,
            "has_more": False,
        }

    seg_b = _run_cursor_segment(
        connection_factory,
        table="document_files",
        id_key="file_id",
        value_key="payload",
        select_first_sql=(
            "SELECT file_id, payload FROM document_files "
            "WHERE file_type = '' ORDER BY file_id LIMIT %s"
        ),
        select_after_sql=(
            "SELECT file_id, payload FROM document_files "
            "WHERE file_type = '' AND file_id > %s ORDER BY file_id LIMIT %s"
        ),
        apply_row=_apply_file,
        batch_size=batch_size,
        start_cursor=seg_b_start,
        max_batches=seg_b_budget,
        cursor_error_state=lambda cid: (last_job_id, cid, last_publication_id),
        committed_batches_offset=committed_batches_offset + batches,
        updated_rows_offset=updated_rows_offset + updated_rows,
    )
    return {
        "table": "document_files",
        "batches": batches + seg_b["batches"],
        "scanned_rows": scanned_rows + seg_b["scanned_rows"],
        "updated_rows": updated_rows + seg_b["updated_rows"],
        "skipped_concurrent_rows": skipped_concurrent_rows + seg_b["skipped_concurrent_rows"],
        "last_file_id": seg_b["last_id"],
        "next_segment": "segment_b" if seg_b["has_more"] else None,
        "has_more": seg_b["has_more"],
    }


def backfill_mysql_publication_protected_files(
    connection_factory: Callable[[], Any],
    *,
    batch_size: int = MYSQL_INDEX_BACKFILL_DEFAULT_BATCH_SIZE,
    after_publication_id: str = "",
    max_batches: int | None = None,
    last_job_id: str = "",
    last_file_id: str = "",
    committed_batches_offset: int = 0,
    updated_rows_offset: int = 0,
) -> dict[str, Any]:
    """按 publication_id 游标无锁分批回填 document_job_publication_protected_files，损坏 JSON 立即阻断。"""

    _validate_backfill_options(batch_size, max_batches)

    def _apply_publication(cursor: Any, publication_id: str, raw_protected: Any) -> int:
        protected_ids = _extract_publication_protected_file_ids(publication_id, raw_protected)
        if not protected_ids:
            return 0
        pairs = [(file_id, publication_id) for file_id in protected_ids]
        cursor.executemany(
            "INSERT INTO document_job_publication_protected_files (file_id, publication_id) "
            "VALUES (%s, %s) ON DUPLICATE KEY UPDATE file_id = file_id",
            pairs,
        )
        return int(getattr(cursor, "rowcount", 0) or 0)

    seg = _run_cursor_segment(
        connection_factory,
        table="document_job_publications",
        id_key="publication_id",
        value_key="protected_file_ids",
        select_first_sql=(
            "SELECT publication_id, protected_file_ids FROM document_job_publications "
            "ORDER BY publication_id LIMIT %s"
        ),
        select_after_sql=(
            "SELECT publication_id, protected_file_ids FROM document_job_publications "
            "WHERE publication_id > %s ORDER BY publication_id LIMIT %s"
        ),
        apply_row=_apply_publication,
        batch_size=batch_size,
        start_cursor=after_publication_id,
        max_batches=max_batches,
        cursor_error_state=lambda cid: (last_job_id, last_file_id, cid),
        committed_batches_offset=committed_batches_offset,
        updated_rows_offset=updated_rows_offset,
    )
    return {
        "table": "document_job_publications",
        "batches": seg["batches"],
        "scanned_rows": seg["scanned_rows"],
        "updated_rows": seg["updated_rows"],
        "skipped_concurrent_rows": seg["skipped_concurrent_rows"],
        "last_publication_id": seg["last_id"],
        "has_more": seg["has_more"],
    }


def backfill_mysql_index_columns(
    connection_factory: Callable[[], Any],
    *,
    batch_size: int = MYSQL_INDEX_BACKFILL_DEFAULT_BATCH_SIZE,
    after_job_id: str = "",
    after_file_id: str = "",
    after_publication_id: str = "",
    max_batches: int | None = None,
) -> dict[str, Any]:
    """统一编排三表（document_jobs -> document_files -> document_job_publications）无锁分批回填并共享总批次预算。"""

    _validate_backfill_options(batch_size, max_batches)
    jobs_report = backfill_mysql_document_jobs_index_columns(
        connection_factory,
        batch_size=batch_size,
        after_job_id=after_job_id,
        max_batches=max_batches,
        last_file_id=after_file_id,
        last_publication_id=after_publication_id,
    )
    remaining_after_jobs: int | None = None
    if max_batches is not None:
        remaining_after_jobs = max(0, max_batches - jobs_report["batches"])

    if jobs_report["has_more"]:
        files_report = {
            "table": "document_files",
            "batches": 0,
            "scanned_rows": 0,
            "updated_rows": 0,
            "skipped_concurrent_rows": 0,
            "last_file_id": after_file_id,
            "next_segment": None,
            "has_more": False,
        }
    elif remaining_after_jobs == 0:
        files_pending = _probe_table_guarded(
            connection_factory,
            table="document_files",
            probe_sql=(
                "SELECT file_id FROM document_files WHERE status = '' AND file_id > %s LIMIT 1"
                if after_file_id
                else "SELECT file_id FROM document_files WHERE status = '' LIMIT 1"
            ),
            params=(after_file_id,) if after_file_id else (),
            last_job_id=jobs_report["last_job_id"],
            last_file_id=after_file_id,
            last_publication_id=after_publication_id,
            committed_batches=jobs_report["batches"],
            updated_rows=jobs_report["updated_rows"],
        ) or _probe_table_guarded(
            connection_factory,
            table="document_files",
            probe_sql=(
                "SELECT file_id FROM document_files WHERE file_type = '' AND file_id > %s LIMIT 1"
                if after_file_id
                else "SELECT file_id FROM document_files WHERE file_type = '' LIMIT 1"
            ),
            params=(after_file_id,) if after_file_id else (),
            last_job_id=jobs_report["last_job_id"],
            last_file_id=after_file_id,
            last_publication_id=after_publication_id,
            committed_batches=jobs_report["batches"],
            updated_rows=jobs_report["updated_rows"],
        )
        files_report = {
            "table": "document_files",
            "batches": 0,
            "scanned_rows": 0,
            "updated_rows": 0,
            "skipped_concurrent_rows": 0,
            "last_file_id": after_file_id,
            "next_segment": None,
            "has_more": files_pending,
        }
    else:
        files_report = backfill_mysql_document_files_index_columns(
            connection_factory,
            batch_size=batch_size,
            after_file_id=after_file_id,
            max_batches=remaining_after_jobs,
            last_job_id=jobs_report["last_job_id"],
            last_publication_id=after_publication_id,
            committed_batches_offset=jobs_report["batches"],
            updated_rows_offset=jobs_report["updated_rows"],
        )

    batches_before_pubs = jobs_report["batches"] + files_report["batches"]
    updated_before_pubs = jobs_report["updated_rows"] + files_report["updated_rows"]
    remaining_after_files: int | None = None
    if max_batches is not None:
        remaining_after_files = max(0, max_batches - batches_before_pubs)

    if jobs_report["has_more"] or files_report["has_more"]:
        publications_report = {
            "table": "document_job_publications",
            "batches": 0,
            "scanned_rows": 0,
            "updated_rows": 0,
            "skipped_concurrent_rows": 0,
            "last_publication_id": after_publication_id,
            "has_more": False,
        }
    elif remaining_after_files == 0:
        pubs_pending = _probe_table_guarded(
            connection_factory,
            table="document_job_publications",
            probe_sql=(
                "SELECT publication_id FROM document_job_publications WHERE publication_id > %s LIMIT 1"
                if after_publication_id
                else "SELECT publication_id FROM document_job_publications LIMIT 1"
            ),
            params=(after_publication_id,) if after_publication_id else (),
            last_job_id=jobs_report["last_job_id"],
            last_file_id=files_report["last_file_id"],
            last_publication_id=after_publication_id,
            committed_batches=batches_before_pubs,
            updated_rows=updated_before_pubs,
        )
        publications_report = {
            "table": "document_job_publications",
            "batches": 0,
            "scanned_rows": 0,
            "updated_rows": 0,
            "skipped_concurrent_rows": 0,
            "last_publication_id": after_publication_id,
            "has_more": pubs_pending,
        }
    else:
        publications_report = backfill_mysql_publication_protected_files(
            connection_factory,
            batch_size=batch_size,
            after_publication_id=after_publication_id,
            max_batches=remaining_after_files,
            last_job_id=jobs_report["last_job_id"],
            last_file_id=files_report["last_file_id"],
            committed_batches_offset=batches_before_pubs,
            updated_rows_offset=updated_before_pubs,
        )

    return {
        "batch_size": batch_size,
        "max_batches": max_batches,
        "committed_batches": batches_before_pubs + publications_report["batches"],
        "scanned_rows": (
            jobs_report["scanned_rows"]
            + files_report["scanned_rows"]
            + publications_report["scanned_rows"]
        ),
        "updated_rows": updated_before_pubs + publications_report["updated_rows"],
        "skipped_concurrent_rows": (
            jobs_report["skipped_concurrent_rows"]
            + files_report["skipped_concurrent_rows"]
            + publications_report["skipped_concurrent_rows"]
        ),
        "last_job_id": jobs_report["last_job_id"],
        "last_file_id": files_report["last_file_id"],
        "last_publication_id": publications_report["last_publication_id"],
        "has_more": bool(
            jobs_report["has_more"] or files_report["has_more"] or publications_report["has_more"]
        ),
        "document_jobs": jobs_report,
        "document_files": files_report,
        "document_job_publications": publications_report,
    }


def verify_mysql_backfill_zero_drift(
    connection_factory: Callable[[], Any],
    *,
    batch_size: int = MYSQL_INDEX_BACKFILL_DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """只读执行 S2 三表全量零漂移校验：恒定 O(batch_size) 内存 + 批次级 REPEATABLE READ 一致快照。"""

    _validate_backfill_options(batch_size, None)
    with connection_factory() as connection:
        pending = count_unbackfilled_mysql_index_rows(connection)

    # 1. 全量比对所有 status='canceled' 任务的 cancellation_settlement_state，杜绝抽样遗漏。
    # 游标以 None 表示首页，避免历史空主键 "" 在 batch_size=1 时触发 falsy 死循环。
    canceled_checked = 0
    canceled_drift = 0
    canceled_corrupt = 0
    job_cursor: str | None = None
    while True:
        with connection_factory() as connection:
            with connection.cursor() as cursor:
                if job_cursor is not None:
                    cursor.execute(
                        "SELECT job_id, payload, cancellation_settlement_state FROM document_jobs "
                        "WHERE status = 'canceled' AND job_id > %s ORDER BY job_id LIMIT %s",
                        (job_cursor, batch_size),
                    )
                else:
                    cursor.execute(
                        "SELECT job_id, payload, cancellation_settlement_state FROM document_jobs "
                        "WHERE status = 'canceled' ORDER BY job_id LIMIT %s",
                        (batch_size,),
                    )
                rows = list(cursor.fetchall() or ())
        if not rows:
            break
        for row in rows:
            job_id = str(row["job_id"]) if isinstance(row, dict) else str(row[0])
            raw_payload = row["payload"] if isinstance(row, dict) else row[1]
            actual_state = row["cancellation_settlement_state"] if isinstance(row, dict) else row[2]
            canceled_checked += 1
            try:
                *_, expected_state = _extract_document_job_index_values(job_id, raw_payload)
            except _RowValidationError:
                canceled_corrupt += 1
            else:
                if actual_state != expected_state:
                    canceled_drift += 1
            job_cursor = job_id
        if len(rows) < batch_size:
            break

    # 2. 正向一致快照校验：核对 document_job_publications 的合法 JSON 与映射表零缺漏/零多余。
    publications_checked = 0
    publication_corrupt_json = 0
    publication_mapping_drift = 0
    pub_cursor: str | None = None
    while True:
        with connection_factory() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
                if pub_cursor is not None:
                    cursor.execute(
                        "SELECT publication_id, protected_file_ids FROM document_job_publications "
                        "WHERE publication_id > %s ORDER BY publication_id LIMIT %s",
                        (pub_cursor, batch_size),
                    )
                else:
                    cursor.execute(
                        "SELECT publication_id, protected_file_ids FROM document_job_publications "
                        "ORDER BY publication_id LIMIT %s",
                        (batch_size,),
                    )
                pub_rows = list(cursor.fetchall() or ())
                if not pub_rows:
                    break
                pub_ids = [
                    str(r["publication_id"]) if isinstance(r, dict) else str(r[0])
                    for r in pub_rows
                ]
                placeholders = ", ".join(["%s"] * len(pub_ids))
                cursor.execute(
                    f"SELECT publication_id, file_id FROM document_job_publication_protected_files "
                    f"WHERE publication_id IN ({placeholders})",
                    tuple(pub_ids),
                )
                mapped_by_pub: dict[str, set[str]] = {}
                for mapped in cursor.fetchall() or ():
                    mpub = str(mapped["publication_id"]) if isinstance(mapped, dict) else str(mapped[0])
                    mfile = str(mapped["file_id"]) if isinstance(mapped, dict) else str(mapped[1])
                    mapped_by_pub.setdefault(mpub, set()).add(mfile)
        for row in pub_rows:
            pub_id = str(row["publication_id"]) if isinstance(row, dict) else str(row[0])
            raw_protected = row["protected_file_ids"] if isinstance(row, dict) else row[1]
            publications_checked += 1
            try:
                expected_files = set(_extract_publication_protected_file_ids(pub_id, raw_protected))
            except _RowValidationError:
                publication_corrupt_json += 1
            else:
                if mapped_by_pub.get(pub_id, set()) != expected_files:
                    publication_mapping_drift += 1
            pub_cursor = pub_id
        if len(pub_rows) < batch_size:
            break

    # 3. 反向一致快照校验：核对映射表零孤儿 publication_id。
    orphan_publications = 0
    orphan_cursor: str | None = None
    while True:
        with connection_factory() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
                if orphan_cursor is not None:
                    cursor.execute(
                        "SELECT DISTINCT publication_id FROM document_job_publication_protected_files "
                        "WHERE publication_id > %s ORDER BY publication_id LIMIT %s",
                        (orphan_cursor, batch_size),
                    )
                else:
                    cursor.execute(
                        "SELECT DISTINCT publication_id FROM document_job_publication_protected_files "
                        "ORDER BY publication_id LIMIT %s",
                        (batch_size,),
                    )
                mapped_pub_rows = list(cursor.fetchall() or ())
                if not mapped_pub_rows:
                    break
                batch_pub_ids = [
                    str(r["publication_id"]) if isinstance(r, dict) else str(r[0])
                    for r in mapped_pub_rows
                ]
                placeholders = ", ".join(["%s"] * len(batch_pub_ids))
                cursor.execute(
                    f"SELECT publication_id FROM document_job_publications "
                    f"WHERE publication_id IN ({placeholders})",
                    tuple(batch_pub_ids),
                )
                existing_pubs = {
                    str(r["publication_id"]) if isinstance(r, dict) else str(r[0])
                    for r in cursor.fetchall() or ()
                }
        for pub_id in batch_pub_ids:
            if pub_id not in existing_pubs:
                orphan_publications += 1
            orphan_cursor = pub_id
        if len(batch_pub_ids) < batch_size:
            break

    ok = (
        pending["document_jobs"] == 0
        and pending["document_files"] == 0
        and canceled_drift == 0
        and canceled_corrupt == 0
        and publication_corrupt_json == 0
        and publication_mapping_drift == 0
        and orphan_publications == 0
    )
    return {
        "ok": ok,
        "pending_backfill": pending,
        "canceled_jobs_checked": canceled_checked,
        "canceled_settlement_drift": canceled_drift,
        "canceled_payload_corrupt": canceled_corrupt,
        "publications_checked": publications_checked,
        "publication_corrupt_json": publication_corrupt_json,
        "publication_mapping_drift": publication_mapping_drift,
        "orphan_publications": orphan_publications,
    }


def _backfill_mysql_document_files_index_columns(cursor: Any) -> None:
    """单游标辅助回填入口（不再由 initialize_schema 调用），保留与既有单测及 POSIX normpath 规则一致。"""

    fetchall = getattr(cursor, "fetchall", None)
    if not callable(fetchall):
        return
    cursor.execute("SELECT file_id, payload FROM document_files WHERE file_type = ''")
    stale_rows = fetchall() or ()
    for row in stale_rows:
        file_id, raw_payload = _extract_row_pair(row, id_key="file_id")
        try:
            job_id, file_type, normalized_key, status, size_bytes, expires_at_utc_us, has_deletion_claim = (
                _extract_document_file_index_values(file_id, raw_payload)
            )
        except _RowValidationError as exc:
            if exc.reason == "object_key_too_long":
                raise ValueError(str(exc)) from exc
            continue
        cursor.execute(
            "UPDATE document_files SET job_id = %s, file_type = %s, normalized_object_key = %s, "
            "status = %s, size_bytes = %s, expires_at_utc_us = %s, has_deletion_claim = %s WHERE file_id = %s",
            (job_id, file_type, normalized_key, status, size_bytes, expires_at_utc_us, has_deletion_claim, file_id),
        )


def _table_exists(cursor: Any, table_name: str) -> bool:
    cursor.execute(
        """
        SELECT COUNT(*) AS table_count
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = %s
        """,
        (table_name,),
    )
    return _count(row=cursor.fetchone(), key="table_count") > 0


def _column_exists(cursor: Any, table_name: str, column_name: str) -> bool:
    cursor.execute(
        """
        SELECT COUNT(*) AS column_count
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = %s
          AND COLUMN_NAME = %s
        """,
        (table_name, column_name),
    )
    return _column_count(cursor.fetchone()) > 0


def _ensure_column(cursor: Any, table_name: str, column_name: str, column_definition: str) -> None:
    """MySQL 版本差异下用 information_schema 保持列级 schema maintenance 幂等。"""

    if _column_exists(cursor, table_name, column_name):
        return
    cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_definition}")


def _drop_index_if_exists(cursor: Any, table_name: str, index_name: str) -> None:
    if not _index_exists(cursor, table_name, index_name):
        return
    cursor.execute(f"ALTER TABLE {table_name} DROP INDEX {index_name}")


def _ensure_index(cursor: Any, table_name: str, index_name: str, statement: str) -> None:
    if _index_exists(cursor, table_name, index_name):
        return
    cursor.execute(statement)


def _index_exists(cursor: Any, table_name: str, index_name: str) -> bool:
    cursor.execute(
        """
        SELECT COUNT(*) AS index_count
        FROM INFORMATION_SCHEMA.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = %s
          AND INDEX_NAME = %s
        """,
        (table_name, index_name),
    )
    return _count(row=cursor.fetchone(), key="index_count") > 0


def _column_count(row: Any) -> int:
    return _count(row=row, key="column_count")


def _count(*, row: Any, key: str) -> int:
    if row is None:
        return 0
    if isinstance(row, dict):
        return int(row.get(key) or 0)
    if isinstance(row, (list, tuple)) and row:
        return int(row[0] or 0)
    return int(row or 0)
