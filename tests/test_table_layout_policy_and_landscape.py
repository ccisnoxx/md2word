"""第二批 Phase A（P2-01/P2-02/P2-03）专项回归测试：宽表横向单栏节、TableLayoutPolicy 冻结与三方验真、列宽/字号驱动行高分页。"""

from __future__ import annotations

import copy
import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Mm

from app.core.config import Settings
from app.domains.document_jobs.use_cases.access import DocumentJobAccess
from app.domains.document_jobs.use_cases.request_snapshot import DocumentJobRequestSnapshots
from app.domains.files.models import DocumentFileRecord
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.models import (
    DocumentIR,
    DocumentIRBlock,
    DocumentIRBlockLayout,
    DocumentIRMetadata,
    DocumentIRPage,
)
from app.services.renderer.layout_plan import (
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
)
from app.services.renderer.render_evidence import (
    build_renderer_evidence,
    validate_persisted_renderer_content,
)
from app.services.renderer.render_evidence_validation import ensure_renderer_integrity
from app.services.renderer.render_plan import content_hash
from app.services.renderer.table_renderer import (
    estimate_wrapped_line_count,
    plan_row_cant_split_by_layout,
)
from app.services.renderer.word_renderer import DocumentIRRenderOptions, DocumentIRWordRenderer

_W_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def _dense_table_html(columns: int, *, rows: int = 3, token_prefix: str = "VDD_CORE_REG") -> str:
    """构造指定列数的密集 Datasheet 参数表 HTML。"""
    headers = "".join(f"<th>PARAM_COL_{idx + 1}</th>" for idx in range(columns))
    body_rows = []
    for r in range(rows):
        cells = "".join(
            f"<td>{token_prefix}_{r + 1}_{c + 1}</td>" for c in range(columns)
        )
        body_rows.append(f"<tr>{cells}</tr>")
    return f"<table><tr>{headers}</tr>{''.join(body_rows)}</table>"


def _build_ir(blocks: list[DocumentIRBlock], *, job_id: str = "job_phase_a") -> DocumentIR:
    return DocumentIR(
        schema_version="document-ir/v2",
        metadata=DocumentIRMetadata(job_id=job_id, source_file_id="file_src", document_language="en"),
        pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0, metadata={"orientation": "portrait"})],
        blocks=blocks,
    )


def _body_section_elements(docx_bytes: bytes) -> list[tuple[str, list[ET.Element]]]:
    """将 word/document.xml 正文按节切分为 [(orientation, elements), ...]，验证表题/表体/附注归属与空白节。"""
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as pkg:
        root = ET.fromstring(pkg.read("word/document.xml"))
    body = root.find("w:body", _W_NS)
    assert body is not None

    def _orient(sect_pr: ET.Element | None) -> str:
        if sect_pr is None:
            return "portrait"
        pg_sz = sect_pr.find("w:pgSz", _W_NS)
        if pg_sz is None:
            return "portrait"
        if pg_sz.get(qn("w:orient")) == "landscape":
            return "landscape"
        w = int(pg_sz.get(qn("w:w"), "0"))
        h = int(pg_sz.get(qn("w:h"), "0"))
        return "landscape" if w > h else "portrait"

    sections: list[tuple[str, list[ET.Element]]] = []
    current: list[ET.Element] = []
    for child in list(body):
        if child.tag == qn("w:sectPr"):
            sections.append((_orient(child), current))
            current = []
            continue
        current.append(child)
        if child.tag == qn("w:p"):
            sect_pr = child.find("./w:pPr/w:sectPr", _W_NS)
            if sect_pr is not None:
                sections.append((_orient(sect_pr), current))
                current = []
    return sections


def _section_texts(elements: list[ET.Element]) -> list[str]:
    texts: list[str] = []
    for el in elements:
        if el.tag == qn("w:p"):
            txt = "".join(t.text or "" for t in el.findall(".//w:t", _W_NS)).strip()
            if txt:
                texts.append(txt)
    return texts


