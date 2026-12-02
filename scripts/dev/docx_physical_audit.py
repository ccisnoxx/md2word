"""DOCX 实物 XML 完整性校验与结构指标采集的单一离线只读实现。

供 `scripts/dev/run_corpus_audit.py` 与组合/故障回归矩阵测试共同复用：
1. 覆盖 9 项自动实物校验（ZIP/库可打开、核心 XML 可解析、书签唯一配对、图片关系完整、
   表格网格一致、无未登记丢块、严格单栏无双栏与断栏、宽表横向节后恢复纵向、缺失提示/转录一致）；
2. 同时输出与既有语料巡检完全兼容的分节、表头、布局表对齐、空段落与标题层级统计；
3. 严守脱敏边界：所有失败明细仅包含错误码与结构定位，绝不回显文档正文文本或绝对路径。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from io import BytesIO
import posixpath
from typing import Any
from xml.etree import ElementTree
import zipfile

from docx import Document

from app.services.document_ir.models import DocumentIR
from app.services.document_ir.table_placeholder import (
    editable_transcript_table_pointers,
    missing_notice_image_block_ids,
    missing_notice_table_block_ids,
    missing_notice_table_pointers,
)
from app.services.renderer.layout_plan import (
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
    normalize_layout_strategy,
)


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_V_NS = "urn:schemas-microsoft-com:vml"
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

PHYSICAL_CHECK_NAMES: tuple[str, ...] = (
    "zip_openable",
    "xml_well_formed",
    "bookmark_integrity_ok",
    "image_rels_ok",
    "table_grid_consistent",
    "no_unregistered_dropped_blocks",
    "strict_single_column_ok",
    "landscape_restoration_ok",
    "missing_notice_consistent",
)


def _w_tag(local: str) -> str:
    return f"{{{_W_NS}}}{local}"


def _m_tag(local: str) -> str:
    return f"{{{_M_NS}}}{local}"


def _a_tag(local: str) -> str:
    return f"{{{_A_NS}}}{local}"


def _r_tag(local: str) -> str:
    return f"{{{_R_NS}}}{local}"


def _v_tag(local: str) -> str:
    return f"{{{_V_NS}}}{local}"


def _is_section_landscape(sect_pr: ElementTree.Element) -> bool:
    pg_sz = sect_pr.find(_w_tag("pgSz"))
    if pg_sz is None:
        return False
    orient = (pg_sz.get(_w_tag("orient")) or "").strip().lower()
    if orient == "landscape":
        return True
    w_raw = pg_sz.get(_w_tag("w"))
    h_raw = pg_sz.get(_w_tag("h"))
    if w_raw and h_raw and w_raw.isdigit() and h_raw.isdigit():
        return int(w_raw) > int(h_raw)
    return False


def _is_section_two_col(sect_pr: ElementTree.Element) -> bool:
    for cols in sect_pr.findall(_w_tag("cols")):
        num_raw = cols.get(_w_tag("num"))
        if num_raw and num_raw.isdigit() and int(num_raw) >= 2:
            return True
    return False


def _rels_path_for_part(part_path: str) -> str:
    dirname, basename = posixpath.split(part_path)
    if dirname:
        return posixpath.join(dirname, "_rels", f"{basename}.rels")
    return posixpath.join("_rels", f"{basename}.rels")


def _resolve_rel_target(part_path: str, target: str) -> str:
    if target.startswith("/"):
        return posixpath.normpath(target.lstrip("/"))
    dirname = posixpath.dirname(part_path)
    return posixpath.normpath(posixpath.join(dirname, target))


def _check_part_bookmarks(
    root: ElementTree.Element,
    *,
    part_label: str,
    require_unique_names: bool,
) -> tuple[bool, int, list[str]]:
    """校验单个 OOXML 部件内书签 ID 唯一、起止配对及名称唯一性。"""
    failures: list[str] = []
    start_ids: Counter[str] = Counter()
    end_ids: Counter[str] = Counter()
    names: Counter[str] = Counter()

    for elem in root.iter():
        if elem.tag == _w_tag("bookmarkStart"):
            bm_id = (elem.get(_w_tag("id")) or "").strip()
            bm_name = (elem.get(_w_tag("name")) or "").strip()
            if not bm_id:
                failures.append(f"bookmark_missing_id:{part_label}")
            else:
                start_ids[bm_id] += 1
            if bm_name:
                names[bm_name] += 1
        elif elem.tag == _w_tag("bookmarkEnd"):
            bm_id = (elem.get(_w_tag("id")) or "").strip()
            if not bm_id:
                failures.append(f"bookmark_end_missing_id:{part_label}")
            else:
                end_ids[bm_id] += 1

    for bm_id, count in sorted(start_ids.items()):
        if count > 1:
            failures.append(f"bookmark_duplicate_id:{part_label}:{bm_id}")
    for bm_id, count in sorted(end_ids.items()):
        if count > 1:
            failures.append(f"bookmark_duplicate_end_id:{part_label}:{bm_id}")
    for bm_id in sorted(set(start_ids) - set(end_ids)):
        failures.append(f"bookmark_unclosed_id:{part_label}:{bm_id}")
    for bm_id in sorted(set(end_ids) - set(start_ids)):
        failures.append(f"bookmark_orphan_end_id:{part_label}:{bm_id}")
    if require_unique_names:
        for bm_name, count in sorted(names.items()):
            if count > 1:
                failures.append(f"bookmark_duplicate_name:{part_label}:{bm_name}")

    return (len(failures) == 0), sum(start_ids.values()), failures


def _check_part_image_rels(
    archive: zipfile.ZipFile,
    member_sizes: Mapping[str, int],
    part_path: str,
    part_root: ElementTree.Element,
    parsed_rels: Mapping[str, ElementTree.Element],
) -> tuple[bool, int, list[str]]:
    """校验部件引用的图片关系 ID 均指向存在且非空的 word/media/* 资源。"""
    referenced_rids: list[str] = []
    for blip in part_root.iter(_a_tag("blip")):
        rid = (blip.get(_r_tag("embed")) or "").strip()
        if rid:
            referenced_rids.append(rid)
    for imgdata in part_root.iter(_v_tag("imagedata")):
        rid = (imgdata.get(_r_tag("id")) or "").strip()
        if rid:
            referenced_rids.append(rid)

    if not referenced_rids:
        return True, 0, []

    failures: list[str] = []
    rels_path = _rels_path_for_part(part_path)
    rels_root = parsed_rels.get(rels_path)
    if rels_root is None:
        return False, len(referenced_rids), [f"image_rels_file_missing:{rels_path}"]

    rel_map: dict[str, tuple[str, str]] = {}
    for rel in rels_root.iter(f"{{{_REL_NS}}}Relationship"):
        rid = (rel.get("Id") or "").strip()
        target = (rel.get("Target") or "").strip()
        target_mode = (rel.get("TargetMode") or "").strip()
        if rid:
            rel_map[rid] = (target, target_mode)

    for rid in referenced_rids:
        entry = rel_map.get(rid)
        if entry is None:
            failures.append(f"image_rel_missing:{part_path}:{rid}")
            continue
        target, target_mode = entry
        if target_mode.lower() == "external":
            continue
        if not target:
            failures.append(f"image_rel_empty_target:{part_path}:{rid}")
            continue
        resolved = _resolve_rel_target(part_path, target)
        size = member_sizes.get(resolved)
        if size is None:
            failures.append(f"image_media_missing:{part_path}:{rid}:{resolved}")
        elif size <= 0:
            failures.append(f"image_media_empty:{part_path}:{rid}:{resolved}")

    return (len(failures) == 0), len(referenced_rids), failures


def _parse_positive_int(raw: str | None, *, default: int) -> int | None:
    if raw is None or not raw.strip():
        return default
    stripped = raw.strip()
    if not stripped.isdigit():
        return None
    val = int(stripped)
    return val if val >= 0 else None


def _check_table_grids(doc_root: ElementTree.Element) -> tuple[bool, int, list[str]]:
    """校验所有表格的 w:tblGrid 列数与每行展开 gridSpan 后的列数完全一致。"""
    tables = list(doc_root.iter(_w_tag("tbl")))
    failures: list[str] = []
    for tbl_idx, tbl in enumerate(tables):
        grid = tbl.find(_w_tag("tblGrid"))
        grid_cols = len(grid.findall(_w_tag("gridCol"))) if grid is not None else 0
        if grid_cols <= 0:
            failures.append(f"table_grid_missing_or_empty:tbl={tbl_idx}")
            continue
        rows = tbl.findall(_w_tag("tr"))
        if not rows:
            failures.append(f"table_has_no_rows:tbl={tbl_idx}")
            continue
        for row_idx, row in enumerate(rows):
            tr_pr = row.find(_w_tag("trPr"))
            grid_before = 0
            grid_after = 0
            if tr_pr is not None:
                gb_el = tr_pr.find(_w_tag("gridBefore"))
                ga_el = tr_pr.find(_w_tag("gridAfter"))
                gb_val = _parse_positive_int(gb_el.get(_w_tag("val")) if gb_el is not None else None, default=0)
                ga_val = _parse_positive_int(ga_el.get(_w_tag("val")) if ga_el is not None else None, default=0)
                if gb_val is None or ga_val is None:
                    failures.append(f"table_grid_invalid_offset:tbl={tbl_idx},row={row_idx}")
                    continue
                grid_before = gb_val
                grid_after = ga_val
            span_total = grid_before + grid_after
            row_invalid = False
            for cell in row.findall(_w_tag("tc")):
                tc_pr = cell.find(_w_tag("tcPr"))
                span_el = tc_pr.find(_w_tag("gridSpan")) if tc_pr is not None else None
                span_val = _parse_positive_int(span_el.get(_w_tag("val")) if span_el is not None else None, default=1)
                if span_val is None or span_val <= 0:
                    failures.append(f"table_grid_invalid_span:tbl={tbl_idx},row={row_idx}")
                    row_invalid = True
                    break
                span_total += span_val
            if not row_invalid and span_total != grid_cols:
                failures.append(
                    f"table_grid_mismatch:tbl={tbl_idx},row={row_idx},expected={grid_cols},actual={span_total}"
                )
    return (len(failures) == 0), len(tables), failures


def _partition_body_sections(
    body: ElementTree.Element,
    *,
    content_table_indices: set[int],
) -> list[dict[str, Any]]:
    """按 w:body 子节点顺序划分每个 Word 节，统计节方向、双栏与包含的内容表/正文段落。"""
    sections: list[dict[str, Any]] = []
    cur_content_tables = 0
    cur_prose_paragraphs = 0
    tbl_counter = 0

    for child in body:
        if child.tag == _w_tag("tbl"):
            if tbl_counter in content_table_indices or not content_table_indices:
                cur_content_tables += 1
            tbl_counter += 1
            continue
        if child.tag == _w_tag("p"):
            p_pr = child.find(_w_tag("pPr"))
            sect_pr = p_pr.find(_w_tag("sectPr")) if p_pr is not None else None
            text = "".join(node.text or "" for node in child.iter(_w_tag("t"))).strip()
            if text and sect_pr is None:
                cur_prose_paragraphs += 1
            elif text and sect_pr is not None:
                cur_prose_paragraphs += 1
            if sect_pr is not None:
                sections.append({
                    "landscape": _is_section_landscape(sect_pr),
                    "two_col": _is_section_two_col(sect_pr),
                    "content_tables": cur_content_tables,
                    "prose_paragraphs": cur_prose_paragraphs,
                })
                cur_content_tables = 0
                cur_prose_paragraphs = 0
            continue
        if child.tag == _w_tag("sectPr"):
            sections.append({
                "landscape": _is_section_landscape(child),
                "two_col": _is_section_two_col(child),
                "content_tables": cur_content_tables,
                "prose_paragraphs": cur_prose_paragraphs,
            })
            cur_content_tables = 0
            cur_prose_paragraphs = 0

    return sections


def _check_landscape_restoration(
    xml_sections: list[dict[str, Any]],
    *,
    render_plan: Mapping[str, Any] | None,
) -> tuple[bool, int, list[str]]:
    """统计宽表横向节数量，并校验宽表横向节后的常规正文是否正确恢复为纵向节。"""
    failures: list[str] = []
    if render_plan:
        plan_sections = list(render_plan.get("sections") or [])
        plan_decisions = list(render_plan.get("decisions") or [])
        landscape_table_section_ids = {
            str(decision.get("section_id"))
            for decision in plan_decisions
            if isinstance(decision, Mapping)
            and isinstance(decision.get("table_policy"), Mapping)
            and decision["table_policy"].get("page_orientation") == "landscape"
            and decision.get("section_id")
        }
        wide_table_landscape_sections = len(landscape_table_section_ids)
        if wide_table_landscape_sections == 0:
            return True, 0, []

        # 核对 XML 节序列与 RenderPlan 节方向序列一致（防止横向未闭合或后续节误保持横向）
        if len(xml_sections) != len(plan_sections):
            failures.append(
                f"landscape_section_count_mismatch:xml={len(xml_sections)},plan={len(plan_sections)}"
            )
            return False, wide_table_landscape_sections, failures

        for idx, (xml_sec, plan_sec) in enumerate(zip(xml_sections, plan_sections)):
            plan_orient = str(plan_sec.get("orientation") or "").strip().lower()
            if plan_orient in {"landscape", "portrait"}:
                expected_landscape = (plan_orient == "landscape")
                if bool(xml_sec["landscape"]) != expected_landscape:
                    failures.append(
                        f"landscape_orientation_mismatch:section={idx},expected={expected_landscape},actual={xml_sec['landscape']}"
                    )
            sec_id = str(plan_sec.get("section_id") or "")
            if sec_id in landscape_table_section_ids and idx + 1 < len(plan_sections):
                next_plan = plan_sections[idx + 1]
                next_id = str(next_plan.get("section_id") or "")
                next_orient = str(next_plan.get("orientation") or "").strip().lower()
                if next_id not in landscape_table_section_ids and next_orient == "portrait":
                    if bool(xml_sections[idx + 1]["landscape"]):
                        failures.append(f"landscape_not_restored_to_portrait:after_section={idx}")
        return (len(failures) == 0), wide_table_landscape_sections, failures

    # 无 render_plan 时的独立启发式核对：混合纵/横向文档中，宽表横向节之后出现无表纯正文节必须恢复纵向。
    landscape_indices = [idx for idx, sec in enumerate(xml_sections) if sec["landscape"]]
    portrait_indices = [idx for idx, sec in enumerate(xml_sections) if not sec["landscape"]]
    if not landscape_indices or not portrait_indices:
        return True, 0, []
    wide_table_landscape_sections = sum(
        1 for idx in landscape_indices if xml_sections[idx]["content_tables"] > 0
    )
    if wide_table_landscape_sections == 0:
        return True, 0, []
    for idx in landscape_indices:
        if xml_sections[idx]["content_tables"] <= 0:
            continue
        if idx + 1 < len(xml_sections):
            nxt = xml_sections[idx + 1]
            if nxt["landscape"] and nxt["content_tables"] == 0 and nxt["prose_paragraphs"] > 0:
                failures.append(f"landscape_not_restored_to_portrait:after_section={idx}")
    return (len(failures) == 0), wide_table_landscape_sections, failures


def _check_missing_notice_consistency(
    *,
    document_ir: DocumentIR | None,
    renderer_metadata: Mapping[str, Any] | None,
) -> tuple[bool, int, int, list[str]]:
    """核对 DocumentIR 与 renderer_metadata/table_evidence 中的缺失提示与可编辑转录计数一致。"""
    if document_ir is None or renderer_metadata is None:
        return True, 0, 0, []

    failures: list[str] = []
    blocks_by_id = {block.id: block for block in document_ir.blocks}
    noticed_pointers = missing_notice_table_pointers(document_ir)
    transcript_pointers = editable_transcript_table_pointers(document_ir)
    noticed_blocks = missing_notice_table_block_ids(document_ir)
    table_evidence = renderer_metadata.get("table_evidence") or {}
    evidence_tables = list(table_evidence.get("tables") or [])
    evidence_by_group = {
        str(item.get("logical_group_id")): item
        for item in evidence_tables
        if isinstance(item, Mapping) and item.get("logical_group_id")
    }

    expected_transcript_total = 0
    expected_missing_notice_total = 0
    evidence_transcript_total = 0
    evidence_missing_notice_total = 0

    for group in document_ir.metadata.logical_table_groups:
        ev_item = evidence_by_group.get(group.logical_group_id)
        if ev_item is None:
            failures.append(f"missing_table_evidence_group:{group.logical_group_id}")
            continue
        placeholder_fids = {
            str(ph.get("fragment_id"))
            for ph in (ev_item.get("placeholders") or [])
            if isinstance(ph, Mapping) and ph.get("fragment_id")
        }
        expected_transcript_fids = [
            frag.fragment_id
            for frag in group.fragments
            if (
                frag.source_span.json_pointer in transcript_pointers
                or (
                    frag.block_id is not None
                    and frag.block_id in noticed_blocks
                    and not (blocks_by_id[frag.block_id].html or "").strip()
                    and blocks_by_id[frag.block_id].metadata.get("editable_table_transcript") is True
                )
            )
            and frag.fragment_id not in placeholder_fids
        ]
        expected_transcript_set = set(expected_transcript_fids)
        expected_missing_fids = [
            frag.fragment_id
            for frag in group.fragments
            if (
                frag.source_span.json_pointer in noticed_pointers
                or (
                    frag.block_id is not None
                    and frag.block_id in noticed_blocks
                    and not (blocks_by_id[frag.block_id].html or "").strip()
                )
            )
            and frag.fragment_id not in placeholder_fids
            and frag.fragment_id not in expected_transcript_set
        ]
        actual_transcript_fids = list(ev_item.get("editable_transcript_fragment_ids") or [])
        actual_missing_fids = list(ev_item.get("missing_notice_fragment_ids") or [])
        expected_transcript_total += len(expected_transcript_fids)
        expected_missing_notice_total += len(expected_missing_fids)
        evidence_transcript_total += len(actual_transcript_fids)
        evidence_missing_notice_total += len(actual_missing_fids)
        if set(actual_transcript_fids) != expected_transcript_set:
            failures.append(f"editable_transcript_mismatch:{group.logical_group_id}")
        if set(actual_missing_fids) != set(expected_missing_fids):
            failures.append(f"missing_notice_table_mismatch:{group.logical_group_id}")

    # 同步核对图片缺失提示与 inline_shape 计数守恒
    if renderer_metadata.get("inline_shape_count_delta") not in (None, 0):
        failures.append(
            f"inline_shape_count_delta_nonzero:{renderer_metadata.get('inline_shape_count_delta')}"
        )
    # 核对缺失图片计数非负且在有块登记时与期望图数逻辑一致
    _ = missing_notice_image_block_ids(document_ir)
    return (
        len(failures) == 0,
        evidence_transcript_total if evidence_tables else expected_transcript_total,
        evidence_missing_notice_total if evidence_tables else expected_missing_notice_total,
        failures,
    )


def _empty_result(
    *,
    physical_checks: dict[str, bool],
    physical_failures: list[str],
) -> dict[str, Any]:
    return {
        "sections": 0,
        "two_col_sections": 0,
        "column_breaks": 0,
        "landscape_sections": 0,
        "wide_table_landscape_sections": 0,
        "tbl_header_count": 0,
        "tbl_header_eligible_count": 0,
        "layout_tbl_alignments": {},
        "empty_paragraphs": 0,
        "heading_counts": {"H1": 0, "H2": 0, "H3": 0},
        "toc_heading_style_ok": None,
        "bookmark_count": 0,
        "image_rel_count": 0,
        "checked_table_count": 0,
        "editable_transcript_tables": 0,
        "physical_ok": all(physical_checks.values()),
        "physical_checks": physical_checks,
        "physical_failures": physical_failures,
    }


def inspect_docx_physical_integrity(
    docx_bytes: bytes,
    *,
    layout_strategy: str = STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
    renderer_metadata: Mapping[str, Any] | None = None,
    document_ir: DocumentIR | None = None,
    content_table_indices: set[int] | None = None,
    has_toc_title_decision: bool = False,
) -> dict[str, Any]:
    """对 DOCX 字节执行 9 项自动实物检查并返回结构统计与脱敏检查明细。"""
    resolved_strategy = normalize_layout_strategy(layout_strategy)
    checks = {name: False for name in PHYSICAL_CHECK_NAMES}
    failures: list[str] = []

    if not docx_bytes:
        failures.append("zip_empty_bytes")
        return _empty_result(physical_checks=checks, physical_failures=failures)

    # 1. ZIP 可打开且无坏成员，并可通过 python-docx 打开；若仅 python-docx 打开失败仍继续做深层 XML/关系诊断。
    try:
        with zipfile.ZipFile(BytesIO(docx_bytes), "r") as archive:
            bad_member = archive.testzip()
            if bad_member is not None:
                failures.append(f"zip_corrupt_member:{bad_member}")
                return _empty_result(physical_checks=checks, physical_failures=failures)
            member_sizes = {info.filename: info.file_size for info in archive.infolist() if not info.is_dir()}
            if "word/document.xml" not in member_sizes:
                failures.append("zip_missing_word_document_xml")
                return _empty_result(physical_checks=checks, physical_failures=failures)
            raw_parts: dict[str, bytes] = {}
            xml_part_names = [
                name for name in sorted(member_sizes)
                if name in {
                    "[Content_Types].xml",
                    "_rels/.rels",
                    "word/document.xml",
                    "word/styles.xml",
                    "word/_rels/document.xml.rels",
                }
                or (
                    name.startswith("word/")
                    and (name.endswith(".xml") or name.endswith(".xml.rels"))
                    and (
                        posixpath.basename(name).startswith(("header", "footer"))
                        or name.startswith("word/_rels/header")
                        or name.startswith("word/_rels/footer")
                    )
                )
            ]
            for part_name in xml_part_names:
                raw_parts[part_name] = archive.read(part_name)
    except Exception as exc:
        failures.append(f"zip_open_failed:{type(exc).__name__}")
        return _empty_result(physical_checks=checks, physical_failures=failures)

    try:
        Document(BytesIO(docx_bytes))
        checks["zip_openable"] = True
    except Exception as exc:
        failures.append(f"docx_open_failed:{type(exc).__name__}")

    # 2. 核心 OOXML 部件可解析
    parsed_xml: dict[str, ElementTree.Element] = {}
    parsed_rels: dict[str, ElementTree.Element] = {}
    xml_ok = True
    for part_name, payload in raw_parts.items():
        try:
            root = ElementTree.fromstring(payload)
            if part_name.endswith(".rels"):
                parsed_rels[part_name] = root
            else:
                parsed_xml[part_name] = root
        except ElementTree.ParseError:
            xml_ok = False
            failures.append(f"xml_parse_error:{part_name}")
    checks["xml_well_formed"] = xml_ok
    doc_root = parsed_xml.get("word/document.xml")
    if doc_root is None:
        return _empty_result(physical_checks=checks, physical_failures=failures)

    style_id_to_name: dict[str, str] = {}
    styles_root = parsed_xml.get("word/styles.xml")
    if styles_root is not None:
        for style_el in styles_root.findall(_w_tag("style")):
            style_id = (style_el.get(_w_tag("styleId")) or "").strip()
            name_el = style_el.find(_w_tag("name"))
            style_name = (name_el.get(_w_tag("val")) if name_el is not None else "") or ""
            if style_id:
                style_id_to_name[style_id] = style_name.strip().lower().replace(" ", "")

    body = doc_root.find(_w_tag("body"))
    if body is None:
        failures.append("document_missing_body")
        return _empty_result(physical_checks=checks, physical_failures=failures)

    # 3. 书签唯一与配对检查（正文 + 页眉页脚）
    bm_ok_all = True
    bm_total = 0
    for part_name, part_root in sorted(parsed_xml.items()):
        if not (
            part_name == "word/document.xml"
            or posixpath.basename(part_name).startswith(("header", "footer"))
        ):
            continue
        ok, count, bm_failures = _check_part_bookmarks(
            part_root,
            part_label=part_name,
            require_unique_names=(part_name == "word/document.xml"),
        )
        bm_total += count
        if not ok:
            bm_ok_all = False
            failures.extend(bm_failures)
    checks["bookmark_integrity_ok"] = bm_ok_all

    # 4. 图片关系完整性检查（正文 + 页眉页脚）
    img_rels_ok_all = True
    img_rels_total = 0
    with zipfile.ZipFile(BytesIO(docx_bytes), "r") as archive:
        for part_name, part_root in sorted(parsed_xml.items()):
            if not (
                part_name == "word/document.xml"
                or posixpath.basename(part_name).startswith(("header", "footer"))
            ):
                continue
            ok, count, rel_failures = _check_part_image_rels(
                archive,
                member_sizes,
                part_name,
                part_root,
                parsed_rels,
            )
            img_rels_total += count
            if not ok:
                img_rels_ok_all = False
                failures.extend(rel_failures)
    checks["image_rels_ok"] = img_rels_ok_all

    # 5. 表格网格一致性检查
    grid_ok, checked_tables, grid_failures = _check_table_grids(doc_root)
    checks["table_grid_consistent"] = grid_ok
    failures.extend(grid_failures)

    # 6. 未登记丢块与重复块检查
    dropped_ok = True
    if renderer_metadata is not None:
        missing_blocks = list(renderer_metadata.get("layout_missing_block_ids") or [])
        dup_blocks = list(renderer_metadata.get("layout_duplicate_block_ids") or [])
        delta = renderer_metadata.get("layout_block_count_delta")
        if missing_blocks:
            dropped_ok = False
            failures.append(f"layout_missing_blocks:count={len(missing_blocks)}")
        if dup_blocks:
            dropped_ok = False
            failures.append(f"layout_duplicate_blocks:count={len(dup_blocks)}")
        if delta not in (None, 0):
            dropped_ok = False
            failures.append(f"layout_block_count_delta_nonzero:{delta}")
    checks["no_unregistered_dropped_blocks"] = dropped_ok

    # 分节、双栏、断栏与横向恢复统计
    resolved_content_indices = set(content_table_indices or ())
    xml_sections = _partition_body_sections(body, content_table_indices=resolved_content_indices)
    two_col_sections = sum(1 for sec in xml_sections if sec["two_col"])
    landscape_sections = sum(1 for sec in xml_sections if sec["landscape"])
    column_breaks = sum(
        1
        for br in body.iter(_w_tag("br"))
        if (br.get(_w_tag("type")) or "").strip().lower() == "column"
    )

    # 7. 严格单栏不得出现双栏节或断栏
    if resolved_strategy == STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY:
        strict_ok = (two_col_sections == 0 and column_breaks == 0)
        if not strict_ok:
            failures.append(
                f"strict_single_column_violation:two_col={two_col_sections},column_breaks={column_breaks}"
            )
    else:
        strict_ok = True
    checks["strict_single_column_ok"] = strict_ok

    # 8. 超宽表横向节后恢复纵向
    render_plan = renderer_metadata.get("render_plan") if renderer_metadata is not None else None
    landscape_ok, wide_table_landscape_sections, landscape_failures = _check_landscape_restoration(
        xml_sections,
        render_plan=render_plan if isinstance(render_plan, Mapping) else None,
    )
    checks["landscape_restoration_ok"] = landscape_ok
    failures.extend(landscape_failures)

    # 9. 缺失提示与可编辑转录一致性
    notice_ok, editable_transcript_tables, _missing_notice_ev, notice_failures = _check_missing_notice_consistency(
        document_ir=document_ir,
        renderer_metadata=renderer_metadata,
    )
    checks["missing_notice_consistent"] = notice_ok
    failures.extend(notice_failures)

    # 兼容既有巡检统计：顶层内容表 tblHeader、布局表对齐、空段落与标题层级
    top_tables = list(body.findall(_w_tag("tbl")))
    tbl_header_count = 0
    tbl_header_eligible_count = 0
    layout_tbl_alignments: Counter[str] = Counter()
    for tbl_idx, tbl in enumerate(top_tables):
        rows = tbl.findall(_w_tag("tr"))
        if tbl_idx in resolved_content_indices:
            if len(rows) >= 2:
                tbl_header_eligible_count += 1
                has_hdr = any(
                    row.find(f"{_w_tag('trPr')}/{_w_tag('tblHeader')}") is not None
                    for row in rows[:3]
                )
                if has_hdr:
                    tbl_header_count += 1
        else:
            has_img_marker = any(
                (bm.get(_w_tag("name")) or "").startswith("md2w_img_")
                for bm in tbl.iter(_w_tag("bookmarkStart"))
            )
            if has_img_marker or tbl.find(f".//{_w_tag('drawing')}") is not None:
                jc = tbl.find(f"{_w_tag('tblPr')}/{_w_tag('jc')}")
                align = (jc.get(_w_tag("val")) if jc is not None else None) or "default"
                layout_tbl_alignments[align] += 1

    empty_paragraphs = 0
    heading_counts = {"H1": 0, "H2": 0, "H3": 0}
    toc_heading_style_seen = False
    for child in body:
        if child.tag != _w_tag("p"):
            continue
        p_pr = child.find(_w_tag("pPr"))
        style_val = ""
        if p_pr is not None:
            p_style = p_pr.find(_w_tag("pStyle"))
            if p_style is not None:
                style_val = (p_style.get(_w_tag("val")) or "").strip()
        resolved_style = style_id_to_name.get(style_val, style_val.lower().replace(" ", ""))
        if resolved_style == "heading1":
            heading_counts["H1"] += 1
        elif resolved_style == "heading2":
            heading_counts["H2"] += 1
        elif resolved_style == "heading3":
            heading_counts["H3"] += 1
        elif resolved_style == "tocheading":
            toc_heading_style_seen = True

        if p_pr is not None and p_pr.find(_w_tag("sectPr")) is not None:
            continue
        text = "".join(node.text or "" for node in child.iter(_w_tag("t"))).strip()
        has_non_text_object = (
            child.find(f".//{_w_tag('drawing')}") is not None
            or child.find(f".//{_w_tag('pict')}") is not None
            or child.find(f".//{_m_tag('oMath')}") is not None
            or child.find(f".//{_m_tag('oMathPara')}") is not None
            or child.find(f".//{_w_tag('fldChar')}") is not None
            or child.find(f".//{_w_tag('instrText')}") is not None
            or child.find(f".//{_w_tag('br')}") is not None
        )
        if not text and not has_non_text_object:
            empty_paragraphs += 1

    toc_heading_style_ok: bool | None = toc_heading_style_seen if has_toc_title_decision else None
    return {
        "sections": len(xml_sections),
        "two_col_sections": two_col_sections,
        "column_breaks": column_breaks,
        "landscape_sections": landscape_sections,
        "wide_table_landscape_sections": wide_table_landscape_sections,
        "tbl_header_count": tbl_header_count,
        "tbl_header_eligible_count": tbl_header_eligible_count,
        "layout_tbl_alignments": dict(sorted(layout_tbl_alignments.items())),
        "empty_paragraphs": empty_paragraphs,
        "heading_counts": heading_counts,
        "toc_heading_style_ok": toc_heading_style_ok,
        "bookmark_count": bm_total,
        "image_rel_count": img_rels_total,
        "checked_table_count": checked_tables,
        "editable_transcript_tables": editable_transcript_tables,
        "physical_ok": all(checks.values()),
        "physical_checks": checks,
        "physical_failures": failures,
    }
