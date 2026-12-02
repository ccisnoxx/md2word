"""渲染前确定的 JSON 计划与正式 writer 共用的纯策略。"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.conversion.docx_rules.formula import content_math_spans
from app.services.document_ir.integrity import is_visible_body_block
from app.services.document_ir.models import DocumentIR, DocumentIRBlock
from app.services.document_ir.table_annotations import (
    annotation_items, preserves_annotation_positions, read_table_annotation_source,
)
from app.services.document_ir.table_figure import FIGURE_SECTION_ROLE
from app.services.renderer.datasheet_semantics import (
    caption_prefix_regex,
    cover_doc_keyword_regex,
    figure_prose_ref_regex,
    is_feature_list_heading_text,
    is_multilang_toc_title_text,
    major_chapter_heading_regex,
    standalone_figure_caption_regex,
)
from app.services.renderer.layout_plan import (
    LEGACY_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
    LayoutPage, LayoutPlan, LayoutRegion, LayoutStrategy,
    build_image_plan, complete_two_column_tails, image_annotations,
    is_exclusive_degraded_block, is_exclusive_page, is_single_column_strategy,
    split_two_col_blocks, text_annotation_style, text_annotations,
)
from app.services.renderer.semantic_text import (
    infer_heading_level, is_list_item_text, is_toc_title_text, looks_like_heading_text, parse_toc_entry_text,
)
from app.services.renderer.template_config import TemplateConfigPackage

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

POLICY_VERSION = "word-renderer-policy/v1"
TOC_FORMULA_POLICY_VERSION = "word-renderer-policy/v3"
TEXT_MODE = Literal["paragraph", "heading", "bullet", "toc_title", "toc", "coalesced", "table_context", "formula"]

_PART_CODE_RE = re.compile(r"\b[A-Z]{2,}[A-Za-z0-9]*\d[A-Za-z0-9\-/]*\b")
_COVER_DOC_KEYWORD_RE = cover_doc_keyword_regex()
_SECTION_NUMBER_PREFIX_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)+(?:\s+(?!(?:[kMG]?Hz|[mμu]?[VAW]|bits?|位)\b)|[.、])|\d+[.、]\s*|"
    r"\d{1,2}\s+(?:features?|applications?|description|specifications?|pin|package|overview|introduction)\b|"
    r"第[一二三四五六七八九十\d]+[章节部分]|[一二三四五六七八九十]+、|chapter\s+\d+|section\s+\d+)",
    re.IGNORECASE,
)
_CAPTION_PREFIX_RE = caption_prefix_regex()
_CHINESE_LEVEL1_RE = re.compile(r"^\s*(?:第[一二三四五六七八九十百千\d]+章|[一二三四五六七八九十]+、)")
_CHINESE_LEVEL2_RE = re.compile(r"^\s*[（(][一二三四五六七八九十]+[)）]")
_ARABIC_DUNHAO_RE = re.compile(r"^\s*\d+、")
# 寄存器位描述枚举值（如“0 - 禁止多寄存器访问”、“$1 =$ 固定通道模式”）不应作为文档大纲标题。
_ENUM_VALUE_HEADING_RE = re.compile(
    r"^\s*(?:\$?\s*(?:0x[0-9A-Fa-f]+|[01]+|\d+)\s*\$?\s*(?:[-–—=:]|：)\s*\S|\$\s*\d+\s*=\s*\$\s*\S)"
)
# 独立段落形态的短图注与正文引用排除（由三语 YAML 外置词表确定性编译，仅在 single_column_flow/v1 生效）。
_STANDALONE_FIGURE_CAPTION_RE = standalone_figure_caption_regex()
_FIGURE_PROSE_REF_RE = figure_prose_ref_regex()
_MAJOR_CHAPTER_TITLE_RE = major_chapter_heading_regex()


def detect_cover_style_blocks(document_ir: DocumentIR) -> dict[str, Literal["part_number", "category"]]:
    """识别首页型号标题（part_number）与紧随品类/副标题行（category），供计划与证据计数共用。"""
    pages = {page.index: page for page in document_ir.pages}
    page0 = sorted(
        (
            block for block in document_ir.blocks
            if is_visible_body_block(block)
            and ((block.layout.page_index if block.layout and block.layout.page_index is not None else block.page_index) or 0) == 0
        ),
        key=lambda item: item.order,
    )
    if not page0:
        return {}
    page_height = pages[0].height if 0 in pages and pages[0].height else None
    result: dict[str, Literal["part_number", "category"]] = {}
    part_index: int | None = None
    for idx, block in enumerate(page0[:4]):
        if block.type != "heading":
            continue
        text = (block.text or "").strip()
        if (not text or len(text) > 90 or is_multilang_toc_title_text(text)
                or is_feature_list_heading_text(text)
                or _SECTION_NUMBER_PREFIX_RE.match(text)
                or _CAPTION_PREFIX_RE.match(text)):
            continue
        if page_height and block.layout and block.layout.bbox and block.layout.bbox[1] > page_height * 0.40:
            continue
        if _PART_CODE_RE.search(text) or _COVER_DOC_KEYWORD_RE.search(text):
            result[block.id] = "part_number"
            part_index = idx
            break
    if part_index is not None and part_index + 1 < len(page0):
        nxt = page0[part_index + 1]
        text = (nxt.text or "").strip()
        if (nxt.type in {"heading", "paragraph"} and text and "\n" not in text and len(text) <= 48
                and not is_list_item_text(text) and not is_multilang_toc_title_text(text)
                and not is_feature_list_heading_text(text)
                and not _SECTION_NUMBER_PREFIX_RE.match(text)
                and not _CAPTION_PREFIX_RE.match(text)
                and not text.endswith(("。", ".", "：", ":", "；", ";"))
                and not ("，" in text and len(text) > 30)
                and not (nxt.type == "paragraph" and "。" in text)
                and (not page_height or not nxt.layout or not nxt.layout.bbox or nxt.layout.bbox[1] <= page_height * 0.45)):
            result[nxt.id] = "category"
    return result


def non_outline_heading_block_ids(
    document_ir: DocumentIR,
) -> dict[str, Literal["part_number", "category", "toc_title", "demoted_body"]]:
    """集中识别不进入 Word 标题大纲的首页型号/品类、目录标题及寄存器枚举值误标块，供计划与证据计数共用。"""
    result: dict[str, Literal["part_number", "category", "toc_title", "demoted_body"]] = dict(
        detect_cover_style_blocks(document_ir)
    )
    for block in document_ir.blocks:
        if block.type != "heading" or not is_visible_body_block(block) or block.id in result:
            continue
        text = (block.text or "").strip()
        if is_multilang_toc_title_text(text):
            result[block.id] = "toc_title"
        elif _ENUM_VALUE_HEADING_RE.match(text):
            result[block.id] = "demoted_body"
    return result


def _cluster_heading_heights(single_line_h: list[float]) -> tuple[float | None, float | None]:
    """用百分位截断的一维最小方差聚类把单行标题高度拆为 2–3 档，吸收 MinerU bbox ±1px 抖动与极小离群值。"""
    if len(single_line_h) < 6:
        return None, None
    p15 = single_line_h[int(len(single_line_h) * 0.15)]
    p95 = single_line_h[min(len(single_line_h) - 1, int(len(single_line_h) * 0.95))]
    if p95 - p15 < 3.0:
        return None, None
    clamped = [max(p15, min(p95, value)) for value in single_line_h]
    counts: dict[float, int] = {}
    for value in clamped:
        counts[value] = counts.get(value, 0) + 1
    uniq = sorted(counts)
    if len(uniq) < 2:
        return None, None

    def _sse(values: list[float]) -> tuple[float, float]:
        total_w = sum(counts[v] for v in values)
        mean = sum(v * counts[v] for v in values) / total_w
        return sum(counts[v] * (v - mean) ** 2 for v in values), mean

    if len(uniq) >= 3:
        best_3: tuple[float, int, int, float, float, float] | None = None
        for i in range(1, len(uniq) - 1):
            sse3, m3 = _sse(uniq[:i])
            for j in range(i + 1, len(uniq)):
                sse2, m2 = _sse(uniq[i:j])
                sse1, m1 = _sse(uniq[j:])
                if m1 < p95 - 1.0 or (m1 - m2) < 1.2 or (m2 - m3) < 1.2:
                    continue
                total_sse = sse3 + sse2 + sse1
                if best_3 is None or total_sse < best_3[0]:
                    best_3 = (total_sse, i, j, m3, m2, m1)
        if best_3 is not None:
            _, i, j, _m3, _m2, _m1 = best_3
            return (uniq[j - 1] + uniq[j]) / 2.0, (uniq[i - 1] + uniq[i]) / 2.0

    best_2: tuple[float, int, float, float] | None = None
    for i in range(1, len(uniq)):
        sse2, m2 = _sse(uniq[:i])
        sse1, m1 = _sse(uniq[i:])
        total_sse = sse2 + sse1
        if best_2 is None or total_sse < best_2[0]:
            best_2 = (total_sse, i, m2, m1)
    if best_2 is not None and (best_2[3] - best_2[2]) >= 1.5:
        cut = (uniq[best_2[1] - 1] + uniq[best_2[1]]) / 2.0
        return cut, cut
    return None, None


def infer_document_heading_levels(
    document_ir: DocumentIR,
    excluded_headings: dict[str, Any],
) -> dict[str, int]:
    """当整篇 IR 标题全部塌缩为单一层级时，结合编号规则与源 PDF bbox 行高聚类确定性推断 1–3 级标题。"""
    headings = sorted(
        (
            block for block in document_ir.blocks
            if block.type == "heading" and is_visible_body_block(block) and block.id not in excluded_headings
        ),
        key=lambda item: item.order,
    )
    if not headings:
        return {}
    raw_levels = {max(1, min(block.level or 1, 3)) for block in headings}
    if len(raw_levels) > 1:
        return {block.id: max(1, min(block.level or 1, 3)) for block in headings}

    texts = {block.id: (block.text or "").strip() for block in headings}
    has_chinese_major = any(_CHINESE_LEVEL1_RE.match(t) for t in texts.values())
    has_chinese_sub = any(_CHINESE_LEVEL2_RE.match(t) for t in texts.values())

    heights: dict[str, float] = {}
    for block in headings:
        bbox = block.layout.bbox if block.layout else None
        if bbox is not None and math.isfinite(bbox[1]) and math.isfinite(bbox[3]) and bbox[3] > bbox[1]:
            heights[block.id] = round(bbox[3] - bbox[1], 1)
    valid_h = sorted(heights.values())
    median_h = valid_h[len(valid_h) // 2] if valid_h else 0.0
    single_line_h = sorted(h for h in valid_h if median_h <= 0 or h <= median_h * 1.55)
    top_cut, mid_cut = _cluster_heading_heights(single_line_h)

    levels: dict[str, int] = {}
    last_level = 0
    # 当一级标题下直接出现连续同级三级标题时，将整组连续兄弟统一抬升为二级，避免仅首项升二级导致兄弟错级。
    promoting_direct_h3_siblings = False
    for block in headings:
        text = texts[block.id]
        explicit_level: int | None = None
        if _CHINESE_LEVEL1_RE.match(text):
            explicit_level = 1
        elif _CHINESE_LEVEL2_RE.match(text):
            explicit_level = 2
        elif (has_chinese_major or has_chinese_sub) and _ARABIC_DUNHAO_RE.match(text):
            explicit_level = 3
        elif re.match(r"^\s*\d+\.\d+", text):
            explicit_level = max(1, min(infer_heading_level(text), 3))
        if explicit_level is not None:
            level = explicit_level
        elif _MAJOR_CHAPTER_TITLE_RE.match(text):
            level = 1
        elif top_cut is not None and mid_cut is not None and block.id in heights:
            h = heights[block.id]
            if h > median_h * 1.55 or h >= top_cut:
                level = 1
            elif h >= mid_cut:
                level = 2
            else:
                level = 3
        else:
            level = 1
        if last_level == 0 and level > 1:
            level = 1
            promoting_direct_h3_siblings = False
        elif explicit_level is None and level == 3 and (last_level == 1 or promoting_direct_h3_siblings):
            level = 2
            promoting_direct_h3_siblings = True
        else:
            promoting_direct_h3_siblings = False
        levels[block.id] = level
        last_level = level
    return levels


def canonical_bytes(value: Any) -> bytes:
    """内容身份不含运行时路径、时间或对象身份。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def legacy_document_ir_payload(document_ir: DocumentIR, *, mode="json") -> dict:
    """历史输入未声明的 TAB 默认扩展不进入原 v1 身份；显式存在的字段仍保留。"""
    value = document_ir.model_dump(mode=mode)
    for field, default in (("table_references_version", None), ("table_placeholders_version", None),
                           ("table_placeholders", [])):
        if field not in document_ir.metadata.model_fields_set and value["metadata"].get(field) == default:
            value["metadata"].pop(field, None)
    return value


