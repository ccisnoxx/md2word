"""浏览器 HttpOnly 认证 Cookie 签发/清理与 Double-Submit + Origin CSRF 守卫。"""

from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from fastapi import Request, Response, status

from app.core.config import Settings
from app.core.errors import ApiError
from app.services.auth.rate_limit import is_trusted_proxy_peer


AUTH_ACCESS_COOKIE_PATH = "/api"
AUTH_REFRESH_COOKIE_PATH = "/api/v1/auth"
AUTH_CSRF_COOKIE_PATH = "/"
CSRF_HEADER_NAME = "X-CSRF-Token"

_SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_MIN_CSRF_TOKEN_LEN = 16
_MAX_CSRF_TOKEN_LEN = 256


def set_auth_cookies(
    response: Response,
    settings: Settings,
    *,
    access_token: str,
    refresh_token: str,
    csrf_token: str | None = None,
) -> str:
    """按最小作用域与安全属性写入 Access、Refresh 与 CSRF Cookie；关闭开关时不做写入。"""

    if not settings.auth_cookie_enabled:
        return ""
    csrf_value = csrf_token or secrets.token_urlsafe(32)
    secure = settings.effective_auth_cookie_secure
    samesite = settings.auth_cookie_samesite
    domain = settings.auth_cookie_domain.strip() or None
    refresh_max_age = settings.auth_refresh_token_expire_minutes * 60
    # Access JWT 载荷内 exp 仍严格保持 auth_cookie_access_token_expire_minutes（默认 30 分钟）；
    # Cookie 传输层 Max-Age 对齐刷新窗口，确保 30 分钟后浏览器仍携带已过期 Access Cookie，
    # 使全站所有路由统一返回 401 token_expired 触发前端单飞静默刷新，而非落入共享 Token 的 403/503 分支。
    response.set_cookie(
        key=settings.auth_access_cookie_name,
        value=access_token,
        max_age=refresh_max_age,
        path=AUTH_ACCESS_COOKIE_PATH,
        domain=domain,
        secure=secure,
        httponly=True,
        samesite=samesite,
    )
    response.set_cookie(
        key=settings.auth_refresh_cookie_name,
        value=refresh_token,
        max_age=refresh_max_age,
        path=AUTH_REFRESH_COOKIE_PATH,
        domain=domain,
        secure=secure,
        httponly=True,
        samesite=samesite,
    )
    response.set_cookie(
        key=settings.auth_csrf_cookie_name,
        value=csrf_value,
        max_age=refresh_max_age,
        path=AUTH_CSRF_COOKIE_PATH,
        domain=domain,
        secure=secure,
        httponly=False,
        samesite=samesite,
    )
    return csrf_value


def clear_auth_cookies(response: Response, settings: Settings) -> None:
    """按完全匹配的 path/domain/secure/samesite 清除全部 3 个认证相关 Cookie。"""

    secure = settings.effective_auth_cookie_secure
    samesite = settings.auth_cookie_samesite
    domain = settings.auth_cookie_domain.strip() or None
    response.delete_cookie(
        key=settings.auth_access_cookie_name,
        path=AUTH_ACCESS_COOKIE_PATH,
        domain=domain,
        secure=secure,
        httponly=True,
        samesite=samesite,
    )
    response.delete_cookie(
        key=settings.auth_refresh_cookie_name,
        path=AUTH_REFRESH_COOKIE_PATH,
        domain=domain,
        secure=secure,
        httponly=True,
        samesite=samesite,
    )
    response.delete_cookie(
        key=settings.auth_csrf_cookie_name,
        path=AUTH_CSRF_COOKIE_PATH,
        domain=domain,
        secure=secure,
        httponly=False,
        samesite=samesite,
    )


def has_csrf_cookie(request: Request, settings: Settings) -> bool:
    """判断请求是否携带非空 CSRF Cookie（用于识别浏览器会话态）。"""

    raw = request.cookies.get(settings.auth_csrf_cookie_name)
    return isinstance(raw, str) and bool(raw.strip())


