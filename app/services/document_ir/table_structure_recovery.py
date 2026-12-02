"""普通直转中有来源证据的表格结构回退。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from bs4 import BeautifulSoup

from app.services.document_ir.integrity import build_page_counts, is_visible_body_block
from app.services.document_ir.models import (
    DocumentIR, DocumentIRBlock, MissingAssetNotice, TableFragment, TableStructureReview,
)
from app.services.document_ir.page_degradation import degradation_closure, drop_degraded_table_groups, replace_degraded_pages
from app.services.document_ir.table_placeholder import (
    MAX_TOTAL_BYTES, PdfCropSource, PdfPageRasterizer, PdfTableCropProvider, TablePlaceholderError, TableStructureReason, checksum,
    decode_placeholders, prepare_placeholders, validate_image,
)
from app.services.failure_context import attach_failure_context
from app.services.tables.grid_builder import build_render_table_grid
from app.services.tables.html_normalizer import TableBuildError


_MERGE_DIAGNOSTICS = {"table_span_invalid", "table_span_collision", "table_span_out_of_bounds"}


def inspect_structure(
    block: DocumentIRBlock,
    index: int,
    *,
    invalid_html: bool,
    prefer_native_merge_repair: bool = False,
) -> tuple[TableStructureReason | None, bool]:
    """原生表只接受可解析、几何完整且没有丢弃载荷的网格；单栏容错模式允许合并瑕疵表保留为原生可编辑表。"""
    try:
        result = build_render_table_grid(block, block_index=index)
    except TableBuildError as error:
        if error.code != "table_html_unsupported_structure":
            raise
        return "invalid_table_html", False
    codes = {item.code for item in result.diagnostics}
    if result.grid.rows <= 0 or result.grid.columns <= 0:
        return "invalid_table_html", False
    if codes & _MERGE_DIAGNOSTICS:
        if prefer_native_merge_repair and "table_html_removed_unsafe" not in codes:
            return "invalid_table_merge", True
        return "invalid_table_merge", False
    if invalid_html or ("table_html_implicit_close" in codes and "</table>" not in (block.html or "").lower()):
        return "invalid_table_html", "table_html_removed_unsafe" not in codes
    return None, True


def _located_failure(document: DocumentIR, fragment: TableFragment, *, page_index: int | None = None,
                     code: str = "table_structure_recovery_unavailable") -> TablePlaceholderError:
    counts = build_page_counts(document) or {}
    error = TablePlaceholderError(code)
    attach_failure_context(error, operation_kind="table_placeholder", block_ids=[fragment.render_owner_block_id],
                           source_page_index=fragment.source_span.page_index if page_index is None else page_index,
                           source_page_count=counts.get("source_page_count"), page_count_basis=counts.get("page_count_basis"))
    return error


def _uncertain_caption_block_ids(document: DocumentIR) -> set[str]:
    """收集题注不确定状态涉及的源块、候选及绑定的两端。"""
    block_ids: set[str] = set()
    for block in document.blocks:
        evidence = block.metadata.get("caption_reconciliation")
        if not isinstance(evidence, dict) or evidence.get("status") != "uncertain":
            continue
        block_ids.add(block.id)
        block_ids.update(evidence.get("members", ()))
        for receipt in [*evidence.get("bindings", ()), *evidence.get("candidates", ())]:
            block_ids.update((receipt["donor_block_id"], receipt["target_block_id"]))
    return block_ids


def _preserve_pages(document: DocumentIR, fallback_fragments: list[TableFragment], *, source_loader, rasterizer):
    """按跨页表闭包一次处理，所有依赖页均须可靠保留。"""
    fragment = fallback_fragments[0]
    pages = {item.source_span.page_index for item in fallback_fragments}
    if None in pages or source_loader is None or rasterizer is None:
        raise _located_failure(document, fragment)
    closure = degradation_closure(document.metadata.logical_table_groups, pages)
    if closure is None:
        raise _located_failure(document, fragment)
    try:
        source = source_loader()
    except TablePlaceholderError as error:
        if error.code != "table_placeholder_source_unavailable":
            raise
        raise _located_failure(document, fragment) from error
    if source.file_id != document.metadata.source_file_id or checksum(source.content) != source.checksum_sha256:
        raise TablePlaceholderError("table_placeholder_integrity_failed")
    reasons: dict[int, dict] = {}
    for target in fallback_fragments:
        info = reasons.setdefault(target.source_span.page_index, {"reason_codes": [], "issue_pointers": []})
        info["reason_codes"].append(target.structure_recovery or "empty_table_html")
        info["issue_pointers"].append(target.source_span.json_pointer)
    rasters = {}
    total_bytes = 0
    for page in sorted(closure):
        try:
            rasters[page] = rasterizer.rasterize(source, page)
        except TablePlaceholderError as error:
            if error.code not in {"table_placeholder_source_unavailable", "table_placeholder_geometry_invalid",
                                  "table_placeholder_crop_failed"}:
                raise
            raise _located_failure(document, fragment, page_index=page) from error
        validate_image(rasters[page])
        total_bytes += len(rasters[page])
        if total_bytes > MAX_TOTAL_BYTES:
            raise _located_failure(document, fragment, page_index=page, code="table_structure_recovery_limit")
    # 更早的整页回退可能已移除题注证据，无法用本次剩余块确认全局提示的完整来源。
    caption_blocks = (_uncertain_caption_block_ids(document)
                      if "caption_binding_uncertain" in document.quality_flags and not document.metadata.degraded_pages
                      else set())
    removed, pending = replace_degraded_pages(document, rasters, reasons, source_pdf_sha256=source.checksum_sha256,
                                               dpi=getattr(rasterizer, "DPI", None), trigger="validation")
    drop_degraded_table_groups(document, removed, prune_removed_diagnostics=True)
    # removed 对应本次已栅格化的原页。任何仍在正文中的题注关联块都保留该提示。
    captions_preserved = bool(caption_blocks) and caption_blocks <= removed
    document.quality_flags = [
        flag for flag in document.quality_flags
        if not (
            captions_preserved and flag == "caption_binding_uncertain"
            or flag.startswith("layout_two_column_candidate:") and flag.split(":")[1] in removed
        )
    ]
    return closure, removed, pending


def preserve_table_structures(
    document: DocumentIR, references, *, invalid_html_pointers: set[str],
    source_loader: Callable[[], PdfCropSource] | None, crop_provider: PdfTableCropProvider | None,
    page_rasterizer: PdfPageRasterizer | None,
    allow_missing_notice: bool = False,
    prefer_native_merge_repair: bool = False,
):
    """保留原始片段账本，只有已选图像或缺失提示覆盖的 Word 消费视图才清空 HTML。"""
    blocks = {block.id: (index, block) for index, block in enumerate(document.blocks)}
    choices = {}
    for group in document.metadata.logical_table_groups:
        for fragment in group.fragments:
            index, block = blocks[fragment.render_owner_block_id]
            if not is_visible_body_block(block) or fragment.upstream_coverage is not None:
                continue
            pointer = fragment.source_span.json_pointer
            if fragment.html_state in {"empty", "missing"}:
                reason = "invalid_table_html" if pointer in invalid_html_pointers else "empty_table_html"
                native = False
            else:
                reason, native = inspect_structure(
                    block, index,
                    invalid_html=pointer in invalid_html_pointers,
                    prefer_native_merge_repair=prefer_native_merge_repair,
                )
            if reason is None:
                continue
            choices[fragment.fragment_id] = (fragment, reason, native)
            if not native and reason != "empty_table_html":
                fragment.structure_recovery = reason
                if fragment.block_id is not None:
                    block.html = None

    unavailable: list[str] = []
    placeholders = prepare_placeholders(document, references, source_loader=source_loader, crop_provider=crop_provider,
                                         unavailable_fragments=unavailable, reviewable_fragments=frozenset(choices))
    closure, removed, pages = set(), set(), []
    missing_notice_ids: set[str] = set()
    editable_transcript_ids: set[str] = set()
    if unavailable:
        if allow_missing_notice:
            # 单栏对象级容错模式：无可用源图时不整页栅格化；若源 HTML 含可读文本优先落可编辑逐格转录，空表落缺失提示。
            from app.services.renderer.table_renderer import extract_editable_table_transcript

            existing_notice_blocks = {notice.block_id for notice in document.metadata.missing_asset_notices}
            for identity in unavailable:
                fragment, reason, _native = choices[identity]
                fragment.structure_recovery = reason
                if fragment.block_id is not None:
                    blocks[fragment.block_id][1].html = None
                owner_block = blocks[fragment.render_owner_block_id][1]
                owner_block.metadata["missing_asset_notice"] = True
                transcript_lines = (
                    extract_editable_table_transcript(fragment.raw_html)
                    if fragment.block_id is not None
                    else []
                )
                if transcript_lines:
                    owner_block.text = "\n".join(transcript_lines)
                    owner_block.metadata["editable_table_transcript"] = True
                    editable_transcript_ids.add(fragment.fragment_id)
                else:
                    missing_notice_ids.add(fragment.fragment_id)
                if owner_block.id not in existing_notice_blocks:
                    span = fragment.source_span
                    document.metadata.missing_asset_notices.append(
                        MissingAssetNotice(
                            block_id=owner_block.id,
                            object_kind="table",
                            source_pointer=span.json_pointer,
                            page_index=span.page_index,
                            reason=reason,
                        )
                    )
                    existing_notice_blocks.add(owner_block.id)
        else:
            closure, removed, pages = _preserve_pages(
                document, [choices[identity][0] for identity in unavailable],
                source_loader=source_loader, rasterizer=page_rasterizer,
            )
    assets = {asset.id for asset in document.assets}
    bindings = {binding.fragment_id: binding for binding in document.metadata.table_placeholders}
    reviews = []
    for fragment, reason, native in choices.values():
        span = fragment.source_span
        covered = span.page_index in closure
        if reason == "empty_table_html" and fragment.fragment_id not in unavailable:
            continue
        if fragment.fragment_id in editable_transcript_ids:
            method = "editable_transcript"
        elif fragment.fragment_id in missing_notice_ids:
            method = "missing_notice"
        elif covered:
            method = "pdf_page"
        elif native:
            method = "native"
        else:
            method = ("reference_image" if bindings[fragment.fragment_id].source_kind == "mineru_reference"
                      else "pdf_crop")
        reviews.append(TableStructureReview(
            source_pointer=span.json_pointer, page_index=span.page_index,
            block_id=None if covered else fragment.render_owner_block_id, reason=reason, preserved_as=method,
        ))
    if not invalid_html_pointers <= ({item.source_pointer for item in reviews} | {
        pointer for page in document.metadata.degraded_pages for pointer in page.get("removed_source_pointers", [])
    }):
        # 被来源校验标为坏表的片段必须拥有实际的保留方式。
        raise TablePlaceholderError("table_structure_recovery_unavailable")
    document.metadata.table_structure_reviews = reviews
    if missing_notice_ids or editable_transcript_ids:
        decode_placeholders(document)
    return [item for item in placeholders if item.asset_id in assets], removed, pages


def _html_dom_signature(html: str) -> tuple[list[tuple[str, tuple[tuple[str, Any], ...]]], list[str], int]:
    """提取与翻译文本节点替换一致的 DOM 标签骨架、<eq> 子树与非空可译文本节点计数。"""
    soup = BeautifulSoup(html, "html.parser")
    elements = [
        (
            tag.name,
            tuple(
                sorted(
                    (key, tuple(value) if isinstance(value, list) else value)
                    for key, value in tag.attrs.items()
                )
            ),
        )
        for tag in soup.find_all(True)
    ]
    math_subtrees = [str(node) for node in soup.find_all("eq")]
    translatable_text_nodes = sum(
        1
        for node in soup.find_all(string=True)
        if str(node).strip() and node.find_parent("eq") is None
    )
    return elements, math_subtrees, translatable_text_nodes


def _translated_native_html_matches_source(
    fragment: TableFragment,
    block: DocumentIRBlock,
    *,
    block_index: int,
    reason: TableStructureReason,
) -> bool:
    """译后原生容错表保持 fragment.raw_html 不可变，按规范化网格与 DOM 骨架核对译文视图。"""
    raw_html = fragment.raw_html or ""
    current_html = block.html or ""
    if not raw_html.strip() or not current_html.strip():
        return False
    source_block = block.model_copy(update={"html": raw_html})
    try:
        raw_result = build_render_table_grid(
            source_block, block_index=block_index, header_review=fragment.header_review,
        )
        cur_result = build_render_table_grid(
            block, block_index=block_index, header_review=fragment.header_review,
        )
    except TableBuildError:
        return False
    raw_codes = {item.code for item in raw_result.diagnostics}
    cur_codes = {item.code for item in cur_result.diagnostics}
    if (raw_result.grid.rows <= 0 or raw_result.grid.columns <= 0
            or cur_result.grid.rows <= 0 or cur_result.grid.columns <= 0
            or "table_html_removed_unsafe" in raw_codes
            or "table_html_removed_unsafe" in cur_codes):
        return False
    if reason == "invalid_table_merge":
        if not (raw_codes & _MERGE_DIAGNOSTICS) or not (cur_codes & _MERGE_DIAGNOSTICS):
            return False
    elif reason == "invalid_table_html":
        if cur_codes & _MERGE_DIAGNOSTICS:
            return False
    if (raw_result.grid.rows, raw_result.grid.columns) != (cur_result.grid.rows, cur_result.grid.columns):
        return False
    if len(raw_result.grid.cells) != len(cur_result.grid.cells):
        return False
    for raw_cell, cur_cell in zip(raw_result.grid.cells, cur_result.grid.cells, strict=True):
        raw_shape = (
            raw_cell.source_row_index, raw_cell.source_cell_index,
            raw_cell.row, raw_cell.column, raw_cell.rowspan, raw_cell.colspan, raw_cell.is_header,
        )
        cur_shape = (
            cur_cell.source_row_index, cur_cell.source_cell_index,
            cur_cell.row, cur_cell.column, cur_cell.rowspan, cur_cell.colspan, cur_cell.is_header,
        )
        if raw_shape != cur_shape:
            return False
        raw_nonempty = any(run.source.strip() for run in raw_cell.runs)
        cur_nonempty = any(run.source.strip() for run in cur_cell.runs)
        if raw_nonempty != cur_nonempty:
            return False
    return _html_dom_signature(raw_html) == _html_dom_signature(current_html)


def validate_structure_reviews(document: DocumentIR) -> None:
    """重读时逐个核对来源片段和已选输出方式，禁止以标记替代实物。"""
    reviews = document.metadata.table_structure_reviews
    by_source = {review.source_pointer: review for review in reviews}
    fragments = {fragment.source_span.json_pointer: fragment
                 for group in document.metadata.logical_table_groups for fragment in group.fragments}
    blocks = {block.id: (index, block) for index, block in enumerate(document.blocks)}
    bindings = {binding.fragment_id: binding for binding in document.metadata.table_placeholders}
    pages = {record["page_index"]: record for record in document.metadata.degraded_pages}
    assets = {asset.id: asset for asset in document.assets}
    notices_by_block = {
        notice.block_id: notice for notice in document.metadata.missing_asset_notices
        if notice.object_kind == "table"
    }
    translated = (
        document.metadata.translation_item_scope == "annotations-v1"
        and document.metadata.translation_items_applied is True
    )
    if len(by_source) != len(reviews) or document.metadata.legacy_value_column_replay is not None:
        raise TablePlaceholderError("table_placeholder_integrity_failed")
    if any(fragment.structure_recovery is not None and fragment.source_span.json_pointer not in by_source
           for fragment in fragments.values()):
        raise TablePlaceholderError("table_placeholder_integrity_failed")
    for review in reviews:
        fragment = fragments.get(review.source_pointer)
        if review.preserved_as == "pdf_page":
            page = pages.get(review.page_index)
            if (fragment is None and review.block_id is None and page is not None
                    and review.source_pointer in page.get("removed_source_pointers", [])
                    and page.get("page_image_asset_id") in assets
                    and any(block.page_index == review.page_index and block.asset_ref == page["page_image_asset_id"]
                            and block.metadata.get("source_type") == "degraded_page_image" for _, block in blocks.values())):
                continue
        elif (fragment is not None and fragment.source_span.page_index == review.page_index
                and fragment.render_owner_block_id == review.block_id and review.block_id in blocks):
            block_index, block = blocks[review.block_id]
            binding = bindings.get(fragment.fragment_id)
            if review.preserved_as == "native":
                if (binding is None and review.reason in {"invalid_table_html", "invalid_table_merge"}
                        and fragment.structure_recovery is None
                        and bool(block.html)
                        and (
                            fragment.raw_html == block.html
                            or (
                                translated
                                and _translated_native_html_matches_source(
                                    fragment, block, block_index=block_index, reason=review.reason,
                                )
                            )
                        )):
                    continue
            elif review.preserved_as == "editable_transcript":
                from app.services.renderer.table_renderer import (
                    extract_editable_table_transcript,
                    table_editable_transcript_lines,
                )
                notice = notices_by_block.get(review.block_id)
                lines = table_editable_transcript_lines(block)
                source_matches = (
                    (translated and review.reason == "render_failed")
                    or block.text == "\n".join(extract_editable_table_transcript(fragment.raw_html))
                )
                if (binding is None and fragment.structure_recovery == review.reason
                        and fragment.block_id is not None and not (block.html or "").strip()
                        and notice is not None and block.metadata.get("missing_asset_notice") is True
                        and block.metadata.get("editable_table_transcript") is True
                        and bool(lines) and source_matches):
                    continue
            elif review.preserved_as == "missing_notice":
                notice = notices_by_block.get(review.block_id)
                if (binding is None and fragment.structure_recovery == review.reason
                        and (fragment.block_id is None or not (block.html or "").strip())
                        and notice is not None and block.metadata.get("missing_asset_notice") is True):
                    continue
            elif (binding is not None and fragment.structure_recovery == review.reason
                  and binding.structure_recovery == review.reason
                  and (review.preserved_as == "reference_image") == (binding.source_kind == "mineru_reference")
                  and (fragment.block_id is None or not block.html)):
                continue
        raise TablePlaceholderError("table_placeholder_integrity_failed")
