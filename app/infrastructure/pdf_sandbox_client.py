"""远端无密 PDF 沙箱客户端与适配器（trust_env=False、禁止跳转、流式上传与严格失败关闭）。"""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import io
import math
from pathlib import Path
import re
import secrets
import time
from typing import Any

from PIL import Image
from pydantic import ValidationError
import requests

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.infrastructure.pdf_crop import PopplerPdfPageRasterizer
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
    PdfSandboxHealthReadyResponse,
    PdfValueColumnPagePayload,
    payload_to_value_column_page,
    response_to_page_comparison,
)
from app.services.document_ir.pdf_value_column_observer import (
    PDF_OBSERVATION_BUDGET_EXHAUSTED,
    PdfObservationUnavailable,
    PdfValueColumnPage,
)
from app.services.document_ir.pdf_value_source_equivalence import PdfPageComparison
from app.services.document_ir.table_placeholder import (
    MAX_IMAGE_BYTES,
    MAX_PIXELS,
    PdfCropRequest,
    PdfCropResult,
    PdfCropSource,
    TablePlaceholderError,
    checksum,
    validate_geometry,
    validate_image,
)

_STREAM_CHUNK_BYTES = 64 * 1024
_MAX_JSON_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_COMPARE_JSON_BYTES = 1024 * 1024
_SHA256_HEADER_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ALLOWED_OBSERVATION_REASONS = frozenset(
    {
        "pdf_geometry_unverified",
        "pdf_text_unavailable",
        "pdf_observation_budget_exhausted",
        "pdf_observation_unavailable",
    }
)


class _SandboxResponseTooLargeError(RuntimeError):
    """远端 PDF 沙箱响应体超过允许字节上限。"""


def _read_bounded_response(response: requests.Response, *, max_bytes: int) -> bytes:
    """分块有界读取响应体，防止异常或被劫持响应耗尽调用方内存。"""

    raw_length = response.headers.get("content-length")
    if raw_length is not None and raw_length.strip():
        try:
            declared = int(raw_length.strip())
        except ValueError:
            declared = -1
        if declared > max_bytes:
            raise _SandboxResponseTooLargeError("远端沙箱响应超过允许字节上限。")

    buffer = bytearray()
    for chunk in response.iter_content(chunk_size=_STREAM_CHUNK_BYTES):
        if not chunk:
            continue
        buffer.extend(chunk)
        if len(buffer) > max_bytes:
            raise _SandboxResponseTooLargeError("远端沙箱响应超过允许字节上限。")
    return bytes(buffer)


def _parse_error_payload(response: requests.Response) -> PdfSandboxErrorResponse | None:
    try:
        raw = _read_bounded_response(response, max_bytes=64 * 1024)
        return PdfSandboxErrorResponse.model_validate_json(raw)
    except (ValidationError, ValueError, _SandboxResponseTooLargeError, requests.RequestException):
        return None


def _hash_file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return f"sha256:{hasher.hexdigest()}"


def _iter_two_files(source: Path, returned: Path) -> Iterator[bytes]:
    """恒定 64 KiB 内存顺序流式读取双 PDF，避免在客户端整包拼装 multipart 内存体。"""

    for path in (source, returned):
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                yield chunk


def _expected_crop_size_bounds(request: PdfCropRequest) -> tuple[tuple[int, int], tuple[int, int]]:
    """计算裁切结果 PNG 合法的像素宽高上下界（绝对坐标精确匹配，归一化截断框允许紧致 1pt 换算误差）。"""

    x0, y0, x1, y1 = request.bbox
    frame_w, frame_h = request.frame
    min_left = math.floor(x0 * 2)
    min_top = math.floor(y0 * 2)
    min_right = math.ceil(x1 * 2)
    min_bottom = math.ceil(y1 * 2)
    if not request.from_normalized_bbox:
        exact_w = min_right - min_left
        exact_h = min_bottom - min_top
        return (exact_w, exact_w), (exact_h, exact_h)

    scale_w = (frame_w + 1.0) / frame_w
    scale_h = (frame_h + 1.0) / frame_h
    max_left = math.floor(x0 * scale_w * 2)
    max_top = math.floor(y0 * scale_h * 2)
    max_right = math.ceil(x1 * scale_w * 2)
    max_bottom = math.ceil(y1 * scale_h * 2)
    return (max(1, min_right - max_left), max_right - min_left), (max(1, min_bottom - max_top), max_bottom - min_top)


