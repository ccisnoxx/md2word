"""从既有网格读取坐标，以原 DOM 文本构造输入上下文，不拥有另一套表格网格。"""
from __future__ import annotations

import json
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from bs4 import BeautifulSoup
from bs4.element import Tag

from app.domains.translation.models import (
    TRANSLATION_ANNOTATION_FIELDS,
    TableTranslationContext,
    TranslationTableAnnotationContext,
    TranslationTableContext,
    TranslationTextItem,
    annotation_item_id,
)
from app.domains.translation.protected_tokens import EncodedTokenBatch, encode
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.logical_table_group import validate_logical_table_groups
from app.services.document_ir.models import DocumentIR
from app.services.document_ir.table_header_review import TableHeaderReviewError
from app.services.tables.grid_builder import build_render_table_grid
from app.services.tables.html_normalizer import TableBuildError


MAX_TABLE_CONTEXT_CHARS = 1024
DEFAULT_MAX_TABLE_CONTEXT_TOTAL_CHARS = 64_000
TABLE_CONTEXT_UNAVAILABLE_FLAG = "table_context_unavailable"
TableContextMode = Literal["off", "best_effort", "strict"]

REASON_LOGICAL_GROUP_INVALID = "table_context_logical_group_invalid"
REASON_GRID_BUILD_FAILED = "table_context_grid_build_failed"
REASON_DOM_MAPPING_MISMATCH = "table_context_dom_mapping_mismatch"
REASON_TABLE_BUDGET_EXCEEDED = "table_context_table_budget_exceeded"
REASON_ITEM_BUDGET_EXCEEDED = "table_context_item_budget_exceeded"


@dataclass(frozen=True, slots=True)
class TableContextBuildResult:
    """整份文档的表格上下文构建结果与脱敏覆盖率指标（计划期与执行期完全同构）。"""

    mode: TableContextMode
    contexts: dict[str, TableTranslationContext] = field(default_factory=dict, repr=False)
    tables_total: int = 0
    tables_applied: int = 0
    tables_fallback: int = 0
    fallback_tables: tuple[tuple[str, str], ...] = ()
    fallback_reason_counts: dict[str, int] = field(default_factory=dict)

    def to_summary(
        self,
        *,
        attached_item_count: int = 0,
        truncated_item_count: int = 0,
        item_budget_fallback_count: int = 0,
    ) -> dict[str, Any]:
        """生成仅含模式、计数与固定原因码的脱敏摘要（不含任何 HTML 或文本正文）。"""
        reason_counts = dict(self.fallback_reason_counts)
        if item_budget_fallback_count > 0:
            reason_counts[REASON_ITEM_BUDGET_EXCEEDED] = (
                reason_counts.get(REASON_ITEM_BUDGET_EXCEEDED, 0) + item_budget_fallback_count
            )
        return {
            "mode": self.mode,
            "context_tables_total": self.tables_total,
            "context_tables_applied": self.tables_applied,
            "context_tables_fallback": self.tables_fallback,
            "attached_item_count": attached_item_count,
            "truncated_item_count": truncated_item_count,
            "fallback_reason_counts": reason_counts,
        }


class TableContextMappingError(ValueError):
    """原 DOM 与共享网格不能可靠关联时的安全错误。"""

    def __init__(self) -> None:
        super().__init__("表格上下文无法与原始单元格可靠对应。")


def context_char_count(context: TableTranslationContext) -> int:
    """预算计入独立 context JSON 值的字符，包括字段、坐标和 JSON 空白。"""
    return len(json.dumps(context.to_payload(), ensure_ascii=False, indent=2))


def _context_cell_text(cell: Tag) -> str:
    """只在明确换行或块级边界分隔文字，普通内联节点仍连续，数学子树整体排除。"""
    projected = deepcopy(cell)
    for equation in projected.find_all("eq"):
        equation.decompose()
    for boundary in projected.find_all(["br", "hr", "p", "div", "li", "ul", "ol", "dl", "dt", "dd", "blockquote", "pre"]):
        if boundary.name in {"br", "hr"}:
            boundary.replace_with("\n")
        else:
            boundary.insert_before("\n")
            boundary.insert_after("\n")
    return "".join(str(node) for node in projected.find_all(string=True)).strip()


