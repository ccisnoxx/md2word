"""按源结构整理 MinerU 注释，并为题注重绑保留可核验的来源。"""

from __future__ import annotations

import re
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from app.conversion.docx_rules.mineru_content import (
    append_footnote_fragment, classify_mineru_block, clean_text, coerce_text_list, mineru_raw_text_preserving_lines,
    merge_footnote_fragments,
)
from app.services.document_ir.artifact_validator import parse_valid_bbox
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.layout_signals import parse_page_index
from app.services.document_ir.table_annotations import (
    is_mixed_table_context_annotation, is_table_context_annotation,
)
from app.services.document_ir.table_figure import split_table_figure_caption
from app.services.renderer.datasheet_semantics import multilang_caption_labels


RULE_VERSION = "caption-reconciliation/v1"
NUMBERED_CAPTION_RE = re.compile(
    r"^\s*(?P<label>图|表|Figure|Table)\s*(?P<number>[0-9]+)"
    r"(?![A-Za-z0-9]|[.．]\d|[-–—][A-Za-z0-9]|\s*[（(][A-Za-z0-9]|\s*[、,，/&]\s*\d)",
    re.IGNORECASE,
)
CAPTION_TOKEN_RE = re.compile(r"(?:图|表|\bFigure|\bTable)\s*[0-9]+", re.IGNORECASE)
CAPTION_LEAD_RE = re.compile(r"^\s*(?:图|表|Figure\b|Table\b)", re.IGNORECASE)
NUMBER_CONTINUATION_RE = re.compile(
    r"^\s*(?:[-–—~～至到、,，/&]|与|及|和|或|and\b|or\b|to\b|through\b)"
    r"\s*(?:(?:图|表|Figure|Table)\s*)?[0-9]", re.IGNORECASE,
)
_INLINE_JOIN_SUFFIX_RE = re.compile(
    r"(?:[-–—~～至到、,，/&]|与|及|和|或|\band|\bor|\bto|\bthrough)\s*$", re.IGNORECASE,
)
_TABLE_CAPTION_TOKEN_RE = re.compile(r"(?:表|\bTable)\s*[0-9]+", re.IGNORECASE)
_WORD_LETTER_CLASS = r"A-Za-z0-9\u0400-\u04ff"


@dataclass(frozen=True)
class _CaptionPatternSet:
    """按兼容模式隔离历史中英词表与三语扩展词表的题注解析正则集合。"""

    numbered_re: re.Pattern[str]
    token_re: re.Pattern[str]
    lead_re: re.Pattern[str]
    continuation_re: re.Pattern[str]
    inline_join_suffix_re: re.Pattern[str]
    table_token_re: re.Pattern[str]
    figure_labels: frozenset[str]
    table_labels: frozenset[str]


_LEGACY_PATTERNS = _CaptionPatternSet(
    numbered_re=NUMBERED_CAPTION_RE,
    token_re=CAPTION_TOKEN_RE,
    lead_re=CAPTION_LEAD_RE,
    continuation_re=NUMBER_CONTINUATION_RE,
    inline_join_suffix_re=_INLINE_JOIN_SUFFIX_RE,
    table_token_re=_TABLE_CAPTION_TOKEN_RE,
    figure_labels=frozenset({"图", "figure"}),
    table_labels=frozenset({"表", "table"}),
)


def _is_alpha_non_cjk(ch: str) -> bool:
    code = ord(ch)
    return ch.isalpha() and not (0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF or 0xF900 <= code <= 0xFAFF)


def _escape_caption_label(label: str, *, with_left_boundary: bool = False, with_right_boundary: bool = False) -> str:
    escaped = r"\s+".join(re.escape(part) for part in label.strip().split())
    left = rf"(?<![{_WORD_LETTER_CLASS}])" if with_left_boundary and _is_alpha_non_cjk(label[0]) else ""
    right = rf"(?![{_WORD_LETTER_CLASS}])" if with_right_boundary and _is_alpha_non_cjk(label[-1]) else ""
    return f"{left}{escaped}{right}"


