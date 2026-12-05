"""独立无密 PDF 转换沙箱服务端（仅暴露 5 个封闭 Poppler 操作端点与健康探针，零主应用配置与持久化依赖）。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import io
import math
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import time
from typing import AsyncIterator

from fastapi import Depends, FastAPI, Header, Query, Request, Response, status
from fastapi.responses import JSONResponse
from PIL import Image
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.errors import ApplicationError
from app.domains.files.validation import read_pdf_page_count_from_path
from app.infrastructure.pdf_crop import (
    PopplerPdfPageRasterizer,
    PopplerPdfTableCropProvider,
    poppler_tools_available,
)
from app.infrastructure.poppler_runner import (
    DEFAULT_POPPLER_LINUX_MAX_MEMORY_BYTES,
    MIN_POPPLER_LINUX_MAX_MEMORY_BYTES,
)
from app.sandbox.schemas import (
    SANDBOX_IMAGE_HEIGHT_HEADER,
    SANDBOX_IMAGE_WIDTH_HEADER,
    SANDBOX_OUTPUT_SHA256_HEADER,
    SANDBOX_PDF_SHA256_HEADER,
    SANDBOX_RETURNED_SHA256_HEADER,
    SANDBOX_SOURCE_SHA256_HEADER,
    SANDBOX_SOURCE_SIZE_HEADER,
    SANDBOX_TOKEN_HEADER,
    PdfComparePagesResponse,
    PdfPageCountResponse,
    PdfSandboxErrorResponse,
    PdfSandboxHealthLiveResponse,
    PdfSandboxHealthReadyResponse,
    PdfValueColumnPagePayload,
    page_comparison_to_response,
    value_column_page_to_payload,
)
from app.services.document_ir.pdf_value_column_observer import (
    PdfObservationUnavailable,
    observe_pdf_value_column_page,
)
from app.services.document_ir.pdf_value_source_equivalence import compare_pdf_pages
from app.services.document_ir.table_placeholder import TablePlaceholderError

_SHA256_HEADER_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_PLACEHOLDER_PREFIX = "change-me"


class PdfSandboxServerSettings(BaseSettings):
    """沙箱容器专用最小运行配置：不读取主应用 .env，零数据库/JWT/第三方密钥字段。"""

    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    pdf_sandbox_token: str = ""
    pdf_sandbox_require_token: bool = False
    pdf_sandbox_max_request_bytes: int = Field(default=134_217_728, ge=1_048_576, le=268_435_456)
    pdf_sandbox_max_concurrency: int = Field(default=4, ge=1, le=32)
    pdf_sandbox_max_timeout_seconds: float = Field(default=180.0, ge=2.0, le=300.0)
    pdf_sandbox_slot_wait_seconds: float = Field(default=0.25, ge=0.0, le=10.0)
    poppler_linux_max_memory_bytes: int = Field(
        default=DEFAULT_POPPLER_LINUX_MAX_MEMORY_BYTES,
        ge=0,
        le=16 * 1024 * 1024 * 1024,
    )

    @field_validator("pdf_sandbox_token")
    @classmethod
    def _validate_token(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if cleaned.lower().startswith(_PLACEHOLDER_PREFIX):
            raise ValueError("PDF_SANDBOX_TOKEN 禁止使用 change-me 占位符，请替换为强随机令牌。")
        if (
            len(cleaned) < 16
            or len(cleaned) > 256
            or not cleaned.isascii()
            or any(ord(ch) < 33 or ord(ch) > 126 for ch in cleaned)
        ):
            raise ValueError("PDF_SANDBOX_TOKEN 非空时必须为 16..256 位可见 ASCII 字符。")
        return cleaned

    @field_validator("poppler_linux_max_memory_bytes")
    @classmethod
    def _validate_memory_limit(cls, value: int) -> int:
        if 0 < value < MIN_POPPLER_LINUX_MAX_MEMORY_BYTES:
            raise ValueError(
                f"POPPLER_LINUX_MAX_MEMORY_BYTES 必须为 0 或至少 {MIN_POPPLER_LINUX_MAX_MEMORY_BYTES} bytes。"
            )
        return value

    @model_validator(mode="after")
    def _validate_required_token(self) -> PdfSandboxServerSettings:
        if self.pdf_sandbox_require_token and not self.pdf_sandbox_token:
            raise ValueError("PDF_SANDBOX_REQUIRE_TOKEN=true 时必须配置非空 PDF_SANDBOX_TOKEN。")
        return self


class _SandboxHttpError(Exception):
    """沙箱边界脱敏业务异常，绝不泄露宿主机路径或原始异常堆栈。"""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        detail: str,
        *,
        reason: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.error_code = error_code
        self.detail = detail
        self.reason = reason


def _is_tmp_writable() -> bool:
    try:
        with tempfile.TemporaryDirectory(prefix="pdf_sandbox_probe_") as probe_dir:
            probe_file = Path(probe_dir) / "ok"
            probe_file.write_bytes(b"1")
            probe_file.unlink()
        return True
    except OSError:
        return False


def _all_observer_tools_available() -> bool:
    return all(shutil.which(name) for name in ("pdfinfo", "pdftotext", "pdftocairo", "pdftohtml", "pdftoppm"))


def _validate_expected_sha256_header(value: str | None, header_name: str = SANDBOX_PDF_SHA256_HEADER) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if not _SHA256_HEADER_RE.fullmatch(cleaned):
        raise _SandboxHttpError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_pdf",
            f"{header_name} 请求头格式非法。",
        )
    return cleaned


def _require_finite_query_float(value: float, name: str) -> float:
    if not math.isfinite(value):
        raise _SandboxHttpError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "table_placeholder_geometry_invalid",
            f"几何参数 {name} 必须为有限数值。",
        )
    return value


def _check_declared_content_length(request: Request, *, max_bytes: int) -> int | None:
    raw_length = request.headers.get("content-length")
    if raw_length is None or not raw_length.strip():
        return None
    try:
        declared = int(raw_length.strip())
    except ValueError:
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "Content-Length 非法。") from None
    if declared <= 0:
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "PDF 内容不能为空。")
    if declared > max_bytes:
        raise _SandboxHttpError(
            status.HTTP_413_CONTENT_TOO_LARGE,
            "payload_too_large",
            f"请求大小超过沙箱上限 {max_bytes} bytes。",
        )
    return declared


async def _spool_request_pdf(
    request: Request,
    dest_path: Path,
    *,
    max_bytes: int,
    expected_sha256: str | None = None,
) -> tuple[int, str]:
    """流式接收原始 PDF 请求体并落盘至独立临时目录，同时执行大小上限、魔数、SHA-256 与磁盘异常保护。"""

    _check_declared_content_length(request, max_bytes=max_bytes)

    hasher = hashlib.sha256()
    header_prefix = bytearray()
    total_bytes = 0
    try:
        with dest_path.open("wb") as handle:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise _SandboxHttpError(
                        status.HTTP_413_CONTENT_TOO_LARGE,
                        "payload_too_large",
                        f"PDF 大小超过沙箱上限 {max_bytes} bytes。",
                    )
                if len(header_prefix) < 5:
                    header_prefix.extend(chunk[: 5 - len(header_prefix)])
                hasher.update(chunk)
                handle.write(chunk)
    except OSError:
        raise _SandboxHttpError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "sandbox_storage_unavailable",
            "PDF 沙箱临时存储空间不足或不可用。",
        ) from None

    if total_bytes <= 0 or not bytes(header_prefix).startswith(b"%PDF-"):
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "请求体不是合法 PDF。")
    computed_sha256 = f"sha256:{hasher.hexdigest()}"
    if expected_sha256 is not None and not secrets.compare_digest(computed_sha256, expected_sha256):
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "PDF 校验和与 X-Pdf-Sha256 不一致。")
    return total_bytes, computed_sha256


async def _spool_two_framed_pdfs(
    request: Request,
    source_path: Path,
    returned_path: Path,
    *,
    source_size: int,
    max_single_bytes: int,
    expected_source_sha256: str | None = None,
    expected_returned_sha256: str | None = None,
) -> None:
    """单遍流式拆包双 PDF 二进制帧（前 source_size 字节为 source，余下为 returned），零 multipart 二次落盘。"""

    if source_size <= 0:
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "X-Source-Size-Bytes 必须为正整数。")
    if source_size > max_single_bytes:
        raise _SandboxHttpError(
            status.HTTP_413_CONTENT_TOO_LARGE,
            "payload_too_large",
            f"source PDF 大小超过沙箱上限 {max_single_bytes} bytes。",
        )
    max_total_bytes = source_size + max_single_bytes
    declared = _check_declared_content_length(request, max_bytes=max_total_bytes)
    if declared is not None and declared <= source_size:
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "returned PDF 内容不能为空。")

    source_hasher = hashlib.sha256()
    returned_hasher = hashlib.sha256()
    source_prefix = bytearray()
    returned_prefix = bytearray()
    source_written = 0
    returned_written = 0
    try:
        with source_path.open("wb") as source_handle, returned_path.open("wb") as returned_handle:
            async for chunk in request.stream():
                if not chunk:
                    continue
                offset = 0
                if source_written < source_size:
                    take = min(len(chunk), source_size - source_written)
                    part = chunk[:take]
                    source_written += take
                    offset = take
                    if len(source_prefix) < 5:
                        source_prefix.extend(part[: 5 - len(source_prefix)])
                    source_hasher.update(part)
                    source_handle.write(part)
                if offset < len(chunk):
                    rest = chunk[offset:]
                    returned_written += len(rest)
                    if returned_written > max_single_bytes:
                        raise _SandboxHttpError(
                            status.HTTP_413_CONTENT_TOO_LARGE,
                            "payload_too_large",
                            f"returned PDF 大小超过沙箱上限 {max_single_bytes} bytes。",
                        )
                    if len(returned_prefix) < 5:
                        returned_prefix.extend(rest[: 5 - len(returned_prefix)])
                    returned_hasher.update(rest)
                    returned_handle.write(rest)
    except OSError:
        raise _SandboxHttpError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "sandbox_storage_unavailable",
            "PDF 沙箱临时存储空间不足或不可用。",
        ) from None

    if source_written != source_size or not bytes(source_prefix).startswith(b"%PDF-"):
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "source PDF 长度不匹配或不是合法 PDF。")
    if returned_written <= 0 or not bytes(returned_prefix).startswith(b"%PDF-"):
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "returned PDF 为空或不是合法 PDF。")

    actual_source_sha = f"sha256:{source_hasher.hexdigest()}"
    actual_returned_sha = f"sha256:{returned_hasher.hexdigest()}"
    if expected_source_sha256 is not None and not secrets.compare_digest(actual_source_sha, expected_source_sha256):
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "source PDF 校验和与请求头不一致。")
    if expected_returned_sha256 is not None and not secrets.compare_digest(actual_returned_sha, expected_returned_sha256):
        raise _SandboxHttpError(status.HTTP_400_BAD_REQUEST, "invalid_pdf", "returned PDF 校验和与请求头不一致。")


def _png_response(content: bytes) -> Response:
    with Image.open(io.BytesIO(content)) as image:
        width, height = image.size
    output_sha256 = f"sha256:{hashlib.sha256(content).hexdigest()}"
    return Response(
        content=content,
        media_type="image/png",
        headers={
            SANDBOX_OUTPUT_SHA256_HEADER: output_sha256,
            SANDBOX_IMAGE_WIDTH_HEADER: str(width),
            SANDBOX_IMAGE_HEIGHT_HEADER: str(height),
        },
    )


def create_pdf_sandbox_app(settings: PdfSandboxServerSettings | None = None) -> FastAPI:
    """构造独立无密 PDF 沙箱 FastAPI 实例（仅供内部 pdf-sandbox-internal 网络调用）。"""

    resolved_settings = settings or PdfSandboxServerSettings()
    app = FastAPI(
        title="md2word-pdf-sandbox",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.sandbox_settings = resolved_settings
    app.state.sandbox_semaphore = asyncio.Semaphore(resolved_settings.pdf_sandbox_max_concurrency)

    @app.exception_handler(_SandboxHttpError)
    async def _handle_sandbox_error(_request: Request, exc: _SandboxHttpError) -> JSONResponse:
        body = PdfSandboxErrorResponse(
            error_code=exc.error_code,
            detail=exc.detail,
            reason=exc.reason,
        )
        return JSONResponse(status_code=exc.status_code, content=body.model_dump(exclude_none=True))

    def _require_sandbox_token(
        x_pdf_sandbox_token: str | None = Header(default=None, alias=SANDBOX_TOKEN_HEADER),
    ) -> None:
        expected = resolved_settings.pdf_sandbox_token
        if not expected:
            return
        if not isinstance(x_pdf_sandbox_token, str):
            raise _SandboxHttpError(status.HTTP_401_UNAUTHORIZED, "unauthorized", "缺少沙箱内部认证令牌。")
        provided = x_pdf_sandbox_token.strip()
        if not provided or not provided.isascii():
            raise _SandboxHttpError(status.HTTP_401_UNAUTHORIZED, "unauthorized", "沙箱内部认证令牌无效。")
        if not secrets.compare_digest(provided.encode("ascii"), expected.encode("ascii")):
            raise _SandboxHttpError(status.HTTP_401_UNAUTHORIZED, "unauthorized", "沙箱内部认证令牌无效。")

    @asynccontextmanager
    async def _acquire_execution_slot() -> AsyncIterator[None]:
        semaphore: asyncio.Semaphore = app.state.sandbox_semaphore
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=resolved_settings.pdf_sandbox_slot_wait_seconds)
        except asyncio.TimeoutError:
            raise _SandboxHttpError(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "sandbox_busy",
                "PDF 沙箱并发执行槽位已满，请稍后重试。",
            ) from None
        try:
            yield
        finally:
            semaphore.release()

    def _clamped_timeout(requested: float) -> float:
        return min(max(0.1, requested), resolved_settings.pdf_sandbox_max_timeout_seconds)

    @app.get("/health/live", response_model=PdfSandboxHealthLiveResponse)
    async def health_live() -> PdfSandboxHealthLiveResponse:
        return PdfSandboxHealthLiveResponse(status="ok")

    @app.get(
        "/health/ready",
        response_model=PdfSandboxHealthReadyResponse,
        dependencies=[Depends(_require_sandbox_token)],
    )
    async def health_ready(response: Response) -> PdfSandboxHealthReadyResponse:
        crop_ok = poppler_tools_available()
        observer_ok = _all_observer_tools_available()
        tmp_ok = _is_tmp_writable()
        ready = crop_ok and tmp_ok
        if not ready:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return PdfSandboxHealthReadyResponse(
            status="ready" if ready else "not_ready",
            poppler_tools_available=crop_ok,
            all_observer_tools_available=observer_ok,
            tmp_writable=tmp_ok,
        )

    @app.post(
        "/v1/pdf/page-count",
        response_model=PdfPageCountResponse,
        dependencies=[Depends(_require_sandbox_token)],
    )
    async def pdf_page_count(
        request: Request,
        timeout_seconds: float = Query(default=10.0, gt=0.0, le=180.0),
        x_pdf_sha256: str | None = Header(default=None, alias=SANDBOX_PDF_SHA256_HEADER),
    ) -> PdfPageCountResponse:
        expected_sha256 = _validate_expected_sha256_header(x_pdf_sha256)
        effective_timeout = _clamped_timeout(timeout_seconds)
        async with _acquire_execution_slot():
            with tempfile.TemporaryDirectory(prefix="pdf_sandbox_page_count_") as work_dir:
                work_root = Path(work_dir)
                pdf_path = work_root / "source.pdf"
                await _spool_request_pdf(
                    request,
                    pdf_path,
                    max_bytes=resolved_settings.pdf_sandbox_max_request_bytes,
                    expected_sha256=expected_sha256,
                )

                def _run() -> int:
                    return read_pdf_page_count_from_path(
                        pdf_path,
                        timeout=effective_timeout,
                        temp_dir=work_root / "env",
                        max_memory_bytes=resolved_settings.poppler_linux_max_memory_bytes,
                    )

                (work_root / "env").mkdir(mode=0o700, exist_ok=True)
                try:
                    pages = await asyncio.to_thread(_run)
                except ApplicationError as exc:
                    if exc.code == "service_unavailable":
                        raise _SandboxHttpError(
                            status.HTTP_503_SERVICE_UNAVAILABLE,
                            "tool_unavailable",
                            exc.message,
                        ) from None
                    raise _SandboxHttpError(
                        status.HTTP_400_BAD_REQUEST,
                        "invalid_pdf",
                        exc.message,
                    ) from None
                return PdfPageCountResponse(page_count=pages)

    @app.post(
        "/v1/pdf/crop",
        dependencies=[Depends(_require_sandbox_token)],
    )
    async def pdf_crop(
        request: Request,
        page_index: int = Query(ge=0, le=100_000),
        x0: float = Query(...),
        y0: float = Query(...),
        x1: float = Query(...),
        y1: float = Query(...),
        frame_w: float = Query(gt=0.0),
        frame_h: float = Query(gt=0.0),
        from_normalized_bbox: bool = Query(default=False),
        timeout_seconds: float = Query(default=20.0, gt=0.0, le=180.0),
        x_pdf_sha256: str | None = Header(default=None, alias=SANDBOX_PDF_SHA256_HEADER),
    ) -> Response:
        expected_sha256 = _validate_expected_sha256_header(x_pdf_sha256)
        bbox = (
            _require_finite_query_float(x0, "x0"),
            _require_finite_query_float(y0, "y0"),
            _require_finite_query_float(x1, "x1"),
            _require_finite_query_float(y1, "y1"),
        )
        frame = (
            _require_finite_query_float(frame_w, "frame_w"),
            _require_finite_query_float(frame_h, "frame_h"),
        )
        effective_timeout = _clamped_timeout(timeout_seconds)

        async with _acquire_execution_slot():
            with tempfile.TemporaryDirectory(prefix="pdf_sandbox_crop_") as work_dir:
                pdf_path = Path(work_dir) / "source.pdf"
                await _spool_request_pdf(
                    request,
                    pdf_path,
                    max_bytes=resolved_settings.pdf_sandbox_max_request_bytes,
                    expected_sha256=expected_sha256,
                )

                def _run() -> bytes:
                    # 直接基于已落盘路径裁切，零堆内存副本、零二次 /tmp 落盘。
                    provider = PopplerPdfTableCropProvider(
                        timeout=effective_timeout,
                        max_memory_bytes=resolved_settings.poppler_linux_max_memory_bytes,
                    )
                    return provider.crop_path(
                        pdf_path,
                        page_index=page_index,
                        bbox=bbox,
                        frame=frame,
                        from_normalized_bbox=from_normalized_bbox,
                    ).content

                try:
                    png_bytes = await asyncio.to_thread(_run)
                except TablePlaceholderError as exc:
                    if exc.code == "table_placeholder_geometry_invalid":
                        raise _SandboxHttpError(
                            status.HTTP_422_UNPROCESSABLE_CONTENT,
                            exc.code,
                            "PDF 裁切几何参数与真实页框不匹配。",
                        ) from None
                    raise _SandboxHttpError(
                        status.HTTP_502_BAD_GATEWAY,
                        "table_placeholder_crop_failed",
                        "PDF 沙箱裁切失败。",
                    ) from None
                return _png_response(png_bytes)

    @app.post(
        "/v1/pdf/rasterize",
        dependencies=[Depends(_require_sandbox_token)],
    )
    async def pdf_rasterize(
        request: Request,
        page_index: int = Query(ge=0, le=100_000),
        timeout_seconds: float = Query(default=30.0, gt=0.0, le=180.0),
        x_pdf_sha256: str | None = Header(default=None, alias=SANDBOX_PDF_SHA256_HEADER),
    ) -> Response:
        expected_sha256 = _validate_expected_sha256_header(x_pdf_sha256)
        effective_timeout = _clamped_timeout(timeout_seconds)

        async with _acquire_execution_slot():
            with tempfile.TemporaryDirectory(prefix="pdf_sandbox_raster_") as work_dir:
                pdf_path = Path(work_dir) / "source.pdf"
                await _spool_request_pdf(
                    request,
                    pdf_path,
                    max_bytes=resolved_settings.pdf_sandbox_max_request_bytes,
                    expected_sha256=expected_sha256,
                )

                def _run() -> bytes:
                    rasterizer = PopplerPdfPageRasterizer(
                        timeout=effective_timeout,
                        max_memory_bytes=resolved_settings.poppler_linux_max_memory_bytes,
                    )
                    return rasterizer.rasterize_path(pdf_path, page_index)

                try:
                    png_bytes = await asyncio.to_thread(_run)
                except TablePlaceholderError:
                    raise _SandboxHttpError(
                        status.HTTP_502_BAD_GATEWAY,
                        "table_placeholder_crop_failed",
                        "PDF 沙箱整页栅格化失败。",
                    ) from None
                return _png_response(png_bytes)

    @app.post(
        "/v1/pdf/observe-value-columns",
        response_model=PdfValueColumnPagePayload,
        dependencies=[Depends(_require_sandbox_token)],
    )
    async def pdf_observe_value_columns(
        request: Request,
        page_index: int = Query(ge=0, le=100_000),
        timeout_seconds: float = Query(default=60.0, gt=0.0, le=180.0),
        x_pdf_sha256: str | None = Header(default=None, alias=SANDBOX_PDF_SHA256_HEADER),
    ) -> PdfValueColumnPagePayload:
        expected_sha256 = _validate_expected_sha256_header(x_pdf_sha256)
        effective_timeout = _clamped_timeout(timeout_seconds)

        async with _acquire_execution_slot():
            with tempfile.TemporaryDirectory(prefix="pdf_sandbox_observe_") as work_dir:
                pdf_path = Path(work_dir) / "source.pdf"
                await _spool_request_pdf(
                    request,
                    pdf_path,
                    max_bytes=resolved_settings.pdf_sandbox_max_request_bytes,
                    expected_sha256=expected_sha256,
                )

                def _run() -> PdfValueColumnPagePayload:
                    deadline = time.monotonic() + effective_timeout
                    observed = observe_pdf_value_column_page(
                        pdf_path,
                        page_index=page_index,
                        deadline=deadline,
                        max_memory_bytes=resolved_settings.poppler_linux_max_memory_bytes,
                    )
                    return value_column_page_to_payload(observed)

                try:
                    return await asyncio.to_thread(_run)
                except PdfObservationUnavailable as exc:
                    raise _SandboxHttpError(
                        status.HTTP_422_UNPROCESSABLE_CONTENT,
                        "observation_unavailable",
                        "PDF 数值列几何观测不可用。",
                        reason=exc.reason,
                    ) from None

    @app.post(
        "/v1/pdf/compare-pages",
        response_model=PdfComparePagesResponse,
        dependencies=[Depends(_require_sandbox_token)],
    )
    async def pdf_compare_pages(
        request: Request,
        timeout_seconds: float = Query(default=60.0, gt=0.0, le=180.0),
        x_source_size_bytes: str | None = Header(default=None, alias=SANDBOX_SOURCE_SIZE_HEADER),
        x_source_sha256: str | None = Header(default=None, alias=SANDBOX_SOURCE_SHA256_HEADER),
        x_returned_sha256: str | None = Header(default=None, alias=SANDBOX_RETURNED_SHA256_HEADER),
    ) -> PdfComparePagesResponse:
        if x_source_size_bytes is None or not x_source_size_bytes.strip():
            raise _SandboxHttpError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_pdf",
                f"缺少 {SANDBOX_SOURCE_SIZE_HEADER} 请求头。",
            )
        try:
            source_size = int(x_source_size_bytes.strip())
        except ValueError:
            raise _SandboxHttpError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_pdf",
                f"{SANDBOX_SOURCE_SIZE_HEADER} 必须为正整数。",
            ) from None
        expected_source_sha256 = _validate_expected_sha256_header(x_source_sha256, SANDBOX_SOURCE_SHA256_HEADER)
        expected_returned_sha256 = _validate_expected_sha256_header(x_returned_sha256, SANDBOX_RETURNED_SHA256_HEADER)
        effective_timeout = _clamped_timeout(timeout_seconds)

        async with _acquire_execution_slot():
            with tempfile.TemporaryDirectory(prefix="pdf_sandbox_compare_") as work_dir:
                work_root = Path(work_dir)
                source_path = work_root / "source.pdf"
                returned_path = work_root / "returned.pdf"
                await _spool_two_framed_pdfs(
                    request,
                    source_path,
                    returned_path,
                    source_size=source_size,
                    max_single_bytes=resolved_settings.pdf_sandbox_max_request_bytes,
                    expected_source_sha256=expected_source_sha256,
                    expected_returned_sha256=expected_returned_sha256,
                )

                def _run() -> PdfComparePagesResponse:
                    deadline = time.monotonic() + effective_timeout
                    comparison = compare_pdf_pages(
                        source_path,
                        returned_path,
                        deadline=deadline,
                        max_memory_bytes=resolved_settings.poppler_linux_max_memory_bytes,
                    )
                    return page_comparison_to_response(comparison)

                try:
                    return await asyncio.to_thread(_run)
                except PdfObservationUnavailable as exc:
                    raise _SandboxHttpError(
                        status.HTTP_422_UNPROCESSABLE_CONTENT,
                        "observation_unavailable",
                        "PDF 双文档版面比对不可用。",
                        reason=exc.reason,
                    ) from None

    return app
