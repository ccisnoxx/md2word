# 文件：app/domains/files/cleanup_lock.py
# 用途：保留 files 领域清理锁常量、服务封装及对 app.core.coordination.distributed_lease 的向后兼容别名导出。

from __future__ import annotations

from datetime import datetime

from app.core.coordination.distributed_lease import (
    DEFAULT_DISTRIBUTED_LEASE_LOCK_NAME,
    DistributedLeaseAcquireAttempt,
    DistributedLeaseConflict,
    DistributedLeaseEffectiveStatus,
    DistributedLeaseRecord,
    DistributedLeaseRepositoryProtocol,
    DistributedLeaseStatus,
    DistributedLeaseStatusReport,
    _check_active_owner_conflict,
    _expires_at,
    _normalize_datetime,
    _normalize_owner,
    _within_cooldown,
    evaluate_lock_acquire,
    evaluate_lock_refresh,
    evaluate_lock_release,
)
from app.domains.resources.models import utc_now


FILE_RETENTION_CLEANUP_LOCK_NAME = DEFAULT_DISTRIBUTED_LEASE_LOCK_NAME
FILE_RETENTION_CLEANUP_EXECUTE_LOCK_NAME = "file_retention_cleanup:execute"
FILE_ORPHAN_RECONCILIATION_EXECUTE_LOCK_NAME = "file_orphan_reconciliation:execute"
FILE_CLEANUP_EXECUTION_LOCK_TTL_SECONDS = 300
FileRetentionCleanupLockStatus = DistributedLeaseStatus
FileRetentionCleanupLockEffectiveStatus = DistributedLeaseEffectiveStatus
FileRetentionCleanupLockConflict = DistributedLeaseConflict
FileRetentionCleanupLockRecord = DistributedLeaseRecord
FileRetentionCleanupLockStatusReport = DistributedLeaseStatusReport
LockAcquireAttempt = DistributedLeaseAcquireAttempt
FileRetentionCleanupLockRepositoryProtocol = DistributedLeaseRepositoryProtocol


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
