"""第五批 Phase C 固定离线组合回归矩阵：覆盖输入结构 × 布局策略 × 五种模式 × 表格上下文 × 文档长度档 × 9 项 DOCX 实物检查。"""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from PIL import Image

from app.core.config import Settings
from app.services.document_ir import MinerUToDocumentIRService
from app.services.document_ir.mineru_package import ImageResourceBudget
from app.services.document_ir.models import DocumentIR
from app.services.renderer import DocumentIRRenderOptions, DocumentIRWordRenderer
from app.services.renderer.layout_plan import (
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
)
from app.services.renderer.render_evidence import build_renderer_evidence, validate_persisted_renderer_content
from scripts.dev import run_corpus_audit
from scripts.dev.docx_physical_audit import inspect_docx_physical_integrity
from scripts.dev.formal_mineru_conversion import (
    DeterministicOfflineTranslationProvider,
    FormalMinerUConversionRequest,
    convert_formal_mineru_package,
)


def _make_png(width: int, height: int, color: tuple[int, int, int] = (40, 100, 170)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _text_node(text: str) -> list[dict[str, str]]:
    return [{"type": "text", "content": text}]


def _build_premerged_package_files() -> tuple[list[list[dict]], dict]:
    """构造带 upstream_coverage 预合并续表的 MinerU v2 + layout.json 夹具。"""
    p0_pre = (
        "<table><tr><th>Pin</th><th>Signal</th><th>Function</th></tr>"
        "<tr><td>1</td><td>VDD</td><td>Power supply input</td></tr></table>"
    )
    p1_pre = (
        "<table><tr><th>Pin</th><th>Signal</th><th>Function</th></tr>"
        "<tr><td>2</td><td>GND</td><td>Ground reference</td></tr></table>"
    )
    merged = (
        "<table><tr><th>Pin</th><th>Signal</th><th>Function</th></tr>"
        "<tr><td>1</td><td>VDD</td><td>Power supply input</td></tr>"
        "<tr><td>2</td><td>GND</td><td>Ground reference</td></tr></table>"
    )
    pages = [
        [
            {
                "type": "paragraph",
                "bbox": [40, 20, 960, 70],
                "content": {"paragraph_content": _text_node("Introduction before premerged table.")},
            },
            {
                "type": "table",
                "bbox": [80, 100, 920, 620],
                "content": {
                    "table_caption": _text_node("Table 1. Pin Configuration"),
                    "html": merged,
                    "image_source": {"path": "images/"},
                },
            },
        ],
        [
            {
                "type": "table",
                "bbox": [80, 100, 920, 380],
                "content": {"html": "", "image_source": {"path": "images/"}},
            },
            {
                "type": "paragraph",
                "bbox": [40, 440, 960, 500],
                "content": {"paragraph_content": _text_node("Summary after premerged table.")},
            },
        ],
    ]

    def _ltbl(idx: int, bbox: list[int], html_val: str | None, *, caption: str | None = None, deleted: bool = False):
        children = []
        if caption:
            children.append({"type": "table_caption", "lines": [{"spans": [{"type": "text", "content": caption}]}]})
        body: dict = {
            "type": "table_body",
            "index": idx,
            "bbox": bbox,
            "lines": [] if deleted else [{"spans": [{"type": "table", "html": html_val}]}],
        }
        if deleted:
            body["lines_deleted"] = True
        children.append(body)
        return {"type": "table", "index": idx, "bbox": bbox, "blocks": children}

    layout = {
        "_version_name": "3.4.4",
        "pdf_info": [
            {
                "page_idx": 0,
                "page_size": [500, 800],
                "preproc_blocks": [_ltbl(0, [40, 80, 460, 496], p0_pre, caption="Table 1. Pin Configuration")],
                "para_blocks": [_ltbl(0, [40, 80, 460, 496], merged, caption="Table 1. Pin Configuration")],
            },
            {
                "page_idx": 1,
                "page_size": [500, 800],
                "preproc_blocks": [_ltbl(0, [40, 80, 460, 304], p1_pre)],
                "para_blocks": [_ltbl(0, [40, 80, 460, 304], None, deleted=True)],
            },
        ],
    }
    return pages, layout


def _build_rich_datasheet_v2_pages() -> tuple[list[list[dict]], dict[str, bytes]]:
    """构造单包融合全部核心结构的脱敏数据手册：
    - 布局：单栏、双栏特征/应用列表、跨栏图、跨栏宽表；
    - 表格：合并格、非法跨度（容错/可编辑转录）、长表、12 列超宽表、跨页续表、同页多表；
    - 图片：小图标、超高竖图、并排双图组+长图注、缺图资产；
    - 公式：OMML 行内公式、未知 TeX 命令降级、表内公式。
    """
    wide_headers = "".join(f"<th>ParamCol{i}</th>" for i in range(12))
    wide_row1 = "".join(f"<td>{i + 1}.50 mV</td>" for i in range(12))
    wide_row2 = "".join(f"<td>{i + 2}.25 uA</td>" for i in range(12))
    wide_html = f"<table><tr>{wide_headers}</tr><tr>{wide_row1}</tr><tr>{wide_row2}</tr></table>"

    merged_html = (
        "<table>"
        "<tr><th rowspan='2'>Parameter</th><th colspan='2'>Limits</th><th>Unit</th></tr>"
        "<tr><th>Min</th><th>Max</th><th>Symbol</th></tr>"
        "<tr><td>Offset Voltage $V_{OS}$</td><td>-0.5</td><td>0.5</td><td>mV</td></tr>"
        "<tr><td>Supply Current</td><td>1.0</td><td>2.5</td><td>mA</td></tr>"
        "</table>"
    )
    # 含非法 rowspan/colspan 冲突与容错路径的表
    tolerant_span_html = (
        "<table>"
        "<tr><th colspan='3'>Ratings</th></tr>"
        "<tr><td rowspan='4'>Thermal</td><td>Tj</td><td>150 C</td></tr>"
        "<tr><td>Tstg</td><td>125 C</td></tr>"
        "</table>"
    )
    long_rows = "".join(
        f"<tr><td>Row {idx}</td><td>Operating mode description item {idx}</td><td>{idx}.1 mV</td></tr>"
        for idx in range(1, 25)
    )
    long_html = f"<table><tr><th>Index</th><th>Description</th><th>Limit</th></tr>{long_rows}</table>"

    cont_p1_html = (
        "<table><tr><th>Register</th><th>Address</th><th>Description</th></tr>"
        "<tr><td>CTRL0</td><td>0x00</td><td>Primary control register</td></tr></table>"
    )
    cont_p2_html = (
        "<table><tr><th>Register</th><th>Address</th><th>Description</th></tr>"
        "<tr><td>CTRL1</td><td>0x01</td><td>Secondary status register</td></tr></table>"
    )

    long_caption_text = (
        "Figure 3 Detailed thermal derating and ambient coupling characterization curve across "
        "extended industrial temperature range with dual-layer copper board dissipation notes and "
        "layout grounding considerations for high precision instrumentation amplifiers."
    )

    page0 = [
        {
            "type": "title",
            "bbox": [50, 30, 540, 60],
            "content": {"title_content": _text_node("1. Precision Amplifier Datasheet"), "level": 1},
        },
        # 双栏特征/应用短列表（用于区分 strict_single_column/v1 与 single_column_flow/v1）
        {
            "type": "title",
            "bbox": [50, 90, 260, 112],
            "content": {"title_content": _text_node("Features"), "level": 1},
        },
        {
            "type": "list",
            "bbox": [50, 120, 270, 210],
            "content": {
                "list_type": "text",
                "list_items": [
                    {"item_type": "text", "item_content": _text_node("• Low offset voltage: 50 uV")},
                    {"item_type": "text", "item_content": _text_node("• Wide supply range: 3 V to 36 V")},
                    {"item_type": "text", "item_content": _text_node("• Rail-to-rail output stage")},
                ],
            },
        },
        {
            "type": "title",
            "bbox": [310, 90, 540, 112],
            "content": {"title_content": _text_node("Applications"), "level": 1},
        },
        {
            "type": "list",
            "bbox": [310, 120, 540, 210],
            "content": {
                "list_type": "text",
                "list_items": [
                    {"item_type": "text", "item_content": _text_node("• Industrial sensor front ends")},
                    {"item_type": "text", "item_content": _text_node("• Medical diagnostic monitors")},
                ],
            },
        },
        # 跨栏整宽图 + 行内 OMML 与未知 TeX 命令公式
        {
            "type": "paragraph",
            "bbox": [50, 230, 540, 265],
            "content": {
                "paragraph_content": _text_node(
                    r"Transfer gain $G = \frac{R_f}{R_i} + 1$ with extended term $\unknownMacroOp{x}$."
                )
            },
        },
        {
            "type": "image",
            "bbox": [60, 280, 530, 410],
            "content": {
                "image_source": {"path": "images/cross_col_banner.png"},
                "image_caption": _text_node("Figure 1 Cross-Column Functional Architecture"),
            },
        },
        # 小图标 + 缺图资产
        {
            "type": "image",
            "bbox": [60, 430, 120, 480],
            "content": {
                "image_source": {"path": "images/small_icon.png"},
                "image_caption": _text_node("Figure 2 Package Pin Indicator"),
            },
        },
        {
            "type": "image",
            "bbox": [60, 500, 300, 620],
            "content": {
                "image_source": {"path": "images/missing_diagram.png"},
                "image_caption": _text_node("Figure 2b Missing Source Asset"),
            },
        },
    ]

    page1 = [
        # 并排组图 + 长图注
        {
            "type": "image",
            "bbox": [50, 60, 270, 220],
            "content": {
                "image_source": {"path": "images/group_left.png"},
                "image_caption": _text_node(long_caption_text),
            },
        },
        {
            "type": "image",
            "bbox": [310, 60, 530, 220],
            "content": {
                "image_source": {"path": "images/group_right.png"},
                "image_caption": _text_node("Figure 4 Companion Frequency Response"),
            },
        },
        # 超高竖图
        {
            "type": "image",
            "bbox": [180, 250, 360, 680],
            "content": {
                "image_source": {"path": "images/tall_vertical.png"},
                "image_caption": _text_node("Figure 5 Tall Vertical Schematic"),
            },
        },
    ]

    page2 = [
        # 同页多表（合并格表 + 非法跨度容错表）
        {
            "type": "table",
            "bbox": [50, 50, 540, 230],
            "content": {
                "table_caption": _text_node("Table 1 Electrical Specifications"),
                "html": merged_html,
            },
        },
        {
            "type": "paragraph",
            "bbox": [50, 250, 540, 280],
            "content": {"paragraph_content": _text_node("Thermal ratings summary on the same page.")},
        },
        {
            "type": "table",
            "bbox": [50, 295, 540, 440],
            "content": {
                "table_caption": _text_node("Table 2 Thermal Ratings"),
                "html": tolerant_span_html,
            },
        },
        # 12 列超宽跨栏表（触发宽表自动横向节，随后正文恢复纵向）
        {
            "type": "table",
            "bbox": [40, 470, 560, 660],
            "content": {
                "table_caption": _text_node("Table 3 Wide Twelve-Column Timing Matrix"),
                "html": wide_html,
            },
        },
        {
            "type": "paragraph",
            "bbox": [50, 680, 540, 720],
            "content": {"paragraph_content": _text_node("Portrait body paragraph after wide landscape table.")},
        },
    ]

    page3 = [
        # 长表 + 跨页续表第 1 片
        {
            "type": "table",
            "bbox": [50, 40, 540, 420],
            "content": {
                "table_caption": _text_node("Table 4 Extended Parameter Table"),
                "html": long_html,
            },
        },
        {
            "type": "table",
            "bbox": [50, 450, 540, 740],
            "content": {
                "table_caption": _text_node("Table 5 Register Map"),
                "html": cont_p1_html,
            },
        },
    ]

    page4 = [
        # 跨页续表第 2 片 + 结尾正文
        {
            "type": "table",
            "bbox": [50, 60, 540, 260],
            "content": {
                "table_caption": _text_node("Table 5 Register Map (continued)"),
                "html": cont_p2_html,
            },
        },
        {
            "type": "paragraph",
            "bbox": [50, 300, 540, 340],
            "content": {"paragraph_content": _text_node("Final revision summary and ordering notes.")},
        },
    ]

    images = {
        "images/cross_col_banner.png": _make_png(640, 180, (30, 80, 150)),
        "images/small_icon.png": _make_png(48, 48, (180, 80, 40)),
        "images/group_left.png": _make_png(260, 180, (40, 130, 90)),
        "images/group_right.png": _make_png(260, 180, (90, 130, 40)),
        "images/tall_vertical.png": _make_png(220, 900, (100, 60, 140)),
    }
    return [page0, page1, page2, page3, page4], images


class CombinationRegressionMatrixTests(unittest.TestCase):
    """覆盖审计第 8 节输入结构 × 布局策略 × 五种模式 × 表格上下文 × 文档长度档的跨模块组合矩阵。"""

    def _convert_and_verify(
        self,
        input_path: Path,
        output_docx: Path,
        *,
        layout_strategy: str = STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
        translation_mode: str = "direct",
        table_context_mode: str = "best_effort",
    ) -> tuple[bytes, dict, DocumentIR, dict]:
        settings = Settings()
        req = FormalMinerUConversionRequest(
            input_path=input_path,
            output_path=output_docx,
            template_path=settings.default_template_path,
            layout_config_path=settings.layout_config_path,
            layout_strategy=layout_strategy,
            allow_missing_asset_notices=True,
            translation_mode=translation_mode,
            table_context_mode=table_context_mode,
            translation_provider=(
                DeterministicOfflineTranslationProvider() if translation_mode != "direct" else None
            ),
        )
        conv = convert_formal_mineru_package(req)
        word_bytes = output_docx.read_bytes()
        ir = DocumentIR.model_validate_json(conv.document_ir_path.read_text(encoding="utf-8"))
        validate_persisted_renderer_content(ir, word_bytes, conv.renderer_metadata)
        audit = inspect_docx_physical_integrity(
            word_bytes,
            layout_strategy=layout_strategy,
            renderer_metadata=conv.renderer_metadata,
            document_ir=ir,
        )
        return word_bytes, conv.renderer_metadata, ir, audit

    def test_mineru_format_matrix_legacy_v2_premerged(self) -> None:
        """覆盖 legacy、v2 与 v2_premerged 三类 MinerU 输入包自动发现与实物验证。"""
        legacy_blocks = [
            {"type": "text", "text": "1. Legacy Datasheet", "text_level": 1, "page_idx": 0, "bbox": [40, 40, 420, 68]},
            {"type": "text", "text": "Legacy voltage supply 5 V typical.", "page_idx": 0, "bbox": [40, 82, 500, 110]},
            {
                "type": "table",
                "table_body": "<table><tr><th>Item</th><th>Spec</th></tr><tr><td>VCC</td><td>5 V</td></tr></table>",
                "table_caption": ["Table 1 Legacy Parameters"],
                "page_idx": 0,
                "bbox": [40, 130, 500, 260],
            },
        ]
        v2_pages, v2_images = _build_rich_datasheet_v2_pages()
        premerged_pages, premerged_layout = _build_premerged_package_files()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus_dir = root / "corpus"
            out_dir = root / "out"

            legacy_dir = corpus_dir / "fmt_legacy"
            legacy_dir.mkdir(parents=True)
            (legacy_dir / "sample_content_list.json").write_text(json.dumps(legacy_blocks), encoding="utf-8")

            v2_dir = corpus_dir / "fmt_v2"
            v2_dir.mkdir(parents=True)
            (v2_dir / "sample_content_list_v2.json").write_text(json.dumps(v2_pages), encoding="utf-8")
            for rel, data in v2_images.items():
                target = v2_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)

            premerged_zip = corpus_dir / "fmt_premerged.zip"
            with zipfile.ZipFile(premerged_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("sample_content_list_v2.json", json.dumps(premerged_pages))
                archive.writestr("layout.json", json.dumps(premerged_layout))

            exit_code = run_corpus_audit.main([
                "--corpus-dir", str(corpus_dir),
                "--output-dir", str(out_dir),
                "--strict",
                "--no-write-docx",
            ])
            self.assertEqual(exit_code, 0)
            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["totals"]["format_counts"], {"v2": 1, "legacy": 1, "v2_premerged": 1})
            self.assertEqual(summary["totals"]["persisted_passed"], 3)
            self.assertEqual(summary["totals"]["physical_passed"], 3)
            by_id = {item["sample_id"]: item for item in summary["samples"]}
            self.assertEqual(by_id["fmt_premerged.zip"]["table_placeholders"], 0)
            self.assertGreaterEqual(by_id["fmt_v2"]["wide_table_landscape_sections"], 1)
            self.assertEqual(by_id["fmt_v2"]["two_col_sections"], 0)
            self.assertEqual(by_id["fmt_v2"]["column_breaks"], 0)

    def test_layout_strategy_matrix_strict_single_column_vs_compact_lists(self) -> None:
        """覆盖单栏、双栏、跨栏图/表在 strict_single_column/v1 与 single_column_flow/v1 下的行为差异。"""
        pages, images = _build_rich_datasheet_v2_pages()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "pkg"
            pkg.mkdir()
            (pkg / "sample_content_list_v2.json").write_text(json.dumps(pages), encoding="utf-8")
            for rel, data in images.items():
                target = pkg / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)

            # 1. strict_single_column/v1：零双栏节、零断栏、超宽表自动横向并恢复纵向
            _b1, _m1, _ir1, strict_audit = self._convert_and_verify(
                pkg,
                root / "strict.docx",
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            )
            self.assertTrue(strict_audit["physical_ok"], strict_audit["physical_failures"])
            self.assertEqual(strict_audit["two_col_sections"], 0)
            self.assertEqual(strict_audit["column_breaks"], 0)
            self.assertGreaterEqual(strict_audit["wide_table_landscape_sections"], 1)

            # 2. single_column_flow/v1：显式紧凑双栏可选策略同样满足实物完整性
            _b2, _m2, _ir2, compact_audit = self._convert_and_verify(
                pkg,
                root / "compact.docx",
                layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY,
            )
            self.assertTrue(compact_audit["physical_ok"], compact_audit["physical_failures"])
            self.assertGreaterEqual(compact_audit["two_col_sections"], 1)

    def test_image_budget_downscale_in_rich_document_passes_physical_audit(self) -> None:
        """覆盖超预算像素图片受控缩放后写入 DOCX 并通过持久化验真与 9 项实物校验。"""
        pages = [[
            {
                "type": "title",
                "bbox": [40, 40, 420, 66],
                "content": {"title_content": _text_node("1. Image Budget Verification"), "level": 1},
            },
            {
                "type": "image",
                "bbox": [40, 90, 460, 340],
                "content": {
                    "image_source": {"path": "images/oversized.png"},
                    "image_caption": _text_node("Figure 1 Oversized Source Image"),
                },
            },
        ]]
        # 使用可控小预算（max_image_pixels=40_000）触发 400x300（120_000 px）确定性缩放
        tight_budget = ImageResourceBudget(
            max_image_pixels=40_000,
            max_image_width=320,
            max_image_height=320,
            max_image_decoded_bytes=512 * 1024,
            max_image_group_bytes=2 * 1024 * 1024,
            max_docx_media_bytes=4 * 1024 * 1024,
        )
        settings = Settings()
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "oversized_img.zip"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("sample_content_list_v2.json", json.dumps(pages))
                archive.writestr("images/oversized.png", _make_png(400, 300, (60, 120, 180)))

            converter = MinerUToDocumentIRService(image_budget=tight_budget)
            conv_res = converter.convert_zip(
                zip_path,
                job_id="matrix_img_budget",
                source_file_id="src_img_budget",
                document_language="en",
                reviewable_table_structure=True,
                allow_missing_asset_notices=True,
            )
            downscaled_blocks = [
                blk for blk in conv_res.document.blocks
                if blk.type == "image" and blk.metadata.get("mineru_asset_downscaled_from") is not None
            ]
            self.assertEqual(len(downscaled_blocks), 1)

            asset_map = {asset.asset_id: asset.content for asset in conv_res.image_assets}
            render_res = DocumentIRWordRenderer().render_to_result(
                conv_res.document,
                template_path=settings.default_template_path,
                config_path=settings.layout_config_path,
                image_loader=lambda asset: asset_map.get(asset.id),
                options=DocumentIRRenderOptions(
                    document_language="en",
                    layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                ),
            )
            evidence = build_renderer_evidence(
                conv_res.document,
                render_res.content,
                formula_report=render_res.formula_report,
                render_result=render_res,
                image_layout_report=render_res.image_layout_report,
            )
            validate_persisted_renderer_content(conv_res.document, render_res.content, evidence)
            audit = inspect_docx_physical_integrity(
                render_res.content,
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                renderer_metadata=evidence,
                document_ir=conv_res.document,
            )
            self.assertTrue(audit["physical_ok"], audit["physical_failures"])

    def test_five_modes_and_table_context_modes_on_rich_structures(self) -> None:
        """覆盖 direct + 4 种翻译方向（en2zh/ru2zh/zh2en/zh2ru）× table_context_mode（off/best_effort/strict）。"""
        pages, images = _build_rich_datasheet_v2_pages()
        # 为中译英/中译俄补充中文段落，确保四方向均有可翻译自然语言
        pages[0].append({
            "type": "paragraph",
            "bbox": [50, 640, 540, 675],
            "content": {"paragraph_content": _text_node("本器件适用于高精度工业测量系统，工作电压为 5 V。")},
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "pkg"
            pkg.mkdir()
            (pkg / "sample_content_list_v2.json").write_text(json.dumps(pages, ensure_ascii=False), encoding="utf-8")
            for rel, data in images.items():
                target = pkg / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)

            # 五种模式（默认 best_effort 表格上下文）
            for mode in ("direct", "en2zh", "ru2zh", "zh2en", "zh2ru"):
                with self.subTest(mode=mode, table_context_mode="best_effort"):
                    _b, _m, _ir, audit = self._convert_and_verify(
                        pkg,
                        root / f"out_{mode}.docx",
                        translation_mode=mode,
                        table_context_mode="best_effort",
                    )
                    self.assertTrue(audit["physical_ok"], f"{mode}: {audit['physical_failures']}")
                    self.assertEqual(audit["two_col_sections"], 0)
                    self.assertEqual(audit["column_breaks"], 0)

            # 同一翻译方向对比 off / strict 表格上下文模式
            for tcm in ("off", "strict"):
                with self.subTest(mode="en2zh", table_context_mode=tcm):
                    _b, _m, _ir, audit = self._convert_and_verify(
                        pkg,
                        root / f"out_en2zh_{tcm}.docx",
                        translation_mode="en2zh",
                        table_context_mode=tcm,
                    )
                    self.assertTrue(audit["physical_ok"], f"en2zh/{tcm}: {audit['physical_failures']}")

    def test_document_length_tiers_1_20_100_200_pages(self) -> None:
        """覆盖 1 页、20 页、100 页与 200 页轻量合成文档，验证长文档渲染与 9 项 DOCX 实物检查。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for page_count in (1, 20, 100, 200):
                with self.subTest(page_count=page_count):
                    pages: list[list[dict]] = []
                    for page_idx in range(page_count):
                        page_blocks: list[dict] = [
                            {
                                "type": "paragraph",
                                "bbox": [50, 60, 520, 95],
                                "content": {
                                    "paragraph_content": _text_node(
                                        f"Section body text on page {page_idx + 1} with reference 3.3 V."
                                    )
                                },
                            }
                        ]
                        # 仅在稀疏页插入轻量表，既覆盖多页表格又不产生过度 I/O 拖慢单测
                        if page_idx in {0, page_count - 1} or (page_count >= 100 and page_idx % 50 == 0):
                            page_blocks.append({
                                "type": "table",
                                "bbox": [50, 120, 520, 240],
                                "content": {
                                    "table_caption": _text_node(f"Table P{page_idx + 1} Summary"),
                                    "html": (
                                        "<table><tr><th>Key</th><th>Val</th></tr>"
                                        f"<tr><td>P{page_idx + 1}</td><td>1.8 V</td></tr></table>"
                                    ),
                                },
                            })
                        pages.append(page_blocks)

                    pkg = root / f"doc_{page_count}p"
                    pkg.mkdir()
                    (pkg / "sample_content_list_v2.json").write_text(json.dumps(pages), encoding="utf-8")
                    _b, meta, ir, audit = self._convert_and_verify(
                        pkg,
                        root / f"doc_{page_count}p.docx",
                    )
                    self.assertEqual(len(ir.pages), page_count)
                    self.assertEqual(meta["layout_missing_block_ids"], [])
                    self.assertEqual(meta["layout_duplicate_block_ids"], [])
                    self.assertTrue(audit["physical_ok"], f"{page_count}p: {audit['physical_failures']}")


if __name__ == "__main__":
    unittest.main()