@lru_cache(maxsize=1)
def _multilang_patterns() -> _CaptionPatternSet:
    """仅在 allow_inline_caption_split=True 下启用三语（中/英/俄）图注与表题标签正则。"""
    figure_terms, table_terms = multilang_caption_labels()
    all_terms = tuple(sorted({*figure_terms, *table_terms}, key=lambda item: (-len(item), item.lower())))
    all_raw = "|".join(_escape_caption_label(term) for term in all_terms)
    all_tokens = "|".join(_escape_caption_label(term, with_left_boundary=True) for term in all_terms)
    all_leads = "|".join(_escape_caption_label(term, with_right_boundary=True) for term in all_terms)
    table_tokens = "|".join(_escape_caption_label(term, with_left_boundary=True) for term in table_terms)
    return _CaptionPatternSet(
        numbered_re=re.compile(
            rf"^\s*(?P<label>{all_raw})\s*(?P<number>[0-9]+)"
            rf"(?![{_WORD_LETTER_CLASS}]|[.．]\d|[-–—][{_WORD_LETTER_CLASS}]|\s*[（(][{_WORD_LETTER_CLASS}]|\s*[、,，/&]\s*\d)",
            re.IGNORECASE,
        ),
        token_re=re.compile(rf"(?:{all_tokens})\s*[0-9]+", re.IGNORECASE),
        lead_re=re.compile(rf"^\s*(?:{all_leads})", re.IGNORECASE),
        continuation_re=re.compile(
            r"^\s*(?:[-–—~～至到、,，/&]|与|及|和|或|and\b|or\b|to\b|through\b|и\b|или\b|по\b|до\b)"
            rf"\s*(?:(?:{all_raw})\s*)?[0-9]",
            re.IGNORECASE,
        ),
        inline_join_suffix_re=re.compile(
            rf"(?:[-–—~～至到、,，/&]|与|及|和|或|(?<![{_WORD_LETTER_CLASS}])(?:and|or|to|through|и|или|по|до))\s*$",
            re.IGNORECASE,
        ),
        table_token_re=re.compile(rf"(?:{table_tokens})\s*[0-9]+", re.IGNORECASE),
        figure_labels=frozenset(term.lower() for term in figure_terms),
        table_labels=frozenset(term.lower() for term in table_terms),
    )


@dataclass(frozen=True)
class CaptionFragment:
    """片段只引用原始字符串区间；不复制 donor 的原始 rich 值。"""

    donor_index: int
    group_pointer: str
    spans: tuple[tuple[str, int, int], ...]
    text: str


@dataclass
class _CaptionGroup:
    donor_index: int
    pointer: str
    runs: list[tuple[str, str, dict[str, Any] | None]]


@dataclass
class ReconciledCaption:
    captions: list[str] = field(default_factory=list)
    evidence: dict[str, Any] | None = None
    # 题注重绑后的目标顺序，仍保留 donor 块与重绑前的源序号。
    source_items: tuple[tuple[int, int, str], ...] = ()


def _source_type(block: dict[str, Any]) -> str:
    return str(block.get("type") or block.get("block_type") or "").strip().lower()


def _family(block: dict[str, Any]) -> str | None:
    if block.get("_mineru_table_figure") is True:
        # 已绑定同块图题，禁止相邻对象再消费其中的原始注释。
        return None
    effective_type = classify_mineru_block(block, _source_type(block))
    return "figure" if effective_type == "image" else "table" if effective_type == "table" else None


def _pointer(parent: str, key: str | int) -> str:
    return f"{parent}/{str(key).replace('~', '~0').replace('/', '~1')}"


def _annotation_fields(block: dict[str, Any], keys: list[str], root: str) -> list[tuple[str, Any]]:
    """保留字段优先级，跳过内部证据及已选字段内的嵌套字段。"""

    fields: list[tuple[str, Any]] = []
    for key in keys:
        def visit(value: Any, path: str) -> None:
            if isinstance(value, dict):
                for child_key, child in value.items():
                    if child_key.startswith("_") or child_key in {"metadata", "caption_reconciliation"}:
                        continue
                    child_path = _pointer(path, child_key)
                    if child_key == key:
                        fields.append((child_path, child))
                    elif child_key not in keys:
                        visit(child, child_path)
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    visit(child, _pointer(path, index))
        visit(block, root)
    return fields


