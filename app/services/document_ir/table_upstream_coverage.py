"""核对同一 MinerU 包的表格预处理、清空及行覆盖证据。"""
from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from itertools import takewhile
from typing import TYPE_CHECKING, Any, NamedTuple

from app.conversion.docx_rules.mineru_content import collect_text_from_fields
from app.services.document_ir.artifact_validator import parse_valid_bbox
from app.services.document_ir.layout_signals import NORMALIZED_BBOX_SPACE, _parse_page_size
from app.services.document_ir.logical_table_group import (
    COMPOUND_CONTINUED, COMPOSITE_SUFFIX, TABLE_LABEL, is_compound_table_continuation, source_table_body_order,
)
from app.services.document_ir.models import DocumentIR, TableFragment, UpstreamTableCoverage
from app.services.tables.html_normalizer import TableBuildError, normalize_table_fragment
from app.services.tables.models import CellRun, TableSourceFragment, canonical_sha256

if TYPE_CHECKING:
    from app.services.document_ir.artifact_validator import MinerUValidationReport


_SINGLE_TABLE_CAPTION = re.compile(r"^\s*(?:table|表)\s*([0-9]+)(?=$|[\s.．:：(（])(.*)$", re.IGNORECASE)
_TEX_SUBSCRIPT = r"[A-Za-z][A-Za-z0-9]*_\{[A-Za-z0-9]+\}"


class _Rows(NamedTuple):
    keys: tuple[str, ...]
    columns: int
    header_rows: int


def _sha(html: str) -> str:
    return hashlib.sha256(html.encode("utf-8")).hexdigest()


def _source_sha(fragment: TableFragment) -> str:
    return canonical_sha256([fragment.source_span.model_dump(mode="json"), fragment.raw_fragment])


def _standalone_subscript(runs: tuple[CellRun, ...]) -> str | None:
    """只接受独立 LaTeX 下标 Token 的定界符差异，逐字保留符号和下标。"""
    if any(run.type not in {"text", "formula"} or run.bold or run.italic for run in runs):
        return None
    meaningful = [run for run in runs if run.source.strip()]
    if len(meaningful) != 1:
        return None
    run = meaningful[0]
    pattern = r"\$(" + _TEX_SUBSCRIPT + r")\$" if run.type == "formula" else "(" + _TEX_SUBSCRIPT + ")"
    match = re.fullmatch(pattern, run.source.strip())
    return match.group(1) if match else None


def _rows(fragment: TableFragment, html: str) -> _Rows | None:
    try:
        parsed = normalize_table_fragment(TableSourceFragment(
            fragment_id=fragment.fragment_id, source_span=fragment.source_span, html_state="present",
            raw_html=html, raw_html_sha256=_sha(html),
        ))
    except (TableBuildError, UnicodeEncodeError):
        return None
    if not parsed.rows or any(issue.code != "table_html_canonicalized" for issue in parsed.diagnostics):
        return None
    widths = {sum(cell.colspan for cell in row.cells) for row in parsed.rows}
    # 行覆盖只处理可逐行比较的网格。跨行合并需要证明边界占位，暂按未证明处理。
    if len(widths) != 1 or 0 in widths or any(cell.rowspan != 1 for row in parsed.rows for cell in row.cells):
        return None
    keys = []
    for row in parsed.rows:
        cells = []
        for cell in row.cells:
            token = _standalone_subscript(cell.runs)
            runs = [["latex_subscript", token]] if token else [
                [run.type, run.source, run.bold, run.italic] for run in cell.runs
            ]
            cells.append([cell.colspan, cell.is_header, runs])
        keys.append(canonical_sha256(cells))
    headers = sum(1 for _ in takewhile(lambda row: all(cell.is_header for cell in row.cells), parsed.rows))
    return _Rows(tuple(keys), next(iter(widths)), headers)


class _V2Rows(NamedTuple):
    keys: tuple[str, ...]
    texts: tuple[tuple[str, ...], ...]


