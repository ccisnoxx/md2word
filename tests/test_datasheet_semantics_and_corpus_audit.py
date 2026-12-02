"""三语数据手册语义词表外置与仓外样本巡检脚本的脱敏自动化测试（覆盖 V1–V5）。"""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree
import zipfile

from PIL import Image

from app.core.config import Settings
from app.services.document_ir.caption_reconciler import reconcile_captions
from app.services.document_ir.mineru_converter import MinerUToDocumentIRService
from app.services.renderer import DocumentIRRenderOptions, DocumentIRWordRenderer
from app.services.renderer.datasheet_semantics import (
    DATASHEET_SEMANTICS_VERSION,
    figure_prose_ref_regex,
    is_feature_list_heading_text,
    is_multilang_toc_title_text,
    load_datasheet_semantics,
    standalone_figure_caption_regex,
)
from app.services.renderer.layout_plan import LEGACY_LAYOUT_STRATEGY, SINGLE_COLUMN_LAYOUT_STRATEGY
from app.services.renderer.render_evidence import build_renderer_evidence, validate_persisted_renderer_content
from app.services.renderer.render_evidence_validation import ensure_renderer_integrity
from scripts.dev import run_corpus_audit


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _w_tag(local: str) -> str:
    return f"{{{_W_NS}}}{local}"


