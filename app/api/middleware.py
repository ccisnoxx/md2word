from __future__ import annotations

# app/api/middleware.py: HTTP 层的 trace_id 校验、全局安全响应头、纯 ASGI 请求体上限与访问/异常日志中间件。

from collections.abc import MutableMapping
import logging
import re
import time
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import Settings

_TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_BODY_ENFORCED_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_PROXY_UPLOAD_CONTENT_RE = re.compile(r"^/api/v1/files/[^/]+/content/?$")
_TEMPLATE_CREATE_OR_VERSION_RE = re.compile(r"^/api/v1/templates(?:/[^/]+/versions)?/?$")
_TEMPLATE_REPLACE_FILE_RE = re.compile(r"^/api/v1/templates/[^/]+/file/?$")
_TERM_IMPORT_RE = re.compile(
    r"^/api/v1/(?:term-rules/import(?:/validate)?|(?:term-rule-sets|translation-term-sets)/[^/]+/import)/?$"
)
_MINERU_CALLBACK_RE = re.compile(r"^/api/v1/mineru-callbacks/result/?$")
_API_DOCS_PATHS = frozenset({"/docs", "/redoc", "/docs/oauth2-redirect"})
_TEMPLATE_MULTIPART_OVERHEAD_BYTES = 1024 * 1024
_IMPORT_MIN_BODY_LIMIT_BYTES = 4 * 1024 * 1024


def resolve_valid_trace_id(raw_value: str | None) -> str:
    """校验入站 X-Trace-Id 字符集与长度，非法或缺失时生成安全随机 hex。"""

    if isinstance(raw_value, str):
        candidate = raw_value.strip()
        if _TRACE_ID_PATTERN.fullmatch(candidate):
            return candidate
    return uuid4().hex


def apply_security_headers(headers: MutableMapping[str, str], *, path: str) -> None:
    """为 HTTP 响应补充默认安全响应头（不覆盖单路由更严格的头设置）。"""

    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    normalized_path = path.rstrip("/") or "/"
    if normalized_path not in _API_DOCS_PATHS:
        headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")


class RequestBodyTooLargeError(StarletteHTTPException):
    """纯 ASGI 流式读取计数超限时抛出的受控异常；继承 StarletteHTTPException 防止被 FastAPI body 解析器吞为 400。"""

    def __init__(self, limit_bytes: int) -> None:
        self.limit_bytes = limit_bytes
        super().__init__(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"请求体超过允许上限（{limit_bytes} 字节）。",
        )


class RequestBodyLimitMiddleware:
    """纯 ASGI 全局请求体上限中间件：同时拦截 Content-Length 与 chunked 流式大包，不缓冲正常正文。"""

    def __init__(self, app: Any, *, settings: Settings) -> None:
        self.app = app
        self.settings = settings

    def _resolve_limit_bytes(self, method: str, path: str) -> int | None:
        normalized_method = method.upper()
        if normalized_method not in _BODY_ENFORCED_METHODS:
            return None
        if normalized_method == "PUT" and _PROXY_UPLOAD_CONTENT_RE.fullmatch(path):
            # 代理文件上传已在路由内按 jobs_upload_max_bytes 做流式限额校验并输出专用提示。
            return None
        if normalized_method == "POST" and _MINERU_CALLBACK_RE.fullmatch(path):
            return self.settings.mineru_callback_max_body_bytes
        if (
            (normalized_method == "POST" and _TEMPLATE_CREATE_OR_VERSION_RE.fullmatch(path))
            or (normalized_method == "PUT" and _TEMPLATE_REPLACE_FILE_RE.fullmatch(path))
        ):
            return self.settings.jobs_upload_max_bytes + _TEMPLATE_MULTIPART_OVERHEAD_BYTES
        if normalized_method == "POST" and _TERM_IMPORT_RE.fullmatch(path):
            return max(self.settings.app_max_request_body_bytes, _IMPORT_MIN_BODY_LIMIT_BYTES)
        return self.settings.app_max_request_body_bytes

    async def _send_error(
        self,
        scope: dict[str, Any],
        receive: Any,
        send: Any,
        *,
        status_code: int,
        code: str,
        message: str,
        trace_id: str,
    ) -> None:
        response = JSONResponse(
            status_code=status_code,
            content={
                "detail": message,
                "error_code": code,
                "request_id": trace_id,
                "trace_id": trace_id,
                "error": {
                    "code": code,
                    "message": message,
                    "status_code": status_code,
                    "request_id": trace_id,
                    "trace_id": trace_id,
                },
            },
            headers={"X-Trace-Id": trace_id},
        )
        apply_security_headers(response.headers, path=str(scope.get("path") or "/"))
        await response(scope, receive, send)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "/")
        limit_bytes = self._resolve_limit_bytes(method, path)
        if limit_bytes is None:
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        trace_id = state.get("trace_id")
        if not isinstance(trace_id, str) or not trace_id:
            trace_id = resolve_valid_trace_id(_extract_asgi_header(scope, b"x-trace-id"))
            state["trace_id"] = trace_id
        raw_content_length = _extract_asgi_header(scope, b"content-length")
        if raw_content_length is not None and raw_content_length.strip():
            try:
                declared_length = int(raw_content_length.strip())
                if declared_length < 0:
                    raise ValueError("negative")
            except ValueError:
                await self._send_error(
                    scope,
                    receive,
                    send,
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="invalid_request",
                    message="Content-Length 请求头格式非法。",
                    trace_id=trace_id,
                )
                return
            if declared_length > limit_bytes:
                await self._send_error(
                    scope,
                    receive,
                    send,
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    code="file_too_large",
                    message=f"请求体超过允许上限（{limit_bytes} 字节）。",
                    trace_id=trace_id,
                )
                return

        bytes_read = 0
        response_started = False

        async def guarded_receive() -> dict[str, Any]:
            nonlocal bytes_read
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                bytes_read += len(chunk)
                if bytes_read > limit_bytes:
                    raise RequestBodyTooLargeError(limit_bytes)
            return message

        async def tracking_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, tracking_send)
        except RequestBodyTooLargeError:
            if response_started:
                raise
            await self._send_error(
                scope,
                receive,
                send,
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                code="file_too_large",
                message=f"请求体超过允许上限（{limit_bytes} 字节）。",
                trace_id=trace_id,
            )


