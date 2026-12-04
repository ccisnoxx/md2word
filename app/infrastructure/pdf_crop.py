"""Poppler 单页受控裁图；只接收已授权 PDF 字节和明确原始坐标 frame。"""
from __future__ import annotations

import io
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from PIL import Image

from app.infrastructure.poppler_runner import run_poppler_to_file
from app.services.document_ir.table_placeholder import (
    MAX_IMAGE_BYTES, MAX_PIXELS, PdfCropRequest, PdfCropResult, PdfCropSource, TablePlaceholderError,
    checksum, validate_geometry, validate_image,
)


def poppler_tools_available() -> bool:
    """按 PATH 判断，与裁切器和栅格器构造时的解析方式一致。"""
    return all(shutil.which(tool) for tool in ("pdfinfo", "pdftoppm"))


def _run_poppler(args, output, *, timeout: float, max_memory_bytes: int | None = None) -> None:
    """裁切与整页栅格共用的 Poppler 子进程调用：最小环境、进程组清理、资源上限与失败关闭。"""
    try:
        return_code = run_poppler_to_file(
            args, output, timeout=timeout, temp_dir=output.parent, max_memory_bytes=max_memory_bytes
        )
        if return_code:
            raise ValueError()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise TablePlaceholderError("table_placeholder_crop_failed") from None


class PopplerPdfTableCropProvider:
    """归一化 bbox 可使用已核验点框的整数截断，绝对点 bbox 要求声明框精确一致。"""
    def __init__(
        self,
        *,
        pdfinfo: str | None = None,
        pdftoppm: str | None = None,
        timeout: float = 20,
        max_memory_bytes: int | None = None,
    ):
        self.pdfinfo = pdfinfo or shutil.which("pdfinfo")
        self.pdftoppm = pdftoppm or shutil.which("pdftoppm")
        self.timeout = timeout
        self.max_memory_bytes = max_memory_bytes

    def crop(self, request: PdfCropRequest) -> PdfCropResult:
        validate_geometry(request.page_index, request.bbox, request.frame)
        if (not self.pdfinfo or not self.pdftoppm or len(request.source.content) > 128 * 1024 * 1024
                or not request.source.content.startswith(b"%PDF-")
                or checksum(request.source.content) != request.source.checksum_sha256):
            raise TablePlaceholderError("table_placeholder_crop_failed")
        if request.frame[0] * request.frame[1] * 4 > MAX_PIXELS:
            raise TablePlaceholderError("table_placeholder_geometry_invalid")
        with tempfile.TemporaryDirectory(prefix="table_crop_") as directory:
            root = Path(directory)
            pdf = root / "source.pdf"
            pdf.write_bytes(request.source.content)
            return self._crop_pdf_file(
                pdf,
                work_root=root,
                page_index=request.page_index,
                bbox=request.bbox,
                frame=request.frame,
                from_normalized_bbox=request.from_normalized_bbox,
            )

    def crop_path(
        self,
        pdf_path: Path,
        *,
        page_index: int,
        bbox: tuple[float, float, float, float],
        frame: tuple[float, float],
        from_normalized_bbox: bool = False,
    ) -> PdfCropResult:
        """直接对已落盘并完成校验的 PDF 路径执行单页裁切，避免在沙箱内额外复制整份 PDF 到堆内存与 /tmp。"""
        validate_geometry(page_index, bbox, frame)
        if not self.pdfinfo or not self.pdftoppm or not pdf_path.is_file():
            raise TablePlaceholderError("table_placeholder_crop_failed")
        if pdf_path.stat().st_size > 128 * 1024 * 1024:
            raise TablePlaceholderError("table_placeholder_crop_failed")
        with pdf_path.open("rb") as handle:
            if not handle.read(5).startswith(b"%PDF-"):
                raise TablePlaceholderError("table_placeholder_crop_failed")
        if frame[0] * frame[1] * 4 > MAX_PIXELS:
            raise TablePlaceholderError("table_placeholder_geometry_invalid")
        with tempfile.TemporaryDirectory(prefix="table_crop_") as directory:
            return self._crop_pdf_file(
                pdf_path,
                work_root=Path(directory),
                page_index=page_index,
                bbox=bbox,
                frame=frame,
                from_normalized_bbox=from_normalized_bbox,
            )

    def _crop_pdf_file(
        self,
        pdf: Path,
        *,
        work_root: Path,
        page_index: int,
        bbox: tuple[float, float, float, float],
        frame: tuple[float, float],
        from_normalized_bbox: bool,
    ) -> PdfCropResult:
        info = work_root / "info.txt"
        page = str(page_index + 1)
        self._run([self.pdfinfo, "-f", page, "-l", page, "-box", str(pdf)], info)
        if info.stat().st_size > 64 * 1024:
            raise TablePlaceholderError("table_placeholder_crop_failed")
        text = info.read_text(errors="replace")
        def values(name, count):
            match = re.search(r"^(?:Page\s+\d+\s+)?" + name + r":\s*(.*)$", text, re.M)
            if match is None:
                raise TablePlaceholderError("table_placeholder_geometry_invalid")
            try:
                result = tuple(float(n) for n in match.group(1).split()[:count])
            except ValueError:
                raise TablePlaceholderError("table_placeholder_geometry_invalid") from None
            if len(result) != count or not all(math.isfinite(n) for n in result):
                raise TablePlaceholderError("table_placeholder_geometry_invalid")
            return result
        media, crop = values("MediaBox", 4), values("CropBox", 4)
        rotation = re.search(r"^(?:Page\s+\d+\s+rot|Page rot):\s*(-?\d+)", text, re.M)
        if rotation is None or int(rotation.group(1)) != 0 or media != crop or media[:2] != (0, 0):
            raise TablePlaceholderError("table_placeholder_geometry_invalid")
        x0, y0, x1, y1 = bbox
        actual_frame = media[2:]
        if frame != actual_frame:
            actual_width, actual_height = actual_frame
            if (not from_normalized_bbox
                    or frame != (math.floor(actual_width), math.floor(actual_height))
                    or actual_width * actual_height * 4 > MAX_PIXELS):
                raise TablePlaceholderError("table_placeholder_geometry_invalid")
            # MinerU 给出逐轴截断的点框时，按同一归一化位置换算到实测点框。
            width, height = frame
            x0, x1 = x0 / width * actual_width, x1 / width * actual_width
            y0, y1 = y0 / height * actual_height, y1 / height * actual_height
            validate_geometry(page_index, (x0, y0, x1, y1), actual_frame)
        left, top, right, bottom = math.floor(x0 * 2), math.floor(y0 * 2), math.ceil(x1 * 2), math.ceil(y1 * 2)
        prefix = work_root / "crop"
        self._run([self.pdftoppm, "-f", page, "-l", page, "-singlefile", "-r", "144",
                   "-x", str(left), "-y", str(top), "-W", str(right-left), "-H", str(bottom-top),
                   "-png", str(pdf), str(prefix)], work_root / "raster.log")
        output = work_root / "crop.png"
        if not output.exists() or output.stat().st_size > MAX_IMAGE_BYTES:
            raise TablePlaceholderError("table_placeholder_crop_failed")
        content = output.read_bytes()
        validate_image(content)
        with Image.open(io.BytesIO(content)) as image:
            if image.size != (right-left, bottom-top) or image.format != "PNG":
                raise TablePlaceholderError("table_placeholder_crop_failed")
        return PdfCropResult(content, frame)

    def _run(self, args, output):
        _run_poppler(args, output, timeout=self.timeout, max_memory_bytes=self.max_memory_bytes)