def document_ir_hash(document_ir: DocumentIR, *, legacy: bool = False) -> str:
    """有限 IR 沿用原身份；历史非有限值以带类型的无损表示隔离，不写回 IR。"""
    value = legacy_document_ir_payload(document_ir, mode="python") if legacy else document_ir.model_dump(mode="python")
    def has_nonfinite(item):
        if isinstance(item, float):
            return not math.isfinite(item)
        if isinstance(item, dict):
            return any(has_nonfinite(child) for child in item.values())
        return isinstance(item, (list, tuple)) and any(has_nonfinite(child) for child in item)
    if not has_nonfinite(value):
        return content_hash(legacy_document_ir_payload(document_ir) if legacy else document_ir.model_dump(mode="json"))
    def typed(item):
        if isinstance(item, dict):
            return ["object", [[key, typed(child)] for key, child in sorted(item.items())]]
        if isinstance(item, (list, tuple)):
            return ["array", [typed(child) for child in item]]
        if isinstance(item, float):
            if math.isnan(item):
                return ["nonfinite", "nan"]
            if math.isinf(item):
                return ["nonfinite", "positive_infinity" if item > 0 else "negative_infinity"]
            return ["float", item]
        if item is None:
            return ["null"]
        if isinstance(item, bool):
            return ["boolean", item]
        return ["integer" if isinstance(item, int) else "string", item]
    return content_hash(["document-ir-nonfinite/v1", typed(value)])


