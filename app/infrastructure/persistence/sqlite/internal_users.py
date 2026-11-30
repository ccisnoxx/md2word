"""sqlite 内部用户的短连接读取与集合写事务。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from app.domains.users.models import InternalUserRecord, InternalUserRole, InternalUserStatus
from app.infrastructure.persistence.sqlite.backend import SqlitePersistenceBackend


class _SqliteInternalUserWriteSession:
    """仅在持有集合写边界期间使用同一连接。"""

    def __init__(self, backend: SqlitePersistenceBackend, connection: sqlite3.Connection) -> None:
        self.backend = backend
        self.connection = connection

    def count_internal_users(self) -> int:
        row = self.connection.execute("SELECT COUNT(*) AS count FROM internal_users").fetchone()
        return int(row["count"])

    def list_internal_users(
        self,
        *,
        role: InternalUserRole | None = None,
        status: InternalUserStatus | None = None,
    ) -> list[InternalUserRecord]:
        query = "SELECT payload FROM internal_users"
        clauses: list[str] = []
        params: list[str] = []
        if role is not None:
            clauses.append("role = ?")
            params.append(role)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at, normalized_username, user_id"
        rows = self.connection.execute(query, tuple(params)).fetchall()
        return [InternalUserRecord.model_validate_json(row["payload"]) for row in rows]

    def get_internal_user(self, user_id: str) -> InternalUserRecord | None:
        row = self.connection.execute(
            "SELECT payload FROM internal_users WHERE user_id = ?",
            (user_id.strip(),),
        ).fetchone()
        return InternalUserRecord.model_validate_json(row["payload"]) if row is not None else None

    def get_internal_user_by_username(self, normalized_username: str) -> InternalUserRecord | None:
        row = self.connection.execute(
            "SELECT payload FROM internal_users WHERE normalized_username = ?",
            (normalized_username.strip().lower(),),
        ).fetchone()
        return InternalUserRecord.model_validate_json(row["payload"]) if row is not None else None

    def save_internal_user(self, user: InternalUserRecord) -> InternalUserRecord:
        self._upsert(user)
        return user

    def _upsert(self, user: InternalUserRecord) -> None:
        self.connection.execute(
            """
            INSERT INTO internal_users
                (user_id, normalized_username, role, status, payload, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                normalized_username = excluded.normalized_username,
                role = excluded.role,
                status = excluded.status,
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (
                user.id,
                user.normalized_username,
                user.role,
                user.status,
                self.backend.dump_payload(user),
                user.created_at.isoformat(),
                user.updated_at.isoformat(),
            ),
        )


class SqliteInternalUserRepository:
    """保留独立读写入口，集合会话负责串行化最新读改写。"""

    def __init__(self, backend: SqlitePersistenceBackend) -> None:
        self.backend = backend

    @contextmanager
    def write_session(self) -> Iterator[_SqliteInternalUserWriteSession]:
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            yield _SqliteInternalUserWriteSession(self.backend, connection)

    def count_internal_users(self) -> int:
        with self.backend.connect() as connection:
            return _SqliteInternalUserWriteSession(self.backend, connection).count_internal_users()

    def list_internal_users(
        self,
        *,
        role: InternalUserRole | None = None,
        status: InternalUserStatus | None = None,
    ) -> list[InternalUserRecord]:
        with self.backend.connect() as connection:
            return _SqliteInternalUserWriteSession(self.backend, connection).list_internal_users(
                role=role, status=status,
            )

    def get_internal_user(self, user_id: str) -> InternalUserRecord | None:
        with self.backend.connect() as connection:
            return _SqliteInternalUserWriteSession(self.backend, connection).get_internal_user(user_id)

    def get_internal_user_by_username(self, normalized_username: str) -> InternalUserRecord | None:
        with self.backend.connect() as connection:
            return _SqliteInternalUserWriteSession(self.backend, connection).get_internal_user_by_username(
                normalized_username,
            )

    def save_internal_user(self, user: InternalUserRecord) -> InternalUserRecord:
        with self.write_session() as writer:
            return writer.save_internal_user(user)
