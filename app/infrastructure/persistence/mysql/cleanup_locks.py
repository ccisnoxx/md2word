# 文件：app/infrastructure/persistence/mysql/cleanup_locks.py
# 用途：MySQL 后端的 cleanup lock 与集群协调租约原子持久化。

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from app.domains.files.cleanup_lock import (
    FileRetentionCleanupLockRecord,
    LockAcquireAttempt,
    evaluate_lock_acquire,
    evaluate_lock_refresh,
    evaluate_lock_release,
)
from app.infrastructure.persistence.mysql.backend import MysqlPersistenceBackend


def _is_retryable_lock_contention_error(exc: Exception) -> bool:
    """识别冷表并发抢锁引发的主键冲突（1062）与 InnoDB 间隙锁死锁（1213）；不吞锁等待超时（1205）或连接故障。"""

    if exc.args and exc.args[0] in {1062, 1213}:
        return True
    message = str(exc).lower()
    return (
        "duplicate entry" in message
        or "deadlock found" in message
        or "主键冲突" in message
        or "unique constraint" in message
    )


class MysqlRetentionCleanupLockRepository:
    """用 MySQL backend 原子读写 cleanup lock 与集群协调租约。"""

    def __init__(self, backend: MysqlPersistenceBackend) -> None:
        self.backend = backend

    def save_lock(self, record: FileRetentionCleanupLockRecord) -> FileRetentionCleanupLockRecord:
        """创建或替换 cleanup lock 记录。"""

        with self.backend.connect() as connection:
            self._upsert_lock(connection, record)
        return record

    def get_lock(self, lock_name: str) -> FileRetentionCleanupLockRecord | None:
        """按 lock_name 读取 cleanup lock。"""

        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM file_retention_cleanup_locks WHERE lock_name = %s", (lock_name,))
                row = cursor.fetchone()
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
        """在单连接短事务内按固定字典序 FOR UPDATE 锁定相关锁行并原子抢占。"""

        lock_names = sorted({lock_name, *(name for name in suppress_if_active_or_recent_lock_names if name)})
        placeholders = ", ".join("%s" for _ in lock_names)
        for attempt_index in range(3):
            try:
                with self.backend.connect() as connection:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f"SELECT lock_name, payload FROM file_retention_cleanup_locks "
                            f"WHERE lock_name IN ({placeholders}) ORDER BY lock_name FOR UPDATE",
                            tuple(lock_names),
                        )
                        rows = cursor.fetchall()
                    by_name = {
                        str(row["lock_name"]): FileRetentionCleanupLockRecord.model_validate_json(row["payload"])
                        for row in rows
                    }
                    current = by_name.get(lock_name)
                    suppressing = [
                        by_name[name]
                        for name in lock_names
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
                    if current is None:
                        self._insert_new_lock(connection, attempt.record)
                    else:
                        self._update_locked_record(
                            connection,
                            attempt.record,
                            expected_fencing_token=current.fencing_token,
                        )
                    return attempt
            except Exception as exc:
                if attempt_index < 2 and _is_retryable_lock_contention_error(exc):
                    # 冷表首次并发抢锁在 InnoDB RR 下可能触发 1213 死锁或 1062 唯一冲突，回滚后重入以 FOR UPDATE 读取胜方状态。
                    continue
                raise
        raise RuntimeError(f"cleanup lock 原子抢占重试耗尽: {lock_name}")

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
        """在 FOR UPDATE 事务内原子延长当前 owner 的租约。"""

        with self.backend.connect() as connection:
            current = self._select_for_update(connection, lock_name)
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
            if refreshed == current:
                # 无任何字段变化时跳过无意义 UPDATE，避免 PyMySQL 未启用 CLIENT_FOUND_ROWS 时返回 rowcount=0。
                return refreshed
            self._update_locked_record(connection, refreshed, expected_fencing_token=fencing_token)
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
        """在 FOR UPDATE 事务内原子释放当前 owner 的锁记录。"""

        with self.backend.connect() as connection:
            current = self._select_for_update(connection, lock_name)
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
            self._update_locked_record(connection, released, expected_fencing_token=fencing_token)
            return released

    def _select_for_update(self, connection: Any, lock_name: str) -> FileRetentionCleanupLockRecord | None:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT payload FROM file_retention_cleanup_locks WHERE lock_name = %s FOR UPDATE",
                (lock_name,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return FileRetentionCleanupLockRecord.model_validate_json(row["payload"])

    def _insert_new_lock(self, connection: Any, record: FileRetentionCleanupLockRecord) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO file_retention_cleanup_locks
                    (lock_name, status, owner_id, fencing_token, expires_at, payload, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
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

    def _update_locked_record(
        self,
        connection: Any,
        record: FileRetentionCleanupLockRecord,
        *,
        expected_fencing_token: int,
    ) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE file_retention_cleanup_locks
                SET status = %s, owner_id = %s, fencing_token = %s, expires_at = %s, payload = %s, updated_at = %s
                WHERE lock_name = %s AND fencing_token = %s
                """,
                (
                    record.status,
                    record.owner_id,
                    record.fencing_token,
                    record.expires_at.isoformat(),
                    self.backend.dump_payload(record),
                    record.heartbeat_at.isoformat(),
                    record.lock_name,
                    expected_fencing_token,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"cleanup lock 原子更新失败: {record.lock_name}")

    def _upsert_lock(self, connection: Any, record: FileRetentionCleanupLockRecord) -> None:
        """写入 cleanup lock JSON payload。"""

        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO file_retention_cleanup_locks
                    (lock_name, status, owner_id, fencing_token, expires_at, payload, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    status = VALUES(status),
                    owner_id = VALUES(owner_id),
                    fencing_token = VALUES(fencing_token),
                    expires_at = VALUES(expires_at),
                    payload = VALUES(payload),
                    updated_at = VALUES(updated_at)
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
