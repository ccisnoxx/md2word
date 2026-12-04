from __future__ import annotations

# app/services/auth/service.py: 提供最小内部账号校验、密码哈希和 HS256 JWT 签发/校验。

import base64
from functools import lru_cache
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from app.domains.users.models import InternalUserRecord, normalize_username, utc_now
from app.domains.users.repository import InternalUserRepositoryProtocol
from app.services.auth.models import AuthenticatedUser
from app.services.auth.permissions import permissions_for_role
from app.core.config import Settings


class AuthConfigurationError(RuntimeError):
    """鉴权配置缺失或不可解析。"""


class InvalidCredentialsError(RuntimeError):
    """用户名或密码无效。"""


class TokenValidationError(RuntimeError):
    """JWT 无效、过期或对应账号不可用。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class IssuedToken:
    access_token: str
    expires_at: datetime

    @property
    def expires_in_seconds(self) -> int:
        return max(0, int((self.expires_at - _utc_now()).total_seconds()))


def hash_password(password: str, *, salt: str | None = None, iterations: int = 260_000) -> str:
    """生成可放入内部账号 JSON 文件的 PBKDF2-SHA256 密码哈希。"""

    if not password:
        raise ValueError("password 不能为空。")
    resolved_salt = salt or secrets.token_urlsafe(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        resolved_salt.encode("utf-8"),
        iterations,
    )
    return f"pbkdf2_sha256${iterations}${resolved_salt}${_b64url_encode(digest)}"


@lru_cache(maxsize=1)
def _dummy_password_hash() -> str:
    """按默认迭代次数懒生成固定虚拟 PBKDF2-SHA256 哈希，用于账号不存在时的等成本校验。"""

    return hash_password("md2word-timing-equalization-dummy", salt="md2word-fixed-dummy-salt-v1", iterations=260_000)


def verify_password(password: str, password_hash: str) -> bool:
    """校验 PBKDF2-SHA256 密码哈希；空密码同样执行等成本哈希并恒返回 False，避免抛出 ValueError。"""

    try:
        scheme, iterations_text, salt, expected_digest = password_hash.split("$", 3)
        iterations = int(iterations_text)
    except ValueError:
        return False
    if scheme != "pbkdf2_sha256" or iterations <= 0:
        return False
    if not password:
        hashlib.pbkdf2_hmac("sha256", b"", salt.encode("utf-8"), iterations)
        return False
    actual_hash = hash_password(password, salt=salt, iterations=iterations)
    actual_digest = actual_hash.rsplit("$", 1)[-1]
    return hmac.compare_digest(actual_digest.encode("utf-8"), expected_digest.encode("utf-8"))


class AuthService:
    """认证受管内部用户，并签发 HS256 JWT 访问令牌。"""

    def __init__(self, settings: Settings, user_repository: InternalUserRepositoryProtocol) -> None:
        self.settings = settings
        self.user_repository = user_repository

    def authenticate(self, username: str, password: str) -> AuthenticatedUser:
        """校验用户名密码，成功后返回不含密码哈希的用户上下文。"""

        self._ensure_auth_configured()
        normalized_username = normalize_username(username)
        user = self.user_repository.get_internal_user_by_username(normalized_username)
        if user is None:
            # 账号不存在时同样执行一次完整 PBKDF2 校验，降低用户名枚举时序差异。
            verify_password(password, _dummy_password_hash())
            raise InvalidCredentialsError("用户名或密码错误。")
        password_ok = verify_password(password, user.password_hash)
        if user.status != "active" or not password_ok:
            raise InvalidCredentialsError("用户名或密码错误。")
        return self._to_authenticated_user(user)

    def issue_access_token(
        self,
        user: AuthenticatedUser,
        *,
        expire_minutes: int | None = None,
    ) -> IssuedToken:
        """为已认证用户签发访问 token（typ=access）；可单独指定浏览器短期 Cookie 有效期。"""

        secret = self._require_jwt_secret()
        ttl_minutes = (
            self.settings.auth_access_token_expire_minutes
            if expire_minutes is None
            else expire_minutes
        )
        issued_at = _utc_now()
        expires_at = issued_at + timedelta(minutes=ttl_minutes)
        payload = {
            "iss": self.settings.auth_jwt_issuer,
            "aud": self.settings.auth_jwt_audience,
            "jti": uuid4().hex,
            "typ": "access",
            "sub": user.id,
            "username": user.username,
            "role": user.role,
            "tenant_id": user.tenant_id,
            "company_id": user.company_id,
            "department_id": user.department_id,
            "token_version": user.token_version,
            "iat": int(issued_at.timestamp()),
            "exp": int(expires_at.timestamp()),
        }
        return IssuedToken(
            access_token=self._encode_jwt(payload, secret),
            expires_at=expires_at,
        )

    def issue_refresh_token(self, user: AuthenticatedUser) -> IssuedToken:
        """为已认证用户签发无状态刷新 token（typ=refresh，绑定当前 token_version）。"""

        secret = self._require_jwt_secret()
        issued_at = _utc_now()
        expires_at = issued_at + timedelta(minutes=self.settings.auth_refresh_token_expire_minutes)
        payload = {
            "iss": self.settings.auth_jwt_issuer,
            "aud": self.settings.auth_jwt_audience,
            "jti": uuid4().hex,
            "typ": "refresh",
            "sub": user.id,
            "token_version": user.token_version,
            "iat": int(issued_at.timestamp()),
            "exp": int(expires_at.timestamp()),
        }
        return IssuedToken(
            access_token=self._encode_jwt(payload, secret),
            expires_at=expires_at,
        )

    def authenticate_bearer_token(self, token: str) -> AuthenticatedUser:
        """校验访问 token（兼容 Bearer 与 HttpOnly Access Cookie），拒绝 refresh token 混用。"""

        payload = self._decode_jwt(token)
        token_type = payload.get("typ")
        if token_type is not None and token_type != "access":
            raise TokenValidationError("invalid_token", "token 类型无效。")
        return self._resolve_active_user_from_payload(payload)

    def authenticate_refresh_token(self, token: str) -> AuthenticatedUser:
        """校验刷新 token：强制要求 typ=refresh 并实时核验账号状态与 token_version。"""

        payload = self._decode_jwt(token)
        if payload.get("typ") != "refresh":
            raise TokenValidationError("invalid_token", "刷新 token 类型无效。")
        return self._resolve_active_user_from_payload(payload)

    def _resolve_active_user_from_payload(self, payload: dict[str, Any]) -> AuthenticatedUser:
        user_id = str(payload.get("sub") or "")
        token_version = payload.get("token_version")
        if type(token_version) is not int:
            raise TokenValidationError("invalid_token", "token 缺少版本信息。")
        user = self.user_repository.get_internal_user(user_id)
        if user is None or user.status != "active":
            raise TokenValidationError("invalid_token", "token 对应账号不存在或已禁用。")
        if user.token_version != token_version:
            raise TokenValidationError("invalid_token", "token 已失效。")
        return self._to_authenticated_user(user)

    def _ensure_auth_configured(self) -> None:
        self._require_jwt_secret()
        if self.user_repository.count_internal_users() == 0:
            raise AuthConfigurationError(
                "托管内部用户仓库为空，且 AUTH_INTERNAL_USERS_FILE/AUTH_INTERNAL_USERS_JSON 未导入。"
            )

    def _require_jwt_secret(self) -> str:
        secret = self.settings.auth_jwt_secret_key.strip()
        if not secret:
            raise AuthConfigurationError("AUTH_JWT_SECRET_KEY 未配置，JWT 鉴权不可用。")
        return secret

    def _candidate_jwt_secrets(self) -> tuple[str, ...]:
        """返回按优先级排列的验签密钥：主密钥优先，非空旧密钥用于零停机平滑轮换。"""

        primary = self._require_jwt_secret()
        previous = self.settings.auth_jwt_previous_secret_key.strip()
        if previous and previous != primary:
            return (primary, previous)
        return (primary,)

    def _encode_jwt(self, payload: dict[str, Any], secret: str) -> str:
        header = {"alg": self.settings.auth_jwt_algorithm, "typ": "JWT"}
        encoded_header = _b64url_encode(json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        encoded_payload = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        signing_input = f"{encoded_header}.{encoded_payload}"
        signature = hmac.new(secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
        return f"{signing_input}.{_b64url_encode(signature)}"

    def _decode_jwt(self, token: str) -> dict[str, Any]:
        candidate_secrets = self._candidate_jwt_secrets()
        # JWT 紧凑序列化仅允许纯 ASCII；前置校验避免非 ASCII 在 encode("ascii") 或 compare_digest 抛 500。
        if not isinstance(token, str) or not token or not token.isascii():
            raise TokenValidationError("invalid_token", "token 格式无效。")
        parts = token.split(".")
        if len(parts) != 3 or not all(parts):
            raise TokenValidationError("invalid_token", "token 格式无效。")
        encoded_header, encoded_payload, encoded_signature = parts
        signing_input_bytes = f"{encoded_header}.{encoded_payload}".encode("ascii")
        encoded_signature_bytes = encoded_signature.encode("ascii")
        signature_matched = False
        for secret in candidate_secrets:
            expected_signature_bytes = _b64url_encode(
                hmac.new(secret.encode("utf-8"), signing_input_bytes, hashlib.sha256).digest()
            ).encode("ascii")
            if hmac.compare_digest(encoded_signature_bytes, expected_signature_bytes):
                signature_matched = True
                break
        if not signature_matched:
            raise TokenValidationError("invalid_token", "token 签名无效。")
        try:
            header = json.loads(_b64url_decode(encoded_header))
            payload = json.loads(_b64url_decode(encoded_payload))
        except (ValueError, json.JSONDecodeError) as exc:
            raise TokenValidationError("invalid_token", "token 内容无效。") from exc
        if not isinstance(header, dict) or not isinstance(payload, dict):
            raise TokenValidationError("invalid_token", "token 内容无效。")
        if header.get("alg") != self.settings.auth_jwt_algorithm:
            raise TokenValidationError("invalid_token", "token 签名算法无效。")
        if "iss" in payload:
            if not isinstance(payload["iss"], str) or payload["iss"] != self.settings.auth_jwt_issuer:
                raise TokenValidationError("invalid_token", "token 签发者无效。")
        elif self.settings.auth_jwt_require_iss_aud:
            raise TokenValidationError("invalid_token", "token 缺少签发者声明。")
        if "aud" in payload:
            if not isinstance(payload["aud"], str) or payload["aud"] != self.settings.auth_jwt_audience:
                raise TokenValidationError("invalid_token", "token 受众无效。")
        elif self.settings.auth_jwt_require_iss_aud:
            raise TokenValidationError("invalid_token", "token 缺少受众声明。")
        expires_at = payload.get("exp")
        if type(expires_at) is not int:
            raise TokenValidationError("invalid_token", "token 缺少过期时间。")
        if expires_at <= int(_utc_now().timestamp()):
            raise TokenValidationError("token_expired", "token 已过期。")
        return payload

    def bootstrap_repository_from_config_if_empty(self) -> None:
        """锁内重新判空，并把首次配置作为一个完整批次提交。"""

        if self.user_repository.count_internal_users() > 0:
            return
        raw_users_json, source_label = self._read_users_config()
        if not raw_users_json.strip():
            return
        users = self._load_configured_users(raw_users_json, source_label)
        with self.user_repository.write_session() as writer:
            if writer.count_internal_users() > 0:
                return
            for user in users:
                writer.save_internal_user(user)

    def _read_users_config(self) -> tuple[str, str]:
        """从 Settings 读取内部账号 JSON 文本，并把文件读取错误转成鉴权配置错误。"""

        try:
            return self.settings.read_auth_internal_users_json(), self.settings.auth_internal_users_source_label
        except OSError as exc:
            raise AuthConfigurationError(f"AUTH_INTERNAL_USERS_FILE 无法读取: {self.settings.auth_internal_users_file}") from exc

    def _load_configured_users(self, raw_users_json: str, source_label: str) -> list[InternalUserRecord]:
        """把旧配置解析成受管用户记录，保留原字段与校验规则。"""

        raw_text = raw_users_json.strip()
        if not raw_text:
            return []
        try:
            decoded = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise AuthConfigurationError(f"{source_label} 不是合法 JSON。") from exc
        raw_users = decoded.get("users") if isinstance(decoded, dict) else decoded
        if not isinstance(raw_users, list):
            raise AuthConfigurationError(f"{source_label} 必须是用户数组或包含 users 数组。")
        users_by_username: dict[str, InternalUserRecord] = {}
        now = utc_now()
        for raw_user in raw_users:
            try:
                user = InternalUserRecord.model_validate(raw_user)
            except ValidationError as exc:
                raise AuthConfigurationError(f"{source_label} 用户配置无效: {exc}") from exc
            username_key = normalize_username(user.username)
            if username_key in users_by_username:
                raise AuthConfigurationError(f"{source_label} 用户名重复: {user.username}")
            user.created_at = user.created_at or now
            user.updated_at = user.updated_at or now
            user.created_by = user.created_by or "config_bootstrap"
            user.updated_by = user.updated_by or "config_bootstrap"
            users_by_username[username_key] = user
        return list(users_by_username.values())

    def _to_authenticated_user(self, user: InternalUserRecord) -> AuthenticatedUser:
        return AuthenticatedUser(
            id=user.id,
            username=user.username,
            role=user.role,
            tenant_id=user.tenant_id,
            company_id=user.company_id,
            department_id=user.department_id,
            display_name=user.display_name,
            token_version=user.token_version,
            token_scopes=permissions_for_role(user.role),
        )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(f"{data}{padding}".encode("ascii"))
