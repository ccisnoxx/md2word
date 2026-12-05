# 文件：app/infrastructure/persistence/file/cleanup_locks.py
# 用途：File 后端的 cleanup lock 与集群协调租约跨进程原子持久化。

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from app.domains.files.cleanup_lock import (
    FileRetentionCleanupLockRecord,
    LockAcquireAttempt,
    evaluate_lock_acquire,
    evaluate_lock_refresh,
    evaluate_lock_release,
)
from app.infrastructure.persistence.file.backend import FilePersistenceBackend
from app.infrastructure.persistence.file.record_lock import record_lock


class FileRetentionCleanupLockRepository:
    """用 file backend 跨进程原子读写 cleanup lock 与集群协调租约。"""

    def __init__(self, backend: FilePersistenceBackend) -> None:
        self.backend = backend
        self.path = backend.data_dir / "config" / "file_retention_cleanup_locks.json"
        self.lock_path = backend.data_dir / "config" / "file_retention_cleanup_locks.lock"

    def save_lock(self, record: FileRetentionCleanupLockRecord) -> FileRetentionCleanupLockRecord:
        """创建或替换 cleanup lock 记录。"""

        with record_lock(self.lock_path):
            self._save_unlocked(record)
        return record

    def get_lock(self, lock_name: str) -> FileRetentionCleanupLockRecord | None:
        """按 lock_name 读取 cleanup lock。"""

        for record in self._list_locks():
            if record.lock_name == lock_name:
                return record
        return None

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
    ) -> LockAcquireAttempt:
        """在独立稳定旁路锁内原子评估并写入新租约。"""

        with record_lock(self.lock_path):
            by_name = {item.lock_name: item for item in self._list_locks()}
            current = by_name.get(lock_name)
            suppressing = [
                by_name[name]
                for name in sorted(set(suppress_if_active_or_recent_lock_names))
                if name != lock_name and name in by_name
            ]
            attempt = evaluate_lock_acquire(
                lock_name,
                current,
                suppressing_locks=suppressing,
                owner_id=owner_id,
                ttl_seconds=ttl_seconds,
                now=now,
                cooldown_seconds=cooldown_seconds,
                metadata=metadata,
            )
            if not attempt.acquired or attempt.record is None:
                return attempt
            by_name[lock_name] = attempt.record
            self._write_all_unlocked(by_name)
            return attempt

    def refresh_lock(
        self,
        lock_name: str,
        *,
        owner_id: str,
        fencing_token: int,
        ttl_seconds: int,
        now: datetime,
        raise_on_conflict: bool = False,
    ) -> FileRetentionCleanupLockRecord | None:
        """在旁路锁内原子延长租约。"""

        with record_lock(self.lock_path):
            by_name = {item.lock_name: item for item in self._list_locks()}
            refreshed = evaluate_lock_refresh(
                by_name.get(lock_name),
                owner_id=owner_id,
                fencing_token=fencing_token,
                ttl_seconds=ttl_seconds,
                now=now,
                raise_on_conflict=raise_on_conflict,
            )
            if refreshed is None:
                return None
            by_name[lock_name] = refreshed
            self._write_all_unlocked(by_name)
            return refreshed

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
    ) -> FileRetentionCleanupLockRecord | None:
        """在旁路锁内原子释放租约。"""

        with record_lock(self.lock_path):
            by_name = {item.lock_name: item for item in self._list_locks()}
            released = evaluate_lock_release(
                by_name.get(lock_name),
                owner_id=owner_id,
                fencing_token=fencing_token,
                now=now,
                metadata_patch=metadata_patch,
                allow_expired=allow_expired,
                raise_on_conflict=raise_on_conflict,
            )
            if released is None:
                return None
            by_name[lock_name] = released
            self._write_all_unlocked(by_name)
            return released

    def _save_unlocked(self, record: FileRetentionCleanupLockRecord) -> None:
        by_name = {item.lock_name: item for item in self._list_locks()}
        by_name[record.lock_name] = record
        self._write_all_unlocked(by_name)

    def _write_all_unlocked(self, by_name: dict[str, FileRetentionCleanupLockRecord]) -> None:
        ordered = [by_name[key] for key in sorted(by_name)]
        self.backend.write_json(self.path, [item.model_dump(mode="json") for item in ordered])

    def _list_locks(self) -> list[FileRetentionCleanupLockRecord]:
        """读取全部 cleanup lock 记录。"""

        return [
            FileRetentionCleanupLockRecord.model_validate(item)
            for item in self.backend.read_json(self.path, [])
        ]
