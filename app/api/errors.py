from __future__ import annotations

# app/api/errors.py: 统一维护 API 边界的领域异常到 HTTP 响应映射。

import logging
import re

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.middleware import RequestBodyTooLargeError, apply_security_headers, resolve_valid_trace_id
from app.core.errors import APPLICATION_ERROR_HTTP_STATUS, ApiErrorCode, ApplicationError, http_status_for
from app.domains.jobs.resource_snapshots import JobResourceSnapshotError
from app.domains.mineru.config import MinerUConfigError, MinerUConfigWriteError

_SYSTEM_LOGGER = logging.getLogger("system")
_OS_PATH_LEAK_RE = re.compile(r"(?:\[Errno \d+\]|(?:^|[\s'\":(\[])(?:/[^\s'\":)\]]+){2,}|[A-Za-z]:\\)")


_STATUS_ERROR_CODES: dict[int, ApiErrorCode] = {
    status.HTTP_400_BAD_REQUEST: "invalid_request",
    status.HTTP_401_UNAUTHORIZED: "unauthorized",
    status.HTTP_403_FORBIDDEN: "forbidden",
    status.HTTP_404_NOT_FOUND: "not_found",
    status.HTTP_409_CONFLICT: "conflict",
    status.HTTP_413_CONTENT_TOO_LARGE: "file_too_large",
    status.HTTP_422_UNPROCESSABLE_CONTENT: "validation_error",
    status.HTTP_429_TOO_MANY_REQUESTS: "rate_limited",
    status.HTTP_500_INTERNAL_SERVER_ERROR: "internal_error",
    status.HTTP_503_SERVICE_UNAVAILABLE: "service_unavailable",
}


def not_found_http_exception(exc: FileNotFoundError) -> HTTPException:
    """把资源缺失异常映射为稳定的 404 响应，避免泄露底层操作系统绝对路径。"""

    detail = str(exc).strip()
    if not detail or _OS_PATH_LEAK_RE.search(detail):
        detail = "请求的资源不存在。"
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


def bad_request_http_exception(exc: ValueError) -> HTTPException:
    """把边界输入异常映射为稳定的 400 响应。"""

    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


async def _job_resource_snapshot_error_handler(_request: Request, exc: JobResourceSnapshotError) -> JSONResponse:
    """把资源快照绑定失败映射为创建 job 时的明确 HTTP 响应。"""

    return api_error_response(_request, APPLICATION_ERROR_HTTP_STATUS[exc.category], "resource_snapshot_error", exc.message)


async def _api_error_handler(request: Request, exc: ApplicationError) -> JSONResponse:
    """把应用层错误（含显式状态的 ApiError）输出为统一错误结构；状态码经 http_status_for 决定。"""

    return api_error_response(
        request,
        http_status_for(exc),
        exc.code,
        exc.message,
        headers=getattr(exc, "headers", None),
        reason_code=exc.reason_code,
    )


async def _mineru_config_error_handler(request: Request, exc: MinerUConfigError) -> JSONResponse:
    """把损坏的 MinerU 运行时配置暴露为稳定的就绪错误。"""

    return api_error_response(
        request,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "mineru_config_invalid",
        str(exc),
    )


async def _mineru_config_write_error_handler(request: Request, exc: MinerUConfigWriteError) -> JSONResponse:
    """把 MinerU 配置持久化失败暴露为服务不可用。"""

    return api_error_response(
        request,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "service_unavailable",
        str(exc),
    )


async def _http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """为现有 HTTPException 统一补充 error_code，同时保留原 detail 兼容字段。"""

    code, message = _code_and_message_from_detail(exc.status_code, exc.detail)
    return api_error_response(
        request,
        exc.status_code,
        code,
        message,
        detail=exc.detail,
        headers=exc.headers,
    )


async def _request_validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """把 FastAPI 请求校验错误纳入统一错误结构。"""

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content=_build_error_content(
            request,
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "validation_error",
            "请求参数校验失败。",
            detail=_validation_errors_for_response(request, exc),
        ),
        headers=_error_response_headers(request),
    )


def _validation_errors_for_response(
    _request: Request,
    exc: RequestValidationError,
) -> list[dict[str, object]]:
    """全站 422 响应统一移除原始 input 字段，并安全序列化 ctx 中的异常对象防止 500。"""

    sanitized: list[dict[str, object]] = []
    for error in exc.errors():
        cleaned: dict[str, object] = {}
        for key, value in error.items():
            if key == "input":
                continue
            if key == "ctx" and isinstance(value, dict):
                cleaned[key] = {
                    ctx_key: str(ctx_value) if isinstance(ctx_value, BaseException) else ctx_value
                    for ctx_key, ctx_value in value.items()
                }
            else:
                cleaned[key] = value
        sanitized.append(cleaned)
    return jsonable_encoder(sanitized)


