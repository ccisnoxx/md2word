"""共享 DOCX 实物 XML 校验器与离线确定性翻译替身专项单元测试（第五批 Phase A）。"""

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
from app.services.document_ir.models import DocumentIR
from app.services.renderer.layout_plan import (
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
)
from scripts.dev.docx_physical_audit import PHYSICAL_CHECK_NAMES, inspect_docx_physical_integrity
from scripts.dev.formal_mineru_conversion import (
    DeterministicOfflineTranslationProvider,
    FormalMinerUConversionRequest,
    convert_formal_mineru_package,
)


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _make_png_bytes(width: int = 160, height: int = 100) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=(30, 90, 160)).save(buf, format="PNG")
    return buf.getvalue()


def _text_node(text: str) -> list[dict[str, str]]:
    return [{"type": "text", "content": text}]


def _rewrite_docx_member(docx_bytes: bytes, member_name: str, transform) -> bytes:
    out = BytesIO()
    with zipfile.ZipFile(BytesIO(docx_bytes), "r") as zin, zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == member_name:
                data = transform(data)
                if data is None:
                    continue
            zout.writestr(info, data)
    return out.getvalue()


def _drop_docx_member(docx_bytes: bytes, predicate) -> bytes:
    out = BytesIO()
    with zipfile.ZipFile(BytesIO(docx_bytes), "r") as zin, zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            if predicate(info.filename):
                continue
            zout.writestr(info, zin.read(info.filename))
    return out.getvalue()