def _tamper_document_xml(docx_bytes: bytes, mutator) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as src, zipfile.ZipFile(buf, "w") as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "word/document.xml":
                root = ET.fromstring(data)
                mutator(root)
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            dst.writestr(info, data)
    return buf.getvalue()


class TableLayoutPolicyAndLandscapeTests(unittest.TestCase):
    """覆盖 P2-01（宽表横向单栏节）、P2-02（策略冻结与三方验真）与 P2-03（列宽/字号驱动行高分页）。"""

    def test_p2_01_normal_5_and_9_column_tables_stay_portrait(self):
        five_col_html = (
            "<table><tr><th>Pin</th><th>Name</th><th>Type</th><th>Min</th><th>Max</th></tr>"
            "<tr><td>1</td><td>VIN</td><td>I</td><td>3.0</td><td>5.5</td></tr></table>"
        )
        nine_col_compact_html = (
            "<table><tr><th>#</th><th>A</th><th>B</th><th>C</th><th>D</th>"
            "<th>E</th><th>F</th><th>G</th><th>U</th></tr>"
            "<tr><td>1</td><td>2</td><td>3</td><td>4</td><td>5</td>"
            "<td>6</td><td>7</td><td>8</td><td>V</td></tr></table>"
        )
        ir = _build_ir(
            [
                DocumentIRBlock(
                    id="b_intro", type="paragraph", order=0, page_index=0, text="Overview paragraph.",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 80), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_t5", type="table", order=1, page_index=0, html=five_col_html,
                    captions=["Table 1. Five-Column Pins"],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 100, 960, 220), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_t9", type="table", order=2, page_index=0, html=nine_col_compact_html,
                    captions=["Table 2. Compact Nine-Column Values"],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 240, 960, 360), column_hint="wide"),
                ),
            ]
        )
        renderer = DocumentIRWordRenderer()
        result = renderer.render_to_result(
            ir, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                wide_table_landscape_enabled=True,
            ),
        )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        self.assertEqual(evidence["docx_quality"]["landscape_sections"], 0)
        for unit in evidence["render_plan"]["table_units"]:
            self.assertEqual(unit["layout_policy"]["page_orientation"], "portrait")
            self.assertFalse(unit["layout_policy"]["wide_table_warning"])

    def test_p2_01_14_column_dense_table_switches_to_single_column_landscape_section_and_restores_portrait(self):
        ir = _build_ir(
            [
                DocumentIRBlock(
                    id="b_before", type="paragraph", order=0, page_index=0, text="Leading portrait prose.",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 90), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_wide_14", type="table", order=1, page_index=0,
                    html=_dense_table_html(14),
                    captions=["Table 3. 14-Column Timing Matrix"],
                    footnotes=["Note 1: All timing specs tested at 25°C."],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 110, 960, 420), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_after", type="paragraph", order=2, page_index=0, text="Trailing portrait prose.",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 440, 960, 490), column_hint="wide"),
                ),
            ]
        )
        renderer = DocumentIRWordRenderer()
        result = renderer.render_to_result(
            ir, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                wide_table_landscape_enabled=True,
            ),
        )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        # 严格单栏零双栏门禁仍必须满足：无 w:cols num > 1，无 column break。
        with zipfile.ZipFile(io.BytesIO(result.content)) as pkg:
            root = ET.fromstring(pkg.read("word/document.xml"))
        for cols in root.findall(".//w:cols", _W_NS):
            self.assertEqual(cols.get(qn("w:num"), "1"), "1")
        self.assertEqual(
            [br for br in root.findall(".//w:br", _W_NS) if br.get(qn("w:type")) == "column"],
            [],
        )

        # 三节顺序：portrait -> landscape (含表题、表体、附注) -> portrait。
        sections = _body_section_elements(result.content)
        self.assertEqual([orient for orient, _ in sections], ["portrait", "landscape", "portrait"])
        self.assertIn("Leading portrait prose.", _section_texts(sections[0][1]))
        landscape_texts = _section_texts(sections[1][1])
        self.assertIn("Table 3. 14-Column Timing Matrix", landscape_texts)
        self.assertIn("Note 1: All timing specs tested at 25°C.", landscape_texts)
        self.assertEqual(sum(1 for el in sections[1][1] if el.tag == qn("w:tbl")), 1)
        self.assertIn("Trailing portrait prose.", _section_texts(sections[2][1]))

        # 页眉页脚继承（is_linked_to_previous=True）。
        doc = Document(io.BytesIO(result.content))
        self.assertEqual(len(doc.sections), 3)
        for sec in doc.sections[1:]:
            self.assertTrue(sec.header.is_linked_to_previous)
            self.assertTrue(sec.footer.is_linked_to_previous)

        policy = evidence["render_plan"]["table_units"][0]["layout_policy"]
        self.assertEqual(policy["page_orientation"], "landscape")
        self.assertEqual(policy["cell_margin_dxa"], 40)
        self.assertIsNone(policy["font_size_pt"])
        self.assertTrue(evidence["render_plan"]["wide_table_landscape_enabled"])

    def test_p2_01_first_block_and_last_block_wide_tables_produce_zero_blank_pages(self):
        # 仅首块即为宽表、末块也为宽表（单表文档），应原地设置首节为横向，且总节数 == 1（无前导/尾部空白节）。
        single_wide_ir = _build_ir(
            [
                DocumentIRBlock(
                    id="b_only_wide", type="table", order=0, page_index=0,
                    html=_dense_table_html(14),
                    captions=["Table 1. Standalone Wide Table"],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 400), column_hint="wide"),
                ),
            ]
        )
        renderer = DocumentIRWordRenderer()
        res_single = renderer.render_to_result(
            single_wide_ir, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                wide_table_landscape_enabled=True,
            ),
        )
        ev_single = build_renderer_evidence(single_wide_ir, res_single.content, render_result=res_single)
        ensure_renderer_integrity(ev_single)
        validate_persisted_renderer_content(single_wide_ir, res_single.content, ev_single)
        sections_single = _body_section_elements(res_single.content)
        self.assertEqual([orient for orient, _ in sections_single], ["landscape"])
        self.assertEqual(sum(1 for el in sections_single[0][1] if el.tag == qn("w:tbl")), 1)

        # 首块宽表 + 后接正文：应仅 2 节 [landscape, portrait]，无空首页。
        first_wide_ir = _build_ir(
            [
                DocumentIRBlock(
                    id="b_first_wide", type="table", order=0, page_index=0,
                    html=_dense_table_html(14),
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 400), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_tail", type="paragraph", order=1, page_index=0, text="Follow-up notes.",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 420, 960, 480), column_hint="wide"),
                ),
            ]
        )
        res_first = renderer.render_to_result(
            first_wide_ir, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                wide_table_landscape_enabled=True,
            ),
        )
        ev_first = build_renderer_evidence(first_wide_ir, res_first.content, render_result=res_first)
        ensure_renderer_integrity(ev_first)
        validate_persisted_renderer_content(first_wide_ir, res_first.content, ev_first)
        self.assertEqual([orient for orient, _ in _body_section_elements(res_first.content)], ["landscape", "portrait"])

    def test_p2_01_20_column_extreme_wide_table_emits_non_blocking_warning(self):
        ir = _build_ir(
            [
                DocumentIRBlock(
                    id="b_wide_20", type="table", order=0, page_index=0,
                    html=_dense_table_html(20, token_prefix="LONG_REGISTER_FIELD"),
                    captions=["Table 4. 20-Column Register Map"],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 500), column_hint="wide"),
                ),
            ]
        )
        renderer = DocumentIRWordRenderer()
        with tempfile.TemporaryDirectory() as directory:
            cfg_path = Path(directory) / "config.yaml"
            cfg_path.write_text(
                "schema_version: template-config/v1\ntable_content:\n  font_size: 9.0\n  min_font_size: 7.0\n",
                encoding="utf-8",
            )
            result = renderer.render_to_result(
                ir,
                template_path=None,
                config_path=cfg_path,
                image_loader=lambda _a: None,
                options=DocumentIRRenderOptions(
                    layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                    wide_table_landscape_enabled=True,
                ),
            )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        policy = evidence["render_plan"]["table_units"][0]["layout_policy"]
        self.assertEqual(policy["page_orientation"], "landscape")
        self.assertTrue(policy["wide_table_warning"])
        self.assertEqual(policy["cell_margin_dxa"], 40)
        self.assertEqual(policy["font_size_pt"], 7.0)
        self.assertIn("table_wide_exceeds_landscape", evidence["table_rendering"]["warning_flags"])
        self.assertEqual(evidence["table_rendering"]["blocking_quality_flags"], [])

    def test_p2_01_strategy_and_flag_isolation_and_snapshot_freeze(self):
        ir = _build_ir(
            [
                DocumentIRBlock(
                    id="b_wide_14", type="table", order=0, page_index=0,
                    html=_dense_table_html(14),
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 400), column_hint="wide"),
                ),
            ]
        )
        renderer = DocumentIRWordRenderer()
        # 1) single_column_flow/v1 即使显式开启开关也保持纵向（契约隔离）。
        res_compat = renderer.render_to_result(
            ir, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(
                layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY,
                wide_table_landscape_enabled=True,
            ),
        )
        ev_compat = build_renderer_evidence(ir, res_compat.content, render_result=res_compat)
        ensure_renderer_integrity(ev_compat)
        validate_persisted_renderer_content(ir, res_compat.content, ev_compat)
        self.assertEqual(ev_compat["docx_quality"]["landscape_sections"], 0)
        self.assertEqual(ev_compat["render_plan"]["table_units"][0]["layout_policy"]["page_orientation"], "portrait")

        # 2) strict_single_column/v1 关闭开关后同样保持纵向。
        res_disabled = renderer.render_to_result(
            ir, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                wide_table_landscape_enabled=False,
            ),
        )
        ev_disabled = build_renderer_evidence(ir, res_disabled.content, render_result=res_disabled)
        ensure_renderer_integrity(ev_disabled)
        validate_persisted_renderer_content(ir, res_disabled.content, ev_disabled)
        self.assertEqual(ev_disabled["docx_quality"]["landscape_sections"], 0)
        self.assertNotIn("wide_table_landscape_enabled", ev_disabled["render_plan"])

        # 3) 任务请求快照冻结。
        dummy_file = DocumentFileRecord(
            id="file_1",
            tenant_id="tenant_1",
            company_id="company_1",
            owner_id="user_1",
            file_type="source_pdf",
            storage_provider="local_file",
            bucket="local",
            original_filename="spec.pdf",
            mime_type="application/pdf",
            object_key="uploads/spec.pdf",
            size_bytes=1234,
            checksum_sha256="sha256:" + "0" * 64,
            created_at="2026-12-01T00:00:00Z",
        )
        dummy_access = DocumentJobAccess(job_repository=None, file_repository=None, file_upload_service=None)
        helper_on = DocumentJobRequestSnapshots(
            settings=Settings(render_wide_table_landscape_enabled=True),
            template_read_service=None,
            term_version_service=None,
            job_resource_snapshot_service=None,
            access=dummy_access,
        )
        snapshot_on = helper_on.build_request_snapshot(
            dummy_file,
            mode="direct_pdf_to_word",
            document_language="en",
            template_version_id="tpl_v1",
            term_version_id=None,
            debug_full_text_enabled=False,
        )
        self.assertTrue(snapshot_on["wide_table_landscape_enabled"])
        helper_off = DocumentJobRequestSnapshots(
            settings=Settings(render_wide_table_landscape_enabled=False),
            template_read_service=None,
            term_version_service=None,
            job_resource_snapshot_service=None,
            access=dummy_access,
        )
        snapshot_off = helper_off.build_request_snapshot(
            dummy_file,
            mode="direct_pdf_to_word",
            document_language="en",
            template_version_id="tpl_v1",
            term_version_id=None,
            debug_full_text_enabled=False,
        )
        self.assertFalse(snapshot_off["wide_table_landscape_enabled"])

    def test_p2_02_layout_policy_synced_with_decision_rejects_tampering_and_keeps_legacy_compatible(self):
        ir = _build_ir(
            [
                DocumentIRBlock(
                    id="b_wide_14", type="table", order=0, page_index=0,
                    html=_dense_table_html(14),
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 400), column_hint="wide"),
                ),
            ]
        )
        renderer = DocumentIRWordRenderer()
        result = renderer.render_to_result(
            ir, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                wide_table_landscape_enabled=True,
            ),
        )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        # RenderDecisionV2.table_policy 与 RenderPlanV2.table_units[].layout_policy 保持同源同步。
        unit_policy = evidence["render_plan"]["table_units"][0]["layout_policy"]
        table_decision = next(d for d in evidence["render_plan"]["decisions"] if d["block_id"] == "b_wide_14")
        self.assertEqual(table_decision["table_policy"]["width_strategy"], unit_policy["width_strategy"])
        self.assertEqual(table_decision["table_policy"]["page_orientation"], unit_policy["page_orientation"])
        self.assertEqual(table_decision["table_policy"]["header_rows"], unit_policy["header_rows"])
        self.assertEqual(table_decision["table_policy"]["cell_margin_dxa"], unit_policy["cell_margin_dxa"])
        self.assertEqual(table_decision["table_policy"]["font_size_pt"], unit_policy["font_size_pt"])

        # 反例 1：篡改 DOCX w:gridCol 宽度必须被拒收。
        tampered_grid = _tamper_document_xml(
            result.content,
            lambda root: root.find(".//w:tblGrid/w:gridCol", _W_NS).set(qn("w:w"), "300"),
        )
        with self.assertRaises(DocumentIntegrityError):
            validate_persisted_renderer_content(ir, tampered_grid, evidence)

        # 反例 2：篡改 DOCX 表所属节方向（改为 portrait）必须被拒收。
        def _flip_orient_to_portrait(root: ET.Element) -> None:
            pg_sz = root.find(".//w:sectPr/w:pgSz", _W_NS)
            assert pg_sz is not None
            w = pg_sz.get(qn("w:w"))
            h = pg_sz.get(qn("w:h"))
            pg_sz.set(qn("w:w"), h)
            pg_sz.set(qn("w:h"), w)
            if qn("w:orient") in pg_sz.attrib:
                del pg_sz.attrib[qn("w:orient")]

        tampered_orient = _tamper_document_xml(result.content, _flip_orient_to_portrait)
        with self.assertRaises(DocumentIntegrityError):
            validate_persisted_renderer_content(ir, tampered_orient, evidence)

        # 反例 3：篡改 plan 中的 layout_policy 字段（同时重算 plan_sha256 企图伪造）必须被独立重算识破。
        forged = copy.deepcopy(evidence)
        forged["render_plan"]["table_units"][0]["layout_policy"]["cell_margin_dxa"] = 60
        forged_body = {k: v for k, v in forged["render_plan"].items() if k != "plan_sha256"}
        forged["render_plan"]["plan_sha256"] = content_hash(forged_body)
        with self.assertRaises(DocumentIntegrityError):
            validate_persisted_renderer_content(ir, result.content, forged)

        # 历史兼容：模拟不含 layout_policy 的旧持久化产物（单栏纵向），重验必须保持通过。
        legacy_ir = _build_ir(
            [
                DocumentIRBlock(
                    id="b_small", type="table", order=0, page_index=0,
                    html="<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 200), column_hint="wide"),
                ),
            ]
        )
        legacy_res = renderer.render_to_result(
            legacy_ir, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(
                layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY,
                wide_table_landscape_enabled=False,
            ),
        )
        legacy_ev = build_renderer_evidence(legacy_ir, legacy_res.content, render_result=legacy_res)
        stripped = copy.deepcopy(legacy_ev)
        stripped["render_plan"]["table_units"][0].pop("layout_policy", None)
        stripped_body = {k: v for k, v in stripped["render_plan"].items() if k != "plan_sha256"}
        new_plan_sha = content_hash(stripped_body)
        old_plan_sha = stripped["render_plan"]["plan_sha256"]

        def _replace_sha(node):
            if isinstance(node, dict):
                for key, val in list(node.items()):
                    if val == old_plan_sha:
                        node[key] = new_plan_sha
                    else:
                        _replace_sha(val)
            elif isinstance(node, list):
                for item in node:
                    _replace_sha(item)

        _replace_sha(stripped)
        validated_legacy = validate_persisted_renderer_content(legacy_ir, legacy_res.content, stripped)
        self.assertNotIn("layout_policy", validated_legacy["render_plan"]["table_units"][0])

    def test_p2_03_row_cant_split_responds_to_column_width_translation_expansion_and_rowspan(self):
        # 1) 同样 ~120 字符文本：窄列（2.5 cm）折行 >= 6，宽列（12 cm）折行 < 6。
        sample_text = (
            "Output voltage accuracy is specified across full operating temperature range "
            "with nominal input supply and rated load current."
        )
        narrow_lines = estimate_wrapped_line_count(sample_text, cell_inner_width_emu=int(Mm(25)), font_size_pt=9.0)
        wide_lines = estimate_wrapped_line_count(sample_text, cell_inner_width_emu=int(Mm(120)), font_size_pt=9.0)
        self.assertGreaterEqual(narrow_lines, 6)
        self.assertLess(wide_lines, 6)

        renderer = DocumentIRWordRenderer()
        # 构造相同描述文本放在不同列宽结构里的两张表：
        # 窄列结构：6 列中第 1 列仅占极小权重（其余列填充宽 token 挤压第 1 列），对比 2 列宽列结构。
        narrow_col_html = (
            "<table><tr><th>C1</th><th>C2</th><th>C3</th><th>C4</th><th>C5</th><th>C6</th></tr>"
            f"<tr><td>{sample_text}</td>"
            "<td>LONG_SPEC_IDENTIFIER_ALPHA_01 LONG_SPEC_IDENTIFIER_ALPHA_02</td>"
            "<td>LONG_SPEC_IDENTIFIER_BETA_01 LONG_SPEC_IDENTIFIER_BETA_02</td>"
            "<td>LONG_SPEC_IDENTIFIER_GAMMA_01 LONG_SPEC_IDENTIFIER_GAMMA_02</td>"
            "<td>LONG_SPEC_IDENTIFIER_DELTA_01 LONG_SPEC_IDENTIFIER_DELTA_02</td>"
            "<td>LONG_SPEC_IDENTIFIER_EPSILON_01 LONG_SPEC_IDENTIFIER_EPSILON_02</td></tr></table>"
        )
        wide_col_html = (
            "<table><tr><th>Item</th><th>Description</th></tr>"
            f"<tr><td>VOUT</td><td>{sample_text}</td></tr></table>"
        )
        ir_narrow = _build_ir([
            DocumentIRBlock(
                id="b_n", type="table", order=0, page_index=0, html=narrow_col_html,
                layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 300), column_hint="wide"),
            )
        ])
        ir_wide = _build_ir([
            DocumentIRBlock(
                id="b_w", type="table", order=0, page_index=0, html=wide_col_html,
                layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 300), column_hint="wide"),
            )
        ])
        res_n = renderer.render_to_result(
            ir_narrow, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        res_w = renderer.render_to_result(
            ir_wide, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        ev_n = build_renderer_evidence(ir_narrow, res_n.content, render_result=res_n)
        ev_w = build_renderer_evidence(ir_wide, res_w.content, render_result=res_w)
        self.assertEqual(ev_n["render_plan"]["table_units"][0]["layout_policy"]["row_cant_split"], [True, False])
        self.assertEqual(ev_w["render_plan"]["table_units"][0]["layout_policy"]["row_cant_split"], [True, True])

        # 2) 翻译后文本膨胀导致同一张 2 列表数据行由 True 翻转为 False。
        expanded_zh = "该输出电压精度指标适用于整个工作温度范围及额定负载条件，" * 14
        ir_translated = _build_ir([
            DocumentIRBlock(
                id="b_w", type="table", order=0, page_index=0,
                html=f"<table><tr><th>项目</th><th>详细说明</th></tr><tr><td>VOUT</td><td>{expanded_zh}</td></tr></table>",
                layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 300), column_hint="wide"),
            )
        ])
        res_tr = renderer.render_to_result(
            ir_translated, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        ev_tr = build_renderer_evidence(ir_translated, res_tr.content, render_result=res_tr)
        ensure_renderer_integrity(ev_tr)
        validate_persisted_renderer_content(ir_translated, res_tr.content, ev_tr)
        self.assertEqual(ev_tr["render_plan"]["table_units"][0]["layout_policy"]["row_cant_split"], [True, False])

        # 3) 常规短 rowspan=2 保持 cantSplit=True，极端超高 rowspan=2 放开 cantSplit=False。
        short_rowspan_html = (
            "<table><tr><th>Group</th><th>Sub</th><th>Val</th></tr>"
            "<tr><td rowspan='2'>Power</td><td>VDD</td><td>3.3V</td></tr>"
            "<tr><td>GND</td><td>0V</td></tr></table>"
        )
        huge_cell_text = " ".join(f"LongDetailLine{i}_SpecVerificationNote" for i in range(180))
        tall_rowspan_html = (
            "<table><tr><th>Group</th><th>Sub</th><th>Val</th></tr>"
            f"<tr><td rowspan='2'>{huge_cell_text}</td><td>VDD</td><td>3.3V</td></tr>"
            "<tr><td>GND</td><td>0V</td></tr></table>"
        )
        ir_short_m = _build_ir([
            DocumentIRBlock(
                id="b_sm", type="table", order=0, page_index=0, html=short_rowspan_html,
                layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 300), column_hint="wide"),
            )
        ])
        ir_tall_m = _build_ir([
            DocumentIRBlock(
                id="b_tm", type="table", order=0, page_index=0, html=tall_rowspan_html,
                layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 300), column_hint="wide"),
            )
        ])
        res_sm = renderer.render_to_result(
            ir_short_m, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        res_tm = renderer.render_to_result(
            ir_tall_m, template_path=None, config_path=None, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        ev_sm = build_renderer_evidence(ir_short_m, res_sm.content, render_result=res_sm)
        ev_tm = build_renderer_evidence(ir_tall_m, res_tm.content, render_result=res_tm)
        ensure_renderer_integrity(ev_sm)
        ensure_renderer_integrity(ev_tm)
        self.assertEqual(ev_sm["render_plan"]["table_units"][0]["layout_policy"]["row_cant_split"], [True, True, True])
        self.assertFalse(ev_tm["render_plan"]["table_units"][0]["layout_policy"]["row_cant_split"][1])
        # 防未使用导入警告并确保纯函数可直接被单测引用。
        self.assertEqual(plan_row_cant_split_by_layout([], 0, column_widths_emu=[], cell_margin_dxa=None, font_size_pt=9.0, line_spacing=1.15, usable_height_emu=1000000), ())


if __name__ == "__main__":
    unittest.main()