class PopplerPdfPageRasterizer:
    """整页降级专用：把源 PDF 单页栅格化为 144 DPI PNG；不经裁切几何校验（整页本就是目标区域）。"""
    DPI = 144

    def __init__(self, *, pdftoppm: str | None = None, timeout: float = 30, max_memory_bytes: int | None = None):
        self.pdftoppm = pdftoppm or shutil.which("pdftoppm")
        self.timeout = timeout
        self.max_memory_bytes = max_memory_bytes

    def rasterize(self, source: PdfCropSource, page_index: int) -> bytes:
        if (not self.pdftoppm or type(page_index) is not int or page_index < 0
                or len(source.content) > 128 * 1024 * 1024 or not source.content.startswith(b"%PDF-")
                or checksum(source.content) != source.checksum_sha256):
            raise TablePlaceholderError("table_placeholder_crop_failed")
        with tempfile.TemporaryDirectory(prefix="page_raster_") as directory:
            root = Path(directory)
            pdf = root / "source.pdf"
            pdf.write_bytes(source.content)
            return self._rasterize_pdf_file(pdf, work_root=root, page_index=page_index)

    def rasterize_path(self, pdf_path: Path, page_index: int) -> bytes:
        """直接对已落盘并完成校验的 PDF 路径执行整页栅格化，避免额外内存与 /tmp 副本。"""
        if not self.pdftoppm or type(page_index) is not int or page_index < 0 or not pdf_path.is_file():
            raise TablePlaceholderError("table_placeholder_crop_failed")
        if pdf_path.stat().st_size > 128 * 1024 * 1024:
            raise TablePlaceholderError("table_placeholder_crop_failed")
        with pdf_path.open("rb") as handle:
            if not handle.read(5).startswith(b"%PDF-"):
                raise TablePlaceholderError("table_placeholder_crop_failed")
        with tempfile.TemporaryDirectory(prefix="page_raster_") as directory:
            return self._rasterize_pdf_file(pdf_path, work_root=Path(directory), page_index=page_index)

    def _rasterize_pdf_file(self, pdf: Path, *, work_root: Path, page_index: int) -> bytes:
        page = str(page_index + 1)
        prefix = work_root / "page"
        _run_poppler(
            [self.pdftoppm, "-f", page, "-l", page, "-singlefile", "-r", str(self.DPI), "-png",
             str(pdf), str(prefix)],
            work_root / "raster.log",
            timeout=self.timeout,
            max_memory_bytes=self.max_memory_bytes,
        )
        output = work_root / "page.png"
        if not output.exists() or output.stat().st_size > MAX_IMAGE_BYTES:
            raise TablePlaceholderError("table_placeholder_crop_failed")
        content = output.read_bytes()
        validate_image(content)
        with Image.open(io.BytesIO(content)) as image:
            if image.format != "PNG" or image.width * image.height > MAX_PIXELS:
                raise TablePlaceholderError("table_placeholder_crop_failed")
        return content