class DocxPhysicalAuditTests(unittest.TestCase):
    """覆盖 9 项 DOCX 实物 XML 自动检查的正向通过与定向破坏拦截。"""

    def _build_sample_docx(
        self,
        *,
        layout_strategy: str = STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
        wide_table: bool = False,
        translation_mode: str = "direct",
        table_context_mode: str = "best_effort",
    ) -> tuple[bytes, dict, DocumentIR]:
        settings = Settings()
        cols = 12 if wide_table else 3
        header_cells = "".join(f"<th>Col_{i}_Param_LongName</th>" for i in range(cols))
        data_cells = "".join(f"<td>{i + 1}.25 mV</td>" for i in range(cols))
        table_html = f"<table><tr>{header_cells}</tr><tr>{data_cells}</tr></table>"

        pages = [[
            {
                "type": "title",
                "bbox": [50, 40, 480, 66],
                "content": {"title_content": _text_node("1. Device Specifications"), "level": 1},
            },
            {
                "type": "paragraph",
                "bbox": [50, 80, 500, 110],
                "content": {"paragraph_content": _text_node("Supply voltage VCC = 3.3 V to 5.0 V with low noise.")},
            },
            {
                "type": "image",
                "bbox": [50, 120, 320, 240],
                "content": {
                    "image_source": {"path": "images/fig1.png"},
                    "image_caption": _text_node("Figure 1 Functional Block Diagram"),
                },
            },
            {
                "type": "table",
                "bbox": [50, 260, 540, 390],
                "content": {
                    "table_caption": _text_node("Table 1 Electrical Characteristics"),
                    "html": table_html,
                },
            },
            {
                "type": "paragraph",
                "bbox": [50, 410, 500, 445],
                "content": {"paragraph_content": _text_node("Following portrait paragraph after table.")},
            },
        ]]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "sample"
            pkg.mkdir()
            (pkg / "sample_content_list_v2.json").write_text(json.dumps(pages, ensure_ascii=False), encoding="utf-8")
            (pkg / "images").mkdir()
            (pkg / "images" / "fig1.png").write_bytes(_make_png_bytes())
            out_docx = root / "out.docx"
            req = FormalMinerUConversionRequest(
                input_path=pkg,
                output_path=out_docx,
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
            result = convert_formal_mineru_package(req)
            docx_bytes = out_docx.read_bytes()
            ir = DocumentIR.model_validate_json(result.document_ir_path.read_text(encoding="utf-8"))
            return docx_bytes, result.renderer_metadata, ir

    def test_valid_strict_single_column_and_wide_table_landscape_pass_all_9_checks(self) -> None:
        docx_bytes, meta, ir = self._build_sample_docx(wide_table=True)
        audit = inspect_docx_physical_integrity(
            docx_bytes,
            layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            renderer_metadata=meta,
            document_ir=ir,
        )
        self.assertTrue(audit["physical_ok"], audit["physical_failures"])
        self.assertEqual(set(audit["physical_checks"]), set(PHYSICAL_CHECK_NAMES))
        self.assertEqual(audit["two_col_sections"], 0)
        self.assertEqual(audit["column_breaks"], 0)
        self.assertGreaterEqual(audit["wide_table_landscape_sections"], 1)
        self.assertTrue(audit["physical_checks"]["landscape_restoration_ok"])
        self.assertEqual(audit["physical_failures"], [])

    def test_detects_strict_single_column_two_col_and_column_break_violations(self) -> None:
        docx_bytes, meta, ir = self._build_sample_docx(wide_table=False)

        def inject_two_col_and_break(raw_xml: bytes) -> bytes:
            root = ElementTree.fromstring(raw_xml)
            body = root.find(f"{{{_W_NS}}}body")
            assert body is not None
            sect_pr = body.find(f"{{{_W_NS}}}sectPr")
            assert sect_pr is not None
            cols = sect_pr.find(f"{{{_W_NS}}}cols")
            if cols is None:
                cols = ElementTree.SubElement(sect_pr, f"{{{_W_NS}}}cols")
            cols.set(f"{{{_W_NS}}}num", "2")
            p_el = ElementTree.Element(f"{{{_W_NS}}}p")
            r_el = ElementTree.SubElement(p_el, f"{{{_W_NS}}}r")
            br_el = ElementTree.SubElement(r_el, f"{{{_W_NS}}}br")
            br_el.set(f"{{{_W_NS}}}type", "column")
            body.insert(len(list(body)) - 1, p_el)
            return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)

        corrupted = _rewrite_docx_member(docx_bytes, "word/document.xml", inject_two_col_and_break)
        audit = inspect_docx_physical_integrity(
            corrupted,
            layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            renderer_metadata=meta,
            document_ir=ir,
        )
        self.assertFalse(audit["physical_ok"])
        self.assertFalse(audit["physical_checks"]["strict_single_column_ok"])
        self.assertGreaterEqual(audit["two_col_sections"], 1)
        self.assertEqual(audit["column_breaks"], 1)

        # 非严格单栏策略下不把双栏判为 strict_single_column_ok 失败
        non_strict = inspect_docx_physical_integrity(
            corrupted,
            layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY,
        )
        self.assertTrue(non_strict["physical_checks"]["strict_single_column_ok"])

    def test_detects_duplicate_and_unclosed_bookmarks(self) -> None:
        docx_bytes, meta, ir = self._build_sample_docx()

        def inject_bad_bookmarks(raw_xml: bytes) -> bytes:
            text = raw_xml.decode("utf-8")
            bad = (
                '<w:p>'
                '<w:bookmarkStart w:id="99901" w:name="dup_bm"/>'
                '<w:bookmarkStart w:id="99901" w:name="dup_bm"/>'
                '<w:bookmarkEnd w:id="99902"/>'
                '</w:p></w:body>'
            )
            return text.replace("</w:body>", bad, 1).encode("utf-8")

        corrupted = _rewrite_docx_member(docx_bytes, "word/document.xml", inject_bad_bookmarks)
        audit = inspect_docx_physical_integrity(
            corrupted,
            layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            renderer_metadata=meta,
            document_ir=ir,
        )
        self.assertFalse(audit["physical_ok"])
        self.assertFalse(audit["physical_checks"]["bookmark_integrity_ok"])
        joined = " ".join(audit["physical_failures"])
        self.assertIn("bookmark_duplicate_id", joined)
        self.assertIn("bookmark_duplicate_name", joined)

    def test_detects_missing_image_media_target(self) -> None:
        docx_bytes, meta, ir = self._build_sample_docx()
        corrupted = _drop_docx_member(docx_bytes, lambda name: name.startswith("word/media/"))
        audit = inspect_docx_physical_integrity(
            corrupted,
            layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            renderer_metadata=meta,
            document_ir=ir,
        )
        self.assertFalse(audit["physical_ok"])
        self.assertFalse(audit["physical_checks"]["image_rels_ok"])
        self.assertTrue(any(item.startswith("image_media_missing:") for item in audit["physical_failures"]))

    def test_detects_table_grid_column_mismatch(self) -> None:
        docx_bytes, meta, ir = self._build_sample_docx()

        def break_tbl_grid(raw_xml: bytes) -> bytes:
            root = ElementTree.fromstring(raw_xml)
            first_tbl = root.find(f".//{{{_W_NS}}}tbl")
            assert first_tbl is not None
            grid = first_tbl.find(f"{{{_W_NS}}}tblGrid")
            assert grid is not None
            cols = grid.findall(f"{{{_W_NS}}}gridCol")
            assert len(cols) >= 2
            grid.remove(cols[-1])
            return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)

        corrupted = _rewrite_docx_member(docx_bytes, "word/document.xml", break_tbl_grid)
        audit = inspect_docx_physical_integrity(
            corrupted,
            layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            renderer_metadata=meta,
            document_ir=ir,
        )
        self.assertFalse(audit["physical_ok"])
        self.assertFalse(audit["physical_checks"]["table_grid_consistent"])
        self.assertTrue(any(item.startswith("table_grid_mismatch:") for item in audit["physical_failures"]))

    def test_detects_landscape_not_restored_to_portrait(self) -> None:
        docx_bytes, meta, ir = self._build_sample_docx(wide_table=True)

        def force_trailing_section_landscape(raw_xml: bytes) -> bytes:
            root = ElementTree.fromstring(raw_xml)
            body = root.find(f"{{{_W_NS}}}body")
            assert body is not None
            trailing_sect = body.find(f"{{{_W_NS}}}sectPr")
            assert trailing_sect is not None
            pg_sz = trailing_sect.find(f"{{{_W_NS}}}pgSz")
            assert pg_sz is not None
            pg_sz.set(f"{{{_W_NS}}}orient", "landscape")
            pg_sz.set(f"{{{_W_NS}}}w", "16838")
            pg_sz.set(f"{{{_W_NS}}}h", "11906")
            return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)

        corrupted = _rewrite_docx_member(docx_bytes, "word/document.xml", force_trailing_section_landscape)
        audit = inspect_docx_physical_integrity(
            corrupted,
            layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            renderer_metadata=meta,
            document_ir=ir,
        )
        self.assertFalse(audit["physical_ok"])
        self.assertFalse(audit["physical_checks"]["landscape_restoration_ok"])

    def test_offline_deterministic_translation_passes_all_four_directions_and_physical_audit(self) -> None:
        for mode in ("en2zh", "ru2zh", "zh2en", "zh2ru"):
            with self.subTest(mode=mode):
                docx_bytes, meta, ir = self._build_sample_docx(
                    translation_mode=mode,
                    table_context_mode="best_effort",
                )
                audit = inspect_docx_physical_integrity(
                    docx_bytes,
                    layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                    renderer_metadata=meta,
                    document_ir=ir,
                )
                self.assertTrue(audit["physical_ok"], f"{mode}: {audit['physical_failures']}")
                # 确认译文确实生效而非原文透传
                body_texts = [block.text or "" for block in ir.blocks if block.type == "paragraph"]
                expected_marker = {"en2zh": "译文 ", "ru2zh": "译文 ", "zh2en": "Translated ", "zh2ru": "Перевод "}[mode]
                self.assertTrue(any(expected_marker in txt for txt in body_texts), f"{mode} 未写入译文标记")

    def test_offline_deterministic_provider_preserves_digit_adjacent_alnum_tokens_across_all_pairs(self) -> None:
        """回归测试：数字紧邻拉丁词（如 5abc、2D510A、100mm）与俄文混合文本在四方向离线翻译下不破坏受保护 token 计数。"""
        from app.domains.translation.document_ir_translator import DocumentIRTranslationService
        from app.services.document_ir.models import DocumentIRBlock, DocumentIRMetadata, DocumentIRPage

        doc = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_ru_edge", source_file_id="src_ru_edge", document_language="ru"),
            pages=[DocumentIRPage(index=0)],
            blocks=[
                DocumentIRBlock(
                    id="blk_0001",
                    type="paragraph",
                    order=0,
                    page_index=0,
                    text="Диод 5abc и корпус 2D510A, длина 100mm, тип 2x3cm.",
                ),
                DocumentIRBlock(
                    id="blk_0002",
                    type="paragraph",
                    order=1,
                    page_index=0,
                    text="5abc",
                ),
            ],
        )
        for pair in ("en2zh", "ru2zh", "zh2en", "zh2ru"):
            with self.subTest(language_pair=pair):
                service = DocumentIRTranslationService(
                    DeterministicOfflineTranslationProvider(),
                    table_context_mode="best_effort",
                )
                translated = service.translate(doc, term_version=None, language_pair=pair)
                self.assertIn("5abc", translated.blocks[0].text or "")
                self.assertIn("2D510A", translated.blocks[0].text or "")
                self.assertIn("5abc", translated.blocks[1].text or "")


if __name__ == "__main__":
    unittest.main()