_INLINE_MATH_DELIM = re.compile(r"\$([^$]+)\$")


def _v2_normalize_cell_text(runs: tuple[CellRun, ...]) -> str:
    """仅抹平 layout.json 与 content_list_v2.json 间的内联 $...$ 定界符和空白差异，不丢弃任何字符或数字。"""
    raw = "".join(run.source for run in runs)
    unwrapped = _INLINE_MATH_DELIM.sub(r"\1", raw)
    return re.sub(r"\s+", "", unwrapped)


def _v2_rows(fragment: TableFragment, html: str) -> _V2Rows | None:
    """支持 rowspan 合并行的逐行指纹，用于 v2 多页预合并续表证明。"""
    try:
        parsed = normalize_table_fragment(TableSourceFragment(
            fragment_id=fragment.fragment_id, source_span=fragment.source_span, html_state="present",
            raw_html=html, raw_html_sha256=_sha(html),
        ))
    except (TableBuildError, UnicodeEncodeError):
        return None
    if not parsed.rows or any(issue.code != "table_html_canonicalized" for issue in parsed.diagnostics):
        return None
    keys: list[str] = []
    texts: list[tuple[str, ...]] = []
    for row in parsed.rows:
        row_texts = tuple(_v2_normalize_cell_text(cell.runs) for cell in row.cells)
        row_sig = [[cell.colspan, text] for cell, text in zip(row.cells, row_texts, strict=True)]
        keys.append(canonical_sha256(row_sig))
        texts.append(row_texts)
    return _V2Rows(tuple(keys), tuple(texts))


def _v2_captions_conflict(primary_caption: str | None, continuation_caption: str | None) -> bool:
    """双侧均存在明确表编号且编号不一致时，禁止归为同一预合并表。"""
    if not primary_caption or not continuation_caption:
        return False
    if _explicit_continuation(primary_caption, continuation_caption):
        return False
    left = _SINGLE_TABLE_CAPTION.fullmatch(primary_caption)
    right = _SINGLE_TABLE_CAPTION.fullmatch(continuation_caption)
    if left is not None and right is not None:
        return left[1] != right[1]
    left_nums = TABLE_LABEL.findall(primary_caption)
    right_nums = TABLE_LABEL.findall(continuation_caption)
    if len(left_nums) == 1 and len(right_nums) == 1:
        return left_nums[0] != right_nums[0]
    return False


def _is_boundary_row_concat(prev_texts: tuple[str, ...], next_texts: tuple[str, ...],
                            merged_texts: tuple[str, ...]) -> bool:
    """核验 MinerU 跨页边界行拼接：前后两行非空文本全部无损落入合并行（字符计数完全一致）。"""
    prev_joined = "".join(prev_texts)
    next_joined = "".join(next_texts)
    merged_joined = "".join(merged_texts)
    if not prev_joined or not next_joined:
        return False
    if Counter(merged_joined) != Counter(prev_joined + next_joined):
        return False
    return (all(token in merged_joined for token in prev_texts if token)
            and all(token in merged_joined for token in next_texts if token))


def _verified_header_count(primary: TableFragment, rows: _Rows, content_list_sha256: str) -> int:
    review = primary.header_review
    if rows.header_rows or review is None:
        return rows.header_rows
    review.verify_fragment(primary, content_list_sha256)
    return review.header_row_count


def _child(block: dict[str, Any], kind: str) -> dict[str, Any] | None:
    children = block.get("blocks")
    if not isinstance(children, list):
        return None
    matches = [child for child in children if isinstance(child, dict) and child.get("type") == kind]
    return matches[0] if len(matches) == 1 else None