def _groups(value: Any, pointer: str, donor_index: int) -> list[_CaptionGroup]:
    if isinstance(value, str):
        return [_CaptionGroup(donor_index, pointer, [(pointer, value, None)])]
    if isinstance(value, list):
        if value and all(isinstance(node, dict) and isinstance(node.get("type"), str)
                         and isinstance(node.get("content"), str) for node in value):
            return [_CaptionGroup(donor_index, pointer, [
                (_pointer(_pointer(pointer, index), "content"), node["content"], node)
                for index, node in enumerate(value)
            ])]
        return [group for index, child in enumerate(value)
                for group in _groups(child, _pointer(pointer, index), donor_index)]
    if isinstance(value, dict):
        if isinstance(value.get("content"), str) and isinstance(value.get("type"), str):
            return [_CaptionGroup(donor_index, pointer, [(_pointer(pointer, "content"), value["content"], value)])]
        return [group for key, child in value.items() if key not in {"type", "path", "img_path", "image_path"}
                for group in _groups(child, _pointer(pointer, key), donor_index)]
    return []


def extract_footnotes(block: dict[str, Any], source_type: str) -> list[str]:
    """在一个源组内按连续性合并脚注 runs，保留不同源组的出现次数。"""

    keys = ["footnote", "footnotes"]
    if source_type in {"table", "chart", "image", "figure"}:
        keys.insert(0, f"{source_type}_footnote")
    notes = []
    for pointer, value in _annotation_fields(block, keys, ""):
        for group in _groups(value, pointer, 0):
            fragments = [
                fragment
                for _, text, node in group.runs
                for fragment in coerce_text_list(text if node is None else node)
            ]
            notes.extend(merge_footnote_fragments(fragments))
    return [normalized for note in notes if (normalized := clean_text(note))]


def _render_spans(group: _CaptionGroup, spans: tuple[tuple[str, int, int], ...]) -> str:
    runs = {pointer: (text, node) for pointer, text, node in group.runs}
    rendered = ""
    for pointer, start, end in spans:
        text, node = runs[pointer]
        value = text[start:end] if node is None else {**node, "content": text[start:end]}
        for fragment in coerce_text_list(value):
            rendered = append_footnote_fragment(rendered, fragment)
    return clean_text(rendered)


def _fragment(group: _CaptionGroup, start: int, end: int) -> CaptionFragment:
    offset = 0
    spans: list[tuple[str, int, int]] = []
    for pointer, text, _node in group.runs:
        left, right = max(start - offset, 0), min(end - offset, len(text))
        if right > left:
            spans.append((pointer, left, right))
        offset += len(text)
    selected = tuple(spans)
    return CaptionFragment(group.donor_index, group.pointer, selected, _render_spans(group, selected))


def _number(text: str, patterns: _CaptionPatternSet = _LEGACY_PATTERNS) -> tuple[str, int] | None:
    match = patterns.numbered_re.match(text)
    if match is None or len(match["number"]) > 18:
        return None
    # 范围及共享标签续号不是单一整数标题，不能只取首号自动绑定。
    if patterns.continuation_re.match(text[match.end():]):
        return None
    return match["label"].lower(), int(match["number"])


def _offset_in_text_run(group: _CaptionGroup, target_offset: int) -> bool:
    offset = 0
    for _pointer, text, node in group.runs:
        if offset <= target_offset < offset + len(text):
            return node is None or node.get("type") == "text"
        offset += len(text)
    return False


def _label_matches_family(label: str, family: str, patterns: _CaptionPatternSet = _LEGACY_PATTERNS) -> bool:
    return (label in patterns.table_labels) if family == "table" else (label in patterns.figure_labels)


def _split_group_inline(
    group: _CaptionGroup,
    family: str,
    patterns: _CaptionPatternSet = _LEGACY_PATTERNS,
) -> list[CaptionFragment]:
    """在单栏灵活模式下拆分 MinerU 无换行连写的同族题注（如“图 6 ...图 8 ...”或“Рисунок 1 ...Рисунок 2 ...”），仍排除范围/对比句。"""
    base = _split_group(group, family, patterns=patterns)
    if len(base) > 1 or not family:
        return base
    raw = "".join(text for _pointer, text, _node in group.runs)
    lead = _number(raw, patterns)
    if lead is None or not _label_matches_family(lead[0], family, patterns):
        return base
    boundaries = [0]
    for match in patterns.token_re.finditer(raw):
        pos = match.start()
        if pos <= boundaries[-1]:
            continue
        if not _offset_in_text_run(group, pos):
            continue
        prefix = raw[boundaries[-1]:pos].strip()
        if not prefix or patterns.inline_join_suffix_re.search(prefix):
            continue
        parsed = _number(raw[pos:], patterns)
        if parsed is None or not _label_matches_family(parsed[0], family, patterns):
            continue
        boundaries.append(pos)
    if len(boundaries) <= 1:
        return base
    boundaries.append(len(raw))
    return [_fragment(group, start, end) for start, end in zip(boundaries, boundaries[1:]) if start < end]