def _verify_png_response(
    response: requests.Response,
    *,
    width_bounds: tuple[int, int] | None = None,
    height_bounds: tuple[int, int] | None = None,
) -> bytes:
    """客户端强制核验沙箱返回的 PNG 摘要、格式、像素预算与预期裁切尺寸。"""

    content = _read_bounded_response(response, max_bytes=MAX_IMAGE_BYTES)
    expected_sha256 = (response.headers.get(SANDBOX_OUTPUT_SHA256_HEADER) or "").strip().lower()
    if not _SHA256_HEADER_RE.fullmatch(expected_sha256):
        raise TablePlaceholderError("table_placeholder_integrity_failed")
    actual_sha256 = f"sha256:{hashlib.sha256(content).hexdigest()}"
    if not secrets.compare_digest(actual_sha256, expected_sha256):
        raise TablePlaceholderError("table_placeholder_integrity_failed")

    validate_image(content)
    with Image.open(io.BytesIO(content)) as image:
        if image.format != "PNG" or image.width * image.height > MAX_PIXELS:
            raise TablePlaceholderError("table_placeholder_crop_failed")
        declared_w = (response.headers.get(SANDBOX_IMAGE_WIDTH_HEADER) or "").strip()
        declared_h = (response.headers.get(SANDBOX_IMAGE_HEIGHT_HEADER) or "").strip()
        if declared_w and declared_w != str(image.width):
            raise TablePlaceholderError("table_placeholder_integrity_failed")
        if declared_h and declared_h != str(image.height):
            raise TablePlaceholderError("table_placeholder_integrity_failed")
        if width_bounds is not None and not (width_bounds[0] <= image.width <= width_bounds[1]):
            raise TablePlaceholderError("table_placeholder_crop_failed")
        if height_bounds is not None and not (height_bounds[0] <= image.height <= height_bounds[1]):
            raise TablePlaceholderError("table_placeholder_crop_failed")
    return content


