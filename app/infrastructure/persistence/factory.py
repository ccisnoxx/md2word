# File: app/infrastructure/persistence/factory.py
# Purpose: 按 metadata backend 组合显式端口 adapter。

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.core.config import Settings
from app.domains.acceptance.repository import AcceptanceRunRepositoryProtocol
from app.domains.audit.repository import AuditEventRepositoryProtocol
from app.domains.document_jobs.repository import (
    DocumentJobCallbackMessageStoreProtocol,
    DocumentJobEventRepositoryProtocol,
    DocumentJobRepositoryProtocol,
    DocumentJobTranslationBatchRepositoryProtocol,
)
from app.domains.files.repository import DocumentFileRepositoryProtocol
from app.domains.files.cleanup_lock import FileRetentionCleanupLockRepositoryProtocol
from app.domains.files.cleanup_history import FileRetentionCleanupRunHistoryRepositoryProtocol
from app.domains.files.retention_policy import FileRetentionPolicyRepositoryProtocol
from app.domains.resources.repository import ResourceVersionRepositoryProtocol
from app.domains.saved_views.repository import SavedViewRepositoryProtocol
from app.domains.templates.repository import TemplateCatalogRepositoryProtocol
from app.domains.term_rules.repository import (
    TermRuleAssetRepositoryProtocol,
    TermRuleProposalRepositoryProtocol,
    TermRuleReviewRepositoryProtocol,
)
from app.domains.terminology.repository import TerminologyReleaseRepositoryProtocol
from app.domains.translation.repository import TranslationTermRepositoryProtocol
from app.domains.users.repository import InternalUserRepositoryProtocol
from app.infrastructure.persistence.file import (
    FileAcceptanceRunRepository,
    FileAuditEventRepository,
    FileDocumentFileRepository,
    FileDocumentJobCallbackMessageStore,
    FileDocumentJobEventRepository,
    FileDocumentJobRepository,
    FileDocumentJobTranslationBatchRepository,
    FileInternalUserRepository,
    FilePersistenceBackend,
    FileRetentionCleanupLockRepository,
    FileRetentionCleanupRunHistoryRepository,
    FileRetentionPolicyRepository,
    FileSavedViewRepository,
    FileTerminologyReleaseRepository,
)
from app.infrastructure.persistence.mysql import (
    ConnectFactory,
    MysqlAcceptanceRunRepository,
    MysqlAuditEventRepository,
    MysqlDocumentFileRepository,
    MysqlDocumentJobCallbackMessageStore,
    MysqlDocumentJobEventRepository,
    MysqlDocumentJobRepository,
    MysqlDocumentJobTranslationBatchRepository,
    MysqlInternalUserRepository,
    MysqlPersistenceBackend,
    MysqlPersistenceConfig,
    MysqlRetentionCleanupLockRepository,
    MysqlRetentionCleanupRunHistoryRepository,
    MysqlRetentionPolicyRepository,
    MysqlResourceVersionRepository,
    MysqlSavedViewRepository,
    MysqlTemplateCatalogRepository,
    MysqlTermRuleAssetRepository,
    MysqlTermRuleProposalRepository,
    MysqlTermRuleReviewRepository,
    MysqlTerminologyReleaseRepository,
    MysqlTranslationTermRepository,
)
from app.infrastructure.persistence.sqlite import (
    SqliteAcceptanceRunRepository,
    SqliteAuditEventRepository,
    SqliteDocumentFileRepository,
    SqliteDocumentJobCallbackMessageStore,
    SqliteDocumentJobEventRepository,
    SqliteDocumentJobRepository,
    SqliteDocumentJobTranslationBatchRepository,
    SqliteInternalUserRepository,
    SqlitePersistenceBackend,
    SqliteRetentionCleanupLockRepository,
    SqliteRetentionCleanupRunHistoryRepository,
    SqliteRetentionPolicyRepository,
    SqliteSavedViewRepository,
    SqliteTerminologyReleaseRepository,
)