def _order_indices_row_first(indices: list[int], blocks: list[dict[str, Any]]) -> list[int]:
    """按源 PDF 几何行优先（先自上而下分行，同行自左向右）排定目标块，纠正 MinerU 按栏序输出 2×N 曲线图。"""
    boxes = [parse_valid_bbox(blocks[idx].get("bbox")) for idx in indices]
    if any(box is None for box in boxes):
        return list(indices)
    items = sorted(zip(indices, boxes, strict=True), key=lambda pair: (pair[1][1], pair[1][0]))
    rows: list[list[tuple[int, tuple[float, float, float, float]]]] = []
    for item in items:
        _, box = item
        box_h = max(box[3] - box[1], 1e-6)
        placed = False
        for row in rows:
            ref = row[0][1]
            ref_h = max(ref[3] - ref[1], 1e-6)
            overlap = min(box[3], ref[3]) - max(box[1], ref[1])
            if overlap >= 0.55 * min(box_h, ref_h) and all(
                box[2] <= other[1][0] + 2 or other[1][2] <= box[0] + 2 for other in row
            ):
                row.append(item)
                placed = True
                break
        if not placed:
            rows.append([item])
    rows.sort(key=lambda row: min(box[1] for _, box in row))
    ordered: list[int] = []
    for row in rows:
        row.sort(key=lambda pair: pair[1][0])
        ordered.extend(idx for idx, _ in row)
    return ordered


def _split_group(
    group: _CaptionGroup,
    family: str,
    *,
    patterns: _CaptionPatternSet = _LEGACY_PATTERNS,
) -> list[CaptionFragment]:
    """只有原串换行后的完整编号或独立条件行才是边界，节点边界无此含义。"""

    raw = "".join(text for _pointer, text, _node in group.runs)
    lines = list(re.finditer(r"[^\r\n]+(?:\r\n|\r|\n|$)", raw))
    first_line = lines[0].group() if lines else ""
    if not _number(first_line, patterns) and not (family == "table" and is_table_context_annotation(first_line)):
        return [_fragment(group, 0, len(raw))]
    if family == "table" and not any(_number(line.group(), patterns) for line in lines):
        return [_fragment(group, 0, len(raw))]
    boundaries = [0]
    for line in lines[1:]:
        if _offset_in_text_run(group, line.start()) and (
            _number(line.group(), patterns) or (family == "table" and is_table_context_annotation(line.group()))
        ):
            boundaries.append(line.start())
    boundaries.append(len(raw))
    return [_fragment(group, start, end) for start, end in zip(boundaries, boundaries[1:]) if start < end]


def _validate_repair(groups: list[_CaptionGroup], assignments: list[list[CaptionFragment]],
                     visible_captions: list[list[str]]) -> None:
    """仅拟修复结果执行守恒门禁；原始重复或普通歧义不属于确定性损坏。"""

    expected = {(group.donor_index, group.pointer): group for group in groups}
    consumed: dict[tuple[int, str], list[CaptionFragment]] = {}
    damaged = visible_captions != [[fragment.text for fragment in fragments] for fragments in assignments]
    for fragments in assignments:
        for fragment in fragments:
            key = (fragment.donor_index, fragment.group_pointer)
            group = expected.get(key)
            if group is None:
                damaged = True
                continue
            consumed.setdefault(key, []).append(fragment)
            try:
                if fragment.text != _render_spans(group, fragment.spans) or not fragment.text:
                    damaged = True
            except (KeyError, TypeError, ValueError):
                damaged = True
    for key, group in expected.items():
        actual: dict[str, list[tuple[int, int]]] = {}
        for fragment in consumed.get(key, []):
            for pointer, start, end in fragment.spans:
                actual.setdefault(pointer, []).append((start, end))
        for pointer, text, _node in group.runs:
            cursor = 0
            for start, end in sorted(actual.pop(pointer, [])):
                if start != cursor or end <= start or end > len(text):
                    damaged = True
                cursor = end
            if cursor != len(text):
                damaged = True
        if actual:
            damaged = True
    if damaged:
        raise DocumentIntegrityError("CaptionReconciler", {
            "blocking_quality_flags": ["caption_reconciliation_integrity:fragment_conservation"],
            "source_locators": sorted({group.pointer for group in groups}),
        })


