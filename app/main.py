# 文件： app/main.py
# 用途： 进程入口：按领域装配函数组装运行时（AppRuntime），并创建 FastAPI 应用。

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import json
import logging
import threading
import time
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.errors import register_api_error_handlers
from app.api.middleware import RequestBodyLimitMiddleware, install_trace_logging_middleware
from app.api.v1.router import router as api_v1_router
from app.composition.document_pipeline import build_document_pipeline
from app.composition.health import build_observability_services
from app.composition.platform import build_platform_services
from app.composition.startup import run_startup_bootstrap
from app.composition.terminology import build_terminology_services
from app.core.config import Settings
from app.core.logging import configure_logging
from app.core.runtime import AppRuntime
from app.core.startup_guard import (
    build_sanitized_startup_config_summary,
    detect_unknown_env_vars,
    validate_runtime_guardrails,
)
from app.infrastructure.persistence import build_persistence_adapters


def _validate_runtime_guardrails(settings: Settings) -> None:
    """阻止近生产环境以危险默认配置或占位符凭据启动。"""

    validate_runtime_guardrails(settings)


def build_runtime(settings: Settings | None = None, *, initialize: bool = False) -> AppRuntime:
    """装配运行时，API 工厂显式启用目录、数据库 schema 和种子初始化。"""

    resolved_settings = settings or Settings()
    configure_logging(resolved_settings.app_env, resolved_settings.log_format)
    _validate_runtime_guardrails(resolved_settings)
    system_logger = logging.getLogger("system")
    unknown_env_vars = detect_unknown_env_vars()
    if unknown_env_vars:
        system_logger.warning(
            "检测到未识别的业务前缀环境变量（已忽略，请核对是否拼写错误）: %s",
            ", ".join(unknown_env_vars),
        )
    # 持久化适配器在此构造（测试按 app.main.build_persistence_adapters 替换后端）。
    adapters = build_persistence_adapters(resolved_settings, initialize=initialize)
    pipeline: Any | None = None
    try:
        platform = build_platform_services(resolved_settings, adapters)
        pipeline = build_document_pipeline(
            resolved_settings, adapters, platform, cache_template_manifest=initialize,
        )
        terminology = build_terminology_services(resolved_settings, adapters, platform)
        if initialize:
            run_startup_bootstrap(resolved_settings, platform, pipeline, terminology)
        observability = build_observability_services(resolved_settings, adapters, platform, pipeline)
    except BaseException:
        if pipeline is not None:
            for queue in (pipeline.document_job_task_queue, pipeline.translation_batch_task_queue):
                close_fn = getattr(queue, "close", None)
                if callable(close_fn):
                    with suppress(Exception):
                        close_fn()
        adapters.close()
        raise
    if initialize:
        summary_json = json.dumps(
            build_sanitized_startup_config_summary(resolved_settings),
            ensure_ascii=False,
            sort_keys=True,
        )
        system_logger.info("运行时启动配置摘要（已脱敏）: %s", summary_json)
    return AppRuntime(
        settings=resolved_settings,
        persistence_adapters=adapters,
        audit_event_repository=adapters.audit_event_repository,
        acceptance_run_repository=adapters.acceptance_run_repository,
        document_file_repository=adapters.document_file_repository,
        file_retention_policy_repository=adapters.file_retention_policy_repository,
        file_retention_cleanup_lock_repository=adapters.file_retention_cleanup_lock_repository,
        file_retention_cleanup_run_history_repository=adapters.file_retention_cleanup_run_history_repository,
        document_job_repository=adapters.document_job_repository,
        document_job_event_repository=adapters.document_job_event_repository,
        document_job_callback_message_store=adapters.document_job_callback_message_store,
        document_job_translation_batch_repository=adapters.document_job_translation_batch_repository,
        internal_user_repository=adapters.internal_user_repository,
        saved_view_repository=adapters.saved_view_repository,
        terminology_release_repository=adapters.terminology_release_repository,
        audit_service=platform.audit_service,
        acceptance_run_service=platform.acceptance_run_service,
        auth_service=platform.auth_service,
        internal_user_management_service=platform.internal_user_management_service,
        file_upload_service=platform.file_upload_service,
        file_retention_policy_service=platform.file_retention_policy_service,
        document_ir_service=pipeline.document_ir_service,
        ai_provider_config_service=pipeline.ai_provider_config_service,
        mineru_config_service=pipeline.mineru_config_service,
        translation_provider=pipeline.translation_provider,
        document_ir_translation_service=pipeline.document_ir_translation_service,
        translation_audit_service=pipeline.translation_audit_service,
        term_version_service=pipeline.term_version_service,
        document_word_renderer=pipeline.document_word_renderer,
        document_job_use_cases=pipeline.document_job_use_cases,
        document_job_incident_service=pipeline.document_job_incident_service,
        saved_view_service=platform.saved_view_service,
        document_job_execution_service=pipeline.document_job_execution_service,
        word_preview_service=pipeline.word_preview_service,
        document_job_recovery_service=pipeline.document_job_recovery_service,
        document_job_task_queue=pipeline.document_job_task_queue,
        health_service=observability.health_service,
        template_read_service=pipeline.template_read_service,
        term_rule_service=terminology.term_rule_service,
        term_rule_import_validation_service=terminology.term_rule_import_validation_service,
        term_rule_file_sync_service=terminology.term_rule_file_sync_service,
        term_rule_set_version_service=terminology.term_rule_set_version_service,
        term_rule_proposal_service=terminology.term_rule_proposal_service,
        term_rule_review_service=terminology.term_rule_review_service,
        translation_term_set_version_service=terminology.translation_term_set_version_service,
        translation_term_proposal_service=terminology.translation_term_proposal_service,
        terminology_release_service=terminology.terminology_release_service,
        translation_profile_service=terminology.translation_profile_service,
        resource_version_service=platform.resource_version_service,
        job_resource_snapshot_service=pipeline.job_resource_snapshot_service,
        alert_delivery_provider=observability.alert_delivery_provider,
        secret_resolver=observability.secret_resolver,
        login_rate_limiter=platform.login_rate_limiter,
        translation_batch_task_queue=pipeline.translation_batch_task_queue,
        job_event_failure_tracker=pipeline.job_event_failure_tracker,
    )


