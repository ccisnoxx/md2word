from __future__ import annotations

# app/services/renderer/layout_plan.py: 将 DocumentIR v2 布局事实规划为 Word renderer 内部页面/区域计划。

from dataclasses import dataclass, field
from collections import Counter
import hashlib
import json
import math
import re
from typing import Literal

from app.services.document_ir.integrity import is_visible_body_block
from app.services.document_ir.models import DocumentIR, DocumentIRBlock, DocumentIRPage
from app.services.renderer.datasheet_semantics import (
    feature_list_heading_regex,
    is_feature_list_heading_text,
)


LayoutStrategy = Literal[
    "legacy_source_layout/v1",
    "single_column_flow/v1",
    "strict_single_column/v1",
]
LEGACY_LAYOUT_STRATEGY: LayoutStrategy = "legacy_source_layout/v1"
SINGLE_COLUMN_LAYOUT_STRATEGY: LayoutStrategy = "single_column_flow/v1"
STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY: LayoutStrategy = "strict_single_column/v1"
SUPPORTED_LAYOUT_STRATEGIES = frozenset({
    LEGACY_LAYOUT_STRATEGY,
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
})
SINGLE_COLUMN_FAMILY_STRATEGIES = frozenset({
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
})
# 特征/应用等以短条目列表为主的双栏区块标题正则（由三语 YAML 外置词表确定性编译）。
FEATURE_LIST_SECTION_HEADING_RE = feature_list_heading_regex()
_LIST_GLYPH_PREFIX_RE = re.compile(r"^\s*(?:[•■●▪◆○*]|[-–—])\s*")


def is_single_column_strategy(value: object) -> bool:
    """判断策略是否属于单栏重排策略族（包含 strict_single_column/v1 与 single_column_flow/v1）。"""
    return isinstance(value, str) and value in SINGLE_COLUMN_FAMILY_STRATEGIES


def allows_compact_feature_two_col(value: object) -> bool:
    """仅历史 single_column_flow/v1 允许对特征/应用短列表保留局部双栏。"""
    return value == SINGLE_COLUMN_LAYOUT_STRATEGY


def normalize_layout_strategy(value: object) -> LayoutStrategy:
    """校验并归一化渲染布局策略；缺省表示历史双栏源布局策略。"""
    if value is None:
        return LEGACY_LAYOUT_STRATEGY
    if isinstance(value, str) and value in SUPPORTED_LAYOUT_STRATEGIES:
        return value  # type: ignore[return-value]
    raise ValueError(f"不支持的渲染布局策略: {value}")


IMAGE_GROUP_VERSION = "image-group/v1"
IMAGE_GROUP_THRESHOLDS = {"common_overlap": 0.80, "height_ratio": 0.80,
                          "center_offset": 0.10, "top_offset": 0.015, "gap": 0.08}


@dataclass(frozen=True, slots=True)
class ImageSpan:
    """源序连续图片的一次决定；旧页面区域的统计和排序不因此改变。"""

    block_ids: tuple[str, ...]
    page_index: int | None
    mode: str
    reasons: tuple[str, ...] = ()
    metrics: tuple[tuple[str, float], ...] = ()

    @property
    def id(self) -> str:
        value = json.dumps([IMAGE_GROUP_VERSION, self.page_index, self.block_ids], separators=(",", ":"))
        return "ig_" + hashlib.sha256(value.encode()).hexdigest()[:24]


def image_annotations(block: DocumentIRBlock, *, preserve_positions: bool = False) -> tuple[tuple[str, str], ...]:
    """按原位置呈现有身份的注释，历史无范围件沿用同文去重。"""

    values = [(f"captions/{i}", text) for i, text in enumerate(block.captions)]
    if isinstance(block.metadata.get("caption"), str) and (
            not preserve_positions or not any(text.strip() for text in block.captions)):
        values.append(("metadata/caption", block.metadata["caption"]))
    values.extend((f"footnotes/{i}", text) for i, text in enumerate(block.footnotes))
    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for field_name, value in values:
        text = value.strip()
        if text and (preserve_positions or text not in seen):
            result.append((field_name, text))
            seen.add(text)
    return tuple(result)


TEXT_ANNOTATION_ROLES = {"captions": "caption", "footnotes": "note"}
TEXT_ANNOTATION_STYLES = {"captions": "caption", "footnotes": "table_note"}


