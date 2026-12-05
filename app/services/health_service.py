# File: app/services/health_service.py
# Purpose: 聚合后端就绪状态、指标和只读运维告警信号。

from __future__ import annotations

import os
import shutil
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from threading import Lock
import time
from typing import Any, Literal
from uuid import uuid4

from app.api.v1.routers.health_schemas import (
    HealthDeploymentInfo,
    HealthMetricsResponse,
    HealthOpsAlertItem,
    HealthOpsAlertsResponse,
    HealthOpsAlertSafety,
    HealthOpsAlertSummary,
    HealthReadyResponse,
)
from app.clients import openai_sdk
from app.core.config import Settings
from app.infrastructure.pdf_crop import poppler_tools_available
from app.infrastructure.pdf_sandbox_client import build_pdf_sandbox_client
from app.domains.audit.repository import AuditEventRepositoryProtocol
from app.domains.document_jobs.event_telemetry import (
    JobEventFailureSnapshot,
    JobEventFailureTracker,
)
from app.domains.document_jobs.recovery import (
    PeriodicRecoverySweepSnapshot,
    PeriodicRecoverySweepStateTracker,
    StartupRecoverySnapshot,
    StartupRecoveryStateTracker,
    is_periodic_recovery_sweep_active,
)
from app.domains.document_jobs.repository import (
    DocumentJobCallbackMessageStoreProtocol,
    DocumentJobRepositoryProtocol,
)
from app.domains.mineru.config import EffectiveMinerUConfig, MinerUConfigError
from app.domains.resources.models import utc_now
from app.domains.translation.provider_config import EffectiveAiProviderConfig
from app.domains.resources.repository import ResourceVersionRepositoryProtocol
from app.domains.translation.modes import TRANSLATION_LANGUAGE_PAIRS, is_translation_mode, translation_prompt_path
from app.domains.users.repository import InternalUserRepositoryProtocol


DEFAULT_TERM_RULE_SET_ID = "electronics-default"
DEFAULT_TRANSLATION_PROFILE_ID = "electronics-en2zh"
RESOURCE_TYPES = ("template", "term_rule_set", "translation_profile")
DOCUMENT_JOB_STALE_SECONDS = 600
_REMOTE_SANDBOX_HEALTH_CACHE_TTL_SECONDS = 3.0


READINESS_REQUIRED_CHECKS = (
    "jobs_dir_exists",
    "jobs_dir_writable",
    "tmp_dir_exists",
    "template_docx_exists",
    "layout_config_exists",
    "subscript_config_exists",
)

READINESS_NON_BLOCKING_CHECKS = (
    "mineru_api_token_configured",
    "pdf_submission_available",
    "pdf_crop_tools_available",
    "translation_available",
    "p0_document_jobs_ready",
    "document_jobs_automatic_execution_enabled",
    "document_job_callback_replayable_messages",
    "document_job_callback_failed_messages",
    "document_job_event_write_failures",
)


