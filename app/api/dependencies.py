from __future__ import annotations

# app/api/dependencies.py: 提供 FastAPI 运行时、trace 和访问控制依赖。

import secrets

from fastapi import Depends, Header, Request, status

from app.api.cookie_auth import has_csrf_cookie, verify_cookie_csrf
from app.domains.audit.models import ActorContext
from app.services.auth.models import AuthenticatedUser
from app.core.errors import ApiError
from app.core.runtime import AppRuntime
from app.services.auth.service import AuthConfigurationError, TokenValidationError


def _get_request(request: Request) -> Request:
    """以子依赖提供 Request，兼顾 FastAPI 注入与单测中无 request 的直接 Python 调用。"""

    return request


def _as_request(value: Request | None) -> Request | None:
    return value if isinstance(value, Request) else None


def get_runtime(request: Request) -> AppRuntime:
    return request.app.state.runtime


def get_trace_id(request: Request) -> str:
    return str(getattr(request.state, "trace_id", ""))


def require_jobs_access(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_jobs_token: str | None = Header(default=None, alias="X-Jobs-Token"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    request: Request | None = Depends(_get_request),
) -> None:
    require_jobs_actor(runtime, authorization, x_jobs_token, x_admin_token, None, request=request)


def require_jobs_actor(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_jobs_token: str | None = Header(default=None, alias="X-Jobs-Token"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
    request: Request | None = Depends(_get_request),
) -> ActorContext:
    resolved_request = _as_request(request)
    jwt_user = _optional_jwt_user(runtime, authorization, resolved_request)
    if jwt_user is not None:
        return _actor_from_user(jwt_user)

    mode = runtime.settings.jobs_access_mode
    if mode == "open":
        return ActorContext(actor_id=None, actor_role="anonymous", source="open")
    if mode == "token":
        if _normalize_optional_text(x_jobs_token) is None:
            _raise_cookie_session_missing_if_browser_hint(runtime, resolved_request)
        if not runtime.settings.jobs_access_token:
            raise ApiError(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "service_unavailable",
                "JOBS_ACCESS_TOKEN 未配置，jobs token 模式不可用。",
            )
        if not _constant_time_token_matches(x_jobs_token, runtime.settings.jobs_access_token):
            raise ApiError(
                status.HTTP_403_FORBIDDEN,
                "forbidden",
                "jobs token 校验失败。",
            )
        return ActorContext(
            actor_id="jobs-client",
            actor_role="jobs",
            source="jobs_token",
            claimed_actor_id=_sanitize_claimed_actor_id(x_actor_id),
        )
    return require_admin_actor(runtime, None, x_admin_token, x_actor_id, request=resolved_request)


def require_job_ops_access(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_jobs_token: str | None = Header(default=None, alias="X-Jobs-Token"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    request: Request | None = Depends(_get_request),
) -> None:
    require_job_ops_actor(runtime, authorization, x_jobs_token, x_admin_token, None, request=request)


def require_job_ops_actor(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_jobs_token: str | None = Header(default=None, alias="X-Jobs-Token"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
    request: Request | None = Depends(_get_request),
) -> ActorContext:
    resolved_request = _as_request(request)
    if runtime.settings.jobs_ops_access_mode == "jobs":
        return require_jobs_actor(runtime, authorization, x_jobs_token, x_admin_token, x_actor_id, request=resolved_request)
    return require_admin_actor(runtime, authorization, x_admin_token, x_actor_id, request=resolved_request)


def require_admin_access(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    request: Request | None = Depends(_get_request),
) -> None:
    require_admin_actor(runtime, authorization, x_admin_token, None, request=request)


def require_authenticated_or_admin_access(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    request: Request | None = Depends(_get_request),
) -> None:
    """允许内部用户 JWT（Bearer 或 HttpOnly Cookie）或 legacy admin token 读取治理资源，禁止匿名访问。"""

    resolved_request = _as_request(request)
    if _optional_jwt_user(runtime, authorization, resolved_request) is not None:
        return
    require_admin_actor(runtime, None, x_admin_token, None, request=resolved_request)


def require_admin_actor(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
    request: Request | None = Depends(_get_request),
) -> ActorContext:
    resolved_request = _as_request(request)
    jwt_user = _optional_jwt_user(runtime, authorization, resolved_request)
    if jwt_user is not None:
        if jwt_user.role != "admin":
            raise ApiError(
                status.HTTP_403_FORBIDDEN,
                "role_forbidden",
                "当前角色无权限执行该操作。",
            )
        return _actor_from_user(jwt_user)

    if _normalize_optional_text(x_admin_token) is None:
        _raise_cookie_session_missing_if_browser_hint(runtime, resolved_request)
    if not runtime.settings.admin_token:
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "service_unavailable",
            "ADMIN_TOKEN 未配置，管理接口不可用。",
        )
    if not _constant_time_token_matches(x_admin_token, runtime.settings.admin_token):
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            "forbidden",
            "admin token 校验失败。",
        )
    return ActorContext(
        actor_id="admin",
        actor_role="admin",
        source="admin_token",
        claimed_actor_id=_sanitize_claimed_actor_id(x_actor_id),
    )


def require_admin_user_or_token_actor(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
    request: Request | None = Depends(_get_request),
) -> ActorContext:
    """允许 admin JWT（Bearer 或 HttpOnly Cookie）或 legacy X-Admin-Token，并保留缺失凭据的 401 边界。"""

    resolved_request = _as_request(request)
    if _normalize_optional_text(authorization) is not None:
        return require_admin_actor(runtime, authorization, None, x_actor_id, request=resolved_request)
    if _has_access_cookie(runtime, resolved_request):
        return require_admin_actor(runtime, None, None, x_actor_id, request=resolved_request)
    if _normalize_optional_text(x_admin_token) is not None:
        return require_admin_actor(runtime, None, x_admin_token, x_actor_id, request=resolved_request)
    _raise_cookie_session_missing_if_browser_hint(runtime, resolved_request)
    raise ApiError(status.HTTP_401_UNAUTHORIZED, "unauthorized", "缺少认证凭据（Bearer token、会话 Cookie 或 X-Admin-Token）。")


def require_current_user(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    request: Request | None = Depends(_get_request),
) -> AuthenticatedUser:
    """要求内部用户 JWT（优先 Bearer，其次 HttpOnly Access Cookie），并返回当前内部用户。"""

    return _required_jwt_user(runtime, authorization, _as_request(request))


def require_current_user_or_admin_token_user(
    runtime: AppRuntime = Depends(get_runtime),
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    x_actor_id: str | None = Header(default=None, alias="X-Actor-Id"),
    request: Request | None = Depends(_get_request),
) -> AuthenticatedUser:
    """允许内部用户 JWT（Bearer 或 HttpOnly Cookie）或 legacy admin token 读取用户形态的只读摘要。"""

    resolved_request = _as_request(request)
    jwt_user = _optional_jwt_user(runtime, authorization, resolved_request)
    if jwt_user is not None:
        return jwt_user

    require_admin_user_or_token_actor(runtime, None, x_admin_token, x_actor_id, request=resolved_request)
    return AuthenticatedUser(
        id="admin",
        username="admin",
        role="admin",
        tenant_id="default",
        company_id="default",
        token_scopes=["admin_token"],
    )


def require_admin_user(
    user: AuthenticatedUser = Depends(require_current_user),
) -> AuthenticatedUser:
    """要求当前 JWT 用户是 admin。"""

    if user.role != "admin":
        raise ApiError(
            status.HTTP_403_FORBIDDEN,
            "role_forbidden",
            "当前角色无权限执行该操作。",
        )
    return user


def _constant_time_token_matches(provided: str | None, expected: str) -> bool:
    """使用 UTF-8 字节级常量时间比较共享 Token，避免时序侧信道及非 ASCII header 触发 TypeError。"""

    if not isinstance(provided, str) or not provided or not expected:
        return False
    return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _sanitize_claimed_actor_id(value: str | None) -> str | None:
    """清洗客户端自报的 X-Actor-Id（去控制字符并截断至 64 字符），仅作非权威审计标签。"""

    normalized = _normalize_optional_text(value)
    if normalized is None:
        return None
    cleaned = "".join(ch for ch in normalized if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not cleaned:
        return None
    return cleaned[:64]


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def _has_access_cookie(runtime: AppRuntime, request: Request | None) -> bool:
    if request is None or not runtime.settings.auth_cookie_enabled:
        return False
    return _normalize_optional_text(request.cookies.get(runtime.settings.auth_access_cookie_name)) is not None


def _raise_cookie_session_missing_if_browser_hint(
    runtime: AppRuntime,
    request: Request | None,
) -> None:
    """浏览器保留 CSRF Cookie 但缺少 Access Cookie 且未携带共享密钥时，返回 401 以触发静默刷新而非落入 403/503。"""

    if request is None or not runtime.settings.auth_cookie_enabled:
        return
    if not has_csrf_cookie(request, runtime.settings):
        return
    verify_cookie_csrf(request, runtime.settings)
    raise ApiError(
        status.HTTP_401_UNAUTHORIZED,
        "unauthorized",
        "登录会话已失效，请重新登录。",
    )


def _optional_jwt_user(
    runtime: AppRuntime,
    authorization: str | None,
    request: Request | None = None,
) -> AuthenticatedUser | None:
    # 存在 Authorization 头时严格走 Bearer 校验且免检 CSRF，绝不静默降级到 Cookie。
    if _normalize_optional_text(authorization) is not None:
        token = _extract_bearer_token(authorization, required=True)
        assert token is not None
        return _validate_token(runtime, token)
    if request is not None and runtime.settings.auth_cookie_enabled:
        cookie_token = _normalize_optional_text(request.cookies.get(runtime.settings.auth_access_cookie_name))
        if cookie_token is not None:
            verify_cookie_csrf(request, runtime.settings)
            return _validate_token(runtime, cookie_token)
    return None


def _required_jwt_user(
    runtime: AppRuntime,
    authorization: str | None,
    request: Request | None = None,
) -> AuthenticatedUser:
    user = _optional_jwt_user(runtime, authorization, request)
    if user is None:
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "unauthorized", "缺少认证凭据（Bearer token 或会话 Cookie）。")
    return user


def _extract_bearer_token(authorization: str | None, *, required: bool) -> str | None:
    normalized = _normalize_optional_text(authorization)
    if normalized is None:
        if required:
            raise ApiError(status.HTTP_401_UNAUTHORIZED, "unauthorized", "缺少 Bearer token。")
        return None
    scheme, _, token = normalized.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "invalid_token", "Authorization 必须使用 Bearer token。")
    return token.strip()


def _validate_token(runtime: AppRuntime, token: str) -> AuthenticatedUser:
    try:
        return runtime.auth_service.authenticate_bearer_token(token)
    except AuthConfigurationError as exc:
        raise ApiError(status.HTTP_503_SERVICE_UNAVAILABLE, "auth_unconfigured", str(exc)) from exc
    except TokenValidationError as exc:
        error_code = "token_expired" if exc.code == "token_expired" else "invalid_token"
        raise ApiError(status.HTTP_401_UNAUTHORIZED, error_code, exc.message) from exc


def _actor_from_user(user: AuthenticatedUser) -> ActorContext:
    return ActorContext(
        actor_id=user.id,
        actor_role=user.role,
        source="jwt",
    )