def text_annotations(block: DocumentIRBlock) -> tuple[tuple[str, int, str], ...]:
    """仅投影带账本的正文块注释，保持字段内的源位置。"""
    if block.type in {"table", "image"} or "annotation_ledger" not in block.metadata or not is_visible_body_block(block):
        return ()
    return tuple((field, index, text.strip()) for field in TEXT_ANNOTATION_ROLES
                 for index, text in enumerate(getattr(block, field)))


def text_annotation_style(block: DocumentIRBlock, field: str, index: int) -> str:
    """正文若确由该题注派生，复用其原正文样式且只写一次。"""
    if field == "captions" and index == block.caption_text_alias_index:
        return f"heading{max(1, min(block.level or 1, 3))}" if block.type == "heading" else "normal"
    return TEXT_ANNOTATION_STYLES[field]


def image_row_metrics(blocks: list[DocumentIRBlock], height: float) -> dict[str, float]:
    boxes = [block.layout.bbox for block in blocks]
    heights = [box[3] - box[1] for box in boxes]
    centers = [(box[1] + box[3]) / 2 for box in boxes]
    return {"common_overlap": (min(box[3] for box in boxes) - max(box[1] for box in boxes)) / max(heights),
            "height_ratio": min(heights) / max(heights),
            "center_offset": (max(centers) - min(centers)) / min(heights),
            "top_offset": (max(box[1] for box in boxes) - min(box[1] for box in boxes)) / height}


def _aligned(metrics: dict[str, float]) -> bool:
    return (metrics["common_overlap"] >= IMAGE_GROUP_THRESHOLDS["common_overlap"]
            and metrics["height_ratio"] >= IMAGE_GROUP_THRESHOLDS["height_ratio"]
            and metrics["center_offset"] <= IMAGE_GROUP_THRESHOLDS["center_offset"]
            and metrics["top_offset"] <= IMAGE_GROUP_THRESHOLDS["top_offset"])