def _uncertain(result: ReconciledCaption, reasons: list[str]) -> None:
    if result.evidence is not None:
        result.evidence["status"] = "uncertain"
        result.evidence["reasons"] = list(dict.fromkeys([*result.evidence["reasons"], *reasons]))


def _consecutive(left: dict[str, Any], right: dict[str, Any]) -> bool:
    left_source, right_source = left.get("_mineru_source", {}), right.get("_mineru_source", {})
    left_index, right_index = left_source.get("source_index"), right_source.get("source_index")
    return (type(left_index) is int and type(right_index) is int and right_index == left_index + 1
            and isinstance(left_source.get("json_pointer"), str) and isinstance(right_source.get("json_pointer"), str))


def _binding(
    fragment: CaptionFragment,
    target: int,
    blocks: list[dict[str, Any]],
    rule_id: str,
    *,
    patterns: _CaptionPatternSet = _LEGACY_PATTERNS,
) -> dict[str, Any]:
    parsed = _number(fragment.text, patterns)
    reason = (
        "strict_numbered_sequence" if rule_id == "strict_numbered_group/v1"
        else "cross_family_figure_caption" if rule_id == "cross_family_figure_caption/v1"
        else "explicit_annotation_boundary"
    )
    return {
        "source_locator": deepcopy(blocks[fragment.donor_index]["_mineru_source"]),
        "donor_index": fragment.donor_index, "target_index": target,
        "group_pointer": fragment.group_pointer,
        "source_spans": [{"json_pointer": pointer, "start": start, "end": end} for pointer, start, end in fragment.spans],
        "label": parsed[0] if parsed else None, "number": parsed[1] if parsed else None,
        "rule_id": rule_id,
        "reason": reason,
        "evidence_only": False,
    }