class TableContextBuilder:
    """保留原非空节点索引，只投影明确表头与同行覆盖格，不推测语义分组。"""

    def build(self, document_ir: DocumentIR, items: tuple[TranslationTextItem, ...]) -> dict[str, TableTranslationContext]:
        """保持历史严格接口：构建失败即抛出 TableContextMappingError。"""
        return self.build_with_metrics(document_ir, items, mode="strict").contexts

    def build_with_metrics(
        self,
        document_ir: DocumentIR,
        items: tuple[TranslationTextItem, ...],
        *,
        mode: TableContextMode = "strict",
        max_table_context_chars: int = DEFAULT_MAX_TABLE_CONTEXT_TOTAL_CHARS,
    ) -> TableContextBuildResult:
        """按表级确定性构建上下文；表级回退决策仅依赖整份 document_ir 与固定预算，与 items 切片无关。"""
        if mode == "off":
            return TableContextBuildResult(mode="off")

        requested = {item.id for item in items}
        contexts: dict[str, TableTranslationContext] = {}
        groups = document_ir.metadata.logical_table_groups
        include_annotations = document_ir.metadata.translation_item_scope == "annotations-v1"
        group_by_block = {
            fragment.block_id: group.logical_group_id
            for group in groups for fragment in group.fragments if fragment.block_id is not None
        } if include_annotations else {}
        reviews = {fragment.block_id: fragment.header_review
                   for group in groups for fragment in group.fragments
                   if fragment.header_review is not None}

        table_blocks = [(block_index, block) for block_index, block in enumerate(document_ir.blocks) if block.type == "table"]
        if reviews or group_by_block:
            try:
                validate_logical_table_groups(document_ir)
            except (DocumentIntegrityError, TableHeaderReviewError, ValueError):
                if mode == "strict":
                    raise
                fallbacks = tuple((block.id, REASON_LOGICAL_GROUP_INVALID) for _idx, block in table_blocks)
                return TableContextBuildResult(
                    mode=mode,
                    contexts={},
                    tables_total=len(table_blocks),
                    tables_applied=0,
                    tables_fallback=len(table_blocks),
                    fallback_tables=fallbacks,
                    fallback_reason_counts={REASON_LOGICAL_GROUP_INVALID: len(table_blocks)} if table_blocks else {},
                )

        tables_total = len(table_blocks)
        tables_applied = 0
        fallback_tables: list[tuple[str, str]] = []
        reason_counter: Counter[str] = Counter()

        for block_index, block in table_blocks:
            table_annotation_contexts: dict[str, TableTranslationContext] = {}
            if include_annotations:
                for annotation_field in TRANSLATION_ANNOTATION_FIELDS:
                    for index, value in enumerate(getattr(block, annotation_field)):
                        if value.strip():
                            item_id = annotation_item_id(block.id, annotation_field, index)
                            table_annotation_contexts[item_id] = TranslationTableAnnotationContext(
                                item_id=item_id, table_block_id=block.id, logical_group_id=group_by_block.get(block.id),
                                annotation_field=annotation_field, annotation_index=index,
                            )

            has_requested_html = any(item_id.startswith(f"{block.id}.html.") for item_id in requested)
            if not block.html:
                if table_annotation_contexts:
                    tables_applied += 1
                    for item_id, ctx in table_annotation_contexts.items():
                        if item_id in requested:
                            contexts[item_id] = ctx
                continue
            if mode == "strict" and not has_requested_html:
                # 严格模式沿用历史惰性行为：仅请求表注释而不请求 HTML 节点时不强建网格。
                for item_id, ctx in table_annotation_contexts.items():
                    if item_id in requested:
                        contexts[item_id] = ctx
                if table_annotation_contexts:
                    tables_applied += 1
                continue

            table_cell_contexts, failure_reason = self._build_single_table_html_contexts(
                block,
                block_index=block_index,
                header_review=reviews.get(block.id),
            )
            if failure_reason is not None:
                if mode == "strict":
                    raise TableContextMappingError()
                fallback_tables.append((block.id, failure_reason))
                reason_counter[failure_reason] += 1
                continue

            if mode == "best_effort":
                table_total_chars = sum(context_char_count(ctx) for ctx in table_cell_contexts.values()) + sum(
                    context_char_count(ctx) for ctx in table_annotation_contexts.values()
                )
                if table_total_chars > max_table_context_chars:
                    fallback_tables.append((block.id, REASON_TABLE_BUDGET_EXCEEDED))
                    reason_counter[REASON_TABLE_BUDGET_EXCEEDED] += 1
                    continue

            tables_applied += 1
            for item_id, ctx in table_annotation_contexts.items():
                if item_id in requested:
                    contexts[item_id] = ctx
            for item_id, ctx in table_cell_contexts.items():
                if item_id in requested:
                    contexts[item_id] = ctx

        return TableContextBuildResult(
            mode=mode,
            contexts=contexts,
            tables_total=tables_total,
            tables_applied=tables_applied,
            tables_fallback=len(fallback_tables),
            fallback_tables=tuple(fallback_tables),
            fallback_reason_counts=dict(reason_counter),
        )

    @staticmethod
    def _build_single_table_html_contexts(
        block,
        *,
        block_index: int,
        header_review,
    ) -> tuple[dict[str, TableTranslationContext], str | None]:
        """为单张表的全部非空 HTML 单元格文本节点构造上下文；失败时返回固定受控原因码。"""
        soup = BeautifulSoup(block.html or "", "html.parser")
        # caption 等非单元格正文仍走旧翻译路径；临时网格只读取格内内容。
        grid_soup = deepcopy(soup)
        outside_text = [node for node in grid_soup.find_all(string=True)
                        if str(node).strip() and node.find_parent(["td", "th"]) is None]
        for node in outside_text:
            node.extract()
        grid_block = block.model_copy(update={"html": str(grid_soup)}) if outside_text else block
        try:
            built = build_render_table_grid(grid_block, block_index=block_index, header_review=header_review)
        except (TableBuildError, TableHeaderReviewError, ValueError):
            return {}, REASON_GRID_BUILD_FAILED
        # 两种 parser 的隐式闭合可能不同，不能按 zip 静默截断或改变原节点归属。
        rows = soup.find_all("tr")
        if len(rows) != built.grid.rows or any(row.find_parent("tr") is not None for row in rows):
            return {}, REASON_DOM_MAPPING_MISMATCH
        source_cells = {}
        for row_index, row in enumerate(rows):
            for cell_index, cell in enumerate(row.find_all(["th", "td"])):
                if cell.find_parent(["th", "td"]) is not None or cell.find_parent("tr") is not row:
                    return {}, REASON_DOM_MAPPING_MISMATCH
                source_cells[(row_index, cell_index)] = cell
        grid_cells = {(cell.source_row_index, cell.source_cell_index): cell for cell in built.grid.cells}
        if source_cells.keys() != grid_cells.keys():
            return {}, REASON_DOM_MAPPING_MISMATCH
        by_dom_id = {id(source_cells[key]): grid_cells[key] for key in grid_cells}
        scopes = {cell.id: (source_cells[key].get("scope") or "").lower() for key, cell in grid_cells.items()}
        column_headers = {
            cell.id for key, cell in grid_cells.items()
            if cell.is_header and scopes[cell.id] not in {"row", "rowgroup"}
            and (cell.row in built.grid.header_rows or scopes[cell.id] in {"col", "colgroup"})
        }
        texts = {
            grid_cells[key].id: _context_cell_text(cell)
            for key, cell in source_cells.items()
        }
        table_contexts: dict[str, TableTranslationContext] = {}
        text_index = 0
        for node in soup.find_all(string=True):
            if not str(node).strip():
                continue
            item_id = f"{block.id}.html.{text_index:04d}"
            text_index += 1
            if node.find_parent("eq") is not None:
                continue
            dom_cell = node.find_parent(["td", "th"])
            if dom_cell is None:
                continue
            cell = by_dom_id.get(id(dom_cell))
            if cell is None:
                return {}, REASON_DOM_MAPPING_MISMATCH
            headers = tuple(texts[other.id] for other in built.grid.cells if (
                other.id in column_headers and other.row < cell.row
                and other.column < cell.column + cell.colspan
                and cell.column < other.column + other.colspan and texts[other.id]
            ))
            parameters = tuple(texts[other.id] for other in built.grid.cells if (
                other.id != cell.id and other.row <= cell.row < other.row + other.rowspan
                and texts[other.id]
            ))
            table_contexts[item_id] = TranslationTableContext(
                item_id=item_id, table_id=built.grid.table_id, row=cell.row, column=cell.column,
                rowspan=cell.rowspan, colspan=cell.colspan, header_path=headers, row_parameters=parameters,
            )
        return table_contexts, None

    def encode_and_select(
        self, raw: dict[str, TableTranslationContext], encoded: EncodedTokenBatch, *, max_chars: int,
    ) -> tuple[TableTranslationContext, ...]:
        """先保护全部技术文字，再按每项剩余空间选择完整段；不截断任何占位符。"""
        selected, _truncated, _fallback = self.encode_and_select_with_metrics(
            raw, encoded, max_chars=max_chars, best_effort=False,
        )
        return selected

    def encode_and_select_with_metrics(
        self,
        raw: dict[str, TableTranslationContext],
        encoded: EncodedTokenBatch,
        *,
        max_chars: int,
        best_effort: bool = False,
    ) -> tuple[tuple[TableTranslationContext, ...], int, int]:
        """返回 (筛选后上下文元组, 截断项数, 因单格骨架超剩余预算放弃上下文的项数)。"""
        selected = [raw[item.id] for item in encoded.items if item.id in raw]
        # dummy 只占用正文命名空间，既不发给 Provider，也不进入正文 ledger。
        fields = [TranslationTextItem("reserved", encoded.namespace)]
        for context in selected:
            if isinstance(context, TranslationTableContext):
                for text in (*context.header_path, *context.row_parameters):
                    fields.append(TranslationTextItem(str(len(fields)), text))
        protected = iter(encode(tuple(fields)).items[1:])
        body_lengths = {item.id: len(item.text) for item in encoded.items}
        result: list[TableTranslationContext] = []
        truncated_count = 0
        item_budget_fallback_count = 0
        for context in selected:
            remaining = max_chars - body_lengths[context.item_id]
            if isinstance(context, TranslationTableAnnotationContext):
                if best_effort and context_char_count(context) > remaining:
                    item_budget_fallback_count += 1
                    continue
                result.append(context)
                continue
            headers = tuple(next(protected).text for _ in context.header_path)
            parameters = tuple(next(protected).text for _ in context.row_parameters)
            limit = min(MAX_TABLE_CONTEXT_CHARS, remaining)
            skeleton = replace(context, header_path=(), row_parameters=(), truncated=bool(headers or parameters))
            if best_effort and context_char_count(skeleton) > remaining:
                item_budget_fallback_count += 1
                continue
            chosen = skeleton
            omitted = False
            for field_name, segments in (("header_path", headers), ("row_parameters", parameters)):
                for segment in segments:
                    candidate = replace(chosen, **{field_name: (*getattr(chosen, field_name), segment)}, truncated=False)
                    if context_char_count(candidate) <= limit:
                        chosen = candidate
                    else:
                        omitted = True
            final_ctx = replace(chosen, truncated=omitted)
            if final_ctx.truncated:
                truncated_count += 1
            result.append(final_ctx)
        return tuple(result), truncated_count, item_budget_fallback_count