@dataclass(frozen=True, slots=True)
class PersistenceAdapters:
    """运行时显式持有的 metadata persistence 端口集合。"""

    backend_name: str
    audit_event_repository: AuditEventRepositoryProtocol
    acceptance_run_repository: AcceptanceRunRepositoryProtocol
    document_file_repository: DocumentFileRepositoryProtocol
    file_retention_policy_repository: FileRetentionPolicyRepositoryProtocol
    file_retention_cleanup_lock_repository: FileRetentionCleanupLockRepositoryProtocol
    file_retention_cleanup_run_history_repository: FileRetentionCleanupRunHistoryRepositoryProtocol
    document_job_repository: DocumentJobRepositoryProtocol
    document_job_event_repository: DocumentJobEventRepositoryProtocol
    document_job_callback_message_store: DocumentJobCallbackMessageStoreProtocol
    document_job_translation_batch_repository: DocumentJobTranslationBatchRepositoryProtocol
    internal_user_repository: InternalUserRepositoryProtocol
    saved_view_repository: SavedViewRepositoryProtocol
    terminology_release_repository: TerminologyReleaseRepositoryProtocol
    resource_version_repository: ResourceVersionRepositoryProtocol | None = None
    template_catalog_repository: TemplateCatalogRepositoryProtocol | None = None
    term_rule_proposal_repository: TermRuleProposalRepositoryProtocol | None = None
    term_rule_review_repository: TermRuleReviewRepositoryProtocol | None = None
    term_rule_asset_repository: TermRuleAssetRepositoryProtocol | None = None
    translation_term_repository: TranslationTermRepositoryProtocol | None = None
    close_callback: Callable[[], None] | None = None

    def close(self) -> None:
        """释放底层持久化连接池等进程级资源。"""
        if self.close_callback is not None:
            self.close_callback()


def build_file_persistence_adapters(data_dir: Path, *, initialize: bool = True) -> PersistenceAdapters:
    """为 local file metadata backend 构造端口 adapter。"""

    backend = FilePersistenceBackend(data_dir, initialize=initialize)
    return PersistenceAdapters(
        backend_name="file",
        audit_event_repository=FileAuditEventRepository(backend),
        acceptance_run_repository=FileAcceptanceRunRepository(backend),
        document_file_repository=FileDocumentFileRepository(backend),
        file_retention_policy_repository=FileRetentionPolicyRepository(backend),
        file_retention_cleanup_lock_repository=FileRetentionCleanupLockRepository(backend),
        file_retention_cleanup_run_history_repository=FileRetentionCleanupRunHistoryRepository(backend),
        document_job_repository=FileDocumentJobRepository(backend),
        document_job_event_repository=FileDocumentJobEventRepository(backend),
        document_job_callback_message_store=FileDocumentJobCallbackMessageStore(backend),
        document_job_translation_batch_repository=FileDocumentJobTranslationBatchRepository(backend),
        internal_user_repository=FileInternalUserRepository(backend),
        saved_view_repository=FileSavedViewRepository(backend),
        terminology_release_repository=FileTerminologyReleaseRepository(backend),
        resource_version_repository=None,
        term_rule_proposal_repository=None,
        term_rule_review_repository=None,
        term_rule_asset_repository=None,
        translation_term_repository=None,
    )


def build_sqlite_persistence_adapters(database_path: Path, *, initialize: bool = True) -> PersistenceAdapters:
    """为 sqlite metadata backend 构造端口 adapter。"""

    backend = SqlitePersistenceBackend(database_path, initialize=initialize)
    return PersistenceAdapters(
        backend_name="database",
        audit_event_repository=SqliteAuditEventRepository(backend),
        acceptance_run_repository=SqliteAcceptanceRunRepository(backend),
        document_file_repository=SqliteDocumentFileRepository(backend),
        file_retention_policy_repository=SqliteRetentionPolicyRepository(backend),
        file_retention_cleanup_lock_repository=SqliteRetentionCleanupLockRepository(backend),
        file_retention_cleanup_run_history_repository=SqliteRetentionCleanupRunHistoryRepository(backend),
        document_job_repository=SqliteDocumentJobRepository(backend),
        document_job_event_repository=SqliteDocumentJobEventRepository(backend),
        document_job_callback_message_store=SqliteDocumentJobCallbackMessageStore(backend),
        document_job_translation_batch_repository=SqliteDocumentJobTranslationBatchRepository(backend),
        internal_user_repository=SqliteInternalUserRepository(backend),
        saved_view_repository=SqliteSavedViewRepository(backend),
        terminology_release_repository=SqliteTerminologyReleaseRepository(backend),
        resource_version_repository=None,
        term_rule_proposal_repository=None,
        term_rule_review_repository=None,
        term_rule_asset_repository=None,
        translation_term_repository=None,
    )


