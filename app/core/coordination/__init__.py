# 文件：app/core/coordination/__init__.py
# 用途：导出跨领域共享的分布式租约协议、纯规则与受控续租守卫。

from app.core.coordination.distributed_lease import (
    DistributedLeaseAcquireAttempt,
    DistributedLeaseConflict,
    DistributedLeaseEffectiveStatus,
    DistributedLeaseGuard,
    DistributedLeaseRecord,
    DistributedLeaseRepositoryProtocol,
    DistributedLeaseStatus,
    DistributedLeaseStatusReport,
    compute_lease_safety_margin,
    evaluate_lock_acquire,
    evaluate_lock_refresh,
    evaluate_lock_release,
    is_non_recoverable_lease_error,
)

__all__ = [
    "DistributedLeaseAcquireAttempt",
    "DistributedLeaseConflict",
    "DistributedLeaseEffectiveStatus",
    "DistributedLeaseGuard",
    "DistributedLeaseRecord",
    "DistributedLeaseRepositoryProtocol",
    "DistributedLeaseStatus",
    "DistributedLeaseStatusReport",
    "compute_lease_safety_margin",
    "evaluate_lock_acquire",
    "evaluate_lock_refresh",
    "evaluate_lock_release",
    "is_non_recoverable_lease_error",
]