def _reconcile_group(
    indices: list[int],
    blocks: list[dict[str, Any]],
    groups_by_block: list[list[_CaptionGroup]],
    results: list[ReconciledCaption],
    *,
    allow_inline_caption_split: bool = False,
    patterns: _CaptionPatternSet = _LEGACY_PATTERNS,
) -> None:
    family = _family(blocks[indices[0]])
    source_groups = [group for index in indices for group in groups_by_block[index]]
    splitter = (
        (lambda g: _split_group_inline(g, family or "", patterns=patterns))
        if allow_inline_caption_split
        else (lambda g: _split_group(g, family or ""))
    )
    pieces = [fragment for group in source_groups for fragment in splitter(group) if fragment.text]
    if not pieces:
        return
    reasons: list[str] = []
    for piece in pieces:
        if len(patterns.token_re.findall(piece.text)) > 1:
            reasons.append("split_boundary_uncertain")
        elif patterns.lead_re.match(piece.text) and not _number(piece.text, patterns):
            reasons.append("unsupported_number")
        if family == "table" and is_mixed_table_context_annotation(piece.text):
            reasons.append("mixed_context_boundary_uncertain")
    # 真表题与条件已有可靠结构时可独立分类；条件仍属于原表，不能参与跨表分配。
    contexts = family == "table" and any(is_table_context_annotation(piece.text) for piece in pieces)
    if contexts:
        numbered = [number for piece in pieces if (number := _number(piece.text, patterns)) is not None]
        labels = {label for label, _number_value in numbered}
        if len(labels) > 1 or labels - patterns.table_labels:
            reasons.append("mixed_labels")
        if len(set(numbered)) != len(numbered):
            # renderer 会去重相同表题，不能把此类原串拆成会丢失可见次数的候选。
            reasons.append("duplicate_number")
        for index in indices:
            local_groups = groups_by_block[index]
            local_split = (
                (lambda g: _split_group(g, "table", patterns=patterns))
                if patterns is not _LEGACY_PATTERNS
                else (lambda g: _split_group(g, "table"))
            )
            local_pieces = [piece for group in local_groups for piece in local_split(group) if piece.text]
            if any(len(local_split(group)) > 1 for group in local_groups) and not reasons:
                captions = [piece.text for piece in local_pieces]
                _validate_repair(local_groups, [local_pieces], [captions])
                results[index].captions = captions
                results[index].source_items = tuple(
                    (piece.donor_index, source_index, piece.text) for source_index, piece in enumerate(local_pieces)
                )
                results[index].evidence["status"] = "rebound"
                results[index].evidence["bindings"] = [
                    _binding(piece, index, blocks, "explicit_annotation_boundary/v1", patterns=patterns)
                    for piece in local_pieces
                ]
        if len(indices) > 1 and any(not results[index].captions for index in indices):
            reasons.append("competing_subjects")
        for index in indices:
            if reasons:
                _uncertain(results[index], reasons)
        return
    if not reasons and not any(patterns.lead_re.match(piece.text) or patterns.token_re.search(piece.text) for piece in pieces):
        return
    already_one_to_one = all(len(results[index].captions) == 1 for index in indices) and len(pieces) == len(indices)
    if len(pieces) != len(indices):
        reasons.append("count_mismatch")
    parsed = [_number(piece.text, patterns) for piece in pieces]
    if any(item is None for item in parsed):
        # 普通非编号图注本身合法；仅在存在编号修复线索时记录组歧义。
        if not reasons and not any(patterns.token_re.search(piece.text) for piece in pieces):
            return
        reasons.append("unclassified_annotation")
    else:
        labels = {item[0] for item in parsed}
        numbers = [item[1] for item in parsed]
        if len(labels) != 1 or any(not _label_matches_family(label, family or "", patterns) for label in labels):
            reasons.append("mixed_labels")
        if len(set(numbers)) != len(numbers):
            reasons.append("duplicate_number")
        elif sorted(numbers) != list(range(min(numbers), min(numbers) + len(numbers))):
            reasons.append("non_contiguous_numbers")
    # 完整的一对象一题注保持原关联，编号逆序也不能触发重排。
    if already_one_to_one:
        for index in indices:
            if reasons:
                _uncertain(results[index], reasons)
        return
    if reasons or len(indices) < 2 or parse_page_index(blocks[indices[0]]) is None:
        if parse_page_index(blocks[indices[0]]) is None:
            reasons.append("missing_page")
        for index in indices:
            _uncertain(results[index], reasons)
        return
    source_indices: dict[CaptionFragment, int] = {}
    source_counts: Counter[int] = Counter()
    for piece in pieces:
        source_indices[piece] = source_counts[piece.donor_index]
        source_counts[piece.donor_index] += 1
    ordered = sorted(pieces, key=lambda piece: _number(piece.text, patterns)[1])
    target_indices = (
        _order_indices_row_first(indices, blocks)
        if allow_inline_caption_split and family == "figure"
        else list(indices)
    )
    assignments = [[piece] for piece in ordered]
    captions_by_target = [[piece.text for piece in fragments] for fragments in assignments]
    _validate_repair(source_groups, assignments, captions_by_target)
    group_id = f"{RULE_VERSION}:{blocks[indices[0]]['_mineru_source']['json_pointer']}"
    for index, fragments, captions in zip(target_indices, assignments, captions_by_target, strict=True):
        results[index].captions = captions
        results[index].source_items = tuple(
            (piece.donor_index, source_indices[piece], piece.text) for piece in fragments
        )
        evidence = results[index].evidence
        evidence.update(
            status="rebound", group_id=group_id, reasons=[],
            bindings=[
                _binding(piece, index, blocks, "strict_numbered_group/v1", patterns=patterns)
                for piece in fragments
            ],
        )
    results[indices[0]].evidence["members"] = target_indices