class RemotePdfSandboxClient:
    """面向 pdf-sandbox 容器的受控 HTTP 客户端：严格关闭环境代理、禁止重定向并失败关闭。"""

    def __init__(
        self,
        *,
        base_url: str,
        token: str = "",
        connect_timeout_seconds: float = 3.0,
        request_timeout_seconds: float = 60.0,
        max_request_bytes: int = 134_217_728,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.token = token.strip()
        self.connect_timeout_seconds = connect_timeout_seconds
        self.request_timeout_seconds = request_timeout_seconds
        self.max_request_bytes = max_request_bytes

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        # 严格禁止读取环境代理或 netrc，确保内部 PDF 流量绝不绕经外部 HTTP 代理。
        session.trust_env = False
        return session

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers[SANDBOX_TOKEN_HEADER] = self.token
        if extra:
            headers.update(extra)
        return headers

    def _timeouts(self, operation_timeout: float, *, deadline: float | None = None) -> tuple[float, float]:
        connect = min(self.connect_timeout_seconds, max(0.25, operation_timeout))
        if deadline is not None:
            remaining = max(0.1, deadline - time.monotonic())
            read = min(self.request_timeout_seconds + 5.0, max(0.25, remaining + 0.25))
            return (min(connect, read), read)
        read = min(self.request_timeout_seconds + 5.0, max(1.0, operation_timeout + 5.0))
        return (connect, read)

    def _resolve_timeout(self, override: float | None) -> float:
        if override is None:
            return self.request_timeout_seconds
        return min(max(0.5, override), self.request_timeout_seconds)

    def check_ready(self, *, timeout: float = 1.5) -> tuple[bool, str | None]:
        """探测远端 pdf-sandbox 就绪与鉴权一致性，仅返回脱敏布尔结果与固定原因码。"""

        connect_timeout = min(self.connect_timeout_seconds, min(1.0, timeout))
        try:
            with self._new_session() as session:
                with session.get(
                    f"{self.base_url}/health/ready",
                    headers=self._headers(),
                    allow_redirects=False,
                    stream=True,
                    timeout=(connect_timeout, timeout),
                ) as response:
                    if response.status_code == 401:
                        return False, "pdf_sandbox_auth_failed"
                    if response.status_code != 200:
                        return False, "pdf_sandbox_not_ready"
                    body = _read_bounded_response(response, max_bytes=64 * 1024)
                    payload = PdfSandboxHealthReadyResponse.model_validate_json(body)
                    if payload.status == "ready" and payload.poppler_tools_available and payload.tmp_writable:
                        return True, None
                    return False, "pdf_sandbox_not_ready"
        except (requests.RequestException, ValidationError, ValueError, _SandboxResponseTooLargeError):
            return False, "pdf_sandbox_unreachable"

    def read_page_count_from_path(self, pdf_path: Path, *, timeout: float | None = None) -> int:
        """从磁盘路径流式上传至远端沙箱读取真实 PDF 页数，避免额外整包驻留内存。"""

        size_bytes = pdf_path.stat().st_size
        if size_bytes > self.max_request_bytes:
            raise ApplicationError("file_too_large", f"上传文件超过 PDF 沙箱大小限制 {self.max_request_bytes} bytes。")
        resolved_timeout = self._resolve_timeout(timeout)
        with pdf_path.open("rb") as stream:
            return self._post_page_count(stream, timeout=resolved_timeout, sha256_header=None)

    def read_page_count_bytes(self, content: bytes, *, timeout: float | None = None) -> int:
        """发送字节流至远端沙箱读取真实 PDF 页数。"""

        if len(content) > self.max_request_bytes:
            raise ApplicationError("file_too_large", f"上传文件超过 PDF 沙箱大小限制 {self.max_request_bytes} bytes。")
        resolved_timeout = self._resolve_timeout(timeout)
        return self._post_page_count(content, timeout=resolved_timeout, sha256_header=checksum(content))

    def _post_page_count(self, data: Any, *, timeout: float, sha256_header: str | None) -> int:
        extra_headers = {"Content-Type": "application/pdf"}
        if sha256_header:
            extra_headers[SANDBOX_PDF_SHA256_HEADER] = sha256_header
        try:
            with self._new_session() as session:
                with session.post(
                    f"{self.base_url}/v1/pdf/page-count",
                    params={"timeout_seconds": timeout},
                    headers=self._headers(extra_headers),
                    data=data,
                    allow_redirects=False,
                    stream=True,
                    timeout=self._timeouts(timeout),
                ) as response:
                    if response.status_code == 200:
                        body = _read_bounded_response(response, max_bytes=64 * 1024)
                        return PdfPageCountResponse.model_validate_json(body).page_count
                    if response.status_code == 400:
                        raise ApplicationError(
                            "invalid_request",
                            "无法解析 PDF 页数，文件可能已损坏、受密码保护或格式无效。",
                        )
                    if response.status_code == 413:
                        raise ApplicationError("file_too_large", "上传文件超过 PDF 沙箱大小限制。")
                    raise ApplicationError("service_unavailable", "远端 PDF 沙箱不可用，无法完成 PDF 页数校验。")
        except ApplicationError:
            raise
        except (requests.RequestException, ValidationError, ValueError, _SandboxResponseTooLargeError):
            raise ApplicationError("service_unavailable", "远端 PDF 沙箱不可用，无法完成 PDF 页数校验。") from None

    def crop_table(self, request: PdfCropRequest, *, timeout: float | None = None) -> PdfCropResult:
        """调用远端沙箱执行单页表格受控裁切，并对返回的 PNG 做客户端二次摘要、像素预算与尺寸校验。"""

        validate_geometry(request.page_index, request.bbox, request.frame)
        if (
            len(request.source.content) > min(128 * 1024 * 1024, self.max_request_bytes)
            or not request.source.content.startswith(b"%PDF-")
            or checksum(request.source.content) != request.source.checksum_sha256
        ):
            raise TablePlaceholderError("table_placeholder_crop_failed")
        if request.frame[0] * request.frame[1] * 4 > MAX_PIXELS:
            raise TablePlaceholderError("table_placeholder_geometry_invalid")

        width_bounds, height_bounds = _expected_crop_size_bounds(request)
        resolved_timeout = self._resolve_timeout(timeout)
        x0, y0, x1, y1 = request.bbox
        frame_w, frame_h = request.frame
        params = {
            "page_index": request.page_index,
            "x0": x0,
            "y0": y0,
            "x1": x1,
            "y1": y1,
            "frame_w": frame_w,
            "frame_h": frame_h,
            "from_normalized_bbox": "true" if request.from_normalized_bbox else "false",
            "timeout_seconds": resolved_timeout,
        }
        try:
            with self._new_session() as session:
                with session.post(
                    f"{self.base_url}/v1/pdf/crop",
                    params=params,
                    headers=self._headers(
                        {
                            "Content-Type": "application/pdf",
                            SANDBOX_PDF_SHA256_HEADER: request.source.checksum_sha256,
                        }
                    ),
                    data=request.source.content,
                    allow_redirects=False,
                    stream=True,
                    timeout=self._timeouts(resolved_timeout),
                ) as response:
                    if response.status_code == 200:
                        png_bytes = _verify_png_response(
                            response,
                            width_bounds=width_bounds,
                            height_bounds=height_bounds,
                        )
                        return PdfCropResult(png_bytes, request.frame)
                    if response.status_code == 422:
                        error_payload = _parse_error_payload(response)
                        if error_payload and error_payload.error_code == "table_placeholder_geometry_invalid":
                            raise TablePlaceholderError("table_placeholder_geometry_invalid")
                    raise TablePlaceholderError("table_placeholder_crop_failed")
        except TablePlaceholderError:
            raise
        except (requests.RequestException, OSError, ValueError, _SandboxResponseTooLargeError):
            raise TablePlaceholderError("table_placeholder_crop_failed") from None

    def rasterize_page(self, source: PdfCropSource, page_index: int, *, timeout: float | None = None) -> bytes:
        """调用远端沙箱将源 PDF 单页栅格化为 144 DPI PNG，客户端二次核验 PNG 摘要与像素上限。"""

        if (
            type(page_index) is not int
            or page_index < 0
            or len(source.content) > min(128 * 1024 * 1024, self.max_request_bytes)
            or not source.content.startswith(b"%PDF-")
            or checksum(source.content) != source.checksum_sha256
        ):
            raise TablePlaceholderError("table_placeholder_crop_failed")

        resolved_timeout = self._resolve_timeout(timeout)
        try:
            with self._new_session() as session:
                with session.post(
                    f"{self.base_url}/v1/pdf/rasterize",
                    params={
                        "page_index": page_index,
                        "timeout_seconds": resolved_timeout,
                    },
                    headers=self._headers(
                        {
                            "Content-Type": "application/pdf",
                            SANDBOX_PDF_SHA256_HEADER: source.checksum_sha256,
                        }
                    ),
                    data=source.content,
                    allow_redirects=False,
                    stream=True,
                    timeout=self._timeouts(resolved_timeout),
                ) as response:
                    if response.status_code == 200:
                        return _verify_png_response(response)
                    raise TablePlaceholderError("table_placeholder_crop_failed")
        except TablePlaceholderError:
            raise
        except (requests.RequestException, OSError, ValueError, _SandboxResponseTooLargeError):
            raise TablePlaceholderError("table_placeholder_crop_failed") from None

    def observe_value_columns(
        self,
        pdf_path: Path,
        *,
        page_index: int,
        deadline: float | None = None,
    ) -> PdfValueColumnPage:
        """流式发送 PDF 至远端沙箱执行单页参数值列几何观测，并严格反序列化封闭 JSON 载荷。"""

        if type(page_index) is not int or page_index < 0:
            raise PdfObservationUnavailable("pdf_geometry_unverified")
        timeout = self._remaining_observation_timeout(deadline)
        try:
            if pdf_path.stat().st_size > self.max_request_bytes:
                raise PdfObservationUnavailable()
            with pdf_path.open("rb") as stream, self._new_session() as session:
                with session.post(
                    f"{self.base_url}/v1/pdf/observe-value-columns",
                    params={"page_index": page_index, "timeout_seconds": timeout},
                    headers=self._headers({"Content-Type": "application/pdf"}),
                    data=stream,
                    allow_redirects=False,
                    stream=True,
                    timeout=self._timeouts(timeout, deadline=deadline),
                ) as response:
                    if response.status_code == 200:
                        body = _read_bounded_response(response, max_bytes=_MAX_JSON_RESPONSE_BYTES)
                        payload = PdfValueColumnPagePayload.model_validate_json(body)
                        self._check_deadline_not_exhausted(deadline)
                        return payload_to_value_column_page(payload)
                    if response.status_code == 422:
                        error_payload = _parse_error_payload(response)
                        reason = (
                            error_payload.reason
                            if error_payload and error_payload.reason in _ALLOWED_OBSERVATION_REASONS
                            else "pdf_observation_unavailable"
                        )
                        raise PdfObservationUnavailable(reason)
                    self._check_deadline_not_exhausted(deadline)
                    raise PdfObservationUnavailable()
        except PdfObservationUnavailable:
            raise
        except (requests.RequestException, OSError, ValidationError, ValueError, _SandboxResponseTooLargeError):
            self._check_deadline_not_exhausted(deadline)
            raise PdfObservationUnavailable() from None

    def compare_pages(
        self,
        source: Path,
        returned: Path,
        *,
        deadline: float,
    ) -> PdfPageComparison | None:
        """以恒定 64 KiB 内存双文件流式帧发送至远端沙箱执行逐页版面等价比对，失败关闭不回退本地。"""

        timeout = self._remaining_observation_timeout(deadline)
        try:
            source_size = source.stat().st_size
            returned_size = returned.stat().st_size
            if source_size <= 0 or returned_size <= 0:
                raise PdfObservationUnavailable()
            if source_size > self.max_request_bytes or returned_size > self.max_request_bytes:
                raise PdfObservationUnavailable()
            source_sha256 = _hash_file_sha256(source)
            returned_sha256 = _hash_file_sha256(returned)
            with self._new_session() as session:
                with session.post(
                    f"{self.base_url}/v1/pdf/compare-pages",
                    params={"timeout_seconds": timeout},
                    headers=self._headers(
                        {
                            "Content-Type": "application/octet-stream",
                            SANDBOX_SOURCE_SIZE_HEADER: str(source_size),
                            SANDBOX_SOURCE_SHA256_HEADER: source_sha256,
                            SANDBOX_RETURNED_SHA256_HEADER: returned_sha256,
                        }
                    ),
                    data=_iter_two_files(source, returned),
                    allow_redirects=False,
                    stream=True,
                    timeout=self._timeouts(timeout, deadline=deadline),
                ) as response:
                    if response.status_code == 200:
                        body = _read_bounded_response(response, max_bytes=_MAX_COMPARE_JSON_BYTES)
                        parsed = PdfComparePagesResponse.model_validate_json(body)
                        self._check_deadline_not_exhausted(deadline)
                        return response_to_page_comparison(parsed)
                    if response.status_code == 422:
                        error_payload = _parse_error_payload(response)
                        reason = (
                            error_payload.reason
                            if error_payload and error_payload.reason in _ALLOWED_OBSERVATION_REASONS
                            else "pdf_observation_unavailable"
                        )
                        raise PdfObservationUnavailable(reason)
                    self._check_deadline_not_exhausted(deadline)
                    raise PdfObservationUnavailable()
        except PdfObservationUnavailable:
            raise
        except (requests.RequestException, OSError, ValidationError, ValueError, _SandboxResponseTooLargeError):
            self._check_deadline_not_exhausted(deadline)
            raise PdfObservationUnavailable() from None

    def _remaining_observation_timeout(self, deadline: float | None) -> float:
        if deadline is None:
            return self.request_timeout_seconds
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PdfObservationUnavailable(PDF_OBSERVATION_BUDGET_EXHAUSTED)
        return min(self.request_timeout_seconds, remaining)

    @staticmethod
    def _check_deadline_not_exhausted(deadline: float | None) -> None:
        if deadline is not None and time.monotonic() >= deadline:
            raise PdfObservationUnavailable(PDF_OBSERVATION_BUDGET_EXHAUSTED)


class RemotePdfTableCropProvider:
    """实现 PdfTableCropProvider 协议的远端沙箱适配器。"""

    def __init__(self, client: RemotePdfSandboxClient, *, timeout: float | None = None) -> None:
        self.client = client
        self.timeout = timeout

    def crop(self, request: PdfCropRequest) -> PdfCropResult:
        return self.client.crop_table(request, timeout=self.timeout)


class RemotePdfPageRasterizer:
    """实现 PdfPageRasterizer 协议的远端沙箱适配器；保持与本地栅格器一致的 DPI 属性。"""

    DPI = PopplerPdfPageRasterizer.DPI

    def __init__(self, client: RemotePdfSandboxClient, *, timeout: float | None = None) -> None:
        self.client = client
        self.timeout = timeout

    def rasterize(self, source: PdfCropSource, page_index: int) -> bytes:
        return self.client.rasterize_page(source, page_index, timeout=self.timeout)


def build_pdf_sandbox_client(settings: Settings) -> RemotePdfSandboxClient | None:
    """仅当 PDF_SANDBOX_BACKEND=remote 时构造远端沙箱客户端；local 模式返回 None。"""

    if settings.pdf_sandbox_backend != "remote":
        return None
    return RemotePdfSandboxClient(
        base_url=settings.pdf_sandbox_url,
        token=settings.pdf_sandbox_token,
        connect_timeout_seconds=settings.pdf_sandbox_connect_timeout_seconds,
        request_timeout_seconds=settings.pdf_sandbox_request_timeout_seconds,
        max_request_bytes=settings.pdf_sandbox_max_request_bytes,
    )