class RenderContract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    @model_validator(mode="after")
    def _json_contract(self):
        canonical_bytes(self.model_dump(mode="json"))
        return self


class ResourceIdentity(RenderContract):
    template_sha256: Sha256 | None
    effective_config_sha256: Sha256
    symbol_rules_sha256: Sha256 | None
    logo_sha256: Sha256 | None
    document_language: str


class TextPolicy(RenderContract):
    mode: TEXT_MODE
    style_group: str
    heading_level: int | None = None
    representative_block_id: str | None = None
    representative_item_index: int | None = None


class RenderDecision(RenderContract):
    decision_id: str
    block_id: str
    block_type: Literal["heading", "paragraph", "list", "formula", "table", "image"]
    order: int
    role: Literal["body", "page_header", "page_footer", "page_number"]
    source_page_index: int | None
    section_id: str | None = None
    region_id: str | None = None
    mode: Literal["native_text", "native_table", "table_expanded", "table_fallback", "native_image", "image_pair", "decoration", "unassigned"] = "unassigned"
    text_policies: list[TextPolicy] = Field(default_factory=list)
    style_group: str = "inherit"
    named_style: str | None = None
    page_break_before: bool = False
    keep_with_next: bool = False
    table_strategy: Literal["standard", "expanded", "fallback"] | None = None
    image_strategy: Literal["bbox_relative", "paired_tabs"] | None = None
    formula_strategy: Literal["omml_subset_or_text"] | None = None
    table_policy: dict[str, JsonValue] = Field(default_factory=dict)
    image_policy: dict[str, JsonValue] = Field(default_factory=dict)
    annotation_styles: list[str] = Field(default_factory=list)
    anchor_ref: str
    reason_codes: list[Literal["legacy_sequence", "layout_region", "image_pair", "decoration_joined", "semantic_page_break", "unassigned_layout"]] = Field(default_factory=list)


class RenderSection(RenderContract):
    section_id: str
    source_page_indices: list[int]
    orientation: Literal["portrait", "landscape", "inherit"]
    columns: Literal[1, 2, "inherit"]
    paper_policy: Literal["inherit_or_configured", "configured_or_a4"]
    start_kind: Literal["initial", "new_page", "continuous"]
    page_setup: dict[str, JsonValue]
    header_policy: Literal["linked_replace", "inherit"]
    footer_policy: Literal["linked_replace", "custom", "inherit"]


class RenderOperation(RenderContract):
    kind: Literal["section", "configure_page", "decoration", "block", "image_pair", "column_break"]
    section_id: str
    block_ids: list[str] = Field(default_factory=list)
    source_page_index: int | None = None
    page_width: float | None = None
    landscape: bool = False
    start_kind: Literal["initial", "new_page", "continuous"] = "initial"
    columns: int = 1
    decoration_kind: Literal["header", "footer"] | None = None
    decoration_policy: Literal["replace", "disabled", "custom"] | None = None
    keep_with_next: bool = False


class RenderPlan(RenderContract):
    schema_version: Literal["render-plan/v1"] = "render-plan/v1"
    renderer_policy_version: Literal["word-renderer-policy/v1"] = POLICY_VERSION
    input_ir_sha256: Sha256
    resource_identity: ResourceIdentity
    layout_mode: Literal["legacy_v1_fallback", "layout_v2"]
    styles: dict[str, dict[str, JsonValue]]
    sections: list[RenderSection]
    decisions: list[RenderDecision]
    operations: list[RenderOperation]
    plan_sha256: Sha256

    @model_validator(mode="after")
    def _identity(self):
        if self.plan_sha256 != content_hash(self.model_dump(mode="json", exclude={"plan_sha256"})):
            raise ValueError("渲染计划身份不一致。")
        return self


class TableFragmentPlan(RenderContract):
    fragment_id: str
    block_id: str | None
    render_owner_block_id: str
    render_input_sha256: Sha256 | None
    render_fragment_id: str | None
    status: Literal["rendered", "header_only", "empty", "missing"]
    source_rows: list[int]
    retained_source_rows: list[int]
    output_rows: list[int]
    removed_header_rows: list[int] | None
    shared_header_rows: list[int] | None
    content_scope_id: str | None
    repeated_header_ref: str | None
    upstream_covered_rows: list[int] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _ranges(self):
        for interval in (self.source_rows, self.retained_source_rows, self.output_rows,
                         self.removed_header_rows, self.shared_header_rows):
            if interval is not None and (len(interval) != 2 or not 0 <= interval[0] <= interval[1]):
                raise ValueError("ir_render_evidence:target_mismatch")
        if (self.source_rows[0] != 0 or self.retained_source_rows[1] != self.source_rows[1]
                or self.output_rows[1] - self.output_rows[0] != self.retained_source_rows[1] - self.retained_source_rows[0]
                or self.shared_header_rows != self.removed_header_rows
                or self.removed_header_rows != ([0, self.retained_source_rows[0]] if self.retained_source_rows[0] else None)):
            raise ValueError("ir_render_evidence:target_mismatch")
        covered = self.upstream_covered_rows
        if covered is not None and (self.status != "empty" or len(covered) != 2 or not 0 <= covered[0] < covered[1]):
            raise ValueError("ir_render_evidence:target_mismatch")
        return self


class TableAnnotationPlan(RenderContract):
    block_id: str
    field: Literal["captions", "footnotes"]
    item_index: int
    role: Literal["caption", "context", "note"]
    disposition: Literal["rendered", "coalesced"]
    representative_block_id: str | None = None
    representative_field: Literal["captions", "footnotes"] | None = None
    representative_item_index: int | None = None
    reason: Literal["table_annotation_coalesced"] | None = None


class TableLayoutPolicy(RenderContract):
    """冻结最终原生表格排版策略；计划、writer 与实物校验三方共用同一数据。"""

    policy_version: Literal["table-layout-policy/v1"] = "table-layout-policy/v1"
    width_strategy: Literal["content_driven", "five_column_weighted", "equal_or_minimum"]
    page_orientation: Literal["portrait", "landscape"]
    usable_width_emu: int
    column_widths_emu: list[int]
    header_rows: int
    row_cant_split: list[bool]
    cell_margin_dxa: int | None = None
    font_size_pt: float | None = None
    wide_table_warning: bool = False