def create_app(runtime: AppRuntime | None = None) -> FastAPI:
    """完成 API 初始化后组装应用，注入的运行时由调用方准备。"""

    owns_runtime = runtime is None
    app_runtime = runtime if runtime is not None else build_runtime(initialize=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        recovery_service = app.state.runtime.document_job_recovery_service
        recovery_settings = app.state.runtime.settings
        recovery_mode = recovery_settings.startup_recovery_mode
        recovery_stop_event: threading.Event | None = None
        recovery_thread: threading.Thread | None = None
        periodic_stop_event: threading.Event | None = None
        periodic_thread: threading.Thread | None = None

        try:
            if recovery_mode == "disabled":
                recovery_service.startup_recovery_tracker.mark_skipped(
                    "startup_recovery_disabled", mode="disabled"
                )
            elif recovery_mode == "blocking":
                await asyncio.to_thread(
                    recovery_service.run_startup_recovery,
                    trace_id="startup",
                )
            else:
                recovery_stop_event = threading.Event()

                def _run_background_recovery() -> None:
                    recovery_service.run_startup_recovery(
                        trace_id="startup",
                        stop_event=recovery_stop_event,
                    )

                recovery_thread = threading.Thread(
                    target=_run_background_recovery,
                    name="md2word-startup-recovery",
                    daemon=True,
                )
                app.state.startup_recovery_stop_event = recovery_stop_event
                app.state.startup_recovery_thread = recovery_thread
                recovery_thread.start()

            # 仅在生产/异步 Celery 后端且未禁用启动恢复与周期扫尾时启动低频守护线程，避免单测 eager 干扰。
            from app.domains.document_jobs.recovery import is_periodic_recovery_sweep_active

            if is_periodic_recovery_sweep_active(recovery_settings):
                periodic_stop_event = threading.Event()
                sweep_interval = recovery_settings.periodic_recovery_sweep_interval_seconds

                def _run_periodic_recovery_loop() -> None:
                    from uuid import uuid4

                    while not periodic_stop_event.wait(sweep_interval):
                        try:
                            recovery_service.run_periodic_recovery_sweep(
                                trace_id=f"periodic-{uuid4().hex[:8]}",
                                stop_event=periodic_stop_event,
                            )
                        except Exception:
                            logging.getLogger("system").exception(
                                "[document_jobs_recovery=periodic_sweep status=loop_error] 周期扫尾循环发生未预期异常。"
                            )

                periodic_thread = threading.Thread(
                    target=_run_periodic_recovery_loop,
                    name="md2word-periodic-recovery-sweeper",
                    daemon=True,
                )
                app.state.periodic_recovery_stop_event = periodic_stop_event
                app.state.periodic_recovery_thread = periodic_thread
                periodic_thread.start()

            yield
        finally:
            if recovery_stop_event is not None:
                recovery_stop_event.set()
            if periodic_stop_event is not None:
                periodic_stop_event.set()
            shutdown_timeout = recovery_settings.startup_recovery_shutdown_timeout_seconds
            # 共享单一停机截止时间并行收拢全部后台恢复线程，避免串行等待翻倍；仍有存活线程时不销毁共享 runtime。
            deadline = time.monotonic() + shutdown_timeout
            lingering_threads: list[str] = []
            for thread_label, thread in (
                ("startup_recovery", recovery_thread),
                ("periodic_recovery_sweep", periodic_thread),
            ):
                if thread is None or not thread.is_alive():
                    continue
                remaining = max(0.0, deadline - time.monotonic())
                if remaining > 0.0:
                    await asyncio.to_thread(thread.join, remaining)
                if thread.is_alive():
                    lingering_threads.append(thread_label)
            if lingering_threads:
                logging.getLogger("system").warning(
                    "[lifespan=shutdown status=timeout timeout_seconds=%s lingering_threads=%s] "
                    "后台恢复线程未在停机宽限期内退出，已跳过强制关闭共享运行时资源以避免并发连接池失效。",
                    shutdown_timeout,
                    ",".join(lingering_threads),
                )
            elif owns_runtime:
                app.state.runtime.close()

    docs_enabled = app_runtime.settings.effective_api_docs_enabled
    app = FastAPI(
        title=app_runtime.settings.app_name,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    app.state.runtime = app_runtime
    register_api_error_handlers(app)

    # 注册顺序由内向外：纯 ASGI 请求体限额 -> 纯 ASGI trace/安全头 -> CORS（确保 413/401/500 均记访问日志且合法跨域可带 CORS 头）。
    app.add_middleware(RequestBodyLimitMiddleware, settings=app_runtime.settings)
    install_trace_logging_middleware(app)

    if app_runtime.settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=app_runtime.settings.cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-CSRF-Token",
                "X-Trace-Id",
                "X-Admin-Token",
                "X-Jobs-Token",
                "X-Actor-Id",
                "X-Requested-With",
            ],
            expose_headers=["X-Trace-Id", "Content-Disposition"],
        )

    app.include_router(api_v1_router)
    return app


class LazyDefaultApp:
    """延迟构建默认 ASGI app，避免 import app.main 时立刻读取真实 .env 并连接外部依赖。"""

    def __init__(self) -> None:
        self._app: FastAPI | None = None

    def _get_app(self) -> FastAPI:
        if self._app is None:
            self._app = create_app()
        return self._app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        await self._get_app()(scope, receive, send)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get_app(), name)


app = LazyDefaultApp()
