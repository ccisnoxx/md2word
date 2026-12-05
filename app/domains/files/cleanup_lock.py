# 文件：app/domains/files/cleanup_lock.py
# 用途：提供基于元数据后端的清理锁与集群协调租约纯规则、协议及服务封装。

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from app.domains.resources.models import utc_now


FILE_RETENTION_CLEANUP_LOCK_NAME = "file_retention_cleanup"
FILE_RETENTION_CLEANUP_EXECUTE_LOCK_NAME = "file_retention_cleanup:execute"
FILE_ORPHAN_RECONCILIATION_EXECUTE_LOCK_NAME = "file_orphan_reconciliation:execute"
FILE_CLEANUP_EXECUTION_LOCK_TTL_SECONDS = 300
FileRetentionCleanupLockStatus = Literal["active", "released"]
FileRetentionCleanupLockEffectiveStatus = Literal["available", "active", "expired", "released"]


class FileRetentionCleanupLockConflict(RuntimeError):
    """表示 cleanup lock 获取、刷新或释放被 fencing/lease 规则拒绝。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class FileRetentionCleanupLockRecord(BaseModel):
    """保存单个 cleanup lock 的当前租约和 fencing token。"""

    lock_name: str = FILE_RETENTION_CLEANUP_LOCK_NAME
    owner_id: str
    fencing_token: int
    status: FileRetentionCleanupLockStatus = "active"
    acquired_at: datetime = Field(default_factory=utc_now)
    heartbeat_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    released_at: datetime | None = None
    metadata: dict[str, str] = Field(default_factory=dict)

    def is_active_at(self, now: datetime) -> bool:
        """判断该锁在指定时间是否仍由当前 owner 持有。"""

        return self.status == "active" and _normalize_datetime(now) <= _normalize_datetime(self.expires_at)


class FileRetentionCleanupLockStatusReport(BaseModel):
    """返回 cleanup lock 的只读 effective status。"""

    lock_name: str = FILE_RETENTION_CLEANUP_LOCK_NAME
    effective_status: FileRetentionCleanupLockEffectiveStatus
    owner_id: str | None = None
    fencing_token: int | None = None
    acquired_at: datetime | None = None
    heartbeat_at: datetime | None = None
    expires_at: datetime | None = None
    released_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class LockAcquireAttempt:
    """原子抢锁尝试结果，区分获锁、已被活跃持有与命中成功冷却窗口。"""

    acquired: bool
    reason: Literal["acquired", "lock_held", "recently_completed"]
    record: FileRetentionCleanupLockRecord | None = None
    blocking_lock_name: str | None = None


class FileRetentionCleanupLockRepositoryProtocol(Protocol):
    """cleanup lock 及集群协调租约 metadata repository 合同。"""

    def save_lock(self, record: FileRetentionCleanupLockRecord) -> FileRetentionCleanupLockRecord: ...
    def get_lock(self, lock_name: str) -> FileRetentionCleanupLockRecord | None: ...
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
    ) -> LockAcquireAttempt: ...
    def refresh_lock(
        self,
        lock_name: str,
        *,
        owner_id: str,
        fencing_token: int,
        ttl_seconds: int,
        now: datetime,
        raise_on_conflict: bool = False,
    ) -> FileRetentionCleanupLockRecord | None: ...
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
    ) -> FileRetentionCleanupLockRecord | None: ...


def evaluate_lock_acquire(
    lock_name: str,
    current: FileRetentionCleanupLockRecord | None,
    *,
    suppressing_locks: Sequence[FileRetentionCleanupLockRecord] = (),
    owner_id: str,
    ttl_seconds: int,
    now: datetime,
    cooldown_seconds: int = 0,
    metadata: dict[str, str] | None = None,
) -> LockAcquireAttempt:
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
            return LockAcquireAttempt(
                acquired=False,
                reason="lock_held",
                record=suppressing,
                blocking_lock_name=suppressing.lock_name,
            )
        if _within_cooldown(suppressing, checked_at=checked_at, cooldown_seconds=cooldown_seconds):
            return LockAcquireAttempt(
                acquired=False,
                reason="recently_completed",
                record=suppressing,
                blocking_lock_name=suppressing.lock_name,
            )

    if current is not None:
        if current.is_active_at(checked_at):
            return LockAcquireAttempt(
                acquired=False,
                reason="lock_held",
                record=current,
                blocking_lock_name=lock_name,
            )
        if _within_cooldown(current, checked_at=checked_at, cooldown_seconds=cooldown_seconds):
            return LockAcquireAttempt(
                acquired=False,
                reason="recently_completed",
                record=current,
                blocking_lock_name=lock_name,
            )

    next_token = (current.fencing_token if current is not None else 0) + 1
    record = FileRetentionCleanupLockRecord(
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
    return LockAcquireAttempt(acquired=True, reason="acquired", record=record)


def evaluate_lock_refresh(
    current: FileRetentionCleanupLockRecord | None,
    *,
    owner_id: str,
    fencing_token: int,
    ttl_seconds: int,
    now: datetime,
    raise_on_conflict: bool = False,
) -> FileRetentionCleanupLockRecord | None:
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
    current: FileRetentionCleanupLockRecord | None,
    *,
    owner_id: str,
    fencing_token: int,
    now: datetime,
    metadata_patch: dict[str, str] | None = None,
    allow_expired: bool = False,
    raise_on_conflict: bool = False,
) -> FileRetentionCleanupLockRecord | None:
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


class FileRetentionCleanupLockService:
    """提供 cleanup automation 的 lease/fencing 基础能力，不执行任何清理动作。"""

    def __init__(
        self,
        repository: FileRetentionCleanupLockRepositoryProtocol,
        *,
        lock_name: str = FILE_RETENTION_CLEANUP_LOCK_NAME,
    ) -> None:
        self.repository = repository
        self.lock_name = lock_name

    def acquire(
        self,
        *,
        owner_id: str,
        ttl_seconds: int,
        now: datetime | None = None,
        metadata: dict[str, str] | None = None,
    ) -> FileRetentionCleanupLockRecord:
        """获取 cleanup lock；未过期 active lock 存在时拒绝第二个 owner。"""

        acquired_at = _normalize_datetime(now or utc_now())
        atomic_acquire = getattr(self.repository, "try_acquire_lock", None)
        if callable(atomic_acquire):
            attempt = atomic_acquire(
                self.lock_name,
                owner_id=owner_id,
                ttl_seconds=ttl_seconds,
                now=acquired_at,
                metadata=metadata,
            )
            if not attempt.acquired or attempt.record is None:
                holder = attempt.record
                owner_label = holder.owner_id if holder is not None else "unknown"
                token_label = holder.fencing_token if holder is not None else 0
                raise FileRetentionCleanupLockConflict(
                    "cleanup_lock_already_held",
                    f"cleanup lock 已被 {owner_label} 持有，fencing_token={token_label}。",
                )
            return attempt.record
        current = self.repository.get_lock(self.lock_name)
        attempt = evaluate_lock_acquire(
            self.lock_name,
            current,
            owner_id=owner_id,
            ttl_seconds=ttl_seconds,
            now=acquired_at,
            metadata=metadata,
        )
        if not attempt.acquired or attempt.record is None:
            holder = attempt.record
            owner_label = holder.owner_id if holder is not None else "unknown"
            token_label = holder.fencing_token if holder is not None else 0
            raise FileRetentionCleanupLockConflict(
                "cleanup_lock_already_held",
                f"cleanup lock 已被 {owner_label} 持有，fencing_token={token_label}。",
            )
        return self.repository.save_lock(attempt.record)

    def refresh(
        self,
        *,
        owner_id: str,
        fencing_token: int,
        ttl_seconds: int,
        now: datetime | None = None,
    ) -> FileRetentionCleanupLockRecord:
        """刷新当前 owner 的租约；旧 fencing token 不能延长新锁。"""

        checked_at = _normalize_datetime(now or utc_now())
        atomic_refresh = getattr(self.repository, "refresh_lock", None)
        if callable(atomic_refresh):
            refreshed = atomic_refresh(
                self.lock_name,
                owner_id=owner_id,
                fencing_token=fencing_token,
                ttl_seconds=ttl_seconds,
                now=checked_at,
                raise_on_conflict=True,
            )
            assert refreshed is not None
            return refreshed
        current = self._require_current_lock()
        refreshed = evaluate_lock_refresh(
            current,
            owner_id=owner_id,
            fencing_token=fencing_token,
            ttl_seconds=ttl_seconds,
            now=checked_at,
            raise_on_conflict=True,
        )
        assert refreshed is not None
        return self.repository.save_lock(refreshed)

    def release(
        self,
        *,
        owner_id: str,
        fencing_token: int,
        now: datetime | None = None,
        allow_expired: bool = False,
    ) -> FileRetentionCleanupLockRecord:
        """释放当前 owner 的租约；旧 owner/token 不能释放新锁。"""

        released_at = _normalize_datetime(now or utc_now())
        atomic_release = getattr(self.repository, "release_lock", None)
        if callable(atomic_release):
            released = atomic_release(
                self.lock_name,
                owner_id=owner_id,
                fencing_token=fencing_token,
                now=released_at,
                allow_expired=allow_expired,
                raise_on_conflict=True,
            )
            assert released is not None
            return released
        current = self._require_current_lock()
        released = evaluate_lock_release(
            current,
            owner_id=owner_id,
            fencing_token=fencing_token,
            now=released_at,
            allow_expired=allow_expired,
            raise_on_conflict=True,
        )
        assert released is not None
        return self.repository.save_lock(released)

    def get_status(self, *, now: datetime | None = None) -> FileRetentionCleanupLockStatusReport:
        """读取 cleanup lock effective status，不修改 metadata。"""

        current = self.repository.get_lock(self.lock_name)
        checked_at = _normalize_datetime(now or utc_now())
        if current is None:
            return FileRetentionCleanupLockStatusReport(lock_name=self.lock_name, effective_status="available")
        if current.status == "released":
            effective_status: FileRetentionCleanupLockEffectiveStatus = "released"
        elif current.is_active_at(checked_at):
            effective_status = "active"
        else:
            effective_status = "expired"
        return FileRetentionCleanupLockStatusReport(
            lock_name=current.lock_name,
            effective_status=effective_status,
            owner_id=current.owner_id,
            fencing_token=current.fencing_token,
            acquired_at=current.acquired_at,
            heartbeat_at=current.heartbeat_at,
            expires_at=current.expires_at,
            released_at=current.released_at,
        )

    def _require_current_lock(self) -> FileRetentionCleanupLockRecord:
        """读取当前 lock，不存在时返回标准 conflict。"""

        current = self.repository.get_lock(self.lock_name)
        if current is None:
            raise FileRetentionCleanupLockConflict("cleanup_lock_not_active", "cleanup lock 当前未被持有。")
        return current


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
    return _normalize_datetime(now or utc_now()) + timedelta(seconds=ttl_seconds)


def _check_active_owner_conflict(
    record: FileRetentionCleanupLockRecord | None,
    *,
    owner_id: str,
    fencing_token: int,
    now: datetime,
    allow_expired: bool,
) -> FileRetentionCleanupLockConflict | None:
    """校验当前锁是否仍归属指定 owner 与 fencing_token；冲突时返回标准异常对象。"""

    if record is None or record.status != "active":
        return FileRetentionCleanupLockConflict("cleanup_lock_not_active", "cleanup lock 当前不是 active 状态。")
    if not allow_expired and not record.is_active_at(now):
        return FileRetentionCleanupLockConflict("cleanup_lock_expired", "cleanup lock 已过期，需要重新 acquire。")
    if record.owner_id != owner_id or record.fencing_token != fencing_token:
        return FileRetentionCleanupLockConflict(
            "cleanup_lock_fencing_token_mismatch",
            "cleanup lock owner 或 fencing token 不匹配。",
        )
    return None


def _within_cooldown(
    record: FileRetentionCleanupLockRecord,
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
