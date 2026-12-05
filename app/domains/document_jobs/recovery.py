from __future__ import annotations

# app/domains/document_jobs/recovery.py：编排任务回调观察、轮询及重放恢复。

import logging
import os
import socket
from dataclasses import dataclass, field
from datetime import datetime
from threading import Event, Lock
from typing import Any, Literal
from uuid import uuid4

from fastapi import status

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.domains.document_jobs.execution import DocumentJobTaskQueueProtocol
from app.domains.document_jobs.event_telemetry import (
    JobEventFailureTracker,
    record_job_event_write_failure,
)
from app.domains.document_jobs.models import (
    DocumentJobEventLevel,
    DocumentJobEventRecord,
    DocumentJobEventType,
    DocumentJobRecord,
)
from app.domains.document_jobs.repository import (
    DocumentJobCallbackMessageStoreProtocol,
    DocumentJobEventRepositoryProtocol,
    DocumentJobRepositoryProtocol,
)
from app.domains.document_jobs.stage_lease import to_utc
from app.domains.document_jobs.workflow import ACTIVE_DOCUMENT_JOB_STATUSES, TERMINAL_DOCUMENT_JOB_STATUSES
from app.domains.files.cleanup_lock import (
    FileRetentionCleanupLockRecord,
    FileRetentionCleanupLockRepositoryProtocol,
)
from app.domains.resources.models import utc_now


CALLBACK_MESSAGE_STATUSES = ("pending", "running", "processed", "failed", "ignored")
DOCUMENT_JOB_RECOVERY_STALE_SECONDS = 600
RECENT_PROBLEM_MESSAGE_LIMIT = 5
STARTUP_RECOVERY_FULL_LOCK_NAME = "document_job_startup_recovery:full"
STARTUP_RECOVERY_POLLING_LOCK_NAME = "document_job_startup_recovery:worker_polling"


def is_mineru_polling_job(settings: Settings, job: DocumentJobRecord) -> bool:
    """仅续投轮询模式中已知批次的当前解析，未知首次提交结果不自动重提。"""

    return (
        not settings.mineru_callback_url.strip()
        and job.archived_at is None
        and job.status == "running"
        and job.stage == "parsing"
        and bool(job.mineru_batch_id)
    )


@dataclass(frozen=True, slots=True)
class DocumentJobCallbackProblemSummary:
    """Callback message 排障摘要，不暴露 callback 原始 payload。"""

    message_id: str
    status: str
    error_code: str | None
    error_message: str | None
    attempts: int
    updated_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "status": self.status,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "attempts": self.attempts,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class DocumentJobCallbackObservation:
    """单任务或全局 callback message 观察值。"""

    job_id: str | None
    status_counts: dict[str, int]
    replayable_count: int
    oldest_replayable_age_seconds: int
    recent_problem_messages: list[DocumentJobCallbackProblemSummary] = field(default_factory=list)

    def to_summary(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status_counts": dict(self.status_counts),
            "replayable_count": self.replayable_count,
            "oldest_replayable_age_seconds": self.oldest_replayable_age_seconds,
            "recent_problem_messages": [item.to_dict() for item in self.recent_problem_messages],
        }


@dataclass(frozen=True, slots=True)
class DocumentJobReplayPreview:
    """Recovery replay 的只读 eligibility 结果。"""

    job: DocumentJobRecord | None
    eligible: bool
    missing_gates: list[str]
    warnings: list[str]
    callback_observation: DocumentJobCallbackObservation
    stale_job_detected: bool
    worker_backend: str
    automatic_execution_enabled: bool


@dataclass(frozen=True, slots=True)
class DocumentJobReplayExecutionResult:
    """Recovery replay 执行结果；不会在 HTTP 内同步推进 Word 交付链路。"""

    preview: DocumentJobReplayPreview
    executed: bool
    queued_task_id: str | None
    replayable_callback_messages: int
    ignored_callback_messages: int
    recovery_events_written: int


@dataclass(frozen=True, slots=True)
class DocumentJobStartupRecoveryResult:
    """应用启动时一次性 recovery replay 汇总。"""

    scanned_jobs: int
    eligible_jobs: int
    queued_jobs: int
    ignored_callback_messages: int
    failed_jobs: int
    skipped_reason: str | None = None
    error_code: str | None = None