class TableUnitPlan(RenderContract):
    unit_id: str
    logical_group_id: str
    anchor_block_id: str
    member_block_ids: list[str]
    fragments: list[TableFragmentPlan]
    annotations: list[TableAnnotationPlan]
    layout_policy: TableLayoutPolicy | None = Field(default=None, exclude_if=lambda value: value is None)


class RenderOperationV2(RenderOperation):
    kind: Literal["section", "configure_page", "decoration", "block", "image_pair", "column_break", "logical_table"]
    unit_id: str | None = None


class TextPolicyV2(TextPolicy):
    mode: TEXT_MODE | Literal["toc_formula", "toc_formula_first"]


class RenderDecisionV2(RenderDecision):
    text_policies: list[TextPolicyV2] = Field(default_factory=list)


class RenderPlanV2(RenderPlan):
    schema_version: Literal["render-plan/v2"] = "render-plan/v2"
    renderer_policy_version: Literal["word-renderer-policy/v2", "word-renderer-policy/v3"] = "word-renderer-policy/v2"
    layout_strategy: LayoutStrategy = Field(
        default=LEGACY_LAYOUT_STRATEGY,
        exclude_if=lambda value: value == LEGACY_LAYOUT_STRATEGY,
    )
    wide_table_landscape_enabled: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
    )
    decisions: list[RenderDecisionV2]
    operations: list[RenderOperationV2]
    table_units: list[TableUnitPlan]

    @model_validator(mode="after")
    def _toc_formula_version(self):
        modes = [policy.mode for decision in self.decisions for policy in decision.text_policies]
        has_formula_toc = any(mode in {"toc_formula", "toc_formula_first"} for mode in modes)
        if has_formula_toc != (self.renderer_policy_version == TOC_FORMULA_POLICY_VERSION):
            raise ValueError("目录公式策略与渲染计划版本不一致。")
        if has_formula_toc and sum(mode in {"toc", "toc_formula_first"} for mode in modes) != 1:
            raise ValueError("保留源公式的目录必须包含一个原生字段。")
        return self


def read_render_plan(value: Any) -> RenderPlan | RenderPlanV2:
    """只按显式版本解析；旧 hash 域和模型字段不接纳新语义。"""
    raw = value.model_dump(mode="json") if isinstance(value, (RenderPlan, RenderPlanV2)) else value
    if not isinstance(raw, dict):
        raise ValueError("ir_render_evidence:invalid_contract")
    model = {"render-plan/v1": RenderPlan, "render-plan/v2": RenderPlanV2}.get(raw.get("schema_version"))
    if model is None:
        raise ValueError("ir_render_evidence:invalid_contract")
    return model.model_validate(raw)


def select_text_policy(text: str, *, list_item: bool = False, allow_heading_inference: bool = True,
                       allow_toc: bool = True, single_column: bool = False) -> TextPolicy:
    """保留原自动文字分派优先级，writer 只执行这里选定的策略。

    ``allow_toc=False`` 用于目录区域外：跳过目录标题/目录项分支，原文按列表项或正文输出。
    ``single_column=True`` 启用三语外置目录标题词表，历史双栏策略保持原词表兼容。
    """
    toc_matcher = is_multilang_toc_title_text if single_column else is_toc_title_text
    if allow_toc and toc_matcher(text):
        return TextPolicy(mode="toc_title", style_group="toc_title")
    parsed = parse_toc_entry_text(text) if allow_toc else None
    if parsed is not None:
        level = max(1, min(infer_heading_level(parsed[0]) or 1, 3))
        return TextPolicy(mode="toc", style_group=f"toc_level{level}", heading_level=level)
    if list_item or is_list_item_text(text):
        return TextPolicy(mode="bullet", style_group="normal")
    if allow_heading_inference and looks_like_heading_text(text):
        level = max(1, min(infer_heading_level(text) or 1, 3))
        return TextPolicy(mode="heading", style_group=f"heading{level}", heading_level=level)
    return TextPolicy(mode="paragraph", style_group="normal")


TOC_TEXT_MODES = frozenset({"toc_title", "toc", "coalesced", "toc_formula", "toc_formula_first"})


def toc_region_block_ids(document_ir: DocumentIR, operations: list[Any], *, single_column: bool = False) -> frozenset[str]:
    """按写入顺序确定全文唯一的目录区域，目录类文本策略只允许出现在区域内。

    区域从首个含目录标题或目录项的正文块开始，到其后首个非目录正文标题为止（该标题不入区）。
    只看正文 block 操作：页眉页脚页码、表格、分栏等不改变状态，跨页目录不会被截断。
    修订历史等正文条目即使带点引导符和页码，也因位于区域外而不会并入 TOC 字段。
    """
    blocks = {block.id: block for block in document_ir.blocks}
    infer_headings = document_ir.schema_version == "document-ir/v1"
    toc_matcher = is_multilang_toc_title_text if single_column else is_toc_title_text
    region: set[str] = set()
    inside = False
    for operation in operations:
        if operation.kind != "block" or not operation.block_ids:
            continue
        block = blocks[operation.block_ids[0]]
        if block.layout is not None and block.layout.role != "body":
            continue
        if block.type == "list":
            texts = block.list_items or []
        elif block.type in {"heading", "paragraph"}:
            texts = [block.text or ""]
        else:
            continue
        tocish = any(toc_matcher(text) or parse_toc_entry_text(text) is not None for text in texts)
        if inside and not tocish and (block.type == "heading" or block.type == "paragraph" and select_text_policy(
                texts[0], allow_heading_inference=infer_headings, single_column=single_column).mode == "heading"):
            break
        if tocish:
            inside = True
        if inside:
            region.add(block.id)
    return frozenset(region)


def _complete_two_column_text_region(page: LayoutPage, source_blocks: list[DocumentIRBlock]) -> LayoutRegion | None:
    """完整左→右文字流沿用来源顺序，避免纵向 band 碎片切断阅读流。

    只调整已有双栏证据页的调度；原布局区域仍用于聚合证据和历史恢复。
    """
    if not any(region.kind == "two_col" for region in page.regions):
        return None
    body_ids = {block.id for region in page.regions for block in region.blocks}
    blocks = [block for block in source_blocks if block.id in body_ids]
    column_runs = []
    for block in blocks:
        hint = block.layout.column_hint if block.layout is not None else None
        if block.type not in {"heading", "paragraph", "formula"} or hint not in {"left", "right"}:
            return None
        if not column_runs or column_runs[-1] != hint:
            column_runs.append(hint)
    return LayoutRegion("two_col", blocks) if column_runs == ["left", "right"] else None


def semantic_page_break_block_id(page: LayoutPage, *, regions: list[LayoutRegion] | None = None) -> str | None:
    """按调度首块判断起页；未提供调度时保留原布局区域语义。"""
    block = next((block for region in (page.regions if regions is None else regions) for block in region.blocks), None)
    if block is not None and (block.type == "heading" or block.type == "table" and block.captions
            or block.type == "paragraph" and block.metadata.get("annotation_role") == "table_context"):
        return block.id
    return None


