from __future__ import annotations

# app/domains/document_jobs/stage_lease.py: 主任务阶段执行租约纯状态机与受控心跳管理器。

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import socket
import tempfile
from threading import Event, Lock, Thread
import time
from typing import Any
from uuid import uuid4

from app.core.coordination.distributed_lease import (
    compute_lease_safety_margin,
    is_non_recoverable_lease_error,
)
from app.domains.document_jobs.models import (
    DocumentJobRecord,
    DocumentJobStageLease,
    DocumentJobStageLeaseSubphase,
)
from app.domains.resources.models import utc_now

WORKER_SHUTDOWN_FLAG_ENV = "MD2WORD_WORKER_SHUTDOWN_FLAG_PATH"
_WORKER_SHUTDOWN_EVENT = Event()


def prepare_worker_shutdown_flag() -> Path:
    """在 Celery MainProcess fork 前预设跨进程停机标记路径，供 prefork 子进程共享感知。"""

    flag_dir = Path(tempfile.gettempdir())
    try:
        flag_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        flag_dir = Path("/tmp")
    flag_path = flag_dir / f"md2word-worker-shutdown-{os.getpid()}-{uuid4().hex[:8]}.flag"
    try:
        flag_path.unlink(missing_ok=True)
    except OSError:
        pass
    os.environ[WORKER_SHUTDOWN_FLAG_ENV] = str(flag_path)
    _WORKER_SHUTDOWN_EVENT.clear()
    return flag_path


def request_worker_shutdown() -> None:
    """置位进程内停机事件并经 POSIX 底层 syscall 原子落盘标记文件，适配 signal handler 上下文。"""

    _WORKER_SHUTDOWN_EVENT.set()
    flag_path = os.environ.get(WORKER_SHUTDOWN_FLAG_ENV, "").strip()
    if not flag_path:
        return
    fd: int | None = None
    try:
        # 避免在信号处理器上下文中触发 Python BufferedWriter/logging 重入。
        fd = os.open(flag_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, b"shutting_down\n")
    except OSError:
        pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def cleanup_worker_shutdown_flag() -> None:
    """在 Worker 退出收尾阶段清理停机标记文件与环境变量。"""

    flag_path = os.environ.pop(WORKER_SHUTDOWN_FLAG_ENV, "").strip()
    if flag_path:
        try:
            Path(flag_path).unlink(missing_ok=True)
        except OSError:
            pass
    _WORKER_SHUTDOWN_EVENT.clear()


def is_worker_shutting_down() -> bool:
    """检查当前 Worker 是否已进入优雅停机（同时感知内存事件与跨进程标记文件）。"""

    if _WORKER_SHUTDOWN_EVENT.is_set():
        return True
    flag_path = os.environ.get(WORKER_SHUTDOWN_FLAG_ENV, "").strip()
    if not flag_path:
        return False
    return os.path.exists(flag_path)


def reset_worker_shutdown_for_tests() -> None:
    """仅供单测复位跨进程停机状态，避免用例间污染。"""

    cleanup_worker_shutdown_flag()


def to_utc(value: datetime) -> datetime:
    """统一转换为 UTC aware datetime，防止 naive/aware 比较触发 TypeError。"""

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def has_active_stage_lease(job: DocumentJobRecord, *, now: datetime | None = None) -> bool:
    """判断任务当前是否持有未过期阶段执行租约。"""

    if job.stage_lease is None:
        return False
    return to_utc(job.stage_lease.expires_at) > to_utc(now or utc_now())


def build_stage_lease_owner(subphase: DocumentJobStageLeaseSubphase) -> str:
    """生成当前执行实例的阶段租约持有者标识。"""

    return f"stage:{subphase}:{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"[:128]


@dataclass(frozen=True, slots=True)
class StageLeaseClaimResult:
    """阶段执行租约抢占结果。"""

    acquired: bool
    job: DocumentJobRecord
    lease: DocumentJobStageLease | None = None
    active_holder_expires_at: datetime | None = None


