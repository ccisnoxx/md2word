#!/usr/bin/env python3
"""仓外多品牌 MinerU 样本目录一键离线巡检与基线回归 Diff 工具。

用途：
1. 递归扫描指定本地样本目录中的解压 MinerU 目录和 .zip 结果包（支持 content_list_v2.json 与历史 content_list.json，v2 优先，并识别带 layout/middle.json 的 premerged 样本）；
2. 统一通过正式 MinerUToDocumentIRService + DocumentIRTranslationService（可选离线多模式）+ DocumentIRWordRenderer + 持久化内容验真 + 9 项 DOCX 实物 XML 完整性校验链路执行离线转换；
3. 提取纯结构与 XML 指标（不向 summary.json/report.md 泄露原文内容或用户主目录绝对路径）；
4. 聚合跨样本共性异常 Top 榜（缺失 LaTeX 命令、表格阻塞码、图注歧义原因、公式降级与实物校验失败项）；
5. 支持传入 --baseline 进行同样本回归 Diff，并可通过 --fail-on-regression / --strict 返回非零退出码且保护既有基线不被失败结果覆盖。
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
from xml.etree import ElementTree
import zipfile

from bs4 import BeautifulSoup


REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.conversion.docx_rules.text_semantics import GREEK_AND_TEXT_COMMANDS, STRUCTURAL_TEX_COMMANDS
from app.domains.translation.document_ir_translator import TableContextMode
from app.services.document_ir.integrity import is_visible_body_block
from app.services.document_ir.models import DocumentIR, DocumentIRBlock
from app.services.document_ir.table_placeholder import (
    PdfCropSource,
    missing_notice_image_block_ids,
    missing_notice_table_block_ids,
)
from app.services.renderer.layout_plan import (
    LEGACY_LAYOUT_STRATEGY,
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
    is_single_column_strategy,
    normalize_layout_strategy,
)
from app.services.renderer.render_evidence import validate_persisted_renderer_content
from app.services.renderer.render_plan import detect_cover_style_blocks
from scripts.dev.docx_physical_audit import PHYSICAL_CHECK_NAMES, inspect_docx_physical_integrity
from scripts.dev.formal_mineru_conversion import (
    LOCAL_SOURCE_FILE_ID,
    DeterministicOfflineTranslationProvider,
    FormalMinerUConversionRequest,
    convert_formal_mineru_package,
)
from app.core.config import Settings


AUDIT_SCHEMA_VERSION = "corpus-audit/v1"
ALL_AUDIT_MODES: tuple[str, ...] = ("direct", "en2zh", "ru2zh", "zh2en", "zh2ru")
SUPPORTED_TABLE_CONTEXT_MODES: tuple[TableContextMode, ...] = ("off", "best_effort", "strict")
DEFAULT_OUTPUT_DIR = REPO_ROOT / "tests" / "tmp" / "corpus_audit"
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_CONTENT_LIST_V2_RE = re.compile(r"(?:^|_)content_list_v2\.json$", re.IGNORECASE)
_CONTENT_LIST_LEGACY_RE = re.compile(r"(?:^|_)content_list\.json$", re.IGNORECASE)
_LAYOUT_JSON_RE = re.compile(r"(?:^|_)(?:layout|middle)\.json$", re.IGNORECASE)
_TEX_COMMAND_RE = re.compile(r"\\([A-Za-z]+)")
_SKIP_DIR_NAMES = frozenset({".git", "__MACOSX", ".venv", "node_modules", "__pycache__"})

# 与 app/conversion/docx_rules/formula.py::_OmmlParser._parse_command 支持集合保持同步，
# 用于从降级公式源串中精准筛出未支持的 TeX 命令名。
_KNOWN_OMML_TEX_COMMANDS = frozenset({
    *GREEK_AND_TEXT_COMMANDS.keys(),
    *STRUCTURAL_TEX_COMMANDS,
    "ln", "log", "exp", "sin", "cos", "tan",
    "frac", "dfrac", "tfrac",
    "mathrm", "mathsf", "text",
    "sqrt", "overline",
    "mathbf", "boldsymbol", "mathit", "boxed",
    "left", "right", "tag",
    "quad", "qquad", "enspace", "thinspace",
    "vee", "to", "eta",
    "Gamma", "Lambda", "Pi", "pi",
    "Sigma", "sigma", "Psi", "omega",
    "Xi", "xi", "Upsilon", "upsilon",
    "epsilon", "varepsilon", "zeta", "iota",
    "kappa", "nu", "tau", "chi",
    "propto", "degree",
})


@dataclass(frozen=True, slots=True)
class DiscoveredSample:
    """扫描发现的单个 MinerU 离线样本描述符。"""

    sample_id: str
    input_path: Path
    kind: str  # "dir" | "zip"
    detected_format: str = "v2"  # "v2" | "legacy"
    has_layout_json: bool = False
    source_pdf_path: Path | None = None
    embedded_pdf_member: str | None = None


def _w_tag(local: str) -> str:
    return f"{{{_W_NS}}}{local}"


def _m_tag(local: str) -> str:
    return f"{{{_M_NS}}}{local}"


def _is_content_list_v2_name(name: str) -> bool:
    base = Path(name).name
    return not base.startswith(".") and bool(_CONTENT_LIST_V2_RE.search(base))


def _is_legacy_content_list_name(name: str) -> bool:
    base = Path(name).name
    return not base.startswith(".") and bool(_CONTENT_LIST_LEGACY_RE.search(base))


def _is_layout_json_name(name: str) -> bool:
    base = Path(name).name
    return not base.startswith(".") and bool(_LAYOUT_JSON_RE.search(base))


def _sanitize_error_text(message: str) -> str:
    """脱敏错误摘要中的本机用户主目录绝对路径，防止泄露隐私路径。"""
    home_str = str(Path.home())
    if home_str and home_str in message:
        return message.replace(home_str, "~")
    return message


def normalize_audit_modes(raw_modes: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    """展开并去重巡检模式列表，缺省返回 ('direct',)。"""
    if not raw_modes:
        return ("direct",)
    expanded: list[str] = []
    for item in raw_modes:
        token = str(item or "").strip().lower()
        if not token:
            continue
        if token == "all":
            for mode in ALL_AUDIT_MODES:
                if mode not in expanded:
                    expanded.append(mode)
        elif token in ALL_AUDIT_MODES:
            if token not in expanded:
                expanded.append(token)
        else:
            raise ValueError(f"不支持的巡检模式: {item}")
    return tuple(expanded or ("direct",))


def _find_dir_source_pdf(sample_dir: Path) -> Path | None:
    """在解压样本目录及同级查找源 PDF（优先 *_origin.pdf）。"""
    origin_pdfs = sorted(
        path for path in sample_dir.iterdir()
        if path.is_file() and not path.is_symlink() and path.name.lower().endswith("_origin.pdf")
    )
    if origin_pdfs:
        return origin_pdfs[0]
    direct_pdfs = sorted(
        path for path in sample_dir.iterdir()
        if path.is_file() and not path.is_symlink() and path.suffix.lower() == ".pdf"
    )
    if len(direct_pdfs) == 1:
        return direct_pdfs[0]
    sibling = sample_dir.parent / f"{sample_dir.name}.pdf"
    if sibling.is_file() and not sibling.is_symlink():
        return sibling
    return None


def _inspect_zip_sample(zip_path: Path) -> tuple[bool, str, bool, str | None]:
    """探测 .zip 是否包含 v2 或 legacy content_list，并同时识别伴生 layout/middle.json 与 *_origin.pdf。"""
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            names = [
                name for name in archive.namelist()
                if not name.endswith("/") and "__MACOSX/" not in name and not Path(name).name.startswith(".")
            ]
    except (zipfile.BadZipFile, OSError):
        return False, "v2", False, None
    has_v2 = any(_is_content_list_v2_name(name) for name in names)
    has_legacy = any(_is_legacy_content_list_name(name) for name in names)
    if not has_v2 and not has_legacy:
        return False, "v2", False, None
    detected_format = "v2" if has_v2 else "legacy"
    has_layout = any(_is_layout_json_name(name) for name in names)
    origin_members = sorted(name for name in names if name.lower().endswith("_origin.pdf"))
    if origin_members:
        return True, detected_format, has_layout, origin_members[0]
    all_pdfs = sorted(name for name in names if name.lower().endswith(".pdf"))
    return True, detected_format, has_layout, (all_pdfs[0] if len(all_pdfs) == 1 else None)


def _find_zip_sibling_pdf(zip_path: Path) -> Path | None:
    for candidate in (
        zip_path.parent / f"{zip_path.stem}_origin.pdf",
        zip_path.with_suffix(".pdf"),
    ):
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def discover_corpus_samples(
    corpus_dir: Path,
    *,
    filters: tuple[str, ...] = (),
) -> list[DiscoveredSample]:
    """递归发现指定目录下的 MinerU 解压目录与 .zip 结果包（跳过符号链接与隐藏目录）。"""
    root = corpus_dir.expanduser().resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"样本根目录不存在或不是目录: {corpus_dir}")

    discovered: list[DiscoveredSample] = []
    lowered_filters = tuple(item.lower() for item in filters if item.strip())

    def _matches_filter(sample_id: str) -> bool:
        if not lowered_filters:
            return True
        lowered = sample_id.lower()
        return any(token in lowered for token in lowered_filters)

    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirnames[:] = sorted(
            name for name in dirnames
            if name not in _SKIP_DIR_NAMES and not name.startswith(".") and not (current_path / name).is_symlink()
        )
        visible_files = sorted(
            name for name in filenames
            if not name.startswith(".") and not (current_path / name).is_symlink()
        )
        has_v2 = any(_is_content_list_v2_name(name) for name in visible_files)
        has_legacy = any(_is_legacy_content_list_name(name) for name in visible_files)
        if has_v2 or has_legacy:
            rel_id = "." if current_path == root else current_path.relative_to(root).as_posix()
            if _matches_filter(rel_id):
                discovered.append(
                    DiscoveredSample(
                        sample_id=rel_id,
                        input_path=current_path,
                        kind="dir",
                        detected_format="v2" if has_v2 else "legacy",
                        has_layout_json=any(_is_layout_json_name(name) for name in visible_files),
                        source_pdf_path=_find_dir_source_pdf(current_path),
                    )
                )
            # 当前目录已是独立 MinerU 样本，不再向下遍历其子目录。
            dirnames[:] = []
            continue

        for name in visible_files:
            if not name.lower().endswith(".zip"):
                continue
            zip_path = current_path / name
            is_valid, detected_format, has_layout, embedded_pdf = _inspect_zip_sample(zip_path)
            if not is_valid:
                continue
            rel_id = zip_path.relative_to(root).as_posix()
            if _matches_filter(rel_id):
                sibling_pdf = _find_zip_sibling_pdf(zip_path)
                discovered.append(
                    DiscoveredSample(
                        sample_id=rel_id,
                        input_path=zip_path,
                        kind="zip",
                        detected_format=detected_format,
                        has_layout_json=has_layout,
                        source_pdf_path=sibling_pdf,
                        embedded_pdf_member=None if sibling_pdf is not None else embedded_pdf,
                    )
                )

    discovered.sort(key=lambda item: item.sample_id)
    return discovered


def _load_source_pdf(sample: DiscoveredSample) -> PdfCropSource | None:
    pdf_bytes: bytes | None = None
    if sample.source_pdf_path is not None and sample.source_pdf_path.is_file():
        pdf_bytes = sample.source_pdf_path.read_bytes()
    elif sample.kind == "zip" and sample.embedded_pdf_member is not None:
        with zipfile.ZipFile(sample.input_path, "r") as archive:
            pdf_bytes = archive.read(sample.embedded_pdf_member)
    if not pdf_bytes:
        return None
    return PdfCropSource(
        file_id=LOCAL_SOURCE_FILE_ID,
        checksum_sha256="sha256:" + hashlib.sha256(pdf_bytes).hexdigest(),
        content=pdf_bytes,
    )


def _resolve_formula_source_field(block: DocumentIRBlock, field: str) -> str | None:
    """按 formula_report 的 source.field 定位源文本，仅用于本地提取未知 TeX 命令名。"""
    if field == "text":
        return block.text
    if field == "latex":
        return block.latex
    if field == "metadata/caption":
        value = block.metadata.get("caption")
        return value if isinstance(value, str) else None
    if field.startswith("list_items/"):
        idx = int(field.split("/", 1)[1])
        items = block.list_items or []
        return items[idx] if 0 <= idx < len(items) else None
    if field.startswith("captions/"):
        idx = int(field.split("/", 1)[1])
        return block.captions[idx] if 0 <= idx < len(block.captions) else None
    if field.startswith("footnotes/"):
        idx = int(field.split("/", 1)[1])
        return block.footnotes[idx] if 0 <= idx < len(block.footnotes) else None
    if field.startswith("html/") and block.html:
        parts = field.split("/")
        if len(parts) == 3:
            row_idx, col_idx = int(parts[1]), int(parts[2])
            soup = BeautifulSoup(block.html, "html.parser")
            rows = soup.find_all("tr")
            if 0 <= row_idx < len(rows):
                cells = rows[row_idx].find_all(["th", "td"])
                if 0 <= col_idx < len(cells):
                    return cells[col_idx].get_text()
    return None


def _extract_missing_tex_commands(
    document_ir: DocumentIR,
    formula_report: dict[str, Any] | None,
) -> dict[str, int]:
    """从降级公式源串中仅统计未知 LaTeX 命令名频次，不保留任何原文内容。"""
    if not isinstance(formula_report, dict):
        return {}
    entries = formula_report.get("entries")
    if not isinstance(entries, list):
        return {}
    blocks_by_id = {block.id: block for block in document_ir.blocks}
    counts: Counter[str] = Counter()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("mode") != "text_fallback":
            continue
        source = entry.get("source")
        if not isinstance(source, dict):
            continue
        block = blocks_by_id.get(source.get("block_id"))
        field = source.get("field")
        start, end = source.get("start"), source.get("end")
        if block is None or not isinstance(field, str) or not isinstance(start, int) or not isinstance(end, int):
            continue
        raw_field = _resolve_formula_source_field(block, field)
        if raw_field is None or not (0 <= start < end <= len(raw_field)):
            continue
        snippet = raw_field[start:end]
        for cmd in _TEX_COMMAND_RE.findall(snippet):
            if cmd not in _KNOWN_OMML_TEX_COMMANDS:
                counts[f"\\{cmd}"] += 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


def _inspect_docx_xml(
    docx_bytes: bytes,
    *,
    content_table_indices: set[int],
    has_toc_title_decision: bool,
    layout_strategy: str = STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
    renderer_metadata: dict[str, Any] | None = None,
    document_ir: DocumentIR | None = None,
) -> dict[str, Any]:
    """委托共享 DOCX 实物 XML 校验器提取分节、表头、9 项实物完整性与标题指标。"""
    return inspect_docx_physical_integrity(
        docx_bytes,
        layout_strategy=layout_strategy,
        renderer_metadata=renderer_metadata,
        document_ir=document_ir,
        content_table_indices=content_table_indices,
        has_toc_title_decision=has_toc_title_decision,
    )


def _safe_docx_filename(sample_id: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", sample_id.replace("/", "__")).strip("._")
    if not stem:
        stem = "sample"
    return f"{stem}.docx"


def audit_single_sample(
    sample: DiscoveredSample,
    *,
    output_dir: Path,
    layout_strategy: str,
    mode: str = "direct",
    table_context_mode: TableContextMode = "best_effort",
    multi_mode: bool = False,
    write_docx: bool = True,
) -> dict[str, Any]:
    """对单个 MinerU 样本执行正式离线转换（直转或确定性离线翻译）、持久化验真与 9 项实物检查；单包失败不中断整批。"""
    settings = Settings()
    started = time.perf_counter()
    source_pdf = _load_source_pdf(sample)
    has_source_pdf = source_pdf is not None
    allow_missing_notices = is_single_column_strategy(layout_strategy)
    is_translated = mode != "direct"
    entry_id = sample.sample_id if mode == "direct" else f"{sample.sample_id}::{mode}"
    docx_filename = _safe_docx_filename(sample.sample_id)
    if multi_mode or is_translated:
        docx_dir = output_dir / "docx" / mode
        docx_relpath = f"docx/{mode}/{docx_filename}" if write_docx else None
    else:
        docx_dir = output_dir / "docx"
        docx_relpath = f"docx/{docx_filename}" if write_docx else None
    effective_table_context_mode: TableContextMode | None = table_context_mode if is_translated else None
    translation_provider_label: str | None = "offline_deterministic" if is_translated else None

    try:
        with tempfile.TemporaryDirectory(prefix="corpus_audit_sample_") as tmp:
            target_docx = (docx_dir / docx_filename) if write_docx else (Path(tmp) / docx_filename)
            target_docx.parent.mkdir(parents=True, exist_ok=True)
            request = FormalMinerUConversionRequest(
                input_path=sample.input_path,
                output_path=target_docx,
                template_path=settings.default_template_path,
                layout_config_path=settings.layout_config_path,
                layout_strategy=layout_strategy,
                allow_missing_asset_notices=allow_missing_notices,
                placeholder_source=source_pdf,
                translation_mode=mode,
                table_context_mode=table_context_mode,
                translation_provider=DeterministicOfflineTranslationProvider() if is_translated else None,
            )
            conv_result = convert_formal_mineru_package(request)
            word_bytes = target_docx.read_bytes()
            document_ir = DocumentIR.model_validate_json(conv_result.document_ir_path.read_text(encoding="utf-8"))
            if write_docx:
                # 清理伴生的中间 document-ir.json 与 source-document-ir.json，保持输出目录整洁
                conv_result.document_ir_path.unlink(missing_ok=True)
                if conv_result.source_document_ir_path is not None:
                    conv_result.source_document_ir_path.unlink(missing_ok=True)

        renderer_meta = conv_result.renderer_metadata
        persisted_ok = True
        persisted_error: str | None = None
        try:
            validate_persisted_renderer_content(document_ir, word_bytes, renderer_meta)
        except Exception as exc:
            persisted_ok = False
            persisted_error = _sanitize_error_text(f"{type(exc).__name__}: {exc}")

        table_evidence = renderer_meta.get("table_evidence") or {}
        table_counts = table_evidence.get("counts") or {}
        blocker_codes: Counter[str] = Counter()
        content_table_indices: set[int] = set()
        for tbl_item in table_evidence.get("tables") or []:
            for output in tbl_item.get("outputs") or []:
                actual = output.get("actual") or {}
                if isinstance(actual.get("table_index"), int):
                    content_table_indices.add(actual["table_index"])
            for flag in tbl_item.get("flags") or []:
                if isinstance(flag, dict) and flag.get("severity") == "blocker" and flag.get("code"):
                    blocker_codes[str(flag["code"])] += 1
        # 回退检查表观测索引（当 table_evidence 不可用或无 outputs 时）
        if not content_table_indices:
            for obs in (conv_result.docx_quality or {}).get("table_observations") or []:
                if isinstance(obs, dict) and isinstance(obs.get("table_index"), int):
                    content_table_indices.add(obs["table_index"])

        render_plan = renderer_meta.get("render_plan") or {}
        has_toc_title_decision = any(
            policy.get("mode") == "toc_title"
            for decision in (render_plan.get("decisions") or [])
            for policy in (decision.get("text_policies") or [])
        )
        xml_stats = _inspect_docx_xml(
            word_bytes,
            content_table_indices=content_table_indices,
            has_toc_title_decision=has_toc_title_decision,
            layout_strategy=layout_strategy,
            renderer_metadata=renderer_meta,
            document_ir=document_ir,
        )

        has_premerged_tables = any(
            frag.upstream_coverage is not None
            and frag.upstream_coverage.schema_version in {
                "mineru-premerged-table-coverage/v1",
                "mineru-premerged-table-coverage/v2",
            }
            for group in document_ir.metadata.logical_table_groups
            for frag in group.fragments
        )
        mineru_input_format = (
            "legacy"
            if sample.detected_format == "legacy"
            else ("v2_premerged" if has_premerged_tables else "v2")
        )
        image_downscaled_count = sum(
            1
            for block in document_ir.blocks
            if block.type == "image" and block.metadata.get("mineru_asset_downscaled_from") is not None
        )

        body_blocks = [block for block in document_ir.blocks if is_visible_body_block(block)]
        image_blocks = [block for block in body_blocks if block.type == "image"]
        uncaptioned_images = sum(1 for block in image_blocks if not block.captions)
        caption_reasons: Counter[str] = Counter()
        for block in body_blocks:
            reconcile_meta = block.metadata.get("caption_reconciliation")
            if isinstance(reconcile_meta, dict) and reconcile_meta.get("status") == "uncertain":
                for reason in reconcile_meta.get("reasons") or []:
                    if isinstance(reason, str) and reason:
                        caption_reasons[reason] += 1

        img_summary = renderer_meta.get("image_layout_summary") or {}
        formula_summary = renderer_meta.get("formula_summary") or {}
        missing_tex = _extract_missing_tex_commands(document_ir, renderer_meta.get("formula_report"))
        cover_roles = sorted(set(detect_cover_style_blocks(document_ir).values())) if allow_missing_notices else []

        return {
            "entry_id": entry_id,
            "sample_id": sample.sample_id,
            "kind": sample.kind,
            "mineru_input_format": mineru_input_format,
            "has_layout_json": sample.has_layout_json,
            "has_premerged_tables": has_premerged_tables,
            "mode": mode,
            "table_context_mode": effective_table_context_mode,
            "translation_provider": translation_provider_label,
            "has_source_pdf": has_source_pdf,
            "docx_relpath": docx_relpath,
            "persisted_ok": persisted_ok,
            "physical_ok": xml_stats["physical_ok"],
            "physical_checks": xml_stats["physical_checks"],
            "physical_failures": xml_stats["physical_failures"],
            "error": persisted_error,
            "elapsed_sec": round(time.perf_counter() - started, 3),
            "pages": conv_result.pages,
            "blocks": conv_result.blocks,
            "sections": xml_stats["sections"],
            "two_col_sections": xml_stats["two_col_sections"],
            "column_breaks": xml_stats["column_breaks"],
            "landscape_sections": xml_stats["landscape_sections"],
            "wide_table_landscape_sections": xml_stats["wide_table_landscape_sections"],
            "table_count": int(renderer_meta.get("table_count") or 0),
            "table_placeholders": int(renderer_meta.get("table_placeholder_count") or 0),
            "table_status": table_evidence.get("status"),
            "table_blockers": int(table_counts.get("blocker_count") or 0),
            "table_blocker_codes": dict(sorted(blocker_codes.items(), key=lambda pair: (-pair[1], pair[0]))),
            "tbl_header_count": xml_stats["tbl_header_count"],
            "tbl_header_eligible_count": xml_stats["tbl_header_eligible_count"],
            "missing_notice_tables": len(missing_notice_table_block_ids(document_ir)),
            "editable_transcript_tables": xml_stats["editable_transcript_tables"],
            "image_count": len(image_blocks),
            "img_groups": int(img_summary.get("accepted_group_count") or 0),
            "img_singles": int(img_summary.get("single_image_count") or 0),
            "image_downscaled_count": image_downscaled_count,
            "layout_tbl_alignments": xml_stats["layout_tbl_alignments"],
            "uncaptioned_images": uncaptioned_images,
            "caption_uncertain_reasons": dict(sorted(caption_reasons.items(), key=lambda pair: (-pair[1], pair[0]))),
            "missing_notice_images": len(missing_notice_image_block_ids(document_ir)),
            "omml_count": int(formula_summary.get("omml_count") or 0),
            "formula_fallbacks": int(formula_summary.get("fallback_count") or 0),
            "formula_fallback_reasons": dict(sorted((formula_summary.get("reason_counts") or {}).items())),
            "missing_tex_commands": missing_tex,
            "empty_paragraphs": xml_stats["empty_paragraphs"],
            "heading_counts": xml_stats["heading_counts"],
            "toc_heading_style_ok": xml_stats["toc_heading_style_ok"],
            "cover_roles": cover_roles,
        }
    except Exception as exc:
        return {
            "entry_id": entry_id,
            "sample_id": sample.sample_id,
            "kind": sample.kind,
            "mineru_input_format": sample.detected_format,
            "has_layout_json": sample.has_layout_json,
            "has_premerged_tables": False,
            "mode": mode,
            "table_context_mode": effective_table_context_mode,
            "translation_provider": translation_provider_label,
            "has_source_pdf": has_source_pdf,
            "docx_relpath": None,
            "persisted_ok": False,
            "physical_ok": False,
            "physical_checks": {name: False for name in PHYSICAL_CHECK_NAMES},
            "physical_failures": [f"conversion_error:{type(exc).__name__}"],
            "error": _sanitize_error_text(f"{type(exc).__name__}: {exc}"),
            "elapsed_sec": round(time.perf_counter() - started, 3),
            "pages": 0,
            "blocks": 0,
            "sections": 0,
            "two_col_sections": 0,
            "column_breaks": 0,
            "landscape_sections": 0,
            "wide_table_landscape_sections": 0,
            "table_count": 0,
            "table_placeholders": 0,
            "table_status": "error",
            "table_blockers": 0,
            "table_blocker_codes": {},
            "tbl_header_count": 0,
            "tbl_header_eligible_count": 0,
            "missing_notice_tables": 0,
            "editable_transcript_tables": 0,
            "image_count": 0,
            "img_groups": 0,
            "img_singles": 0,
            "image_downscaled_count": 0,
            "layout_tbl_alignments": {},
            "uncaptioned_images": 0,
            "caption_uncertain_reasons": {},
            "missing_notice_images": 0,
            "omml_count": 0,
            "formula_fallbacks": 0,
            "formula_fallback_reasons": {},
            "missing_tex_commands": {},
            "empty_paragraphs": 0,
            "heading_counts": {"H1": 0, "H2": 0, "H3": 0},
            "toc_heading_style_ok": None,
            "cover_roles": [],
        }


def _top_counter_items(counter: Counter[str], limit: int = 20) -> list[dict[str, Any]]:
    return [
        {"key": key, "count": count}
        for key, count in sorted(counter.items(), key=lambda pair: (-pair[1], pair[0]))[:limit]
    ]


def _sample_diff_key(item: dict[str, Any]) -> str:
    """稳定基线对比键：单直转模式兼容原 sample_id，多/翻译模式使用 sample_id::mode。"""
    entry_id = item.get("entry_id")
    if isinstance(entry_id, str) and entry_id:
        return entry_id
    sample_id = str(item["sample_id"])
    mode = item.get("mode")
    if not mode or mode == "direct":
        return sample_id
    return f"{sample_id}::{mode}"


def build_corpus_summary(
    *,
    corpus_label: str,
    layout_strategy: str,
    samples: list[dict[str, Any]],
    modes: tuple[str, ...] = ("direct",),
    table_context_mode: TableContextMode | None = None,
) -> dict[str, Any]:
    """汇总全部样本指标与跨样本共性异常 Top 榜。"""
    missing_tex_agg: Counter[str] = Counter()
    blocker_code_agg: Counter[str] = Counter()
    caption_reason_agg: Counter[str] = Counter()
    formula_reason_agg: Counter[str] = Counter()
    physical_failure_agg: Counter[str] = Counter()
    format_counts: Counter[str] = Counter()
    for item in samples:
        missing_tex_agg.update(item.get("missing_tex_commands") or {})
        blocker_code_agg.update(item.get("table_blocker_codes") or {})
        caption_reason_agg.update(item.get("caption_uncertain_reasons") or {})
        formula_reason_agg.update(item.get("formula_fallback_reasons") or {})
        for fail in item.get("physical_failures") or ():
            code = str(fail).split(":", 1)[0]
            if code:
                physical_failure_agg[code] += 1
        fmt = str(item.get("mineru_input_format") or "v2")
        format_counts[fmt] += 1

    passed_count = sum(1 for item in samples if item.get("persisted_ok"))
    physical_passed_count = sum(1 for item in samples if item.get("physical_ok", True))
    total_tbl_hdr = sum(int(item.get("tbl_header_count") or 0) for item in samples)
    total_tbl_elig = sum(int(item.get("tbl_header_eligible_count") or 0) for item in samples)
    has_translation = any(mode != "direct" for mode in modes)
    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "corpus_label": corpus_label,
        "layout_strategy": layout_strategy,
        "modes": list(modes),
        "table_context_mode": table_context_mode if has_translation else None,
        "translation_provider": "offline_deterministic" if has_translation else None,
        "totals": {
            "sample_count": len(samples),
            "persisted_passed": passed_count,
            "persisted_failed": len(samples) - passed_count,
            "physical_passed": physical_passed_count,
            "physical_failed": len(samples) - physical_passed_count,
            "format_counts": {
                "v2": int(format_counts.get("v2", 0)),
                "legacy": int(format_counts.get("legacy", 0)),
                "v2_premerged": int(format_counts.get("v2_premerged", 0)),
            },
            "column_breaks": sum(int(item.get("column_breaks") or 0) for item in samples),
            "wide_table_landscape_sections": sum(int(item.get("wide_table_landscape_sections") or 0) for item in samples),
            "table_count": sum(int(item.get("table_count") or 0) for item in samples),
            "table_placeholders": sum(int(item.get("table_placeholders") or 0) for item in samples),
            "table_blockers": sum(int(item.get("table_blockers") or 0) for item in samples),
            "tbl_header_count": total_tbl_hdr,
            "tbl_header_eligible_count": total_tbl_elig,
            "tbl_header_ratio": round(total_tbl_hdr / total_tbl_elig, 4) if total_tbl_elig else None,
            "missing_notice_tables": sum(int(item.get("missing_notice_tables") or 0) for item in samples),
            "editable_transcript_tables": sum(int(item.get("editable_transcript_tables") or 0) for item in samples),
            "image_count": sum(int(item.get("image_count") or 0) for item in samples),
            "img_groups": sum(int(item.get("img_groups") or 0) for item in samples),
            "image_downscaled_count": sum(int(item.get("image_downscaled_count") or 0) for item in samples),
            "uncaptioned_images": sum(int(item.get("uncaptioned_images") or 0) for item in samples),
            "missing_notice_images": sum(int(item.get("missing_notice_images") or 0) for item in samples),
            "omml_count": sum(int(item.get("omml_count") or 0) for item in samples),
            "formula_fallbacks": sum(int(item.get("formula_fallbacks") or 0) for item in samples),
            "empty_paragraphs": sum(int(item.get("empty_paragraphs") or 0) for item in samples),
        },
        "top_issues": {
            "missing_tex_commands": _top_counter_items(missing_tex_agg),
            "table_blocker_codes": _top_counter_items(blocker_code_agg),
            "caption_uncertain_reasons": _top_counter_items(caption_reason_agg),
            "formula_fallback_reasons": _top_counter_items(formula_reason_agg),
            "physical_failures": _top_counter_items(physical_failure_agg),
        },
        "samples": samples,
    }


def _tbl_header_ratio(sample: dict[str, Any]) -> float | None:
    elig = int(sample.get("tbl_header_eligible_count") or 0)
    if elig <= 0:
        return None
    return int(sample.get("tbl_header_count") or 0) / elig


def compute_baseline_diff(
    current_summary: dict[str, Any],
    baseline_summary: dict[str, Any],
) -> dict[str, Any]:
    """对同名样本比较当前巡检与历史基线，区分阻断级退化、质量级退化与改善项（向后兼容旧版基线）。"""
    if baseline_summary.get("schema_version") != AUDIT_SCHEMA_VERSION:
        raise ValueError(f"基线文件 schema_version 不兼容: {baseline_summary.get('schema_version')}")

    cur_by_id = {_sample_diff_key(item): item for item in current_summary.get("samples") or []}
    base_by_id = {_sample_diff_key(item): item for item in baseline_summary.get("samples") or []}

    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    matched_samples = sorted(set(cur_by_id) & set(base_by_id))
    new_samples = sorted(set(cur_by_id) - set(base_by_id))
    missing_samples = sorted(set(base_by_id) - set(cur_by_id))
    current_is_strict_single_col = (
        current_summary.get("layout_strategy") == STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY
    )

    lower_is_better_metrics: tuple[tuple[str, str], ...] = (
        ("table_placeholders", "blocking"),
        ("table_blockers", "blocking"),
        ("missing_notice_tables", "blocking"),
        ("missing_notice_images", "blocking"),
        ("formula_fallbacks", "quality"),
        ("empty_paragraphs", "quality"),
        ("uncaptioned_images", "quality"),
    )
    optional_lower_is_better_metrics: list[tuple[str, str]] = [
        ("column_breaks", "blocking"),
        ("editable_transcript_tables", "quality"),
    ]
    if current_is_strict_single_col:
        optional_lower_is_better_metrics.append(("two_col_sections", "blocking"))

    for sample_id in matched_samples:
        cur = cur_by_id[sample_id]
        base = base_by_id[sample_id]

        cur_ok = bool(cur.get("persisted_ok"))
        base_ok = bool(base.get("persisted_ok"))
        if base_ok and not cur_ok:
            regressions.append({
                "sample_id": sample_id,
                "metric": "persisted_ok",
                "severity": "blocking",
                "baseline": base_ok,
                "current": cur_ok,
            })
        elif not base_ok and cur_ok:
            improvements.append({
                "sample_id": sample_id,
                "metric": "persisted_ok",
                "baseline": base_ok,
                "current": cur_ok,
            })

        if "physical_ok" in base and "physical_ok" in cur:
            cur_phys = bool(cur.get("physical_ok"))
            base_phys = bool(base.get("physical_ok"))
            if base_phys and not cur_phys:
                regressions.append({
                    "sample_id": sample_id,
                    "metric": "physical_ok",
                    "severity": "blocking",
                    "baseline": base_phys,
                    "current": cur_phys,
                })
            elif not base_phys and cur_phys:
                improvements.append({
                    "sample_id": sample_id,
                    "metric": "physical_ok",
                    "baseline": base_phys,
                    "current": cur_phys,
                })

        for metric, severity in lower_is_better_metrics:
            cur_val = int(cur.get(metric) or 0)
            base_val = int(base.get(metric) or 0)
            if cur_val > base_val:
                regressions.append({
                    "sample_id": sample_id,
                    "metric": metric,
                    "severity": severity,
                    "baseline": base_val,
                    "current": cur_val,
                })
            elif cur_val < base_val:
                improvements.append({
                    "sample_id": sample_id,
                    "metric": metric,
                    "baseline": base_val,
                    "current": cur_val,
                })

        for metric, severity in optional_lower_is_better_metrics:
            if metric not in base or metric not in cur:
                continue
            cur_val = int(cur.get(metric) or 0)
            base_val = int(base.get(metric) or 0)
            if cur_val > base_val:
                regressions.append({
                    "sample_id": sample_id,
                    "metric": metric,
                    "severity": severity,
                    "baseline": base_val,
                    "current": cur_val,
                })
            elif cur_val < base_val:
                improvements.append({
                    "sample_id": sample_id,
                    "metric": metric,
                    "baseline": base_val,
                    "current": cur_val,
                })

        # tblHeader 覆盖率：仅在双方均有可重复表头的多行表时比较
        cur_ratio = _tbl_header_ratio(cur)
        base_ratio = _tbl_header_ratio(base)
        if cur_ratio is not None and base_ratio is not None:
            if cur_ratio < base_ratio - 1e-6:
                regressions.append({
                    "sample_id": sample_id,
                    "metric": "tbl_header_ratio",
                    "severity": "quality",
                    "baseline": round(base_ratio, 4),
                    "current": round(cur_ratio, 4),
                })
            elif cur_ratio > base_ratio + 1e-6:
                improvements.append({
                    "sample_id": sample_id,
                    "metric": "tbl_header_ratio",
                    "baseline": round(base_ratio, 4),
                    "current": round(cur_ratio, 4),
                })

        base_toc = base.get("toc_heading_style_ok")
        cur_toc = cur.get("toc_heading_style_ok")
        if base_toc is True and cur_toc is False:
            regressions.append({
                "sample_id": sample_id,
                "metric": "toc_heading_style_ok",
                "severity": "quality",
                "baseline": True,
                "current": False,
            })
        elif base_toc is False and cur_toc is True:
            improvements.append({
                "sample_id": sample_id,
                "metric": "toc_heading_style_ok",
                "baseline": False,
                "current": True,
            })

    return {
        "matched_samples": matched_samples,
        "regressions": regressions,
        "improvements": improvements,
        "new_samples": new_samples,
        "missing_samples": missing_samples,
    }


def evaluate_audit_gate(
    summary: dict[str, Any],
    diff: dict[str, Any] | None,
    *,
    strict: bool,
    fail_on_regression: bool,
    filtered: bool,
) -> list[dict[str, Any]]:
    """计算严格本地验收与回归门禁失败项，防止零样本、空交集、缺基线或新增失败样本误返回 0。"""
    if not strict and not fail_on_regression:
        return []
    totals = summary.get("totals") or {}
    sample_count = int(totals.get("sample_count") or 0)
    persisted_failed = int(totals.get("persisted_failed") or 0)
    failures: list[dict[str, Any]] = []

    if sample_count == 0:
        failures.append({
            "code": "empty_sample_set",
            "message": "巡检样本数为 0，无法证明验收通过。",
            "samples": [],
        })
    if persisted_failed > 0:
        failed_ids = [
            _sample_diff_key(item)
            for item in (summary.get("samples") or [])
            if not item.get("persisted_ok") and "sample_id" in item
        ]
        failures.append({
            "code": "persisted_verification_failed",
            "message": f"存在 {persisted_failed} 个持久化验真失败的样本。",
            "samples": failed_ids,
        })
    physical_failed_ids = [
        _sample_diff_key(item)
        for item in (summary.get("samples") or [])
        if item.get("physical_ok") is False and "sample_id" in item
    ]
    if physical_failed_ids:
        failures.append({
            "code": "physical_audit_failed",
            "message": f"存在 {len(physical_failed_ids)} 个 DOCX 实物 XML 校验失败的样本。",
            "samples": physical_failed_ids,
        })
    if diff is not None:
        matched_samples = list(diff.get("matched_samples") or [])
        missing_samples = list(diff.get("missing_samples") or [])
        regressions = list(diff.get("regressions") or [])
        if len(matched_samples) == 0:
            failures.append({
                "code": "empty_baseline_overlap",
                "message": "当前巡检样本与基线样本交集为空，基线对比无效。",
                "samples": missing_samples,
            })
        if missing_samples and (strict or (fail_on_regression and not filtered)):
            failures.append({
                "code": "missing_baseline_samples",
                "message": f"缺失 {len(missing_samples)} 个基线样本。",
                "samples": missing_samples,
            })
        if regressions:
            reg_ids = sorted({str(item["sample_id"]) for item in regressions if "sample_id" in item})
            failures.append({
                "code": "baseline_regression",
                "message": f"发现 {len(regressions)} 项基线指标退化。",
                "samples": reg_ids,
            })
    return failures


def _atomic_write_text(target: Path, content: str) -> None:
    """在同一目录下通过临时文件与 os.replace 原子落盘，避免中断写坏既有基线。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def render_markdown_report(
    summary: dict[str, Any],
    *,
    diff: dict[str, Any] | None = None,
    gate_enabled: bool = False,
    gate_failures: list[dict[str, Any]] | None = None,
    baseline_write_status: str | None = None,
) -> str:
    """生成人类可读的 Markdown 巡检报告与基线回归 Diff 摘要。"""
    totals = summary["totals"]
    fmt_counts = totals.get("format_counts") or {}
    modes = summary.get("modes") or ["direct"]
    mode_desc = ", ".join(f"`{m}`" for m in modes)
    tcm = summary.get("table_context_mode")
    provider_label = summary.get("translation_provider")
    lines: list[str] = [
        f"# 多品牌样本离线巡检报告（{summary['corpus_label']}）",
        "",
        f"- 布局策略：`{summary['layout_strategy']}`",
        f"- 巡检模式：{mode_desc}"
        + (f"（表格上下文：`{tcm}`，翻译替身：`{provider_label}`，仅用于离线结构与链路校验，不等同真实模型翻译质量）" if provider_label else ""),
        f"- 样本总数：`{totals['sample_count']}`（持久化验真通过 `{totals['persisted_passed']}` / 失败 `{totals['persisted_failed']}`；DOCX 实物 9 项校验通过 `{totals.get('physical_passed', totals['persisted_passed'])}` / 失败 `{totals.get('physical_failed', 0)}`）",
        f"- MinerU 来源分布：`v2={fmt_counts.get('v2', 0)}`、`legacy={fmt_counts.get('legacy', 0)}`、`v2_premerged={fmt_counts.get('v2_premerged', 0)}`",
        f"- 表格总览：内容表 `{totals['table_count']}`，非编辑占位 `{totals['table_placeholders']}`，可编辑转录 `{totals.get('editable_transcript_tables', 0)}`，表格阻塞 `{totals['table_blockers']}`，`tblHeader` `{totals['tbl_header_count']}/{totals['tbl_header_eligible_count']}`，宽表横向节 `{totals.get('wide_table_landscape_sections', 0)}`",
        f"- 图片与公式：图片 `{totals['image_count']}`（并排组 `{totals['img_groups']}`，超预算缩放 `{totals.get('image_downscaled_count', 0)}`，无图注 `{totals['uncaptioned_images']}`），OMML 公式 `{totals['omml_count']}`，公式降级 `{totals['formula_fallbacks']}`，断栏 `{totals.get('column_breaks', 0)}`，可见空段落 `{totals['empty_paragraphs']}`",
        "",
        "## 1. 逐样本指标明细",
        "",
        "| 样本 | 格式 | 模式 | 验真 | 实物 | PDF | 节(双栏/断栏/横) | 表格(占位/转录/阻塞) | tblHeader | 图(组/无注) | 公式(OMML/降级) | 空段 | H1/H2/H3 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for item in summary["samples"]:
        h = item.get("heading_counts") or {}
        ok_mark = "PASS" if item.get("persisted_ok") else "FAIL"
        phys_mark = "PASS" if item.get("physical_ok", True) else "FAIL"
        pdf_mark = "Y" if item.get("has_source_pdf") else "N"
        lines.append(
            f"| `{item['sample_id']}` | `{item.get('mineru_input_format', 'v2')}` | `{item.get('mode', 'direct')}` | {ok_mark} | {phys_mark} | {pdf_mark} "
            f"| {item['sections']}({item['two_col_sections']}/{item.get('column_breaks', 0)}/{item['landscape_sections']}) "
            f"| {item['table_count']}({item['table_placeholders']}/{item.get('editable_transcript_tables', 0)}/{item['table_blockers']}) "
            f"| {item['tbl_header_count']}/{item['tbl_header_eligible_count']} "
            f"| {item['image_count']}({item['img_groups']}/{item['uncaptioned_images']}) "
            f"| {item['omml_count']}/{item['formula_fallbacks']} "
            f"| {item['empty_paragraphs']} "
            f"| {h.get('H1', 0)}/{h.get('H2', 0)}/{h.get('H3', 0)} |"
        )

    top = summary["top_issues"]
    lines.extend(["", "## 2. 跨样本共性异常 Top 聚合", ""])
    sections = (
        ("缺失 LaTeX 命令 Top 榜", top.get("missing_tex_commands") or []),
        ("表格阻塞码 Top 榜", top.get("table_blocker_codes") or []),
        ("图注歧义原因 Top 榜", top.get("caption_uncertain_reasons") or []),
        ("公式降级原因 Top 榜", top.get("formula_fallback_reasons") or []),
        ("DOCX 实物校验失败码 Top 榜", top.get("physical_failures") or []),
    )
    for title, items in sections:
        lines.append(f"### {title}")
        if not items:
            lines.append("- 无")
        else:
            for entry in items:
                lines.append(f"- `{entry['key']}`: {entry['count']}")
        lines.append("")

    if diff is not None:
        lines.extend(["## 3. 基线回归 Diff", ""])
        lines.append(f"- 基线匹配样本数：`{len(diff.get('matched_samples') or [])}`")
        lines.append(f"- 退化项：`{len(diff['regressions'])}`")
        lines.append(f"- 改善项：`{len(diff['improvements'])}`")
        lines.append(f"- 新增样本：`{len(diff['new_samples'])}`")
        lines.append(f"- 缺失样本：`{len(diff['missing_samples'])}`")
        lines.append("")
        if diff["regressions"]:
            lines.append("### 退化明细")
            for reg in diff["regressions"]:
                lines.append(
                    f"- [{reg['severity']}] `{reg['sample_id']}` `{reg['metric']}`: `{reg['baseline']}` -> `{reg['current']}`"
                )
            lines.append("")
        if diff["improvements"]:
            lines.append("### 改善明细")
            for imp in diff["improvements"]:
                lines.append(
                    f"- `{imp['sample_id']}` `{imp['metric']}`: `{imp['baseline']}` -> `{imp['current']}`"
                )
            lines.append("")

    if gate_enabled:
        lines.extend(["## 4. 严格验收门禁", ""])
        if gate_failures:
            lines.append(f"- 验收门禁：FAIL（共 `{len(gate_failures)}` 项失败原因）")
            for failure in gate_failures:
                affected = failure.get("samples") or []
                suffix = f"（涉及：{', '.join(f'`{s}`' for s in affected)}）" if affected else ""
                lines.append(f"- [`{failure['code']}`] {failure['message']}{suffix}")
        else:
            lines.append("- 验收门禁：PASS")
        if baseline_write_status == "skipped_gate_failed":
            lines.append(
                "- 基线写入：已跳过（严格门禁未通过，原基线文件未修改；如确需保存失败基线请显式传入 `--force-write-failing-baseline`）"
            )
        elif baseline_write_status == "forced_on_gate_failure":
            lines.append("- 基线写入：已按 `--force-write-failing-baseline` 强制覆写（注意：本次门禁未通过）")
        elif baseline_write_status == "written":
            lines.append("- 基线写入：已原子更新")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def run_corpus_audit(
    *,
    corpus_dir: Path,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    layout_strategy: str = STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
    modes: tuple[str, ...] = ("direct",),
    table_context_mode: TableContextMode = "best_effort",
    baseline_path: Path | None = None,
    write_baseline_path: Path | None = None,
    filters: tuple[str, ...] = (),
    write_docx: bool = True,
    strict: bool = False,
    fail_on_regression: bool = False,
    force_write_failing_baseline: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
    """执行目录级巡检、写出 summary.json/report.md，并在门禁通过时原子写出基线。"""
    resolved_strategy = normalize_layout_strategy(layout_strategy)
    resolved_modes = normalize_audit_modes(modes)
    if table_context_mode not in SUPPORTED_TABLE_CONTEXT_MODES:
        raise ValueError(f"不支持的 table_context_mode: {table_context_mode}")
    resolved_corpus = corpus_dir.expanduser().resolve()
    resolved_output = output_dir.expanduser().resolve()
    resolved_output.mkdir(parents=True, exist_ok=True)

    discovered = discover_corpus_samples(resolved_corpus, filters=filters)
    multi_mode = len(resolved_modes) > 1
    sample_reports = [
        audit_single_sample(
            sample,
            output_dir=resolved_output,
            layout_strategy=resolved_strategy,
            mode=mode,
            table_context_mode=table_context_mode,
            multi_mode=multi_mode,
            write_docx=write_docx,
        )
        for sample in discovered
        for mode in resolved_modes
    ]
    summary = build_corpus_summary(
        corpus_label=resolved_corpus.name or "corpus",
        layout_strategy=resolved_strategy,
        samples=sample_reports,
        modes=resolved_modes,
        table_context_mode=table_context_mode,
    )

    diff: dict[str, Any] | None = None
    if baseline_path is not None:
        baseline_payload = json.loads(baseline_path.expanduser().resolve().read_text(encoding="utf-8"))
        diff = compute_baseline_diff(summary, baseline_payload)

    # 写出基线默认隐式启用严格验收门禁，避免把零样本、验真失败或退化结果误覆写为新基线。
    effective_strict = bool(strict or (write_baseline_path is not None))
    gate_enabled = bool(effective_strict or fail_on_regression)
    gate_failures = (
        evaluate_audit_gate(
            summary,
            diff,
            strict=effective_strict,
            fail_on_regression=fail_on_regression,
            filtered=bool(filters),
        )
        if gate_enabled
        else None
    )

    baseline_write_status: str | None = None
    if write_baseline_path is not None:
        if not gate_failures:
            baseline_write_status = "written"
        elif force_write_failing_baseline:
            baseline_write_status = "forced_on_gate_failure"
        else:
            baseline_write_status = "skipped_gate_failed"

    report_md = render_markdown_report(
        summary,
        diff=diff,
        gate_enabled=gate_enabled,
        gate_failures=gate_failures,
        baseline_write_status=baseline_write_status,
    )
    summary_payload = {
        **summary,
        **({"diff": diff} if diff is not None else {}),
        **({"gate_failures": gate_failures} if gate_enabled else {}),
        **({"baseline_write": {"status": baseline_write_status}} if baseline_write_status is not None else {}),
    }
    (resolved_output / "summary.json").write_text(
        json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (resolved_output / "report.md").write_text(report_md, encoding="utf-8")

    if write_baseline_path is not None and baseline_write_status in {"written", "forced_on_gate_failure"}:
        target_baseline = write_baseline_path.expanduser().resolve()
        _atomic_write_text(
            target_baseline,
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        )
    return summary, diff, report_md


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="仓外多品牌 MinerU 样本目录一键离线巡检与基线回归 Diff 工具",
    )
    parser.add_argument("--corpus-dir", required=True, help="本地样本根目录（递归发现解压目录与 .zip 包）")
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="巡检输出目录（默认 tests/tmp/corpus_audit）",
    )
    parser.add_argument(
        "--layout-strategy",
        default=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
        choices=(
            STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            SINGLE_COLUMN_LAYOUT_STRATEGY,
            LEGACY_LAYOUT_STRATEGY,
        ),
        help="渲染布局策略（默认 strict_single_column/v1）",
    )
    parser.add_argument(
        "--mode",
        action="append",
        default=[],
        choices=(*ALL_AUDIT_MODES, "all"),
        help="巡检转换模式（可重复传入，默认 direct；all 展开为 direct + 四种离线翻译方向）",
    )
    parser.add_argument(
        "--table-context-mode",
        default="best_effort",
        choices=SUPPORTED_TABLE_CONTEXT_MODES,
        help="翻译模式下的表格上下文策略（默认 best_effort，仅翻译模式生效）",
    )
    parser.add_argument("--baseline", default=None, help="历史基线 summary.json 路径，开启回归 Diff")
    parser.add_argument(
        "--write-baseline",
        default=None,
        help="将本次巡检汇总原子另存为基线 JSON 路径（默认隐式启用严格验收，门禁未通过时拒绝覆写）",
    )
    parser.add_argument(
        "--force-write-failing-baseline",
        action="store_true",
        help="与 --write-baseline 配合使用，显式允许在严格门禁未通过时仍覆写基线文件（退出码仍返回 2）",
    )
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="与 --baseline 配合使用，出现零样本、空交集、未过滤缺基线样本、验真失败或退化时返回退出码 2",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="严格本地验收模式：要求样本非空且持久化验真全通过；配合 --baseline 时额外要求全量基线匹配且零退化",
    )
    parser.add_argument(
        "--filter",
        action="append",
        default=[],
        help="仅巡检相对样本名包含该子串的样本（可重复传入）",
    )
    parser.add_argument(
        "--no-write-docx",
        action="store_true",
        help="仅输出 summary.json 与 report.md，不保留各样本 .docx 产物",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.fail_on_regression and not args.baseline:
        print("错误：--fail-on-regression 必须与 --baseline 配合使用。", file=sys.stderr)
        return 1
    if args.force_write_failing_baseline and not args.write_baseline:
        print("错误：--force-write-failing-baseline 必须与 --write-baseline 配合使用。", file=sys.stderr)
        return 1
    filters = tuple(args.filter or ())
    modes = normalize_audit_modes(args.mode)
    write_baseline_path = Path(args.write_baseline) if args.write_baseline else None
    effective_strict = bool(args.strict or (write_baseline_path is not None))
    summary, diff, report_md = run_corpus_audit(
        corpus_dir=Path(args.corpus_dir),
        output_dir=Path(args.output_dir),
        layout_strategy=args.layout_strategy,
        modes=modes,
        table_context_mode=args.table_context_mode,
        baseline_path=Path(args.baseline) if args.baseline else None,
        write_baseline_path=write_baseline_path,
        filters=filters,
        write_docx=not args.no_write_docx,
        strict=effective_strict,
        fail_on_regression=bool(args.fail_on_regression),
        force_write_failing_baseline=bool(args.force_write_failing_baseline),
    )
    print(report_md, end="")
    gate_failures = evaluate_audit_gate(
        summary,
        diff,
        strict=effective_strict,
        fail_on_regression=bool(args.fail_on_regression),
        filtered=bool(filters),
    )
    if gate_failures:
        print("\n严格验收/回归门禁未通过：", file=sys.stderr)
        for failure in gate_failures:
            print(f"- [{failure['code']}] {failure['message']}", file=sys.stderr)
        if write_baseline_path is not None:
            if args.force_write_failing_baseline:
                print("提示：已按 --force-write-failing-baseline 强制覆写基线文件。", file=sys.stderr)
            else:
                print("提示：已跳过基线文件写入，既有基线保持不变。", file=sys.stderr)
        return 2
    if summary["totals"]["sample_count"] == 0:
        print("\n提示：指定目录下未发现包含 content_list_v2.json 或 content_list.json 的 MinerU 样本。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