def _build_render_plan_v1(document_ir: DocumentIR, *, layout_plan: LayoutPlan, effective_config: TemplateConfigPackage,
                      resource_identity: ResourceIdentity, table_strategies: dict[str, str] | None = None,
                      table_models: dict[str, Any] | None = None,
                      landscape_table_block_ids: frozenset[str] = frozenset()) -> RenderPlan:
    """在 Word 对象创建前冻结顺序、分节与策略；不修改源 IR。"""
    ids = [block.id for block in document_ir.blocks]
    if len(ids) != len(set(ids)) or any(not value for value in ids):
        raise ValueError("ir_render_evidence:block_coverage_mismatch")
    config = effective_config
    scoped_annotations = preserves_annotation_positions(document_ir)
    if table_strategies is None:
        from app.services.renderer.table_renderer import prepare_table_input
        prepared = {block.id: prepare_table_input(block, effective_config) for block in document_ir.blocks if block.type == "table"}
        table_strategies = {key: value[1] for key, value in prepared.items()}
        table_models = {key: value[0] for key, value in prepared.items()}
    blocks_by_id = {block.id: block for block in document_ir.blocks}
    decisions = {block.id: RenderDecision(
        decision_id="render-decision:" + content_hash(["render-decision/v1", block.id]),
        block_id=block.id, block_type=block.type, order=block.order,
        role=block.layout.role if block.layout else "body",
        source_page_index=block.layout.page_index if block.layout and block.layout.page_index is not None else block.page_index,
        anchor_ref="render-block:" + content_hash(["render-block/v1", block.id]),
    ) for block in document_ir.blocks}
    sections, operations = [], []
    from app.services.renderer.image_evidence import IMAGE_GENERATION_POLICY, source_image_position
    spans = {
        block_id: span
        for span in build_image_plan(document_ir, layout_strategy=layout_plan.layout_strategy)
        for block_id in span.block_ids
    }
    source_blocks = sorted(document_ir.blocks, key=lambda block: block.order)
    figure_sections: dict[str, list[DocumentIRBlock]] = {}
    for block in source_blocks:
        if block.metadata.get("annotation_role") == FIGURE_SECTION_ROLE:
            span = spans[block.metadata["source_block_id"]]
            figure_sections.setdefault(span.id, []).append(block)
    figure_section_ids = {block.id for headings in figure_sections.values() for block in headings}
    consumed_images = set()
    legacy = layout_plan.mode == "legacy_v1_fallback"
    single_column = is_single_column_strategy(layout_plan.layout_strategy)

    def section(page, *, columns=1, start="initial", landscape=False):
        section_id = f"section_{len(sections)}"
        planned_columns: Literal[1, 2, "inherit"] = (
            columns if start == "continuous" or (single_column and not legacy) else "inherit"
        )
        sections.append(RenderSection(section_id=section_id, source_page_indices=[page.index],
            orientation="inherit" if legacy else "landscape" if landscape else "portrait", columns=planned_columns,
            paper_policy="inherit_or_configured" if legacy else "configured_or_a4",
            start_kind=start, page_setup=config.page_setup.model_dump(mode="json"),
            header_policy="linked_replace" if config.header.enabled else "inherit",
            footer_policy="custom" if config.footer.enabled and (config.footer.left_text or config.footer.right_text)
                else "linked_replace" if config.footer.enabled else "inherit"))
        operations.append(RenderOperation(kind="section", section_id=section_id, start_kind=start, columns=columns))
        return section_id

    current = None
    previous_landscape = False
    previous_exclusive = False
    current_landscape = False
    section_has_body = False
    use_per_table_landscape = bool(single_column and not legacy and landscape_table_block_ids)

    def _switch_section_orientation(page: LayoutPage, target_landscape: bool) -> None:
        nonlocal current, current_landscape, section_has_body
        if target_landscape == current_landscape:
            return
        if not section_has_body and sections:
            # 当前节尚未输出任何正文块时原地更新方向，避免产生前导空白页。
            sections[-1].orientation = "landscape" if target_landscape else "portrait"
            for op in reversed(operations):
                if op.kind == "configure_page" and op.section_id == current:
                    op.landscape = target_landscape
                    break
            else:
                operations.append(RenderOperation(
                    kind="configure_page", section_id=current, source_page_index=page.index, landscape=target_landscape,
                ))
        else:
            current = section(page, columns=1, start="new_page", landscape=target_landscape)
            operations.append(RenderOperation(
                kind="configure_page", section_id=current, source_page_index=page.index, landscape=target_landscape,
            ))
            section_has_body = False
        current_landscape = target_landscape

    for page_index, page in enumerate(layout_plan.pages):
        landscape = page.landscape
        # 独占页前后都开新页分节：分节继承前一节的单栏收尾，也不会在首页或末页多出空白页。
        exclusive = is_exclusive_page(page)
        if use_per_table_landscape:
            new_page = exclusive or previous_exclusive
            if current is None or new_page:
                current = section(page, start="initial" if current is None else "new_page", landscape=landscape)
                current_landscape = landscape
                section_has_body = False
                operations.append(RenderOperation(kind="configure_page", section_id=current,
                    source_page_index=page.index, landscape=landscape))
            else:
                if page.index not in sections[-1].source_page_indices:
                    sections[-1].source_page_indices.append(page.index)
                if not current_landscape:
                    operations.append(RenderOperation(kind="configure_page", section_id=current,
                        source_page_index=page.index, landscape=landscape))
        else:
            new_page = landscape != previous_landscape or exclusive or previous_exclusive
            if current is None or not legacy and new_page:
                current = section(page, start="initial" if current is None else "new_page", landscape=landscape)
            elif page.index not in sections[-1].source_page_indices:
                sections[-1].source_page_indices.append(page.index)
            if not legacy:
                operations.append(RenderOperation(kind="configure_page", section_id=current,
                    source_page_index=page.index, landscape=landscape))
        if not legacy:
            for kind, blocks, enabled, custom in (
                ("header", page.header_blocks, config.header.enabled, False),
                ("footer", page.footer_blocks + page.page_number_blocks, config.footer.enabled,
                 bool(config.footer.left_text or config.footer.right_text)),
            ):
                if blocks:
                    operations.append(RenderOperation(kind="decoration", section_id=current, block_ids=[b.id for b in blocks],
                        decoration_kind=kind, decoration_policy="disabled" if not enabled else "custom" if custom else "replace"))
                    for block in blocks:
                        decisions[block.id].mode = "decoration"
                        decisions[block.id].section_id = current
                        decisions[block.id].style_group = kind
                        decisions[block.id].reason_codes = ["decoration_joined"]
        break_id = None
        regions = list(enumerate(page.regions))
        if not legacy:
            if not single_column:
                text_region = _complete_two_column_text_region(page, source_blocks)
                if text_region is not None:
                    regions = [(0, text_region)]
                else:
                    regions = list(enumerate(complete_two_column_tails(page, source_blocks)))
                if page_index > 0 and not new_page:
                    break_id = semantic_page_break_block_id(page, regions=[region for _, region in regions])
            # 复用 RND-503 的图片调度：仅抽出确认组或与原生栏读序冲突的 span。
            body_ids = {block.id for region in page.regions for block in region.blocks}
            source_images = [block.id for block in source_blocks if block.id in body_ids and block.type == "image"]
            native_images = []
            for region in page.regions:
                left, right = split_two_col_blocks(region.blocks) if region.kind == "two_col" else (region.blocks, [])
                native_images.extend(block.id for block in [*left, *right] if block.type == "image")
            source_positions = {block_id: index for index, block_id in enumerate(source_images)}
            positions = [source_positions[block_id] for block_id in native_images]
            suffix_min = [len(positions)] * (len(positions) + 1)
            for index in range(len(positions) - 1, -1, -1):
                suffix_min[index] = min(positions[index], suffix_min[index + 1])
            anchored_spans = {spans[block_id].id for block_id in source_images} & figure_sections.keys()
            overlay_spans, prefix_max = set(anchored_spans), -1
            for index, block_id in enumerate(native_images):
                span = spans[block_id]
                if (positions[index] < prefix_max or positions[index] > suffix_min[index + 1]
                        or span.mode == "group" and IMAGE_GENERATION_POLICY == "grouped/v1"):
                    overlay_spans.add(span.id)
                prefix_max = max(prefix_max, positions[index])
            overlay_ids = {block_id for block_id in source_images if spans[block_id].id in overlay_spans}
            if overlay_ids:
                scheduled_regions, regions, pending = regions, [], set()
                sections_placed = set()
                def flush_pending():
                    for region_index, region in scheduled_regions:
                        blocks = [block for block in region.blocks if block.id in pending]
                        if blocks:
                            regions.append((region_index, LayoutRegion(region.kind, blocks)))
                    pending.clear()
                for block in source_blocks:
                    if block.id not in body_ids or block.id in figure_section_ids:
                        continue
                    if block.id in overlay_ids:
                        flush_pending()
                        span_id = spans[block.id].id
                        # 章节来自同块题注且没有独立 bbox，随所属图片 span 进入原生调度。
                        headings = figure_sections.get(span_id, []) if span_id not in sections_placed else []
                        sections_placed.add(span_id)
                        regions.append((-1, LayoutRegion("one_col", [*headings, block])))
                    else:
                        pending.add(block.id)
                flush_pending()
                if not single_column and anchored_spans and page_index > 0 and not new_page:
                    break_id = semantic_page_break_block_id(page, regions=[region for _, region in regions])
        for region_index, region in regions:
            if region.kind == "two_col":
                current = section(page, columns=2, start="continuous", landscape=landscape)
                left, right = split_two_col_blocks(region.blocks)
                ordered = [*left, None, *right]
            else:
                ordered = region.blocks
            for block in region.blocks:
                if block.type == "image" and block.id in consumed_images:
                    continue
                decision = decisions[block.id]
                decision.section_id, decision.region_id = current, f"page_{page.index}_region_{region_index}"
                decision.page_break_before = block.id == break_id
                decision.keep_with_next = (block.type == "heading" or block.metadata.get("annotation_role") == "table_context"
                                          or block.type == "paragraph" and is_exclusive_degraded_block(block))
                decision.reason_codes = ["legacy_sequence" if legacy else "layout_region"]
                if decision.page_break_before:
                    decision.reason_codes.append("semantic_page_break")
                if block.type == "table":
                    strategy = table_strategies[block.id]
                    decision.table_strategy = strategy
                    decision.mode = {"standard": "native_table", "expanded": "table_expanded", "fallback": "table_fallback"}[strategy]
                    decision.style_group, decision.named_style = "table_content", config.table_style.style_name
                    from app.services.renderer.table_renderer import table_annotation_style, table_config_for_columns
                    contexts = read_table_annotation_source(block).context_indices if scoped_annotations else None
                    captions = annotation_items(block.captions, preserve_positions=scoped_annotations)
                    decision.annotation_styles = [
                        table_annotation_style(text, is_context=index in contexts if contexts is not None else None)
                        for index, text in captions.items()]
                    decision.annotation_styles.extend(
                        "table_note" for _ in annotation_items(block.footnotes, preserve_positions=scoped_annotations))
                    model = (table_models or {}).get(block.id)
                    if model is not None:
                        decision.table_policy = {"row_count": len(model.rows), "column_count": model.max_columns,
                            "content_style": table_config_for_columns(config, model.max_columns).table_content.model_dump(mode="json"),
                            "width_strategy": "five_column_weighted" if model.max_columns == 5 else "equal_or_minimum",
                            "repeat_first_row": True, "cant_split_rows": True}
                elif block.type == "image":
                    decision.mode, decision.image_strategy = "native_image", "bbox_relative"
                    decision.style_group = "caption"
                    decision.annotation_styles = ["caption"] * len(image_annotations(block, preserve_positions=scoped_annotations))
                    decision.image_policy = {"width_strategy": "bbox_relative_with_column_cap", "source_page_width": page.width,
                        "bbox": source_image_position(block)["bbox"], "annotation_count": len(decision.annotation_styles),
                        "generation_policy": IMAGE_GENERATION_POLICY, "span_id": spans[block.id].id, "planned_mode": spans[block.id].mode}
                else:
                    decision.mode = "native_text"
                    decision.annotation_styles = [text_annotation_style(block, field, index)
                                                  for field, index, _ in text_annotations(block)]
            for block in ordered:
                if block is not None and block.type == "image":
                    if block.id in consumed_images:
                        continue
                    if use_per_table_landscape:
                        _switch_section_orientation(page, False)
                    span = spans[block.id]
                    block_ids = list(span.block_ids) if span.mode == "group" and IMAGE_GENERATION_POLICY == "grouped/v1" else [block.id]
                    for block_id in block_ids:
                        decision = decisions[block_id]
                        decision.section_id, decision.region_id = current, f"page_{page.index}_region_{region_index}"
                    consumed_images.update(block_ids)
                else:
                    if use_per_table_landscape and block is not None:
                        _switch_section_orientation(page, block.id in landscape_table_block_ids)
                    block_ids = [] if block is None else [block.id]
                    for block_id in block_ids:
                        decisions[block_id].section_id = current
                if block_ids:
                    if page.index not in sections[-1].source_page_indices:
                        sections[-1].source_page_indices.append(page.index)
                    section_has_body = True
                operations.append(RenderOperation(kind="column_break" if block is None else "block", section_id=current,
                    block_ids=block_ids, page_width=page.width))
            if region.kind == "two_col":
                current = section(page, start="continuous", landscape=landscape)
        previous_landscape = landscape
        previous_exclusive = exclusive
    for operation in operations:
        if operation.kind == "block" and len(operation.block_ids) > 1:
            first = decisions[operation.block_ids[0]]
            for block_id in operation.block_ids[1:]:
                block = blocks_by_id[block_id]
                decision = decisions[block_id]
                decision.mode, decision.image_strategy, decision.style_group = "native_image", "bbox_relative", "caption"
                decision.annotation_styles = ["caption"] * len(image_annotations(block, preserve_positions=scoped_annotations))
                decision.image_policy = {**first.image_policy, "bbox": source_image_position(block)["bbox"],
                    "annotation_count": len(decision.annotation_styles)}
                decision.reason_codes = list(first.reason_codes)
    representative = None
    toc_region = toc_region_block_ids(document_ir, operations, single_column=single_column)
    non_outline_headings = non_outline_heading_block_ids(document_ir) if single_column else {}
    inferred_heading_levels = infer_document_heading_levels(document_ir, non_outline_headings) if single_column else {}
    in_feature_list_section = False
    for operation in operations:
        if operation.kind in {"section", "column_break", "logical_table"}:
            in_feature_list_section = False
            continue
        if operation.kind != "block":
            continue
        block = blocks_by_id[operation.block_ids[0]]
        decision = decisions[block.id]
        if decision.mode == "native_text" and (alias := block.caption_text_alias_index) is not None:
            policies = []
            decision.style_group = text_annotation_style(block, "captions", alias)
            decision.named_style = (config.heading_word_style_name_for_level(block.level)
                                    if block.type == "heading" else config.normal.word_style_name)
            in_feature_list_section = False
        elif block.id in non_outline_headings:
            kind = non_outline_headings[block.id]
            if kind == "toc_title":
                policies = [TextPolicy(mode="toc_title", style_group="toc_title")]
            elif kind == "demoted_body":
                policies = [TextPolicy(mode="paragraph", style_group="normal")]
            else:
                policies = [TextPolicy(mode="paragraph", style_group=kind)]
            in_feature_list_section = False
        elif block.type == "heading":
            level = inferred_heading_levels.get(block.id, max(1, min(block.level or 1, 3)))
            policies = [TextPolicy(mode="heading", style_group=f"heading{level}", heading_level=level)]
            in_feature_list_section = bool(
                single_column and is_feature_list_heading_text(block.text or "")
            )
        elif block.type == "formula":
            policies = [TextPolicy(mode="formula", style_group="normal")]
            decision.formula_strategy = "omml_subset_or_text"
            in_feature_list_section = False
        elif block.type in {"paragraph", "list"}:
            # 单栏策略下忽略跨页合并残留的纯空段落（无正文且无注释），避免在 Word 中输出多余空行。
            if single_column and block.type == "paragraph" and not (block.text or "").strip() and not text_annotations(block):
                policies = []
            else:
                texts = block.list_items or [] if block.type == "list" else [block.text or ""]
                policies = [select_text_policy(text, list_item=block.type == "list", allow_heading_inference=document_ir.schema_version == "document-ir/v1",
                                              allow_toc=block.id in toc_region, single_column=single_column) for text in texts]
                # 特征/应用区块内丢失项目符号的短独立条目统一按无序列表缩进，避免套用正文首行两汉字缩进。
                if (single_column and in_feature_list_section and block.type == "paragraph"
                        and len(policies) == 1 and policies[0].mode == "paragraph"):
                    raw_text = (texts[0] or "").strip()
                    if (raw_text and "\n" not in raw_text and len(raw_text) <= 80
                            and raw_text.count("。") <= 1 and not raw_text.endswith("。")):
                        policies[0] = TextPolicy(mode="bullet", style_group="normal")
                elif (single_column and block.type == "paragraph"
                        and len(policies) == 1 and policies[0].mode == "paragraph"
                        and block.metadata.get("annotation_role") != "table_context"):
                    raw_text = (texts[0] or "").strip()
                    if (raw_text and "\n" not in raw_text and len(raw_text) <= 72
                            and not raw_text.endswith(("。", "."))
                            and _STANDALONE_FIGURE_CAPTION_RE.match(raw_text)
                            and not _FIGURE_PROSE_REF_RE.search(raw_text)):
                        policies[0] = TextPolicy(mode="paragraph", style_group="caption")
                # table_context 原实现先占用 TOC 槽位，再采用 context 样式；保持该顺序。
                for index, policy in enumerate(policies):
                    if policy.mode == "toc":
                        if representative is not None:
                            policy.mode = "coalesced"
                            policy.representative_block_id, policy.representative_item_index = representative
                        else:
                            representative = (block.id, index)
                    if block.type == "paragraph" and block.metadata.get("annotation_role") == "table_context" and policy.mode != "coalesced":
                        policy.mode, policy.style_group = "table_context", "normal"
        else:
            policies = []
            if block.type in {"table", "image"}:
                in_feature_list_section = False
        decision.text_policies = policies
        if policies:
            decision.style_group = policies[0].style_group
            style = getattr(config, decision.style_group)
            decision.named_style = config.heading_word_style_name_for_level(policies[0].heading_level) if policies[0].mode == "heading" else style.word_style_name
    for decision in decisions.values():
        if decision.mode == "unassigned":
            decision.reason_codes = ["unassigned_layout"]
    style_names = (
        "normal", "heading1", "heading2", "heading3", "toc_title", "toc_level1", "toc_level2", "toc_level3",
        "table_content", "table_style", "table_note", "caption", "long_table_caption",
    )
    if single_column:
        style_names = ("part_number", "category", *style_names)
    styles = {name: getattr(config, name).model_dump(mode="json") for name in style_names}
    value = dict(input_ir_sha256=document_ir_hash(document_ir), resource_identity=resource_identity.model_dump(mode="json"),
        layout_mode=layout_plan.mode, styles=styles, sections=[s.model_dump(mode="json") for s in sections],
        decisions=[d.model_dump(mode="json") for d in decisions.values()], operations=[o.model_dump(mode="json") for o in operations],
        schema_version="render-plan/v1", renderer_policy_version=POLICY_VERSION)
    return RenderPlan.model_validate({**value, "plan_sha256": content_hash(value)})