def build_mysql_persistence_adapters(
    config: MysqlPersistenceConfig,
    *,
    connect_factory: ConnectFactory | None = None,
    initialize: bool = True,
    verify_indexed_reads_gate: bool = False,
) -> PersistenceAdapters:
    """为 MySQL metadata backend 构造端口 adapter。"""

    backend = MysqlPersistenceBackend(
        config,
        connect_factory=connect_factory,
        initialize=initialize,
        verify_indexed_reads_gate=verify_indexed_reads_gate,
    )
    return PersistenceAdapters(
        backend_name="mysql",
        audit_event_repository=MysqlAuditEventRepository(backend),
        acceptance_run_repository=MysqlAcceptanceRunRepository(backend),
        document_file_repository=MysqlDocumentFileRepository(backend),
        file_retention_policy_repository=MysqlRetentionPolicyRepository(backend),
        file_retention_cleanup_lock_repository=MysqlRetentionCleanupLockRepository(backend),
        file_retention_cleanup_run_history_repository=MysqlRetentionCleanupRunHistoryRepository(backend),
        document_job_repository=MysqlDocumentJobRepository(backend),
        document_job_event_repository=MysqlDocumentJobEventRepository(backend),
        document_job_callback_message_store=MysqlDocumentJobCallbackMessageStore(backend),
        document_job_translation_batch_repository=MysqlDocumentJobTranslationBatchRepository(backend),
        internal_user_repository=MysqlInternalUserRepository(backend),
        saved_view_repository=MysqlSavedViewRepository(backend),
        terminology_release_repository=MysqlTerminologyReleaseRepository(backend),
        resource_version_repository=MysqlResourceVersionRepository(backend),
        template_catalog_repository=MysqlTemplateCatalogRepository(backend),
        term_rule_proposal_repository=MysqlTermRuleProposalRepository(backend),
        term_rule_review_repository=MysqlTermRuleReviewRepository(backend),
        term_rule_asset_repository=MysqlTermRuleAssetRepository(backend),
        translation_term_repository=MysqlTranslationTermRepository(backend),
        close_callback=backend.close,
    )


def build_persistence_adapters(
    settings: Settings,
    *,
    mysql_connect_factory: ConnectFactory | None = None,
    initialize: bool = True,
) -> PersistenceAdapters:
    """根据 Settings 选择元数据后端，按调用方要求初始化目录和 schema。"""

    if initialize and settings.jobs_repository_backend in {"database", "mysql"}:
        settings.jobs_dir.mkdir(parents=True, exist_ok=True)
        settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    if settings.jobs_repository_backend == "database":
        return build_sqlite_persistence_adapters(settings.jobs_metadata_database_file, initialize=initialize)
    if settings.jobs_repository_backend == "mysql":
        return build_mysql_persistence_adapters(
            MysqlPersistenceConfig(
                host=settings.jobs_mysql_host,
                port=settings.jobs_mysql_port,
                user=settings.jobs_mysql_user,
                password=settings.jobs_mysql_password,
                database=settings.jobs_mysql_database,
                charset=settings.jobs_mysql_charset,
                connect_timeout_seconds=settings.jobs_mysql_connect_timeout_seconds,
                read_timeout_seconds=settings.jobs_mysql_read_timeout_seconds,
                write_timeout_seconds=settings.jobs_mysql_write_timeout_seconds,
                pool_size=settings.jobs_mysql_pool_size,
                pool_max_overflow=settings.jobs_mysql_pool_max_overflow,
                pool_recycle_seconds=settings.jobs_mysql_pool_recycle_seconds,
                pool_timeout_seconds=settings.jobs_mysql_pool_timeout_seconds,
                ssl_enabled=settings.jobs_mysql_ssl_enabled,
                ssl_ca_path=(
                    str(settings.jobs_mysql_ssl_ca_file_path)
                    if settings.jobs_mysql_ssl_ca_file_path is not None
                    else ""
                ),
                ssl_verify_cert=settings.jobs_mysql_ssl_verify_cert,
                auto_schema_init=settings.jobs_mysql_auto_schema_init,
                indexed_reads_v2_enabled=settings.jobs_mysql_indexed_reads_v2_enabled,
            ),
            connect_factory=mysql_connect_factory,
            initialize=initialize,
            verify_indexed_reads_gate=True,
        )
    return build_file_persistence_adapters(settings.data_path, initialize=initialize)
