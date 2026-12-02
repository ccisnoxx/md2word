"""DocumentIR 渲染准备阶段：在创建 Word 对象前冻结布局、表格与渲染计划。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import time
from types import SimpleNamespace
from typing import Any

from docx.image.exceptions import (
    InvalidImageStreamError,
    UnexpectedEndOfFileError,
    UnrecognizedImageError,
)
from docx.image.image import Image as DocxImage

from app.services.document_ir.integrity import DocumentIntegrityError, build_page_counts, is_visible_body_block
from app.services.document_ir.mineru_package import (
    DEFAULT_IMAGE_RESOURCE_BUDGET,
    ImageDecompressionBombError,
    ImageResourceBudget,
    image_exceeds_single_budget,
    inspect_image_header,
)
from app.services.document_ir.logical_table_group import validate_logical_table_groups
from app.services.document_ir.models import DocumentIR, DocumentIRAsset, DocumentIRBlock
from app.services.document_ir.source_item_ledger import validate_source_item_ledgers
from app.services.document_ir.table_figure import TABLE_FIGURE_FIELD
from app.services.document_ir.table_placeholder import (
    decode_placeholders,
    missing_notice_table_block_ids,
    missing_notice_table_pointers,
)
from app.services.failure_context import attach_failure_context
from app.services.renderer.block_evidence import RenderCollector
from app.services.renderer.errors import RECOVERABLE_OBJECT_RENDER_ERRORS
from app.services.renderer.layout_plan import (
    LEGACY_LAYOUT_STRATEGY,
    LayoutPlan,
    LayoutStrategy,
    _block_page_index,
    build_layout_plan,
    is_single_column_strategy,
)
from app.services.renderer.logical_table_plan import (
    LogicalTableRenderPlan,
    _build_current,
    build_content_table_plan,
)
from app.services.renderer.render_evidence_validation import render_contract_failure
from app.services.renderer.render_plan import RenderPlan, ResourceIdentity, build_render_plan
from app.services.renderer.table_renderer import TableRenderError, prepare_table_input
from app.services.renderer.template_config import TemplateConfigPackage
from app.services.tables.html_normalizer import (
    MAX_CELLS,
    MAX_GRID_SLOTS,
    MAX_OCCUPANCY_CHECKS,
    MAX_RAW_HTML_BYTES,
)


_PREFLIGHT_IMAGE_ERRORS = (InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError)


@dataclass(frozen=True, slots=True)
class RenderObjectPreflightResult:
    """单栏渲染前只读对象预检结果：一次性汇总白名单内的可恢复坏表与坏图。"""

    table_block_ids: tuple[str, ...] = ()
    image_block_ids: tuple[str, ...] = ()
    budget_exceeded: bool = False

    @property
    def has_degradations(self) -> bool:
        return bool(self.table_block_ids or self.image_block_ids)


def _has_illegal_xml_chars(text: str) -> bool:
    """检查文本是否包含 lxml/OOXML 拒绝的 XML 1.0 非法控制字符或孤立代理项。"""
    for ch in text:
        code = ord(ch)
        if not (
            code in (0x09, 0x0A, 0x0D)
            or 0x20 <= code <= 0xD7FF
            or 0xE000 <= code <= 0xFFFD
            or 0x10000 <= code <= 0x10FFFF
        ):
            return True
    return False


def _grid_has_illegal_xml_chars(grid: Any) -> bool:
    for cell in grid.cells:
        for run in cell.runs:
            if run.source and _has_illegal_xml_chars(run.source):
                return True
    return False


def preflight_single_column_render_objects(
    document_ir: DocumentIR,
    *,
    layout_strategy: LayoutStrategy,
    image_loader: Callable[[DocumentIRAsset], bytes | None],
    deadline_monotonic: float | None = None,
    image_budget: ImageResourceBudget = DEFAULT_IMAGE_RESOURCE_BUDGET,
) -> RenderObjectPreflightResult:
    """渲染前单遍只读预检：收集全部可恢复坏表/坏图，严守完整性与缺失字节（V7）红线。"""
    if not is_single_column_strategy(layout_strategy) or document_ir.metadata.legacy_value_column_replay is not None:
        return RenderObjectPreflightResult()

    validate_source_item_ledgers(document_ir)
    if document_ir.metadata.logical_table_groups_version is not None:
        validate_logical_table_groups(document_ir)

    def _over_budget() -> bool:
        return deadline_monotonic is not None and time.perf_counter() > deadline_monotonic

    indices = {block.id: index for index, block in enumerate(document_ir.blocks)}
    placeholder_ids = {item.fragment_id for item in decode_placeholders(document_ir)}
    missing_notice_pointers = missing_notice_table_pointers(document_ir)
    missing_notice_blocks = missing_notice_table_block_ids(document_ir)

    bad_table_ids: list[str] = []
    bad_image_ids: list[str] = []
    covered_table_ids: set[str] = set()

    for group in document_ir.metadata.logical_table_groups:
        if _over_budget():
            return RenderObjectPreflightResult(
                table_block_ids=tuple(dict.fromkeys(bad_table_ids)),
                image_block_ids=tuple(dict.fromkeys(bad_image_ids)),
                budget_exceeded=True,
            )
        covered_owners = {
            fragment.render_owner_block_id
            for fragment in group.fragments
            if fragment.upstream_coverage is not None
        }
        group_candidate_ids: list[str] = []
        html_bytes = cells = slots = checks = 0
        for fragment in group.fragments:
            if _over_budget():
                return RenderObjectPreflightResult(
                    table_block_ids=tuple(dict.fromkeys(bad_table_ids)),
                    image_block_ids=tuple(dict.fromkeys(bad_image_ids)),
                    budget_exceeded=True,
                )
            if fragment.block_id is not None:
                covered_table_ids.add(fragment.block_id)
            if (
                fragment.block_id is None
                or fragment.fragment_id in placeholder_ids
                or fragment.source_span.json_pointer in missing_notice_pointers
                or (
                    fragment.block_id in missing_notice_blocks
                    and not (document_ir.blocks[indices[fragment.block_id]].html or "").strip()
                )
            ):
                continue
            index = indices[fragment.block_id]
            block = document_ir.blocks[index]
            if (
                not is_visible_body_block(block)
                or TABLE_FIGURE_FIELD in block.metadata
                or fragment.value_column_review is not None
            ):
                continue
            group_candidate_ids.append(block.id)
            try:
                try:
                    encoded_len = len((block.html or "").encode("utf-8"))
                except UnicodeEncodeError:
                    raise TableRenderError("table_html_encoding", block_index=index) from None
                if html_bytes + encoded_len > MAX_RAW_HTML_BYTES:
                    raise TableRenderError("table_build_limit", block_index=index)
                current, _repaired = _build_current(
                    block, index, fragment.header_review, repair_merge_geometry=True,
                )
                if _grid_has_illegal_xml_chars(current.grid):
                    raise TableRenderError("table_render_failed", block_index=index)
                if fragment.block_id in covered_owners and block.html != fragment.raw_html:
                    source_block = block.model_copy(update={"html": fragment.raw_html})
                    original, _ = _build_current(
                        source_block, index, fragment.header_review, repair_merge_geometry=True,
                    )
                    if (
                        (original.grid.rows, original.grid.columns) != (current.grid.rows, current.grid.columns)
                        or [(c.row, c.column, c.rowspan, c.colspan) for c in original.grid.cells]
                        != [(c.row, c.column, c.rowspan, c.colspan) for c in current.grid.cells]
                    ):
                        raise TableRenderError("table_render_geometry", block_index=index)
                next_cells = cells + len(current.grid.cells)
                next_slots = slots + current.grid.rows * current.grid.columns
                next_checks = checks + sum(c.rowspan * c.colspan for c in current.grid.cells)
                if next_cells > MAX_CELLS or next_slots > MAX_GRID_SLOTS or next_checks > MAX_OCCUPANCY_CHECKS:
                    # 组累计超限需将本组剩余候选片段一并降级，避免残缺组继续触发限额。
                    bad_table_ids.extend(group_candidate_ids)
                    break
                html_bytes += encoded_len
                cells, slots, checks = next_cells, next_slots, next_checks
            except RECOVERABLE_OBJECT_RENDER_ERRORS as error:
                if getattr(error, "code", None) == "table_build_limit" and len(group_candidate_ids) > 1:
                    bad_table_ids.extend(group_candidate_ids)
                    break
                bad_table_ids.append(block.id)

    for index, block in enumerate(document_ir.blocks):
        if _over_budget():
            return RenderObjectPreflightResult(
                table_block_ids=tuple(dict.fromkeys(bad_table_ids)),
                image_block_ids=tuple(dict.fromkeys(bad_image_ids)),
                budget_exceeded=True,
            )
        if (
            block.type != "table"
            or block.id in covered_table_ids
            or not is_visible_body_block(block)
            or TABLE_FIGURE_FIELD in block.metadata
            or (block.metadata.get("missing_asset_notice") is True and not (block.html or "").strip())
            or not (block.html or "").strip()
        ):
            continue
        try:
            current, _repaired = _build_current(block, index, repair_merge_geometry=True)
            if _grid_has_illegal_xml_chars(current.grid):
                raise TableRenderError("table_render_failed", block_index=index)
        except RECOVERABLE_OBJECT_RENDER_ERRORS:
            bad_table_ids.append(block.id)

    assets_by_id = {asset.id: asset for asset in document_ir.assets}
    for block in document_ir.blocks:
        if _over_budget():
            return RenderObjectPreflightResult(
                table_block_ids=tuple(dict.fromkeys(bad_table_ids)),
                image_block_ids=tuple(dict.fromkeys(bad_image_ids)),
                budget_exceeded=True,
            )
        if (
            block.type != "image"
            or not is_visible_body_block(block)
            or TABLE_FIGURE_FIELD in block.metadata
            or block.metadata.get("missing_asset_notice") is True
        ):
            continue
        asset = assets_by_id.get(block.asset_ref or "")
        if asset is None:
            continue
        content = image_loader(asset)
        # V7 红线：未登记的缺失资产字节属于存储/完整性故障，绝不降级为 missing_notice。
        if not content:
            continue
        if (
            asset.checksum_sha256
            and asset.checksum_sha256.removeprefix("sha256:") != hashlib.sha256(content).hexdigest()
        ):
            raise DocumentIntegrityError(
                "DocumentIR→DOCX",
                {"blocking_quality_flags": ["ir_docx_integrity:image_checksum_mismatch"]},
            )
        try:
            header = inspect_image_header(
                content,
                hard_max_pixels=image_budget.hard_decompression_bomb_pixels,
            )
        except ImageDecompressionBombError:
            bad_image_ids.append(block.id)
            continue
        if header is None or image_exceeds_single_budget(header.width, header.height, header.mode, image_budget):
            bad_image_ids.append(block.id)
            continue
        try:
            decoded = DocxImage.from_blob(content)
        except _PREFLIGHT_IMAGE_ERRORS:
            bad_image_ids.append(block.id)
            continue
        if decoded.px_width <= 0 or decoded.px_height <= 0:
            bad_image_ids.append(block.id)

    return RenderObjectPreflightResult(
        table_block_ids=tuple(dict.fromkeys(bad_table_ids)),
        image_block_ids=tuple(dict.fromkeys(bad_image_ids)),
        budget_exceeded=False,
    )


@dataclass(frozen=True, slots=True)
class PreparedRender:
    """单次渲染的冻结输入；后续 writer 只消费这里的计划，不再重建。

    字典字段是由计划派生的只读索引，在分发阶段按块/单元查找，避免每个操作重复构建。
    """

    layout_plan: LayoutPlan
    table_plan: LogicalTableRenderPlan
    tables: dict[str, tuple[Any, str]]
    plan: RenderPlan
    collector: RenderCollector
    blocks: dict[str, DocumentIRBlock]
    decisions: dict[str, Any]
    native_units: dict[Any, Any]
    unit_contracts: dict[str, Any]


def _source_page_context(document_ir: DocumentIR) -> dict[str, Any]:
    """失败任务没有交付结果，总页数只能随失败定位一起带出。"""
    counts = build_page_counts(document_ir) or {}
    return {"source_page_count": counts.get("source_page_count"), "page_count_basis": counts.get("page_count_basis")}


def _attach_plan_failure_context(error: BaseException, document_ir: DocumentIR, operation_kind: str,
                                 block: DocumentIRBlock | None = None) -> None:
    """计划阶段尚无操作序号；只有能归属到具体块时才带页码，否则按文档级失败展示。"""
    attach_failure_context(error, operation_index=None, operation_kind=operation_kind, section_id=None,
                           block_ids=[block.id] if block is not None else [],
                           source_page_index=_block_page_index(block) if block is not None else None, unit_id=None,
                           **_source_page_context(document_ir))


def prepare_render(
    document_ir: DocumentIR,
    template_config: TemplateConfigPackage,
    resources: ResourceIdentity,
    *,
    layout_strategy: LayoutStrategy = LEGACY_LAYOUT_STRATEGY,
    wide_table_landscape_enabled: bool = False,
    template_margins_emu: tuple[int, int, int, int] | None = None,
) -> PreparedRender:
    """依次构建布局计划、内容表格计划、表格输入和 RenderPlan；每一步失败都带计划阶段定位后原样抛出。"""

    validate_source_item_ledgers(document_ir)
    try:
        layout_plan = build_layout_plan(document_ir, layout_strategy=layout_strategy)
    except Exception as error:
        _attach_plan_failure_context(error, document_ir, "layout_plan")
        raise
    try:
        table_plan = build_content_table_plan(document_ir, layout_plan)
    except Exception as error:
        _attach_plan_failure_context(error, document_ir, "table_plan",
                                     document_ir.blocks[error.block_index] if isinstance(error, TableRenderError) else None)
        raise
    grid_by_block = {fragment.source.block_id: fragment.render.grid for unit in table_plan.units
                    for fragment in unit.fragments if fragment.render is not None}
    tables = {}
    for block in document_ir.blocks:
        if block.type != "table":
            continue
        if block.id in grid_by_block:
            tables[block.id] = (SimpleNamespace(rows=range(grid_by_block[block.id].rows),
                max_columns=grid_by_block[block.id].columns), "standard")
            continue
        try:
            tables[block.id] = prepare_table_input(block, template_config)
        except Exception as error:
            _attach_plan_failure_context(error, document_ir, "table_prepare", block)
            raise
    try:
        plan = build_render_plan(document_ir, layout_plan=layout_plan, effective_config=template_config,
            resource_identity=resources, table_models={key: value[0] for key, value in tables.items()},
            table_strategies={key: value[1] for key, value in tables.items()}, logical_table_plan=table_plan,
            wide_table_landscape_enabled=wide_table_landscape_enabled,
            template_margins_emu=template_margins_emu)
        collector = RenderCollector(document_ir, plan)
    except (ValueError, TypeError, UnicodeError) as error:
        failure = render_contract_failure(error)
        _attach_plan_failure_context(failure, document_ir, "render_plan")
        raise failure from None
    except Exception as error:
        _attach_plan_failure_context(error, document_ir, "render_plan")
        raise
    return PreparedRender(
        layout_plan=layout_plan, table_plan=table_plan, tables=tables, plan=plan, collector=collector,
        blocks={block.id: block for block in document_ir.blocks},
        decisions={decision.block_id: decision for decision in plan.decisions},
        native_units={unit.key: unit for unit in table_plan.units},
        unit_contracts={unit.unit_id: unit for unit in plan.table_units},
    )