def build_image_plan(
    document_ir: DocumentIR,
    *,
    layout_strategy: LayoutStrategy = LEGACY_LAYOUT_STRATEGY,
) -> tuple[ImageSpan, ...]:
    """仅用最终 IR 判定图片组；单栏策略支持同页 2×N 曲线图按行优先配对并与图注不确定解耦。"""

    single_column = is_single_column_strategy(normalize_layout_strategy(layout_strategy))
    gap_threshold = 0.12 if single_column else IMAGE_GROUP_THRESHOLDS["gap"]
    pages = {page.index: page for page in document_ir.pages}
    source = sorted(document_ir.blocks, key=lambda block: block.order)
    duplicate_orders = {order for order, count in Counter(b.order for b in source).items() if count > 1}
    localized = any(isinstance(b.metadata.get("caption_reconciliation"), dict)
                    and b.metadata["caption_reconciliation"].get("status") == "uncertain" for b in source)
    global_uncertain = "caption_binding_uncertain" in document_ir.quality_flags and not localized
    spans: list[ImageSpan] = []
    run: list[DocumentIRBlock] = []

    def flush() -> None:
        if not run:
            return
        page_index = _block_page_index(run[0])
        if len(run) == 1:
            spans.append(ImageSpan((run[0].id,), page_index, "single"))
            run.clear()
            return
        page = pages.get(page_index)
        reason = None
        if document_ir.schema_version != "document-ir/v2" or page is None or page.width is None or page.height is None:
            reason = "geometry_unavailable"
        elif not all(math.isfinite(v) and v > 0 for v in (page.width, page.height)):
            reason = "geometry_invalid"
        else:
            for block in run:
                box = _bbox(block)
                if box is None:
                    reason = "geometry_unavailable"
                    break
                if not all(math.isfinite(v) for v in box) or not (0 <= box[0] < box[2] <= page.width and 0 <= box[1] < box[3] <= page.height):
                    reason = "geometry_invalid"
                    break
                if block.page_index is not None and block.layout.page_index is not None and block.page_index != block.layout.page_index:
                    reason = "page_or_section_boundary"
                    break
        if any(block.order in duplicate_orders for block in run):
            reason = "source_order_conflict"
        if reason:
            spans.append(ImageSpan(tuple(b.id for b in run), page_index, "single_sequence", (reason,)))
            run.clear()
            return
        # 连通只用于发现竞争分量；最终必须重新证明整个分量的共同阈值。
        remaining = set(range(len(run)))
        components: list[list[int]] = []
        while remaining:
            component = {min(remaining)}
            frontier = list(component)
            remaining -= component
            while frontier:
                index = frontier.pop()
                neighbors = {other for other in remaining if _aligned(image_row_metrics([run[index], run[other]], page.height))}
                remaining -= neighbors
                component |= neighbors
                frontier.extend(neighbors)
            components.append(sorted(component))
        decisions: dict[int, ImageSpan] = {}
        for indices in components:
            members = [run[i] for i in indices]
            metrics = image_row_metrics(members, page.height)
            reasons: list[str] = []
            non_contiguous = indices != list(range(indices[0], indices[-1] + 1))
            if not _aligned(metrics):
                reasons.append("competing_row_membership")
            elif non_contiguous and not single_column:
                reasons.append("competing_row_membership")
            if len(indices) == 1:
                box = _bbox(members[0])
                if any(min(box[3], _bbox(other)[3]) > max(box[1], _bbox(other)[1]) for other in run if other is not members[0]):
                    reasons.append("row_alignment_insufficient")
            if len(indices) > 1:
                # 单栏模式下按左到右几何坐标排序，使先左栏后右栏输出的 2×N 曲线图能正确形成左右双栏组。
                ordered_members = (
                    sorted(members, key=lambda member: (_bbox(member)[0], member.order))
                    if single_column
                    else members
                )
                boxes = [_bbox(member) for member in ordered_members]
                if not single_column and any(right[0] <= left[0] for left, right in zip(boxes, boxes[1:])):
                    reasons.append("source_order_conflict")
                elif any(right[0] < left[2] for left, right in zip(boxes, boxes[1:])):
                    reasons.append("horizontal_overlap")
                if any((right[0] - left[2]) / page.width > gap_threshold for left, right in zip(boxes, boxes[1:])):
                    reasons.append("gap_too_large")
                if not single_column and (
                    global_uncertain
                    or any((receipt := member.metadata.get("caption_reconciliation", {})).get("status") == "uncertain"
                           or receipt.get("candidates") for member in ordered_members)
                ):
                    reasons.append("caption_binding_uncertain")
                if any(receipt.get("evidence_only") for member in ordered_members
                       for receipt in member.metadata.get("caption_reconciliation", {}).get("bindings", [])):
                    reasons.append("external_caption_binding")
                members = ordered_members
            # 非连续竞争分量仅在单栏且几何完全通过归组时作为原子行组输出；否则逐块展开保留原位。
            if non_contiguous and not (single_column and len(indices) > 1 and not reasons):
                if non_contiguous and not reasons:
                    reasons.append("competing_row_membership")
                for index in indices:
                    decisions[index] = ImageSpan((run[index].id,), page_index, "single_sequence", tuple(dict.fromkeys(reasons)))
            else:
                mode = "group" if len(indices) > 1 and not reasons else ("single_sequence" if reasons else "single")
                decisions[indices[0]] = ImageSpan(tuple(b.id for b in members), page_index, mode, tuple(dict.fromkeys(reasons)), tuple(metrics.items()))
        spans.extend(decisions[index] for index in sorted(decisions))
        run.clear()

    for block in source:
        if block.type != "image" or _block_role(block) != "body":
            flush()
            continue
        if run and _block_page_index(run[-1]) != _block_page_index(block):
            flush()
        run.append(block)
    flush()
    return tuple(spans)


@dataclass(frozen=True, slots=True)
class LayoutRegion:
    """页面正文中的连续渲染区域。"""

    kind: str
    blocks: list[DocumentIRBlock]


@dataclass(frozen=True, slots=True)
class LayoutPage:
    """renderer 内部页计划，区分页眉页脚和正文区域。"""

    index: int
    width: float | None
    height: float | None
    header_blocks: list[DocumentIRBlock] = field(default_factory=list)
    footer_blocks: list[DocumentIRBlock] = field(default_factory=list)
    page_number_blocks: list[DocumentIRBlock] = field(default_factory=list)
    regions: list[LayoutRegion] = field(default_factory=list)
    # 归一化坐标页面宽高相等，方向取 IR 页 metadata（源自 PDF 页尺寸），不能用宽 > 高推断。
    landscape: bool = False