StartupRecoveryStatus = Literal["not_started", "running", "succeeded", "degraded", "failed", "skipped"]


@dataclass(frozen=True, slots=True)
class StartupRecoverySnapshot:
    """线程安全的启动恢复只读状态快照，供 /health/ready 与 /health/ops-alerts 展示。"""

    mode: str
    status: StartupRecoveryStatus = "not_started"
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_ms: int | None = None
    scanned_jobs: int = 0
    eligible_jobs: int = 0
    queued_jobs: int = 0
    ignored_callback_messages: int = 0
    failed_jobs: int = 0
    skipped_reason: str | None = None
    error_code: str | None = None

    @property
    def ready(self) -> bool:
        """仅当启动恢复明确完成（成功、降级完成或显式跳过）时为就绪。"""
        return self.status in {"succeeded", "degraded", "skipped"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "status": self.status,
            "ready": self.ready,
            "started_at": self.started_at.isoformat() if self.started_at is not None else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at is not None else None,
            "duration_ms": self.duration_ms,
            "scanned_jobs": self.scanned_jobs,
            "eligible_jobs": self.eligible_jobs,
            "queued_jobs": self.queued_jobs,
            "ignored_callback_messages": self.ignored_callback_messages,
            "failed_jobs": self.failed_jobs,
            "skipped_reason": self.skipped_reason,
            "error_code": self.error_code,
        }


class StartupRecoveryStateTracker:
    """线程安全维护当前进程启动恢复状态机（不暴露内部堆栈或敏感信息）。"""

    def __init__(self, *, mode: str = "background") -> None:
        self._lock = Lock()
        self._snapshot = StartupRecoverySnapshot(mode=mode, status="not_started")

    def mark_running(self, *, mode: str | None = None) -> StartupRecoverySnapshot:
        now = utc_now()
        with self._lock:
            self._snapshot = StartupRecoverySnapshot(
                mode=mode or self._snapshot.mode,
                status="running",
                started_at=now,
            )
            return self._snapshot

    def mark_skipped(self, reason: str, *, mode: str | None = None) -> StartupRecoverySnapshot:
        now = utc_now()
        with self._lock:
            started_at = self._snapshot.started_at or now
            duration_ms = max(0, int((now - started_at).total_seconds() * 1000))
            self._snapshot = StartupRecoverySnapshot(
                mode=mode or self._snapshot.mode,
                status="skipped",
                started_at=started_at,
                completed_at=now,
                duration_ms=duration_ms,
                skipped_reason=reason,
            )
            return self._snapshot

    def mark_finished(
        self,
        result: DocumentJobStartupRecoveryResult,
        *,
        mode: str | None = None,
    ) -> StartupRecoverySnapshot:
        now = utc_now()
        with self._lock:
            started_at = self._snapshot.started_at or now
            duration_ms = max(0, int((now - started_at).total_seconds() * 1000))
            if result.error_code:
                resolved_status: StartupRecoveryStatus = "failed"
            elif result.skipped_reason:
                resolved_status = "skipped"
            elif result.failed_jobs > 0:
                resolved_status = "degraded"
            else:
                resolved_status = "succeeded"
            self._snapshot = StartupRecoverySnapshot(
                mode=mode or self._snapshot.mode,
                status=resolved_status,
                started_at=started_at,
                completed_at=now,
                duration_ms=duration_ms,
                scanned_jobs=result.scanned_jobs,
                eligible_jobs=result.eligible_jobs,
                queued_jobs=result.queued_jobs,
                ignored_callback_messages=result.ignored_callback_messages,
                failed_jobs=result.failed_jobs,
                skipped_reason=result.skipped_reason,
                error_code=result.error_code,
            )
            return self._snapshot

    def mark_failed(self, error_code: str, *, mode: str | None = None) -> StartupRecoverySnapshot:
        now = utc_now()
        with self._lock:
            started_at = self._snapshot.started_at or now
            duration_ms = max(0, int((now - started_at).total_seconds() * 1000))
            self._snapshot = StartupRecoverySnapshot(
                mode=mode or self._snapshot.mode,
                status="failed",
                started_at=started_at,
                completed_at=now,
                duration_ms=duration_ms,
                error_code=error_code,
            )
            return self._snapshot

    def snapshot(self) -> StartupRecoverySnapshot:
        with self._lock:
            return self._snapshot


