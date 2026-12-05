from __future__ import annotations

# app/workers/document_tasks.py: document_jobs Celery task 定义。

from datetime import datetime
from functools import lru_cache
import math
from os import getpid

from celery.signals import (
    worker_init,
    worker_process_shutdown,
    worker_ready,
    worker_shutdown,
    worker_shutting_down,
)

from app.core.config import Settings
from app.core.logging import configure_logging
from app.core.runtime import AppRuntime
from app.domains.document_jobs.models import DocumentJobRecord
from app.domains.document_jobs.recovery import is_mineru_polling_job
from app.domains.document_jobs.stage_lease import (
    cleanup_worker_shutdown_flag,
    is_worker_shutting_down,
    prepare_worker_shutdown_flag,
    request_worker_shutdown,
    to_utc,
)
from app.domains.resources.models import utc_now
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


@worker_init.connect(weak=False)
def _init_worker_shutdown_flag(**_kwargs) -> None:
    """在 MainProcess fork 子进程前预设跨进程停机标记路径。"""

    prepare_worker_shutdown_flag()


@worker_shutting_down.connect(weak=False)
def _notify_worker_shutting_down(**_kwargs) -> None:
    """收到主进程优雅停机信号时原子写入共享停机标记文件（严禁在信号上下文调用 Python logging 防重入）。"""

    request_worker_shutdown()


@worker_shutdown.connect(weak=False)
def _cleanup_worker_shutdown_flag(**_kwargs) -> None:
    """主进程退出收尾时清理停机标记文件。"""

    cleanup_worker_shutdown_flag()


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


def stage_lease_retry_countdown(
    settings: Settings,
    job: DocumentJobRecord,
    *,
    now: datetime | None = None,
    current_retries: int = 0,
) -> int | None:
    """计算命中阶段执行租约让出后的有界 Celery 续投延时（秒）；不递增业务 retry_count。"""

    if job.status != "running" or job.stage_lease is None:
        return None
    checked_now = to_utc(now or utc_now())
    if job.timeout_at is not None and to_utc(job.timeout_at) <= checked_now:
        return None
    if job.timeout_at is None:
        max_retries = max(
            20,
            math.ceil(
                settings.p0_document_job_timeout_seconds
                / max(1, settings.document_job_stage_lease_retry_max_delay_seconds)
            )
            + 5,
        )
        if current_retries >= max_retries:
            return None
    expires_at = to_utc(job.stage_lease.expires_at)
    if expires_at <= checked_now:
        # 租约在让出返回瞬间刚过期：立即以 1 秒短延时续投接管，杜绝饿死窗口。
        return 1
    remaining = max(1, math.ceil((expires_at - checked_now).total_seconds()))
    delay = min(remaining + 2, settings.document_job_stage_lease_retry_max_delay_seconds)
    if job.timeout_at is not None:
        remaining_timeout = max(1, int((to_utc(job.timeout_at) - checked_now).total_seconds()))
        delay = min(delay, remaining_timeout)
    return delay


def preview_busy_retry_countdown(
    settings: Settings,
    job: DocumentJobRecord,
    *,
    now: datetime | None = None,
    current_retries: int = 0,
    min_countdown: int = 2,
) -> int | None:
    """计算 Word 预览并发 busy（running/registering 或 next_retry_at 退避）后的有界 Celery 续投延时。"""

    if (
        job.status != "running"
        or job.stage != "uploading"
        or job.is_deleting_or_deleted
        or job.archived_at is not None
        or job.prepared_result is None
        or job.word_preview_state is None
    ):
        return None
    checked_now = to_utc(now or utc_now())
    if job.timeout_at is not None and to_utc(job.timeout_at) <= checked_now:
        return None
    max_delay = max(min_countdown, settings.document_job_stage_lease_retry_max_delay_seconds)
    if job.timeout_at is None:
        max_retries = max(
            20,
            math.ceil(settings.p0_document_job_timeout_seconds / max(1, max_delay)) + 5,
        )
        if current_retries >= max_retries:
            return None

    run = job.word_preview_state.current_run
    deadline = to_utc(run.run_deadline_at)
    target: datetime | None = None
    if run.status == "running":
        if run.lease_expires_at is not None:
            lease_exp = to_utc(run.lease_expires_at)
            if lease_exp > checked_now and deadline > checked_now:
                target = min(lease_exp, deadline)
            else:
                delay = min_countdown
                if job.timeout_at is not None:
                    delay = min(delay, max(1, int((to_utc(job.timeout_at) - checked_now).total_seconds())))
                return delay
        else:
            delay = min_countdown
            if job.timeout_at is not None:
                delay = min(delay, max(1, int((to_utc(job.timeout_at) - checked_now).total_seconds())))
            return delay
    elif run.status in {"pending", "failed"} and (run.status == "pending" or run.retryable) and run.next_retry_at is not None:
        retry_at = to_utc(run.next_retry_at)
        if retry_at > checked_now and deadline > checked_now:
            target = min(retry_at, deadline)
        else:
            delay = min_countdown
            if job.timeout_at is not None:
                delay = min(delay, max(1, int((to_utc(job.timeout_at) - checked_now).total_seconds())))
            return delay
    else:
        return None

    remaining = max(1, math.ceil((target - checked_now).total_seconds()))
    delay = max(min_countdown, min(remaining + 1, max_delay))
    if job.timeout_at is not None:
        remaining_timeout = max(1, int((to_utc(job.timeout_at) - checked_now).total_seconds()))
        delay = min(delay, remaining_timeout)
    return delay


@celery_app.task(bind=True, name="document_jobs.run", acks_late=True, max_retries=None)
def run_document_job(_task, job_id: str, *, trace_id: str | None = None) -> dict | None:
    """单次推进任务；等待 MinerU、活跃阶段租约或预览 busy 时延时续投，由绝对任务期限限制总时长。"""

    if is_worker_shutting_down():
        # Worker 已进入优雅停机时不开启新阶段抢锁，交由健康副本或周期扫尾接管。
        return None
    runtime = _task_runtime(getpid())
    job = runtime.document_job_execution_service.execute_job(job_id, trace_id=trace_id)
    if job is None:
        return None
    if job.status == "running" and job.timeout_at is not None and to_utc(job.timeout_at) <= to_utc(utc_now()):
        timed_out = runtime.document_job_execution_service.mark_job_timed_out(
            job.id,
            trace_id=trace_id,
            expected_retry_count=job.retry_count,
            require_expired_timeout=True,
        ) or job
        return timed_out.model_dump(mode="json")
    if is_worker_shutting_down():
        # 优雅停机让出后不再在本进程反复排队重试，由健康副本或周期扫尾即时接管。
        return job.model_dump(mode="json")
    if is_mineru_polling_job(runtime.settings, job):
        # broker 续投不增加业务 retry_count，也不在 Worker 槽位内等待。
        raise _task.retry(countdown=runtime.settings.mineru_poll_interval_seconds)
    current_retries = int(getattr(getattr(_task, "request", None), "retries", 0) or 0)
    lease_delay = stage_lease_retry_countdown(runtime.settings, job, current_retries=current_retries)
    if lease_delay is not None:
        raise _task.retry(countdown=lease_delay)
    preview_delay = preview_busy_retry_countdown(runtime.settings, job, current_retries=current_retries)
    if preview_delay is not None:
        raise _task.retry(countdown=preview_delay)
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