@dataclass(frozen=True, slots=True)
class LayoutPlan:
    """DocumentIRWordRenderer 的运行时布局计划；不持久化。"""

    mode: str
    pages: list[LayoutPage]
    layout_strategy: LayoutStrategy = LEGACY_LAYOUT_STRATEGY


def build_layout_plan(
    document_ir: DocumentIR,
    *,
    layout_strategy: LayoutStrategy = LEGACY_LAYOUT_STRATEGY,
) -> LayoutPlan:
    """从 DocumentIR 构造布局计划；支持历史源布局与纵向单栏自然重排两种版本化策略。"""

    strategy = normalize_layout_strategy(layout_strategy)
    if document_ir.schema_version != "document-ir/v2" or not document_ir.pages:
        return _build_legacy_plan(document_ir, layout_strategy=strategy)
    if not any(block.layout is not None for block in document_ir.blocks):
        return _build_legacy_plan(document_ir, layout_strategy=strategy)

    from app.services.document_ir.table_placeholder import decode_placeholders
    unknown_owners = {item.owner_block_id for item in decode_placeholders(document_ir) if item.page_index is None}
    page_sizes = {page.index: (page.width, page.height) for page in document_ir.pages}
    landscape_pages = {page.index for page in document_ir.pages if _page_is_landscape(page)}
    page_indices = set(page_sizes)
    page_indices.update(_block_page_index(block) for block in document_ir.blocks)
    single_column = is_single_column_strategy(strategy)
    allow_compact_two_col = allows_compact_feature_two_col(strategy)
    pages: list[LayoutPage] = []
    for page_index in sorted(index for index in page_indices if index is not None):
        page_blocks = [block for block in document_ir.blocks if _block_page_index(block) == page_index]
        if single_column:
            header_blocks = sorted([block for block in page_blocks if _block_role(block) == "page_header"], key=lambda item: item.order)
            footer_blocks = sorted([block for block in page_blocks if _block_role(block) == "page_footer"], key=lambda item: item.order)
            page_number_blocks = sorted([block for block in page_blocks if _block_role(block) == "page_number"], key=lambda item: item.order)
            body_blocks = sorted([block for block in page_blocks if _block_role(block) == "body"], key=lambda item: item.order)
            regions = _build_single_column_regions(
                body_blocks,
                page_sizes.get(page_index, (None, None))[0],
                allow_compact_feature_two_col=allow_compact_two_col,
            )
            # 纵向单栏策略下，普通正文与表格页固定纵向，绝不因表格宽或内容长自动切横向页。
            landscape = page_index in landscape_pages if any(is_exclusive_degraded_block(b) for b in body_blocks) else False
        else:
            header_blocks = _sort_blocks([block for block in page_blocks if _block_role(block) == "page_header"])
            footer_blocks = _sort_blocks([block for block in page_blocks if _block_role(block) == "page_footer"])
            page_number_blocks = _sort_blocks([block for block in page_blocks if _block_role(block) == "page_number"])
            body_blocks = _sort_blocks([block for block in page_blocks if _block_role(block) == "body"])
            regions = _build_regions(body_blocks, page_sizes.get(page_index, (None, None))[0])
            landscape = page_index in landscape_pages
        width, height = page_sizes.get(page_index, (None, None))
        pages.append(
            LayoutPage(
                index=page_index,
                width=width,
                height=height,
                header_blocks=header_blocks,
                footer_blocks=footer_blocks,
                page_number_blocks=page_number_blocks,
                regions=regions,
                landscape=landscape,
            )
        )
    _place_unlocated_placeholders(pages, [block for block in document_ir.blocks
        if (block.id in unknown_owners or (
            block.type == "paragraph" and block.metadata.get("annotation_role") == "table_context"
            and block.metadata.get("source_block_id") in unknown_owners))
        and _block_page_index(block) is None and _block_role(block) == "body"])
    return LayoutPlan(mode="layout_v2", pages=pages, layout_strategy=strategy)


def is_exclusive_degraded_block(block: DocumentIRBlock) -> bool:
    """独占一页的降级块；历史 IR 的降级块没有该字段，保持原有流式排版，存档校验不受影响。"""
    return block.metadata.get("exclusive_page") is True


def is_exclusive_page(page: LayoutPage) -> bool:
    return any(is_exclusive_degraded_block(block) for region in page.regions for block in region.blocks)


