"""单栏重排输出策略（single_column_flow/v1）与竖版表宽、单栏图片缩放定向回归（V1/V2/V3/V8）。"""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm
from fastapi.testclient import TestClient
from PIL import Image

from app.main import create_app
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.models import (
    DocumentIR,
    DocumentIRAsset,
    DocumentIRBlock,
    DocumentIRBlockLayout,
    DocumentIRMetadata,
    DocumentIRPage,
)
from app.services.renderer.image_evidence import (
    SINGLE_COLUMN_SIZING_POLICY,
    image_available_height,
    image_dimensions,
    section_geometry,
    single_column_image_width,
    verify_image_report,
)
from app.services.renderer.layout_plan import (
    LEGACY_LAYOUT_STRATEGY,
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
    build_layout_plan,
)
from app.services.renderer.render_evidence import (
    build_renderer_evidence,
    validate_persisted_renderer_content,
)
from app.services.renderer.render_evidence_validation import ensure_renderer_integrity
from app.services.renderer.word_renderer import DocumentIRRenderOptions, DocumentIRWordRenderer
from tests import test_fastapi_jobs_backend as fixtures

_W_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def _make_png(width: int, height: int, color: str = "navy") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _two_column_template(path: Path) -> Path:
    """构造显式声明双栏的模板 DOCX，用于验证单栏策略不会意外继承双栏分节。"""
    doc = Document()
    sect_pr = doc.sections[0]._sectPr
    cols = sect_pr.find(qn("w:cols"))
    if cols is None:
        cols = OxmlElement("w:cols")
        sect_pr.append(cols)
    cols.set(qn("w:num"), "2")
    cols.set(qn("w:space"), "720")
    doc.save(path)
    return path


def _mixed_two_column_ir() -> DocumentIR:
    """构造同时含左右双栏文本、跨栏图与跨源页标题的 DocumentIR v2。"""
    img_bytes = _make_png(600, 300)
    asset = DocumentIRAsset(
        id="asset_fig_1",
        kind="image",
        source_path="images/fig1.png",
        mime_type="image/png",
        checksum_sha256="sha256:" + hashlib.sha256(img_bytes).hexdigest(),
    )
    return DocumentIR(
        schema_version="document-ir/v2",
        metadata=DocumentIRMetadata(job_id="job_v1_v2", source_file_id="file_src", document_language="en"),
        pages=[
            DocumentIRPage(index=0, width=1000.0, height=1000.0, metadata={"orientation": "portrait"}),
            DocumentIRPage(index=1, width=1000.0, height=1000.0, metadata={"orientation": "portrait"}),
        ],
        blocks=[
            DocumentIRBlock(
                id="b_h1", type="heading", order=0, page_index=0, level=1, text="1 Overview",
                layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 60, 950, 110), column_hint="wide"),
            ),
            # 刻意让右栏 y 更靠上、但 order 排在左栏之后，检验单栏按 block.order 而非几何 y/x 排序。
            DocumentIRBlock(
                id="b_left_1", type="paragraph", order=1, page_index=0, text="Left column first paragraph.",
                layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 200, 460, 340), column_hint="left"),
            ),
            DocumentIRBlock(
                id="b_right_1", type="paragraph", order=2, page_index=0, text="Right column second paragraph.",
                layout=DocumentIRBlockLayout(page_index=0, bbox=(540, 140, 950, 280), column_hint="right"),
            ),
            DocumentIRBlock(
                id="b_fig_1", type="image", order=3, page_index=0, asset_ref="asset_fig_1",
                captions=["Figure 1. Typical Application Circuit"],
                layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 400, 450, 620), column_hint="left"),
            ),
            DocumentIRBlock(
                id="b_p2_h", type="heading", order=4, page_index=1, level=1, text="2 Electrical Characteristics",
                layout=DocumentIRBlockLayout(page_index=1, bbox=(50, 60, 950, 110), column_hint="wide"),
            ),
            DocumentIRBlock(
                id="b_p2_body", type="paragraph", order=5, page_index=1, text="Second page body paragraph.",
                layout=DocumentIRBlockLayout(page_index=1, bbox=(50, 140, 950, 210), column_hint="wide"),
            ),
        ],
        assets=[asset],
    ), {"asset_fig_1": img_bytes}


