# 文件：app/infrastructure/persistence/sqlite/cleanup_locks.py
# 用途：SQLite 后端的 cleanup lock 与集群协调租约原子持久化。

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
import sqlite3

from app.domains.files.cleanup_lock import (
    FileRetentionCleanupLockRecord,
    LockAcquireAttempt,
    evaluate_lock_acquire,
    evaluate_lock_refresh,
    evaluate_lock_release,
)
from app.infrastructure.persistence.sqlite.backend import SqlitePersistenceBackend


class SqliteRetentionCleanupLockRepository:
    """用 sqlite backend 原子读写 cleanup lock 与集群协调租约。"""

    def __init__(self, backend: SqlitePersistenceBackend) -> None:
        self.backend = backend

    def save_lock(self, record: FileRetentionCleanupLockRecord) -> FileRetentionCleanupLockRecord:
        """创建或替换 cleanup lock 记录。"""

        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._upsert_lock(connection, record)
        return record

    def get_lock(self, lock_name: str) -> FileRetentionCleanupLockRecord | None:
        """按 lock_name 读取 cleanup lock。"""

        with self.backend.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM file_retention_cleanup_locks WHERE lock_name = ?",
                (lock_name,),
            ).fetchone()
        if row is None:
            return None
        return FileRetentionCleanupLockRecord.model_validate_json(row["payload"])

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
        """在 SQLite BEGIN IMMEDIATE 写事务内原子评估并抢占锁。"""

        lock_names = sorted({lock_name, *(name for name in suppress_if_active_or_recent_lock_names if name)})
        placeholders = ", ".join("?" for _ in lock_names)
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                f"SELECT lock_name, payload FROM file_retention_cleanup_locks "
                f"WHERE lock_name IN ({placeholders}) ORDER BY lock_name",
                tuple(lock_names),
            ).fetchall()
            by_name = {
                str(row["lock_name"]): FileRetentionCleanupLockRecord.model_validate_json(row["payload"])
                for row in rows
            }
            current = by_name.get(lock_name)
            suppressing = [by_name[name] for name in lock_names if name != lock_name and name in by_name]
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
            self._upsert_lock(connection, attempt.record)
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
        """在 SQLite BEGIN IMMEDIATE 事务内原子延长租约。"""

        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload FROM file_retention_cleanup_locks WHERE lock_name = ?",
                (lock_name,),
            ).fetchone()
            current = FileRetentionCleanupLockRecord.model_validate_json(row["payload"]) if row is not None else None
            refreshed = evaluate_lock_refresh(
                current,
                owner_id=owner_id,
                fencing_token=fencing_token,
                ttl_seconds=ttl_seconds,
                now=now,
                raise_on_conflict=raise_on_conflict,
            )
            if refreshed is None:
                return None
            self._upsert_lock(connection, refreshed)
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
        """在 SQLite BEGIN IMMEDIATE 事务内原子释放租约。"""

        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload FROM file_retention_cleanup_locks WHERE lock_name = ?",
                (lock_name,),
            ).fetchone()
            current = FileRetentionCleanupLockRecord.model_validate_json(row["payload"]) if row is not None else None
            released = evaluate_lock_release(
                current,
                owner_id=owner_id,
                fencing_token=fencing_token,
                now=now,
                metadata_patch=metadata_patch,
                allow_expired=allow_expired,
                raise_on_conflict=raise_on_conflict,
            )
            if released is None:
                return None
            self._upsert_lock(connection, released)
            return released

    def _upsert_lock(self, connection: sqlite3.Connection, record: FileRetentionCleanupLockRecord) -> None:
        """写入 cleanup lock JSON payload。"""

        connection.execute(
            """
            INSERT INTO file_retention_cleanup_locks
                (lock_name, status, owner_id, fencing_token, expires_at, payload, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(lock_name) DO UPDATE SET
                status = excluded.status,
                owner_id = excluded.owner_id,
                fencing_token = excluded.fencing_token,
                expires_at = excluded.expires_at,
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (
                record.lock_name,
                record.status,
                record.owner_id,
                record.fencing_token,
                record.expires_at.isoformat(),
                self.backend.dump_payload(record),
                record.heartbeat_at.isoformat(),
            ),
        )