def _make_png_bytes(width: int = 320, height: int = 200, color: tuple[int, int, int] = (40, 110, 190)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _text_node(text: str) -> list[dict[str, str]]:
    return [{"type": "text", "content": text}]


def _write_mineru_package_dir(
    target_dir: Path,
    pages: list[list[dict]],
    *,
    images: dict[str, bytes] | None = None,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "sample_content_list_v2.json").write_text(
        json.dumps(pages, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    for rel_path, content in (images or {}).items():
        img_file = target_dir / rel_path
        img_file.parent.mkdir(parents=True, exist_ok=True)
        img_file.write_bytes(content)
    return target_dir


def _write_mineru_package_zip(
    zip_path: Path,
    pages: list[list[dict]],
    *,
    images: dict[str, bytes] | None = None,
) -> Path:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("sample_content_list_v2.json", json.dumps(pages, ensure_ascii=False))
        for rel_path, content in (images or {}).items():
            archive.writestr(rel_path, content)
    return zip_path


def _build_redacted_russian_mineru_pages() -> list[list[dict]]:
    """构造覆盖俄文特征/应用双栏、目录、连写图注、跨族图注回绑与独立短图注的脱敏 v2 样例。"""
    page0 = [
        {
            "type": "title",
            "bbox": [60, 40, 520, 72],
            "content": {"title_content": _text_node("KR140UD7 Техническое описание"), "level": 1},
        },
        {
            "type": "paragraph",
            "bbox": [60, 82, 360, 102],
            "content": {"paragraph_content": _text_node("Прецизионный операционный усилитель")},
        },
        # 左栏：Характеристики + 3 条短列表项
        {
            "type": "title",
            "bbox": [50, 140, 260, 162],
            "content": {"title_content": _text_node("Характеристики"), "level": 1},
        },
        {
            "type": "list",
            "bbox": [50, 170, 270, 260],
            "content": {
                "list_type": "text",
                "list_items": [
                    {"item_type": "text", "item_content": _text_node("• Напряжение питания: 3 В – 15 В")},
                    {"item_type": "text", "item_content": _text_node("• Ток потребления: 1.2 мА")},
                    {"item_type": "text", "item_content": _text_node("• Диапазон температур: -40 °C до +125 °C")},
                ],
            },
        },
        # 右栏：Применение + 2 条短列表项
        {
            "type": "title",
            "bbox": [310, 140, 540, 162],
            "content": {"title_content": _text_node("Применение"), "level": 1},
        },
        {
            "type": "list",
            "bbox": [310, 170, 540, 250],
            "content": {
                "list_type": "text",
                "list_items": [
                    {"item_type": "text", "item_content": _text_node("• Промышленная автоматика")},
                    {"item_type": "text", "item_content": _text_node("• Измерительные приборы")},
                ],
            },
        },
        # 俄文目录区
        {
            "type": "title",
            "bbox": [50, 320, 220, 344],
            "content": {"title_content": _text_node("Содержание"), "level": 1},
        },
        {
            "type": "paragraph",
            "bbox": [50, 355, 520, 375],
            "content": {"paragraph_content": _text_node("1. Описание .... 2")},
        },
    ]
    page1 = [
        {
            "type": "title",
            "bbox": [50, 40, 280, 64],
            "content": {"title_content": _text_node("1. Описание"), "level": 1},
        },
        # 同页两张并排图，第一张连写俄文图注 Рисунок 1 / Рисунок 2，第二张无图注
        {
            "type": "image",
            "bbox": [50, 90, 270, 240],
            "content": {
                "image_source": {"path": "images/fig1.png"},
                "image_caption": _text_node(
                    "Рисунок 1 Структурная схема Рисунок 2 Типовая схема включения"
                ),
            },
        },
        {
            "type": "image",
            "bbox": [310, 90, 530, 240],
            "content": {
                "image_source": {"path": "images/fig2.png"},
                "image_caption": [],
            },
        },
        # 独立短俄文图注段落 vs 正文引用句（反例）
        {
            "type": "paragraph",
            "bbox": [50, 280, 360, 300],
            "content": {"paragraph_content": _text_node("Рис. 4 Внешний вид корпуса")},
        },
        {
            "type": "paragraph",
            "bbox": [50, 315, 520, 338],
            "content": {"paragraph_content": _text_node("Рис. 4 показывает расположение выводов")},
        },
    ]
    page2 = [
        # 上方无图注图片 + 下方表格首部误挂 Рис. 3 + Таблица 1
        {
            "type": "image",
            "bbox": [80, 60, 460, 200],
            "content": {
                "image_source": {"path": "images/fig3.png"},
                "image_caption": [],
            },
        },
        {
            "type": "table",
            "bbox": [50, 230, 540, 380],
            "content": {
                "table_caption": _text_node("Рис. 3 Временная диаграмма Таблица 1 Электрические параметры"),
                "html": (
                    "<table>"
                    "<tr><td>Параметр</td><td>Мин.</td><td>Тип.</td><td>Макс.</td></tr>"
                    "<tr><td>Ucc</td><td>3.0 В</td><td>5.0 В</td><td>15.0 В</td></tr>"
                    "</table>"
                ),
            },
        },
    ]
    return [page0, page1, page2]


class DatasheetSemanticsAndCorpusAuditTests(unittest.TestCase):
    """覆盖 V1 YAML 校验、V2 俄文三语适配、V4 一键巡检聚合与 V5 基线回归 Diff。"""

    def test_v1_semantics_yaml_loads_and_fails_closed_on_invalid_configs(self) -> None:
        config = load_datasheet_semantics()
        self.assertEqual(config.version, DATASHEET_SEMANTICS_VERSION)
        self.assertTrue({"zh", "en", "ru"}.issubset(config.languages))

        # 正例：中/英/俄短标题与目录标题
        for title in (
            "产品特点",
            "1. 主要性能",
            "Key Features",
            "Typical Applications",
            "Характеристики",
            "1. Основные характеристики",
            "Область применения",
        ):
            self.assertTrue(is_feature_list_heading_text(title), title)

        # 反例：非列表标题与长俄文正文句
        for non_heading in (
            "特征曲线",
            "Характеристики устройства подробно описаны в разделе 5.",
            "Характеристики устройства.",
        ):
            self.assertFalse(is_feature_list_heading_text(non_heading), non_heading)

        # 目录标题正反例
        for toc in ("目录", "Table of Contents", "Содержание", "Оглавление"):
            self.assertTrue(is_multilang_toc_title_text(toc), toc)
        for non_toc in ("Содержание .... 5", "Содержание документа подробно описано ниже."):
            self.assertFalse(is_multilang_toc_title_text(non_toc), non_toc)

        # 独立短图注与正文引用动词正反例
        fig_re = standalone_figure_caption_regex()
        ref_re = figure_prose_ref_regex()
        for cap in ("图 46 数据直读", "Fig. 3 Typical Curve", "Рисунок 1 Структурная схема", "Рис. 2 Схема"):
            self.assertIsNotNone(fig_re.match(cap), cap)
            self.assertIsNone(ref_re.search(cap), cap)
        for prose in (
            "图 22 给出了效率曲线",
            "Figure 1 shows the block diagram",
            "На рисунке 1 показано распределение",
            "Рис. 4 показывает расположение выводов",
        ):
            self.assertIsNotNone(ref_re.search(prose), prose)

        # 失败关闭校验：缺键 / 未知键 / 空词表 / 缺语言 / 缺失文件均显式抛 ValueError
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            missing_file = tmp_dir / "missing.yaml"
            with self.assertRaises(ValueError):
                load_datasheet_semantics(missing_file)

            unknown_key = tmp_dir / "unknown.yaml"
            unknown_key.write_text('version: "datasheet-semantics/v1"\nextra_flag: true\nlanguages: {}\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_datasheet_semantics(unknown_key)

            missing_ru = tmp_dir / "missing_ru.yaml"
            base_dict = config.model_dump(mode="python")
            base_dict["languages"].pop("ru")
            missing_ru.write_text(json.dumps(base_dict, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_datasheet_semantics(missing_ru)

            empty_list = tmp_dir / "empty_list.yaml"
            bad_dict = config.model_dump(mode="python")
            bad_dict["languages"]["ru"]["toc_titles"] = []
            empty_list.write_text(json.dumps(bad_dict, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_datasheet_semantics(empty_list)

    def test_v2_russian_datasheet_end_to_end_and_legacy_isolation(self) -> None:
        settings = Settings()
        png_bytes = _make_png_bytes()
        pages = _build_redacted_russian_mineru_pages()
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = _write_mineru_package_zip(
                Path(tmp) / "russian_sample.zip",
                pages,
                images={"images/fig1.png": png_bytes, "images/fig2.png": png_bytes, "images/fig3.png": png_bytes},
            )
            converter = MinerUToDocumentIRService()
            converted = converter.convert_zip(
                zip_path,
                job_id="test_ru_job",
                source_file_id="test_ru_src",
                document_language="ru",
                reviewable_table_structure=True,
                allow_missing_asset_notices=True,
            )
            document_ir = converted.document
            images_by_id = {asset.asset_id: asset.content for asset in converted.image_assets}

            # 1) 验证连写俄文图注（Рисунок 1 / 2）与跨族表图回绑（Рис. 3 + Таблица 1）
            img_blocks = [block for block in document_ir.blocks if block.type == "image"]
            tbl_blocks = [block for block in document_ir.blocks if block.type == "table"]
            self.assertEqual(len(img_blocks), 3)
            self.assertEqual(img_blocks[0].captions, ["Рисунок 1 Структурная схема"])
            self.assertEqual(img_blocks[1].captions, ["Рисунок 2 Типовая схема включения"])
            self.assertEqual(img_blocks[2].captions, ["Рис. 3 Временная диаграмма"])
            self.assertEqual(len(tbl_blocks), 1)
            self.assertEqual(tbl_blocks[0].captions, ["Таблица 1 Электрические параметры"])

            # 2) single_column_flow/v1 正式渲染与持久化验真
            render_result = DocumentIRWordRenderer().render_to_result(
                document_ir,
                template_path=settings.default_template_path,
                config_path=settings.layout_config_path,
                image_loader=lambda asset: images_by_id.get(asset.id),
                options=DocumentIRRenderOptions(
                    document_language="ru",
                    layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY,
                ),
            )
            evidence = build_renderer_evidence(
                document_ir,
                render_result.content,
                formula_report=render_result.formula_report,
                render_result=render_result,
                image_layout_report=render_result.image_layout_report,
            )
            ensure_renderer_integrity(evidence)
            validate_persisted_renderer_content(document_ir, render_result.content, evidence)

            # 3) 校验 DOCX XML：保留 1 个俄文特征/应用双栏节、目录用 TOC Heading、独立俄文短图注居中、正文引用句保持正文
            with zipfile.ZipFile(BytesIO(render_result.content), "r") as archive:
                doc_root = ElementTree.fromstring(archive.read("word/document.xml"))
                styles_root = ElementTree.fromstring(archive.read("word/styles.xml"))
            style_id_to_name = {
                (el.get(_w_tag("styleId")) or "").strip(): (
                    (name_el.get(_w_tag("val")) if (name_el := el.find(_w_tag("name"))) is not None else "") or ""
                ).strip()
                for el in styles_root.findall(_w_tag("style"))
            }
            sect_cols = [
                int(cols.get(_w_tag("num")) or "1")
                for sect in doc_root.findall(f".//{_w_tag('sectPr')}")
                if (cols := sect.find(_w_tag("cols"))) is not None
            ]
            self.assertIn(2, sect_cols, "俄文 Характеристики/Применение 双栏列表区应保留局部双栏")

            # 核对渲染计划决策与实际 DOCX XML 样式：目录用 TOC Heading、独立短俄文图注居中、反例正文引用句保持正文
            decisions_by_block = {d.block_id: d for d in render_result.plan.decisions}
            blocks_by_text = {(block.text or "").strip(): block for block in document_ir.blocks if block.text}
            toc_block = blocks_by_text["Содержание"]
            self.assertEqual(decisions_by_block[toc_block.id].text_policies[0].mode, "toc_title")

            toc_xml_style_names = [
                style_id_to_name.get((p_style.get(_w_tag("val")) or "").strip(), p_style.get(_w_tag("val")) or "")
                for p in doc_root.findall(f".//{_w_tag('p')}")
                if "".join(t.text or "" for t in p.iter(_w_tag("t"))).strip() == "Содержание"
                and (p_pr := p.find(_w_tag("pPr"))) is not None
                and (p_style := p_pr.find(_w_tag("pStyle"))) is not None
            ]
            self.assertTrue(
                any(val.lower().replace(" ", "") == "tocheading" for val in toc_xml_style_names),
                f"俄文目录标题 Содержание 应套用 TOC Heading 样式，实际为: {toc_xml_style_names}",
            )

            standalone_cap = blocks_by_text["Рис. 4 Внешний вид корпуса"]
            self.assertEqual(decisions_by_block[standalone_cap.id].text_policies[0].style_group, "caption")

            prose_ref = blocks_by_text["Рис. 4 показывает расположение выводов"]
            self.assertEqual(decisions_by_block[prose_ref.id].text_policies[0].style_group, "normal")

        # 4) 隔离性验证：默认 reconcile_captions(raw_blocks)（legacy 1-arg 路径）不拆分无换行俄文连写图注
        raw_blocks = [
            {
                "type": "image",
                "page_idx": 0,
                "bbox": [50, 90, 270, 240],
                "_mineru_source": {"source_index": 0, "json_pointer": "/0/0"},
                "content": {"image_caption": _text_node("Рисунок 1 A Рисунок 2 B")},
            },
            {
                "type": "image",
                "page_idx": 0,
                "bbox": [310, 90, 530, 240],
                "_mineru_source": {"source_index": 1, "json_pointer": "/0/1"},
                "content": {"image_caption": []},
            },
        ]
        legacy_reconciled = reconcile_captions(raw_blocks)
        self.assertEqual(legacy_reconciled[0].captions, ["Рисунок 1 A Рисунок 2 B"])
        self.assertEqual(legacy_reconciled[1].captions, [])

        single_col_reconciled = reconcile_captions(raw_blocks, allow_inline_caption_split=True)
        self.assertEqual(single_col_reconciled[0].captions, ["Рисунок 1 A"])
        self.assertEqual(single_col_reconciled[1].captions, ["Рисунок 2 B"])

    def test_v4_and_v5_corpus_audit_aggregation_and_baseline_regression_diff(self) -> None:
        png_bytes = _make_png_bytes()
        sample_a_pages = [[
            {
                "type": "title",
                "bbox": [50, 40, 300, 65],
                "content": {"title_content": _text_node("1. Specifications"), "level": 1},
            },
            {
                "type": "paragraph",
                "bbox": [50, 80, 480, 105],
                "content": {"paragraph_content": _text_node(r"Formula $x = \fooBarCmd{1} + \frac{a}{b}$ and $y = \alpha + 1$.")},
            },
            {
                "type": "image",
                "bbox": [50, 120, 300, 240],
                "content": {
                    "image_source": {"path": "images/ok.png"},
                    "image_caption": _text_node("Figure 1 Block Diagram"),
                },
            },
            {
                "type": "table",
                "bbox": [50, 260, 520, 360],
                "content": {
                    "table_caption": _text_node("Table 1 Electrical Characteristics"),
                    "html": "<table><tr><td>Param</td><td>Val</td></tr><tr><td>VCC</td><td>5 V</td></tr></table>",
                },
            },
        ]]
        sample_b_pages = [[
            {
                "type": "title",
                "bbox": [50, 40, 300, 65],
                "content": {"title_content": _text_node("1. Overview"), "level": 1},
            },
            {
                "type": "paragraph",
                "bbox": [50, 80, 480, 110],
                "content": {"paragraph_content": _text_node(r"Equations $u = \fooBarCmd{2}$ and $v = \bazOp{3}$.")},
            },
            {
                "type": "image",
                "bbox": [50, 130, 300, 240],
                "content": {
                    "image_source": {"path": "images/missing_asset.png"},
                    "image_caption": _text_node("Figure 1 Missing Asset Case"),
                },
            },
        ]]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            corpus_dir = tmp_dir / "corpus"
            out_dir = tmp_dir / "out"
            _write_mineru_package_dir(corpus_dir / "vendor_a", sample_a_pages, images={"images/ok.png": png_bytes})
            _write_mineru_package_zip(corpus_dir / "vendor_b.zip", sample_b_pages, images={})

            baseline_file = tmp_dir / "baseline.json"
            exit_code = run_corpus_audit.main([
                "--corpus-dir", str(corpus_dir),
                "--output-dir", str(out_dir),
                "--write-baseline", str(baseline_file),
            ])
            self.assertEqual(exit_code, 0)
            self.assertTrue((out_dir / "summary.json").is_file())
            self.assertTrue((out_dir / "report.md").is_file())
            self.assertTrue(baseline_file.is_file())

            summary_raw = (out_dir / "summary.json").read_text(encoding="utf-8")
            report_raw = (out_dir / "report.md").read_text(encoding="utf-8")
            # 确认汇总产物不含用户主目录路径与文档正文句子
            self.assertNotIn("/Users/", summary_raw)
            self.assertNotIn("/Users/", report_raw)
            self.assertNotIn("Electrical Characteristics", summary_raw)

            summary = json.loads(summary_raw)
            self.assertEqual(summary["totals"]["sample_count"], 2)
            self.assertEqual(summary["totals"]["persisted_passed"], 2)
            self.assertEqual(summary["totals"]["missing_notice_images"], 1)
            self.assertEqual(summary["totals"]["formula_fallbacks"], 3)
            top_tex = {item["key"]: item["count"] for item in summary["top_issues"]["missing_tex_commands"]}
            self.assertEqual(top_tex.get(r"\fooBarCmd"), 2)
            self.assertEqual(top_tex.get(r"\bazOp"), 1)

            # V5-a：与自身基线对比无退化，返回 0
            no_reg_code = run_corpus_audit.main([
                "--corpus-dir", str(corpus_dir),
                "--output-dir", str(out_dir),
                "--baseline", str(baseline_file),
                "--fail-on-regression",
                "--no-write-docx",
            ])
            self.assertEqual(no_reg_code, 0)

            # V5-b：构造历史更优基线触发退化告警并返回退出码 2
            better_baseline = json.loads(baseline_file.read_text(encoding="utf-8"))
            for sample in better_baseline["samples"]:
                if sample["sample_id"] == "vendor_a":
                    sample["formula_fallbacks"] = 0
                if sample["sample_id"] == "vendor_b.zip":
                    sample["missing_notice_images"] = 0
            better_baseline_path = tmp_dir / "better_baseline.json"
            better_baseline_path.write_text(json.dumps(better_baseline, ensure_ascii=False, indent=2), encoding="utf-8")

            reg_code = run_corpus_audit.main([
                "--corpus-dir", str(corpus_dir),
                "--output-dir", str(out_dir),
                "--baseline", str(better_baseline_path),
                "--fail-on-regression",
                "--no-write-docx",
            ])
            self.assertEqual(reg_code, 2)
            diff_summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            regressions = {(r["sample_id"], r["metric"], r["severity"]) for r in diff_summary["diff"]["regressions"]}
            self.assertIn(("vendor_a", "formula_fallbacks", "quality"), regressions)
            self.assertIn(("vendor_b.zip", "missing_notice_images", "blocking"), regressions)

    def test_v8_corpus_audit_strict_and_regression_gates_reject_empty_missing_and_failed_new_samples(self) -> None:
        sample_ok = [[
            {
                "type": "title",
                "bbox": [50, 40, 300, 65],
                "content": {"title_content": _text_node("1. Overview"), "level": 1},
            },
            {
                "type": "paragraph",
                "bbox": [50, 80, 480, 110],
                "content": {"paragraph_content": _text_node("Normal paragraph body.")},
            },
        ]]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            empty_dir = tmp_dir / "empty_corpus"
            empty_dir.mkdir()
            corpus_dir = tmp_dir / "corpus"
            out_dir = tmp_dir / "out"
            _write_mineru_package_dir(corpus_dir / "vendor_a", sample_ok, images={})
            _write_mineru_package_dir(corpus_dir / "vendor_b", sample_ok, images={})
            baseline_file = tmp_dir / "baseline.json"

            # 1. 默认探索模式：即使空目录仍保持向后兼容退出码 0
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(empty_dir),
                    "--output-dir", str(out_dir),
                    "--no-write-docx",
                ]),
                0,
            )

            # 2. --strict 对空目录返回 2，并输出 empty_sample_set
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(empty_dir),
                    "--output-dir", str(out_dir),
                    "--strict",
                    "--no-write-docx",
                ]),
                2,
            )
            empty_summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual([item["code"] for item in empty_summary["gate_failures"]], ["empty_sample_set"])

            # 3. 写入完整 2 样本基线，并用 --strict（无基线/有基线）验证全通过返回 0
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(corpus_dir),
                    "--output-dir", str(out_dir),
                    "--write-baseline", str(baseline_file),
                    "--strict",
                    "--no-write-docx",
                ]),
                0,
            )
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(corpus_dir),
                    "--output-dir", str(out_dir),
                    "--baseline", str(baseline_file),
                    "--strict",
                    "--no-write-docx",
                ]),
                0,
            )
            full_report = (out_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("基线匹配样本数：`2`", full_report)
            self.assertIn("验收门禁：PASS", full_report)

            # 4. 显式 --filter 命中基线子集：--fail-on-regression 允许子集回归通过（0），--strict --baseline 拒绝缺项（2）
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(corpus_dir),
                    "--output-dir", str(out_dir),
                    "--baseline", str(baseline_file),
                    "--filter", "vendor_a",
                    "--fail-on-regression",
                    "--no-write-docx",
                ]),
                0,
            )
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(corpus_dir),
                    "--output-dir", str(out_dir),
                    "--baseline", str(baseline_file),
                    "--filter", "vendor_a",
                    "--strict",
                    "--no-write-docx",
                ]),
                2,
            )
            strict_filtered = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [item["code"] for item in strict_filtered["gate_failures"]],
                ["missing_baseline_samples"],
            )

            # 5. 无 --filter 时缺失基线样本：--fail-on-regression 返回 2（missing_baseline_samples）
            partial_dir = tmp_dir / "partial_corpus"
            _write_mineru_package_dir(partial_dir / "vendor_a", sample_ok, images={})
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(partial_dir),
                    "--output-dir", str(out_dir),
                    "--baseline", str(baseline_file),
                    "--fail-on-regression",
                    "--no-write-docx",
                ]),
                2,
            )
            partial_summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [item["code"] for item in partial_summary["gate_failures"]],
                ["missing_baseline_samples"],
            )

            # 6. 基线样本交集为空（全为陌生新样本）：--fail-on-regression 返回 2（含 empty_baseline_overlap）
            disjoint_dir = tmp_dir / "disjoint_corpus"
            _write_mineru_package_dir(disjoint_dir / "vendor_z", sample_ok, images={})
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(disjoint_dir),
                    "--output-dir", str(out_dir),
                    "--baseline", str(baseline_file),
                    "--filter", "vendor_z",
                    "--fail-on-regression",
                    "--no-write-docx",
                ]),
                2,
            )
            disjoint_summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("empty_baseline_overlap", [item["code"] for item in disjoint_summary["gate_failures"]])

            # 7. 新增样本 persisted_ok=False（不在基线交集中）：--fail-on-regression 与 --strict 均返回 2
            failed_new_dir = corpus_dir / "vendor_broken"
            failed_new_dir.mkdir(parents=True, exist_ok=True)
            (failed_new_dir / "sample_content_list_v2.json").write_text("{invalid json", encoding="utf-8")
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(corpus_dir),
                    "--output-dir", str(out_dir),
                    "--baseline", str(baseline_file),
                    "--fail-on-regression",
                    "--no-write-docx",
                ]),
                2,
            )
            broken_summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            codes = {item["code"]: item for item in broken_summary["gate_failures"]}
            self.assertIn("persisted_verification_failed", codes)
            self.assertIn("vendor_broken", codes["persisted_verification_failed"]["samples"])
            broken_report = (out_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("严格验收门禁", broken_report)
            self.assertIn("persisted_verification_failed", broken_report)

    def test_v9_write_baseline_protects_existing_baseline_on_gate_failure_and_supports_force_flag(self) -> None:
        """验证严格巡检失败绝不覆盖既有基线（哈希不变），仅显式强制参数才覆写并保持退出码 2。"""
        import hashlib

        sample_ok = [[
            {
                "type": "title",
                "bbox": [50, 40, 300, 65],
                "content": {"title_content": _text_node("1. Overview"), "level": 1},
            },
            {
                "type": "paragraph",
                "bbox": [50, 80, 480, 110],
                "content": {"paragraph_content": _text_node("Normal paragraph body.")},
            },
        ]]
        sample_regressed = [[
            {
                "type": "title",
                "bbox": [50, 40, 300, 65],
                "content": {"title_content": _text_node("1. Overview"), "level": 1},
            },
            {
                "type": "image",
                "bbox": [50, 80, 320, 260],
                "content": {"image_source": {"path": "images/missing_fig.png"}},
            },
        ]]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            corpus_dir = tmp_dir / "corpus"
            out_dir = tmp_dir / "out"
            _write_mineru_package_dir(corpus_dir / "vendor_a", sample_ok, images={})
            _write_mineru_package_dir(corpus_dir / "vendor_b", sample_ok, images={})
            baseline_file = tmp_dir / "baseline.json"

            # 0. 单独传 --force-write-failing-baseline 缺少 --write-baseline 返回参数错误 1
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(corpus_dir),
                    "--output-dir", str(out_dir),
                    "--force-write-failing-baseline",
                    "--no-write-docx",
                ]),
                1,
            )

            # 1. 全通过时 --write-baseline（无需手传 --strict）隐式严格验收通过并原子写入基线，且无残留 .tmp 文件
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(corpus_dir),
                    "--output-dir", str(out_dir),
                    "--write-baseline", str(baseline_file),
                    "--no-write-docx",
                ]),
                0,
            )
            self.assertTrue(baseline_file.exists())
            self.assertEqual(list(tmp_dir.glob("*.tmp")), [])
            original_hash = hashlib.sha256(baseline_file.read_bytes()).hexdigest()
            passed_summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(passed_summary["baseline_write"]["status"], "written")

            # 2. 空目录仅传 --write-baseline：隐式严格门禁拦截，退出码 2 且不创建新基线文件
            empty_dir = tmp_dir / "empty"
            empty_dir.mkdir()
            never_created = tmp_dir / "empty_baseline.json"
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(empty_dir),
                    "--output-dir", str(out_dir),
                    "--write-baseline", str(never_created),
                    "--no-write-docx",
                ]),
                2,
            )
            self.assertFalse(never_created.exists())

            # 3. 发生指标退化且 --baseline 与 --write-baseline 指向同一文件：返回 2 且原基线哈希完全不变
            _write_mineru_package_dir(corpus_dir / "vendor_b", sample_regressed, images={})
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(corpus_dir),
                    "--output-dir", str(out_dir),
                    "--baseline", str(baseline_file),
                    "--write-baseline", str(baseline_file),
                    "--fail-on-regression",
                    "--no-write-docx",
                ]),
                2,
            )
            self.assertEqual(hashlib.sha256(baseline_file.read_bytes()).hexdigest(), original_hash)
            skipped_summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(skipped_summary["baseline_write"]["status"], "skipped_gate_failed")
            self.assertIn("baseline_regression", [item["code"] for item in skipped_summary["gate_failures"]])
            skipped_report = (out_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("基线写入：已跳过", skipped_report)

            # 4. 显式传入 --force-write-failing-baseline：允许原子覆写失败基线，但退出码仍为 2
            self.assertEqual(
                run_corpus_audit.main([
                    "--corpus-dir", str(corpus_dir),
                    "--output-dir", str(out_dir),
                    "--baseline", str(baseline_file),
                    "--write-baseline", str(baseline_file),
                    "--fail-on-regression",
                    "--force-write-failing-baseline",
                    "--no-write-docx",
                ]),
                2,
            )
            self.assertNotEqual(hashlib.sha256(baseline_file.read_bytes()).hexdigest(), original_hash)
            self.assertEqual(list(tmp_dir.glob("*.tmp")), [])
            forced_summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(forced_summary["baseline_write"]["status"], "forced_on_gate_failure")
            forced_report = (out_dir / "report.md").read_text(encoding="utf-8")
            self.assertIn("强制覆写", forced_report)

    def test_v10_multiformat_discovery_supports_legacy_v2_and_premerged_packages(self) -> None:
        """验证巡检可同时发现 legacy content_list.json、v2 与 v2_premerged 样本并准确统计来源分布。"""
        legacy_blocks = [
            {"type": "text", "text": "1. Legacy Overview", "text_level": 1, "page_idx": 0, "bbox": [40, 40, 400, 65]},
            {"type": "text", "text": "Legacy MinerU package paragraph body.", "page_idx": 0, "bbox": [40, 80, 500, 110]},
            {
                "type": "table",
                "table_body": "<table><tr><td>Pin</td><td>Name</td></tr><tr><td>1</td><td>VCC</td></tr></table>",
                "table_caption": ["Table 1 Legacy Pinout"],
                "page_idx": 0,
                "bbox": [40, 130, 500, 240],
            },
        ]
        v2_pages = [[
            {
                "type": "title",
                "bbox": [40, 40, 400, 65],
                "content": {"title_content": _text_node("1. V2 Overview"), "level": 1},
            },
            {
                "type": "paragraph",
                "bbox": [40, 80, 500, 110],
                "content": {"paragraph_content": _text_node("Modern MinerU v2 sample body.")},
            },
        ]]
        p0_pre = (
            "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
            "<tr><td>1</td><td>VDD</td><td>Supply</td></tr></table>"
        )
        p1_pre = (
            "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
            "<tr><td>2</td><td>GND</td><td>Ground</td></tr></table>"
        )
        merged_html = (
            "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
            "<tr><td>1</td><td>VDD</td><td>Supply</td></tr>"
            "<tr><td>2</td><td>GND</td><td>Ground</td></tr></table>"
        )
        premerged_pages = [
            [
                {
                    "type": "paragraph",
                    "bbox": [40, 20, 960, 70],
                    "content": {"paragraph_content": _text_node("Before premerged table.")},
                },
                {
                    "type": "table",
                    "bbox": [100, 100, 900, 600],
                    "content": {
                        "table_caption": _text_node("Table 1. Pin Map"),
                        "html": merged_html,
                        "image_source": {"path": "images/"},
                    },
                },
            ],
            [
                {
                    "type": "table",
                    "bbox": [100, 100, 900, 400],
                    "content": {"html": "", "image_source": {"path": "images/"}},
                },
                {
                    "type": "paragraph",
                    "bbox": [40, 460, 960, 520],
                    "content": {"paragraph_content": _text_node("After premerged table.")},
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

        premerged_layout = {
            "_version_name": "3.4.4",
            "pdf_info": [
                {
                    "page_idx": 0,
                    "page_size": [500, 800],
                    "preproc_blocks": [_ltbl(0, [50, 80, 450, 480], p0_pre, caption="Table 1. Pin Map")],
                    "para_blocks": [_ltbl(0, [50, 80, 450, 480], merged_html, caption="Table 1. Pin Map")],
                },
                {
                    "page_idx": 1,
                    "page_size": [500, 800],
                    "preproc_blocks": [_ltbl(0, [50, 80, 450, 320], p1_pre)],
                    "para_blocks": [_ltbl(0, [50, 80, 450, 320], None, deleted=True)],
                },
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            corpus_dir = tmp_dir / "corpus"
            out_dir = tmp_dir / "out"

            # 1. legacy 解压目录
            legacy_dir = corpus_dir / "legacy_vendor"
            legacy_dir.mkdir(parents=True)
            (legacy_dir / "legacy_content_list.json").write_text(json.dumps(legacy_blocks, ensure_ascii=False), encoding="utf-8")

            # 2. 同时含 v2 与 legacy 的目录：必须 v2 优先且仅算 1 个样本
            both_dir = corpus_dir / "v2_with_legacy"
            _write_mineru_package_dir(both_dir, v2_pages)
            (both_dir / "legacy_content_list.json").write_text(json.dumps(legacy_blocks, ensure_ascii=False), encoding="utf-8")

            # 3. v2_premerged zip 包（含 layout.json）
            premerged_zip = corpus_dir / "premerged_vendor.zip"
            with zipfile.ZipFile(premerged_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("sample_content_list_v2.json", json.dumps(premerged_pages, ensure_ascii=False))
                archive.writestr("layout.json", json.dumps(premerged_layout, ensure_ascii=False))

            code = run_corpus_audit.main([
                "--corpus-dir", str(corpus_dir),
                "--output-dir", str(out_dir),
                "--strict",
                "--no-write-docx",
            ])
            self.assertEqual(code, 0)
            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["totals"]["sample_count"], 3)
            self.assertEqual(summary["totals"]["persisted_passed"], 3)
            self.assertEqual(summary["totals"]["physical_passed"], 3)
            by_id = {item["sample_id"]: item for item in summary["samples"]}
            self.assertEqual(by_id["legacy_vendor"]["mineru_input_format"], "legacy")
            self.assertEqual(by_id["v2_with_legacy"]["mineru_input_format"], "v2")
            self.assertEqual(by_id["premerged_vendor.zip"]["mineru_input_format"], "v2_premerged")
            self.assertTrue(by_id["premerged_vendor.zip"]["has_layout_json"])
            self.assertEqual(summary["totals"]["format_counts"], {"v2": 1, "legacy": 1, "v2_premerged": 1})

    def test_v11_offline_multimode_audit_and_legacy_baseline_compatibility(self) -> None:
        """验证 --mode all 离线五模式巡检严格通过且无正文/路径泄露，并兼容旧版 corpus-audit/v1 基线。"""
        pages = [[
            {
                "type": "title",
                "bbox": [40, 40, 420, 66],
                "content": {"title_content": _text_node("1. Overview"), "level": 1},
            },
            {
                "type": "paragraph",
                "bbox": [40, 80, 500, 110],
                "content": {"paragraph_content": _text_node("Operating supply voltage is 3.3 V with low ripple.")},
            },
            {
                "type": "table",
                "bbox": [40, 130, 520, 260],
                "content": {
                    "table_caption": _text_node("Table 1 Summary"),
                    "html": "<table><tr><th>Param</th><th>Value</th></tr><tr><td>Supply</td><td>3.3 V</td></tr></table>",
                },
            },
        ]]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            corpus_dir = tmp_dir / "corpus"
            out_dir = tmp_dir / "out"
            _write_mineru_package_dir(corpus_dir / "sample_one", pages)

            # 1. --mode all 五模式全通过
            code = run_corpus_audit.main([
                "--corpus-dir", str(corpus_dir),
                "--output-dir", str(out_dir),
                "--mode", "all",
                "--table-context-mode", "best_effort",
                "--strict",
                "--no-write-docx",
            ])
            self.assertEqual(code, 0)
            summary_raw = (out_dir / "summary.json").read_text(encoding="utf-8")
            report_raw = (out_dir / "report.md").read_text(encoding="utf-8")
            self.assertNotIn(str(Path.home()), summary_raw)
            self.assertNotIn(str(Path.home()), report_raw)
            self.assertNotIn("Operating supply voltage", summary_raw)
            summary = json.loads(summary_raw)
            self.assertEqual(summary["modes"], ["direct", "en2zh", "ru2zh", "zh2en", "zh2ru"])
            self.assertEqual(summary["translation_provider"], "offline_deterministic")
            self.assertEqual(summary["totals"]["sample_count"], 5)
            self.assertEqual(summary["totals"]["persisted_passed"], 5)
            self.assertEqual(summary["totals"]["physical_passed"], 5)

            # 2. 构造不含新字段的历史 corpus-audit/v1 基线，验证直转对比向后兼容且无误报退化
            legacy_baseline = {
                "schema_version": "corpus-audit/v1",
                "corpus_label": "corpus",
                "layout_strategy": "strict_single_column/v1",
                "totals": {"sample_count": 1, "persisted_passed": 1, "persisted_failed": 0},
                "top_issues": {},
                "samples": [
                    {
                        "sample_id": "sample_one",
                        "persisted_ok": True,
                        "table_placeholders": 0,
                        "table_blockers": 0,
                        "missing_notice_tables": 0,
                        "missing_notice_images": 0,
                        "formula_fallbacks": 0,
                        "empty_paragraphs": 0,
                        "uncaptioned_images": 0,
                        "tbl_header_count": 1,
                        "tbl_header_eligible_count": 1,
                        "toc_heading_style_ok": None,
                    }
                ],
            }
            legacy_baseline_path = tmp_dir / "legacy_baseline.json"
            legacy_baseline_path.write_text(json.dumps(legacy_baseline, ensure_ascii=False), encoding="utf-8")
            compat_code = run_corpus_audit.main([
                "--corpus-dir", str(corpus_dir),
                "--output-dir", str(out_dir),
                "--baseline", str(legacy_baseline_path),
                "--strict",
                "--no-write-docx",
            ])
            self.assertEqual(compat_code, 0)

    def test_v12_strict_gate_blocks_on_physical_audit_failure_and_protects_baseline(self) -> None:
        """验证当 DOCX 实物校验失败时，严格门禁返回 2、登记 physical_audit_failed 且拒绝覆写既有基线。"""
        fake_summary = run_corpus_audit.build_corpus_summary(
            corpus_label="synthetic",
            layout_strategy="strict_single_column/v1",
            samples=[
                {
                    "entry_id": "broken_phys",
                    "sample_id": "broken_phys",
                    "mineru_input_format": "v2",
                    "mode": "direct",
                    "persisted_ok": True,
                    "physical_ok": False,
                    "physical_failures": ["strict_single_column_violation:two_col=1,column_breaks=1"],
                    "column_breaks": 1,
                    "two_col_sections": 1,
                }
            ],
        )
        failures = run_corpus_audit.evaluate_audit_gate(
            fake_summary,
            None,
            strict=True,
            fail_on_regression=False,
            filtered=False,
        )
        self.assertEqual([item["code"] for item in failures], ["physical_audit_failed"])
        self.assertEqual(failures[0]["samples"], ["broken_phys"])


if __name__ == "__main__":
    unittest.main()