def _place_unlocated_placeholders(pages: list[LayoutPage], blocks: list[DocumentIRBlock]) -> None:
    """只给未知页占位安排输出锚点；不写源页号，不重排既有页、栏或装饰。

    单栏可在来源邻块处插入；双栏作为完整区域保留，避免切断左/右栏而改变正常阅读顺序。
    converter 派生 context 与 owner 同 order；稳定排序保留数组中的 context→owner 展开顺序。
    """
    if not blocks or not pages:
        return
    anchors = [(block.order, page_index, region_index, block_index)
               for page_index, page in enumerate(pages) for region_index, region in enumerate(page.regions)
               for block_index, block in enumerate(region.blocks)
               if not is_exclusive_degraded_block(block)]
    insertions: dict[tuple[int, int, int], list[DocumentIRBlock]] = {}
    for block in sorted(blocks, key=lambda item: item.order):
        before = [anchor for anchor in anchors if anchor[0] < block.order]
        if before:
            _, pi, ri, bi = max(before)
            region = pages[pi].regions[ri]
            offset = len(region.blocks) if region.kind == "two_col" else bi + 1
        elif anchors:
            _, pi, ri, _ = min(anchors)
            offset = 0
        else:
            pi, ri, offset = next((index for index, page in enumerate(pages) if not is_exclusive_page(page)), 0), 0, 0
        insertions.setdefault((pi, ri, offset), []).append(block)
    for pi, page in enumerate(pages):
        output = []
        for ri, region in enumerate(page.regions or [LayoutRegion("one_col", [])]):
            start = 0
            for offset in range(len(region.blocks) + 1):
                additions = insertions.get((pi, ri, offset))
                if additions:
                    if offset > start:
                        output.append(LayoutRegion(region.kind, region.blocks[start:offset]))
                    output.append(LayoutRegion("unlocated", additions))
                    start = offset
            if start < len(region.blocks):
                output.append(LayoutRegion(region.kind, region.blocks[start:]))
        page.regions[:] = output


def _build_legacy_plan(
    document_ir: DocumentIR,
    *,
    layout_strategy: LayoutStrategy = LEGACY_LAYOUT_STRATEGY,
) -> LayoutPlan:
    return LayoutPlan(
        mode="legacy_v1_fallback",
        pages=[
            LayoutPage(
                index=0,
                width=None,
                height=None,
                regions=[LayoutRegion(kind="one_col", blocks=sorted(document_ir.blocks, key=lambda item: item.order))],
            )
        ],
        layout_strategy=layout_strategy,
    )


def _is_feature_list_two_col_region(blocks: list[DocumentIRBlock], page_width: float) -> bool:
    """仅对无表格/无图片的对称特征/应用列表双栏区保留双栏，不把正文双栏或跨栏图表重新碎片化。"""
    if len(blocks) < 4 or any(block.type in {"table", "image"} for block in blocks):
        return False
    left_count = sum(1 for block in blocks if _classify_body_block(block, page_width) == "left")
    right_count = sum(1 for block in blocks if _classify_body_block(block, page_width) == "right")
    if left_count < 2 or right_count < 2:
        return False
    has_feature_heading = any(
        block.type == "heading" and is_feature_list_heading_text(block.text or "")
        for block in blocks
    )
    if not has_feature_heading:
        return False
    short_list_items = 0
    for block in blocks:
        if block.type == "list":
            short_list_items += len(block.list_items or [])
        elif block.type == "paragraph":
            text = (block.text or "").strip()
            if text and (_LIST_GLYPH_PREFIX_RE.match(text) or ("\n" not in text and len(text) <= 80)):
                short_list_items += 1
    return short_list_items >= 3


