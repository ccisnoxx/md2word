from __future__ import annotations

# app/api/v1/routers/auth.py: 提供内部账号登录、当前用户查询、Cookie 会话刷新、登出与改密接口。

import logging

from fastapi import APIRouter, Depends, Header, Request, Response, status

from app.api.cookie_auth import (
    clear_auth_cookies,
    has_any_auth_cookie,
    set_auth_cookies,
    verify_cookie_csrf,
)
from app.api.dependencies import get_runtime, get_trace_id, require_current_user
from app.api.errors import api_error_response
from app.domains.audit.models import ActorContext
from app.domains.users.models import normalize_username
from app.core.errors import ApiError
from app.core.runtime import AppRuntime
from app.api.v1.routers.auth_schemas import (
    AuthChangePasswordRequest,
    AuthLoginRequest,
    AuthLogoutResponse,
    AuthTokenResponse,
    CurrentUserResponse,
)
from app.services.auth.service import AuthConfigurationError, InvalidCredentialsError, TokenValidationError
from app.services.auth.models import AuthenticatedUser
from app.services.auth.permissions import permissions_for_role
from app.services.auth.rate_limit import resolve_login_client_ip, sanitize_log_identifier


router = APIRouter(prefix="/auth", tags=["auth"])


def _roles_for_user(user: AuthenticatedUser) -> list[str]:
    return [user.role]


def _permissions_for_user(user: AuthenticatedUser) -> list[str]:
    return permissions_for_role(user.role)


@router.post("/login", response_model=AuthTokenResponse)
def login(
    request: AuthLoginRequest,
    http_request: Request,
    response: Response,
    runtime: AppRuntime = Depends(get_runtime),
    trace_id: str = Depends(get_trace_id),
) -> AuthTokenResponse:
    limiter = runtime.login_rate_limiter
    peer_ip = (http_request.client.host if http_request.client is not None else None) or "unknown"
    forwarded_for = ", ".join(http_request.headers.getlist("x-forwarded-for")) or None
    client_ip, warn_untrusted_proxy = resolve_login_client_ip(
        peer_ip,
        forwarded_for,
        runtime.settings.parsed_auth_login_trusted_proxies,
    )
    safe_username = sanitize_log_identifier(normalize_username(request.username))
    if warn_untrusted_proxy:
        logging.getLogger("business").warning(
            "auth.login untrusted_private_proxy trace_id=%s peer_ip=%s hint=%s",
            trace_id,
            sanitize_log_identifier(peer_ip),
            "configure_MD2WORD_FORWARDED_ALLOW_IPS_or_AUTH_LOGIN_TRUSTED_PROXIES",
        )
    if limiter is not None:
        retry_after = limiter.check_allowed(client_ip, request.username)
        if retry_after is not None:
            logging.getLogger("business").warning(
                "auth.login rate_limited trace_id=%s client_ip=%s username=%s retry_after=%s",
                trace_id,
                sanitize_log_identifier(client_ip),
                safe_username,
                retry_after,
            )
            raise ApiError(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "rate_limited",
                "登录失败次数过多，请稍后重试。",
                headers={"Retry-After": str(retry_after)},
            )
    try:
        user = runtime.auth_service.authenticate(request.username, request.password)
        token = runtime.auth_service.issue_access_token(user)
    except AuthConfigurationError as exc:
        raise ApiError(status.HTTP_503_SERVICE_UNAVAILABLE, "auth_unconfigured", str(exc)) from exc
    except InvalidCredentialsError as exc:
        if limiter is not None:
            limiter.record_failure(client_ip, request.username)
        raise ApiError(status.HTTP_401_UNAUTHORIZED, "invalid_credentials", str(exc)) from exc

    if limiter is not None:
        limiter.clear_account_failures(client_ip, request.username)

    runtime.audit_service.record(
        actor=ActorContext(actor_id=user.id, actor_role=user.role, source="jwt"),
        action="auth.login",
        target_type="user",
        target_id=user.id,
        trace_id=trace_id,
    )
    if runtime.settings.auth_cookie_enabled:
        cookie_access = runtime.auth_service.issue_access_token(
            user,
            expire_minutes=runtime.settings.auth_cookie_access_token_expire_minutes,
        )
        refresh_token = runtime.auth_service.issue_refresh_token(user)
        set_auth_cookies(
            response,
            runtime.settings,
            access_token=cookie_access.access_token,
            refresh_token=refresh_token.access_token,
        )
    return AuthTokenResponse(
        access_token=token.access_token,
        expires_in=token.expires_in_seconds,
        role=user.role,
        roles=_roles_for_user(user),
        permissions=_permissions_for_user(user),
        user_id=user.id,
        username=user.username,
        tenant_id=user.tenant_id,
        company_id=user.company_id,
        department_id=user.department_id,
    )


def _to_current_user_response(user: AuthenticatedUser) -> CurrentUserResponse:
    return CurrentUserResponse(
        id=user.id,
        username=user.username,
        role=user.role,
        roles=_roles_for_user(user),
        permissions=_permissions_for_user(user),
        tenant_id=user.tenant_id,
        company_id=user.company_id,
        department_id=user.department_id,
        display_name=user.display_name,
    )


@router.get("/me", response_model=CurrentUserResponse)
def get_current_user(user: AuthenticatedUser = Depends(require_current_user)) -> CurrentUserResponse:
    return _to_current_user_response(user)