def _spans(block: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    lines = block.get("lines") if block is not None else None
    if not isinstance(lines, list):
        return None
    result = []
    for line in lines:
        spans = line.get("spans") if isinstance(line, dict) else None
        if not isinstance(spans, list) or any(not isinstance(span, dict) for span in spans):
            return None
        result.extend(spans)
    return result


def _layout_html(block: dict[str, Any]) -> str | None:
    spans = _spans(_child(block, "table_body"))
    if spans and len(spans) == 1 and spans[0].get("type") == "table":
        html = spans[0].get("html")
        return html if isinstance(html, str) and html.strip() else None
    return None


def _layout_text(block: dict[str, Any] | None) -> str | None:
    spans = _spans(block)
    if spans and all(span.get("type") == "text" and isinstance(span.get("content"), str) for span in spans):
        return " ".join(" ".join(span["content"] for span in spans).split())
    return None


def _layout_footnotes(block: dict[str, Any]) -> list[str] | None:
    notes = []
    for child in block["blocks"]:
        if isinstance(child, dict) and child.get("type") == "table_footnote":
            text = _layout_text(child)
            if not text:
                return None
            notes.append(text)
    return notes


def _explicit_continuation(primary: str, covered: str) -> bool:
    if is_compound_table_continuation(primary, covered):
        return True
    left, right = _SINGLE_TABLE_CAPTION.fullmatch(primary), _SINGLE_TABLE_CAPTION.fullmatch(covered)
    if (left is None or right is None or left[1] != right[1]
            or any(len(TABLE_LABEL.findall(text)) != 1 for text in (primary, covered))
            or any(COMPOSITE_SUFFIX.match(match[2].lstrip()) for match in (left, right))):
        return False
    marker = COMPOUND_CONTINUED.search(right[2])
    return (marker is not None and COMPOUND_CONTINUED.search(left[2]) is None
            and right[2][:marker.start()].strip(" .．:：") == left[2].strip(" .．:："))


def _match_table(page: dict[str, Any], size: tuple[float, float], fragment: TableFragment, stage: str
                 ) -> tuple[dict[str, Any], tuple, str] | None:
    blocks = page.get(stage)
    if not isinstance(blocks, list):
        return None
    matches = []
    for ordinal, block in enumerate(blocks):
        if (not isinstance(block, dict) or block.get("type") != "table"
                or (bbox := parse_valid_bbox(block.get("bbox"))) is None):
            continue
        projected = tuple(value * 1000 / size[index % 2] for index, value in enumerate(bbox))
        if all(math.isfinite(value) and 0 <= value <= 1000 for value in projected):
            if tuple(int(value) for value in projected) == fragment.source_span.bbox:
                matches.append((block, (block.get("index"), bbox), f"/pdf_info/{page['page_idx']}/{stage}/{ordinal}"))
    if len(matches) != 1:
        return None
    match = matches[0]
    index, bbox = match[1]
    body = _child(match[0], "table_body")
    if (type(index) is not int or body is None or type(body.get("index")) is not int
            or body["index"] != index or parse_valid_bbox(body.get("bbox")) != bbox):
        return None
    return match


def _is_empty_table_candidate(fragment: TableFragment) -> bool:
    return (fragment.block_id is None and fragment.html_state == "empty"
            and fragment.normalization_reason == "strict_empty_table_placeholder")


def count_upstream_coverage_candidates(fragments: list[TableFragment]) -> Counter[tuple[str, int | None]]:
    """同一主片和次页有多个空片时，保留占位供后续校核。"""
    return Counter((fragment.render_owner_block_id, fragment.source_span.page_index)
                   for fragment in fragments if _is_empty_table_candidate(fragment))


def _eligible_pair(primary: TableFragment, covered: TableFragment) -> bool:
    lp, rp = primary.source_span.page_index, covered.source_span.page_index
    return (primary.block_id is not None and primary.block_id == covered.render_owner_block_id
            and primary.html_state == "present" and _is_empty_table_candidate(covered)
            and lp is not None and rp == lp + 1)


def _prove_pair(primary: TableFragment, covered: TableFragment, *, layout_pages: dict[int, dict[str, Any]],
                page_frames: dict[int, tuple[float, float]], report: MinerUValidationReport,
                layout_sha256: str) -> UpstreamTableCoverage | None:
    matches = []
    for fragment in (primary, covered):
        page_index = fragment.source_span.page_index
        page, frame = layout_pages.get(page_index), page_frames.get(page_index)
        if page is None or frame is None or _parse_page_size(page.get("page_size")) != frame:
            return None
        before = _match_table(page, frame, fragment, "preproc_blocks")
        after = _match_table(page, frame, fragment, "para_blocks")
        if before is None or after is None or before[1] != after[1]:
            return None
        matches.append((before, after))

    ((left, _, left_pointer), (merged, _, merged_pointer)), (
        (right, _, right_pointer), (empty, _, empty_pointer),
    ) = matches
    primary_caption = _layout_text(_child(left, "table_caption"))
    continuation_caption = _layout_text(_child(right, "table_caption"))
    source_captions = collect_text_from_fields(primary.raw_fragment, ("table_caption",))
    if (not primary_caption or not continuation_caption or _layout_text(_child(merged, "table_caption")) != primary_caption
            or source_captions != [primary_caption]
            or not _explicit_continuation(primary_caption, continuation_caption)
            or (empty_body := _child(empty, "table_body")) is None or empty_body.get("lines") != []
            or empty_body.get("lines_deleted") is not True):
        return None
    notes = _layout_footnotes(right)
    if notes is None:
        return None
    if notes:
        layout_notes = _layout_footnotes(merged)
        source_notes = collect_text_from_fields(primary.raw_fragment, ("table_footnote",))
        if (layout_notes is None or not Counter(notes) <= Counter(layout_notes)
                or not Counter(notes) <= Counter(source_notes)):
            return None
    left_html, right_html, merged_html = _layout_html(left), _layout_html(right), _layout_html(merged)
    if left_html is None or right_html is None or merged_html is None:
        return None
    left_rows, right_rows, merged_rows, raw_rows = (
        _rows(primary, left_html), _rows(covered, right_html), _rows(primary, merged_html),
        _rows(primary, primary.raw_html),
    )
    if (left_rows is None or right_rows is None or merged_rows is None or raw_rows is None
            or merged_rows != raw_rows or left_rows.columns != right_rows.columns or left_rows.columns != merged_rows.columns):
        return None
    left_keys, right_keys, merged_keys = left_rows.keys, right_rows.keys, merged_rows.keys
    # 完整前段和主表总行数唯一确定复用前缀长度，剩余后段必须逐行落在主表连续尾部。
    repeat = len(left_keys) + len(right_keys) - len(merged_keys)
    if (not 0 <= repeat <= len(left_keys) or repeat >= len(right_keys)
            or left_keys[:repeat] != right_keys[:repeat] or left_keys + right_keys[repeat:] != merged_keys):
        return None
    # 前缀相等也可能是两条独立数据，只有已确认的整个表头允许复用。
    if repeat and repeat != _verified_header_count(primary, raw_rows, report.content_list_sha256):
        return None
    return UpstreamTableCoverage(
        package_sha256=report.package_sha256, content_list_sha256=report.content_list_sha256,
        layout_sha256=layout_sha256, primary_fragment_id=primary.fragment_id, covered_fragment_id=covered.fragment_id,
        primary_source_sha256=_source_sha(primary), covered_source_sha256=_source_sha(covered),
        primary_before_pointer=left_pointer, covered_before_pointer=right_pointer,
        primary_after_pointer=merged_pointer, covered_after_pointer=empty_pointer,
        primary_before_html_sha256=_sha(left_html), covered_before_html_sha256=_sha(right_html),
        primary_after_html_sha256=_sha(merged_html),
        primary_before_rows_sha256=canonical_sha256(left_keys), covered_before_rows_sha256=canonical_sha256(right_keys),
        repeated_prefix_rows=repeat, row_start=len(left_keys), row_end=len(merged_keys),
    )


def _prove_chain_v2(
    primary: TableFragment,
    chain: list[TableFragment],
    *,
    layout_pages: dict[int, dict[str, Any]],
    page_frames: dict[int, tuple[float, float]],
    report: MinerUValidationReport,
    layout_sha256: str,
) -> dict[str, UpstreamTableCoverage] | None:
    """对连续多页 MinerU 预合并空续表链执行无损行指纹证明（支持无续表题、3+ 页、rowspan 与边界行拼接）。"""
    if not chain or primary.block_id is None or primary.html_state != "present" or primary.source_span.page_index is None:
        return None
    p_page = layout_pages.get(primary.source_span.page_index)
    p_frame = page_frames.get(primary.source_span.page_index)
    if p_page is None or p_frame is None or _parse_page_size(p_page.get("page_size")) != p_frame:
        return None
    p_before = _match_table(p_page, p_frame, primary, "preproc_blocks")
    p_after = _match_table(p_page, p_frame, primary, "para_blocks")
    if p_before is None or p_after is None or p_before[1] != p_after[1]:
        return None
    left_block, _, left_pointer = p_before
    merged_block, _, merged_pointer = p_after
    left_html, merged_html = _layout_html(left_block), _layout_html(merged_block)
    if left_html is None or merged_html is None or primary.raw_html is None:
        return None
    left_rows = _v2_rows(primary, left_html)
    merged_rows = _v2_rows(primary, merged_html)
    raw_rows = _v2_rows(primary, primary.raw_html)
    if left_rows is None or merged_rows is None or raw_rows is None or merged_rows.keys != raw_rows.keys:
        return None
    primary_caption = _layout_text(_child(left_block, "table_caption"))
    merged_footnotes = _layout_footnotes(merged_block)
    source_footnotes = collect_text_from_fields(primary.raw_fragment, ("table_footnote",))

    cont_entries: list[tuple[TableFragment, str, str, str, _V2Rows]] = []
    expected_page = primary.source_span.page_index + 1
    for covered in chain:
        if (not _is_empty_table_candidate(covered) or covered.render_owner_block_id != primary.block_id
                or covered.source_span.page_index != expected_page):
            return None
        expected_page += 1
        c_page = layout_pages.get(covered.source_span.page_index)
        c_frame = page_frames.get(covered.source_span.page_index)
        if c_page is None or c_frame is None or _parse_page_size(c_page.get("page_size")) != c_frame:
            return None
        c_before = _match_table(c_page, c_frame, covered, "preproc_blocks")
        c_after = _match_table(c_page, c_frame, covered, "para_blocks")
        if c_before is None or c_after is None or c_before[1] != c_after[1]:
            return None
        right_block, _, right_pointer = c_before
        empty_block, _, empty_pointer = c_after
        empty_body = _child(empty_block, "table_body")
        if empty_body is None or empty_body.get("lines") != [] or empty_body.get("lines_deleted") is not True:
            return None
        cont_caption = _layout_text(_child(right_block, "table_caption"))
        if _v2_captions_conflict(primary_caption, cont_caption):
            return None
        notes = _layout_footnotes(right_block)
        if notes is None:
            return None
        if notes and (merged_footnotes is None or not Counter(notes) <= Counter(merged_footnotes)
                      or not Counter(notes) <= Counter(source_footnotes)):
            return None
        right_html = _layout_html(right_block)
        if right_html is None:
            return None
        right_rows = _v2_rows(covered, right_html)
        if right_rows is None:
            return None
        cont_entries.append((covered, right_pointer, empty_pointer, right_html, right_rows))

    # 顺序核对首页前段与每一页续片在 merged_rows 中的精确覆盖区间。
    merged_keys = merged_rows.keys
    merged_texts = merged_rows.texts
    left_keys = left_rows.keys
    left_texts = left_rows.texts
    if len(left_keys) == 0 or len(left_keys) > len(merged_keys):
        return None

    # 首页除末行外必须逐行一致；首页末行允许原样一致，或与第一页续片首数据行发生跨页拼接。
    if len(left_keys) > 1 and merged_keys[: len(left_keys) - 1] != left_keys[:-1]:
        return None
    prev_last_texts = left_texts[-1]
    prev_last_exact = merged_keys[len(left_keys) - 1] == left_keys[-1]
    cursor = len(left_keys)

    proofs: dict[str, UpstreamTableCoverage] = {}
    for index, (covered, right_pointer, empty_pointer, right_html, right_rows) in enumerate(cont_entries):
        r_keys = right_rows.keys
        r_texts = right_rows.texts
        max_repeat = min(3, len(left_keys), len(r_keys) - 1)
        matched: tuple[int, int, int, bool] | None = None
        for repeat in range(max_repeat + 1):
            if repeat and r_keys[:repeat] != left_keys[:repeat]:
                continue
            tail_keys = r_keys[repeat:]
            # 路径 A：常规无拼接追加（前一段末行原样匹配，当前续片全部数据行逐行吻合，允许末行留待下一页拼接）。
            if prev_last_exact and cursor + len(tail_keys) <= len(merged_keys):
                if merged_keys[cursor : cursor + len(tail_keys)] == tail_keys:
                    matched = (repeat, cursor, cursor + len(tail_keys), False)
                    prev_last_texts = r_texts[-1]
                    prev_last_exact = True
                    break
                if (index + 1 < len(cont_entries) and len(tail_keys) >= 2
                        and merged_keys[cursor : cursor + len(tail_keys) - 1] == tail_keys[:-1]):
                    matched = (repeat, cursor, cursor + len(tail_keys), False)
                    prev_last_texts = r_texts[-1]
                    prev_last_exact = False
                    break
            # 路径 B：MinerU 把上一段末行与当前续片首条数据行按列拼接到边界行（1 行或拆分出独立首列为 2 行）。
            if not prev_last_exact and cursor >= 2 and tail_keys:
                rest_keys = tail_keys[1:]
                rest_texts = r_texts[repeat + 1 :]
                for extra_boundary in (0, 1):
                    boundary_end = cursor + extra_boundary
                    if boundary_end > len(merged_keys):
                        continue
                    combined_boundary = tuple(
                        token for row_t in merged_texts[cursor - 1 : boundary_end] for token in row_t
                    )
                    if not _is_boundary_row_concat(prev_last_texts, r_texts[repeat], combined_boundary):
                        continue
                    end_pos = boundary_end + len(rest_keys)
                    if end_pos > len(merged_keys):
                        continue
                    # 首条后续行允许因跨页 rowspan 载体下移而多出空单元格，其余所有行必须逐行精确相等。
                    first_rest_ok = True
                    tail_offset = 0
                    if rest_keys and merged_keys[boundary_end] != rest_keys[0]:
                        m_nonempty = tuple(t for t in merged_texts[boundary_end] if t)
                        r_nonempty = tuple(t for t in rest_texts[0] if t)
                        first_rest_ok = bool(m_nonempty) and m_nonempty == r_nonempty
                        tail_offset = 1
                    if not first_rest_ok:
                        continue
                    if merged_keys[boundary_end + tail_offset : end_pos] == rest_keys[tail_offset:]:
                        matched = (repeat, cursor - 1, end_pos, True)
                        prev_last_texts = r_texts[-1] if rest_keys else combined_boundary
                        prev_last_exact = True
                        break
                    if (index + 1 < len(cont_entries) and len(rest_keys) >= 2
                            and merged_keys[boundary_end + tail_offset : end_pos - 1]
                            == rest_keys[tail_offset:-1]):
                        matched = (repeat, cursor - 1, end_pos, True)
                        prev_last_texts = r_texts[-1]
                        prev_last_exact = False
                        break
                if matched is not None:
                    break
        if matched is None:
            return None
        repeat, row_start, row_end, boundary_merged = matched
        proofs[covered.fragment_id] = UpstreamTableCoverage(
            schema_version="mineru-premerged-table-coverage/v2",
            package_sha256=report.package_sha256,
            content_list_sha256=report.content_list_sha256,
            layout_sha256=layout_sha256,
            primary_fragment_id=primary.fragment_id,
            covered_fragment_id=covered.fragment_id,
            primary_source_sha256=_source_sha(primary),
            covered_source_sha256=_source_sha(covered),
            primary_before_pointer=left_pointer,
            covered_before_pointer=right_pointer,
            primary_after_pointer=merged_pointer,
            covered_after_pointer=empty_pointer,
            primary_before_html_sha256=_sha(left_html),
            covered_before_html_sha256=_sha(right_html),
            primary_after_html_sha256=_sha(merged_html),
            primary_before_rows_sha256=canonical_sha256(merged_keys[:row_start]),
            covered_before_rows_sha256=canonical_sha256(merged_keys[:repeat] + merged_keys[row_start:row_end]),
            repeated_prefix_rows=repeat,
            row_start=row_start,
            row_end=row_end,
            boundary_merged=boundary_merged,
        )
        cursor = row_end

    if not prev_last_exact or cursor != len(merged_keys):
        return None
    return proofs


def attach_upstream_table_coverage(
    document: DocumentIR,
    payload: Any,
    layout_sha256: str,
    *,
    allow_flexible: bool = False,
) -> None:
    """在已完成源归组的 IR 上采用可从本次原包复核的覆盖证据。"""
    report = document.metadata.mineru_validation
    pdf_info = payload.get("pdf_info") if isinstance(payload, dict) else None
    if report is None or not report.content_list_sha256 or not isinstance(pdf_info, list):
        return
    indices = Counter(page["page_idx"] for page in pdf_info
                      if isinstance(page, dict) and type(page.get("page_idx")) is int)
    layout_pages = {index: page for index, page in enumerate(pdf_info)
                    if isinstance(page, dict) and type(page.get("page_idx")) is int
                    and page["page_idx"] == index and indices[index] == 1}
    page_frames = {page.index: frame for page in document.pages
                   if page.metadata.get("bbox_coordinate_space") == NORMALIZED_BBOX_SPACE
                   and (frame := _parse_page_size(page.metadata.get("pdf_page_size"))) is not None}
    body_order = source_table_body_order(document)
    predecessor = {current[0]: previous[0] for previous, current in zip(body_order, body_order[1:])}
    for group in document.metadata.logical_table_groups:
        by_id = {fragment.fragment_id: fragment for fragment in group.fragments}
        candidates = count_upstream_coverage_candidates(group.fragments)
        for relation in group.continuation_relations:
            primary, covered = by_id[relation.from_fragment_id], by_id[relation.to_fragment_id]
            if (relation.kind == "normalized_empty_placeholder" and _eligible_pair(primary, covered)
                    and predecessor.get(covered.source_span.json_pointer) == primary.source_span.json_pointer
                    and candidates[covered.render_owner_block_id, covered.source_span.page_index] == 1):
                covered.upstream_coverage = _prove_pair(
                    primary, covered, layout_pages=layout_pages, page_frames=page_frames,
                    report=report, layout_sha256=layout_sha256,
                )
        if not allow_flexible:
            continue
        # 对单栏/容错链路未通过 v1 的连续空续表链尝试 v2 证明（支持多页、无续标、rowspan 及边界行拼接）。
        by_primary: dict[str, list[TableFragment]] = {}
        for relation in group.continuation_relations:
            if relation.kind != "normalized_empty_placeholder":
                continue
            by_primary.setdefault(relation.from_fragment_id, []).append(by_id[relation.to_fragment_id])
        for primary_id, chain in by_primary.items():
            if all(fragment.upstream_coverage is not None for fragment in chain):
                continue
            primary = by_id[primary_id]
            chain.sort(key=lambda item: item.source_span.source_index)
            expected_prev = primary.source_span.json_pointer
            chain_order_ok = True
            for covered in chain:
                if (predecessor.get(covered.source_span.json_pointer) != expected_prev
                        or candidates[covered.render_owner_block_id, covered.source_span.page_index] != 1):
                    chain_order_ok = False
                    break
                expected_prev = covered.source_span.json_pointer
            if not chain_order_ok:
                continue
            proofs = _prove_chain_v2(
                primary, chain, layout_pages=layout_pages, page_frames=page_frames,
                report=report, layout_sha256=layout_sha256,
            )
            if proofs is not None:
                for covered in chain:
                    covered.upstream_coverage = proofs[covered.fragment_id]


def validate_upstream_table_coverage(primary: TableFragment, covered: TableFragment,
                                     report: MinerUValidationReport) -> None:
    """在 IR 边界补充核对原始包绑定。"""
    proof = validate_upstream_coverage_rows(primary, covered, report.content_list_sha256)
    if proof.package_sha256 != report.package_sha256:
        raise ValueError("逻辑表格来源合同无效：upstream_coverage_package。")


def validate_upstream_coverage_rows(primary: TableFragment, covered: TableFragment,
                                    source_content_sha256: str) -> UpstreamTableCoverage:
    """将来源身份和规范化行指纹与主片重新对账（同时兼容 v1 严格双页与 v2 多页链）。"""
    proof = UpstreamTableCoverage.model_validate(covered.upstream_coverage)
    is_v2 = proof.schema_version == "mineru-premerged-table-coverage/v2"
    lp, rp = primary.source_span.page_index, covered.source_span.page_index
    eligible = (
        primary.block_id is not None and primary.block_id == covered.render_owner_block_id
        and primary.html_state == "present" and _is_empty_table_candidate(covered)
        and lp is not None and rp is not None and (rp > lp if is_v2 else rp == lp + 1)
    )
    if (
        not eligible or proof.content_list_sha256 != source_content_sha256
        or (proof.primary_fragment_id, proof.covered_fragment_id) != (primary.fragment_id, covered.fragment_id)
        or (proof.primary_source_sha256, proof.covered_source_sha256) != (_source_sha(primary), _source_sha(covered))
        or not proof.primary_before_pointer.startswith(f"/pdf_info/{primary.source_span.page_index}/preproc_blocks/")
        or not proof.covered_before_pointer.startswith(f"/pdf_info/{covered.source_span.page_index}/preproc_blocks/")
        or not proof.primary_after_pointer.startswith(f"/pdf_info/{primary.source_span.page_index}/para_blocks/")
        or not proof.covered_after_pointer.startswith(f"/pdf_info/{covered.source_span.page_index}/para_blocks/")
        or not 0 <= proof.repeated_prefix_rows <= proof.row_start < proof.row_end
        or (not is_v2 and proof.boundary_merged)
    ):
        raise ValueError("逻辑表格来源合同无效：upstream_coverage_binding。")
    if is_v2:
        rows_v2 = _v2_rows(primary, primary.raw_html or "")
        if (
            rows_v2 is None or proof.row_end > len(rows_v2.keys)
            or proof.primary_before_rows_sha256 != canonical_sha256(rows_v2.keys[:proof.row_start])
            or proof.covered_before_rows_sha256 != canonical_sha256(
                rows_v2.keys[:proof.repeated_prefix_rows] + rows_v2.keys[proof.row_start:proof.row_end]
            )
        ):
            raise ValueError("逻辑表格来源合同无效：upstream_coverage_rows。")
        return proof
    rows = _rows(primary, primary.raw_html)
    if (
        rows is None or proof.row_end != len(rows.keys)
        or (proof.repeated_prefix_rows and
            proof.repeated_prefix_rows != _verified_header_count(primary, rows, source_content_sha256))
        or proof.primary_before_rows_sha256 != canonical_sha256(rows.keys[:proof.row_start])
        or proof.covered_before_rows_sha256 != canonical_sha256(
            rows.keys[:proof.repeated_prefix_rows] + rows.keys[proof.row_start:proof.row_end]
        )
    ):
        raise ValueError("逻辑表格来源合同无效：upstream_coverage_rows。")
    return proof