def _build_single_column_regions(
    body_blocks: list[DocumentIRBlock],
    page_width: float | None,
    *,
    allow_compact_feature_two_col: bool = False,
) -> list[LayoutRegion]:
    """主体保持单栏自然流；严格单栏策略恒为单栏，仅显式启用局部特征双栏策略时保留特征/应用短列表双栏区。"""
    if not body_blocks:
        return []
    if (
        not allow_compact_feature_two_col
        or page_width is None
        or page_width <= 0
        or any(is_exclusive_degraded_block(block) for block in body_blocks)
    ):
        return [LayoutRegion(kind="one_col", blocks=body_blocks)]
    two_col_bands = _detect_two_col_bands(body_blocks, page_width)
    if not two_col_bands:
        return [LayoutRegion(kind="one_col", blocks=body_blocks)]
    # 特征/应用双栏常出现左栏比右栏更长（或反之）；将双栏纵向范围延伸至下方首个通栏/表/图屏障之前，
    # 但下方紧邻通栏图/表的新章节标题（如首页“架构框图”）作为截断屏障留在单栏，不吸入左栏末尾。
    raw_barrier_tops = sorted(
        bbox[1]
        for block in body_blocks
        if (bbox := _bbox(block)) is not None
        and (block.type in {"table", "image"} or _classify_body_block(block, page_width) == "wide")
    )
    extended_bands: list[tuple[float, float]] = []
    for start, end in two_col_bands:
        next_barrier = next((top for top in raw_barrier_tops if top >= end), float("inf"))
        heading_cutoff = next_barrier
        for idx, block in enumerate(body_blocks):
            bbox = _bbox(block)
            if (bbox is None or block.type != "heading" or bbox[1] < end or bbox[1] >= next_barrier):
                continue
            if is_feature_list_heading_text(block.text or ""):
                continue
            next_block = body_blocks[idx + 1] if idx + 1 < len(body_blocks) else None
            next_is_barrier = next_block is not None and (
                next_block.type in {"table", "image"} or _classify_body_block(next_block, page_width) == "wide"
            )
            has_col_content_below = any(
                (other_box := _bbox(other)) is not None
                and other.type not in {"heading", "table", "image"}
                and _classify_body_block(other, page_width) in {"left", "right"}
                and other_box[1] >= bbox[3] - 2 and other_box[3] <= next_barrier
                for other in body_blocks
            )
            if next_is_barrier or not has_col_content_below:
                heading_cutoff = min(heading_cutoff, bbox[1])
        max_bottom = end
        for block in body_blocks:
            bbox = _bbox(block)
            if (bbox is not None and block.type not in {"table", "image"}
                    and _classify_body_block(block, page_width) in {"left", "right"}
                    and bbox[1] >= start - 4 and bbox[3] <= heading_cutoff):
                max_bottom = max(max_bottom, bbox[3])
        extended_bands.append((start, max_bottom))
    raw_regions: list[LayoutRegion] = []
    for block in body_blocks:
        bbox = _bbox(block)
        mid_y = ((bbox[1] + bbox[3]) / 2) if bbox is not None else None
        block_class = _classify_body_block(block, page_width)
        kind = (
            "two_col"
            if block_class != "wide" and block.type not in {"table", "image"}
            and mid_y is not None and any(start <= mid_y <= end for start, end in extended_bands)
            else "one_col"
        )
        if raw_regions and raw_regions[-1].kind == kind:
            raw_regions[-1].blocks.append(block)
        else:
            raw_regions.append(LayoutRegion(kind=kind, blocks=[block]))
    # 仅保留真正属于特征/应用列表的双栏区，其余全部合回单栏流。
    merged: list[LayoutRegion] = []
    for region in raw_regions:
        effective_kind = (
            "two_col"
            if region.kind == "two_col" and _is_feature_list_two_col_region(region.blocks, page_width)
            else "one_col"
        )
        if merged and merged[-1].kind == effective_kind:
            merged[-1].blocks.extend(region.blocks)
        else:
            merged.append(LayoutRegion(kind=effective_kind, blocks=list(region.blocks)))
    return merged


def _build_regions(body_blocks: list[DocumentIRBlock], page_width: float | None) -> list[LayoutRegion]:
    if not body_blocks:
        return []
    if page_width is None or page_width <= 0:
        return [LayoutRegion(kind="one_col", blocks=body_blocks)]

    two_col_bands = _detect_two_col_bands(body_blocks, page_width)
    regions: list[LayoutRegion] = []
    for block in body_blocks:
        bbox = _bbox(block)
        mid_y = ((bbox[1] + bbox[3]) / 2) if bbox is not None else None
        block_class = _classify_body_block(block, page_width)
        kind = (
            "two_col"
            if block_class != "wide" and mid_y is not None and any(start <= mid_y <= end for start, end in two_col_bands)
            else "one_col"
        )
        if regions and regions[-1].kind == kind:
            regions[-1].blocks.append(block)
        else:
            regions.append(LayoutRegion(kind=kind, blocks=[block]))
    return _merge_single_column_tails(regions, page_width)