class SingleColumnFlowLayoutTests(unittest.TestCase):
    """覆盖 V1 历史兼容、V2 单栏流式顺序与质量对账、V3 竖版宽表列宽与逐行 cantSplit、V8 单栏图片缩放。"""

    def test_v1_legacy_two_column_persisted_evidence_remains_compatible_and_detects_strategy_tampering(self):
        ir, assets = _mixed_two_column_ir()
        renderer = DocumentIRWordRenderer()
        result = renderer.render_to_result(
            ir, template_path=None, config_path=None,
            image_loader=lambda asset: assets.get(asset.id),
            options=DocumentIRRenderOptions(layout_strategy=LEGACY_LAYOUT_STRATEGY),
        )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)

        # 旧策略不序列化 layout_strategy 与 sizing_policy，保证历史持久化指纹零变化。
        self.assertNotIn("layout_strategy", evidence)
        self.assertNotIn("layout_strategy", evidence["render_plan"])
        self.assertNotIn("sizing_policy", evidence["image_layout_report"]["render_inputs"])
        self.assertTrue(any(sec["columns"] == 2 for sec in evidence["render_plan"]["sections"]))
        self.assertTrue(any(op["kind"] == "column_break" for op in evidence["render_plan"]["operations"]))

        # 脱离运行期对象执行持久化重读验真，必须完全通过。
        validated = validate_persisted_renderer_content(ir, result.content, evidence)
        self.assertEqual(validated["render_plan"]["plan_sha256"], evidence["render_plan"]["plan_sha256"])

        # 篡改 metadata.layout_strategy 与 render_plan.layout_strategy 不一致时必须失败关闭。
        tampered = dict(evidence)
        tampered["layout_strategy"] = SINGLE_COLUMN_LAYOUT_STRATEGY
        with self.assertRaises(DocumentIntegrityError):
            validate_persisted_renderer_content(ir, result.content, tampered)

    def test_v2_single_column_flow_forces_portrait_single_col_preserves_order_and_reconciles_base_quality(self):
        ir, assets = _mixed_two_column_ir()
        renderer = DocumentIRWordRenderer()
        with tempfile.TemporaryDirectory() as directory:
            template_path = _two_column_template(Path(directory) / "two_col_template.docx")
            result = renderer.render_to_result(
                ir, template_path=template_path, config_path=None,
                image_loader=lambda asset: assets.get(asset.id),
                options=DocumentIRRenderOptions(layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY),
            )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validated = validate_persisted_renderer_content(ir, result.content, evidence)
        self.assertEqual(validated["layout_strategy"], SINGLE_COLUMN_LAYOUT_STRATEGY)

        # 所有计划节均为纵向单栏，无 column_break，无源页顶强制 page_break_before。
        plan = evidence["render_plan"]
        self.assertEqual(plan["layout_strategy"], SINGLE_COLUMN_LAYOUT_STRATEGY)
        self.assertTrue(all(sec["columns"] == 1 and sec["orientation"] == "portrait" for sec in plan["sections"]))
        self.assertFalse(any(op["kind"] == "column_break" for op in plan["operations"]))
        self.assertFalse(any(dec["page_break_before"] for dec in plan["decisions"]))

        # 核对实际 OOXML：强制写入 <w:cols w:num="1"/>（覆盖双栏模板）且段落顺序与 block.order 一致。
        with zipfile.ZipFile(io.BytesIO(result.content)) as pkg:
            root = ET.fromstring(pkg.read("word/document.xml"))
        sect_prs = root.findall(".//w:sectPr", _W_NS)
        self.assertTrue(sect_prs)
        for sect_pr in sect_prs:
            cols = sect_pr.find("w:cols", _W_NS)
            self.assertIsNotNone(cols)
            self.assertEqual(cols.get(qn("w:num")), "1")
            pg_sz = sect_pr.find("w:pgSz", _W_NS)
            self.assertNotEqual(pg_sz.get(qn("w:orient")), "landscape")

        word = Document(io.BytesIO(result.content))
        texts = [p.text for p in word.paragraphs if p.text.strip()]
        self.assertLess(texts.index("Left column first paragraph."), texts.index("Right column second paragraph."))
        self.assertLess(texts.index("Right column second paragraph."), texts.index("2 Electrical Characteristics"))

        # 验证端到端任务在含 layout_two_column_candidate 时不会卡在 pending。
        package = io.BytesIO()
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr(
                "content_list.json",
                json.dumps([
                    {"type": "title", "text": "1 Features", "text_level": 1, "page_idx": 0, "bbox": [50, 40, 950, 90]},
                    {"type": "text", "text": "Left col item A", "page_idx": 0, "bbox": [50, 140, 460, 260]},
                    {"type": "text", "text": "Right col item B", "page_idx": 0, "bbox": [540, 140, 950, 260]},
                ]),
            )
            archive.writestr("middle.json", json.dumps({"pdf_info": [{"page_idx": 0, "page_size": [612, 792]}]}))
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            runtime.document_job_execution_service.fake_mineru_client.result_zip_bytes = package.getvalue()
            with TestClient(create_app(runtime)) as client:
                headers = fixtures.build_auth_header(client)
                source = fixtures.FastAPIJobsBackendTests._upload_source_pdf(self, client, headers)
                job_id = client.post(
                    "/api/v1/document-jobs", headers=headers,
                    json={"source_file_id": source["id"], "translation_mode": "direct", "document_language": "en"},
                ).json()["job_id"]
                job = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
        base = job["quality_summary"]["checks_v1"]["document_base"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual(base["evaluation_state"], "complete")
        self.assertEqual(base["counts"]["unknown_flag_count"], 0)
        self.assertEqual(base["quality_status"], "passed")

    def test_v3_portrait_multi_column_tables_use_content_driven_widths_narrow_margins_and_per_row_cant_split(self):
        long_zh_desc = (
            "该引脚在高速开关模式下用于监测输出级电流并触发逐周期过流保护功能，"
            "实际应用中应通过低电感采样电阻连接至功率地，同时在采样节点并联 RC 滤波网络以抑制开关前沿尖峰干扰，"
            "避免误触发内部比较器锁定逻辑，建议布局时采样走线远离高 dv/dt 节点并采用开尔文连接方式。"
        )
        ten_col_html = (
            "<table>"
            "<tr><th>符号</th><th>参数名称与详细测试条件说明</th><th>C1</th><th>C2</th><th>C3</th>"
            "<th>C4</th><th>最小值</th><th>典型值</th><th>最大值</th><th>单位</th></tr>"
            f"<tr><td>VOS</td><td>{long_zh_desc}</td><td>1</td><td>2</td><td>3</td><td>4</td>"
            "<td>-10</td><td>5</td><td>15</td><td>μV</td></tr>"
            "<tr><td>IB</td><td>输入偏置电流（常温 25°C）</td><td>1</td><td>2</td><td>3</td><td>4</td>"
            "<td>-5</td><td>1</td><td>5</td><td>nA</td></tr>"
            "</table>"
        )
        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_v3", source_file_id="file_src", document_language="zh"),
            pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0, metadata={"orientation": "landscape"})],
            blocks=[
                DocumentIRBlock(
                    id="b_tbl_10", type="table", order=0, page_index=0, html=ten_col_html,
                    captions=["表 1. 电气特性参数表"],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 80, 960, 700), column_hint="wide"),
                ),
            ],
        )
        renderer = DocumentIRWordRenderer()
        result = renderer.render_to_result(
            ir, template_path=None, config_path=None, image_loader=lambda _asset: None,
            options=DocumentIRRenderOptions(layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        # 1. 页面保持竖版单栏，永不因 10 列宽表切横向。
        self.assertEqual(evidence["docx_quality"]["landscape_sections"], 0)
        with zipfile.ZipFile(io.BytesIO(result.content)) as pkg:
            root = ET.fromstring(pkg.read("word/document.xml"))
        tbl = root.find(".//w:tbl", _W_NS)
        self.assertIsNotNone(tbl)

        # 2. 强制 fixed 布局，列宽总和等于正文可用宽度，且描述列明显宽于数值/单位列。
        tbl_layout = tbl.find("./w:tblPr/w:tblLayout", _W_NS)
        self.assertIsNotNone(tbl_layout)
        self.assertEqual(tbl_layout.get(qn("w:type")), "fixed")
        tbl_w = int(tbl.find("./w:tblPr/w:tblW", _W_NS).get(qn("w:w")))
        grid_cols = [int(node.get(qn("w:w"))) for node in tbl.findall("./w:tblGrid/w:gridCol", _W_NS)]
        self.assertEqual(len(grid_cols), 10)
        self.assertLessEqual(abs(sum(grid_cols) - tbl_w), 10)
        self.assertGreater(grid_cols[1], grid_cols[9] * 1.8)

        # 3. 10 列表内边距收窄至 40 dxa。
        first_tc_mar = tbl.find("./w:tr/w:tc/w:tcPr/w:tcMar", _W_NS)
        self.assertIsNotNone(first_tc_mar)
        self.assertEqual(first_tc_mar.find("w:left", _W_NS).get(qn("w:w")), "40")
        self.assertEqual(first_tc_mar.find("w:right", _W_NS).get(qn("w:w")), "40")

        # 4. 逐行 cantSplit：表头行 True，超长说明行 False，短数据行 True，且通过 table_content_evidence 验真。
        obs_rows = evidence["docx_quality"]["table_observations"][0]["rows"]
        self.assertEqual([row["cant_split"] for row in obs_rows], [True, False, True])

        # 5. 反例：篡改短数据行删掉 cantSplit 仍必须被 table_content_evidence 拒绝。
        tampered_buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(result.content), "r") as src, zipfile.ZipFile(tampered_buf, "w") as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "word/document.xml":
                    doc_root = ET.fromstring(data)
                    rows = doc_root.findall(".//w:tbl/w:tr", _W_NS)
                    cant_split = rows[2].find("./w:trPr/w:cantSplit", _W_NS)
                    self.assertIsNotNone(cant_split)
                    rows[2].find("./w:trPr", _W_NS).remove(cant_split)
                    data = ET.tostring(doc_root, encoding="utf-8", xml_declaration=True)
                dst.writestr(info, data)
        with self.assertRaises(DocumentIntegrityError):
            validate_persisted_renderer_content(ir, tampered_buf.getvalue(), evidence)

    def test_v8_single_column_image_sizing_protects_small_icons_expands_diagrams_and_downgrades_narrow_groups(self):
        icon_bytes = _make_png(48, 48, "red")
        diagram_bytes = _make_png(800, 400, "blue")
        tall_bytes = _make_png(600, 1200, "green")
        narrow_a = _make_png(200, 200, "purple")
        narrow_b = _make_png(200, 200, "orange")
        assets_map = {
            "asset_icon": icon_bytes,
            "asset_diag": diagram_bytes,
            "asset_tall": tall_bytes,
            "asset_na": narrow_a,
            "asset_nb": narrow_b,
        }
        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_v8", source_file_id="file_src", document_language="en"),
            pages=[
                DocumentIRPage(index=0, width=1000.0, height=1000.0),
                DocumentIRPage(index=1, width=1000.0, height=1000.0),
            ],
            blocks=[
                # 1. 小图标：像素 48x48 且 bbox 很窄，应保留自然宽度而不拉满整栏。
                DocumentIRBlock(
                    id="b_icon", type="image", order=0, page_index=0, asset_ref="asset_icon",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 50, 120, 120)),
                ),
                # 2. 原双栏半宽工程图：bbox 仅占 40% 页宽但 800x400 清晰大图，单栏下应铺满单栏可用宽。
                DocumentIRBlock(
                    id="b_diag", type="image", order=1, page_index=0, asset_ref="asset_diag",
                    captions=["Figure 2. Frequency Response"],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 200, 450, 420)),
                ),
                # 3. 高图带多条图注：应扣除图注预留高度。
                DocumentIRBlock(
                    id="b_tall", type="image", order=2, page_index=0, asset_ref="asset_tall",
                    captions=["Figure 3. Full Schematic", "Note A: All resistors 1%."],
                    footnotes=["Footnote 1: Measured at 25C."],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 460, 950, 960)),
                ),
                # 4. 窄槽并排图片对：两图 bbox 均仅占 10% 页宽（单栏内宽 < 2.5cm），单栏模式应自动降级为纵向顺序单图。
                DocumentIRBlock(
                    id="b_na", type="image", order=3, page_index=1, asset_ref="asset_na",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(50, 100, 150, 220)),
                ),
                DocumentIRBlock(
                    id="b_nb", type="image", order=4, page_index=1, asset_ref="asset_nb",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(170, 100, 270, 220)),
                ),
            ],
            assets=[
                DocumentIRAsset(
                    id=aid, kind="image", source_path=f"images/{aid}.png", mime_type="image/png",
                    checksum_sha256="sha256:" + hashlib.sha256(data).hexdigest(),
                )
                for aid, data in assets_map.items()
            ],
        )
        renderer = DocumentIRWordRenderer()
        result = renderer.render_to_result(
            ir, template_path=None, config_path=None,
            image_loader=lambda asset: assets_map.get(asset.id),
            options=DocumentIRRenderOptions(layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        report = evidence["image_layout_report"]
        self.assertEqual(report["render_inputs"]["sizing_policy"], SINGLE_COLUMN_SIZING_POLICY)
        verify_image_report(ir, result.content, report, _layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY)

        by_block = {img["block_id"]: img for span in report["spans"] for img in span["images"]}
        geometry = report["render_inputs"]["spans"][0]["geometry"]
        effective_w = geometry["effective_width"]
        # 小图标保持自然尺寸；原 40% 半栏图按比例受控缩放（不盲目拉满整页宽，避免页数暴涨）。
        self.assertLess(by_block["b_icon"]["width"], effective_w * 0.25)
        self.assertGreater(by_block["b_diag"]["width"], effective_w * 0.38)
        self.assertLess(by_block["b_diag"]["width"], effective_w * 0.55)
        # 高图带 3 条注释，高度必须严格小于整页 effective_height。
        self.assertLess(by_block["b_tall"]["height"], geometry["effective_height"])
        # 窄槽并排图片组自动降级为 single_sequence 且原因为 image_size_unfit。
        narrow_span = next(span for span in report["spans"] if span["block_ids"] == ["b_na", "b_nb"])
        self.assertEqual(narrow_span["planned_mode"], "group")
        self.assertEqual(narrow_span["mode"], "single_sequence")
        self.assertEqual(narrow_span["reasons"], ["image_size_unfit"])

    def test_v8_single_column_pairs_column_ordered_2x2_curves_and_decouples_caption_uncertainty(self):
        # 复现 CM1348 典型特征页：MinerU 先左栏后右栏输出 2×2 曲线图，且伴随图注归属不确定，单栏下应还原为两行双栏图组。
        curve_png = _make_png(630, 504, "teal")
        assets_map = {f"asset_c{i}": curve_png for i in range(4)}
        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_v8_grid", source_file_id="file_src", document_language="zh"),
            pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
            blocks=[
                # 先左栏两张（上、下），再右栏两张（上、下），且带 caption_reconciliation uncertain。
                DocumentIRBlock(
                    id="b_lt", type="image", order=0, page_index=0, asset_ref="asset_c0",
                    captions=["图 9 INL vs VREF 图 10 增益误差 vs VREF"],
                    metadata={"caption_reconciliation": {"status": "uncertain", "candidates": []}},
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(80, 68, 460, 282), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_lb", type="image", order=1, page_index=0, asset_ref="asset_c1",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(80, 326, 460, 542), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_rt", type="image", order=2, page_index=0, asset_ref="asset_c2",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(520, 68, 900, 282), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_rb", type="image", order=3, page_index=0, asset_ref="asset_c3",
                    captions=["图 11 失调电压 vs 电源"],
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(520, 326, 900, 542), column_hint="right"),
                ),
            ],
            assets=[
                DocumentIRAsset(
                    id=aid, kind="image", source_path=f"images/{aid}.png", mime_type="image/png",
                    checksum_sha256="sha256:" + hashlib.sha256(data).hexdigest(),
                )
                for aid, data in assets_map.items()
            ],
            quality_flags=["caption_binding_uncertain"],
        )
        renderer = DocumentIRWordRenderer()
        result = renderer.render_to_result(
            ir, template_path=None, config_path=None,
            image_loader=lambda asset: assets_map.get(asset.id),
            options=DocumentIRRenderOptions(layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        report = evidence["image_layout_report"]
        self.assertEqual([span["block_ids"] for span in report["spans"]], [["b_lt", "b_rt"], ["b_lb", "b_rb"]])
        self.assertEqual([span["mode"] for span in report["spans"]], ["group", "group"])
        word = Document(io.BytesIO(result.content))
        self.assertEqual(len(word.tables), 2)
        self.assertEqual(len(word.inline_shapes), 4)

    def test_v9_feature_list_preserves_two_col_and_syncs_template_styles_cover_and_heading_levels(self):
        # 覆盖批次 3 全部契约：特征/应用列表保留双栏并规范列表缩进、后续正文页仍保持单栏、
        # styles.xml 与 datasheet_template_v2.yaml 同步、part_number/category 封面识别与 1-3 级标题推断。
        from pathlib import Path

        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_v9_b3", source_file_id="file_src", document_language="zh"),
            pages=[
                DocumentIRPage(index=0, width=1000.0, height=1000.0),
                DocumentIRPage(index=1, width=1000.0, height=1000.0),
            ],
            blocks=[
                DocumentIRBlock(
                    id="b_part", type="heading", level=1, order=0, page_index=0, text="CM1348 数据手册",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(200, 80, 800, 110), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_cat", type="paragraph", order=1, page_index=0, text="24 位低噪声工业级模数转换器",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(240, 120, 760, 140), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_feat_h", type="heading", level=1, order=2, page_index=0, text="特征",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 190, 140, 213), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_feat_1", type="paragraph", order=3, page_index=0, text="24 位无失码",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 220, 200, 235), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_feat_2", type="paragraph", order=4, page_index=0, text="■ 低噪声：2.8μVrms",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 240, 260, 255), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_app_h", type="heading", level=1, order=5, page_index=0, text="应用",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(515, 190, 600, 213), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_app_1", type="paragraph", order=6, page_index=0, text="工业过程控制",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(515, 220, 700, 235), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_desc_h", type="heading", level=1, order=7, page_index=0, text="概述",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(515, 260, 600, 283), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_desc_p", type="paragraph", order=8, page_index=0, text="CM1348 是一款低噪声高精度 ADC。",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(515, 290, 940, 340), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_h1_arch", type="heading", level=1, order=9, page_index=1, text="工作原理",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(55, 80, 200, 103), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_h2_adc", type="heading", level=1, order=10, page_index=1, text="模数转换器",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(55, 120, 200, 140), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_h3_mod", type="heading", level=1, order=11, page_index=1, text="调制器",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(55, 155, 180, 171), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_h2_flt", type="heading", level=1, order=12, page_index=1, text="数字滤波",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(515, 80, 650, 100), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_h3_sinc", type="heading", level=1, order=13, page_index=1, text="频率响应细节",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(515, 115, 680, 131), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_body_p", type="paragraph", order=14, page_index=1, text="内部调制器持续对差分输入采样。",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(515, 145, 940, 185), column_hint="right"),
                ),
            ],
        )
        renderer = DocumentIRWordRenderer()
        template_path = Path("resources/templates/default/datasheet_template.docx")
        config_path = Path("resources/template_configs/datasheet_template_v2.yaml")
        result = renderer.render_to_result(
            ir, template_path=template_path, config_path=config_path, image_loader=lambda _a: None,
            options=DocumentIRRenderOptions(layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        # 1. 仅首页特征/应用区保留 1 个双栏节，次页普通双栏正文已收敛为单栏。
        self.assertEqual(sum(1 for sec in result.plan.sections if sec.columns == 2), 1)
        with zipfile.ZipFile(io.BytesIO(result.content)) as pkg:
            doc_xml = ET.fromstring(pkg.read("word/document.xml"))
        two_col_nodes = [
            cols for cols in doc_xml.findall(".//w:sectPr/w:cols", _W_NS)
            if cols.get(qn("w:num")) == "2"
        ]
        self.assertEqual(len(two_col_nodes), 1)
        # 2. 封面 part_number / category 与多级标题层级推断生效。
        decisions = {item.block_id: item for item in result.plan.decisions}
        self.assertEqual(decisions["b_part"].style_group, "part_number")
        self.assertEqual(decisions["b_cat"].style_group, "category")
        self.assertEqual(decisions["b_feat_1"].text_policies[0].mode, "bullet")
        self.assertEqual(decisions["b_app_1"].text_policies[0].mode, "bullet")
        self.assertEqual(decisions["b_h1_arch"].text_policies[0].heading_level, 1)
        self.assertEqual(decisions["b_h2_adc"].text_policies[0].heading_level, 2)
        self.assertEqual(decisions["b_h3_mod"].text_policies[0].heading_level, 3)

        # 3. DOCX 内置 styles.xml 与 datasheet_template_v2.yaml 同步。
        word = Document(io.BytesIO(result.content))
        self.assertAlmostEqual(word.styles["Normal"].font.size.pt, 10.5, places=1)
        self.assertAlmostEqual(word.styles["Heading 1"].font.size.pt, 13.0, places=1)
        self.assertAlmostEqual(word.styles["Heading 2"].font.size.pt, 11.0, places=1)
        self.assertAlmostEqual(word.styles["Heading 3"].font.size.pt, 10.0, places=1)
        h1_rfonts = word.styles["Heading 1"]._element.find(qn("w:rPr")).find(qn("w:rFonts"))
        self.assertEqual(h1_rfonts.get(qn("w:eastAsia")), "宋体")
        self.assertEqual(h1_rfonts.get(qn("w:ascii")), "Arial")

        # 4. 负例：首页型号标题后紧跟以冒号结尾的正文导语段落，不得误判为 category。
        from app.services.renderer.render_plan import detect_cover_style_blocks

        intro_ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_v9_intro", source_file_id="file_src", document_language="zh"),
            pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
            blocks=[
                DocumentIRBlock(
                    id="b_part", type="heading", level=1, order=0, page_index=0, text="SC6302 用户使用指南 V1.0",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(200, 80, 800, 110), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_intro", type="paragraph", order=1, page_index=0,
                    text="基于目前的 HMC7044 的应用反馈，我司针对 SC6302 做了功能优化，主要区别如下：",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(80, 130, 920, 170), column_hint="wide"),
                ),
            ],
        )
        self.assertEqual(detect_cover_style_blocks(intro_ir), {"b_part": "part_number"})

    def test_v10_centered_group_cutoff_empty_paragraph_toc_heading_caption_and_inferred_tbl_header(self):
        # 覆盖两批版面/表头精修契约：
        # 1. 1x2 组图居中满宽等分并带下边距；2. 首页通栏图上方标题不吸入左栏；
        # 3. 跨页空段落不输出可见空行；4. 目录用 TOC Heading、寄存器枚举值降级正文、独立短图注居中；
        # 5. 无 <th> 数据表在单栏模式下首行自动写入 w:tblHeader 并通过 table_content_evidence 验真。
        from pathlib import Path

        img_bytes = _make_png(640, 480)
        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_v10_polish", source_file_id="file_src", document_language="zh"),
            pages=[
                DocumentIRPage(index=0, width=1000.0, height=1000.0),
                DocumentIRPage(index=1, width=1000.0, height=1000.0),
            ],
            assets=[
                DocumentIRAsset(id="img_arch", kind="image", mime_type="image/png", source_path="a.png"),
                DocumentIRAsset(id="img_c1", kind="image", mime_type="image/png", source_path="c1.png"),
                DocumentIRAsset(id="img_c2", kind="image", mime_type="image/png", source_path="c2.png"),
            ],
            blocks=[
                DocumentIRBlock(
                    id="b_feat_h", type="heading", level=1, order=0, page_index=0, text="特征",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 190, 120, 213), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_feat_1", type="paragraph", order=1, page_index=0, text="24 位无失码",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 220, 220, 235), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_feat_2", type="paragraph", order=2, page_index=0, text="低噪声 2.8uVrms",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 240, 240, 255), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_feat_3", type="paragraph", order=3, page_index=0, text="支持开路检测",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 520, 240, 535), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_app_h", type="heading", level=1, order=4, page_index=0, text="应用",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(515, 190, 580, 213), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_app_1", type="paragraph", order=5, page_index=0, text="工业过程控制",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(515, 220, 700, 235), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_app_2", type="paragraph", order=6, page_index=0, text="医疗电子设备",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(515, 240, 700, 255), column_hint="right"),
                ),
                # 位于双栏下方且紧接通栏架构图，必须留在单栏区而非吸入左栏末尾。
                DocumentIRBlock(
                    id="b_arch_h", type="heading", level=1, order=7, page_index=0, text="架构框图",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 576, 166, 598), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_arch_img", type="image", order=8, page_index=0, asset_ref="img_arch",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(124, 606, 867, 885), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_toc_h", type="heading", level=1, order=9, page_index=1, text="目录",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(58, 50, 140, 75), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_empty_p", type="paragraph", order=10, page_index=1, text="",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(58, 80, 480, 100), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_enum_h", type="heading", level=1, order=11, page_index=1, text="0 - 禁止多寄存器访问",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(58, 110, 260, 125), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_c1", type="image", order=12, page_index=1, asset_ref="img_c1", captions=["图 3 曲线甲"],
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(73, 150, 455, 360), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_c2", type="image", order=13, page_index=1, asset_ref="img_c2", captions=["图 4 曲线乙"],
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(514, 150, 895, 360), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_cap_p", type="paragraph", order=14, page_index=1, text="图 46 数据直读",
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(445, 380, 551, 395), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_tbl_no_th", type="table", order=15, page_index=1,
                    html="<table><tr><td>参数</td><td>最小值</td><td>单位</td></tr><tr><td>功耗</td><td>21</td><td>mW</td></tr></table>",
                    captions=["表 1 电气规格"],
                    layout=DocumentIRBlockLayout(page_index=1, bbox=(58, 420, 939, 600), column_hint="wide"),
                ),
            ],
        )
        renderer = DocumentIRWordRenderer()
        result = renderer.render_to_result(
            ir,
            template_path=Path("resources/templates/default/datasheet_template.docx"),
            config_path=Path("resources/template_configs/datasheet_template_v2.yaml"),
            image_loader=lambda _a: img_bytes,
            options=DocumentIRRenderOptions(layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        # 1. 架构框图与架构图同在恢复单栏后的节内，不在双栏左栏。
        decisions = {d.block_id: d for d in result.plan.decisions}
        self.assertEqual(decisions["b_arch_h"].section_id, decisions["b_arch_img"].section_id)
        self.assertNotEqual(decisions["b_arch_h"].section_id, decisions["b_feat_h"].section_id)
        # 2. 空段落未输出、目录走 toc_title、枚举值降级正文、独立图注走 caption 居中。
        self.assertEqual(decisions["b_empty_p"].text_policies, [])
        self.assertEqual(decisions["b_toc_h"].text_policies[0].mode, "toc_title")
        self.assertEqual(decisions["b_enum_h"].text_policies[0].mode, "paragraph")
        self.assertEqual(decisions["b_cap_p"].style_group, "caption")

        with zipfile.ZipFile(io.BytesIO(result.content)) as pkg:
            root = ET.fromstring(pkg.read("word/document.xml"))
        # 3. 1x2 布局表居中且带 140 dxa 底部间距；无 <th> 数据表首行自动写入 tblHeader。
        tables = root.findall(".//w:tbl", _W_NS)
        img_tbl = next(t for t in tables if (t.find("w:tblPr/w:tblCaption", _W_NS).get(qn("w:val")) or "").startswith("md2w_image_layout:"))
        self.assertEqual(img_tbl.find("w:tblPr/w:jc", _W_NS).get(qn("w:val")), "center")
        self.assertEqual(img_tbl.find(".//w:tcPr/w:tcMar/w:bottom", _W_NS).get(qn("w:w")), "140")
        data_tbl = next(t for t in tables if t is not img_tbl)
        self.assertIsNotNone(data_tbl.findall("w:tr", _W_NS)[0].find("w:trPr/w:tblHeader", _W_NS))

    def test_v11_strict_single_column_forbids_two_col_and_column_break_even_for_feature_lists(self):
        # P1-01：严格单栏策略面对 Features/Applications/特性/应用 短列表及双栏模板输入时，
        # 绝不生成 w:cols w:num="2" 或 w:br w:type="column"，且篡改后完整性校验必须失败关闭。
        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_strict_sc", source_file_id="file_src", document_language="en"),
            pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
            blocks=[
                DocumentIRBlock(
                    id="b_part", type="heading", level=1, order=0, page_index=0, text="OPA228 Datasheet",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(120, 60, 880, 100), column_hint="wide"),
                ),
                DocumentIRBlock(
                    id="b_feat_h", type="heading", level=1, order=1, page_index=0, text="Features",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 160, 220, 185), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_feat_1", type="paragraph", order=2, page_index=0, text="• Low noise: 3 nV/sqrt(Hz)",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 195, 420, 215), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_feat_2", type="paragraph", order=3, page_index=0, text="• High speed: 33 MHz GBW",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(55, 225, 420, 245), column_hint="left"),
                ),
                DocumentIRBlock(
                    id="b_app_h", type="heading", level=1, order=4, page_index=0, text="Applications",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(520, 160, 720, 185), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_app_1", type="paragraph", order=5, page_index=0, text="• Precision instrumentation",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(520, 195, 920, 215), column_hint="right"),
                ),
                DocumentIRBlock(
                    id="b_app_2", type="paragraph", order=6, page_index=0, text="• Medical imaging",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(520, 225, 920, 245), column_hint="right"),
                ),
            ],
        )
        renderer = DocumentIRWordRenderer()
        with tempfile.TemporaryDirectory() as directory:
            two_col_tpl = _two_column_template(Path(directory) / "two_col_template.docx")
            result = renderer.render_to_result(
                ir,
                template_path=two_col_tpl,
                config_path=Path("resources/template_configs/datasheet_template_v2.yaml"),
                image_loader=lambda _a: None,
                options=DocumentIRRenderOptions(layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY),
            )
        evidence = build_renderer_evidence(ir, result.content, render_result=result)
        ensure_renderer_integrity(evidence)
        validate_persisted_renderer_content(ir, result.content, evidence)

        self.assertEqual(evidence["layout_strategy"], STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY)
        self.assertEqual(result.plan.layout_strategy, STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY)
        self.assertTrue(all(sec.columns == 1 for sec in result.plan.sections))
        self.assertFalse(any(op.kind == "column_break" for op in result.plan.operations))

        with zipfile.ZipFile(io.BytesIO(result.content)) as pkg:
            doc_xml = ET.fromstring(pkg.read("word/document.xml"))
        for sect_pr in doc_xml.findall(".//w:sectPr", _W_NS):
            for cols in sect_pr.findall("w:cols", _W_NS):
                raw_num = cols.get(qn("w:num"))
                if raw_num is not None:
                    self.assertLessEqual(int(raw_num), 1)
        self.assertFalse(
            any(br.get(qn("w:type")) == "column" for br in doc_xml.findall(".//w:br", _W_NS))
        )

        # 顺序与 block.order 一致，所有特性/应用条目顺序输出。
        word = Document(io.BytesIO(result.content))
        texts = [p.text.strip() for p in word.paragraphs if p.text.strip()]
        self.assertEqual(
            texts,
            [
                "OPA228 Datasheet",
                "Features",
                "Low noise: 3 nV/sqrt(Hz)",
                "High speed: 33 MHz GBW",
                "Applications",
                "Precision instrumentation",
                "Medical imaging",
            ],
        )

        # 篡改 DOCX 注入 w:cols w:num="2" 或 w:br w:type="column" 均须被严格单栏完整性校验阻断。
        for tamper_name, old_bytes, new_bytes in (
            ("two_cols", b'w:num="1"', b'w:num="2"'),
            ("column_break", b"</w:t>", b'</w:t><w:br w:type="column"/>'),
        ):
            with self.subTest(tamper_name):
                tampered_buf = io.BytesIO()
                with zipfile.ZipFile(io.BytesIO(result.content), "r") as src, zipfile.ZipFile(tampered_buf, "w") as dst:
                    for info in src.infolist():
                        data = src.read(info.filename)
                        if info.filename == "word/document.xml":
                            self.assertIn(old_bytes, data)
                            data = data.replace(old_bytes, new_bytes, 1)
                        dst.writestr(info, data)
                tampered_evidence = build_renderer_evidence(
                    ir,
                    tampered_buf.getvalue(),
                    formula_report=evidence.get("formula_report"),
                    image_layout_report=evidence.get("image_layout_report"),
                    _layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                )
                self.assertIn("ir_docx_integrity:strict_single_column_violated", tampered_evidence["blocking_quality_flags"])
                with self.assertRaises(DocumentIntegrityError):
                    ensure_renderer_integrity(tampered_evidence)


if __name__ == "__main__":
    unittest.main()
