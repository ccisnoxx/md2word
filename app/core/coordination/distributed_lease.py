# 文件：app/core/coordination/distributed_lease.py
# 用途：提供零领域反向依赖的分布式租约纯规则、仓储协议、公共单调时钟红线与受控续租守卫。

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Literal, Protocol

from pydantic import BaseModel, Field


DEFAULT_DISTRIBUTED_LEASE_LOCK_NAME = "file_retention_cleanup"
DistributedLeaseStatus = Literal["active", "released"]
DistributedLeaseEffectiveStatus = Literal["available", "active", "expired", "released"]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def compute_lease_safety_margin(ttl_seconds: int) -> float:
    """计算本地单调时钟提前判定失守的安全余量（秒）；短 TTL 单测不误杀。"""

    if ttl_seconds <= 2:
        return 0.0
    return min(5.0, max(1.0, float(ttl_seconds) * 0.1))


def is_non_recoverable_lease_error(exc: BaseException) -> bool:
    """识别连接池已关闭或本地临时目录已销毁等不可恢复错误，避免继续持有失效租约。"""

    if isinstance(exc, FileNotFoundError):
        return True
    if isinstance(exc, RuntimeError):
        text = str(exc).lower()
        return "连接池已关闭" in text or "closed" in text
    return False


class DistributedLeaseConflict(RuntimeError):
    """表示分布式锁获取、刷新或释放被 fencing/lease 规则拒绝。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class DistributedLeaseRecord(BaseModel):
    """保存单个分布式协调锁的当前租约与单调 fencing token。"""

    lock_name: str = DEFAULT_DISTRIBUTED_LEASE_LOCK_NAME
    owner_id: str
    fencing_token: int
    status: DistributedLeaseStatus = "active"
    acquired_at: datetime = Field(default_factory=_utc_now)
    heartbeat_at: datetime = Field(default_factory=_utc_now)
    expires_at: datetime
    released_at: datetime | None = None
    metadata: dict[str, str] = Field(default_factory=dict)

    def is_active_at(self, now: datetime) -> bool:
        """判断该锁在指定时间是否仍由当前 owner 持有。"""

        return self.status == "active" and _normalize_datetime(now) <= _normalize_datetime(self.expires_at)


class DistributedLeaseStatusReport(BaseModel):
    """返回分布式锁的只读 effective status。"""

    lock_name: str = DEFAULT_DISTRIBUTED_LEASE_LOCK_NAME
    effective_status: DistributedLeaseEffectiveStatus
    owner_id: str | None = None
    fencing_token: int | None = None
    acquired_at: datetime | None = None
    heartbeat_at: datetime | None = None
    expires_at: datetime | None = None
    released_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DistributedLeaseAcquireAttempt:
    """原子抢锁尝试结果，区分获锁、已被活跃持有与命中成功冷却窗口。"""

    acquired: bool
    reason: Literal["acquired", "lock_held", "recently_completed"]
    record: DistributedLeaseRecord | None = None
    blocking_lock_name: str | None = None


class DistributedLeaseRepositoryProtocol(Protocol):
    """通用集群协调租约 metadata repository 合同。"""

    def save_lock(self, record: DistributedLeaseRecord) -> DistributedLeaseRecord: ...
    def get_lock(self, lock_name: str) -> DistributedLeaseRecord | None: ...
    def try_acquire_lock(
        self,
        lock_name: str,
        *,
        owner_id: str,
        ttl_seconds: int,
        now: datetime,
        cooldown_seconds: int = 0,
        suppress_if_active_or_recent_lock_names: Sequence[str] = (),
        metadata: dict[str, str] | None = None,
    ) -> DistributedLeaseAcquireAttempt: ...
    def refresh_lock(
        self,
        lock_name: str,
        *,
        owner_id: str,
        fencing_token: int,
        ttl_seconds: int,
        now: datetime,
        raise_on_conflict: bool = False,
    ) -> DistributedLeaseRecord | None: ...
    def release_lock(
        self,
        lock_name: str,
        *,
        owner_id: str,
        fencing_token: int,
        now: datetime,
        metadata_patch: dict[str, str] | None = None,
        allow_expired: bool = False,
        raise_on_conflict: bool = False,
    ) -> DistributedLeaseRecord | None: ...


def evaluate_lock_acquire(
    lock_name: str,
    current: DistributedLeaseRecord | None,
    *,
    suppressing_locks: Sequence[DistributedLeaseRecord] = (),
    owner_id: str,
    ttl_seconds: int,
    now: datetime,
    cooldown_seconds: int = 0,
    metadata: dict[str, str] | None = None,
) -> DistributedLeaseAcquireAttempt:
    """在持久化序列化点内评估是否可获取锁，并构造下一代 fencing_token 记录。"""

    normalized_owner = _normalize_owner(owner_id)
    checked_at = _normalize_datetime(now)
    expires_at = _expires_at(ttl_seconds=ttl_seconds, now=checked_at)
    if cooldown_seconds < 0:
        raise ValueError("cooldown_seconds 不能为负数。")

    for suppressing in suppressing_locks:
        if suppressing.lock_name == lock_name:
            continue
        if suppressing.is_active_at(checked_at):
            return DistributedLeaseAcquireAttempt(
                acquired=False,
                reason="lock_held",
                record=suppressing,
                blocking_lock_name=suppressing.lock_name,
            )
        if _within_cooldown(suppressing, checked_at=checked_at, cooldown_seconds=cooldown_seconds):
            return DistributedLeaseAcquireAttempt(
                acquired=False,
                reason="recently_completed",
                record=suppressing,
                blocking_lock_name=suppressing.lock_name,
            )

    if current is not None:
        if current.is_active_at(checked_at):
            return DistributedLeaseAcquireAttempt(
                acquired=False,
                reason="lock_held",
                record=current,
                blocking_lock_name=lock_name,
            )
        if _within_cooldown(current, checked_at=checked_at, cooldown_seconds=cooldown_seconds):
            return DistributedLeaseAcquireAttempt(
                acquired=False,
                reason="recently_completed",
                record=current,
                blocking_lock_name=lock_name,
            )

    next_token = (current.fencing_token if current is not None else 0) + 1
    record = DistributedLeaseRecord(
        lock_name=lock_name,
        owner_id=normalized_owner,
        fencing_token=next_token,
        status="active",
        acquired_at=checked_at,
        heartbeat_at=checked_at,
        expires_at=expires_at,
        released_at=None,
        metadata={key: str(value) for key, value in (metadata or {}).items()},
    )
    return DistributedLeaseAcquireAttempt(acquired=True, reason="acquired", record=record)


def evaluate_lock_refresh(
    current: DistributedLeaseRecord | None,
    *,
    owner_id: str,
    fencing_token: int,
    ttl_seconds: int,
    now: datetime,
    raise_on_conflict: bool = False,
) -> DistributedLeaseRecord | None:
    """在持久化序列化点内校验并延长当前 owner 的活跃租约。"""

    normalized_owner = _normalize_owner(owner_id)
    checked_at = _normalize_datetime(now)
    expires_at = _expires_at(ttl_seconds=ttl_seconds, now=checked_at)
    conflict = _check_active_owner_conflict(
        current,
        owner_id=normalized_owner,
        fencing_token=fencing_token,
        now=checked_at,
        allow_expired=False,
    )
    if conflict is not None:
        if raise_on_conflict:
            raise conflict
        return None
    assert current is not None
    return current.model_copy(
        update={
            "heartbeat_at": checked_at,
            "expires_at": expires_at,
        }
    )


def evaluate_lock_release(
    current: DistributedLeaseRecord | None,
    *,
    owner_id: str,
    fencing_token: int,
    now: datetime,
    metadata_patch: dict[str, str] | None = None,
    allow_expired: bool = False,
    raise_on_conflict: bool = False,
) -> DistributedLeaseRecord | None:
    """在持久化序列化点内校验并释放当前 owner 的锁记录；旧 token 不能释放新锁。"""

    normalized_owner = _normalize_owner(owner_id)
    released_at = _normalize_datetime(now)
    conflict = _check_active_owner_conflict(
        current,
        owner_id=normalized_owner,
        fencing_token=fencing_token,
        now=released_at,
        allow_expired=allow_expired,
    )
    if conflict is not None:
        if raise_on_conflict:
            raise conflict
        return None
    assert current is not None
    merged_metadata = dict(current.metadata)
    if metadata_patch:
        merged_metadata.update({key: str(value) for key, value in metadata_patch.items()})
    return current.model_copy(
        update={
            "status": "released",
            "heartbeat_at": released_at,
            "released_at": released_at,
            "metadata": merged_metadata,
        }
    )


class DistributedLeaseGuard:
    """集群协调锁的同步续租上下文守卫：不派生额外子线程，按单调时钟间隔刷新并失守即停。"""

    def __init__(
        self,
        repository: DistributedLeaseRepositoryProtocol | None,
        lock_name: str,
        *,
        owner_id: str,
        ttl_seconds: int,
        renew_interval_seconds: float | None = None,
        cooldown_seconds: int = 0,
        suppress_if_active_or_recent_lock_names: Sequence[str] = (),
        metadata: dict[str, str] | None = None,
        trace_id: str | None = None,
        log_context: str = "distributed_lease",
        monotonic_fn: Callable[[], float] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._repository = repository
        self._lock_name = lock_name
        self._owner_id = owner_id
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._safety_margin_seconds = compute_lease_safety_margin(self._ttl_seconds)
        if renew_interval_seconds is None:
            self._renew_interval_seconds = max(1.0, min(30.0, float(self._ttl_seconds) / 3.0))
        else:
            self._renew_interval_seconds = max(0.0, float(renew_interval_seconds))
        self._cooldown_seconds = max(0, int(cooldown_seconds))
        self._suppress_locks = tuple(suppress_if_active_or_recent_lock_names)
        self._metadata = dict(metadata or {})
        self._trace_id = trace_id
        self._log_context = log_context
        self._monotonic = monotonic_fn or (lambda: time.monotonic())
        self._now = now_fn or _utc_now

        self.acquired = False
        self.acquire_reason: Literal["acquired", "lock_held", "recently_completed"] = "acquired"
        self.record: DistributedLeaseRecord | None = None
        self.lease_lost = False
        self._last_renewed_mono: float | None = None
        self._local_deadline_mono: float | None = None
        self._consecutive_renew_failures = 0
        self._succeeded = False
        self._released = False

    def __enter__(self) -> "DistributedLeaseGuard":
        if self._repository is None:
            self.acquired = True
            return self
        started_mono = self._monotonic()
        attempt = self._repository.try_acquire_lock(
            self._lock_name,
            owner_id=self._owner_id,
            ttl_seconds=self._ttl_seconds,
            now=self._now(),
            cooldown_seconds=self._cooldown_seconds,
            suppress_if_active_or_recent_lock_names=self._suppress_locks,
            metadata=self._metadata,
        )
        self.acquire_reason = attempt.reason
        if not attempt.acquired or attempt.record is None:
            self.acquired = False
            self.record = attempt.record
            return self
        self.acquired = True
        self.record = attempt.record
        self._last_renewed_mono = started_mono
        self._local_deadline_mono = started_mono + float(self._ttl_seconds) - self._safety_margin_seconds
        return self

    def is_locally_expired(self) -> bool:
        """检查当前单调时钟是否已越过本地租约安全截止线。"""

        if self._local_deadline_mono is None:
            return False
        return self._monotonic() >= self._local_deadline_mono

    def ensure_active(self, *, force_renew: bool = False) -> bool:
        """在循环迭代与投递前校验锁仍有效；到达刷新间隔或存在前次异常时同步调用 refresh_lock。"""

        if not self.acquired or self.lease_lost:
            return False
        if self._repository is None or self.record is None:
            return True
        if self.is_locally_expired():
            self.lease_lost = True
            logging.getLogger("system").warning(
                "[trace_id=%s context=%s lock_name=%s status=lease_lost reason=local_deadline_exceeded] "
                "集群协调锁已超过本地租约截止线，立即中止后续操作。",
                self._trace_id,
                self._log_context,
                self._lock_name,
            )
            return False

        elapsed = self._monotonic() - (self._last_renewed_mono if self._last_renewed_mono is not None else 0.0)
        need_refresh = (
            force_renew
            or self._consecutive_renew_failures > 0
            or (self._renew_interval_seconds > 0.0 and elapsed >= self._renew_interval_seconds)
        )
        if not need_refresh:
            return True

        refresh_fn = getattr(self._repository, "refresh_lock", None)
        if not callable(refresh_fn):
            return not self.is_locally_expired()

        refresh_started = self._monotonic()
        try:
            refreshed = refresh_fn(
                self._lock_name,
                owner_id=self._owner_id,
                fencing_token=self.record.fencing_token,
                ttl_seconds=self._ttl_seconds,
                now=self._now(),
                raise_on_conflict=False,
            )
        except Exception as exc:
            self._consecutive_renew_failures += 1
            remaining = max(0.0, (self._local_deadline_mono or 0.0) - self._monotonic())
            logging.getLogger("system").warning(
                "[trace_id=%s context=%s lock_name=%s status=lock_refresh_error error_type=%s "
                "consecutive_failures=%s remaining_seconds=%.1f] 集群协调锁续租异常。",
                self._trace_id,
                self._log_context,
                self._lock_name,
                type(exc).__name__,
                self._consecutive_renew_failures,
                remaining,
            )
            if is_non_recoverable_lease_error(exc) or self.is_locally_expired() or force_renew:
                self.lease_lost = True
                return False
            return True

        if refreshed is None:
            self.lease_lost = True
            logging.getLogger("system").warning(
                "[trace_id=%s context=%s lock_name=%s status=lease_lost reason=refresh_rejected] "
                "集群协调锁续租被拒绝（已过期或被其他实例接管），立即中止后续操作。",
                self._trace_id,
                self._log_context,
                self._lock_name,
            )
            return False

        self.record = refreshed
        self._last_renewed_mono = refresh_started
        self._local_deadline_mono = refresh_started + float(self._ttl_seconds) - self._safety_margin_seconds
        self._consecutive_renew_failures = 0
        return True

    def mark_succeeded(self) -> None:
        """标记本轮工作完整成功；仅当退出时仍持有有效租约才写入冷却时间戳。"""

        self._succeeded = True

    def release(self, *, succeeded: bool | None = None) -> None:
        """幂等释放锁；已失守租约严禁写 last_succeeded_at 或拿失效 token 释放。"""

        if self._released:
            return
        self._released = True
        if not self.acquired or self._repository is None or self.record is None or self.lease_lost:
            return
        effective_succeeded = self._succeeded if succeeded is None else succeeded
        now = self._now()
        metadata_patch = {"last_succeeded_at": now.isoformat()} if effective_succeeded else None
        try:
            self._repository.release_lock(
                self._lock_name,
                owner_id=self._owner_id,
                fencing_token=self.record.fencing_token,
                now=now,
                metadata_patch=metadata_patch,
                allow_expired=True,
            )
        except Exception as release_exc:
            logging.getLogger("system").warning(
                "[trace_id=%s context=%s lock_name=%s status=lock_release_failed error_type=%s] "
                "释放集群协调锁失败，将等待 TTL 自动过期。",
                self._trace_id,
                self._log_context,
                self._lock_name,
                type(release_exc).__name__,
            )

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Literal[False]:
        self.release(succeeded=False if exc_type is not None else None)
        return False


def _normalize_owner(owner_id: str) -> str:
    """规范 owner_id 并拒绝空 owner。"""

    normalized = owner_id.strip()
    if not normalized:
        raise ValueError("owner_id 不能为空。")
    return normalized


def _expires_at(*, ttl_seconds: int, now: datetime | None = None) -> datetime:
    """根据 ttl_seconds 计算租约过期时间。"""

    if ttl_seconds <= 0:
        raise ValueError("ttl_seconds 必须大于 0。")
    return _normalize_datetime(now or _utc_now()) + timedelta(seconds=ttl_seconds)


def _check_active_owner_conflict(
    record: DistributedLeaseRecord | None,
    *,
    owner_id: str,
    fencing_token: int,
    now: datetime,
    allow_expired: bool,
) -> DistributedLeaseConflict | None:
    """校验当前锁是否仍归属指定 owner 与 fencing_token；冲突时返回标准异常对象。"""

    if record is None or record.status != "active":
        return DistributedLeaseConflict("cleanup_lock_not_active", "cleanup lock 当前不是 active 状态。")
    if not allow_expired and not record.is_active_at(now):
        return DistributedLeaseConflict("cleanup_lock_expired", "cleanup lock 已过期，需要重新 acquire。")
    if record.owner_id != owner_id or record.fencing_token != fencing_token:
        return DistributedLeaseConflict(
            "cleanup_lock_fencing_token_mismatch",
            "cleanup lock owner 或 fencing token 不匹配。",
        )
    return None


def _within_cooldown(
    record: DistributedLeaseRecord,
    *,
    checked_at: datetime,
    cooldown_seconds: int,
) -> bool:
    """判断锁记录中登记的最近成功时间是否仍处于冷却窗口内。"""

    if cooldown_seconds <= 0:
        return False
    raw_last = record.metadata.get("last_succeeded_at")
    if not raw_last:
        return False
    try:
        last_succeeded = _normalize_datetime(datetime.fromisoformat(raw_last))
    except ValueError:
        return False
    return (checked_at - last_succeeded).total_seconds() < cooldown_seconds


def _normalize_datetime(value: datetime) -> datetime:
    """统一为 timezone-aware UTC datetime，兼容旧 metadata 的 naive 时间。"""

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