def _merge_single_column_tails(regions: list[LayoutRegion], page_width: float) -> list[LayoutRegion]:
    """把有充分栏位证据的同侧正文尾部留在前一双栏流中。"""

    merged: list[LayoutRegion] = []
    index = 0
    while index < len(regions):
        region = regions[index]
        tail = regions[index + 1] if index + 1 < len(regions) else None
        later_regions = regions[index + 2 :]
        if (
            region.kind == "two_col"
            and not _is_image_only_region(region)
            and tail is not None
            and tail.kind == "one_col"
            and _is_single_side_text_tail(tail, page_width)
            and all(candidate.kind == "two_col" and _is_image_only_region(candidate) for candidate in later_regions)
        ):
            merged.append(LayoutRegion(kind="two_col", blocks=[*region.blocks, *tail.blocks]))
            index += 2
            continue
        merged.append(region)
        index += 1
    return merged


def _is_single_side_text_tail(region: LayoutRegion, page_width: float) -> bool:
    if not region.blocks or any(block.type == "image" or _bbox(block) is None for block in region.blocks):
        return False
    classes = {_classify_body_block(block, page_width) for block in region.blocks}
    return classes in ({"left"}, {"right"})


def complete_two_column_tails(page: LayoutPage, source_blocks: list[DocumentIRBlock]) -> list[LayoutRegion]:
    """新件调度补全紧邻正文栏尾；原区域及聚合证据保留，供历史件严格重验。"""
    if page.width is None or page.width <= 0:
        return list(page.regions)
    predecessors = {block.id: previous for previous, block in zip(source_blocks, source_blocks[1:])}
    regions: list[LayoutRegion] = []
    for region in page.regions:
        count = 0
        if region.kind == "one_col" and regions and regions[-1].kind == "two_col":
            members = {block.id for block in regions[-1].blocks}
            for block in region.blocks:
                previous = predecessors.get(block.id)
                if previous is None or previous.id not in members or not _is_contiguous_column_paragraph(previous, block):
                    break
                members.add(block.id)
                count += 1
        if count:
            regions[-1] = LayoutRegion("two_col", [*regions[-1].blocks, *region.blocks[:count]])
        if count < len(region.blocks):
            regions.append(LayoutRegion(region.kind, region.blocks[count:]))
    return regions


def _is_contiguous_column_paragraph(previous: DocumentIRBlock, block: DocumentIRBlock) -> bool:
    """只有源索引连续、同栏且边缘紧贴的正文，才可越过局部 band 的短缺口。"""
    if previous.type != "paragraph" or block.type != "paragraph":
        return False
    before, current = previous.layout, block.layout
    if (before is None or current is None or before.column_hint not in {"left", "right"}
            or current.column_hint != before.column_hint or before.source_index is None
            or current.source_index != before.source_index + 1 or block.order != previous.order + 1):
        return False
    first, second = before.bbox, current.bbox
    if first is None or second is None or not all(math.isfinite(value) for value in (*first, *second)):
        return False
    # 用局部正文高度约束空隙和起始边缘，不把真实段间留白或错位块猜成续项。
    tolerance = min(first[3] - first[1], second[3] - second[1]) * 0.25
    return (tolerance > 0 and first[2] > first[0] and second[2] > second[0]
            and 0 <= second[1] - first[3] <= tolerance
            and abs(second[0] - first[0]) <= tolerance)


def _is_image_only_region(region: LayoutRegion) -> bool:
    return bool(region.blocks) and all(block.type == "image" for block in region.blocks)


def _detect_two_col_bands(body_blocks: list[DocumentIRBlock], page_width: float) -> list[tuple[float, float]]:
    y_points = sorted({value for block in body_blocks if (bbox := _bbox(block)) for value in (bbox[1], bbox[3])})
    intervals: list[tuple[float, float, str]] = []
    for top, bottom in zip(y_points, y_points[1:]):
        if bottom - top < 4:
            continue
        active = [block for block in body_blocks if (bbox := _bbox(block)) and bbox[1] < bottom and bbox[3] > top]
        if not active:
            continue
        roles = {_classify_body_block(block, page_width) for block in active}
        label = "two_col" if "left" in roles and "right" in roles and "wide" not in roles else "one_col"
        intervals.append((top, bottom, label))

    merged: list[tuple[float, float, str]] = []
    for top, bottom, label in intervals:
        if merged and merged[-1][2] == label and top - merged[-1][1] <= 12:
            merged[-1] = (merged[-1][0], bottom, label)
        else:
            merged.append((top, bottom, label))
    interval_bands = [(top, bottom) for top, bottom, label in merged if label == "two_col"]
    if interval_bands:
        return _merge_bands(interval_bands)
    return _merge_bands(_detect_stable_two_col_bands(body_blocks, page_width))