def build_render_plan(document_ir: DocumentIR, *, layout_plan: LayoutPlan, effective_config: TemplateConfigPackage,
                      resource_identity: ResourceIdentity, table_strategies: dict[str, str] | None = None,
                      table_models: dict[str, Any] | None = None, logical_table_plan=None,
                      wide_table_landscape_enabled: bool = False,
                      template_margins_emu: tuple[int, int, int, int] | None = None) -> RenderPlanV2:
    """保留原普通调度，以唯一 unit 替换表操作；全部源 decision 保持一条。"""
    from dataclasses import replace
    from app.services.renderer.logical_table_plan import build_content_table_plan, table_unit_contracts
    from app.services.renderer.table_renderer import (
        compute_table_layout_policy_dict,
        section_usable_dimensions_emu,
        table_config_for_columns,
    )
    tables = logical_table_plan or build_content_table_plan(document_ir, layout_plan)
    effective_wide_landscape = bool(
        wide_table_landscape_enabled and layout_plan.layout_strategy == STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY
    )
    portrait_usable = section_usable_dimensions_emu(
        effective_config.page_setup, landscape=False, template_margins_emu=template_margins_emu,
    )
    landscape_usable = section_usable_dimensions_emu(
        effective_config.page_setup, landscape=True, template_margins_emu=template_margins_emu,
    )
    unit_policies: dict[str, TableLayoutPolicy] = {}
    landscape_anchor_ids: set[str] = set()
    for native in tables.units:
        policy_dict = (
            compute_table_layout_policy_dict(
                native,
                table_content_style=effective_config.table_content,
                layout_strategy=layout_plan.layout_strategy,
                portrait_usable=portrait_usable,
                landscape_usable=landscape_usable,
                wide_table_landscape_enabled=effective_wide_landscape,
            )
            if layout_plan.mode == "layout_v2"
            else None
        )
        if policy_dict is not None:
            policy = TableLayoutPolicy.model_validate(policy_dict)
            unit_policies[native.key] = policy
            if policy.page_orientation == "landscape":
                landscape_anchor_ids.add(document_ir.blocks[native.anchor_block_index].id)
    output_layout = replace(layout_plan, pages=tables.output_pages(layout_plan))
    original = _build_render_plan_v1(
        document_ir, layout_plan=output_layout, effective_config=effective_config,
        resource_identity=resource_identity, table_strategies=table_strategies, table_models=table_models,
        landscape_table_block_ids=frozenset(landscape_anchor_ids),
    )
    units = [
        unit.model_copy(update={"layout_policy": unit_policies.get(unit.unit_id)})
        if unit.unit_id in unit_policies else unit
        for unit in table_unit_contracts(document_ir, tables)
    ]
    anchors = {unit.anchor_block_id: unit for unit in units}
    native_by_id = {native.key: native for native in tables.units}
    decisions = {decision.block_id: decision for decision in original.decisions}
    sections = {section.section_id: section for section in original.sections}
    source_rank = {page.index: rank for rank, page in enumerate(layout_plan.pages)}
    operations = []
    for operation in original.operations:
        value = operation.model_dump(mode="json")
        unit = anchors.get(operation.block_ids[0]) if operation.kind == "block" else None
        if unit is not None:
            value.update(kind="logical_table", unit_id=unit.unit_id, block_ids=unit.member_block_ids)
            first = decisions[unit.anchor_block_id]
            native = native_by_id[unit.unit_id]
            policy = unit.layout_policy
            synced_policy: dict[str, Any] | None = None
            if policy is not None:
                resolved_content_style = table_config_for_columns(
                    effective_config, native.columns,
                ).table_content.model_copy(update={"font_size": policy.font_size_pt}).model_dump(mode="json")
                synced_policy = {
                    "row_count": native.rows,
                    "column_count": native.columns,
                    "content_style": resolved_content_style,
                    "width_strategy": policy.width_strategy,
                    "page_orientation": policy.page_orientation,
                    "usable_width_emu": policy.usable_width_emu,
                    "header_rows": policy.header_rows,
                    "repeat_first_row": policy.header_rows > 0,
                    "cant_split_rows": all(policy.row_cant_split) if policy.row_cant_split else True,
                    "cell_margin_dxa": policy.cell_margin_dxa,
                    "font_size_pt": policy.font_size_pt,
                    "wide_table_warning": policy.wide_table_warning,
                }
            for block_id in unit.member_block_ids:
                decision = decisions[block_id]
                decision.mode, decision.table_strategy = "native_table", "standard"
                decision.section_id, decision.region_id = first.section_id, first.region_id
                if synced_policy is not None:
                    decision.table_policy = dict(synced_policy)
            section = sections[first.section_id]
            pages = {fragment.source.source_span.page_index for fragment in native.fragments
                     if fragment.source.source_span.page_index is not None}
            section.source_page_indices = sorted(set(section.source_page_indices) | pages,
                key=lambda page: (source_rank.get(page, len(source_rank)), page))
        operations.append(RenderOperationV2.model_validate(value))
    value = original.model_dump(mode="json", exclude={"plan_sha256"})
    serialized_decisions = {key: decision.model_dump(mode="json") for key, decision in decisions.items()}
    preserve_toc_formulas = _plan_toc_formula_paragraphs(document_ir, original.operations, serialized_decisions, effective_config)
    version = TOC_FORMULA_POLICY_VERSION if preserve_toc_formulas else "word-renderer-policy/v2"
    value.update(schema_version="render-plan/v2", renderer_policy_version=version,
        sections=[section.model_dump(mode="json") for section in sections.values()],
        decisions=list(serialized_decisions.values()),
        operations=[operation.model_dump(mode="json") for operation in operations],
        table_units=[unit.model_dump(mode="json") for unit in units])
    if layout_plan.layout_strategy != LEGACY_LAYOUT_STRATEGY:
        value["layout_strategy"] = layout_plan.layout_strategy
    if effective_wide_landscape:
        value["wide_table_landscape_enabled"] = True
    return RenderPlanV2.model_validate({**value, "plan_sha256": content_hash(value)})


