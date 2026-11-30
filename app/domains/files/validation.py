from __future__ import annotations

# app/domains/files/validation.py: 提供上传入口共用的 PDF 基础校验。

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


from app.core.errors import ApplicationError


_PDF_MIME_TYPES = {"application/pdf", "application/x-pdf"}
_PDFINFO_PAGES_PATTERN = re.compile(r"^Pages:\s*(\d+)\s*$", re.MULTILINE)
_PDFINFO_TIMEOUT_SECONDS = 10.0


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
) -> PdfValidationResult:
    """校验 PDF 扩展名、MIME、文件头、大小和真实页数上限。"""

    validate_pdf_metadata(
        filename=filename,
        content_type=content_type,
        size_bytes=len(content),
        max_bytes=max_bytes,
    )
    if not content.startswith(b"%PDF-"):
        raise ApplicationError("invalid_request", "上传文件不是合法 PDF。")

    page_count = read_pdf_page_count(content)
    if page_count > max_pages:
        raise ApplicationError(
            "invalid_request",
            f"PDF 页数超过限制 {max_pages} 页。",
        )
    return PdfValidationResult(size_bytes=len(content), page_count=page_count)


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


def read_pdf_page_count(
    content: bytes,
    *,
    pdfinfo: str | None = None,
    timeout: float = _PDFINFO_TIMEOUT_SECONDS,
) -> int:
    """通过 Poppler pdfinfo 读取真实 PDF 页数；无法解析或工具缺失时失败关闭。"""

    executable = pdfinfo or shutil.which("pdfinfo")
    if not executable:
        raise ApplicationError("service_unavailable", "PDF 页数校验依赖 pdfinfo，但当前运行环境不可用。")
    with tempfile.TemporaryDirectory(prefix="pdf_upload_validate_") as directory:
        pdf_path = Path(directory) / "source.pdf"
        pdf_path.write_bytes(content)
        try:
            result = subprocess.run(
                [executable, str(pdf_path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=False,
                env={**os.environ, "LC_ALL": "C"},
            )
        except subprocess.TimeoutExpired:
            raise ApplicationError("invalid_request", "PDF 页数解析超时，文件可能已损坏。") from None
        except OSError:
            raise ApplicationError("service_unavailable", "执行 pdfinfo 校验 PDF 页数失败。") from None
    if result.returncode != 0:
        raise ApplicationError("invalid_request", "无法解析 PDF 页数，文件可能已损坏、受密码保护或格式无效。")
    output = result.stdout.decode("utf-8", errors="replace")
    match = _PDFINFO_PAGES_PATTERN.search(output)
    if match is None:
        raise ApplicationError("invalid_request", "无法识别 PDF 有效页数。")
    page_count = int(match.group(1))
    if page_count <= 0:
        raise ApplicationError("invalid_request", "PDF 有效页数必须大于 0。")
    return page_count


def _normalize_content_type(content_type: str | None) -> str | None:
    if content_type is None:
        return None
    normalized = content_type.split(";", 1)[0].strip().lower()
    return normalized or None