async def _request_body_too_large_handler(request: Request, exc: RequestBodyTooLargeError) -> JSONResponse:
    """把流式读取计数超限异常统一转为 413 响应，避免被内层 ExceptionMiddleware 误报 500。"""

    trace_id = str(getattr(request.state, "trace_id", "") or "").strip()
    if not trace_id:
        trace_id = resolve_valid_trace_id(request.headers.get("X-Trace-Id"))
        request.state.trace_id = trace_id
    response = api_error_response(
        request,
        status.HTTP_413_CONTENT_TOO_LARGE,
        "file_too_large",
        f"请求体超过允许上限（{exc.limit_bytes} 字节）。",
        headers={"X-Trace-Id": trace_id},
    )
    apply_security_headers(response.headers, path=request.url.path)
    return response


async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底未捕获异常，返回脱敏统一 500 JSON 并确保携带合法 X-Trace-Id 与安全头。"""

    trace_id = str(getattr(request.state, "trace_id", "") or "").strip()
    if not trace_id:
        trace_id = resolve_valid_trace_id(request.headers.get("X-Trace-Id"))
        request.state.trace_id = trace_id
        _SYSTEM_LOGGER.exception(
            "[trace_id=%s method=%s path=%s status=unhandled_exception]",
            trace_id,
            request.method,
            request.url.path,
            exc_info=exc,
        )
    response = api_error_response(
        request,
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "internal_error",
        "服务器内部错误，请稍后重试。",
        headers={"X-Trace-Id": trace_id},
    )
    apply_security_headers(response.headers, path=request.url.path)
    return response


def api_error_response(
    request: Request,
    status_code: int,
    code: ApiErrorCode,
    message: str,
    *,
    detail: object | None = None,
    headers: dict[str, str] | None = None,
    reason_code: str | None = None,
) -> JSONResponse:
    """生成统一 API 错误响应；detail 字段保持向后兼容。"""

    return JSONResponse(
        status_code=status_code,
        content=_build_error_content(request, status_code, code, message, detail=detail, reason_code=reason_code),
        headers=_error_response_headers(request, headers),
    )


def _error_response_headers(request: Request, headers: dict[str, str] | None = None) -> dict[str, str] | None:
    """审核参照图的失败响应也禁止缓存，保留统一错误结构及原认证头。"""

    route_path = getattr(request.scope.get("route"), "path", None)
    if route_path in {
        "/api/v1/document-jobs/{job_id}/table-references",
        "/api/v1/document-jobs/{job_id}/table-references/{asset_id}/content",
    }:
        return {**(headers or {}), "Cache-Control": "private, no-store"}
    return headers


def _build_error_content(
    request: Request,
    status_code: int,
    code: ApiErrorCode,
    message: str,
    *,
    detail: object | None = None,
    reason_code: str | None = None,
) -> dict[str, object]:
    trace_id = str(getattr(request.state, "trace_id", "") or "").strip()
    if not trace_id:
        trace_id = resolve_valid_trace_id(request.headers.get("X-Trace-Id"))
        request.state.trace_id = trace_id
    error = {
        "code": code,
        "message": message,
        "status_code": status_code,
        "request_id": trace_id,
        "trace_id": trace_id,
    }
    if reason_code is not None:
        error["reason_code"] = reason_code
    return {
        "detail": message if detail is None else detail,
        "error_code": code,
        "request_id": trace_id,
        "trace_id": trace_id,
        "error": error,
    }


def _code_and_message_from_detail(status_code: int, detail: object) -> tuple[ApiErrorCode, str]:
    if isinstance(detail, dict):
        raw_code = detail.get("code")
        code = raw_code if isinstance(raw_code, str) else _STATUS_ERROR_CODES.get(status_code, "internal_error")
        raw_message = detail.get("message") or detail.get("detail")
        return code, str(raw_message) if raw_message is not None else str(detail)
    return _STATUS_ERROR_CODES.get(status_code, "internal_error"), str(detail)


def register_api_error_handlers(app: FastAPI) -> None:
    """注册当前 API 认可的领域异常映射。"""

    app.add_exception_handler(ApplicationError, _api_error_handler)
    app.add_exception_handler(MinerUConfigError, _mineru_config_error_handler)
    app.add_exception_handler(MinerUConfigWriteError, _mineru_config_write_error_handler)
    app.add_exception_handler(HTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _request_validation_exception_handler)
    app.add_exception_handler(JobResourceSnapshotError, _job_resource_snapshot_error_handler)
    app.add_exception_handler(RequestBodyTooLargeError, _request_body_too_large_handler)
    app.add_exception_handler(Exception, _unhandled_exception_handler)
