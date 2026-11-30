from __future__ import annotations

# app/services/renderer/table_renderer.py: 提供 DocumentIR Word 渲染器的 HTML 表格与表注 helper。

from collections.abc import Iterator, Sequence
import math
import re
from typing import Any, Literal
import unicodedata

from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Emu, Mm, Pt
from docx.text.run import Run

from app.conversion.docx_rules.table_expansion import expanded_table_rows, requires_table_expansion
from app.conversion.runtime.table_html_parser import HtmlCell, HtmlTable, parse_html_table
from app.services.document_ir.models import DocumentIRBlock
from app.services.document_ir.table_annotations import annotation_items, is_table_context_annotation
from app.services.renderer.block_evidence import LocalTarget, paragraph_target
from app.services.renderer.layout_plan import LEGACY_LAYOUT_STRATEGY, SINGLE_COLUMN_LAYOUT_STRATEGY, LayoutStrategy
from app.services.renderer.template_config import TemplateConfigPackage, TemplateParagraphStyleConfig
from app.services.tables.html_normalizer import MAX_GRID_SLOTS
from app.services.tables.models import TableCell, TableGrid


MIN_TABLE_COLUMN_WIDTH = Mm(16)
WIDE_TABLE_COLUMN_COUNT = 6
COMPACT_TABLE_FONT_SIZE = 8.0
EXTRA_COMPACT_TABLE_FONT_SIZE = 7.0
LONG_TABLE_CAPTION_RE = re.compile(r"^(?:续表|continued\s+table|[A-Z]\.\d+(?:\.\d+)?)\b", re.IGNORECASE)
TH_TAG_RE = re.compile(r"</?th\b[^>]*>", re.IGNORECASE)
MULTI_COL_CELL_MARGIN_DXA = 60
DENSE_MULTI_COL_CELL_MARGIN_DXA = 40
DENSE_MULTI_COL_THRESHOLD = 10


def weighted_text_length(text: str) -> int:
    """按东亚全角/宽字符权重 2、ASCII 与数字权重 1 计算纯确定性文本显示宽度。"""
    total = 0
    for ch in text:
        total += 2 if unicodedata.east_asian_width(ch) in {"W", "F"} else 1
    return total


def cell_runs_plain_text(runs: Sequence[Any]) -> str:
    """提取网格单元格的纯文本表示，显式保留换行以供列宽与跨页判断。"""
    parts: list[str] = []
    for run in runs:
        if getattr(run, "type", None) == "line_break":
            parts.append("\n")
        else:
            source = getattr(run, "source", None)
            if source:
                parts.append(str(source))
    return "".join(parts)