@router.post("/refresh", response_model=CurrentUserResponse)
def refresh_session(
    http_request: Request,
    response: Response,
    runtime: AppRuntime = Depends(get_runtime),
) -> CurrentUserResponse | Response:
    """使用 HttpOnly Refresh Cookie + CSRF 静默轮换会话 Cookie；响应体不暴露任何明文 Token。"""

    if not runtime.settings.auth_cookie_enabled:
        raise ApiError(status.HTTP_404_NOT_FOUND, "not_found", "Cookie 会话刷新未启用。")
    verify_cookie_csrf(http_request, runtime.settings)

    raw_refresh = (http_request.cookies.get(runtime.settings.auth_refresh_cookie_name) or "").strip()
    if not raw_refresh:
        error_response = api_error_response(
            http_request,
            status.HTTP_401_UNAUTHORIZED,
            "unauthorized",
            "缺少刷新会话凭据。",
        )
        clear_auth_cookies(error_response, runtime.settings)
        return error_response

    try:
        user = runtime.auth_service.authenticate_refresh_token(raw_refresh)
    except AuthConfigurationError as exc:
        raise ApiError(status.HTTP_503_SERVICE_UNAVAILABLE, "auth_unconfigured", str(exc)) from exc
    except TokenValidationError as exc:
        error_code = "token_expired" if exc.code == "token_expired" else "invalid_token"
        error_response = api_error_response(
            http_request,
            status.HTTP_401_UNAUTHORIZED,
            error_code,
            exc.message,
        )
        clear_auth_cookies(error_response, runtime.settings)
        return error_response

    cookie_access = runtime.auth_service.issue_access_token(
        user,
        expire_minutes=runtime.settings.auth_cookie_access_token_expire_minutes,
    )
    next_refresh = runtime.auth_service.issue_refresh_token(user)
    set_auth_cookies(
        response,
        runtime.settings,
        access_token=cookie_access.access_token,
        refresh_token=next_refresh.access_token,
    )
    return _to_current_user_response(user)


@router.post("/logout", response_model=AuthLogoutResponse)
def logout(
    http_request: Request,
    response: Response,
    authorization: str | None = Header(default=None, alias="Authorization"),
    runtime: AppRuntime = Depends(get_runtime),
    trace_id: str = Depends(get_trace_id),
) -> AuthLogoutResponse:
    """清理浏览器端全部认证 Cookie 并尽力记录登出审计；Cookie 态写请求须先通过 CSRF 校验。"""

    bearer_user = _resolve_bearer_logout_actor(authorization, runtime)
    has_valid_bearer = bearer_user is not None
    if not has_valid_bearer and runtime.settings.auth_cookie_enabled and has_any_auth_cookie(http_request, runtime.settings):
        verify_cookie_csrf(http_request, runtime.settings)

    user = bearer_user if has_valid_bearer else _resolve_cookie_logout_actor(http_request, runtime)
    if user is not None:
        runtime.audit_service.record(
            actor=ActorContext(actor_id=user.id, actor_role=user.role, source="jwt"),
            action="auth.logout",
            target_type="user",
            target_id=user.id,
            trace_id=trace_id,
        )
    if runtime.settings.auth_cookie_enabled:
        clear_auth_cookies(response, runtime.settings)
    return AuthLogoutResponse(status="ok")


def _resolve_bearer_logout_actor(
    authorization: str | None,
    runtime: AppRuntime,
) -> AuthenticatedUser | None:
    """登出路径尽力校验 Bearer 令牌以区分 CLI 免 CSRF 通道；无效或过期时不抛错。"""

    if not authorization or not authorization.strip():
        return None
    scheme, _, token = authorization.strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    try:
        return runtime.auth_service.authenticate_bearer_token(token.strip())
    except (AuthConfigurationError, TokenValidationError):
        return None


def _resolve_cookie_logout_actor(
    http_request: Request,
    runtime: AppRuntime,
) -> AuthenticatedUser | None:
    """在 CSRF 校验通过后，尽力从 Access/Refresh Cookie 识别当前用户以写入登出审计。"""

    if not runtime.settings.auth_cookie_enabled:
        return None
    access_cookie = (http_request.cookies.get(runtime.settings.auth_access_cookie_name) or "").strip()
    if access_cookie:
        try:
            return runtime.auth_service.authenticate_bearer_token(access_cookie)
        except (AuthConfigurationError, TokenValidationError):
            pass
    refresh_cookie = (http_request.cookies.get(runtime.settings.auth_refresh_cookie_name) or "").strip()
    if refresh_cookie:
        try:
            return runtime.auth_service.authenticate_refresh_token(refresh_cookie)
        except (AuthConfigurationError, TokenValidationError):
            pass
    return None


@router.post("/change-password", response_model=CurrentUserResponse)
def change_password(
    request: AuthChangePasswordRequest,
    response: Response,
    runtime: AppRuntime = Depends(get_runtime),
    trace_id: str = Depends(get_trace_id),
    user: AuthenticatedUser = Depends(require_current_user),
) -> CurrentUserResponse:
    updated = runtime.internal_user_management_service.change_password(
        user.id,
        current_password=request.current_password,
        new_password=request.new_password,
    )
    runtime.audit_service.record(
        actor=ActorContext(actor_id=user.id, actor_role=user.role, source="jwt"),
        action="auth.change_password",
        target_type="user",
        target_id=user.id,
        trace_id=trace_id,
        details={"password_changed": True},
    )
    # 改密后递增了 token_version，同步清除浏览器端既有会话 Cookie，引导重新登录。
    if runtime.settings.auth_cookie_enabled:
        clear_auth_cookies(response, runtime.settings)
    authenticated_user = runtime.auth_service.authenticate(updated.username, request.new_password)
    return _to_current_user_response(authenticated_user)
