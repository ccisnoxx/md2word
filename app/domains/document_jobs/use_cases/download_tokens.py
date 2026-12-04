"""临时下载令牌编解码：任务文件令牌与发布最终件令牌共用同一签名密钥。

令牌只证明“签发时已授权”；取件时调用方仍须按令牌声明重新校验文件合同。
各函数接收 settings 并在原有位置读取密钥：校验时先判定格式/过期再取密钥，密钥缺失（503）
不会掩盖非法令牌（403）。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.domains.document_jobs.views.quality_review import QualityChecksum, QualityId
from app.domains.resources.models import utc_now


def download_token_secret(settings: Settings) -> str:
    secret = settings.auth_jwt_secret_key.strip()
    if not secret:
        raise ApplicationError(
            "service_unavailable",
            "AUTH_JWT_SECRET_KEY 未配置，无法生成临时下载链接。",
        )
    return secret


def download_token_candidate_secrets(settings: Settings) -> tuple[str, ...]:
    """返回下载令牌验签候选密钥（主密钥优先，非空旧密钥用于零停机密钥轮换）。"""

    primary = download_token_secret(settings)
    previous = settings.auth_jwt_previous_secret_key.strip()
    if previous and previous != primary:
        return (primary, previous)
    return (primary,)


def build_file_download_token(
    settings: Settings,
    *,
    job_id: str,
    file_id: str,
    expires_at: datetime,
) -> str:
    secret = download_token_secret(settings)
    expires_ts = int(expires_at.timestamp())
    message = f"{job_id}:{file_id}:{expires_ts}"
    signature = hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{file_id}.{expires_ts}.{signature}"


def verify_file_download_token(settings: Settings, *, job_id: str, token: str) -> str:
    """校验任务文件令牌并返回其中的 file_id；支持双密钥轮换与非 ASCII 安全拒绝。"""

    if not isinstance(token, str) or not token.isascii():
        raise ApplicationError("forbidden", "下载链接无效。")
    parts = token.split(".")
    if len(parts) != 3:
        raise ApplicationError("forbidden", "下载链接无效。")
    file_id, raw_expires_ts, signature = parts
    try:
        expires_ts = int(raw_expires_ts)
    except ValueError as exc:
        raise ApplicationError("forbidden", "下载链接无效。") from exc
    if expires_ts < int(utc_now().timestamp()):
        raise ApplicationError("forbidden", "下载链接已过期。")
    message_bytes = f"{job_id}:{file_id}:{expires_ts}".encode("utf-8")
    signature_bytes = signature.encode("ascii")
    matched = False
    for secret in download_token_candidate_secrets(settings):
        expected_bytes = hmac.new(
            secret.encode("utf-8"),
            message_bytes,
            hashlib.sha256,
        ).hexdigest().encode("ascii")
        if hmac.compare_digest(signature_bytes, expected_bytes):
            matched = True
            break
    if not matched:
        raise ApplicationError("forbidden", "下载链接无效。")
    return file_id


class PublicationDownloadClaims(BaseModel):
    """用途与版本参与签名；字段严格限制，不能复用内部草稿 token。"""
    model_config = ConfigDict(extra="forbid", strict=True)
    purpose: Literal["publication_download/v1"] = "publication_download/v1"
    job_id: QualityId
    publication_id: QualityId
    result_file_id: QualityId
    result_sha256: QualityChecksum
    expires_ts: StrictInt = Field(gt=0)


def _encode_publication_download_token(claims: PublicationDownloadClaims, secret: str) -> str:
    message = json.dumps(claims.model_dump(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(message).decode("ascii").rstrip("=")
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def build_publication_download_token(settings: Settings, claims: PublicationDownloadClaims) -> str:
    return _encode_publication_download_token(claims, download_token_secret(settings))


def verify_publication_download_token(
    settings: Settings, *, job_id: str, publication_id: str, token: str,
) -> PublicationDownloadClaims:
    invalid = ApplicationError("forbidden", "最终件下载链接无效。", reason_code="publication_download_token_invalid")
    if not isinstance(token, str) or len(token) > 2048 or not token.isascii():
        raise invalid
    try:
        encoded, signature = token.split(".")
        message = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        signature_bytes = signature.encode("ascii")
        matched_secret: str | None = None
        for secret in download_token_candidate_secrets(settings):
            expected_bytes = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest().encode("ascii")
            if hmac.compare_digest(signature_bytes, expected_bytes):
                matched_secret = secret
                break
        if matched_secret is None:
            raise invalid
        claims = PublicationDownloadClaims.model_validate_json(message)
        if claims.job_id != job_id or claims.publication_id != publication_id:
            raise invalid
        canonical = _encode_publication_download_token(claims, matched_secret)
        if not hmac.compare_digest(token.encode("ascii"), canonical.encode("ascii")):
            raise invalid
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        raise invalid from None
    if claims.expires_ts <= utc_now().timestamp():
        raise ApplicationError("forbidden", "最终件下载链接已过期。", reason_code="publication_download_token_expired")
    return claims
