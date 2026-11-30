"""用稳定旁路锁保护整个内部用户 JSON 的读改写。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from app.domains.users.models import InternalUserRecord, InternalUserRole, InternalUserStatus
from app.infrastructure.persistence.file.backend import FilePersistenceBackend
from app.infrastructure.persistence.file.record_lock import record_lock


class _FileInternalUserWriteSession:
    """变更只保存在局部集合，成功退出会话才提交一次。"""

    def __init__(self, records: list[InternalUserRecord]) -> None:
        self.records = records
        self.dirty = False

    def count_internal_users(self) -> int:
        return len(self.records)

    def list_internal_users(
        self,
        *,
        role: InternalUserRole | None = None,
        status: InternalUserStatus | None = None,
    ) -> list[InternalUserRecord]:
        return sorted(
            [record for record in self.records
             if (role is None or record.role == role) and (status is None or record.status == status)],
            key=lambda record: (record.created_at, record.username, record.id),
        )

    def get_internal_user(self, user_id: str) -> InternalUserRecord | None:
        normalized_id = user_id.strip()
        return next((record for record in self.records if record.id == normalized_id), None)

    def get_internal_user_by_username(self, normalized_username: str) -> InternalUserRecord | None:
        username_key = normalized_username.strip().lower()
        return next((record for record in self.records if record.normalized_username == username_key), None)

    def save_internal_user(self, user: InternalUserRecord) -> InternalUserRecord:
        for index, record in enumerate(self.records):
            if record.id == user.id:
                self.records[index] = user
                break
            if record.normalized_username == user.normalized_username:
                raise ValueError(f"内部用户名已存在：{user.normalized_username}")
        else:
            self.records.append(user)
        self.dirty = True
        return user


class FileInternalUserRepository:
    """读取整份用户文件；所有写入共用稳定集合锁。"""

    def __init__(self, backend: FilePersistenceBackend) -> None:
        self.backend = backend
        self.path = backend.data_dir / "internal_users.json"

    @contextmanager
    def write_session(self) -> Iterator[_FileInternalUserWriteSession]:
        # 不能锁会被 replace 的 JSON inode，也不能在会话内重新取得同一锁。
        with record_lock(self.backend.data_dir / "internal_users.lock"):
            writer = _FileInternalUserWriteSession(self._read_all())
            yield writer
            if writer.dirty:
                self._write_all(writer.records)

    def count_internal_users(self) -> int:
        return len(self._read_all())

    def list_internal_users(
        self,
        *,
        role: InternalUserRole | None = None,
        status: InternalUserStatus | None = None,
    ) -> list[InternalUserRecord]:
        return _FileInternalUserWriteSession(self._read_all()).list_internal_users(role=role, status=status)

    def get_internal_user(self, user_id: str) -> InternalUserRecord | None:
        return _FileInternalUserWriteSession(self._read_all()).get_internal_user(user_id)

    def get_internal_user_by_username(self, normalized_username: str) -> InternalUserRecord | None:
        return _FileInternalUserWriteSession(self._read_all()).get_internal_user_by_username(normalized_username)

    def save_internal_user(self, user: InternalUserRecord) -> InternalUserRecord:
        with self.write_session() as writer:
            return writer.save_internal_user(user)

    def _read_all(self) -> list[InternalUserRecord]:
        payload = self.backend.read_json(self.path, [])
        raw_users = payload.get("users") if isinstance(payload, dict) else payload
        if not isinstance(raw_users, list):
            raise ValueError("internal_users.json 必须包含用户列表")
        return sorted(
            [InternalUserRecord.model_validate(item) for item in raw_users],
            key=lambda record: (record.created_at, record.username, record.id),
        )

    def _write_all(self, records: list[InternalUserRecord]) -> None:
        ordered = sorted(records, key=lambda record: (record.created_at, record.username, record.id))
        self.backend.write_json(self.path, [record.model_dump(mode="json") for record in ordered])
