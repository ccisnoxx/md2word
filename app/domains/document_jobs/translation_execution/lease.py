"""翻译批次执行租约心跳与单调时钟本地失守守卫。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from threading import Event, Lock, Thread
import time
from typing import Any, Literal

from app.core.coordination.distributed_lease import (
    compute_lease_safety_margin,
    is_non_recoverable_lease_error,
)
from app.domains.document_jobs.models import DocumentJobTranslationBatchRecord
from app.domains.document_jobs.stage_lease import is_worker_shutting_down
from app.domains.resources.models import utc_now


class TranslationBatchLeaseGuard:
    """为已领取的翻译批次提供后台心跳、分片间同步续租与本地单调时钟失守判定。"""

    def __init__(
        self,
        translation_batch_repository: Any,
        batch: DocumentJobTranslationBatchRecord,
        *,
        ttl_seconds: int,
        renew_interval_seconds: int,
        trace_id: str | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        now_fn: Callable[[], datetime] = utc_now,
    ) -> None:
        self._repository = translation_batch_repository
        self._batch = batch
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._renew_interval_seconds = max(0, int(renew_interval_seconds))
        self._trace_id = trace_id
        self._monotonic = monotonic_fn
        self._now = now_fn
        self._safety_margin_seconds = compute_lease_safety_margin(self._ttl_seconds)

        # _state_lock 仅保护本地时钟与失败计数，_renew_lock 串行持久化续租调用，避免阻塞 is_lost()。
        self._state_lock = Lock()
        self._renew_lock = Lock()
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._finished = False
        self._last_renewed_mono: float | None = None
        self._local_lease_deadline_mono: float | None = None
        self._consecutive_renew_failures = 0

        self.lease_lost = Event()

    @property
    def consecutive_renew_failures(self) -> int:
        with self._state_lock:
            return self._consecutive_renew_failures

    def _is_locally_expired(self) -> bool:
        with self._state_lock:
            deadline = self._local_lease_deadline_mono
        if deadline is None:
            return False
        return self._monotonic() >= deadline

    def is_lost(self) -> bool:
        """实时判定翻译批次租约是否已失守（含单调时钟本地过期检查）。"""

        if not self._finished and self._is_locally_expired():
            self.lease_lost.set()
        return self.lease_lost.is_set()

    def mark_finished(self) -> None:
        """在批次完成提交后停止后台续租线程。"""

        self._finished = True
        self._stop_event.set()

    def _call_repository_renew(self, *, now: datetime, lease_expires_at: datetime) -> Any:
        lease_owner = self._batch.lease_owner or ""
        renew_fn = getattr(self._repository, "renew_translation_batch_lease", None)
        if callable(renew_fn):
            return renew_fn(
                self._batch.id,
                expected_generation=self._batch.generation,
                expected_attempt_count=self._batch.attempt_count,
                expected_lease_owner=lease_owner,
                lease_expires_at=lease_expires_at,
                now=now,
            )
        # 兼容未实现 renew_translation_batch_lease 的精简单测测试桩。
        update_fn = getattr(self._repository, "update_translation_batch_if_current", None)
        if callable(update_fn):
            return update_fn(
                self._batch.id,
                allowed_statuses={"running"},
                expected_generation=self._batch.generation,
                expected_attempt_count=self._batch.attempt_count,
                expected_lease_owner=lease_owner,
                expected_job_id=self._batch.job_id,
                expected_job_status={"running"},
                expected_job_stages={"translating"},
                lease_expires_at=lease_expires_at,
                updated_at=now,
            )
        return self._batch

    def _attempt_renew(self, *, fail_closed_on_error: bool) -> bool:
        if self._finished or not self._batch.lease_owner or self.is_lost():
            return False
        system_logger = logging.getLogger("system")
        with self._renew_lock:
            if self._finished or self.is_lost():
                return False
            renew_started_mono = self._monotonic()
            checked_now = self._now()
            next_expires_at = checked_now + timedelta(seconds=self._ttl_seconds)
            try:
                renewed = self._call_repository_renew(now=checked_now, lease_expires_at=next_expires_at)
            except Exception as exc:
                with self._state_lock:
                    self._consecutive_renew_failures += 1
                    failures = self._consecutive_renew_failures
                    deadline = self._local_lease_deadline_mono
                now_mono = self._monotonic()
                remaining = max(0.0, (deadline - now_mono) if deadline is not None else 0.0)
                non_recoverable = is_non_recoverable_lease_error(exc)
                locally_expired = deadline is not None and now_mono >= deadline
                system_logger.warning(
                    "[trace_id=%s job_id=%s batch_id=%s generation=%s attempt_count=%s error_type=%s "
                    "consecutive_failures=%s remaining_seconds=%.1f] 翻译批次租约续租异常。",
                    self._trace_id,
                    self._batch.job_id,
                    self._batch.id,
                    self._batch.generation,
                    self._batch.attempt_count,
                    type(exc).__name__,
                    failures,
                    remaining,
                )
                if non_recoverable or locally_expired or fail_closed_on_error:
                    self.lease_lost.set()
                    return False
                return True
            if renewed is None:
                self.lease_lost.set()
                return False
            with self._state_lock:
                self._last_renewed_mono = renew_started_mono
                self._local_lease_deadline_mono = (
                    renew_started_mono + float(self._ttl_seconds) - self._safety_margin_seconds
                )
                self._consecutive_renew_failures = 0
            return True

    def ensure_active(self, *, force_renew: bool = False) -> bool:
        """在调用 Provider、分片推进或写结果 Artifact 前确认翻译批次租约仍有效。"""

        if self._finished or not self._batch.lease_owner or self.is_lost():
            return False
        with self._state_lock:
            failures = self._consecutive_renew_failures
            last_renewed = self._last_renewed_mono
            deadline = self._local_lease_deadline_mono
        now_mono = self._monotonic()
        sync_threshold = (
            float(self._renew_interval_seconds)
            if self._renew_interval_seconds > 0
            else max(1.0, float(self._ttl_seconds) / 3.0)
        )
        elapsed = (now_mono - last_renewed) if last_renewed is not None else 0.0
        remaining = (deadline - now_mono) if deadline is not None else float(self._ttl_seconds)
        need_renew = (
            force_renew
            or failures > 0
            or elapsed >= sync_threshold
            or remaining <= float(self._ttl_seconds) / 3.0
        )
        if not need_renew:
            return True
        return self._attempt_renew(fail_closed_on_error=force_renew) and not self.is_lost()

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(self._renew_interval_seconds):
            if self._finished or is_worker_shutting_down() or self.is_lost():
                return
            if not self._attempt_renew(fail_closed_on_error=False):
                return

    def __enter__(self) -> "TranslationBatchLeaseGuard":
        started_mono = self._monotonic()
        with self._state_lock:
            self._last_renewed_mono = started_mono
            self._local_lease_deadline_mono = (
                started_mono + float(self._ttl_seconds) - self._safety_margin_seconds
            )
            self._consecutive_renew_failures = 0
        if self._batch.lease_owner and self._renew_interval_seconds > 0:
            self._thread = Thread(
                target=self._heartbeat_loop,
                name=f"md2word-trans-lease-{self._batch.id[:8]}",
                daemon=True,
            )
            self._thread.start()
        return self

    def close(self) -> None:
        """幂等停止翻译批次后台续租线程（不直接清除持久化租约，由既有状态提交路径统一收口）。"""

        self._finished = True
        self._stop_event.set()
        if self._thread is not None:
            if self._thread.is_alive():
                self._thread.join(timeout=2.0)
            self._thread = None

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        self.close()
        return False