def claim_stage_lease(
    job: DocumentJobRecord,
    *,
    expected_generation: int,
    allowed_stages: set[str],
    subphase: DocumentJobStageLeaseSubphase,
    lease_owner: str,
    lease_token: str | None = None,
    ttl_seconds: int,
    now: datetime | None = None,
) -> StageLeaseClaimResult:
    """在持久化单任务序列化锁内判定并抢占阶段租约；不修改 job.updated_at。"""

    checked_now = to_utc(now or utc_now())
    if (
        job.status != "running"
        or job.stage not in allowed_stages
        or job.retry_count != expected_generation
        or job.is_deleting_or_deleted
        or job.archived_at is not None
        or (job.timeout_at is not None and to_utc(job.timeout_at) <= checked_now)
    ):
        return StageLeaseClaimResult(acquired=False, job=job)

    if job.stage_lease is not None and to_utc(job.stage_lease.expires_at) > checked_now:
        # 活跃未过期租约一律拒绝重复抢占（包括同进程并发重入）。
        return StageLeaseClaimResult(
            acquired=False,
            job=job,
            active_holder_expires_at=job.stage_lease.expires_at,
        )

    next_fencing = max(
        job.stage_lease_sequence,
        job.stage_lease.fencing_token if job.stage_lease is not None else 0,
    ) + 1
    resolved_token = lease_token if lease_token is not None else f"stl_{uuid4().hex}"
    new_lease = DocumentJobStageLease(
        generation=expected_generation,
        stage=job.stage,
        subphase=subphase,
        lease_owner=lease_owner,
        lease_token=resolved_token,
        fencing_token=next_fencing,
        acquired_at=checked_now,
        heartbeat_at=checked_now,
        expires_at=checked_now + timedelta(seconds=max(1, int(ttl_seconds))),
    )
    updated = DocumentJobRecord.model_validate(
        job.model_copy(
            update={
                "stage_lease": new_lease,
                "stage_lease_sequence": next_fencing,
            }
        ).model_dump(mode="python")
    )
    return StageLeaseClaimResult(acquired=True, job=updated, lease=new_lease)


def renew_stage_lease(
    job: DocumentJobRecord,
    *,
    expected_generation: int,
    allowed_stages: set[str],
    subphase: DocumentJobStageLeaseSubphase,
    lease_owner: str,
    lease_token: str,
    ttl_seconds: int,
    now: datetime | None = None,
) -> DocumentJobRecord | None:
    """校验当前持有者身份与阶段集合后续期阶段租约；失配返回 None，不修改 job.updated_at。"""

    checked_now = to_utc(now or utc_now())
    lease = job.stage_lease
    if (
        job.status != "running"
        or job.stage not in allowed_stages
        or job.retry_count != expected_generation
        or job.is_deleting_or_deleted
        or job.archived_at is not None
        or (job.timeout_at is not None and to_utc(job.timeout_at) <= checked_now)
        or lease is None
        or lease.generation != expected_generation
        or lease.subphase != subphase
        or lease.lease_owner != lease_owner
        or lease.lease_token != lease_token
    ):
        return None

    refreshed = lease.model_copy(
        update={
            "stage": job.stage,
            "heartbeat_at": checked_now,
            "expires_at": checked_now + timedelta(seconds=max(1, int(ttl_seconds))),
        }
    )
    return DocumentJobRecord.model_validate(
        job.model_copy(update={"stage_lease": refreshed}).model_dump(mode="python")
    )


def release_stage_lease(
    job: DocumentJobRecord,
    *,
    lease_owner: str,
    lease_token: str,
) -> DocumentJobRecord | None:
    """校验持有者与 token 匹配后清空阶段租约（即便已过期但未被他人接管也允许安全清理）。"""

    lease = job.stage_lease
    if lease is None or lease.lease_owner != lease_owner or lease.lease_token != lease_token:
        return None
    return DocumentJobRecord.model_validate(
        job.model_copy(update={"stage_lease": None}).model_dump(mode="python")
    )


