"""生产启动配置护栏、未知业务前缀环境变量告警与脱敏启动配置摘要。"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import ipaddress
import logging
import os
from typing import Any
from urllib.parse import unquote, urlsplit

from app.core.config import Settings


# 扫描未知拼写错误的业务保留前缀集合；覆盖 Settings 与运维脚本可能误拼的项目配置项。
KNOWN_BUSINESS_ENV_PREFIXES: tuple[str, ...] = (
    "APP_",
    "ADMIN_",
    "AI_PROVIDER_",
    "JOBS_",
    "AUTH_",
    "DEFAULT_",
    "MINERU_",
    "DOCUMENT_JOB_",
    "DOCUMENT_JOBS_",
    "DOCUMENT_TABLE_",
    "DOCUMENT_PUBLICATION_",
    "TRANSLATION_",
    "TEMPLATE_",
    "TEMPLATES_",
    "TERM_RULES_",
    "OPENAI_",
    "OPS_ALERT_",
    "OSS_",
    "PDF_",
    "POPPLER_",
    "WORD_PREVIEW_",
    "STARTUP_RECOVERY_",
    "PERIODIC_RECOVERY_SWEEP_",
    "RENDER_",
    "IMAGE_",
    "DOCX_",
    "FILE_",
    "FILES_",
    "INTEGRATION_",
    "PUBLIC_DEPLOYMENT_",
    "PRODUCTION_",
    "P0_DOCUMENT_",
    "STAGE_MESSAGE_",
    "PAGE_",
    "REVIEW_MANIFEST_",
    "ORPHAN_RECONCILIATION_",
    "CANCELLATION_SETTLEMENT_",
)

# 已在部署模板、转换脚本或兼容入口中合法使用但未直接挂在 Settings.model_fields 上的外部环境变量白名单。
ALLOWED_EXTERNAL_ENV_KEYS: frozenset[str] = frozenset(
    {
        "JOBS_WORKER_ID",
        "JOBS_WORKER_POLL_INTERVAL_SECONDS",
        "OPENAI_HTTP_REFERER",
        "OPENAI_X_TITLE",
        "OPENAI_ACCEPT_LANGUAGE",
        "OPENAI_USER_AGENT",
        "MINERU_CALLBACK_TOKEN",
        "MINERU_CALLBACK_TOKEN_QUERY_NAME",
        "PDF_SANDBOX_REQUIRE_TOKEN",
    }
)

_PLACEHOLDER_PREFIX = "change-me"


def _is_placeholder_secret(value: str) -> bool:
    return value.strip().lower().startswith(_PLACEHOLDER_PREFIX)


def _secret_fingerprint(value: str) -> str | None:
    stripped = value.strip()
    if not stripped:
        return None
    return hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:12]


def _extract_redis_url_password(raw_url: str) -> tuple[bool, str]:
    """判断 URL 是否为 Redis 协议并提取解码后的访问密码（绝不返回原 URL 明文）。"""

    cleaned = raw_url.strip()
    if not cleaned:
        return False, ""
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"redis", "rediss"}:
        return False, ""
    return True, unquote(parsed.password or "")


def validate_runtime_guardrails(settings: Settings) -> None:
    """在近生产部署中拦截危险默认配置与占位符凭据；严格模式开启时强制核验生产必需项。"""

    if not settings.production_like:
        return

    if settings.jobs_access_mode == "open":
        raise RuntimeError(
            "JOBS_ACCESS_MODE=open 不允许用于生产或 single_tenant_public 部署；"
            "请改用 JOBS_ACCESS_MODE=token 或 admin，并配置对应 token。"
        )

    broker_is_redis, broker_password = _extract_redis_url_password(settings.document_jobs_celery_broker_url)
    result_is_redis, result_password = _extract_redis_url_password(settings.document_jobs_celery_result_backend)
    placeholder_candidates: list[tuple[str, str]] = [
        ("AUTH_JWT_SECRET_KEY", settings.auth_jwt_secret_key),
        ("AUTH_JWT_PREVIOUS_SECRET_KEY", settings.auth_jwt_previous_secret_key),
        ("ADMIN_TOKEN", settings.admin_token),
        ("JOBS_ACCESS_TOKEN", settings.jobs_access_token),
        ("JOBS_MYSQL_PASSWORD", settings.jobs_mysql_password),
        ("PDF_SANDBOX_TOKEN", settings.pdf_sandbox_token),
        ("DOCUMENT_JOBS_CELERY_BROKER_URL", broker_password),
        ("DOCUMENT_JOBS_CELERY_RESULT_BACKEND", result_password),
    ]
    for env_name, raw_value in placeholder_candidates:
        if _is_placeholder_secret(raw_value):
            raise RuntimeError(
                f"生产或公开部署禁止使用占位符凭据：{env_name} 不能以 change-me 开头，请替换为强随机密钥。"
            )

    if not settings.production_strict_config_guard:
        logging.getLogger("system").warning(
            "[startup_guard=production_strict_config_guard_disabled app_env=%s public_deployment_mode=%s] "
            "近生产环境已显式关闭严格配置护栏，存在降级安全风险，请尽快恢复 PRODUCTION_STRICT_CONFIG_GUARD=true。",
            settings.app_env,
            settings.public_deployment_mode,
        )
        return

    violations: list[str] = []
    if settings.jobs_repository_backend != "mysql":
        violations.append("JOBS_REPOSITORY_BACKEND 必须为 mysql")
    else:
        if not settings.jobs_mysql_password.strip():
            violations.append("JOBS_REPOSITORY_BACKEND=mysql 时 JOBS_MYSQL_PASSWORD 不能为空")
        if settings.jobs_mysql_auto_schema_init:
            violations.append(
                "严格生产模式下使用 MySQL 时 JOBS_MYSQL_AUTO_SCHEMA_INIT 必须为 false（请先执行 scripts/ops/migrate_mysql_schema.py）"
            )
    if settings.document_jobs_worker_backend != "celery":
        violations.append("DOCUMENT_JOBS_WORKER_BACKEND 必须为 celery")
    else:
        if broker_is_redis and not broker_password.strip():
            violations.append("严格生产模式下 DOCUMENT_JOBS_CELERY_BROKER_URL 使用 Redis 时必须配置非空访问密码")
        if result_is_redis and not result_password.strip():
            violations.append(
                "严格生产模式下 DOCUMENT_JOBS_CELERY_RESULT_BACKEND 使用 Redis 时必须配置非空访问密码"
            )
    if len(settings.auth_jwt_secret_key.strip()) < 32:
        violations.append("AUTH_JWT_SECRET_KEY 不能为空且长度至少 32 字符")
    if settings.auth_jwt_previous_secret_key.strip() and len(settings.auth_jwt_previous_secret_key.strip()) < 32:
        violations.append("AUTH_JWT_PREVIOUS_SECRET_KEY 配置时长度至少 32 字符")
    if settings.jobs_access_mode == "token" and len(settings.jobs_access_token.strip()) < 24:
        violations.append("JOBS_ACCESS_MODE=token 时 JOBS_ACCESS_TOKEN 长度至少 24 字符")
    if (
        settings.jobs_access_mode == "admin" or settings.jobs_ops_access_mode == "admin"
    ) and len(settings.admin_token.strip()) < 24:
        violations.append("启用 admin 访问模式时 ADMIN_TOKEN 长度至少 24 字符")
    if settings.mineru_callback_url.strip():
        from app.domains.mineru.config import MinerUConfigError, MinerUConfigService

        try:
            effective_mineru = MinerUConfigService(settings).get_effective_config()
        except MinerUConfigError:
            violations.append(
                "MINERU 运行时配置文件（mineru_config.json）损坏或字段非法，无法校验 MINERU_UID"
            )
        else:
            if not effective_mineru.uid_configured:
                violations.append(
                    "配置 MINERU_CALLBACK_URL 时必须配置 MINERU_UID（或提供有效运行时 mineru_config.json）"
                )
    if settings.auth_login_rate_limit_enabled and not settings.parsed_auth_login_trusted_proxies:
        violations.append(
            "启用登录限流时必须配置 AUTH_LOGIN_TRUSTED_PROXIES（精确代理 IP 或 CIDR，禁止 *）"
        )
    if settings.auth_cookie_enabled and not settings.effective_auth_cookie_secure:
        violations.append("生产严格模式下启用认证 Cookie 时不能关闭 AUTH_COOKIE_SECURE")
    for origin in settings.cors_origins:
        parsed_origin = urlsplit(origin)
        host = (parsed_origin.hostname or "").lower().rstrip(".")
        is_local_host = host == "localhost" or host.endswith(".localhost")
        if not is_local_host:
            try:
                parsed_ip = ipaddress.ip_address(host)
            except ValueError:
                parsed_ip = None
            if parsed_ip is not None and (parsed_ip.is_loopback or parsed_ip.is_unspecified):
                is_local_host = True
        if parsed_origin.scheme != "https" or is_local_host:
            violations.append(
                f"生产严格模式下 APP_CORS_ORIGINS 仅允许 HTTPS 非本地源，检测到不合规项：{origin}"
            )
    if settings.pdf_sandbox_backend != "remote":
        violations.append("严格生产模式下 PDF_SANDBOX_BACKEND 必须为 remote")
    elif len(settings.pdf_sandbox_token.strip()) < 16:
        violations.append("PDF_SANDBOX_BACKEND=remote 时必须配置 PDF_SANDBOX_TOKEN（至少 16 位 ASCII 字符）")

    if violations:
        raise RuntimeError(
            "严格生产配置护栏（PRODUCTION_STRICT_CONFIG_GUARD=true）拦截启动："
            + "；".join(violations)
            + "。"
        )


def detect_unknown_env_vars(
    environ: Mapping[str, str] | None = None,
    *,
    settings_cls: type[Settings] = Settings,
) -> tuple[str, ...]:
    """检测以项目业务前缀开头但未在 Settings 中声明的环境变量键名（仅返回键名，不读取/输出值）。"""

    source = os.environ if environ is None else environ
    known_keys = {name.upper() for name in settings_cls.model_fields} | ALLOWED_EXTERNAL_ENV_KEYS
    unknown = [
        key
        for key in source
        if key.startswith(KNOWN_BUSINESS_ENV_PREFIXES) and key not in known_keys
    ]
    return tuple(sorted(unknown))


def build_sanitized_startup_config_summary(settings: Settings) -> dict[str, Any]:
    """构造仅含非敏感参数与 12 位密钥指纹的脱敏启动配置摘要。"""

    return {
        "app_env": settings.app_env,
        "public_deployment_mode": settings.public_deployment_mode,
        "production_like": settings.production_like,
        "production_strict_config_guard": settings.production_strict_config_guard,
        "api_docs_enabled": settings.effective_api_docs_enabled,
        "app_max_request_body_bytes": settings.app_max_request_body_bytes,
        "repository_backend": settings.jobs_repository_backend,
        "artifact_backend": settings.jobs_artifact_storage_backend,
        "worker_backend": settings.document_jobs_worker_backend,
        "mysql_pool_size": settings.jobs_mysql_pool_size,
        "mysql_read_timeout_seconds": settings.jobs_mysql_read_timeout_seconds,
        "mysql_write_timeout_seconds": settings.jobs_mysql_write_timeout_seconds,
        "mysql_ssl_enabled": settings.jobs_mysql_ssl_enabled,
        "mysql_auto_schema_init": settings.jobs_mysql_auto_schema_init,
        "mysql_indexed_reads_v2_enabled": settings.jobs_mysql_indexed_reads_v2_enabled,
        "jobs_access_mode": settings.jobs_access_mode,
        "jobs_ops_access_mode": settings.jobs_ops_access_mode,
        "jwt_secret_configured": bool(settings.auth_jwt_secret_key.strip()),
        "jwt_secret_fingerprint": _secret_fingerprint(settings.auth_jwt_secret_key),
        "jwt_previous_secret_configured": bool(settings.auth_jwt_previous_secret_key.strip()),
        "jwt_require_iss_aud": settings.auth_jwt_require_iss_aud,
        "auth_cookie_enabled": settings.auth_cookie_enabled,
        "auth_cookie_secure": settings.effective_auth_cookie_secure,
        "auth_cookie_samesite": settings.auth_cookie_samesite,
        "auth_cookie_access_token_expire_minutes": settings.auth_cookie_access_token_expire_minutes,
        "auth_refresh_token_expire_minutes": settings.auth_refresh_token_expire_minutes,
        "login_rate_limit_enabled": settings.auth_login_rate_limit_enabled,
        "login_trusted_proxies_count": len(settings.parsed_auth_login_trusted_proxies),
        "mineru_upload_hosts_count": len(settings.allowed_mineru_upload_hosts),
        "mineru_upload_trust_env": settings.mineru_upload_trust_env,
        "mineru_callback_configured": bool(settings.mineru_callback_url.strip()),
        "translation_provider_backend": settings.translation_provider_backend,
        "word_preview_backend": settings.word_preview_backend,
        "pdf_sandbox_backend": settings.pdf_sandbox_backend,
        "pdf_sandbox_url_configured": bool(settings.pdf_sandbox_url.strip()),
        "pdf_sandbox_token_configured": bool(settings.pdf_sandbox_token.strip()),
        "celery_broker_auth_configured": bool(_extract_redis_url_password(settings.document_jobs_celery_broker_url)[1].strip()),
        "translation_provider_allowed_private_hosts_count": len(settings.parsed_translation_provider_allowed_private_hosts),
        "startup_recovery_mode": settings.startup_recovery_mode,
        "startup_recovery_gate_ready": settings.startup_recovery_gate_ready,
        "startup_recovery_lock_ttl_seconds": settings.startup_recovery_lock_ttl_seconds,
        "startup_recovery_cooldown_seconds": settings.startup_recovery_cooldown_seconds,
        "startup_recovery_shutdown_timeout_seconds": settings.startup_recovery_shutdown_timeout_seconds,
        "startup_recovery_max_jobs_per_run": settings.startup_recovery_max_jobs_per_run,
        "document_job_stage_lease_seconds": settings.document_job_stage_lease_seconds,
        "document_job_stage_lease_renew_interval_seconds": settings.document_job_stage_lease_renew_interval_seconds,
        "document_job_stage_lease_retry_max_delay_seconds": settings.document_job_stage_lease_retry_max_delay_seconds,
        "translation_provider_batch_lease_seconds": settings.translation_provider_batch_lease_seconds,
        "translation_provider_batch_lease_renew_interval_seconds": (
            settings.translation_provider_batch_lease_renew_interval_seconds
        ),
        "translation_batch_queued_stale_seconds": settings.translation_batch_queued_stale_seconds,
        "periodic_recovery_sweep_enabled": settings.periodic_recovery_sweep_enabled,
        "periodic_recovery_sweep_interval_seconds": settings.periodic_recovery_sweep_interval_seconds,
        "periodic_recovery_sweep_lock_ttl_seconds": settings.periodic_recovery_sweep_lock_ttl_seconds,
        "periodic_recovery_sweep_cooldown_seconds": settings.periodic_recovery_sweep_cooldown_seconds,
        "periodic_recovery_sweep_queued_grace_seconds": settings.periodic_recovery_sweep_queued_grace_seconds,
        "periodic_recovery_sweep_max_jobs_per_run": settings.periodic_recovery_sweep_max_jobs_per_run,
    }
