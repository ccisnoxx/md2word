"""逻辑表输出计划的唯一 owner；源账本与当前 HTML 渲染视图保持分离。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from app.services.document_ir.integrity import is_visible_body_block
from app.services.document_ir.logical_table_group import VERSION as LOGICAL_TABLE_GROUPS_VERSION
from app.services.document_ir.logical_table_group import validate_logical_table_groups
from app.services.document_ir.models import DocumentIR, DocumentIRBlock, LogicalTableGroup, TableFragment
from app.services.document_ir.table_annotations import (
    annotation_items, continuation_caption, is_table_context_annotation, preserves_annotation_positions,
    read_table_annotation_source,
)
from app.services.document_ir.table_header_review import TableHeaderReview
from app.services.document_ir.table_value_column_review import (
    TableValueColumnReview, TableValueColumnReviewError, resolve_table_value_column_review,
)
from app.services.tables.quality import LEGACY_VALIDATOR_VERSION, LegacyValueColumnReplay, ValidatorVersion
from app.services.tables.validator import document_table_validator_version
from app.services.renderer.layout_plan import (
    LayoutPage, LayoutPlan, LayoutRegion, is_single_column_strategy, split_two_col_blocks,
)
from app.services.renderer.table_renderer import (
    TableRenderError, cell_runs_plain_text, iter_grid_rows, repair_table_grid_geometry, weighted_text_length,
)
from app.services.tables.grid_builder import RenderTableBuildResult, build_render_table_grid
from app.services.tables.html_normalizer import (
    MAX_CELLS, MAX_GRID_SLOTS, MAX_OCCUPANCY_CHECKS, MAX_RAW_HTML_BYTES, TableBuildError,
)
from app.services.tables.models import TableGrid, canonical_sha256


TABLE_RENDERING_VERSION = "table-rendering/v1"
TABLE_RENDERING_POLICY = "logical-table-renderer/v1"
QUALITY_BLOCKERS = frozenset({
    "table_fragment_missing", "table_render_layout_incompatible",
})
QUALITY_WARNINGS = frozenset({
    "table_render_header_not_removed",
    "table_render_continuation_uncertain",
    "table_merge_geometry_repaired",
    "table_wide_exceeds_landscape",
})
SAFE_COUNT_KEYS = (
    "source_table_block_count", "output_table_count", "consumed_block_count", "fragment_count",
    "empty_fragment_count", "missing_fragment_count",
)


@dataclass(frozen=True, slots=True)
class FragmentRenderPlan:
    """一条真实来源对应一条输出记录；零行和共享表头不伪造新 Word 行。"""

    source: TableFragment
    block_index: int | None
    render: RenderTableBuildResult | None
    removed_header_rows: int
    output_start: int
    output_end: int
    bookmark: str | None
    bookmark_id: int | None
    upstream_covered_rows: tuple[int, int] | None = None
    value_column_finding_ids: tuple[str, ...] = ()

    @property
    def status(self) -> str:
        if self.render is None:
            return self.source.html_state
        return "header_only" if self.output_start == self.output_end else "rendered"


@dataclass(frozen=True, slots=True)
class TableRenderUnit:
    """一个输出原生表，包含可由实际 OOXML 核对的来源覆盖与行区间。"""

    key: str
    logical_group_id: str
    anchor_block_index: int
    fragments: tuple[FragmentRenderPlan, ...]
    is_group_primary: bool
    columns: int
    rows: int
    header_rows: int
    captions: tuple[str, ...]
    footnotes: tuple[str, ...]
    blocking_quality_flags: tuple[str, ...]
    warning_flags: tuple[str, ...]
    continuation_diagnostics: tuple[str, ...]
    row_cant_split: tuple[bool, ...] = ()


@dataclass(frozen=True, slots=True)
class LogicalTableRenderPlan:
    """调用局部计划；renderer 和 evidence 从相同输入独立重建，不存实例缓存。"""

    units: tuple[TableRenderUnit, ...]
    consumed_block_ids: frozenset[str]
    input_sha256: str

    def output_pages(self, layout: LayoutPlan) -> list[LayoutPage]:
        """仅输出账跳过续片；原 LayoutPlan 仍完整保留所有来源块。"""
        pages = []
        for page in layout.pages:
            regions = [LayoutRegion(region.kind, [block for block in region.blocks
                       if block.id not in self.consumed_block_ids]) for region in page.regions]
            regions = [region for region in regions if region.blocks]
            consumed_page = any(block.id in self.consumed_block_ids for region in page.regions for block in region.blocks)
            empty_source_page = any(fragment.render is None and fragment.source.source_span.page_index == page.index
                                    for unit in self.units for fragment in unit.fragments)
            if regions or not (consumed_page or empty_source_page):
                pages.append(replace(page, regions=regions))
        return pages


LONG_ROW_CANT_SPLIT_WEIGHTED_CHARS = 240
LONG_ROW_CANT_SPLIT_EXPLICIT_LINES = 6


def _plan_row_cant_split(
    fragment_plans: list[FragmentRenderPlan],
    header_rows: int,
    *,
    single_column: bool,
) -> tuple[bool, ...]:
    """按策略生成逐行 cantSplit 计划；旧策略恒为全 True，单栏策略对超长说明行放开跨页。"""
    rendered = [item for item in fragment_plans if item.render is not None and item.status != "header_only"]
    total_rows = max((item.output_end for item in rendered), default=0)
    if not single_column:
        return tuple(True for _ in range(total_rows))
    flags = [True] * total_rows
    for fragment in rendered:
        for source_row, owners in iter_grid_rows(fragment.render.grid, block_index=fragment.block_index):
            if source_row < fragment.removed_header_rows:
                continue
            output_row = fragment.output_start + source_row - fragment.removed_header_rows
            if output_row < header_rows or output_row >= total_rows:
                continue
            if any(owner.rowspan > 1 for owner in owners):
                flags[output_row] = True
                continue
            is_long = False
            for owner in owners:
                text = cell_runs_plain_text(owner.runs).strip()
                if not text:
                    continue
                if (
                    weighted_text_length(text) >= LONG_ROW_CANT_SPLIT_WEIGHTED_CHARS
                    or text.count("\n") + 1 >= LONG_ROW_CANT_SPLIT_EXPLICIT_LINES
                ):
                    is_long = True
                    break
            flags[output_row] = not is_long
    return tuple(flags)


def _unique(values: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value.strip() for value in values if value.strip()))


def _header_prefix(grid: TableGrid, *, block_index: int) -> int:
    """读取单片 Grid 的人工前缀，或确定 span 闭合的显式上游前缀。"""
    review = grid.source_fragments[0].header_review
    if review is not None:
        return review.header_row_count
    count = 0
    for row, owners in iter_grid_rows(grid, block_index=block_index):
        if (not owners or any(not cell.is_header for cell in owners)
                or sum(cell.colspan for cell in owners) != grid.columns):
            break
        count = row + 1
    if any(cell.row < count < cell.row + cell.rowspan for cell in grid.cells):
        return 0
    return count


def _inferred_repeat_header_rows(grid: TableGrid, *, block_index: int) -> int:
    """单栏模式下源表缺少 <th> 且无人工校核时，按首行 span 闭合保守推断 1–3 行跨页重复表头（仅用于 tblHeader）。"""
    if grid.rows < 2 or grid.source_fragments[0].header_review is not None:
        return 0
    rows_iter = iter_grid_rows(grid, block_index=block_index)
    first = next(rows_iter, None)
    if first is None:
        return 0
    row_index, row0_owners = first
    if row_index != 0 or not row0_owners or sum(cell.colspan for cell in row0_owners) != grid.columns:
        return 0
    if not any(cell_runs_plain_text(cell.runs).strip() for cell in row0_owners):
        return 0
    end = max(cell.row + cell.rowspan for cell in row0_owners)
    while end <= 3:
        expanded = max(
            (cell.row + cell.rowspan for cell in grid.cells if cell.row < end),
            default=end,
        )
        if expanded <= end:
            break
        end = expanded
    if not (1 <= end <= 3) or end >= grid.rows:
        return 0
    if any(cell.row < end < cell.row + cell.rowspan for cell in grid.cells):
        return 0
    return end


def _header_signature(grid: TableGrid, count: int) -> list[Any] | None:
    if count <= 0 or count > grid.rows or any(cell.row < count < cell.row + cell.rowspan for cell in grid.cells):
        return None
    # 保守使用完整语义 runs；不会把不同单位、大小写、脚本、公式或 marks 当作重复。
    return [[cell.row, cell.column, cell.rowspan, cell.colspan, cell.is_header,
             [[run.type, run.target if run.target is not None else run.source, run.bold, run.italic]
              for run in cell.runs]] for cell in grid.cells if cell.row < count]


def _annotations_compatible(blocks: list[DocumentIRBlock], *, scoped: bool) -> bool:
    if not scoped:
        first_captions = _unique(blocks[0].captions)
        final_notes = set(_unique(blocks[-1].footnotes))
        return all(continuation_caption(caption, first_captions)
                   for block in blocks[1:] for caption in _unique(block.captions)) and not any(
                       set(_unique(block.footnotes)) - final_notes for block in blocks[:-1])
    # 只有源位置已匹配且同一目标代表依然满足既有续表条件时，才能归并。
    for field, owner, members in (("captions", blocks[0], blocks[1:]), ("footnotes", blocks[-1], blocks[:-1])):
        representatives = annotation_items(getattr(owner, field), preserve_positions=True)
        for block in members:
            mapping = getattr(read_table_annotation_source(block), field)
            for item, text in annotation_items(getattr(block, field), preserve_positions=True).items():
                representative = representatives.get(mapping.get(str(item)))
                if representative is None or (text != representative and (
                        field != "captions" or not continuation_caption(text, (representative,)))):
                    return False
    return True


def _layout_positions(layout: LayoutPlan) -> dict[int, tuple[int, tuple[Any, ...]]]:
    """复用正式双栏分流顺序；位置账不按 source 数组邻接猜测。"""
    result = {}
    position = 0
    for page in layout.pages:
        landscape = page.landscape
        for region in page.regions:
            streams = (split_two_col_blocks(region.blocks) if region.kind == "two_col" else (region.blocks,))
            for side, stream in enumerate(streams):
                for block in stream:
                    if is_visible_body_block(block):
                        result[id(block)] = (position, (landscape, region.kind, side))
                        position += 1
    return result


_MERGE_DIAGNOSTIC_CODES = frozenset({"table_span_invalid", "table_span_collision", "table_span_out_of_bounds"})


def _build_current(
    block: DocumentIRBlock,
    index: int,
    header_review: TableHeaderReview | None = None,
    *,
    repair_merge_geometry: bool = False,
) -> tuple[RenderTableBuildResult, bool]:
    try:
        result = build_render_table_grid(block, block_index=index, header_review=header_review)
    except TableBuildError as error:
        raise TableRenderError(error.code, block_index=index) from error
    if result.grid.rows <= 0 or result.grid.columns <= 0:
        raise TableRenderError("table_render_geometry", block_index=index)
    has_merge_issue = any(item.code in _MERGE_DIAGNOSTIC_CODES for item in result.diagnostics)
    repaired = False
    if has_merge_issue:
        if not repair_merge_geometry:
            raise TableRenderError("table_render_geometry", block_index=index)
        repaired_grid = repair_table_grid_geometry(result.grid)
        fingerprint = canonical_sha256(["document-ir-table-merge-repaired/v1", result.input_sha256])
        result = replace(result, input_sha256=fingerprint, grid=repaired_grid)
        repaired = True
    for _row in iter_grid_rows(result.grid, block_index=index):
        pass
    return result, repaired


def _apply_value_column_review(
    review: TableValueColumnReview, group: LogicalTableGroup, current: RenderTableBuildResult,
    *, source_content_sha256: str, validator_version: ValidatorVersion, legacy_value_column_replay: LegacyValueColumnReplay | None,
) -> tuple[RenderTableBuildResult, tuple[str, ...]]:
    """保留真实源序和当前渲染身份，只在已占用的区间内收窄数值格。"""
    original, findings = resolve_table_value_column_review(
        review, group, source_content_sha256=source_content_sha256,
        validator_version=validator_version, legacy_value_column_replay=legacy_value_column_replay,
    )

    def geometry(grid: TableGrid) -> tuple:
        return (grid.rows, grid.columns, [
            (cell.source_row_index, cell.source_cell_index, cell.row, cell.column, cell.rowspan, cell.colspan,
             cell.is_header) for cell in grid.cells
        ])

    if geometry(original) != geometry(current.grid):
        raise TableValueColumnReviewError("render_mismatch")

    targets = {(item.source_row_index, item.source_cell_index): item.target_column for item in review.corrections}
    cells = []
    for cell in current.grid.cells:
        position = (cell.source_row_index, cell.source_cell_index)
        cells.append(cell.model_copy(update={"column": targets[position], "colspan": 1}) if position in targets else cell)
    # 释放的列成为渲染空槽，由现有 writer 和内容认证分别写入、核对。
    grid = current.grid.model_copy(update={"cells": cells})
    fingerprint = canonical_sha256(["document-ir-table-value-column-review/v1", current.input_sha256, review.review_sha256])
    return replace(current, input_sha256=fingerprint, grid=grid), tuple(item.finding_id for item in findings)


def _build_group_current(
    group: LogicalTableGroup, indices: dict[str, int], document: DocumentIR, placeholder_ids: set[str],
    *, validator_version: ValidatorVersion, legacy_value_column_replay: LegacyValueColumnReplay | None,
    missing_notice_pointers: set[str] = set(), missing_notice_blocks: set[str] = set(),
    repair_merge_geometry: bool = False,
) -> tuple[list[tuple[TableFragment, int, RenderTableBuildResult]], dict[str, tuple[str, ...]], set[str]]:
    """按删除前的完整组递增计费，超限即停止，不先持有超预算的整组 Grid。"""
    members = []
    value_column_finding_ids = {}
    repaired_fragment_ids: set[str] = set()
    covered_owners = {fragment.render_owner_block_id for fragment in group.fragments
                      if fragment.upstream_coverage is not None}
    html_bytes = cells = slots = checks = 0
    for fragment in group.fragments:
        review = fragment.value_column_review
        if (fragment.block_id is None or fragment.fragment_id in placeholder_ids
                or fragment.source_span.json_pointer in missing_notice_pointers
                or (fragment.block_id in missing_notice_blocks
                    and not (document.blocks[indices[fragment.block_id]].html or "").strip())):
            if review is not None:
                raise TableValueColumnReviewError("render_mismatch")
            continue
        index = indices[fragment.block_id]
        block = document.blocks[index]
        if review is not None and (not is_visible_body_block(block) or block.html != fragment.raw_html):
            # 首版仅在原排版视图应用记录，防止正文重排、译文或降级替代已校验的格。
            raise TableValueColumnReviewError("render_mismatch")
        try:
            html_bytes += len((block.html or "").encode("utf-8"))
        except UnicodeEncodeError:
            raise TableRenderError("table_html_encoding", block_index=index) from None
        if html_bytes > MAX_RAW_HTML_BYTES:
            raise TableRenderError("table_build_limit", block_index=index)
        try:
            current, repaired = _build_current(
                block, index, fragment.header_review,
                repair_merge_geometry=repair_merge_geometry and review is None,
            )
        except TableRenderError:
            if review is None:
                raise
            raise TableValueColumnReviewError("render_mismatch") from None
        if repaired:
            repaired_fragment_ids.add(fragment.fragment_id)
        if fragment.block_id in covered_owners and document.blocks[index].html != fragment.raw_html:
            # 译文可改写单元格内容，覆盖区间仍须投影到相同的行列和合并坐标。
            source_block = document.blocks[index].model_copy(update={"html": fragment.raw_html})
            original, _ = _build_current(
                source_block, index, fragment.header_review, repair_merge_geometry=repair_merge_geometry,
            )
            if ((original.grid.rows, original.grid.columns) != (current.grid.rows, current.grid.columns)
                    or [(cell.row, cell.column, cell.rowspan, cell.colspan) for cell in original.grid.cells]
                    != [(cell.row, cell.column, cell.rowspan, cell.colspan) for cell in current.grid.cells]):
                raise TableRenderError("table_render_geometry", block_index=index)
        cells += len(current.grid.cells)
        slots += current.grid.rows * current.grid.columns
        checks += sum(cell.rowspan * cell.colspan for cell in current.grid.cells)
        if cells > MAX_CELLS or slots > MAX_GRID_SLOTS or checks > MAX_OCCUPANCY_CHECKS:
            raise TableRenderError("table_build_limit", block_index=index)
        if review is not None:
            validation = document.metadata.mineru_validation
            if validation is None:
                raise TableValueColumnReviewError("render_mismatch")
            current, value_column_finding_ids[fragment.fragment_id] = _apply_value_column_review(
                review, group, current, source_content_sha256=validation.content_list_sha256,
                validator_version=validator_version, legacy_value_column_replay=legacy_value_column_replay,
            )
        members.append((fragment, index, current))
    return members, value_column_finding_ids, repaired_fragment_ids


def build_logical_table_render_plan(document: DocumentIR, layout: LayoutPlan, *,
                                    validator_version: ValidatorVersion | None = None,
                                    legacy_value_column_replay: LegacyValueColumnReplay | None = None) -> LogicalTableRenderPlan | None:
    """仅消费经过 IR owner 复核的组合同；旧无组 IR 不改变输出。"""
    legacy_value_column_replay = legacy_value_column_replay or document.metadata.legacy_value_column_replay
    validator_version = validator_version or (
        LEGACY_VALIDATOR_VERSION if legacy_value_column_replay is not None else document_table_validator_version(document)
    )
    validate_logical_table_groups(document)
    if document.metadata.logical_table_groups_version is None:
        return None
    if document.metadata.logical_table_groups_version != LOGICAL_TABLE_GROUPS_VERSION:
        raise ValueError("逻辑表格来源合同无效：table_render_group_version。")
    from app.services.document_ir.table_placeholder import (
        decode_placeholders, missing_notice_table_block_ids, missing_notice_table_pointers,
    )
    placeholder_ids = {item.fragment_id for item in decode_placeholders(document)}
    missing_notice_pointers = missing_notice_table_pointers(document)
    missing_notice_blocks = missing_notice_table_block_ids(document)
    indices = {block.id: index for index, block in enumerate(document.blocks)}
    scoped = preserves_annotation_positions(document)
    positions = _layout_positions(layout)
    units: list[TableRenderUnit] = []
    consumed: set[str] = set()
    bookmark_index = 1_000_000
    repair_merge_geometry = is_single_column_strategy(layout.layout_strategy)
    for group in document.metadata.logical_table_groups:
        present, value_column_finding_ids, repaired_fragment_ids = _build_group_current(
            group, indices, document, placeholder_ids, validator_version=validator_version,
            legacy_value_column_replay=legacy_value_column_replay,
            missing_notice_pointers=missing_notice_pointers,
            missing_notice_blocks=missing_notice_blocks,
            repair_merge_geometry=repair_merge_geometry,
        )
        # 页边装饰不属于正文输出；其源表也不能被正文组消费。
        if not any(is_visible_body_block(document.blocks[index]) for _, index, _ in present):
            continue
        unresolved = [fragment for fragment in group.fragments if fragment.needs_placeholder]
        diagnostics = tuple(dict.fromkeys(item.reason for item in group.diagnostics))
        blockers = (
            ["table_fragment_missing"]
            if any(
                fragment.structure_recovery is None
                or (
                    fragment.block_id is None
                    and fragment.source_span.json_pointer in missing_notice_pointers
                )
                for fragment in unresolved
            )
            else []
        )
        compatible = all(
            fragment.fragment_id in placeholder_ids or fragment.source_span.json_pointer in missing_notice_pointers
            for fragment in unresolved
        )
        source_members = [fragment.fragment_id for fragment, _, _ in present]
        verified = {(relation.from_fragment_id, relation.to_fragment_id) for relation in group.continuation_relations
                    if relation.kind == "verified_continuation"}
        if any(pair not in verified for pair in zip(source_members, source_members[1:])):
            compatible = False
        if len(present) > 1:
            layout_compatible = True
            locations = [positions.get(id(document.blocks[index])) for _, index, _ in present]
            if (any(location is None for location in locations) or
                    len({location[1] for location in locations if location is not None}) != 1 or
                    [location[0] for location in locations if location is not None] !=
                    list(range(locations[0][0], locations[0][0] + len(present))) or
                    len({current.grid.columns for _, _, current in present}) != 1):
                layout_compatible = False
            if not _annotations_compatible([document.blocks[index] for _, index, _ in present], scoped=scoped):
                layout_compatible = False
            if not layout_compatible:
                compatible = False
                blockers.append("table_render_layout_incompatible")
        batches = [present] if compatible else [[member] for member in present]
        for batch in batches:
            anchor_index = batch[0][1]
            first_grid = batch[0][2].grid
            single_column = is_single_column_strategy(layout.layout_strategy)
            explicit_header_rows = _header_prefix(first_grid, block_index=anchor_index)
            render_header_rows = explicit_header_rows or (
                _inferred_repeat_header_rows(first_grid, block_index=anchor_index) if single_column else 0
            )
            # 实物锚点绑定当前输入和布局，不能拿同一源账本的旧译文 DOCX 冒充本次结果。
            key = "md2word-table-" + canonical_sha256([
                TABLE_RENDERING_POLICY, group.logical_group_id,
                [[fragment.fragment_id, current.input_sha256, document.blocks[index].captions,
                  document.blocks[index].footnotes, positions.get(id(document.blocks[index])),
                  document.blocks[index].layout.model_dump(mode="json") if document.blocks[index].layout else None]
                 for fragment, index, current in batch], blockers, diagnostics,
            ])[:32]
            fragment_plans = []
            warnings = ["table_render_continuation_uncertain"] if diagnostics else []
            if any(fragment.fragment_id in repaired_fragment_ids for fragment, _, _ in batch):
                warnings.append("table_merge_geometry_repaired")
            offset = 0
            main_bookmark = None
            main_bookmark_id = None
            for member_index, (fragment, index, current) in enumerate(batch):
                removed = 0
                if member_index:
                    hint = fragment.repeated_header_hint
                    # 人工校核只声明表头行，不为续表删行提供新证据；无 <th> 的推断表头同样不删续表数据行。
                    if (batch[0][0].header_review is None and fragment.header_review is None and
                            hint is not None and hint.row_count == explicit_header_rows and
                            _header_signature(current.grid, hint.row_count) == _header_signature(first_grid, explicit_header_rows)
                            and explicit_header_rows > 0):
                        removed = explicit_header_rows
                    else:
                        warnings.append("table_render_header_not_removed")
                end = offset + current.grid.rows - removed
                if end > offset:
                    bookmark = "_md2tf_" + canonical_sha256([TABLE_RENDERING_POLICY, fragment.fragment_id, current.input_sha256])[:30]
                    bookmark_id = bookmark_index
                    bookmark_index += 1
                    if member_index == 0:
                        main_bookmark, main_bookmark_id = bookmark, bookmark_id
                else:
                    bookmark, bookmark_id = main_bookmark, main_bookmark_id
                fragment_plans.append(FragmentRenderPlan(fragment, index, current, removed, offset, end,
                    bookmark, bookmark_id, value_column_finding_ids=value_column_finding_ids.get(fragment.fragment_id, ())))
                offset = end
            owners = {item.source.block_id: item for item in fragment_plans}
            for fragment in group.fragments:
                if fragment.block_id is not None or fragment.render_owner_block_id not in owners:
                    continue
                coverage = fragment.upstream_coverage
                covered_rows = None
                if coverage is not None:
                    owner = owners[fragment.render_owner_block_id]
                    start = owner.output_start + coverage.row_start - owner.removed_header_rows
                    end = owner.output_start + coverage.row_end - owner.removed_header_rows
                    if not owner.output_start <= start < end <= owner.output_end:
                        raise TableRenderError("table_render_geometry", block_index=owner.block_index)
                    covered_rows = (start, end)
                fragment_plans.append(FragmentRenderPlan(fragment, None, None, 0, 0, 0, None, None, covered_rows))
            fragment_plans.sort(key=lambda fragment: fragment.source.source_span.source_index)
            row_cant_split = _plan_row_cant_split(
                fragment_plans, render_header_rows, single_column=single_column,
            )
            units.append(TableRenderUnit(
                key, group.logical_group_id, anchor_index, tuple(fragment_plans), anchor_index == present[0][1],
                first_grid.columns, offset,
                render_header_rows, _unique(document.blocks[anchor_index].captions),
                _unique(document.blocks[batch[-1][1]].footnotes), tuple(dict.fromkeys(blockers)),
                tuple(dict.fromkeys(warnings)), diagnostics, row_cant_split,
            ))
            consumed.update(document.blocks[index].id for _, index, _ in batch[1:])
    units.sort(key=lambda unit: positions.get(id(document.blocks[unit.anchor_block_index]), (len(positions), ()))[0])
    fingerprint = canonical_sha256([TABLE_RENDERING_POLICY, [
        [index, block.id, block.html, block.captions, block.footnotes,
         block.layout.model_dump(mode="json") if block.layout else None]
        for index, block in enumerate(document.blocks) if block.type == "table"
    ], [[unit.key, [fragment.source.fragment_id for fragment in unit.fragments]] for unit in units]])
    return LogicalTableRenderPlan(tuple(units), frozenset(consumed), fingerprint)


def build_content_table_plan(document: DocumentIR, layout: LayoutPlan, *,
                             validator_version: ValidatorVersion | None = None,
                             legacy_value_column_replay: LegacyValueColumnReplay | None = None) -> LogicalTableRenderPlan:
    """v2 的所有原生表共用源 grid；历史无组只建立内存 render-view 身份。"""
    original = build_logical_table_render_plan(
        document, layout, validator_version=validator_version, legacy_value_column_replay=legacy_value_column_replay,
    )
    units = list(original.units) if original else []
    covered = {fragment.source.block_id for unit in units for fragment in unit.fragments}
    for index, block in enumerate(document.blocks):
        if block.type != "table" or block.id in covered or not is_visible_body_block(block) or not (block.html or "").strip():
            continue
        current, repaired = _build_current(
            block, index, repair_merge_geometry=is_single_column_strategy(layout.layout_strategy),
        )
        source = current.grid.source_fragments[0]
        fragment = TableFragment(fragment_id=source.fragment_id, source_span=source.source_span,
            block_id=block.id, render_owner_block_id=block.id, raw_fragment={"html": block.html},
            raw_html_pointer="/html", html_state="present", raw_html_sha256=source.raw_html_sha256)
        bookmark = "_md2tf_" + canonical_sha256([TABLE_RENDERING_POLICY, fragment.fragment_id, current.input_sha256])[:30]
        plan_fragment = FragmentRenderPlan(fragment, index, current, 0, 0, current.grid.rows, bookmark, None)
        single_column = is_single_column_strategy(layout.layout_strategy)
        standalone_header_rows = _header_prefix(current.grid, block_index=index) or (
            _inferred_repeat_header_rows(current.grid, block_index=index) if single_column else 0
        )
        standalone_cant_split = _plan_row_cant_split(
            [plan_fragment], standalone_header_rows,
            single_column=single_column,
        )
        standalone_warnings = ("table_merge_geometry_repaired",) if repaired else ()
        units.append(TableRenderUnit("md2word-table-" + canonical_sha256(["standalone/v2", current.input_sha256])[:32],
            current.grid.table_id, index,
            (plan_fragment,),
            True, current.grid.columns, current.grid.rows, standalone_header_rows,
            _unique(block.captions), _unique(block.footnotes), (), standalone_warnings, (), standalone_cant_split))
    positions = _layout_positions(layout)
    units.sort(key=lambda unit: positions.get(id(document.blocks[unit.anchor_block_index]), (len(positions), ()))[0])
    return LogicalTableRenderPlan(tuple(units), original.consumed_block_ids if original else frozenset(),
        canonical_sha256(["table-render-input/v2", original.input_sha256 if original else None,
                          [[unit.key, [fragment.render.input_sha256 if fragment.render else None
                                       for fragment in unit.fragments]] for unit in units]]))


def table_unit_contracts(document: DocumentIR, plan: LogicalTableRenderPlan):
    """逐源记录行与注释选择；复用原 header/续题裁决，不删除 consumed 成员。"""
    from app.services.renderer.render_plan import TableAnnotationPlan, TableFragmentPlan, TableUnitPlan
    result = []
    scoped = preserves_annotation_positions(document)
    for unit in plan.units:
        members = list(dict.fromkeys(fragment.source.render_owner_block_id for fragment in unit.fragments))
        anchor = document.blocks[unit.anchor_block_index]
        rendered_members = [document.blocks[fragment.block_index] for fragment in unit.fragments if fragment.render is not None]
        note_owner = rendered_members[-1]
        selected = {}
        if not scoped:
            for field, owner, values in (("captions", anchor, unit.captions), ("footnotes", note_owner, unit.footnotes)):
                for index, value in annotation_items(getattr(owner, field), preserve_positions=False).items():
                    if value in values:
                        selected[field, value] = (owner.id, field, index)
        annotations = []
        for block in document.blocks:
            if block.id not in members:
                continue
            source = read_table_annotation_source(block) if scoped else None
            for field in ("captions", "footnotes"):
                for item_index, raw in enumerate(getattr(block, field)):
                    text = raw.strip()
                    if not text:
                        continue
                    if source is not None:
                        owner = anchor if field == "captions" else note_owner
                        index = item_index if owner is block else getattr(source, field).get(str(item_index))
                        representative = (owner.id, field, index) if index is not None else None
                        is_context = item_index in source.context_indices
                    else:
                        representative = selected.get((field, text))
                        if representative is None and field == "captions":
                            candidates = [selected[field, value] for value in unit.captions
                                          if continuation_caption(text, (value,))]
                            if len(candidates) == 1:
                                representative = candidates[0]
                        is_context = is_table_context_annotation(text)
                    if representative is None:
                        raise ValueError("ir_render_evidence:target_mismatch")
                    own = representative == (block.id, field, item_index)
                    annotations.append(TableAnnotationPlan(block_id=block.id, field=field, item_index=item_index,
                        role="note" if field == "footnotes" else "context" if is_context else "caption",
                        disposition="rendered" if own else "coalesced",
                        representative_block_id=None if own else representative[0],
                        representative_field=None if own else representative[1],
                        representative_item_index=None if own else representative[2],
                        reason=None if own else "table_annotation_coalesced"))
        fragments = []
        primary_scope = None
        for fragment in unit.fragments:
            scope = ("table-scope:" + canonical_sha256([unit.key, fragment.source.fragment_id])
                     if fragment.status == "rendered" else None)
            if primary_scope is None and scope is not None:
                primary_scope = scope
            fragments.append(TableFragmentPlan(fragment_id=fragment.source.fragment_id,
                block_id=fragment.source.block_id, render_owner_block_id=fragment.source.render_owner_block_id,
                render_input_sha256=fragment.render.input_sha256 if fragment.render else None,
                render_fragment_id=fragment.render.grid.source_fragments[0].fragment_id if fragment.render else None,
                status=fragment.status, source_rows=[0, fragment.render.grid.rows if fragment.render else 0],
                retained_source_rows=[fragment.removed_header_rows, fragment.render.grid.rows] if fragment.render else [0, 0],
                output_rows=[fragment.output_start, fragment.output_end],
                removed_header_rows=[0, fragment.removed_header_rows] if fragment.removed_header_rows else None,
                shared_header_rows=[0, fragment.removed_header_rows] if fragment.removed_header_rows else None,
                content_scope_id=scope, repeated_header_ref=primary_scope if fragment.removed_header_rows else None,
                upstream_covered_rows=list(fragment.upstream_covered_rows) if fragment.upstream_covered_rows else None))
        result.append(TableUnitPlan(unit_id=unit.key, logical_group_id=unit.logical_group_id,
            anchor_block_id=anchor.id, member_block_ids=members, fragments=fragments, annotations=annotations))
    return result