def _extract_asgi_header(scope: dict[str, Any], name: bytes) -> str | None:
    for raw_key, raw_value in scope.get("headers") or ():
        if raw_key.lower() == name:
            try:
                return raw_value.decode("latin-1")
            except Exception:
                return None
    return None


class TraceAndSecurityHeadersMiddleware:
    """纯 ASGI 链路追踪、默认安全响应头与访问/异常日志中间件（避免 BaseHTTPMiddleware 的 TaskGroup 异常包装）。"""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.access_logger = logging.getLogger("access")
        self.system_logger = logging.getLogger("system")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "/")
        method = str(scope.get("method") or "GET").upper()
        trace_id = resolve_valid_trace_id(_extract_asgi_header(scope, b"x-trace-id"))
        scope.setdefault("state", {})["trace_id"] = trace_id
        start = time.perf_counter()
        status_code: int | None = None

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message["status"])
                headers = MutableHeaders(scope=message)
                headers["X-Trace-Id"] = trace_id
                apply_security_headers(headers, path=path)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            duration_ms = (time.perf_counter() - start) * 1000.0
            self.system_logger.exception(
                "[trace_id=%s method=%s path=%s status=exception duration_ms=%.1f]",
                trace_id,
                method,
                path,
                duration_ms,
            )
            if status_code is None:
                # 在 CORSMiddleware 内层发回脱敏 500 JSON，确保合法跨域 500 仍携带 CORS/安全头并记访问日志。
                fallback = JSONResponse(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    content={
                        "detail": "服务器内部错误，请稍后重试。",
                        "error_code": "internal_error",
                        "request_id": trace_id,
                        "trace_id": trace_id,
                        "error": {
                            "code": "internal_error",
                            "message": "服务器内部错误，请稍后重试。",
                            "status_code": status.HTTP_500_INTERNAL_SERVER_ERROR,
                            "request_id": trace_id,
                            "trace_id": trace_id,
                        },
                    },
                )
                await fallback(scope, receive, send_wrapper)
                self.access_logger.info(
                    "[trace_id=%s method=%s path=%s status_code=%s duration_ms=%.1f]",
                    trace_id,
                    method,
                    path,
                    status_code,
                    duration_ms,
                )
            raise

        duration_ms = (time.perf_counter() - start) * 1000.0
        self.access_logger.info(
            "[trace_id=%s method=%s path=%s status_code=%s duration_ms=%.1f]",
            trace_id,
            method,
            path,
            status_code,
            duration_ms,
        )


def install_trace_logging_middleware(app: FastAPI) -> None:
    """安装纯 ASGI 链路追踪与默认安全响应头中间件。"""

    app.add_middleware(TraceAndSecurityHeadersMiddleware)
