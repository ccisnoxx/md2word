from __future__ import annotations

# app/domains/files/validation.py: 提供上传入口共用的 PDF 基础校验。

import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


from app.core.errors import ApplicationError
from app.infrastructure.poppler_runner import PopplerOutputLimitError, run_poppler_capture


_PDF_MIME_TYPES = {"application/pdf", "application/x-pdf"}
_PDFINFO_PAGES_PATTERN = re.compile(r"^Pages:\s*(\d+)\s*$", re.MULTILINE)
_PDFINFO_TIMEOUT_SECONDS = 10.0
_PDFINFO_MAX_OUTPUT_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class PdfValidationResult:
    """PDF 基础校验结果；页数通过 pdfinfo 读取真实页面树获得。"""

    size_bytes: int
    page_count: int


def validate_pdf_upload(
    *,
    filename: str,
    content_type: str | None,
    content: bytes,
    max_bytes: int,
    max_pages: int,
    max_memory_bytes: int | None = None,
    page_count_reader: Callable[[bytes], int] | None = None,
) -> PdfValidationResult:
    """校验 PDF 扩展名、MIME、文件头、大小和真实页数上限；支持注入远端沙箱页数读取器。"""

    validate_pdf_metadata(
        filename=filename,
        content_type=content_type,
        size_bytes=len(content),
        max_bytes=max_bytes,
    )
    if not content.startswith(b"%PDF-"):
        raise ApplicationError("invalid_request", "上传文件不是合法 PDF。")

    page_count = (
        page_count_reader(content)
        if page_count_reader is not None
        else read_pdf_page_count(content, max_memory_bytes=max_memory_bytes)
    )
    if page_count > max_pages:
        raise ApplicationError(
            "invalid_request",
            f"PDF 页数超过限制 {max_pages} 页。",
        )
    return PdfValidationResult(size_bytes=len(content), page_count=page_count)


def validate_pdf_upload_path(
    *,
    filename: str,
    content_type: str | None,
    source_path: Path,
    max_bytes: int,
    max_pages: int,
    size_bytes: int | None = None,
    max_memory_bytes: int | None = None,
    page_count_reader: Callable[[Path], int] | None = None,
) -> PdfValidationResult:
    """直接基于已落盘文件路径校验 PDF 扩展名、MIME、魔数、大小与真实页数上限，避免整包驻留内存。"""

    resolved_size = source_path.stat().st_size if size_bytes is None else size_bytes
    validate_pdf_metadata(
        filename=filename,
        content_type=content_type,
        size_bytes=resolved_size,
        max_bytes=max_bytes,
    )
    with source_path.open("rb") as handle:
        header = handle.read(5)
    if not header.startswith(b"%PDF-"):
        raise ApplicationError("invalid_request", "上传文件不是合法 PDF。")

    page_count = (
        page_count_reader(source_path)
        if page_count_reader is not None
        else read_pdf_page_count_from_path(source_path, max_memory_bytes=max_memory_bytes)
    )
    if page_count > max_pages:
        raise ApplicationError(
            "invalid_request",
            f"PDF 页数超过限制 {max_pages} 页。",
        )
    return PdfValidationResult(size_bytes=resolved_size, page_count=page_count)


def validate_pdf_metadata(
    *,
    filename: str,
    content_type: str | None,
    size_bytes: int,
    max_bytes: int,
) -> None:
    """校验上传授权阶段能获得的 PDF 元数据。"""

    normalized_filename = Path(filename).name.strip()
    if not normalized_filename or not normalized_filename.lower().endswith(".pdf"):
        raise ApplicationError("invalid_request", "上传文件必须是 .pdf 格式。")
    normalized_content_type = _normalize_content_type(content_type)
    if normalized_content_type and normalized_content_type not in _PDF_MIME_TYPES:
        raise ApplicationError(
            "invalid_request",
            f"不支持的 PDF content-type: {content_type}",
        )
    if size_bytes <= 0:
        raise ApplicationError("invalid_request", "上传文件不能为空。")
    if size_bytes > max_bytes:
        raise ApplicationError(
            "file_too_large",
            f"上传文件超过大小限制 {max_bytes} bytes。",
        )