def _classify_body_block(block: DocumentIRBlock, page_width: float) -> str:
    if block.layout is not None and block.layout.column_hint in {"left", "right", "wide"}:
        return block.layout.column_hint
    bbox = _bbox(block)
    if bbox is None:
        return "wide"
    width = bbox[2] - bbox[0]
    if width >= page_width * 0.6:
        return "wide"
    center_x = (bbox[0] + bbox[2]) / 2
    return "left" if center_x < page_width / 2 else "right"


def _detect_stable_two_col_bands(
    body_blocks: list[DocumentIRBlock],
    page_width: float,
) -> list[tuple[float, float]]:
    left_blocks = [block for block in body_blocks if _classify_body_block(block, page_width) == "left" and _bbox(block)]
    right_blocks = [block for block in body_blocks if _classify_body_block(block, page_width) == "right" and _bbox(block)]
    if len(left_blocks) < 2 or len(right_blocks) < 2:
        return []
    top = max(
        min(_bbox(block)[1] for block in blocks if _bbox(block) is not None)
        for blocks in (left_blocks, right_blocks)
    )
    bottom = min(
        max(_bbox(block)[3] for block in blocks if _bbox(block) is not None)
        for blocks in (left_blocks, right_blocks)
    )
    return [(top, bottom)] if bottom - top >= 120 else []


def _merge_bands(bands: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not bands:
        return []
    sorted_bands = sorted(bands)
    merged: list[tuple[float, float]] = []
    for top, bottom in sorted_bands:
        if merged and top - merged[-1][1] <= 12:
            merged[-1] = (merged[-1][0], max(merged[-1][1], bottom))
        else:
            merged.append((top, bottom))
    return merged


def _sort_blocks(blocks: list[DocumentIRBlock]) -> list[DocumentIRBlock]:
    return sorted(blocks, key=lambda block: (_sort_y(block), _sort_x(block), block.order))


def _sort_x(block: DocumentIRBlock) -> float:
    bbox = _bbox(block)
    return bbox[0] if bbox is not None else float("inf")


def _sort_y(block: DocumentIRBlock) -> float:
    bbox = _bbox(block)
    return bbox[1] if bbox is not None else float("inf")


def _bbox(block: DocumentIRBlock) -> tuple[float, float, float, float] | None:
    return block.layout.bbox if block.layout is not None else None


def _block_page_index(block: DocumentIRBlock) -> int | None:
    if block.layout is not None and block.layout.page_index is not None:
        return block.layout.page_index
    return block.page_index


def _page_is_landscape(page: DocumentIRPage) -> bool:
    orientation = page.metadata.get("orientation")
    if orientation in {"landscape", "portrait"}:
        return orientation == "landscape"
    return bool(page.width and page.height and page.width > page.height)


def _block_role(block: DocumentIRBlock) -> str:
    return block.layout.role if block.layout is not None else "body"


def split_two_col_blocks(
    blocks: list[DocumentIRBlock],
) -> tuple[list[DocumentIRBlock], list[DocumentIRBlock]]:
    """双栏读取顺序的共享 owner；布局对账与实际输出使用相同分流规则。"""
    left_blocks: list[DocumentIRBlock] = []
    right_blocks: list[DocumentIRBlock] = []
    for block in blocks:
        column_hint = block.layout.column_hint if block.layout is not None else None
        if column_hint == "left":
            left_blocks.append(block)
            continue
        if column_hint == "right":
            right_blocks.append(block)
            continue
        if column_hint == "wide":
            left_blocks.append(block)
            continue
        bbox = block.layout.bbox if block.layout is not None else None
        if bbox is None:
            left_blocks.append(block)
            continue
        page_width = max((candidate.layout.bbox[2] for candidate in blocks if candidate.layout and candidate.layout.bbox), default=bbox[2])
        center_x = (bbox[0] + bbox[2]) / 2
        if center_x < page_width / 2:
            left_blocks.append(block)
        else:
            right_blocks.append(block)
    return left_blocks, right_blocks
