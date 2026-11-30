"""受管内部用户的持久化端口。"""

from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Protocol

from app.domains.users.models import InternalUserRecord, InternalUserRole, InternalUserStatus


class InternalUserWriteSessionProtocol(Protocol):
    """会话存续期间绑定同一用户集合和提交边界。"""

    def count_internal_users(self) -> int: ...
    def list_internal_users(
        self,
        *,
        role: InternalUserRole | None = None,
        status: InternalUserStatus | None = None,
    ) -> list[InternalUserRecord]: ...
    def get_internal_user(self, user_id: str) -> InternalUserRecord | None: ...
    def get_internal_user_by_username(self, normalized_username: str) -> InternalUserRecord | None: ...
    def save_internal_user(self, user: InternalUserRecord) -> InternalUserRecord: ...


class InternalUserRepositoryProtocol(InternalUserWriteSessionProtocol, Protocol):
    """保留直接读写入口，并为最新读改写提供集合写会话。"""

    def write_session(self) -> AbstractContextManager[InternalUserWriteSessionProtocol]: ...