class HealthService:
    """汇总运行时只读健康、metrics 和运维告警 readiness。"""

    def __init__(
        self,
        settings: Settings,
        *,
        effective_repository_backend: Literal["file", "database", "mysql"] = "file",
        artifact_storage_backend: str = "local_file",
        document_job_repository: DocumentJobRepositoryProtocol | None = None,
        document_job_callback_message_store: DocumentJobCallbackMessageStoreProtocol | None = None,
        audit_event_repository: AuditEventRepositoryProtocol | None = None,
        internal_user_repository: InternalUserRepositoryProtocol | None = None,
        resource_version_repository: ResourceVersionRepositoryProtocol | None = None,
        default_template_id_getter: Callable[[], str] | None = None,
        ai_provider_config_service: Any | None = None,
        mineru_config_service: Any,
        startup_recovery_tracker: StartupRecoveryStateTracker | None = None,
        periodic_recovery_tracker: PeriodicRecoverySweepStateTracker | None = None,
        job_event_failure_tracker: JobEventFailureTracker | None = None,
    ) -> None:
        self.settings = settings
        self.effective_repository_backend = effective_repository_backend
        self.artifact_storage_backend = artifact_storage_backend
        self.document_job_repository = document_job_repository
        self.document_job_callback_message_store = document_job_callback_message_store
        self.audit_event_repository = audit_event_repository
        self.internal_user_repository = internal_user_repository
        self.resource_version_repository = resource_version_repository
        self.default_template_id_getter = default_template_id_getter
        self.ai_provider_config_service = ai_provider_config_service
        self.mineru_config_service = mineru_config_service
        self.startup_recovery_tracker = startup_recovery_tracker
        self.periodic_recovery_tracker = periodic_recovery_tracker
        self.job_event_failure_tracker = job_event_failure_tracker
        self._pdf_sandbox_client = build_pdf_sandbox_client(settings)
        self._pdf_sandbox_health_lock = Lock()
        self._pdf_sandbox_health_cache: tuple[float, tuple[bool, str | None]] | None = None
        self._write_probe_lock = Lock()
        self._write_probe_cache: dict[Path, tuple[float, bool]] = {}
        self.started_at = utc_now()

    def _is_writable(self, path: Path | None = None) -> bool:
        target = (path or self.settings.data_path).resolve()
        ttl = self.settings.health_write_probe_cache_ttl_seconds
        now_mono = time.monotonic()
        if ttl > 0:
            with self._write_probe_lock:
                cached = self._write_probe_cache.get(target)
                if cached is not None and (now_mono - cached[0]) < ttl:
                    return cached[1]
        try:
            target.mkdir(parents=True, exist_ok=True)
            probe = target / f".write_probe.{os.getpid()}.{uuid4().hex[:8]}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            writable = True
        except OSError:
            writable = False
        if ttl > 0:
            with self._write_probe_lock:
                self._write_probe_cache[target] = (time.monotonic(), writable)
        return writable

    def build_dependency_checks(self) -> dict[str, Any]:
        template_path = self.settings.default_template_path
        layout_config_path = self.settings.layout_config_path
        subscript_config_path = self.settings.subscript_config_path
        translation_prompt_exists_by_language_pair = {
            language_pair: translation_prompt_path(self.settings.root_dir, language_pair).exists()
            for language_pair in TRANSLATION_LANGUAGE_PAIRS
        }
        translation_prompt_exists = all(translation_prompt_exists_by_language_pair.values())
        ai_provider_config_error: str | None = None
        try:
            ai_provider_config = self._effective_ai_provider_config()
        except RuntimeError:
            ai_provider_config_error = "ai_provider_config_invalid"
            ai_provider_config = self._settings_ai_provider_config()
        mineru_config_error: str | None = None
        try:
            mineru_config = self.mineru_config_service.get_effective_config()
        except MinerUConfigError:
            mineru_config_error = "mineru_config_invalid"
            mineru_config = EffectiveMinerUConfig(api_token=None, uid=None, source="runtime_config")
        translation_provider_enabled = ai_provider_config.backend == "openai_compatible"
        translation_client_configured = bool(ai_provider_config.api_key) and openai_sdk.OpenAI is not None
        translation_available = translation_provider_enabled and translation_client_configured and translation_prompt_exists
        pdf_submission_available = mineru_config.api_token_configured
        artifact_root = self._artifact_root()
        resource_labels = self._build_default_resource_labels()
        mineru_callback_url_configured = bool(self.settings.mineru_callback_url.strip())
        mineru_uid_configured = mineru_config.uid_configured
        pdf_crop_tools_available, pdf_sandbox_error = self._check_pdf_tools_availability()
        p0_document_jobs = self._build_p0_document_jobs_readiness(
            mineru_api_token_configured=mineru_config.api_token_configured,
            mineru_uid_configured=mineru_uid_configured,
            mineru_config_error=mineru_config_error,
            pdf_crop_tools_available=pdf_crop_tools_available,
        )
        document_job_observation = self._build_document_job_observation()
        document_job_callback_observation = self._build_document_job_callback_observation()
        startup_recovery = self._startup_recovery_snapshot()
        periodic_recovery = (
            self.periodic_recovery_tracker.snapshot()
            if self.periodic_recovery_tracker is not None
            else PeriodicRecoverySweepSnapshot(
                enabled=is_periodic_recovery_sweep_active(self.settings),
                interval_seconds=self.settings.periodic_recovery_sweep_interval_seconds,
            )
        )
        event_failure_snapshot = (
            self.job_event_failure_tracker.snapshot()
            if self.job_event_failure_tracker is not None
            else JobEventFailureSnapshot()
        )
        if self.settings.startup_recovery_gate_ready:
            if startup_recovery.status == "failed":
                p0_document_jobs["blockers"].append("startup_recovery_failed")
            elif not startup_recovery.ready:
                p0_document_jobs["blockers"].append("startup_recovery_not_ready")
            p0_document_jobs["blockers"] = list(dict.fromkeys(p0_document_jobs["blockers"]))
            p0_document_jobs["ready"] = not p0_document_jobs["blockers"]

        checks: dict[str, Any] = {
            "readiness_required_checks": list(READINESS_REQUIRED_CHECKS),
            "readiness_non_blocking_checks": list(READINESS_NON_BLOCKING_CHECKS),
            "configured_repository_backend": self.settings.jobs_repository_backend,
            "effective_repository_backend": self.effective_repository_backend,
            "worker_mode": self.settings.jobs_worker_mode,
            "document_jobs_worker_backend": self.settings.document_jobs_worker_backend,
            "document_jobs_celery_queue": self.settings.document_jobs_celery_queue,
            "document_jobs_translation_batch_celery_queue": self.settings.document_jobs_translation_batch_celery_queue,
            "artifact_storage": self.artifact_storage_backend,
            "jobs_dir_exists": self.settings.jobs_dir.exists(),
            "jobs_dir_writable": self._is_writable(),
            "artifact_root_writable": self._is_writable(artifact_root),
            "artifact_disk_free_bytes": self._disk_free_bytes(artifact_root),
            "tmp_dir_exists": self.settings.tmp_dir.exists(),
            "template_docx_exists": template_path is not None and template_path.exists(),
            "layout_config_exists": layout_config_path is not None and layout_config_path.exists(),
            "subscript_config_exists": subscript_config_path is not None and subscript_config_path.exists(),
            "translation_prompt_exists": translation_prompt_exists,
            "translation_prompt_exists_by_language_pair": translation_prompt_exists_by_language_pair,
            "mineru_api_token_configured": mineru_config.api_token_configured,
            "mineru_config_source": mineru_config.source,
            "mineru_config_updated_at": mineru_config.updated_at,
            "mineru_config_error": mineru_config_error,
            "mineru_callback_url_configured": mineru_callback_url_configured,
            "mineru_uid_configured": mineru_uid_configured,
            "pdf_submission_available": pdf_submission_available,
            "pdf_crop_tools_available": pdf_crop_tools_available,
            "pdf_sandbox_backend": self.settings.pdf_sandbox_backend,
            "pdf_sandbox_ready": pdf_crop_tools_available if self.settings.pdf_sandbox_backend == "remote" else None,
            "pdf_sandbox_error": pdf_sandbox_error,
            "public_deployment_mode": self.settings.public_deployment_mode,
            "p0_document_jobs_required": p0_document_jobs["required"],
            "p0_document_jobs_ready": p0_document_jobs["ready"],
            "document_jobs_automatic_execution_enabled": p0_document_jobs["automatic_execution_enabled"],
            "p0_document_jobs_blockers": p0_document_jobs["blockers"],
            "p0_document_jobs_warnings": p0_document_jobs["warnings"],
            "startup_recovery_mode": startup_recovery.mode,
            "startup_recovery_status": startup_recovery.status,
            "startup_recovery_ready": startup_recovery.ready,
            "startup_recovery_gate_ready": self.settings.startup_recovery_gate_ready,
            "startup_recovery": startup_recovery.to_dict(),
            "periodic_recovery_sweep_enabled": periodic_recovery.enabled,
            "periodic_recovery_sweep_status": periodic_recovery.status,
            "periodic_recovery_sweep": periodic_recovery.to_dict(),
            "document_jobs_running_stale_count": document_job_observation["stale_count"],
            "document_jobs_timed_out_count": document_job_observation["timed_out_count"],
            "document_jobs_running_oldest_age_seconds": document_job_observation["oldest_age_seconds"],
            "document_jobs_canceled_unsettled_count": document_job_observation["canceled_unsettled_count"],
            "document_job_callback_pending_messages": document_job_callback_observation["status_counts"].get("pending", 0),
            "document_job_callback_running_messages": document_job_callback_observation["status_counts"].get("running", 0),
            "document_job_callback_processed_messages": document_job_callback_observation["status_counts"].get("processed", 0),
            "document_job_callback_failed_messages": document_job_callback_observation["status_counts"].get("failed", 0),
            "document_job_callback_ignored_messages": document_job_callback_observation["status_counts"].get("ignored", 0),
            "document_job_callback_replayable_messages": document_job_callback_observation["replayable_count"],
            "document_job_callback_oldest_replayable_age_seconds": document_job_callback_observation["oldest_replayable_age_seconds"],
            "document_job_event_write_failures": event_failure_snapshot.failure_count,
            "document_job_event_write_last_error_code": event_failure_snapshot.last_error_code,
            "document_job_event_write_last_failed_at": (
                event_failure_snapshot.last_failed_at.isoformat()
                if event_failure_snapshot.last_failed_at is not None
                else None
            ),
            "openai_api_key_configured": bool(ai_provider_config.api_key),
            "openai_base_url_configured": bool(ai_provider_config.base_url),
            "openai_model": ai_provider_config.model,
            "translation_provider_backend": ai_provider_config.backend,
            "ai_provider_config_source": ai_provider_config.source,
            "ai_provider_config_updated_at": ai_provider_config.updated_at,
            "ai_provider_config_error": ai_provider_config_error,
            "translation_debug_archive_enabled": self.settings.translation_debug_archive_enabled,
            "default_translation_mode": self.settings.default_translation_mode,
            "translation_required_for_default_mode": is_translation_mode(self.settings.default_translation_mode),
            "translation_client_configured": translation_client_configured,
            "translation_available": translation_available,
            "default_template_version": resource_labels["template"],
            "default_term_rule_version": resource_labels["term_rule_set"],
            "default_translation_profile_version": resource_labels["translation_profile"],
            "mysql_schema_bootstrap_available": self.effective_repository_backend == "mysql",
        }

        blockers: list[str] = []
        if not checks["jobs_dir_exists"]:
            blockers.append("jobs_dir_missing")
        if not checks["jobs_dir_writable"]:
            blockers.append("data_dir_not_writable")
        if not checks["tmp_dir_exists"]:
            blockers.append("tmp_dir_missing")
        if not checks["template_docx_exists"]:
            blockers.append("default_template_missing")
        if not checks["layout_config_exists"]:
            blockers.append("layout_config_missing")
        if not checks["subscript_config_exists"]:
            blockers.append("subscript_config_missing")
        if checks["translation_required_for_default_mode"] and not checks["translation_available"]:
            blockers.append("default_translation_unavailable")
        if ai_provider_config_error is not None and checks["translation_required_for_default_mode"]:
            blockers.append(ai_provider_config_error)
        if mineru_config_error is None and mineru_callback_url_configured and not mineru_uid_configured:
            blockers.append("mineru_uid_missing")
        blockers.extend(p0_document_jobs["blockers"])

        warnings: list[str] = []
        if mineru_config_error is not None:
            warnings.append(mineru_config_error)
            checks["pdf_submission_unavailable_reason"] = "MinerU 运行时配置文件不可读取"
        elif not checks["pdf_submission_available"]:
            warnings.append("mineru_api_token_missing")
            checks["pdf_submission_unavailable_reason"] = "MINERU_API_TOKEN 未配置"
        if not checks["translation_available"] and not checks["translation_required_for_default_mode"]:
            warnings.append("translation_unavailable")
        if ai_provider_config_error is not None and not checks["translation_required_for_default_mode"]:
            warnings.append(ai_provider_config_error)
        warnings.extend(p0_document_jobs["warnings"])
        if document_job_observation["stale_count"] > 0:
            warnings.append("document_jobs_stale_running_present")
        if document_job_observation["timed_out_count"] > 0:
            warnings.append("document_jobs_timed_out_present")
        if document_job_callback_observation["replayable_count"] > 0:
            warnings.append("document_job_callback_replayable_messages_present")
        if document_job_callback_observation["status_counts"].get("failed", 0) > 0:
            warnings.append("document_job_callback_failed_messages_present")
        if startup_recovery.status == "degraded":
            warnings.append("startup_recovery_degraded")
        elif startup_recovery.status == "failed":
            warnings.append("startup_recovery_failed")
        if self.settings.production_like and not self.settings.production_strict_config_guard:
            warnings.append("production_strict_config_guard_disabled")
        if event_failure_snapshot.failure_count > 0:
            warnings.append("document_job_event_write_failures_present")

        blockers = list(dict.fromkeys(blockers))
        warnings = list(dict.fromkeys(warnings))
        checks["deployment_init_ready"] = not blockers
        checks["deployment_init_missing_steps"] = blockers
        checks["readiness_blockers"] = blockers
        checks["readiness_warnings"] = warnings
        if not checks["translation_available"]:
            if not checks["openai_api_key_configured"]:
                checks["translation_unavailable_reason"] = "OPENAI_API_KEY 未配置"
            elif checks["ai_provider_config_error"]:
                checks["translation_unavailable_reason"] = "AI provider 配置文件不可读取"
            elif openai_sdk.OpenAI is None:
                checks["translation_unavailable_reason"] = "openai Python SDK 不可用"
            elif not checks["translation_prompt_exists"]:
                checks["translation_unavailable_reason"] = "翻译 prompt 文件缺失"
        return checks

    def _effective_ai_provider_config(self) -> EffectiveAiProviderConfig:
        if self.ai_provider_config_service is None:
            return self._settings_ai_provider_config()
        return self.ai_provider_config_service.get_effective_config()

    def _settings_ai_provider_config(self) -> EffectiveAiProviderConfig:
        return EffectiveAiProviderConfig(
            backend=self.settings.translation_provider_backend,
            base_url=self.settings.openai_base_url or None,
            api_key=self.settings.openai_api_key or None,
            model=self.settings.openai_model,
            timeout_seconds=self.settings.translation_provider_timeout_seconds,
            max_output_tokens=self.settings.translation_provider_max_output_tokens,
            source="settings",
        )

    def _check_pdf_tools_availability(self) -> tuple[bool, str | None]:
        """按 PDF_SANDBOX_BACKEND 核验本地 Poppler 或远端无密 pdf-sandbox 服务可用性（远端结果短 TTL 缓存）。"""

        if self.settings.pdf_sandbox_backend == "remote":
            client = self._pdf_sandbox_client
            if client is None:
                return False, "pdf_sandbox_unconfigured"
            now = time.monotonic()
            with self._pdf_sandbox_health_lock:
                cached = self._pdf_sandbox_health_cache
                if cached is not None and now < cached[0]:
                    return cached[1]
                result = client.check_ready(timeout=1.5)
                self._pdf_sandbox_health_cache = (
                    time.monotonic() + _REMOTE_SANDBOX_HEALTH_CACHE_TTL_SECONDS,
                    result,
                )
                return result
        return poppler_tools_available(), None

    def _build_p0_document_jobs_readiness(
        self,
        *,
        mineru_api_token_configured: bool,
        mineru_uid_configured: bool,
        mineru_config_error: str | None,
        pdf_crop_tools_available: bool,
    ) -> dict[str, Any]:
        """判断 P0 document_jobs 自动执行链路是否满足当前环境的发布门禁。"""

        required = self.settings.production_like
        worker_backend = self.settings.document_jobs_worker_backend
        automatic_execution_enabled = worker_backend in {"celery", "eager"}
        blockers: list[str] = []
        warnings: list[str] = []

        if worker_backend == "disabled":
            if required:
                blockers.append("document_jobs_worker_backend_disabled")
            else:
                warnings.append("document_jobs_worker_backend_disabled")
        elif worker_backend == "celery":
            if not self.settings.document_jobs_celery_broker_url.strip():
                blockers.append("document_jobs_celery_broker_url_missing")
            if not self.settings.document_jobs_celery_queue.strip():
                blockers.append("document_jobs_celery_queue_missing")
            if not self.settings.document_jobs_translation_batch_celery_queue.strip():
                blockers.append("document_jobs_translation_batch_celery_queue_missing")
        elif worker_backend == "eager" and required:
            blockers.append("document_jobs_worker_backend_eager_in_production")

        if not pdf_crop_tools_available:
            # 占位裁切、图片回退和整页降级都依赖 Poppler；生产环境缺失时页面失败无法恢复。
            (blockers if required else warnings).append("pdf_crop_tools_missing")

        if required:
            if self.effective_repository_backend != "mysql":
                blockers.append("document_jobs_metadata_store_not_mysql")
            if not self.settings.auth_jwt_secret_key.strip():
                blockers.append("auth_jwt_secret_key_missing")
            if not self._auth_users_source_configured():
                blockers.append("auth_internal_users_source_missing")
            if mineru_config_error is not None:
                blockers.append(mineru_config_error)
            elif not mineru_api_token_configured:
                blockers.append("mineru_api_token_missing")
            if (
                mineru_config_error is None
                and self.settings.mineru_callback_url.strip()
                and not mineru_uid_configured
            ):
                blockers.append("mineru_uid_missing")

        return {
            "required": required,
            "ready": not blockers,
            "automatic_execution_enabled": automatic_execution_enabled,
            "blockers": blockers,
            "warnings": warnings,
        }

    def _auth_users_source_configured(self) -> bool:
        if self.internal_user_repository is not None and self.internal_user_repository.count_internal_users() > 0:
            return True
        users_file = self.settings.auth_internal_users_file_path
        if users_file is not None:
            try:
                return users_file.exists() and bool(users_file.read_text(encoding="utf-8").strip())
            except OSError:
                return False
        return bool(self.settings.auth_internal_users_json.strip())

    def _build_document_job_observation(self) -> dict[str, int]:
        """汇总 document_jobs 运行中停滞和超时信号，不修改任务状态。"""

        now = utc_now()
        stale_count = 0
        timed_out_count = 0
        oldest_age_seconds = 0
        canceled_unsettled_count = 0
        if self.document_job_repository is None:
            return {
                "stale_count": stale_count,
                "timed_out_count": timed_out_count,
                "oldest_age_seconds": oldest_age_seconds,
                "canceled_unsettled_count": canceled_unsettled_count,
            }
        settle_alert_threshold = self.settings.cancellation_settlement_alert_after_seconds
        narrow_loader = getattr(self.document_job_repository, "list_active_or_unsettled_document_jobs", None)
        jobs = narrow_loader() if callable(narrow_loader) else self.document_job_repository.list_document_jobs()
        for job in jobs:
            if job.is_deleting_or_deleted:
                continue
            if (
                job.status == "canceled"
                and job.cancellation_settlement is not None
                and job.cancellation_settlement.state == "pending_settlement"
            ):
                req_at = job.cancellation_settlement.requested_at
                if req_at.tzinfo is None:
                    req_at = req_at.replace(tzinfo=now.tzinfo)
                if (now - req_at).total_seconds() >= settle_alert_threshold:
                    canceled_unsettled_count += 1
            if job.archived_at is not None or job.status not in {"pending", "queued", "running"}:
                continue
            age_seconds = max(0, int((now - job.updated_at).total_seconds()))
            oldest_age_seconds = max(oldest_age_seconds, age_seconds)
            if age_seconds >= DOCUMENT_JOB_STALE_SECONDS:
                stale_count += 1
            if job.timeout_at is not None and job.timeout_at <= now:
                timed_out_count += 1
        return {
            "stale_count": stale_count,
            "timed_out_count": timed_out_count,
            "oldest_age_seconds": oldest_age_seconds,
            "canceled_unsettled_count": canceled_unsettled_count,
        }

    def _build_document_job_callback_observation(self) -> dict[str, Any]:
        """汇总 document_jobs callback message 状态，不读取 callback payload。"""

        counts = {"pending": 0, "running": 0, "processed": 0, "failed": 0, "ignored": 0}
        if self.document_job_callback_message_store is None:
            return {
                "status_counts": counts,
                "replayable_count": 0,
                "oldest_replayable_age_seconds": 0,
            }
        counts.update({
            key: int(value)
            for key, value in self.document_job_callback_message_store.count_callback_messages_by_status().items()
            if key in counts
        })
        replayable_messages = self.document_job_callback_message_store.list_replayable_callback_messages()
        oldest_age_seconds = 0
        if replayable_messages:
            now = utc_now()
            oldest = min((message.updated_at or message.created_at) for message in replayable_messages)
            oldest_age_seconds = max(0, int((now - oldest).total_seconds()))
        return {
            "status_counts": counts,
            "replayable_count": len(replayable_messages),
            "oldest_replayable_age_seconds": oldest_age_seconds,
        }

    def build_ops_alerts_response(self) -> HealthOpsAlertsResponse:
        """生成 Admin-only 只读运维告警 readiness 响应。"""

        checks = self.build_dependency_checks()
        document_job_counts = self._build_document_job_status_counts()
        summary = self._build_ops_alert_summary(checks, document_job_counts)
        alerts = self._build_ops_alert_items(checks, document_job_counts)
        return HealthOpsAlertsResponse(
            status=self._build_ops_alert_status(alerts),
            app_name=self.settings.app_name,
            generated_at=utc_now(),
            summary=summary,
            alerts=alerts,
            safety=HealthOpsAlertSafety(),
        )

    def build_metrics_response(self) -> HealthMetricsResponse:
        callback_observation = self._build_document_job_callback_observation()
        resource_counts = self._build_resource_version_counts()
        resource_labels = self._build_default_resource_labels()
        resources: dict[str, int | str | None] = {
            "template_versions": resource_counts["template"],
            "term_rule_set_versions": resource_counts["term_rule_set"],
            "translation_profile_versions": resource_counts["translation_profile"],
            "default_template_version": resource_labels["template"],
            "default_term_rule_version": resource_labels["term_rule_set"],
            "default_translation_profile_version": resource_labels["translation_profile"],
        }
        return HealthMetricsResponse(
            status="ok",
            app_name=self.settings.app_name,
            generated_at=utc_now(),
            deployment=self._build_deployment_info(),
            metadata_store=self.effective_repository_backend,
            artifact_storage=self.artifact_storage_backend,
            worker_mode=self.settings.jobs_worker_mode,
            # 保留前端计数字段的读取合同，已退役链路不再读取仓储。
            jobs={},
            stage_messages={},
            document_jobs=self._build_document_job_status_counts(),
            document_job_callback_messages=callback_observation["status_counts"],
            resources=resources,
            audit_events={"total": self._count_audit_events()},
        )

    def _build_deployment_info(self) -> HealthDeploymentInfo:
        """返回可用于健康响应和验证报告的非敏感发布标识。"""

        deployment_id = self.settings.deployment_id.strip() or None
        return HealthDeploymentInfo(
            environment=self.settings.app_env,
            public_deployment_mode=self.settings.public_deployment_mode,
            version=self.settings.app_version,
            deployment_id=deployment_id,
            started_at=self.started_at,
        )

    def _build_ops_alert_summary(
        self,
        checks: dict[str, Any],
        document_job_counts: dict[str, int],
    ) -> HealthOpsAlertSummary:
        """把 readiness 和 document_jobs 计数收敛成稳定摘要。"""

        return HealthOpsAlertSummary(
            readiness_blockers=len(self._string_list_check(checks, "readiness_blockers")),
            readiness_warnings=len(self._string_list_check(checks, "readiness_warnings")),
            callback_failed_messages=self._int_check(checks, "document_job_callback_failed_messages"),
            callback_replayable_messages=self._int_check(checks, "document_job_callback_replayable_messages"),
            callback_oldest_replayable_age_seconds=self._int_check(
                checks,
                "document_job_callback_oldest_replayable_age_seconds",
            ),
            failed_jobs=document_job_counts.get("failed", 0),
            running_jobs=document_job_counts.get("running", 0),
            worker_mode=str(checks.get("worker_mode") or self.settings.jobs_worker_mode),
            artifact_storage=str(checks.get("artifact_storage") or self.artifact_storage_backend),
        )

    def _build_ops_alert_items(
        self,
        checks: dict[str, Any],
        document_job_counts: dict[str, int],
    ) -> list[HealthOpsAlertItem]:
        """根据只读计数生成告警项，不执行任何恢复动作。"""

        alerts: list[HealthOpsAlertItem] = []
        blockers = self._string_list_check(checks, "readiness_blockers")
        warnings = self._string_list_check(checks, "readiness_warnings")
        callback_failed_count = self._int_check(checks, "document_job_callback_failed_messages")
        callback_replayable_count = self._int_check(checks, "document_job_callback_replayable_messages")
        callback_oldest_replayable_age_seconds = self._int_check(
            checks,
            "document_job_callback_oldest_replayable_age_seconds",
        )
        failed_jobs = document_job_counts.get("failed", 0)
        running_jobs = document_job_counts.get("running", 0)
        p0_blockers = self._string_list_check(checks, "p0_document_jobs_blockers")
        document_jobs_stale_count = self._int_check(checks, "document_jobs_running_stale_count")
        document_jobs_timed_out_count = self._int_check(checks, "document_jobs_timed_out_count")
        canceled_unsettled_count = self._int_check(checks, "document_jobs_canceled_unsettled_count")
        startup_recovery_status = str(checks.get("startup_recovery_status") or "")
        startup_recovery_summary = checks.get("startup_recovery") if isinstance(checks.get("startup_recovery"), dict) else {}

        if blockers:
            alerts.append(
                HealthOpsAlertItem(
                    code="readiness_blockers_present",
                    severity="critical",
                    source="readiness",
                    title="存在就绪检查阻断",
                    description="、".join(blockers),
                    count=len(blockers),
                    suggested_route="/system-status",
                    suggested_action="查看系统状态中的阻断项，并按部署修复流程处理缺失依赖。",
                )
            )
        if p0_blockers:
            alerts.append(
                HealthOpsAlertItem(
                    code="p0_document_jobs_not_ready",
                    severity="critical",
                    source="readiness",
                    title="P0 文档任务执行链路未就绪",
                    description="、".join(p0_blockers),
                    count=len(p0_blockers),
                    suggested_route="/system-status",
                    suggested_action="修复 document_jobs worker、认证、MinerU 或 callback 配置后再开放上传创建任务。",
                )
            )
        if startup_recovery_status == "failed":
            alerts.append(
                HealthOpsAlertItem(
                    code="startup_recovery_failed",
                    severity="critical",
                    source="readiness",
                    title="启动恢复执行失败",
                    description=f"应用启动恢复异常中断（error_code={startup_recovery_summary.get('error_code') or 'unknown'}），可能存在未自动重投的活跃任务。",
                    count=max(1, int(startup_recovery_summary.get("failed_jobs") or 1)),
                    suggested_route="/system-status",
                    suggested_action="检查服务端启动恢复日志、数据库连接与 Worker 队列，并通过运维看板手动检查待重放任务。",
                )
            )
        elif startup_recovery_status == "degraded":
            failed_recovery_jobs = max(1, int(startup_recovery_summary.get("failed_jobs") or 1))
            alerts.append(
                HealthOpsAlertItem(
                    code="startup_recovery_degraded",
                    severity="warning",
                    source="readiness",
                    title="启动恢复部分降级",
                    description=f"启动恢复已完成，但有 {failed_recovery_jobs} 个任务重投失败。",
                    count=failed_recovery_jobs,
                    suggested_route="/system-status",
                    suggested_action="查看启动恢复日志与失败任务详情，按需在运维看板执行手动 replay。",
                )
            )
        if "production_strict_config_guard_disabled" in warnings:
            alerts.append(
                HealthOpsAlertItem(
                    code="production_strict_config_guard_disabled",
                    severity="warning",
                    source="readiness",
                    title="严格生产配置护栏已关闭",
                    description="当前近生产环境已显式关闭 PRODUCTION_STRICT_CONFIG_GUARD，部分生产拓扑与密钥强校验处于降级状态。",
                    count=1,
                    suggested_route="/system-status",
                    suggested_action="核对生产拓扑、MySQL 迁移门禁与密钥配置后恢复 PRODUCTION_STRICT_CONFIG_GUARD=true 并重启服务。",
                )
            )
        event_write_failures = int(checks.get("document_job_event_write_failures") or 0)
        if event_write_failures > 0:
            last_error_code = str(checks.get("document_job_event_write_last_error_code") or "unknown")
            alerts.append(
                HealthOpsAlertItem(
                    code="document_job_event_write_failures_present",
                    severity="warning",
                    source="readiness",
                    title="文档任务事件写入存在降级失败",
                    description=(
                        f"当前 API 进程累计发生 {event_write_failures} 次文档任务事件写入失败"
                        f"（error_code={last_error_code}），已隔离保护任务主状态；"
                        "生产 Celery Worker 侧事件失败请同步核查脱敏 system 结构化日志。"
                    ),
                    count=event_write_failures,
                    suggested_route="/system-status",
                    suggested_action="核查数据库连接、job_events 表健康状态与脱敏 system 日志，确认事件写入恢复正常。",
                )
            )
        if warnings:
            alerts.append(
                HealthOpsAlertItem(
                    code="readiness_warnings_present",
                    severity="warning",
                    source="readiness",
                    title="存在就绪检查告警",
                    description="、".join(warnings),
                    count=len(warnings),
                    suggested_route="/system-status",
                    suggested_action="查看就绪检查详情；告警只提示风险，不在此接口触发修复动作。",
                )
            )
        if callback_failed_count > 0:
            alerts.append(
                HealthOpsAlertItem(
                    code="document_job_callback_failed_messages_present",
                    severity="critical",
                    source="document_job_callbacks",
                    title="存在失败的 callback message",
                    description="失败的 document_jobs callback message 需要结合任务详情和事件流判断是否可恢复。",
                    count=callback_failed_count,
                    suggested_route="/jobs?status=running&sort=updated_at_desc",
                    suggested_action="查看任务详情中的 callback 摘要；必要时使用 Ops replay action 重新投递任务。",
                )
            )
        if callback_replayable_count > 0:
            alerts.append(
                HealthOpsAlertItem(
                    code="document_job_callback_replayable_messages_present",
                    severity="warning",
                    source="document_job_callbacks",
                    title="存在可重放的 callback message",
                    description="pending/running callback message 可随 Worker 恢复或手动 replay 继续处理。",
                    count=callback_replayable_count,
                    suggested_route="/system-status/ops-dashboard",
                    suggested_action="从运维看板 preview document_job.replay_execution 后再决定是否执行。",
                )
            )
        if callback_oldest_replayable_age_seconds >= DOCUMENT_JOB_STALE_SECONDS:
            alerts.append(
                HealthOpsAlertItem(
                    code="document_job_callback_oldest_replayable_stale",
                    severity="warning",
                    source="document_job_callbacks",
                    title="存在长时间未处理的 callback message",
                    description="最早可重放 callback message 已超过观察窗口，可能需要人工触发 replay。",
                    count=callback_oldest_replayable_age_seconds,
                    suggested_route="/system-status/ops-dashboard",
                    suggested_action="确认 Worker 状态和任务详情；必要时执行 document_job.replay_execution。",
                )
            )
        if failed_jobs > 0:
            alerts.append(
                HealthOpsAlertItem(
                    code="document_jobs_failed_present",
                    severity="warning",
                    source="jobs",
                    title="存在失败的文档任务",
                    description="存在失败的文档任务，应从任务详情查看错误阶段、事件流和文件区。",
                    count=failed_jobs,
                    suggested_route="/jobs?status=failed&sort=updated_at_desc",
                    suggested_action="如需重试，使用既有任务页面流程手动执行。",
                )
            )
        if document_jobs_timed_out_count > 0:
            alerts.append(
                HealthOpsAlertItem(
                    code="document_jobs_timed_out_present",
                    severity="critical",
                    source="jobs",
                    title="存在已超时的文档任务",
                    description="存在已超过超时时间的未终态文档任务，当前接口只报告风险不执行恢复。",
                    count=document_jobs_timed_out_count,
                    suggested_route="/jobs?status_group=active&sort=updated_at_desc",
                    suggested_action="查看任务详情和事件流，必要时使用任务页面的重试、取消或克隆流程。",
                )
            )
        if document_jobs_stale_count > 0:
            alerts.append(
                HealthOpsAlertItem(
                    code="document_jobs_stale_running_present",
                    severity="warning",
                    source="jobs",
                    title="存在长时间未更新的文档任务",
                    description="存在长时间未更新的未终态文档任务，可能来自工作进程停摆、回调缺失或服务提供方慢响应。",
                    count=document_jobs_stale_count,
                    suggested_route="/jobs?status_group=active&sort=updated_at_desc",
                    suggested_action="查看任务详情、工作进程和 MinerU 回调配置；本接口不会重投递任务。",
                )
            )
        if canceled_unsettled_count > 0:
            alerts.append(
                HealthOpsAlertItem(
                    code="canceled_job_external_work_unsettled",
                    severity="warning",
                    source="jobs",
                    title="存在取消后外部工作长期未收敛对账的任务",
                    description="已取消任务的外部解析或在途翻译超过对账观察窗口尚未收到忽略回调或中断收敛。",
                    count=canceled_unsettled_count,
                    suggested_route="/jobs?status=canceled&sort=updated_at_desc",
                    suggested_action="检查对应任务的取消对账详情、MinerU 回调及翻译 Worker 日志。",
                )
            )
        if running_jobs > 0:
            alerts.append(
                HealthOpsAlertItem(
                    code="document_jobs_running_present",
                    severity="info",
                    source="jobs",
                    title="存在运行中的文档任务",
                    description="存在运行中的文档任务；该信号用于观察，不代表需要人工干预。",
                    count=running_jobs,
                    suggested_route="/jobs?status=running&sort=updated_at_desc",
                    suggested_action="查看运行中任务样例和事件进展；本接口不取消或恢复任务。",
                )
            )
        return alerts

    @staticmethod
    def _build_ops_alert_status(alerts: list[HealthOpsAlertItem]) -> str:
        """按告警最高严重级别生成整体运维状态。"""

        if any(alert.severity == "critical" for alert in alerts):
            return "needs_attention"
        if alerts:
            return "watch"
        return "ok"

    def _artifact_root(self) -> Path:
        if self.artifact_storage_backend == "local_object":
            return self.settings.jobs_artifact_object_store_dir
        return self.settings.jobs_dir

    @staticmethod
    def _disk_free_bytes(path: Path) -> int:
        probe = path if path.exists() else path.parent
        try:
            return shutil.disk_usage(probe).free
        except OSError:
            return 0

    def _build_document_job_status_counts(self) -> dict[str, int]:
        """统计未归档 document_jobs 的状态，匹配运维看板只读列表语义。"""

        if self.document_job_repository is None:
            return {}
        counter_fn = getattr(self.document_job_repository, "count_unarchived_document_jobs_by_status", None)
        if callable(counter_fn):
            return dict(sorted((str(k), int(v)) for k, v in counter_fn().items()))
        counts: Counter[str] = Counter()
        for job in self.document_job_repository.list_document_jobs():
            if job.archived_at is None:
                counts[job.status] += 1
        return dict(sorted(counts.items()))

    def _count_audit_events(self) -> int:
        if self.audit_event_repository is None:
            return 0
        counter_fn = getattr(self.audit_event_repository, "count_audit_events", None)
        if callable(counter_fn):
            return int(counter_fn())
        return len(self.audit_event_repository.list_audit_events())

    def _build_resource_version_counts(self) -> dict[str, int]:
        counts = {resource_type: 0 for resource_type in RESOURCE_TYPES}
        repository = self.resource_version_repository
        if repository is None:
            return counts
        count_method = getattr(repository, "count_resource_versions_by_type", None)
        if callable(count_method):
            counts.update({key: int(value) for key, value in count_method().items() if key in counts})
            return counts
        for resource_type, resource_id in self._known_resource_ids().items():
            counts[resource_type] = len(repository.list_resource_versions(resource_type, resource_id))
        return counts

    def _build_default_resource_labels(self) -> dict[str, str | None]:
        labels = {resource_type: None for resource_type in RESOURCE_TYPES}
        repository = self.resource_version_repository
        if repository is None:
            return labels
        for resource_type, resource_id in self._known_resource_ids().items():
            record = repository.get_default_resource_version(resource_type, resource_id)
            if record is not None:
                labels[resource_type] = f"{record.resource_id}@{record.version}"
        return labels

    def _known_resource_ids(self) -> dict[str, str]:
        template_id = self.settings.default_template_id
        if self.default_template_id_getter is not None:
            try:
                template_id = self.default_template_id_getter()
            except Exception:
                template_id = self.settings.default_template_id
        return {
            "template": template_id,
            "term_rule_set": DEFAULT_TERM_RULE_SET_ID,
            "translation_profile": DEFAULT_TRANSLATION_PROFILE_ID,
        }

    @staticmethod
    def _string_list_check(checks: dict[str, Any], key: str) -> list[str]:
        """从 readiness checks 中安全读取字符串列表字段。"""

        value = checks.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, str) and item.strip()]
        if isinstance(value, str) and value.strip():
            return [value]
        return []

    @staticmethod
    def _int_check(checks: dict[str, Any], key: str) -> int:
        """从 readiness checks 中安全读取非负整数计数字段。"""

        value = checks.get(key)
        if isinstance(value, bool):
            return 0
        if isinstance(value, int):
            return max(0, value)
        return 0

    def _startup_recovery_snapshot(self) -> StartupRecoverySnapshot:
        """读取当前进程启动恢复状态快照；未挂载 tracker 时按配置推导初始只读态。"""

        if self.startup_recovery_tracker is not None:
            return self.startup_recovery_tracker.snapshot()
        mode = self.settings.startup_recovery_mode
        if mode == "disabled":
            return StartupRecoverySnapshot(
                mode="disabled",
                status="skipped",
                skipped_reason="startup_recovery_disabled",
            )
        return StartupRecoverySnapshot(mode=mode, status="not_started")

    def _sanitized_jobs_dir_label(self) -> str:
        """对外健康检查不暴露宿主机绝对路径，仅返回受控相对标签。"""

        raw_data_dir = (self.settings.data_dir or "").strip()
        candidate = Path(raw_data_dir) if raw_data_dir else Path("var")
        if candidate.is_absolute() or ".." in candidate.parts:
            return "<configured>"
        return (candidate / "jobs").as_posix()

    def build_ready_response(self) -> HealthReadyResponse:
        return HealthReadyResponse(
            status="ok",
            app_name=self.settings.app_name,
            deployment=self._build_deployment_info(),
            jobs_dir=self._sanitized_jobs_dir_label(),
            dependency_checks=self.build_dependency_checks(),
        )