def _reconcile_cross_family_table_figure_captions(
    blocks: list[dict[str, Any]],
    groups_by_block: list[list[_CaptionGroup]],
    results: list[ReconciledCaption],
    *,
    patterns: _CaptionPatternSet = _LEGACY_PATTERNS,
) -> None:
    """将误挂在下方 table_caption 首部的图注（支持中/英/俄）守恒回绑到同页上方唯一无图注图片。"""
    for t_idx, block in enumerate(blocks):
        if _family(block) != "table" or not groups_by_block[t_idx]:
            continue
        page = parse_page_index(block)
        if page is None:
            continue
        if results[t_idx].evidence and results[t_idx].evidence.get("status") == "rebound":
            continue
        first_group = groups_by_block[t_idx][0]
        raw = "".join(text for _pointer, text, _node in first_group.runs)
        lead = _number(raw, patterns)
        if lead is None or lead[0] not in patterns.figure_labels:
            continue
        tbl_match = next(
            (
                match for match in patterns.table_token_re.finditer(raw)
                if match.start() > 0 and _offset_in_text_run(first_group, match.start())
                and _number(raw[match.start():], patterns) is not None
            ),
            None,
        )
        if tbl_match is not None:
            prefix_raw = raw[:tbl_match.start()]
            if len(patterns.token_re.findall(prefix_raw)) != 1:
                continue
            fig_frag = _fragment(first_group, 0, tbl_match.start())
            rem_first = _fragment(first_group, tbl_match.start(), len(raw))
            tail_frags = [
                _fragment(grp, 0, sum(len(run[1]) for run in grp.runs))
                for grp in groups_by_block[t_idx][1:]
            ]
            tbl_frags = [frag for frag in (rem_first, *tail_frags) if frag.text]
        elif len(groups_by_block[t_idx]) == 1 and len(patterns.token_re.findall(raw)) == 1:
            fig_frag = _fragment(first_group, 0, len(raw))
            tbl_frags = []
        else:
            continue
        if not fig_frag.text:
            continue
        candidates = [
            idx for idx in range(t_idx)
            if _family(blocks[idx]) == "figure" and parse_page_index(blocks[idx]) == page and not results[idx].captions
        ]
        if len(candidates) != 1:
            continue
        target = candidates[0]
        target_captions = [fig_frag.text]
        table_captions = [frag.text for frag in tbl_frags]
        _validate_repair(groups_by_block[t_idx], [[fig_frag], tbl_frags], [target_captions, table_captions])
        results[target].captions = target_captions
        results[target].source_items = ((t_idx, 0, fig_frag.text),)
        if results[target].evidence is not None:
            results[target].evidence.update(
                status="rebound",
                reasons=[],
                bindings=[_binding(fig_frag, target, blocks, "cross_family_figure_caption/v1", patterns=patterns)],
            )
        results[t_idx].captions = table_captions
        results[t_idx].source_items = tuple(
            (t_idx, pos + 1, frag.text) for pos, frag in enumerate(tbl_frags)
        )
        if results[t_idx].evidence is not None:
            results[t_idx].evidence.update(
                status="rebound",
                reasons=[],
                bindings=[
                    _binding(frag, t_idx, blocks, "cross_family_figure_caption/v1", patterns=patterns)
                    for frag in tbl_frags
                ],
            )


def _paragraph_evidence(
    blocks: list[dict[str, Any]],
    results: list[ReconciledCaption],
    *,
    patterns: _CaptionPatternSet = _LEGACY_PATTERNS,
) -> None:
    for index, block in enumerate(blocks):
        if _source_type(block) not in {"paragraph", "text", "para"} or _family(block) is not None:
            continue
        text = clean_text(mineru_raw_text_preserving_lines(block))
        tokens = list(patterns.token_re.finditer(text))
        if not tokens:
            continue
        parsed = _number(text, patterns) or _number(tokens[0].group(), patterns)
        if parsed is None:
            continue
        family = "table" if parsed[0] in patterns.table_labels else "figure"
        adjacent = [target for target in (index - 1, index + 1) if 0 <= target < len(blocks)
                    and _family(blocks[target]) == family]
        if not adjacent or all(results[target].captions for target in adjacent):
            continue
        reasons: list[str] = []
        if _number(text, patterns) is None:
            reasons.append("not_caption_title")
        if len(tokens) != 1:
            reasons.append("split_boundary_uncertain")
        if len(adjacent) != 1 or any(results[target].captions for target in adjacent):
            reasons.append("competing_subjects")
        for target in adjacent:
            page = parse_page_index(block)
            if page is None or page != parse_page_index(blocks[target]):
                reasons.append("cross_page")
            left, right = sorted((target, index))
            if not _consecutive(blocks[left], blocks[right]):
                reasons.append("non_contiguous_source")
            caption_box, target_box = parse_valid_bbox(block.get("bbox")), parse_valid_bbox(blocks[target].get("bbox"))
            if caption_box is None or target_box is None:
                reasons.append("missing_layout")
            elif (min(caption_box[2], target_box[2]) <= max(caption_box[0], target_box[0])
                  or (family == "figure" and caption_box[1] < target_box[3])
                  or (family == "table" and caption_box[3] > target_box[1])
                  or (family == "figure" and target > index) or (family == "table" and target < index)):
                reasons.append("layout_mismatch")
        for target in adjacent:
            evidence = results[target].evidence
            receipt = {"source_locator": deepcopy(block["_mineru_source"]), "donor_index": index,
                       "target_index": target, "label": parsed[0], "number": parsed[1],
                       "rule_id": "adjacent_paragraph/v1", "evidence_only": True}
            if reasons:
                receipt["reasons"] = list(dict.fromkeys(reasons))
                evidence.setdefault("candidates", []).append(receipt)
                _uncertain(results[target], reasons)
            else:
                receipt["reason"] = "unique_adjacent_layout"
                evidence["bindings"].append(receipt)
                evidence["status"] = "evidence_only"