class DocumentJobRecoveryService:
    """收口 document_jobs 任务可靠性和 callback replay 的边界服务。"""

    def __init__(
        self,
        settings: Settings,
        job_repository: DocumentJobRepositoryProtocol,
        event_repository: DocumentJobEventRepositoryProtocol,
        callback_message_store: DocumentJobCallbackMessageStoreProtocol,
        task_queue: DocumentJobTaskQueueProtocol | None,
        *,
        startup_recovery_tracker: StartupRecoveryStateTracker | None = None,
        coordination_lock_repository: FileRetentionCleanupLockRepositoryProtocol | None = None,
        event_failure_tracker: JobEventFailureTracker | None = None,
    ) -> None:
        self.settings = settings
        self.job_repository = job_repository
        self.event_repository = event_repository
        self.callback_message_store = callback_message_store
        self.task_queue = task_queue
        self.startup_recovery_tracker = startup_recovery_tracker or StartupRecoveryStateTracker(
            mode=settings.startup_recovery_mode
        )
        self.coordination_lock_repository = coordination_lock_repository
        self.event_failure_tracker = event_failure_tracker or JobEventFailureTracker()
        self.logger = logging.getLogger("business")

    def build_callback_observation(self, job_id: str | None = None) -> DocumentJobCallbackObservation:
        """汇总 callback message 状态和 replayable 年龄，不读取 payload 正文。"""

        now = utc_now()
        status_counts = self.callback_message_store.count_callback_messages_by_status(job_id)
        normalized_counts = {status: int(status_counts.get(status, 0)) for status in CALLBACK_MESSAGE_STATUSES}
        replayable_messages = self.callback_message_store.list_replayable_callback_messages(job_id)
        oldest_age_seconds = 0
        if replayable_messages:
            oldest = min((message.updated_at or message.created_at) for message in replayable_messages)
            oldest_age_seconds = max(0, int((now - oldest).total_seconds()))
        recent_problem_messages = self._build_recent_problem_messages(job_id)
        return DocumentJobCallbackObservation(
            job_id=job_id,
            status_counts=normalized_counts,
            replayable_count=len(replayable_messages),
            oldest_replayable_age_seconds=oldest_age_seconds,
            recent_problem_messages=recent_problem_messages,
        )

    def preview_replay(self, job_id: str) -> DocumentJobReplayPreview:
        """只读判断某个 document_job 是否可执行 replay recovery。"""

        job = self.job_repository.get_document_job(job_id)
        callback_observation = self.build_callback_observation(job_id)
        stale_job_detected = self._is_stale_active_job(job) if job is not None else False
        missing_gates: list[str] = []
        warnings: list[str] = []
        if job is None:
            missing_gates.append("target_not_found")
        elif job.is_deleting_or_deleted:
            missing_gates.append("target_deleted")
        elif job.archived_at is not None:
            missing_gates.append("target_archived")
        elif job.status in TERMINAL_DOCUMENT_JOB_STATUSES:
            if callback_observation.replayable_count == 0:
                missing_gates.append("status_terminal_no_replayable_callback")
            else:
                warnings.append("terminal_callback_messages_will_be_ignored")
        elif job.status in ACTIVE_DOCUMENT_JOB_STATUSES:
            if callback_observation.replayable_count == 0 and not self._active_job_needs_enqueue_replay(job, stale_job_detected):
                missing_gates.append("no_replayable_work")
            if self.task_queue is None:
                missing_gates.append("document_jobs_worker_backend_disabled")
        else:
            missing_gates.append("status_not_replayable")
        if job is not None and job.status in ACTIVE_DOCUMENT_JOB_STATUSES and self.settings.document_jobs_worker_backend == "eager":
            warnings.append("manual_replay_enqueue_only_with_eager_backend")
        return DocumentJobReplayPreview(
            job=job,
            eligible=job is not None and not missing_gates,
            missing_gates=_unique_preserve_order(missing_gates),
            warnings=_unique_preserve_order(warnings),
            callback_observation=callback_observation,
            stale_job_detected=stale_job_detected,
            worker_backend=self.settings.document_jobs_worker_backend,
            automatic_execution_enabled=self.settings.document_jobs_worker_backend in {"celery", "eager"},
        )

    def execute_replay(
        self,
        job_id: str,
        *,
        trace_id: str | None,
        run_inline: bool = False,
    ) -> DocumentJobReplayExecutionResult:
        """执行 recovery replay：终态只清理 callback；非终态只投递 Worker。"""

        preview = self.preview_replay(job_id)
        if not preview.eligible or preview.job is None:
            raise ApplicationError(
                "conflict",
                f"document_job replay 不满足执行条件: {', '.join(preview.missing_gates) or 'unknown'}",
            )
        job = preview.job
        replayable_messages = self.callback_message_store.list_replayable_callback_messages(job.id)
        ignored_count = 0
        recovery_events_written = 0
        queued_task_id: str | None = None
        if job.status in TERMINAL_DOCUMENT_JOB_STATUSES:
            for message in replayable_messages:
                now = utc_now()
                ignored = self.callback_message_store.mark_callback_message_ignored(
                    message.id,
                    error_code="job_terminal_recovery_cleanup",
                    error_message=f"Recovery cleanup 忽略终态任务 callback: status={job.status}",
                    updated_at=now,
                    allowed_statuses={"pending", "running"},
                    require_expired_lease_if_running=True,
                    now=now,
                )
                if ignored is None:
                    continue
                event_written = self._record_event(
                    job,
                    event_type="recovery_callback_ignored",
                    level="warning",
                    message="Recovery replay 已忽略终态任务的 callback message。",
                    payload={
                        "message_id": ignored.id,
                        "callback_status": ignored.status,
                        "error_code": ignored.error_code,
                        "worker_backend": self.settings.document_jobs_worker_backend,
                    },
                    trace_id=trace_id,
                )
                ignored_count += 1
                if event_written:
                    recovery_events_written += 1
        else:
            if self.task_queue is None:
                raise ApplicationError("service_unavailable", "document_jobs worker 未启用。")
            queued_task_id = self.task_queue.enqueue(job.id, trace_id=trace_id, run_inline=run_inline)
            if self._record_event(
                job,
                event_type="recovery_replay_queued",
                level="warning" if preview.stale_job_detected else "info",
                message="Recovery replay 已投递 document_jobs Worker。",
                payload={
                    "queued_task_id": queued_task_id,
                    "worker_backend": self.settings.document_jobs_worker_backend,
                    "run_inline": run_inline,
                    "replayable_callback_messages": len(replayable_messages),
                    "stale_job_detected": preview.stale_job_detected,
                    "callback_status_counts": preview.callback_observation.status_counts,
                },
                trace_id=trace_id,
            ):
                recovery_events_written += 1
        return DocumentJobReplayExecutionResult(
            preview=preview,
            executed=True,
            queued_task_id=queued_task_id,
            replayable_callback_messages=len(replayable_messages),
            ignored_callback_messages=ignored_count,
            recovery_events_written=recovery_events_written,
        )

    def _recovery_lock_owner(self, mode: str) -> str:
        """生成当前进程的启动恢复集群租约持有者标识。"""

        return f"recovery:{mode}:{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"[:128]

    def _load_startup_recovery_candidates(self, *, polling_only: bool) -> list[DocumentJobRecord]:
        """以索引窄查询加载待恢复候选任务，避免全表扫描同时保留终态残留 callback 清理能力。"""

        narrow_loader = getattr(self.job_repository, "list_active_or_unsettled_document_jobs", None)
        base_jobs = narrow_loader() if callable(narrow_loader) else self.job_repository.list_document_jobs()
        if polling_only:
            return sorted(
                (
                    job
                    for job in base_jobs
                    if not job.is_deleting_or_deleted and is_mineru_polling_job(self.settings, job)
                ),
                key=lambda item: (item.created_at, item.id),
            )

        candidates_by_id: dict[str, DocumentJobRecord] = {job.id: job for job in base_jobs}
        # 终态任务不在活跃查询范围内，但可能残留 pending/running callback 需清理为 ignored。
        for message in self.callback_message_store.list_replayable_callback_messages():
            if message.job_id in candidates_by_id:
                continue
            extra_job = self.job_repository.get_document_job(message.job_id)
            if extra_job is not None:
                candidates_by_id[extra_job.id] = extra_job
        return sorted(
            (job for job in candidates_by_id.values() if not job.is_deleting_or_deleted),
            key=lambda item: (item.created_at, item.id),
        )

    def run_startup_recovery(
        self,
        *,
        trace_id: str | None = "startup",
        polling_only: bool = False,
        mode: str | None = None,
        stop_event: Event | None = None,
    ) -> DocumentJobStartupRecoveryResult:
        """进程启动后执行可观测、集群互斥且支持停机协作取消的 recovery replay。"""

        resolved_mode = mode or ("worker_polling" if polling_only else self.settings.startup_recovery_mode)
        if resolved_mode == "disabled":
            self.startup_recovery_tracker.mark_skipped("startup_recovery_disabled", mode="disabled")
            self.logger.info(
                "[trace_id=%s document_jobs_recovery=startup mode=disabled status=skipped reason=startup_recovery_disabled]",
                trace_id,
            )
            return DocumentJobStartupRecoveryResult(
                scanned_jobs=0,
                eligible_jobs=0,
                queued_jobs=0,
                ignored_callback_messages=0,
                failed_jobs=0,
                skipped_reason="startup_recovery_disabled",
            )

        if stop_event is not None and stop_event.is_set():
            result = DocumentJobStartupRecoveryResult(
                scanned_jobs=0,
                eligible_jobs=0,
                queued_jobs=0,
                ignored_callback_messages=0,
                failed_jobs=0,
                skipped_reason="startup_recovery_aborted_on_shutdown",
            )
            self.startup_recovery_tracker.mark_finished(result, mode=resolved_mode)
            self.logger.info(
                "[trace_id=%s document_jobs_recovery=startup mode=%s status=skipped reason=startup_recovery_aborted_on_shutdown]",
                trace_id,
                resolved_mode,
            )
            return result

        self.startup_recovery_tracker.mark_running(mode=resolved_mode)
        if self.task_queue is None:
            result = DocumentJobStartupRecoveryResult(
                scanned_jobs=0,
                eligible_jobs=0,
                queued_jobs=0,
                ignored_callback_messages=0,
                failed_jobs=0,
                skipped_reason="document_jobs_worker_backend_disabled",
            )
            self.startup_recovery_tracker.mark_finished(result, mode=resolved_mode)
            self.logger.warning(
                "[trace_id=%s document_jobs_recovery=startup status=skipped reason=worker_backend_disabled]",
                trace_id,
            )
            return result

        held_lock: FileRetentionCleanupLockRecord | None = None
        lock_name = STARTUP_RECOVERY_POLLING_LOCK_NAME if polling_only else STARTUP_RECOVERY_FULL_LOCK_NAME
        lock_owner = self._recovery_lock_owner(resolved_mode)

        def _release_held_lock(*, succeeded: bool) -> None:
            nonlocal held_lock
            if held_lock is None or self.coordination_lock_repository is None:
                return
            lock_to_release = held_lock
            held_lock = None
            now = utc_now()
            metadata_patch = {"last_succeeded_at": now.isoformat()} if succeeded else None
            try:
                self.coordination_lock_repository.release_lock(
                    lock_name,
                    owner_id=lock_owner,
                    fencing_token=lock_to_release.fencing_token,
                    now=now,
                    metadata_patch=metadata_patch,
                    allow_expired=True,
                )
            except Exception as release_exc:
                self.logger.warning(
                    "[trace_id=%s document_jobs_recovery=startup lock_name=%s status=lock_release_failed error_type=%s] "
                    "释放启动恢复集群租约失败，将等待 TTL 自动过期。",
                    trace_id,
                    lock_name,
                    type(release_exc).__name__,
                )

        try:
            if self.coordination_lock_repository is not None:
                suppress_locks = (STARTUP_RECOVERY_FULL_LOCK_NAME,) if polling_only else ()
                attempt = self.coordination_lock_repository.try_acquire_lock(
                    lock_name,
                    owner_id=lock_owner,
                    ttl_seconds=self.settings.startup_recovery_lock_ttl_seconds,
                    now=utc_now(),
                    cooldown_seconds=self.settings.startup_recovery_cooldown_seconds,
                    suppress_if_active_or_recent_lock_names=suppress_locks,
                    metadata={"mode": resolved_mode, "trace_id": str(trace_id or "")},
                )
                if not attempt.acquired or attempt.record is None:
                    skipped_reason = (
                        "startup_recovery_recently_completed"
                        if attempt.reason == "recently_completed"
                        else "startup_recovery_lock_held"
                    )
                    result = DocumentJobStartupRecoveryResult(
                        scanned_jobs=0,
                        eligible_jobs=0,
                        queued_jobs=0,
                        ignored_callback_messages=0,
                        failed_jobs=0,
                        skipped_reason=skipped_reason,
                    )
                    self.startup_recovery_tracker.mark_finished(result, mode=resolved_mode)
                    self.logger.info(
                        "[trace_id=%s document_jobs_recovery=startup mode=%s lock_name=%s status=skipped reason=%s]",
                        trace_id,
                        resolved_mode,
                        lock_name,
                        skipped_reason,
                    )
                    return result
                held_lock = attempt.record

            if stop_event is not None and stop_event.is_set():
                result = DocumentJobStartupRecoveryResult(
                    scanned_jobs=0,
                    eligible_jobs=0,
                    queued_jobs=0,
                    ignored_callback_messages=0,
                    failed_jobs=0,
                    skipped_reason="startup_recovery_aborted_on_shutdown",
                )
                _release_held_lock(succeeded=False)
                self.startup_recovery_tracker.mark_finished(result, mode=resolved_mode)
                self.logger.info(
                    "[trace_id=%s document_jobs_recovery=startup mode=%s status=skipped reason=startup_recovery_aborted_on_shutdown]",
                    trace_id,
                    resolved_mode,
                )
                return result

            jobs = self._load_startup_recovery_candidates(polling_only=polling_only)
            scanned_jobs = 0
            eligible_jobs = 0
            queued_jobs = 0
            ignored_callback_messages = 0
            failed_jobs = 0
            run_inline = self.settings.document_jobs_worker_backend == "eager"
            for job in jobs:
                if stop_event is not None and stop_event.is_set():
                    result = DocumentJobStartupRecoveryResult(
                        scanned_jobs=scanned_jobs,
                        eligible_jobs=eligible_jobs,
                        queued_jobs=queued_jobs,
                        ignored_callback_messages=ignored_callback_messages,
                        failed_jobs=failed_jobs,
                        skipped_reason="startup_recovery_aborted_on_shutdown",
                    )
                    _release_held_lock(succeeded=False)
                    self.startup_recovery_tracker.mark_finished(result, mode=resolved_mode)
                    self.logger.info(
                        "[trace_id=%s document_jobs_recovery=startup mode=%s status=skipped reason=startup_recovery_aborted_on_shutdown scanned_jobs=%s queued_jobs=%s]",
                        trace_id,
                        resolved_mode,
                        scanned_jobs,
                        queued_jobs,
                    )
                    return result
                scanned_jobs += 1
                try:
                    preview = self.preview_replay(job.id)
                    if not preview.eligible:
                        continue
                    if stop_event is not None and stop_event.is_set():
                        result = DocumentJobStartupRecoveryResult(
                            scanned_jobs=scanned_jobs,
                            eligible_jobs=eligible_jobs,
                            queued_jobs=queued_jobs,
                            ignored_callback_messages=ignored_callback_messages,
                            failed_jobs=failed_jobs,
                            skipped_reason="startup_recovery_aborted_on_shutdown",
                        )
                        _release_held_lock(succeeded=False)
                        self.startup_recovery_tracker.mark_finished(result, mode=resolved_mode)
                        self.logger.info(
                            "[trace_id=%s document_jobs_recovery=startup mode=%s status=skipped reason=startup_recovery_aborted_on_shutdown scanned_jobs=%s queued_jobs=%s]",
                            trace_id,
                            resolved_mode,
                            scanned_jobs,
                            queued_jobs,
                        )
                        return result
                    eligible_jobs += 1
                    replay = self.execute_replay(job.id, trace_id=trace_id, run_inline=run_inline)
                    if replay.queued_task_id is not None or (
                        replay.preview.job and replay.preview.job.status not in TERMINAL_DOCUMENT_JOB_STATUSES
                    ):
                        queued_jobs += 1
                    ignored_callback_messages += replay.ignored_callback_messages
                except Exception:
                    failed_jobs += 1
                    self.logger.exception(
                        "[trace_id=%s document_jobs_recovery=startup job_id=%s status=failed]",
                        trace_id,
                        job.id,
                    )
            result = DocumentJobStartupRecoveryResult(
                scanned_jobs=scanned_jobs,
                eligible_jobs=eligible_jobs,
                queued_jobs=queued_jobs,
                ignored_callback_messages=ignored_callback_messages,
                failed_jobs=failed_jobs,
            )
            _release_held_lock(succeeded=(failed_jobs == 0))
            snapshot = self.startup_recovery_tracker.mark_finished(result, mode=resolved_mode)
            self.logger.info(
                "[trace_id=%s document_jobs_recovery=startup mode=%s status=%s scanned_jobs=%s eligible_jobs=%s queued_jobs=%s ignored_callbacks=%s failed_jobs=%s duration_ms=%s]",
                trace_id,
                snapshot.mode,
                snapshot.status,
                snapshot.scanned_jobs,
                snapshot.eligible_jobs,
                snapshot.queued_jobs,
                snapshot.ignored_callback_messages,
                snapshot.failed_jobs,
                snapshot.duration_ms,
            )
            return result
        except Exception as exc:
            error_code = type(exc).__name__
            _release_held_lock(succeeded=False)
            self.startup_recovery_tracker.mark_failed(error_code, mode=resolved_mode)
            self.logger.exception(
                "[trace_id=%s document_jobs_recovery=startup mode=%s status=failed error_code=%s]",
                trace_id,
                resolved_mode,
                error_code,
            )
            return DocumentJobStartupRecoveryResult(
                scanned_jobs=0,
                eligible_jobs=0,
                queued_jobs=0,
                ignored_callback_messages=0,
                failed_jobs=1,
                error_code=error_code,
            )
        finally:
            _release_held_lock(succeeded=False)

    def _build_recent_problem_messages(self, job_id: str | None) -> list[DocumentJobCallbackProblemSummary]:
        messages = self.callback_message_store.list_callback_messages(
            job_id,
            statuses={"failed", "ignored"},
        )
        messages.sort(key=lambda message: (message.updated_at, message.id), reverse=True)
        return [
            DocumentJobCallbackProblemSummary(
                message_id=message.id,
                status=message.status,
                error_code=message.error_code,
                error_message=message.error_message,
                attempts=message.attempts,
                updated_at=message.updated_at,
            )
            for message in messages[:RECENT_PROBLEM_MESSAGE_LIMIT]
        ]

    def _active_job_needs_enqueue_replay(self, job: DocumentJobRecord, stale_job_detected: bool) -> bool:
        return is_mineru_polling_job(self.settings, job) or job.status in {"pending", "queued"} or stale_job_detected

    def _is_stale_active_job(self, job: DocumentJobRecord | None) -> bool:
        if job is None or job.archived_at is not None or job.status not in ACTIVE_DOCUMENT_JOB_STATUSES:
            return False
        now = to_utc(utc_now())
        if job.stage_lease is not None:
            # 活跃未过期阶段租约说明另有 Worker 正在执行，不误判 stale；已过期租约立即可恢复接管。
            return to_utc(job.stage_lease.expires_at) <= now
        age_seconds = max(0, int((now - to_utc(job.updated_at)).total_seconds()))
        return age_seconds >= DOCUMENT_JOB_RECOVERY_STALE_SECONDS

    def _record_event(
        self,
        job: DocumentJobRecord,
        *,
        event_type: DocumentJobEventType,
        level: DocumentJobEventLevel,
        message: str,
        payload: dict[str, Any],
        trace_id: str | None,
    ) -> bool:
        event = DocumentJobEventRecord(
            id=f"evt_{uuid4().hex[:12]}",
            tenant_id=job.tenant_id,
            company_id=job.company_id,
            job_id=job.id,
            created_by=job.created_by,
            stage=job.stage,
            level=level,
            event_type=event_type,
            message=message,
            payload=payload,
            trace_id=trace_id,
        )
        try:
            self.event_repository.append_document_job_event(job.id, event)
        except Exception as exc:
            record_job_event_write_failure(
                self.event_failure_tracker,
                exc,
                job_id=job.id,
                stage=job.stage,
                event_type=event_type,
                trace_id=trace_id,
            )
            return False
        return True


def _unique_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for value in values:
        if value not in seen:
            unique.append(value)
            seen.add(value)
    return unique