def has_any_auth_cookie(request: Request, settings: Settings) -> bool:
    """判断请求是否携带任意已配置的认证或 CSRF Cookie。"""

    for name in (
        settings.auth_access_cookie_name,
        settings.auth_refresh_cookie_name,
        settings.auth_csrf_cookie_name,
    ):
        raw = request.cookies.get(name)
        if isinstance(raw, str) and raw.strip():
            return True
    return False


def verify_cookie_csrf(request: Request, settings: Settings) -> None:
    """对走 Cookie 鉴权的非安全 HTTP 写请求执行 Double-Submit Cookie 与 Origin/Referer 双重校验。"""

    if request.method.upper() in _SAFE_HTTP_METHODS:
        return

    cookie_csrf = request.cookies.get(settings.auth_csrf_cookie_name)
    header_csrf = request.headers.get(CSRF_HEADER_NAME)
    if not _is_valid_csrf_value(cookie_csrf) or not _is_valid_csrf_value(header_csrf):
        raise _csrf_error()
    assert cookie_csrf is not None and header_csrf is not None
    if not secrets.compare_digest(cookie_csrf.encode("ascii"), header_csrf.encode("ascii")):
        raise _csrf_error()

    # 若浏览器附带 Origin 或 Referer，必须命中当前有效源或配置的 CORS 白名单。
    origin_header = (request.headers.get("origin") or "").strip()
    referer_header = (request.headers.get("referer") or "").strip()
    if origin_header:
        if origin_header.lower() == "null":
            raise _csrf_error()
        normalized_origin = _normalize_origin(origin_header)
        if normalized_origin is None or normalized_origin not in _allowed_request_origins(request, settings):
            raise _csrf_error()
    elif referer_header:
        normalized_referer = _normalize_origin(referer_header)
        if normalized_referer is None or normalized_referer not in _allowed_request_origins(request, settings):
            raise _csrf_error()


def _is_valid_csrf_value(value: object) -> bool:
    return (
        isinstance(value, str)
        and _MIN_CSRF_TOKEN_LEN <= len(value) <= _MAX_CSRF_TOKEN_LEN
        and value.isascii()
        and value.strip() == value
    )


def _normalize_origin(raw: str) -> str | None:
    if not raw or not raw.isascii():
        return None
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    host = parsed.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _resolve_effective_scheme(request: Request, settings: Settings) -> str:
    """推导请求外部协议；仅当直连 peer 属于受信任反代时采信首跳 X-Forwarded-Proto。"""

    scheme = (request.url.scheme or "http").lower()
    trusted_proxies = settings.parsed_auth_login_trusted_proxies
    peer_host = request.client.host if request.client is not None else None
    if trusted_proxies and is_trusted_proxy_peer(peer_host, trusted_proxies):
        forwarded_proto = (request.headers.get("x-forwarded-proto") or "").strip()
        if forwarded_proto:
            first_proto = forwarded_proto.split(",", 1)[0].strip().lower()
            if first_proto in {"http", "https"}:
                return first_proto
    return scheme


def _allowed_request_origins(request: Request, settings: Settings) -> set[str]:
    allowed: set[str] = set()
    for configured in settings.cors_origins:
        normalized = _normalize_origin(configured)
        if normalized is not None:
            allowed.add(normalized)
    # 自身源结合 ASGI scheme 与受信任反代透传的 X-Forwarded-Proto，避免纯同源 HTTPS 反代误拒。
    host_header = (request.headers.get("host") or request.url.netloc or "").strip()
    scheme = _resolve_effective_scheme(request, settings)
    if host_header:
        own_origin = _normalize_origin(f"{scheme}://{host_header}")
        if own_origin is not None:
            allowed.add(own_origin)
    return allowed


def _csrf_error() -> ApiError:
    return ApiError(
        status.HTTP_403_FORBIDDEN,
        "csrf_failed",
        "CSRF 校验失败，请刷新页面后重试。",
    )