def read_pdf_page_count_from_path(
    pdf_path: Path,
    *,
    pdfinfo: str | None = None,
    timeout: float = _PDFINFO_TIMEOUT_SECONDS,
    temp_dir: Path | None = None,
    max_memory_bytes: int | None = None,
) -> int:
    """直接对磁盘 PDF 文件调用 Poppler pdfinfo 读取真实页数；无法解析或工具缺失时失败关闭。"""

    executable = pdfinfo or shutil.which("pdfinfo")
    if not executable:
        raise ApplicationError("service_unavailable", "PDF 页数校验依赖 pdfinfo，但当前运行环境不可用。")
    if temp_dir is not None:
        return _invoke_pdfinfo_page_count(
            executable, pdf_path, timeout=timeout, temp_dir=temp_dir, max_memory_bytes=max_memory_bytes
        )
    # 始终为 pdfinfo 提供独立短生命周期的 HOME/TMPDIR，避免污染共享 var/tmp 或 upload_spools 目录。
    with tempfile.TemporaryDirectory(prefix="pdfinfo_env_") as isolated_env_dir:
        return _invoke_pdfinfo_page_count(
            executable, pdf_path, timeout=timeout, temp_dir=Path(isolated_env_dir), max_memory_bytes=max_memory_bytes
        )


def _invoke_pdfinfo_page_count(
    executable: str,
    pdf_path: Path,
    *,
    timeout: float,
    temp_dir: Path,
    max_memory_bytes: int | None = None,
) -> int:
    try:
        return_code, raw_output = run_poppler_capture(
            [executable, str(pdf_path)],
            timeout=timeout,
            max_output_bytes=_PDFINFO_MAX_OUTPUT_BYTES,
            temp_dir=temp_dir,
            max_memory_bytes=max_memory_bytes,
        )
    except subprocess.TimeoutExpired:
        raise ApplicationError("invalid_request", "PDF 页数解析超时，文件可能已损坏。") from None
    except PopplerOutputLimitError:
        raise ApplicationError("invalid_request", "PDF 元数据输出超过安全上限，拒绝解析。") from None
    except OSError:
        raise ApplicationError("service_unavailable", "执行 pdfinfo 校验 PDF 页数失败。") from None
    if return_code != 0:
        raise ApplicationError("invalid_request", "无法解析 PDF 页数，文件可能已损坏、受密码保护或格式无效。")
    output = raw_output.decode("utf-8", errors="replace")
    match = _PDFINFO_PAGES_PATTERN.search(output)
    if match is None:
        raise ApplicationError("invalid_request", "无法识别 PDF 有效页数。")
    page_count = int(match.group(1))
    if page_count <= 0:
        raise ApplicationError("invalid_request", "PDF 有效页数必须大于 0。")
    return page_count


def read_pdf_page_count(
    content: bytes,
    *,
    pdfinfo: str | None = None,
    timeout: float = _PDFINFO_TIMEOUT_SECONDS,
    max_memory_bytes: int | None = None,
) -> int:
    """通过 Poppler pdfinfo 读取字节流 PDF 的真实页数；供兼容调用方与测试复用。"""

    executable = pdfinfo or shutil.which("pdfinfo")
    if not executable:
        raise ApplicationError("service_unavailable", "PDF 页数校验依赖 pdfinfo，但当前运行环境不可用。")
    with tempfile.TemporaryDirectory(prefix="pdf_upload_validate_") as directory:
        pdf_path = Path(directory) / "source.pdf"
        pdf_path.write_bytes(content)
        return read_pdf_page_count_from_path(
            pdf_path,
            pdfinfo=executable,
            timeout=timeout,
            temp_dir=Path(directory),
            max_memory_bytes=max_memory_bytes,
        )


def _normalize_content_type(content_type: str | None) -> str | None:
    if content_type is None:
        return None
    normalized = content_type.split(";", 1)[0].strip().lower()
    return normalized or None
