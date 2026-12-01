"""超长单条翻译单元的确定性安全分片与无损重组。

本模块仅在单条逻辑翻译单元的编码文本超过单次请求预算（或触发截断自适应缩片）时介入：
- 外部逻辑 item_id、批次树与来源账本保持不变；
- 切分点严禁落入 ProtectedTokenCodec 跨度或共享数学扫描区间内；
- 分片前后空白独立保留，保证重组后与原文边界无损对应。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from app.conversion.docx_rules.formula import scan_math_spans
from app.domains.translation.models import TranslationTextItem
from app.domains.translation.protected_tokens import encode, protected_spans


DEFAULT_MAX_CHUNKS_PER_ITEM = 32
OVERSIZED_ITEM_PRESERVED_SOURCE_FLAG = "translation_oversized_item_preserved_source"
OversizedItemPolicy = Literal["split_or_preserve", "strict"]

_NEWLINE_RE = re.compile(r"\n+")
_SENTENCE_BOUNDARY_RE = re.compile(r"(?:[.!?。！？；;]+)(?:\s+|\Z)")
_PUNCT_BOUNDARY_RE = re.compile(r"(?:[,，、:：]+)(?:\s+|\Z)")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class TranslationItemChunk:
    """单个逻辑翻译单元内部的一个有序安全分片。"""

    parent_item_id: str
    chunk_id: str
    segment_index: int
    segment_count: int
    char_start: int
    char_end: int
    leading_ws: str
    text: str = field(repr=False)
    trailing_ws: str

    def chunk_execution_metadata(self) -> dict[str, str | int]:
        """构造写入审计日志与调试归档的脱敏分片定位元数据（不含正文）。"""
        return {
            "parent_item_id": self.parent_item_id,
            "chunk_index": self.segment_index,
            "chunk_count": self.segment_count,
            "leading_ws": self.leading_ws,
            "trailing_ws": self.trailing_ws,
        }


@dataclass(frozen=True, slots=True)
class ItemSplitPlan:
    """单个逻辑翻译单元的分片计划结果。"""

    parent_item_id: str
    mode: Literal["single", "chunked", "preserved_source"]
    chunks: tuple[TranslationItemChunk, ...] = field(default=(), repr=False)
    reason: str | None = None


def _encoded_length(item_id: str, text: str) -> int:
    return len(encode((TranslationTextItem(id=item_id, text=text),)).items[0].text)


def _merge_locked_spans(text: str) -> tuple[tuple[int, int], ...]:
    """合并受保护技术 Token 跨度与共享数学扫描跨度，得到不可内部切分的原子区间。"""
    raw: list[tuple[int, int]] = []
    for start, end, _kind in protected_spans(text):
        if start < end:
            raw.append((start, end))
    for span in scan_math_spans(text, standalone_footnote_markers=True):
        if span.start < span.end:
            raw.append((span.start, span.end))
    if not raw:
        return ()
    raw.sort()
    merged: list[tuple[int, int]] = [raw[0]]
    for start, end in raw[1:]:
        prev_start, prev_end = merged[-1]
        if start < prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return tuple(merged)


def _inside_locked_span(pos: int, locked_spans: tuple[tuple[int, int], ...]) -> tuple[int, int] | None:
    """若切点严格落在某个保护区间内部（start < pos < end），返回该区间。"""
    for start, end in locked_spans:
        if pos <= start:
            return None
        if start < pos < end:
            return (start, end)
    return None


def _split_whitespace(segment: str) -> tuple[str, str, str]:
    stripped_left = segment.lstrip()
    leading_len = len(segment) - len(stripped_left)
    core = stripped_left.rstrip()
    trailing_len = len(stripped_left) - len(core)
    leading = segment[:leading_len]
    trailing = segment[len(segment) - trailing_len:] if trailing_len else ""
    return leading, core, trailing


def _find_max_fit_end(
    text: str,
    *,
    start: int,
    max_encoded_chars: int,
    probe_id: str,
    locked_spans: tuple[tuple[int, int], ...],
) -> int:
    """确定从 start 出发在编码长度预算内的最大合法右边界（不切入保护跨度内部）。"""
    total = len(text)
    full_core = text[start:total].strip()
    if full_core and _encoded_length(probe_id, full_core) <= max_encoded_chars:
        return total

    # 先按编码长度单调趋势做二分找候选上限，再在边界处做严格校核与安全回退。
    low = start + 1
    high = total
    best = start
    while low <= high:
        mid = (low + high) // 2
        candidate = mid
        locked = _inside_locked_span(candidate, locked_spans)
        if locked is not None:
            # 保护跨度不可内部切分：测试区间左端点（不超过 mid）或继续收缩。
            candidate = locked[0]
        if candidate <= start:
            high = mid - 1
            continue
        core = text[start:candidate].strip()
        if not core:
            low = mid + 1
            continue
        if _encoded_length(probe_id, core) <= max_encoded_chars:
            best = max(best, candidate)
            low = mid + 1
        else:
            high = mid - 1

    # 精确检查是否存在跨越紧邻保护跨度末端仍不超预算的情况（防止二分跳过刚好的原子块）。
    if best > start:
        for span_start, span_end in locked_spans:
            if span_end <= best:
                continue
            if span_start >= best and span_end <= total:
                core = text[start:span_end].strip()
                if core and _encoded_length(probe_id, core) <= max_encoded_chars:
                    best = span_end
                    continue
            break
    else:
        # start 紧跟保护原子时，尝试把首个完整保护原子纳入预算检测。
        first_non_ws = start
        while first_non_ws < total and text[first_non_ws].isspace():
            first_non_ws += 1
        for span_start, span_end in locked_spans:
            if span_start <= first_non_ws < span_end:
                core = text[start:span_end].strip()
                if core and _encoded_length(probe_id, core) <= max_encoded_chars:
                    best = span_end
                break
    return best


def _choose_preferred_cut(
    text: str,
    *,
    start: int,
    max_fit: int,
    max_encoded_chars: int,
    probe_id: str,
    locked_spans: tuple[tuple[int, int], ...],
) -> int | None:
    """在 [start + 1, max_fit] 内按自然语言优先级选取最靠右的安全切点。"""
    window = text[start:max_fit]

    def _is_valid(cut: int) -> bool:
        if not (start < cut <= max_fit):
            return False
        if _inside_locked_span(cut, locked_spans) is not None:
            return False
        core = text[start:cut].strip()
        if not core:
            return False
        return _encoded_length(probe_id, core) <= max_encoded_chars

    for pattern in (_NEWLINE_RE, _SENTENCE_BOUNDARY_RE, _PUNCT_BOUNDARY_RE, _WHITESPACE_RE):
        candidates = [start + match.end() for match in pattern.finditer(window)]
        for cut in reversed(candidates):
            if _is_valid(cut):
                return cut

    # 无标点/空白可切（例如超长中文连续句或超长无空格纯英文自然语言词）：在纯自然语言字符边界回退选取。
    cut = max_fit
    while cut > start:
        locked = _inside_locked_span(cut, locked_spans)
        if locked is not None:
            cut = locked[0]
            continue
        if _is_valid(cut):
            return cut
        cut -= 1
    return None


def plan_item_split(
    item: TranslationTextItem,
    *,
    max_encoded_chars: int,
    max_chunks: int = DEFAULT_MAX_CHUNKS_PER_ITEM,
    oversized_policy: OversizedItemPolicy = "split_or_preserve",
    force_split: bool = False,
) -> ItemSplitPlan | None:
    """为单条翻译单元规划确定性安全分片。

    返回值约定：
    - `mode="single"`：无需拆分，保持原单条调用路径；
    - `mode="chunked"`：已安全拆分为 2..max_chunks 个非空分片；
    - `mode="preserved_source"`：物理上无法安全拆分或超出分片上限，且策略允许保留原文；
    - `None`：无法安全拆分且策略为 `"strict"`，由调用方按预算超限失败关闭。
    """
    text = item.text
    if not text or not text.strip():
        return None
    if max_encoded_chars <= 0:
        if oversized_policy == "split_or_preserve":
            return ItemSplitPlan(item.id, "preserved_source", (), reason="budget_non_positive")
        return None

    full_encoded_len = _encoded_length(item.id, text)
    if full_encoded_len <= max_encoded_chars and not force_split:
        leading, core, trailing = _split_whitespace(text)
        single_chunk = TranslationItemChunk(
            parent_item_id=item.id,
            chunk_id=item.id,
            segment_index=0,
            segment_count=1,
            char_start=0,
            char_end=len(text),
            leading_ws=leading,
            text=core,
            trailing_ws=trailing,
        )
        return ItemSplitPlan(item.id, "single", (single_chunk,))

    locked_spans = _merge_locked_spans(text)
    effective_max_chunks = max(2, int(max_chunks))
    raw_ranges: list[tuple[int, int]] = []
    cursor = 0
    total = len(text)

    while cursor < total:
        # 剩余全为空白时附着到前一片，绝不生成空分片。
        if not text[cursor:].strip():
            if raw_ranges:
                prev_start, _prev_end = raw_ranges[-1]
                raw_ranges[-1] = (prev_start, total)
            cursor = total
            break

        probe_id = f"{item.id}#c{len(raw_ranges):04d}"
        max_fit = _find_max_fit_end(
            text,
            start=cursor,
            max_encoded_chars=max_encoded_chars,
            probe_id=probe_id,
            locked_spans=locked_spans,
        )
        if max_fit <= cursor:
            if oversized_policy == "split_or_preserve":
                return ItemSplitPlan(item.id, "preserved_source", (), reason="unsplit_oversized_token")
            return None

        if max_fit >= total:
            cut = total
        else:
            cut = _choose_preferred_cut(
                text,
                start=cursor,
                max_fit=max_fit,
                max_encoded_chars=max_encoded_chars,
                probe_id=probe_id,
                locked_spans=locked_spans,
            )
            if cut is None or cut <= cursor:
                if oversized_policy == "split_or_preserve":
                    return ItemSplitPlan(item.id, "preserved_source", (), reason="unsplit_oversized_item")
                return None

        # 尾部只剩空白时直接并入本片，避免出现多余空分片。
        if cut < total and not text[cut:].strip():
            cut = total

        raw_ranges.append((cursor, cut))
        cursor = cut
        if len(raw_ranges) > effective_max_chunks:
            if oversized_policy == "split_or_preserve":
                return ItemSplitPlan(item.id, "preserved_source", (), reason="max_chunks_exceeded")
            return None

    if len(raw_ranges) == 1:
        start, end = raw_ranges[0]
        leading, core, trailing = _split_whitespace(text[start:end])
        if _encoded_length(item.id, core) <= max_encoded_chars:
            chunk = TranslationItemChunk(
                parent_item_id=item.id,
                chunk_id=item.id,
                segment_index=0,
                segment_count=1,
                char_start=start,
                char_end=end,
                leading_ws=leading,
                text=core,
                trailing_ws=trailing,
            )
            return ItemSplitPlan(item.id, "single", (chunk,))
        if oversized_policy == "split_or_preserve":
            return ItemSplitPlan(item.id, "preserved_source", (), reason="unsplit_oversized_item")
        return None

    segment_count = len(raw_ranges)
    chunks: list[TranslationItemChunk] = []
    for index, (start, end) in enumerate(raw_ranges):
        segment = text[start:end]
        leading, core, trailing = _split_whitespace(segment)
        if not core:
            if oversized_policy == "split_or_preserve":
                return ItemSplitPlan(item.id, "preserved_source", (), reason="empty_chunk_boundary")
            return None
        chunks.append(
            TranslationItemChunk(
                parent_item_id=item.id,
                chunk_id=f"{item.id}#c{index:04d}",
                segment_index=index,
                segment_count=segment_count,
                char_start=start,
                char_end=end,
                leading_ws=leading,
                text=core,
                trailing_ws=trailing,
            )
        )
    return ItemSplitPlan(item.id, "chunked", tuple(chunks))


def reassemble_item_chunks(plan: ItemSplitPlan, restored_by_chunk_id: dict[str, str]) -> str:
    """按分片计划原序与原始前后空白无损拼接完整逻辑译文。"""
    if plan.mode != "chunked" or not plan.chunks:
        raise ValueError("仅 chunked 分片计划可执行重组拼接。")
    parts: list[str] = []
    for chunk in plan.chunks:
        if chunk.chunk_id not in restored_by_chunk_id:
            raise ValueError(f"缺少分片译文: {chunk.chunk_id}")
        parts.append(f"{chunk.leading_ws}{restored_by_chunk_id[chunk.chunk_id]}{chunk.trailing_ws}")
    return "".join(parts)