def _plan_toc_formula_paragraphs(document_ir, operations, decisions, config) -> bool:
    """只为实际含公式的目录按 writer 顺序重建字段代表，表格上下文仍是正文。"""
    blocks = {block.id: block for block in document_ir.blocks}
    items = []
    for operation in operations:
        if operation.kind != "block":
            continue
        block_id = operation.block_ids[0]
        policies = decisions[block_id]["text_policies"]
        block = blocks[block_id]
        if block.type not in {"paragraph", "list"} or not policies:
            continue
        texts = (block.list_items or []) if block.type == "list" else [block.text or ""]
        table_context = block.type == "paragraph" and block.metadata.get("annotation_role") == "table_context"
        for index, (text, policy) in enumerate(zip(texts, policies, strict=True)):
            if policy["mode"] in {"toc", "coalesced"}:
                items.append((block_id, index, policy, table_context, not table_context and bool(content_math_spans(text))))
    if not any(formula for _, _, _, _, formula in items):
        return False

    representative = None
    for block_id, index, policy, table_context, formula in items:
        style = policy["style_group"]
        owner_block, owner_index = None, None
        if table_context:
            mode, style = "table_context", "normal"
        elif representative is None:
            representative = (block_id, index)
            mode = "toc_formula_first" if formula else "toc"
        elif formula:
            mode, style = "toc_formula", "normal"
        else:
            mode = "coalesced"
            owner_block, owner_index = representative
        policy.update(mode=mode, style_group=style, representative_block_id=owner_block, representative_item_index=owner_index)
        if index == 0:
            decisions[block_id].update(style_group=style, named_style=getattr(config, style).word_style_name)
    return True