def merge_stage_lease_payload(
    raw_payload: dict[str, Any],
    updated: DocumentJobRecord,
) -> dict[str, Any]:
    """仅原地更新原始 payload 中的 stage_lease 与 stage_lease_sequence，完整保留私有账本与历史字段。"""

    return {
        **raw_payload,
        "stage_lease": (
            updated.stage_lease.model_dump(mode="json")
            if updated.stage_lease is not None
            else None
        ),
        "stage_lease_sequence": updated.stage_lease_sequence,
    }


def _is_non_recoverable_heartbeat_error(exc: BaseException) -> bool:
    """识别连接池关闭或测试临时目录销毁等不可恢复关闭错误，避免心跳线程无意义空转。"""

    return is_non_recoverable_lease_error(exc)


class StageLeaseGuard:
    """受控阶段租约与后台心跳上下文管理器；维护单调时钟本地过期红线，退出必停线程并释放未自动清空的租约。"""

    def __init__(
        self,
        job_repository: Any,
        job: DocumentJobRecord,
        *,
        allowed_stages: set[str],
        subphase: DocumentJobStageLeaseSubphase,
        ttl_seconds: int,
        renew_interval_seconds: int,
        lease_owner: str | None = None,
        trace_id: str | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._job_repository = job_repository
        self._initial_job = job
        self._allowed_stages = set(allowed_stages)
        self._subphase = subphase
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._renew_interval_seconds = max(0, int(renew_interval_seconds))
        self._lease_owner = lease_owner or build_stage_lease_owner(subphase)
        self._trace_id = trace_id
        self._monotonic = monotonic_fn
        self._safety_margin_seconds = compute_lease_safety_margin(self._ttl_seconds)
        # _state_lock 仅保护本地时钟与失败计数，_renew_lock 串行 DB 续租，避免慢 DB 阻塞 should_abort()。
        self._state_lock = Lock()
        self._renew_lock = Lock()
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._released = False
        self._last_renewed_mono: float | None = None
        self._local_lease_deadline_mono: float | None = None
        self._consecutive_renew_failures = 0

        self.acquired = False
        self.job: DocumentJobRecord = job
        self.lease: DocumentJobStageLease | None = None
        self.active_holder_expires_at: datetime | None = None
        self.lease_lost = Event()

    @property
    def lease_owner(self) -> str:
        return self._lease_owner

    @property
    def lease_token(self) -> str | None:
        return self.lease.lease_token if self.lease is not None else None

    @property
    def consecutive_renew_failures(self) -> int:
        with self._state_lock:
            return self._consecutive_renew_failures

    def _is_locally_expired(self) -> bool:
        """按单调时钟检查本地租约是否已越过安全截止线。"""

        with self._state_lock:
            deadline = self._local_lease_deadline_mono
        if deadline is None:
            return False
        return self._monotonic() >= deadline

    def mark_released(self) -> None:
        """标记租约已由状态推进或结果选定 CAS 原子清空，退出时不再重复释放。"""

        self._released = True
        self._stop_event.set()

    def should_abort(self) -> bool:
        """判断当前阶段执行是否应协作中止（本地超期/租约失守或 Worker 进入优雅停机）。"""

        if self.acquired and not self._released and self._is_locally_expired():
            self.lease_lost.set()
        return self.lease_lost.is_set() or is_worker_shutting_down()

    def _attempt_renew(self, *, fail_closed_on_error: bool) -> bool:
        """执行一次带单调时钟边界判定的续租；不可恢复错误、越线或 fail-closed 异常立即置位 lease_lost。"""

        token = self.lease_token
        if token is None or not self.acquired or self._released or self.should_abort():
            return False
        system_logger = logging.getLogger("system")
        with self._renew_lock:
            if self._released or self.should_abort():
                return False
            renew_started_mono = self._monotonic()
            try:
                renewed = self._job_repository.renew_document_job_stage_lease(
                    self._initial_job.id,
                    expected_generation=self._initial_job.retry_count,
                    allowed_stages=self._allowed_stages,
                    subphase=self._subphase,
                    lease_owner=self._lease_owner,
                    lease_token=token,
                    ttl_seconds=self._ttl_seconds,
                )
            except Exception as exc:
                with self._state_lock:
                    self._consecutive_renew_failures += 1
                    failures = self._consecutive_renew_failures
                    deadline = self._local_lease_deadline_mono
                now_mono = self._monotonic()
                remaining = max(0.0, (deadline - now_mono) if deadline is not None else 0.0)
                non_recoverable = _is_non_recoverable_heartbeat_error(exc)
                locally_expired = deadline is not None and now_mono >= deadline
                system_logger.warning(
                    "[trace_id=%s job_id=%s subphase=%s error_type=%s consecutive_failures=%s remaining_seconds=%.1f] "
                    "阶段租约心跳续租异常。",
                    self._trace_id,
                    self._initial_job.id,
                    self._subphase,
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

    def ensure_lease_active(self, *, force_renew: bool = False) -> bool:
        """在关键外部副作用前确认租约仍归属当前 Worker；force_renew=True 对 DB 异常采取 fail-closed。"""

        if not self.acquired or self._released or self.should_abort():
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
        return self._attempt_renew(fail_closed_on_error=force_renew) and not self.should_abort()

    def __enter__(self) -> "StageLeaseGuard":
        claim_started_mono = self._monotonic()
        result = self._job_repository.claim_document_job_stage_lease(
            self._initial_job.id,
            expected_generation=self._initial_job.retry_count,
            allowed_stages=self._allowed_stages,
            subphase=self._subphase,
            lease_owner=self._lease_owner,
            ttl_seconds=self._ttl_seconds,
        )
        self.acquired = result.acquired
        self.job = result.job
        self.lease = result.lease
        self.active_holder_expires_at = result.active_holder_expires_at
        if self.acquired and self.lease is not None:
            with self._state_lock:
                self._last_renewed_mono = claim_started_mono
                self._local_lease_deadline_mono = (
                    claim_started_mono + float(self._ttl_seconds) - self._safety_margin_seconds
                )
                self._consecutive_renew_failures = 0
            if self._renew_interval_seconds > 0:
                self._thread = Thread(
                    target=self._heartbeat_loop,
                    name=f"md2word-stage-lease-{self._initial_job.id[:8]}",
                    daemon=True,
                )
                self._thread.start()
        return self

    def _heartbeat_loop(self) -> None:
        if self.lease_token is None:
            return
        while not self._stop_event.wait(self._renew_interval_seconds):
            if self._released or self.should_abort():
                return
            if not self._attempt_renew(fail_closed_on_error=False):
                return

    def close(self) -> None:
        """幂等停止后台心跳线程并释放尚未原子清空的阶段租约，供提前退出锁边界调用。"""

        self._stop_event.set()
        if self._thread is not None:
            if self._thread.is_alive():
                self._thread.join(timeout=2.0)
            self._thread = None
        if self.acquired and not self._released and self.lease_token is not None:
            try:
                self._job_repository.release_document_job_stage_lease(
                    self._initial_job.id,
                    lease_owner=self._lease_owner,
                    lease_token=self.lease_token,
                )
            except Exception as release_exc:
                logging.getLogger("system").warning(
                    "[trace_id=%s job_id=%s subphase=%s error_type=%s] 阶段租约释放失败（等待 TTL 自动过期）。",
                    self._trace_id,
                    self._initial_job.id,
                    self._subphase,
                    type(release_exc).__name__,
                )
            finally:
                self._released = True

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