def content_driven_column_widths(grids: Sequence[TableGrid], columns: int, usable_width: int) -> list[int]:
    """按实际单元格内容（含译文）计算纵向单栏固定列宽，总宽严格等于 usable_width。"""
    if columns <= 0:
        return []
    total_usable = max(int(usable_width), columns)
    if columns == 1:
        return [total_usable]

    max_demand = [0.0] * columns
    sum_demand = [0.0] * columns
    count_demand = [0] * columns
    max_unbreakable = [0] * columns
    span_cells: list[tuple[int, int, float]] = []

    for grid in grids:
        for cell in grid.cells:
            start = cell.column
            end = min(cell.column + cell.colspan, columns)
            if start < 0 or start >= columns or end <= start:
                continue
            raw_text = cell_runs_plain_text(cell.runs).strip()
            lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
            line_w = max((weighted_text_length(line) for line in lines), default=0)
            total_w = sum(weighted_text_length(line) for line in lines)
            unbreakable = max(
                (weighted_text_length(token) for line in lines for token in line.split()),
                default=0,
            )
            demand = float(max(line_w, min(total_w, 60)))
            if end - start == 1:
                if demand > max_demand[start]:
                    max_demand[start] = demand
                if demand > 0:
                    sum_demand[start] += demand
                    count_demand[start] += 1
                if unbreakable > max_unbreakable[start]:
                    max_unbreakable[start] = unbreakable
            else:
                span_cells.append((start, end, demand))

    min_weights = [max(4.0, min(14.0, max_unbreakable[c] * 0.9 + 2.0)) for c in range(columns)]
    pref_weights = []
    for c in range(columns):
        avg = sum_demand[c] / count_demand[c] if count_demand[c] else 0.0
        pref = max_demand[c] * 0.65 + avg * 0.35 + 2.0
        pref_weights.append(max(min_weights[c], min(56.0, pref)))

    for start, end, demand in span_cells:
        span_sum = sum(pref_weights[start:end])
        if demand > span_sum and span_sum > 0:
            deficit = demand - span_sum
            for c in range(start, end):
                share = deficit * (pref_weights[c] / span_sum)
                pref_weights[c] = min(56.0, pref_weights[c] + share)

    floor_emu = min(total_usable // columns, max(int(Emu(MIN_TABLE_COLUMN_WIDTH) * 0.45), 1))
    remaining = total_usable - floor_emu * columns
    weight_sum = sum(pref_weights) or float(columns)
    widths = [floor_emu + int(remaining * (pref_weights[c] / weight_sum)) for c in range(columns)]
    widest_col = max(range(columns), key=lambda c: (pref_weights[c], -c))
    widths[widest_col] += total_usable - sum(widths)
    return widths


def single_column_cell_margin_dxa(cols: int) -> int | None:
    """多列表收窄单元格左右内边距（dxa），减少竖版单栏内折行浪费。"""
    if cols >= DENSE_MULTI_COL_THRESHOLD:
        return DENSE_MULTI_COL_CELL_MARGIN_DXA
    if cols >= WIDE_TABLE_COLUMN_COUNT:
        return MULTI_COL_CELL_MARGIN_DXA
    return None


def prepare_table_input(block: DocumentIRBlock, config: TemplateConfigPackage):
    """计划与 writer 共用实际 HTML 解析和既有大表阈值，输出模型仅驻内存。"""
    model = parse_html_table(block.html)
    strategy = "fallback" if model is None or not model.rows or model.max_columns <= 0 else (
        "expanded" if requires_table_expansion(model, block.html) else "standard")
    return model, strategy


def table_missing_notice_text(block: DocumentIRBlock, *, translated: bool = False) -> str:
    """生成无可用源图坏表的确定性可见缺失提示，供渲染器与证据校验共用。"""
    page_hint = f"第 {block.page_index + 1} 页" if block.page_index is not None else "未知页"
    if translated:
        return f"【原 PDF {page_hint}表格结构异常且无可用源图，表内文字未自动翻译，请对照原 PDF 人工补表】"
    return f"【原 PDF {page_hint}表格结构异常且无可用源图，请对照原 PDF 人工补表】"


def table_continuation_missing_notice_text(fragment: Any, *, translated: bool = False) -> str:
    """生成跨页续表缺失片段（无参考图/源 PDF 裁图）的确定性可见缺失提示。"""
    page_index = fragment.source_span.page_index
    page_hint = f"第 {page_index + 1} 页" if page_index is not None else "未知页"
    if translated:
        return f"【原 PDF {page_hint}续表片段内容为空且无可用源图，该续表片段未自动翻译，请对照原 PDF 人工补表】"
    return f"【原 PDF {page_hint}续表片段内容为空且无可用源图，请对照原 PDF 人工补表】"


def table_annotation_style(text: str, *, is_context: bool | None = None) -> str:
    context = is_table_context_annotation(text) if is_context is None else is_context
    if context:
        return "normal"
    return "long_table_caption" if LONG_TABLE_CAPTION_RE.match((text or "").strip()) else "caption"


def table_config_for_columns(
    template_config: TemplateConfigPackage,
    max_cols: int,
) -> TemplateConfigPackage:
    """计划与写者共用半磅字号；仅显式下限允许宽表额外缩字，窄表间距保持。"""
    current_size = template_config.table_content.font_size
    minimum_size = template_config.table_content.min_font_size
    target_size = None if current_size is None else math.floor(current_size * 2) / 2
    if target_size is not None and minimum_size is not None and max_cols >= WIDE_TABLE_COLUMN_COUNT:
        compact_size = COMPACT_TABLE_FONT_SIZE if max_cols <= 8 else EXTRA_COMPACT_TABLE_FONT_SIZE
        target_size = max(math.ceil(minimum_size * 2) / 2, min(target_size, compact_size))
    style_updates = {"font_size": target_size}
    if max_cols >= WIDE_TABLE_COLUMN_COUNT:
        style_updates.update({
            "alignment": "left",
            "line_spacing": 1.0,
            "space_before": 0,
            "space_after": 0,
            "first_line_indent_pt": 0,
            "left_indent_pt": 0,
            "right_indent_pt": 0,
        })
    elif target_size == current_size:
        return template_config
    table_content = template_config.table_content.model_copy(update=style_updates)
    return template_config.model_copy(update={"table_content": table_content})


class TableRenderError(ValueError):
    """仅投影固定原因和当前 IR 数组索引，不回显 HTML、任意 ID 或内部异常。"""

    def __init__(self, code: Literal["table_render_input", "table_render_geometry", "table_render_failed",
                                     "table_build_limit", "table_html_encoding", "table_html_unsupported_structure"],
                 *, block_index: int) -> None:
        self.code = code
        self.block_index = block_index
        super().__init__(f"表格渲染失败：{code}，块索引={block_index}。")


def iter_grid_rows(grid: TableGrid, *, block_index: int) -> Iterator[tuple[int, list[TableCell]]]:
    """遍历源序锚点和活跃 rowspan；不分配覆盖全表的第二份占位矩阵。"""
    if grid.rows * grid.columns > MAX_GRID_SLOTS:
        raise TableRenderError("table_build_limit", block_index=block_index)
    active: list[TableCell] = []
    index = 0
    for row_index in range(grid.rows):
        active = [cell for cell in active if cell.row + cell.rowspan > row_index]
        row_cells = list(active)
        while index < len(grid.cells) and grid.cells[index].row == row_index:
            cell = grid.cells[index]
            if (cell.rowspan <= 0 or cell.colspan <= 0 or cell.row + cell.rowspan > grid.rows):
                raise TableRenderError("table_render_geometry", block_index=block_index)
            row_cells.append(cell)
            if cell.rowspan > 1:
                active.append(cell)
            index += 1
        row_cells.sort(key=lambda cell: cell.column)
        cursor = 0
        for cell in row_cells:
            if cell.column < cursor or cell.column + cell.colspan > grid.columns:
                raise TableRenderError("table_render_geometry", block_index=block_index)
            cursor = cell.column + cell.colspan
        yield row_index, row_cells
    if index != len(grid.cells):
        raise TableRenderError("table_render_geometry", block_index=block_index)


def repair_table_grid_geometry(grid: TableGrid) -> TableGrid:
    """无损修复合并格越界与碰撞：夹紧超界 rowspan、避让重叠槽位，保留全部单元格文本供人工编辑。"""
    occupied: dict[int, set[int]] = {}
    repaired_cells: list[TableCell] = []
    max_columns = max(1, grid.columns)
    ordered = sorted(grid.cells, key=lambda cell: (cell.row, cell.source_cell_index, cell.column))
    for cell in ordered:
        row = max(0, min(cell.row, grid.rows - 1))
        rowspan = max(1, min(cell.rowspan, grid.rows - row))
        colspan = max(1, cell.colspan)
        column = max(0, cell.column)
        while any(
            col in occupied.get(rr, set())
            for rr in range(row, row + rowspan)
            for col in range(column, column + colspan)
        ):
            column += 1
        for rr in range(row, row + rowspan):
            row_slots = occupied.setdefault(rr, set())
            for col in range(column, column + colspan):
                row_slots.add(col)
        max_columns = max(max_columns, column + colspan)
        repaired_cells.append(
            cell.model_copy(update={"row": row, "column": column, "rowspan": rowspan, "colspan": colspan})
        )
    repaired_cells.sort(key=lambda cell: (cell.row, cell.column, cell.source_cell_index))
    return grid.model_copy(update={"columns": max_columns, "cells": repaired_cells})



class WordTableRendererMixin:
    """封装可编辑 HTML 表格、合并单元格和表注渲染逻辑。"""

    def _render_table(
        self,
        document: Any,
        block: DocumentIRBlock,
        template_config: TemplateConfigPackage,
        *,
        caption_bookmarks: Any | None = None,
        reference_bookmarks: Any | None = None,
        page_break_before: bool = False,
        table_model: HtmlTable | None,
        table_strategy: str,
        annotation_styles: list[str],
        preserve_positions: bool,
        translated: bool = False,
    ) -> list[LocalTarget]:
        targets = self._render_table_captions(
            document,
            block,
            template_config,
            caption_bookmarks=caption_bookmarks,
            page_break_before=page_break_before,
            style_groups=annotation_styles,
            preserve_positions=preserve_positions,
        )
        if table_strategy == "fallback":
            if block.metadata.get("missing_asset_notice") is True:
                paragraph = document.add_paragraph()
                self._fill_paragraph(
                    paragraph,
                    table_missing_notice_text(block, translated=translated),
                    template_config.table_note,
                    terminology=None,
                )
                targets.append(paragraph_target(paragraph, "body"))
            elif not preserve_positions or block.caption_text_alias_index is None:
                self._set_formula_source(document, block.id, "text")
                paragraph = document.add_paragraph()
                self._fill_paragraph(
                    paragraph,
                    block.text or "",
                    template_config.normal,
                    terminology=template_config.terminology,
                    reference_bookmarks=reference_bookmarks,
                )
                targets.append(paragraph_target(paragraph, "body"))
            targets.extend(self._render_table_notes(document, block, template_config, preserve_positions=preserve_positions))
            return targets

        max_cols = table_model.max_columns
        usable_width = self._available_table_width(document)
        table_template_config = table_config_for_columns(template_config, max_cols)
        if table_strategy == "expanded":
            table = self._render_expanded_table(
                document,
                table_model,
                max_cols,
                usable_width,
                table_template_config,
                block_id=block.id,
                reference_bookmarks=reference_bookmarks,
            )
        else:
            table = self._render_standard_html_table(
                document,
                table_model,
                max_cols,
                usable_width,
                table_template_config,
                block_id=block.id,
                reference_bookmarks=reference_bookmarks,
            )
        targets.append(LocalTarget(table._tbl, table.part, "table"))
        targets.extend(self._render_table_notes(document, block, template_config, preserve_positions=preserve_positions))
        return targets

    def _render_standard_html_table(
        self,
        document: Any,
        table_model: HtmlTable,
        max_cols: int,
        usable_width: int,
        template_config: TemplateConfigPackage,
        *,
        block_id: str,
        reference_bookmarks: Any | None = None,
    ) -> Any:
        """渲染常规 HTML table，保留 rowspan/colspan 合并结构。"""

        table = self._add_configured_table(document, len(table_model.rows), max_cols, usable_width, template_config)
        column_widths = self._table_column_widths(max_cols, usable_width)
        occupied: dict[tuple[int, int], bool] = {}
        for row_index, row in enumerate(table_model.rows):
            col_index = 0
            for source_column, cell_model in enumerate(row):
                while occupied.get((row_index, col_index)):
                    col_index += 1
                if col_index >= max_cols:
                    break

                base_cell = table.cell(row_index, col_index)
                end_row = min(row_index + cell_model.rowspan - 1, len(table_model.rows) - 1)
                end_col = min(col_index + cell_model.colspan - 1, max_cols - 1)
                merged_cell = base_cell
                if end_row != row_index or end_col != col_index:
                    merged_cell = base_cell.merge(table.cell(end_row, end_col))
                merged_cell.width = sum(column_widths[col_index : end_col + 1])
                self._set_formula_source(document, block_id, f"html/{row_index}/{source_column}")
                self._fill_table_cell(
                    merged_cell,
                    cell_model,
                    row_index == 0 or cell_model.is_header,
                    template_config,
                    reference_bookmarks=reference_bookmarks,
                )

                for occupied_row in range(row_index, end_row + 1):
                    for occupied_col in range(col_index, end_col + 1):
                        occupied[(occupied_row, occupied_col)] = True
                col_index = end_col + 1

        return table

    def _render_expanded_table(
        self,
        document: Any,
        table_model: HtmlTable,
        max_cols: int,
        usable_width: int,
        template_config: TemplateConfigPackage,
        *,
        block_id: str,
        reference_bookmarks: Any | None = None,
    ) -> Any:
        """大表回退策略：展开跨行跨列，避免巨大复杂表合并导致渲染失败。"""

        rows = expanded_table_rows(table_model)
        table = self._add_configured_table(document, len(rows), max_cols, usable_width, template_config)
        column_widths = self._table_column_widths(max_cols, usable_width)
        for row_index, row in enumerate(rows):
            for col_index in range(max_cols):
                occurrence = row[col_index]
                if occurrence is not None:
                    self._set_formula_source(document, block_id, f"html/{occurrence.source_row}/{occurrence.source_column}")
                table.cell(row_index, col_index).width = column_widths[col_index]
                self._fill_table_cell(
                    table.cell(row_index, col_index),
                    occurrence.cell if occurrence is not None else HtmlCell(text=""),
                    row_index == 0,
                    template_config,
                    reference_bookmarks=reference_bookmarks,
                )

        return table

    def _add_configured_table(
        self,
        document: Any,
        rows: int,
        cols: int,
        usable_width: int,
        template_config: TemplateConfigPackage,
        *,
        column_widths: Sequence[int] | None = None,
        single_column_flow: bool = False,
    ) -> Any:
        table = document.add_table(rows=rows, cols=cols)
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        table.autofit = False
        self._set_table_width(table, usable_width)
        try:
            table.style = template_config.table_style.style_name
        except (KeyError, ValueError):
            table.style = "Table Grid"

        resolved_widths = list(column_widths) if column_widths is not None else self._table_column_widths(cols, usable_width)
        for column, column_width in zip(table.columns, resolved_widths, strict=True):
            column.width = column_width
        if template_config.table_style.border_color:
            self._set_table_borders(table, template_config.table_style.border_color)
        if single_column_flow:
            self._set_table_fixed_layout(table)
            margin_dxa = single_column_cell_margin_dxa(cols)
            if margin_dxa is not None:
                self._set_table_cell_margins(table, left_right_dxa=margin_dxa, top_bottom_dxa=40)
        self._configure_data_table_rows(table)
        return table

    def _table_column_widths(self, cols: int, usable_width: int) -> list[int]:
        if cols <= 0:
            return []
        if cols == 5:
            weights = [0.11, 0.37, 0.21, 0.21, 0.10]
            widths = [int(usable_width * weight) for weight in weights]
            widths[1] += int(usable_width) - sum(widths)
            return widths

        if cols >= WIDE_TABLE_COLUMN_COUNT:
            return self._equal_widths(cols, usable_width)

        min_width = int(Emu(MIN_TABLE_COLUMN_WIDTH))
        if min_width * cols <= usable_width:
            column_width = max(int(usable_width // cols), min_width)
            widths = [column_width for _ in range(cols)]
            widths[-1] += int(usable_width) - sum(widths)
            return widths
        return self._equal_widths(cols, usable_width)

    def _equal_widths(self, cols: int, usable_width: int) -> list[int]:
        column_width = max(int(usable_width // cols), 1)
        widths = [column_width for _ in range(cols)]
        widths[-1] += int(usable_width) - sum(widths)
        return widths

    def _fill_table_cell(
        self,
        cell: Any,
        cell_model: HtmlCell,
        is_header: bool,
        template_config: TemplateConfigPackage,
        *,
        reference_bookmarks: Any | None = None,
    ) -> None:
        cell.text = ""
        paragraph = cell.paragraphs[0]
        cell_content = self._table_cell_content(cell_model, is_header, template_config)
        self._fill_paragraph(
            paragraph,
            cell_content,
            template_config.table_content,
            terminology=template_config.terminology,
            reference_bookmarks=reference_bookmarks,
        )
        self._format_table_cell(cell, is_header, template_config)

    def _format_table_cell(self, cell: Any, is_header: bool, template_config: TemplateConfigPackage) -> None:
        """统一单元格外观，保留窄表的显式段落间距和正文对齐。"""

        paragraph = cell.paragraphs[0]
        self._apply_table_header_run_style(paragraph, is_header, template_config)
        if is_header:
            paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        elif paragraph.alignment is None:
            paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
        paragraph_format = paragraph.paragraph_format
        if paragraph_format.space_before is None:
            paragraph_format.space_before = Pt(0)
        if paragraph_format.space_after is None:
            paragraph_format.space_after = Pt(0)
        if is_header and template_config.table_style.header_fill:
            self._set_cell_fill(cell, template_config.table_style.header_fill)
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER

    def _render_table_captions(
        self,
        document: Any,
        block: DocumentIRBlock,
        template_config: TemplateConfigPackage,
        *,
        caption_bookmarks: Any | None = None,
        page_break_before: bool = False,
        style_groups: list[str],
        preserve_positions: bool,
    ) -> list[LocalTarget]:
        targets = []
        items = annotation_items(block.captions, preserve_positions=preserve_positions)
        for index, (source_index, text) in enumerate(items.items()):
            self._set_formula_source(document, block.id, f"captions/{source_index}")
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.keep_with_next = True
            if page_break_before and index == 0:
                paragraph.paragraph_format.page_break_before = True
            group = style_groups[index]
            if group == "normal":
                self._fill_table_context_paragraph(paragraph, text, template_config)
                targets.append(paragraph_target(paragraph, "context", index))
                continue
            targets.append(paragraph_target(paragraph, "caption", index))
            style = getattr(template_config, group)
            if not self._fill_caption_paragraph(
                paragraph,
                text,
                style,
                terminology=template_config.terminology,
                caption_bookmarks=caption_bookmarks,
            ):
                self._fill_paragraph(
                    paragraph,
                    text,
                    style,
                    terminology=template_config.terminology,
                )

        return targets

    def _render_table_notes(
        self,
        document: Any,
        block: DocumentIRBlock,
        template_config: TemplateConfigPackage,
        *,
        preserve_positions: bool,
    ) -> list[LocalTarget]:
        targets = []
        items = annotation_items(block.footnotes, preserve_positions=preserve_positions)
        for index, (source_index, text) in enumerate(items.items()):
            self._set_formula_source(document, block.id, f"footnotes/{source_index}")
            paragraph = document.add_paragraph()
            targets.append(paragraph_target(paragraph, "note", index))
            self._fill_paragraph(
                paragraph,
                text,
                template_config.table_note,
                terminology=template_config.terminology,
            )

        return targets

    def _apply_table_header_run_style(
        self,
        paragraph: Any,
        is_header: bool,
        template_config: TemplateConfigPackage,
    ) -> None:
        if not is_header or not template_config.table_style.header_bold:
            return
        inside_formula = False
        for child in paragraph._p:
            if child.tag == qn("w:bookmarkStart") and (child.get(qn("w:name")) or "").startswith("md2w_formula_"):
                inside_formula = True
            elif child.tag == qn("w:bookmarkEnd") and inside_formula:
                inside_formula = False
            elif child.tag == qn("w:r") and not inside_formula:
                Run(child, paragraph).bold = True

    def _table_cell_content(
        self,
        cell_model: HtmlCell,
        is_header: bool,
        template_config: TemplateConfigPackage,
    ) -> str:
        content = cell_model.html or cell_model.text
        if is_header and not template_config.table_style.header_bold:
            return TH_TAG_RE.sub("", content)
        return content

    def _available_table_width(self, document: Any) -> int:
        return self._content_width_and_columns(document)[0]

    def _fill_table_context_paragraph(
        self,
        paragraph: Any,
        text: str,
        template_config: TemplateConfigPackage,
    ) -> None:
        self._fill_paragraph(
            paragraph,
            text,
            self._table_context_style(template_config),
            terminology=template_config.terminology,
        )

    def _table_context_style(self, template_config: TemplateConfigPackage) -> TemplateParagraphStyleConfig:
        alignment = template_config.normal.alignment
        if alignment not in {"left", "justify"}:
            alignment = "left"
        return template_config.normal.model_copy(
            update={
                "alignment": alignment,
                "first_line_indent_pt": 0,
                "space_before": template_config.normal.space_before if template_config.normal.space_before is not None else 0,
                "space_after": template_config.normal.space_after if template_config.normal.space_after is not None else 2,
            }
        )

    def _set_table_width(self, table: Any, width: int) -> None:
        table_properties = table._tbl.tblPr
        table_width = table_properties.find(qn("w:tblW"))
        if table_width is None:
            table_width = OxmlElement("w:tblW")
            table_properties.insert(0, table_width)
        table_width.set(qn("w:type"), "dxa")
        table_width.set(qn("w:w"), str(Emu(width).twips))

    def _set_table_fixed_layout(self, table: Any) -> None:
        """强制表格使用固定列宽布局，使超长内容在单元内自动换行而不撑宽页面。"""
        table_properties = table._tbl.tblPr
        layout = table_properties.find(qn("w:tblLayout"))
        if layout is None:
            layout = OxmlElement("w:tblLayout")
            table_properties.insert_element_before(
                layout, "w:tblCellMar", "w:tblLook", "w:tblCaption", "w:tblDescription", "w:tblPrChange",
            )
        layout.set(qn("w:type"), "fixed")

    def _set_table_cell_margins(self, table: Any, *, left_right_dxa: int, top_bottom_dxa: int = 40) -> None:
        """写入表级默认单元格内边距（w:tblCellMar）。"""
        table_properties = table._tbl.tblPr
        existing = table_properties.find(qn("w:tblCellMar"))
        if existing is not None:
            table_properties.remove(existing)
        margins = OxmlElement("w:tblCellMar")
        for side, value in (("top", top_bottom_dxa), ("left", left_right_dxa),
                            ("bottom", top_bottom_dxa), ("right", left_right_dxa)):
            node = OxmlElement(f"w:{side}")
            node.set(qn("w:w"), str(value))
            node.set(qn("w:type"), "dxa")
            margins.append(node)
        table_properties.insert_element_before(
            margins, "w:tblLook", "w:tblCaption", "w:tblDescription", "w:tblPrChange",
        )

    def _set_cell_margins(self, cell: Any, *, left_right_dxa: int, top_bottom_dxa: int = 40) -> None:
        """写入单元格级内边距（w:tcMar），确保在多列竖版表格中收窄留白并自然换行。"""
        tc_pr = cell._tc.get_or_add_tcPr()
        existing = tc_pr.find(qn("w:tcMar"))
        if existing is not None:
            tc_pr.remove(existing)
        margins = OxmlElement("w:tcMar")
        for side, value in (("top", top_bottom_dxa), ("left", left_right_dxa),
                            ("bottom", top_bottom_dxa), ("right", left_right_dxa)):
            node = OxmlElement(f"w:{side}")
            node.set(qn("w:w"), str(value))
            node.set(qn("w:type"), "dxa")
            margins.append(node)
        tc_pr.append(margins)

    def _set_cell_fill(self, cell: Any, fill: str) -> None:
        tc_pr = cell._tc.get_or_add_tcPr()
        shading = tc_pr.find(qn("w:shd"))
        if shading is None:
            shading = OxmlElement("w:shd")
            tc_pr.append(shading)
        shading.set(qn("w:fill"), fill.strip().lstrip("#").upper())

    def _set_table_borders(self, table: Any, color: str) -> None:
        table_properties = table._tbl.tblPr
        borders = table_properties.find(qn("w:tblBorders"))
        if borders is None:
            borders = OxmlElement("w:tblBorders")
            table_properties.append(borders)
        normalized_color = color.strip().lstrip("#").upper()
        for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
            element = borders.find(qn(f"w:{edge}"))
            if element is None:
                element = OxmlElement(f"w:{edge}")
                borders.append(element)
            element.set(qn("w:val"), "single")
            element.set(qn("w:sz"), "4")
            element.set(qn("w:space"), "0")
            element.set(qn("w:color"), normalized_color)

    def _configure_data_table_rows(self, table: Any) -> None:
        for row_index, row in enumerate(table.rows):
            row_properties = row._tr.get_or_add_trPr()
            self._ensure_row_flag(row_properties, "w:cantSplit")
            if row_index == 0:
                self._ensure_row_flag(row_properties, "w:tblHeader", value="true")

    def _ensure_row_flag(self, row_properties: Any, tag: str, *, value: str | None = None) -> None:
        element = row_properties.find(qn(tag))
        if element is None:
            element = OxmlElement(tag)
            row_properties.append(element)
        if value is not None:
            element.set(qn("w:val"), value)

    def _render_table_placeholders(self, document, fragment_ids, assets, image_loader, context, config):
        """占位证明的固定 marker 保持，来源 owner 仍捕获真实诊断和图片段。"""
        import io
        from app.services.document_ir.table_placeholder import TablePlaceholderError, checksum, placeholder_label, source_label, validate_image
        from app.services.renderer.table_placeholder_evidence import marker
        for index, binding in enumerate(context.placeholders):
            if binding.fragment_id not in fragment_ids:
                continue
            content = image_loader(assets[binding.asset_ref])
            if content is None or checksum(content) != binding.asset_sha256:
                raise TablePlaceholderError("table_placeholder_integrity_failed")
            validate_image(content)
            paragraph = document.add_paragraph()
            self._apply_paragraph_style(paragraph, config.table_note)
            start = OxmlElement("w:bookmarkStart")
            start.set(qn("w:id"), str(2_000_000 + index))
            start.set(qn("w:name"), marker(binding))
            paragraph._p.append(start)
            label_run = paragraph.add_run(placeholder_label(binding) + "\n" + source_label(binding) + "\n")
            self._apply_run_style(label_run, config.table_note)
            try:
                shape = paragraph.add_run().add_picture(io.BytesIO(content), width=self._available_table_width(document))
                shape._inline.docPr.set("descr", binding.placeholder_id)
            except Exception:
                raise TablePlaceholderError("table_placeholder_integrity_failed") from None
            end = OxmlElement("w:bookmarkEnd")
            end.set(qn("w:id"), str(2_000_000 + index))
            paragraph._p.append(end)
            context.collector.add(binding.owner_block_id, [paragraph_target(paragraph, "image_fallback")])
