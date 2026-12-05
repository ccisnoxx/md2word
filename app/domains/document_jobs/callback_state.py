"""document_jobs MinerU callback 消息租约抢占与终态 CAS 纯领域规则。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from app.domains.document_jobs.models import DocumentJobCallbackMessage


TERMINAL_CALLBACK_STATUSES: frozenset[str] = frozenset({"processed", "failed", "ignored"})
TerminalCallbackStatus = Literal["processed", "failed", "ignored"]


def _to_utc(value: datetime) -> datetime:
    """统一转换为 UTC aware datetime，避免 naive/aware 或 ISO 字符串格式差异导致租约比较偏差。"""

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def claim_callback_message_state(
    current: DocumentJobCallbackMessage,
    *,
    lease_owner: str | None,
    lease_token: str | None,
    leased_at: datetime,
    lease_expires_at: datetime,
    updated_at: datetime,
    now: datetime | None = None,
    explicit_attempts: int | None = None,
) -> DocumentJobCallbackMessage | None:
    """在持久化序列化点内判定是否可抢占 callback 租约，并返回更新后的模型；不可抢占时返回 None。"""

    if current.status in TERMINAL_CALLBACK_STATUSES:
        return None
    if current.status not in {"pending", "running"}:
        return None

    checked_at = _to_utc(now or leased_at)
    if (
        current.status == "running"
        and current.lease_expires_at is not None
        and _to_utc(current.lease_expires_at) > checked_at
    ):
        # 活跃且未过期的租约不允许任何并发消费者（包括同进程另一线程）重复抢占。
        return None

    next_attempts = (
        current.attempts + 1
        if explicit_attempts is None
        else max(current.attempts + 1, int(explicit_attempts))
    )
    resolved_token = lease_token if lease_token is not None else f"cbl_{uuid4().hex}"
    return DocumentJobCallbackMessage.model_validate(
        current.model_copy(
            update={
                "status": "running",
                "attempts": next_attempts,
                "lease_owner": lease_owner,
                "lease_token": resolved_token,
                "leased_at": leased_at,
                "lease_expires_at": lease_expires_at,
                "error_code": None,
                "error_message": None,
                "updated_at": updated_at,
            }
        ).model_dump(mode="python")
    )


def finish_callback_message_state(
    current: DocumentJobCallbackMessage,
    *,
    target_status: TerminalCallbackStatus,
    updated_at: datetime,
    error_code: str | None = None,
    error_message: str | None = None,
    expected_lease_owner: str | None = None,
    expected_lease_token: str | None = None,
    expected_attempts: int | None = None,
    allowed_statuses: set[str] | None = None,
    require_expired_lease_if_running: bool = False,
    now: datetime | None = None,
) -> DocumentJobCallbackMessage | None:
    """在持久化序列化点内校验终态不可覆盖与租约 CAS 条件；条件不满足时返回 None。"""

    if target_status not in TERMINAL_CALLBACK_STATUSES:
        raise ValueError(f"非法 callback 终态: {target_status}")
    # 终态硬不变量：processed / failed / ignored 一经提交绝不可再被覆盖。
    if current.status in TERMINAL_CALLBACK_STATUSES:
        return None
    if allowed_statuses is not None and current.status not in allowed_statuses:
        return None
    if expected_lease_owner is not None and current.lease_owner != expected_lease_owner:
        return None
    if expected_lease_token is not None and current.lease_token != expected_lease_token:
        return None
    if expected_attempts is not None and current.attempts != expected_attempts:
        return None
    if require_expired_lease_if_running and current.status == "running":
        checked_at = _to_utc(now or updated_at)
        if current.lease_expires_at is not None and _to_utc(current.lease_expires_at) > checked_at:
            return None

    if target_status == "processed":
        patch = {
            "status": "processed",
            "lease_token": None,
            "updated_at": updated_at,
        }
    else:
        patch = {
            "status": target_status,
            "error_code": error_code,
            "error_message": error_message,
            "lease_owner": None,
            "lease_token": None,
            "leased_at": None,
            "lease_expires_at": None,
            "updated_at": updated_at,
        }
    return DocumentJobCallbackMessage.model_validate(
        current.model_copy(update=patch).model_dump(mode="python")
    )


def release_callback_message_lease_state(
    current: DocumentJobCallbackMessage,
    *,
    updated_at: datetime,
    expected_lease_owner: str | None = None,
    expected_lease_token: str | None = None,
    expected_attempts: int | None = None,
) -> DocumentJobCallbackMessage | None:
    """在持久化序列化点内按租约凭据将 running 态回调释放回可重放 pending，绝不触碰终态。"""

    if current.status != "running":
        return None
    if expected_lease_owner is not None and current.lease_owner != expected_lease_owner:
        return None
    if expected_lease_token is not None and current.lease_token != expected_lease_token:
        return None
    if expected_attempts is not None and current.attempts != expected_attempts:
        return None
    return DocumentJobCallbackMessage.model_validate(
        current.model_copy(
            update={
                "status": "pending",
                "lease_owner": None,
                "lease_token": None,
                "leased_at": None,
                "lease_expires_at": None,
                "updated_at": updated_at,
            }
        ).model_dump(mode="python")
    )
