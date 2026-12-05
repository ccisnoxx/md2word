from __future__ import annotations

# app/workers/document_tasks.py: document_jobs Celery task 定义。

from functools import lru_cache
from os import getpid

from celery.signals import worker_process_shutdown, worker_ready

from app.core.config import Settings
from app.core.logging import configure_logging
from app.core.runtime import AppRuntime
from app.domains.document_jobs.recovery import is_mineru_polling_job
from app.main import build_runtime
from app.workers.celery_app import celery_app


_ACTIVE_TASK_RUNTIMES: dict[int, AppRuntime] = {}


@lru_cache(maxsize=1)
def _task_runtime(_pid: int) -> AppRuntime:
    """按执行进程复用成功装配的 Runtime，fork 后使用新 PID。"""

    runtime = build_runtime()
    _ACTIVE_TASK_RUNTIMES.clear()
    _ACTIVE_TASK_RUNTIMES[_pid] = runtime
    return runtime


def _close_runtime(runtime: object) -> None:
    """释放运行时持有的队列与持久化连接池；兼容测试桩对象。"""

    if isinstance(runtime, AppRuntime):
        runtime.close()
        return
    for attr in ("document_job_task_queue", "translation_batch_task_queue", "persistence_adapters"):
        resource = getattr(runtime, attr, None)
        close_fn = getattr(resource, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


@worker_process_shutdown.connect(weak=False)
def _close_task_runtime(**_kwargs) -> None:
    """Worker 子进程退出时释放当前进程持有的持久化与队列连接池。"""

    runtime = _ACTIVE_TASK_RUNTIMES.pop(getpid(), None)
    _task_runtime.cache_clear()
    if runtime is not None:
        _close_runtime(runtime)


@celery_app.task(name="document_jobs.ping")
def ping() -> str:
    """Celery/Redis Worker 连通性测试任务。"""

    return "pong"


@celery_app.task(bind=True, name="document_jobs.run", acks_late=True, max_retries=None)
def run_document_job(_task, job_id: str, *, trace_id: str | None = None) -> dict | None:
    """单次推进任务；等待 MinerU 时延时续投，由绝对任务期限限制总时长。"""

    runtime = _task_runtime(getpid())
    job = runtime.document_job_execution_service.execute_job(job_id, trace_id=trace_id)
    if job is None:
        return None
    if is_mineru_polling_job(runtime.settings, job):
        # broker 续投不增加业务 retry_count，也不在 Worker 槽位内等待。
        raise _task.retry(countdown=runtime.settings.mineru_poll_interval_seconds)
    return job.model_dump(mode="json")


@celery_app.task(bind=True, name="document_jobs.translate_batch", acks_late=True)
def run_document_translation_batch(_task, batch_id: str, *, trace_id: str | None = None) -> dict | None:
    """按 batch_id 执行 translation provider 批次任务。"""

    runtime = _task_runtime(getpid())
    batch = runtime.document_job_execution_service.translation_batches.execute_translation_batch(batch_id, trace_id=trace_id)
    if batch is None:
        return None
    return batch.model_dump(mode="json")


@worker_ready.connect(weak=False)
def recover_mineru_polling_jobs(sender=None, **_kwargs) -> None:
    """Worker 就绪后复用现有恢复入口，仅唤醒已知 MinerU 批次。"""

    settings = Settings()
    if settings.mineru_callback_url.strip():
        # 跳过 Runtime 装配时仍需应用主进程日志配置。
        configure_logging(settings.app_env, settings.log_format)
        return
    runtime = build_runtime(settings)
    try:
        result = runtime.document_job_recovery_service.run_startup_recovery(
            trace_id="worker_startup",
            polling_only=True,
        )
        snapshot = runtime.document_job_recovery_service.startup_recovery_tracker.snapshot()
        runtime.document_job_recovery_service.logger.info(
            "[document_jobs_recovery=worker_startup status=%s scanned_jobs=%s queued_jobs=%s failed_jobs=%s duration_ms=%s] 已完成已知 MinerU 批次恢复。",
            snapshot.status,
            result.scanned_jobs,
            result.queued_jobs,
            result.failed_jobs,
            snapshot.duration_ms,
        )
    finally:
        # 主进程恢复完成后立即释放连接池，避免 prefork 子进程继承活跃 MySQL/Redis socket fd。
        _close_runtime(runtime)