def reconcile_captions(
    raw_blocks: list[dict[str, Any]],
    *,
    allow_inline_caption_split: bool = False,
) -> list[ReconciledCaption]:
    """从已验证源块重建结果；不修改输入，也不追加前次运行的证据。"""

    results: list[ReconciledCaption] = []
    groups_by_block: list[list[_CaptionGroup]] = []
    for index, block in enumerate(raw_blocks):
        family = _family(block)
        groups: list[_CaptionGroup] = []
        result = ReconciledCaption()
        source = block.get("_mineru_source", {})
        if block.get("_mineru_table_figure") is True:
            pointer = f"{source['json_pointer']}/content/table_caption"
            value = block["content"]["table_caption"]
            _sections, figure = split_table_figure_caption(value)
            result.captions = [figure]
            result.source_items = ((index, 0, figure),)
            result.evidence = {
                "rule_version": RULE_VERSION, "status": "unchanged", "bindings": [], "reasons": [],
                "originals": [{"json_pointer": pointer, "value": deepcopy(value), "groups": [pointer]}],
            }
            results.append(result)
            groups_by_block.append([])
            continue
        keys = ([f"{_source_type(block)}_caption", "caption", "captions"]
                if _source_type(block) in {"table", "image", "chart", "figure"} else ["caption", "captions"])
        originals: list[dict[str, Any]] = []
        logical_captions: list[str] = []
        for pointer, value in _annotation_fields(block, keys, source.get("json_pointer", "")):
            field_groups = _groups(value, pointer, index)
            if field_groups:
                originals.append({"json_pointer": pointer, "value": deepcopy(value),
                                  "groups": [group.pointer for group in field_groups]})
            for group in field_groups:
                piece = _fragment(group, 0, sum(len(run[1]) for run in group.runs))
                if piece.text:
                    groups.append(group)
                    logical_captions.append(piece.text)
        result.source_items = tuple((index, position, text) for position, text in enumerate(logical_captions))
        result.captions = logical_captions
        if family:
            result.evidence = {"rule_version": RULE_VERSION, "status": "unchanged", "originals": originals,
                               "bindings": [], "reasons": []}
        results.append(result)
        groups_by_block.append(groups)
    patterns = _multilang_patterns() if allow_inline_caption_split else _LEGACY_PATTERNS
    index = 0
    while index < len(raw_blocks):
        family = _family(raw_blocks[index])
        if family is None:
            index += 1
            continue
        end = index + 1
        while (end < len(raw_blocks) and _family(raw_blocks[end]) == family
               and parse_page_index(raw_blocks[index]) == parse_page_index(raw_blocks[end])
               and _consecutive(raw_blocks[end - 1], raw_blocks[end])):
            end += 1
        _reconcile_group(
            list(range(index, end)), raw_blocks, groups_by_block, results,
            allow_inline_caption_split=allow_inline_caption_split,
            patterns=patterns,
        )
        if end < len(raw_blocks) and _family(raw_blocks[end]) == family:
            combined = [*range(index, end), end]
            split_for_count = (
                (lambda g: _split_group(g, family, patterns=patterns))
                if patterns is not _LEGACY_PATTERNS
                else (lambda g: _split_group(g, family))
            )
            counts = [
                sum(len(split_for_count(group)) for group in groups_by_block[item])
                for item in combined
            ]
            if 0 in counts and any(count > 1 for count in counts):
                reason = "cross_page" if parse_page_index(raw_blocks[end - 1]) != parse_page_index(raw_blocks[end]) else "non_contiguous_source"
                for item in combined:
                    _uncertain(results[item], [reason])
        index = end
    if allow_inline_caption_split:
        _reconcile_cross_family_table_figure_captions(raw_blocks, groups_by_block, results, patterns=patterns)
    _paragraph_evidence(raw_blocks, results, patterns=patterns)
    return results
