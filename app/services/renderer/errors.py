"""Word 渲染阶段受控可恢复异常层次与降级白名单（唯一真相源）。"""

from __future__ import annotations

from typing import Literal

from docx.image.exceptions import (
    InvalidImageStreamError,
    UnexpectedEndOfFileError,
    UnrecognizedImageError,
)

from app.services.tables.html_normalizer import TableBuildError


class RecoverableRenderError(ValueError):
    """由文档源内容或受控排版约束触发、允许进入局部或页级降级的安全异常基类。"""

    def __init__(self, code: str, message: str, *, block_index: int | None = None) -> None:
        self.code = code
        self.block_index = block_index
        super().__init__(message)


class TableRenderError(RecoverableRenderError):
    """仅投影固定原因和当前 IR 数组索引，不回显 HTML、任意 ID 或内部异常。"""

    def __init__(
        self,
        code: Literal[
            "table_render_input",
            "table_render_geometry",
            "table_render_failed",
            "table_build_limit",
            "table_html_encoding",
            "table_html_unsupported_structure",
        ],
        *,
        block_index: int | None = None,
    ) -> None:
        message = (
            f"表格渲染失败：{code}，块索引={block_index}。"
            if block_index is not None
            else f"表格渲染失败：{code}。"
        )
        super().__init__(code, message, block_index=block_index)


class ImageRenderError(RecoverableRenderError):
    """图片解码或尺寸约束下无法安全写入，不携带原始字节或路径。"""

    def __init__(
        self,
        code: Literal["image_decode_failed", "image_render_unfit", "image_budget_exceeded"],
        *,
        block_index: int | None = None,
    ) -> None:
        super().__init__(code, f"图片渲染失败：{code}。", block_index=block_index)


class RecoverableFormulaError(RecoverableRenderError):
    """公式转换或写入阶段明确可恢复的源内容异常。"""

    def __init__(self, code: str, *, block_index: int | None = None) -> None:
        super().__init__(code, f"公式渲染失败：{code}。", block_index=block_index)


# 对象级降级白名单：严格限定为受控内容/排版可恢复异常，禁止吞掉程序缺陷。
RECOVERABLE_OBJECT_RENDER_ERRORS: tuple[type[BaseException], ...] = (
    TableRenderError,
    TableBuildError,
    ImageRenderError,
    InvalidImageStreamError,
    UnexpectedEndOfFileError,
    UnrecognizedImageError,
    RecoverableFormulaError,
)

# 页级降级白名单：仅允许显式声明的可恢复渲染异常，禁止对未知内部缺陷降级。
RECOVERABLE_PAGE_RENDER_ERRORS: tuple[type[BaseException], ...] = (
    *RECOVERABLE_OBJECT_RENDER_ERRORS,
    RecoverableRenderError,
)
