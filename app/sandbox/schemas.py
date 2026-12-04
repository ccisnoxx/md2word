"""PDF 沙箱服务端与客户端共享的封闭传输协议模型（禁止未知字段与 NaN/Inf）。"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from app.services.document_ir.pdf_value_column_observer import (
    PdfValueColumnPage,
    PdfValueColumnStroke,
    PdfValueColumnWord,
)
from app.services.document_ir.pdf_value_source_equivalence import PdfPageComparison

SANDBOX_TOKEN_HEADER = "X-Pdf-Sandbox-Token"
SANDBOX_PDF_SHA256_HEADER = "X-Pdf-Sha256"
SANDBOX_SOURCE_SIZE_HEADER = "X-Source-Size-Bytes"
SANDBOX_SOURCE_SHA256_HEADER = "X-Source-Sha256"
SANDBOX_RETURNED_SHA256_HEADER = "X-Returned-Sha256"
SANDBOX_OUTPUT_SHA256_HEADER = "X-Output-Sha256"
SANDBOX_IMAGE_WIDTH_HEADER = "X-Image-Width"
SANDBOX_IMAGE_HEIGHT_HEADER = "X-Image-Height"

_MAX_OBSERVED_WORDS = 4096
_MAX_OBSERVED_ELEMENTS = 12_000
_MAX_COMPARE_PAGES = 200
_SHA256_HEX_PATTERN = r"^[0-9a-f]{64}$"


def _require_finite_float(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("坐标值必须为有限数值。")
    converted = float(value)
    if not math.isfinite(converted):
        raise ValueError("坐标值不能为 NaN 或无穷大。")
    return converted


class _StrictSandboxModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PdfSandboxHealthLiveResponse(_StrictSandboxModel):
    status: Literal["ok"] = "ok"


class PdfSandboxHealthReadyResponse(_StrictSandboxModel):
    status: Literal["ready", "not_ready"]
    poppler_tools_available: StrictBool
    all_observer_tools_available: StrictBool
    tmp_writable: StrictBool


class PdfSandboxErrorResponse(_StrictSandboxModel):
    error_code: str = Field(min_length=1, max_length=100)
    detail: str = Field(min_length=1, max_length=500)
    reason: str | None = Field(default=None, max_length=128)


class PdfPageCountResponse(_StrictSandboxModel):
    page_count: StrictInt = Field(gt=0, le=100_000)


class PdfValueColumnWordPayload(_StrictSandboxModel):
    text: str = Field(max_length=1024)
    bbox: tuple[float, float, float, float]
    glyphs: list[tuple[float, float]] = Field(default_factory=list, max_length=1024)

    @field_validator("bbox")
    @classmethod
    def _validate_bbox(cls, value: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        return tuple(_require_finite_float(item) for item in value)  # type: ignore[return-value]

    @field_validator("glyphs")
    @classmethod
    def _validate_glyphs(cls, value: list[tuple[float, float]]) -> list[tuple[float, float]]:
        return [(_require_finite_float(x), _require_finite_float(y)) for x, y in value]


class PdfValueColumnStrokePayload(_StrictSandboxModel):
    horizontal: StrictBool
    segment: tuple[float, float, float]
    bbox: tuple[float, float, float, float]

    @field_validator("segment")
    @classmethod
    def _validate_segment(cls, value: tuple[float, float, float]) -> tuple[float, float, float]:
        return tuple(_require_finite_float(item) for item in value)  # type: ignore[return-value]

    @field_validator("bbox")
    @classmethod
    def _validate_bbox(cls, value: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        return tuple(_require_finite_float(item) for item in value)  # type: ignore[return-value]


class PdfValueColumnPagePayload(_StrictSandboxModel):
    width: float = Field(gt=0)
    height: float = Field(gt=0)
    page_count: StrictInt = Field(gt=0, le=100_000)
    words: list[PdfValueColumnWordPayload] = Field(default_factory=list, max_length=_MAX_OBSERVED_WORDS)
    rectangles: list[tuple[float, float, float, float]] = Field(
        default_factory=list, max_length=_MAX_OBSERVED_ELEMENTS
    )
    horizontal_lines: list[tuple[float, float, float]] = Field(
        default_factory=list, max_length=_MAX_OBSERVED_ELEMENTS
    )
    vertical_lines: list[tuple[float, float, float]] = Field(
        default_factory=list, max_length=_MAX_OBSERVED_ELEMENTS
    )
    extractor_version: str = Field(min_length=1, max_length=128)
    unsupported_regions: list[tuple[float, float, float, float]] = Field(
        default_factory=list, max_length=_MAX_OBSERVED_ELEMENTS
    )
    unmapped_glyph_regions: list[tuple[float, float, float, float]] = Field(
        default_factory=list, max_length=_MAX_OBSERVED_ELEMENTS
    )
    opaque_fill_regions: list[tuple[float, float, float, float]] = Field(
        default_factory=list, max_length=_MAX_OBSERVED_ELEMENTS
    )
    stroke_footprints: list[PdfValueColumnStrokePayload] = Field(
        default_factory=list, max_length=_MAX_OBSERVED_ELEMENTS
    )


class PdfPageComparisonPayload(_StrictSandboxModel):
    page_count: StrictInt = Field(gt=0, le=_MAX_COMPARE_PAGES)
    poppler_version: str = Field(min_length=1, max_length=64)
    observation_sha256: str = Field(pattern=_SHA256_HEX_PATTERN)
    page_sizes: list[tuple[float, float]] = Field(min_length=1, max_length=_MAX_COMPARE_PAGES)

    @field_validator("page_sizes")
    @classmethod
    def _validate_page_sizes(cls, value: list[tuple[float, float]]) -> list[tuple[float, float]]:
        validated: list[tuple[float, float]] = []
        for width, height in value:
            w = _require_finite_float(width)
            h = _require_finite_float(height)
            if w <= 0 or h <= 0:
                raise ValueError("页面宽高必须为正数。")
            validated.append((w, h))
        return validated


class PdfComparePagesResponse(_StrictSandboxModel):
    matched: StrictBool
    comparison: PdfPageComparisonPayload | None = None


def value_column_page_to_payload(page: PdfValueColumnPage) -> PdfValueColumnPagePayload:
    """将领域只读 PdfValueColumnPage 序列化为沙箱响应模型。"""

    return PdfValueColumnPagePayload(
        width=page.width,
        height=page.height,
        page_count=page.page_count,
        words=[
            PdfValueColumnWordPayload(text=word.text, bbox=word.bbox, glyphs=list(word.glyphs))
            for word in page.words
        ],
        rectangles=list(page.rectangles),
        horizontal_lines=list(page.horizontal_lines),
        vertical_lines=list(page.vertical_lines),
        extractor_version=page.extractor_version,
        unsupported_regions=list(page.unsupported_regions),
        unmapped_glyph_regions=list(page.unmapped_glyph_regions),
        opaque_fill_regions=list(page.opaque_fill_regions),
        stroke_footprints=[
            PdfValueColumnStrokePayload(
                horizontal=stroke.horizontal,
                segment=stroke.segment,
                bbox=stroke.bbox,
            )
            for stroke in page.stroke_footprints
        ],
    )


def payload_to_value_column_page(payload: PdfValueColumnPagePayload) -> PdfValueColumnPage:
    """将经严格校验的沙箱响应模型还原为不可变 PdfValueColumnPage。"""

    return PdfValueColumnPage(
        width=payload.width,
        height=payload.height,
        page_count=payload.page_count,
        words=tuple(
            PdfValueColumnWord(text=word.text, bbox=word.bbox, glyphs=tuple(word.glyphs))
            for word in payload.words
        ),
        rectangles=tuple(payload.rectangles),
        horizontal_lines=tuple(payload.horizontal_lines),
        vertical_lines=tuple(payload.vertical_lines),
        extractor_version=payload.extractor_version,
        unsupported_regions=tuple(payload.unsupported_regions),
        unmapped_glyph_regions=tuple(payload.unmapped_glyph_regions),
        opaque_fill_regions=tuple(payload.opaque_fill_regions),
        stroke_footprints=tuple(
            PdfValueColumnStroke(
                horizontal=stroke.horizontal,
                segment=stroke.segment,
                bbox=stroke.bbox,
            )
            for stroke in payload.stroke_footprints
        ),
    )


def page_comparison_to_response(comparison: PdfPageComparison | None) -> PdfComparePagesResponse:
    """将双 PDF 逐页比对结果序列化为封闭沙箱响应。"""

    if comparison is None:
        return PdfComparePagesResponse(matched=False, comparison=None)
    return PdfComparePagesResponse(
        matched=True,
        comparison=PdfPageComparisonPayload(
            page_count=comparison.page_count,
            poppler_version=comparison.poppler_version,
            observation_sha256=comparison.observation_sha256,
            page_sizes=list(comparison.page_sizes),
        ),
    )


def response_to_page_comparison(response: PdfComparePagesResponse) -> PdfPageComparison | None:
    """将经严格校验的双 PDF 比对响应还原为不可变 PdfPageComparison。"""

    if not response.matched:
        if response.comparison is not None:
            raise ValueError("matched=false 时不得附带 comparison 数据。")
        return None
    if response.comparison is None or len(response.comparison.page_sizes) != response.comparison.page_count:
        raise ValueError("matched=true 时 comparison 与 page_sizes 必须完整一致。")
    return PdfPageComparison(
        page_count=response.comparison.page_count,
        poppler_version=response.comparison.poppler_version,
        observation_sha256=response.comparison.observation_sha256,
        page_sizes=tuple(response.comparison.page_sizes),
    )
