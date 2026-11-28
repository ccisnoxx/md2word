"""验证本地转换沙箱辅助脚本。"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock
from xml.etree import ElementTree

import json
import io
import os
import zipfile

from docx import Document

from app.services.document_ir.integrity import DocumentIntegrityError
from scripts.dev import (
    audit_conversion_sandbox,
    formal_mineru_conversion,
    migrate_md2word_main_sandbox,
    run_local_mineru_conversion,
    run_local_mineru_debug_config,
)


class LocalMinerUConversionCliTests(TestCase):
    def test_formal_adapter_consumes_reference_placeholder_and_rejects_missing_or_corrupt_source(self) -> None:
        from app.services.document_ir.table_placeholder import TablePlaceholderError
        from app.services.tables.evidence import read_table_evidence
        from tests.test_document_ir_mineru_converter_layout import MINIMAL_PNG_BYTES

        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "table-reference.zip"
            payload = [{"type": "table", "html": "", "img_path": "images/table.png",
                "bbox": [10, 20, 100, 120], "page_idx": 0}]
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("sample_content_list_v2.json", json.dumps(payload))
                archive.writestr("images/table.png", MINIMAL_PNG_BYTES)
            kwargs = dict(input_path=str(package), output_path=str(root / "reference.docx"),
                template_path=None, layout_config_path=None, subscript_config=None,
                no_template=True, use_mineru_header_footer=False, document_language="zh", translation_mode="direct")
            result = formal_mineru_conversion.run_conversion(**kwargs)
            self.assertEqual(result.image_assets, 0)
            self.assertEqual(result.renderer_metadata["render_trace_status"], "complete")
            self.assertEqual(result.renderer_metadata["table_placeholder_count"], 1)
            self.assertEqual(len(Document(result.output_docx_path).inline_shapes), 1)
            table = read_table_evidence(result.renderer_metadata["table_evidence"])
            self.assertEqual(table.status, "blocked")
            self.assertEqual(table.tables[0].render_state, "placeholder")
            self.assertEqual(table.tables[0].placeholders[0].source_kind, "mineru_reference")
            self.assertEqual([(flag.code, flag.severity) for flag in table.tables[0].flags
                if flag.producer == "table_placeholder"], [("table_noneditable_placeholder", "blocker")])

            for label, content in (("missing", None), ("corrupt", b"invalid-png")):
                with self.subTest(source=label):
                    with zipfile.ZipFile(package, "w") as archive:
                        archive.writestr("sample_content_list_v2.json", json.dumps(payload))
                        if content is not None:
                            archive.writestr("images/table.png", content)
                    output = root / f"rejected-{label}.docx"
                    kwargs["output_path"] = str(output)
                    with self.assertRaises(TablePlaceholderError) as raised:
                        formal_mineru_conversion.run_conversion(**kwargs)
                    self.assertEqual(raised.exception.code, "table_placeholder_source_unavailable")
                    self.assertFalse(output.exists())
                    self.assertFalse(output.with_suffix(".document-ir.json").exists())

    def test_formal_adapter_binds_explicit_pdf_crop_source_and_preserves_blocker(self) -> None:
        from dataclasses import replace

        from app.services.document_ir.table_placeholder import TablePlaceholderError
        from app.services.tables.evidence import read_table_evidence
        from tests.test_document_ir_mineru_converter_layout import _RecordingTableCropProvider

        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "prepared-crop.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("sample_content_list_v2.json", json.dumps([
                    {"type": "table", "html": "", "img_path": "",
                        "bbox": [10, 20, 100, 120], "page_idx": 0},
                ]))
                archive.writestr("layout.json", json.dumps({"pdf_info": [{"page_idx": 0, "page_size": [612, 792]}]}))
            crop = _RecordingTableCropProvider(formal_mineru_conversion.LOCAL_SOURCE_FILE_ID, [(612, 792)])
            kwargs = dict(input_path=str(package), template_path=None, layout_config_path=None,
                subscript_config=None, no_template=True, use_mineru_header_footer=False, document_language="zh")
            # 仅替换裁图执行，正式 converter、renderer 和证据认证都消费同一份显式来源。
            with mock.patch.object(formal_mineru_conversion, "PopplerPdfTableCropProvider", return_value=crop):
                result = formal_mineru_conversion.run_conversion(
                    **kwargs, output_path=str(root / "crop.docx"), placeholder_source=crop.source,
                )
                for invalid_source in (
                    replace(crop.source, file_id="other_source"),
                    replace(crop.source, checksum_sha256="sha256:" + "0" * 64),
                ):
                    output = root / "invalid-source.docx"
                    with self.assertRaises(TablePlaceholderError) as raised:
                        formal_mineru_conversion.run_conversion(
                            **kwargs, output_path=str(output), placeholder_source=invalid_source,
                        )
                    self.assertEqual(raised.exception.code, "table_placeholder_integrity_failed")
                    self.assertFalse(output.exists())
                    self.assertFalse(output.with_suffix(".document-ir.json").exists())
            request, = crop.requests
            self.assertEqual(request.source, crop.source)
            self.assertEqual(result.image_assets, 0)
            self.assertEqual(result.renderer_metadata["render_trace_status"], "complete")
            self.assertEqual(result.renderer_metadata["table_placeholder_count"], 1)
            self.assertEqual(len(Document(result.output_docx_path).inline_shapes), 1)
            table = read_table_evidence(result.renderer_metadata["table_evidence"])
            self.assertEqual(table.status, "blocked")
            binding, = table.tables[0].placeholders
            self.assertEqual(binding.source_kind, "source_pdf_crop")
            self.assertEqual(binding.source_pdf_sha256, crop.source.checksum_sha256)
            self.assertEqual([(flag.code, flag.severity) for flag in table.tables[0].flags
                if flag.producer == "table_placeholder"], [("table_noneditable_placeholder", "blocker")])

    def test_formal_adapter_keeps_v2_formula_table_contract_and_rejects_tampering(self) -> None:
        from dataclasses import replace
        import copy

        from app.services.renderer.content_contract import build_formula_source_coverage
        from app.services.renderer.layout_plan import build_layout_plan
        from app.services.renderer.logical_table_plan import build_content_table_plan
        from tests.test_formula_rendering import changed_docx, NS

        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "formula-package"
            package.mkdir()
            (package / "sample_content_list_v2.json").write_text(json.dumps([
                {"type": "text", "text": "Inline $x^2$", "bbox": [10, 20, 180, 60], "page_idx": 0},
                {"type": "table", "table_caption": ["Table 1: $V_{OUT}$"],
                    "table_body": "<table><tr><td>before $x^2$ after</td></tr></table>",
                    "bbox": [10, 80, 500, 140], "page_idx": 0},
                {"type": "equation", "latex": r"\frac{1}{2}",
                    "bbox": [10, 160, 180, 200], "page_idx": 0},
            ]), encoding="utf-8")
            kwargs = dict(input_path=str(package), output_path=str(root / "formula.docx"),
                template_path=None, layout_config_path=None, subscript_config=None,
                no_template=True, use_mineru_header_footer=False, document_language="en", translation_mode="direct")
            result = formal_mineru_conversion.run_conversion(**kwargs)
            metadata = result.renderer_metadata
            self.assertEqual(metadata["renderer_content_contract_version"], "renderer-content/v2")
            self.assertEqual(metadata["render_trace_status"], "complete")
            self.assertTrue(metadata["block_render_evidence"]["complete"])
            self.assertEqual(metadata["blocking_quality_flags"], [])
            self.assertEqual(metadata["formula_summary"]["omml_count"], 4)
            self.assertEqual(metadata["formula_summary"]["fallback_count"], 0)
            self.assertEqual(len(metadata["formula_source_coverage"]["entries"]), 4)
            self.assertIn("html/0/0", {entry["source"]["field"] for entry in metadata["formula_report"]["entries"]})
            self.assertEqual(len(Document(result.output_docx_path).tables), 1)

            original = formal_mineru_conversion._render_document

            def changed_result(document_ir, image_assets, request):
                rendered = original(document_ir, image_assets, request)
                report = copy.deepcopy(rendered.formula_report)
                if change == "source":
                    report["entries"][0]["source"]["block_id"] = "forged-source"
                    return replace(rendered, formula_report=report)

                def change_xml(xml):
                    if change == "formula":
                        xml.find(".//m:sSup/m:sup//m:t", NS).text = "3"
                    else:
                        next(node for node in xml.findall(".//w:tc//w:t", NS)
                            if node.text == "before ").text = "changed "

                content = changed_docx(rendered.content, change_xml)
                tables = build_content_table_plan(document_ir, build_layout_plan(document_ir))
                # 重建外层文件身份，让负例继续进入公式或正文来源校验。
                coverage = build_formula_source_coverage(document_ir, content, tables, report)
                return replace(rendered, content=content, formula_source_coverage=coverage)

            for change in ("formula", "body", "source"):
                kwargs["output_path"] = str(root / f"rejected-{change}.docx")
                with self.subTest(change=change), mock.patch.object(
                    formal_mineru_conversion, "_render_document", changed_result
                ), self.assertRaises(DocumentIntegrityError):
                    formal_mineru_conversion.run_conversion(**kwargs)
                self.assertFalse(Path(kwargs["output_path"]).exists())
                self.assertFalse(Path(kwargs["output_path"]).with_suffix(".document-ir.json").exists())

    def test_formal_adapter_saves_same_image_report_and_rejects_missing_inline(self) -> None:
        from tests.test_image_group_rendering import write_numbered_image_zip, change_docx, NS
        from app.services.renderer.word_renderer import DocumentIRWordRenderer
        from dataclasses import replace
        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "images.zip"
            write_numbered_image_zip(package, (24, 25))
            kwargs = dict(input_path=str(package), output_path=str(root / "images.docx"), template_path=None,
                layout_config_path=None, subscript_config=None, no_template=True, use_mineru_header_footer=False,
                document_language="zh", translation_mode="direct")
            result = formal_mineru_conversion.run_conversion(**kwargs)
            report = result.renderer_metadata["image_layout_report"]
            self.assertEqual(report["schema_version"], "image-layout/v1")
            self.assertEqual(report["render_inputs"]["schema_version"], "image-render-inputs/v1")
            self.assertEqual(result.renderer_metadata["layout_table_count"], 1)
            self.assertEqual(result.renderer_metadata["content_table_count"], 0)
            self.assertIn("图 24", Document(result.output_docx_path).tables[0].cell(0, 0).text)
            original = DocumentIRWordRenderer.render_to_result
            def remove_inline(renderer, *args, **options):
                rendered = original(renderer, *args, **options)
                def remove(root):
                    parent = next(node for node in root.iter() if node.find("./wp:inline", NS) is not None)
                    parent.remove(parent.find("./wp:inline", NS))
                return replace(rendered, content=change_docx(rendered.content, remove))
            kwargs["output_path"] = str(root / "rejected.docx")
            with mock.patch.object(DocumentIRWordRenderer, "render_to_result", remove_inline), self.assertRaises(DocumentIntegrityError):
                formal_mineru_conversion.run_conversion(**kwargs)
            self.assertFalse(Path(kwargs["output_path"]).exists())

    def test_build_conversion_kwargs_uses_official_runtime_contract(self) -> None:
        args = run_local_mineru_conversion.parse_args(
            [
                "--output",
                "out.docx",
                "--layout-config",
                "layout.yaml",
                "--translation-mode",
                "llm_en_to_zh",
                "--translation-trace-output",
                "trace.json",
                "mineru-package",
            ]
        )

        kwargs = run_local_mineru_conversion.build_conversion_kwargs(args)

        self.assertEqual(kwargs["input_path"], "mineru-package")
        self.assertEqual(kwargs["output_path"], "out.docx")
        self.assertEqual(kwargs["layout_config_path"], "layout.yaml")
        self.assertEqual(kwargs["layout_strategy"], "single_column_flow/v1")
        self.assertIs(kwargs["allow_missing_asset_notices"], True)
        self.assertEqual(kwargs["translation_mode"], "en2zh")
        self.assertEqual(kwargs["translation_trace_output"], "trace.json")

    def test_build_conversion_kwargs_supports_legacy_layout_strategy_override(self) -> None:
        args = run_local_mineru_conversion.parse_args(
            ["--layout-strategy", "legacy_source_layout/v1", "mineru-package"]
        )
        kwargs = run_local_mineru_conversion.build_conversion_kwargs(args)
        self.assertEqual(kwargs["layout_strategy"], "legacy_source_layout/v1")
        self.assertIs(kwargs["allow_missing_asset_notices"], False)

    def test_formal_adapter_single_column_strategy_with_missing_notice_outputs_openable_docx(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "missing-notice.zip"
            payload = [
                {"type": "text", "text": "Editable body before missing image.", "page_idx": 0},
                {"type": "image", "img_path": "images/absent.png", "image_caption": ["Figure 1. Absent"], "page_idx": 0},
            ]
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("sample_content_list_v2.json", json.dumps(payload))
            result = formal_mineru_conversion.run_conversion(
                input_path=str(package),
                output_path=str(root / "single_col.docx"),
                template_path=None,
                layout_config_path=None,
                subscript_config=None,
                no_template=True,
                use_mineru_header_footer=False,
                document_language="en",
                translation_mode="direct",
                layout_strategy="single_column_flow/v1",
                allow_missing_asset_notices=True,
            )
            self.assertEqual(result.renderer_metadata["layout_strategy"], "single_column_flow/v1")
            texts = [p.text for p in Document(result.output_docx_path).paragraphs if p.text.strip()]
            self.assertIn("Editable body before missing image.", texts)
            self.assertTrue(any("图片缺失或无法提取" in text for text in texts))

    def test_build_conversion_kwargs_accepts_ru2zh_alias(self) -> None:
        args = run_local_mineru_conversion.parse_args(
            [
                "--translation-mode",
                "llm_ru_to_zh",
                "--document-language",
                "ru",
                "mineru-package",
            ]
        )

        kwargs = run_local_mineru_conversion.build_conversion_kwargs(args)

        self.assertEqual(kwargs["translation_mode"], "ru2zh")
        self.assertEqual(kwargs["document_language"], "ru")

    def test_build_conversion_kwargs_accepts_input_from_environment(self) -> None:
        args = run_local_mineru_conversion.parse_args([])

        kwargs = run_local_mineru_conversion.build_conversion_kwargs(
            args,
            environ={run_local_mineru_conversion.DEFAULT_INPUT_ENV: "/tmp/mineru-package"},
        )

        self.assertEqual(kwargs["input_path"], "/tmp/mineru-package")

    def test_missing_input_fails_before_runtime_call(self) -> None:
        args = run_local_mineru_conversion.parse_args([])

        with self.assertRaises(ValueError):
            run_local_mineru_conversion.build_conversion_kwargs(args, environ={})

    def test_main_calls_formal_conversion_adapter(self) -> None:
        with mock.patch.object(run_local_mineru_conversion, "configure_logging") as configure_logging, mock.patch.object(
            run_local_mineru_conversion.formal_mineru_conversion,
            "run_conversion",
        ) as run_conversion:
            run_local_mineru_conversion.main(["/tmp/mineru-package", "--document-language", "en"])

        configure_logging.assert_called_once_with("INFO")
        run_conversion.assert_called_once()
        self.assertEqual(run_conversion.call_args.kwargs["input_path"], "/tmp/mineru-package")
        self.assertEqual(run_conversion.call_args.kwargs["document_language"], "en")

    def test_formal_adapter_converts_minimal_mineru_package_to_openable_docx(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            package = root / "mineru-package"
            package.mkdir()
            (package / "sample_content_list_v2.json").write_text(
                json.dumps(
                    [
                        {"type": "title", "text": "1 Features", "text_level": 1, "bbox": [72, 80, 180, 100], "page_idx": 0},
                        {"type": "text", "text": "Low noise precision amplifier", "bbox": [72, 120, 260, 150], "page_idx": 0},
                        {
                            "type": "table",
                            "table_caption": ["Table 1 Electrical characteristics"],
                            "table_body": "<table><tr><th>PARAMETER</th></tr><tr><td>VOS</td></tr></table>",
                            "bbox": [72, 170, 540, 260],
                            "page_idx": 0,
                        },
                        {"type": "equation", "latex": r"V_{OUT}=1", "bbox": [72, 280, 260, 310], "page_idx": 0},
                    ]
                ),
                encoding="utf-8",
            )
            output_path = root / "out.docx"

            result = formal_mineru_conversion.run_conversion(
                input_path=str(package),
                output_path=str(output_path),
                template_path=None,
                layout_config_path=None,
                subscript_config=None,
                no_template=True,
                use_mineru_header_footer=False,
                document_language="en",
                translation_mode="direct",
            )

            self.assertTrue(output_path.exists())
            self.assertTrue(result.document_ir_path.exists())
            self.assertEqual(result.renderer_metadata["blocking_quality_flags"], [])
            self.assertEqual(result.renderer_metadata["expected_layout_block_count"], 4)
            self.assertEqual(result.renderer_metadata["layout_block_count"], 4)
            rendered = Document(output_path)
            self.assertIn("Features", "\n".join(paragraph.text for paragraph in rendered.paragraphs))
            with zipfile.ZipFile(output_path) as docx_zip:
                document_xml = ElementTree.fromstring(docx_zip.read("word/document.xml"))
            word_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            math_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
            visible_runs = [run for run in document_xml.iter(f"{word_ns}r") if run.find(f".//{word_ns}t") is not None]
            self.assertTrue(visible_runs)
            for run in visible_runs:
                fonts = run.find(f"./{word_ns}rPr/{word_ns}rFonts")
                self.assertIsNotNone(fonts)
                self.assertEqual(fonts.get(f"{word_ns}eastAsia"), "宋体")
                self.assertEqual(fonts.get(f"{word_ns}ascii"), "Arial")
                self.assertEqual(fonts.get(f"{word_ns}hAnsi"), "Arial")
                self.assertEqual(fonts.get(f"{word_ns}cs"), "Times New Roman")
            math_runs = list(document_xml.iter(f"{math_ns}r"))
            self.assertTrue(math_runs)
            self.assertTrue(all(run.find(f".//{word_ns}rFonts") is None for run in math_runs))

    def test_formal_adapter_resolves_default_explicit_and_no_template_resources(self) -> None:
        default_template = Path("/tmp/default-template.docx")
        default_layout = Path("/tmp/default-layout.yaml")
        explicit_template = Path("/tmp/explicit-template.docx")
        explicit_layout = Path("/tmp/explicit-layout.yaml")
        converted = object()
        settings = mock.Mock(default_template_path=default_template, layout_config_path=default_layout)

        with mock.patch.object(formal_mineru_conversion, "Settings", return_value=settings), mock.patch.object(
            formal_mineru_conversion,
            "convert_formal_mineru_package",
            return_value=converted,
        ) as convert:
            default_result = formal_mineru_conversion.run_conversion(
                input_path="mineru-package",
                output_path="out.docx",
                template_path=None,
                layout_config_path=None,
                subscript_config=None,
                no_template=False,
                use_mineru_header_footer=False,
            )
            explicit_result = formal_mineru_conversion.run_conversion(
                input_path="mineru-package",
                output_path="out.docx",
                template_path=str(explicit_template),
                layout_config_path=str(explicit_layout),
                subscript_config=None,
                no_template=False,
                use_mineru_header_footer=False,
            )
            no_template_result = formal_mineru_conversion.run_conversion(
                input_path="mineru-package",
                output_path="out.docx",
                template_path=str(explicit_template),
                layout_config_path=None,
                subscript_config=None,
                no_template=True,
                use_mineru_header_footer=False,
            )

        self.assertIs(default_result, converted)
        self.assertIs(explicit_result, converted)
        self.assertIs(no_template_result, converted)
        default_request, explicit_request, no_template_request = [call.args[0] for call in convert.call_args_list]
        self.assertEqual(default_request.template_path, default_template)
        self.assertEqual(default_request.layout_config_path, default_layout)
        self.assertEqual(explicit_request.template_path, explicit_template.resolve())
        self.assertEqual(explicit_request.layout_config_path, explicit_layout.resolve())
        self.assertIsNone(no_template_request.template_path)
        self.assertEqual(no_template_request.layout_config_path, default_layout)

        missing_template_settings = mock.Mock(default_template_path=None, layout_config_path=default_layout)
        with mock.patch.object(formal_mineru_conversion, "Settings", return_value=missing_template_settings):
            with self.assertRaisesRegex(FileNotFoundError, "默认 Word 模板不存在"):
                formal_mineru_conversion.run_conversion(
                    input_path="mineru-package",
                    output_path="out.docx",
                    template_path=None,
                    layout_config_path=None,
                    subscript_config=None,
                    no_template=False,
                    use_mineru_header_footer=False,
                )

        missing_settings = mock.Mock(default_template_path=None, layout_config_path=None)
        with mock.patch.object(formal_mineru_conversion, "Settings", return_value=missing_settings):
            with self.assertRaisesRegex(FileNotFoundError, "默认版式配置文件不存在"):
                formal_mineru_conversion.run_conversion(
                    input_path="mineru-package",
                    output_path="out.docx",
                    template_path=None,
                    layout_config_path=None,
                    subscript_config=None,
                    no_template=True,
                    use_mineru_header_footer=False,
                )

    def test_formal_adapter_does_not_publish_docx_when_renderer_integrity_blocks(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            package = root / "mineru-package"
            package.mkdir()
            (package / "sample_content_list_v2.json").write_text(
                json.dumps([{"type": "text", "text": "Visible body", "bbox": [10, 20, 180, 60], "page_idx": 0}]),
                encoding="utf-8",
            )
            output_path = root / "blocked.docx"
            blocking_evidence = {
                "blocking_quality_flags": ["ir_docx_integrity:inline_shape_count_mismatch"],
                "docx_quality": {},
                "quality_flags": [],
            }

            with mock.patch.object(
                formal_mineru_conversion,
                "build_renderer_evidence",
                return_value=blocking_evidence,
            ), self.assertRaises(DocumentIntegrityError):
                formal_mineru_conversion.run_conversion(
                    input_path=str(package),
                    output_path=str(output_path),
                    template_path=None,
                    layout_config_path=None,
                    subscript_config=None,
                    no_template=True,
                    use_mineru_header_footer=False,
                    document_language="en",
                    translation_mode="direct",
                )

            self.assertFalse(output_path.exists())

    def test_formal_adapter_writes_translation_request_before_missing_key_failure(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            package = root / "mineru-package"
            package.mkdir()
            (package / "sample_content_list_v2.json").write_text(
                json.dumps([{"type": "text", "text": "Low noise amplifier", "bbox": [72, 80, 260, 110], "page_idx": 0}]),
                encoding="utf-8",
            )
            request_path = root / "translation-request.json"

            with mock.patch.dict(os.environ, {"OPENAI_API_KEY": ""}, clear=False):
                with self.assertRaises(RuntimeError):
                    formal_mineru_conversion.run_conversion(
                        input_path=str(package),
                        output_path=str(root / "out.docx"),
                        template_path=None,
                        layout_config_path=None,
                        subscript_config=None,
                        no_template=True,
                        use_mineru_header_footer=False,
                        document_language="en",
                        translation_mode="en2zh",
                        translation_request_output=str(request_path),
                        translation_api_key="",
                    )

            payload = json.loads(request_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], "document-ir-local-translation-request/v2")
            self.assertEqual(payload["language_pair"], "en2zh")
            self.assertEqual(payload["items"][0]["text"], "Low noise amplifier")


class LocalMinerUDebugConfigTests(TestCase):
    def test_repo_debug_configs_target_project_local_mineru_result(self) -> None:
        repo_root = Path.cwd()

        default_kwargs = run_local_mineru_debug_config.build_conversion_kwargs(
            repo_root / "scripts/dev/local_mineru_debug_config.json",
            repo_root=repo_root,
        )
        direct_kwargs = run_local_mineru_debug_config.build_conversion_kwargs(
            repo_root / "scripts/dev/local_mineru_debug_direct_config.json",
            repo_root=repo_root,
        )
        en2zh_kwargs = run_local_mineru_debug_config.build_conversion_kwargs(
            repo_root / "scripts/dev/local_mineru_debug_en2zh_config.json",
            repo_root=repo_root,
        )
        ru2zh_kwargs = run_local_mineru_debug_config.build_conversion_kwargs(
            repo_root / "scripts/dev/local_mineru_debug_ru2zh_config.json",
            repo_root=repo_root,
        )

        for kwargs in (default_kwargs, direct_kwargs, en2zh_kwargs, ru2zh_kwargs):
            self.assertIsNone(kwargs["template_path"])
            self.assertIsNone(kwargs["layout_config_path"])
        self.assertEqual(default_kwargs["translation_mode"], "direct")
        self.assertEqual(direct_kwargs["translation_mode"], "direct")
        self.assertEqual(en2zh_kwargs["translation_mode"], "en2zh")
        self.assertEqual(ru2zh_kwargs["translation_mode"], "ru2zh")
        self.assertEqual(default_kwargs["input_path"], direct_kwargs["input_path"])
        self.assertEqual(Path(direct_kwargs["input_path"]).relative_to(repo_root).parts[0], "mineru_result")
        self.assertEqual(Path(en2zh_kwargs["input_path"]).relative_to(repo_root).parts[0], "mineru_result")
        self.assertEqual(Path(ru2zh_kwargs["input_path"]).relative_to(repo_root).parts[0], "mineru_result")
        self.assertIn("tests/tmp/local_mineru_debug/direct", direct_kwargs["output_path"])
        self.assertIn("tests/tmp/local_mineru_debug/en2zh", en2zh_kwargs["output_path"])
        self.assertIn("tests/tmp/local_mineru_debug/ru2zh", ru2zh_kwargs["output_path"])
        self.assertIsNone(en2zh_kwargs["translation_api_key"])
        self.assertIsNone(ru2zh_kwargs["translation_api_key"])
        self.assertIsNotNone(en2zh_kwargs["translation_request_output"])
        self.assertIsNotNone(en2zh_kwargs["translation_trace_output"])
        self.assertIsNotNone(ru2zh_kwargs["translation_request_output"])
        self.assertIsNotNone(ru2zh_kwargs["translation_trace_output"])

    def test_pycharm_run_configs_reference_local_debug_configs(self) -> None:
        repo_root = Path.cwd()
        expectations = {
            "Local MinerU Direct.run.xml": "scripts/dev/local_mineru_debug_direct_config.json",
            "Local MinerU En2Zh.run.xml": "scripts/dev/local_mineru_debug_en2zh_config.json",
        }

        for filename, config_path in expectations.items():
            with self.subTest(filename=filename):
                tree = ElementTree.parse(repo_root / ".run" / filename)
                options = {option.attrib["name"]: option.attrib.get("value", "") for option in tree.findall(".//option[@name]")}

                self.assertEqual(options["SCRIPT_NAME"], "$PROJECT_DIR$/scripts/dev/run_local_mineru_debug_config.py")
                self.assertEqual(options["WORKING_DIRECTORY"], "$PROJECT_DIR$")
                self.assertIn(config_path, options["PARAMETERS"])

    def test_build_conversion_kwargs_resolves_relative_paths_from_official_repo(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            repo_root = Path(tmp_dir)
            config_path = repo_root / "local_mineru_debug_config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "input_path": "tests/fixtures/mineru-package",
                        "output_path": "tests/tmp/local_mineru_debug/out.docx",
                        "template": "resources/templates/default/datasheet_template.docx",
                        "layout_config": "resources/template_configs/datasheet_template.yaml",
                        "subscript_config": "resources/term_rules/subscripts_dictionary.yaml",
                        "translation_mode": "llm_en_to_zh",
                        "translation_trace_output": "tests/tmp/local_mineru_debug/trace.json",
                    }
                ),
                encoding="utf-8",
            )

            kwargs = run_local_mineru_debug_config.build_conversion_kwargs(config_path, repo_root=repo_root)

        self.assertEqual(kwargs["input_path"], str((repo_root / "tests/fixtures/mineru-package").resolve()))
        self.assertEqual(kwargs["output_path"], str((repo_root / "tests/tmp/local_mineru_debug/out.docx").resolve()))
        self.assertEqual(kwargs["template_path"], str((repo_root / "resources/templates/default/datasheet_template.docx").resolve()))
        self.assertEqual(kwargs["layout_config_path"], str((repo_root / "resources/template_configs/datasheet_template.yaml").resolve()))
        self.assertEqual(kwargs["translation_mode"], "en2zh")
        self.assertEqual(kwargs["translation_trace_output"], str((repo_root / "tests/tmp/local_mineru_debug/trace.json").resolve()))

    def test_build_conversion_kwargs_keeps_absolute_mineru_asset_path(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            repo_root = Path(tmp_dir)
            absolute_package = Path(tmp_dir) / "md2word_main" / "mineru_result" / "OPA228_P1.pdf-uuid"
            config_path = repo_root / "local_mineru_debug_config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "input_path": str(absolute_package),
                        "output_path": "tests/tmp/out.docx",
                        "document_language": "en",
                        "translation_mode": "direct",
                    }
                ),
                encoding="utf-8",
            )

            kwargs = run_local_mineru_debug_config.build_conversion_kwargs(config_path, repo_root=repo_root)

        self.assertEqual(kwargs["input_path"], str(absolute_package.resolve()))
        self.assertEqual(kwargs["document_language"], "en")
        self.assertEqual(kwargs["translation_mode"], "direct")

    def test_unknown_config_key_fails_before_runtime_call(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            config_path = Path(tmp_dir) / "local_mineru_debug_config.json"
            config_path.write_text(json.dumps({"input_path": "mineru", "surprise": True}), encoding="utf-8")

            with self.assertRaises(ValueError):
                run_local_mineru_debug_config.build_conversion_kwargs(config_path)

    def test_main_calls_formal_conversion_adapter_from_config(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            config_path = Path(tmp_dir) / "local_mineru_debug_config.json"
            config_path.write_text(json.dumps({"input_path": "/tmp/mineru-package", "log_level": "DEBUG"}), encoding="utf-8")

            with mock.patch.object(run_local_mineru_debug_config, "configure_logging") as configure_logging, mock.patch.object(
                run_local_mineru_debug_config.formal_mineru_conversion,
                "run_conversion",
            ) as run_conversion:
                run_local_mineru_debug_config.main(["--config", str(config_path)])

        configure_logging.assert_called_once_with("DEBUG")
        run_conversion.assert_called_once()
        self.assertEqual(run_conversion.call_args.kwargs["input_path"], str(Path("/tmp/mineru-package").resolve()))


class SandboxCliConfigurationTests(TestCase):
    def test_explicit_sandbox_root_works_without_environment(self) -> None:
        with TemporaryDirectory() as tmp_dir, mock.patch.dict(os.environ, clear=True):
            sandbox = str(Path(tmp_dir) / "sandbox with spaces")
            for module, command in ((audit_conversion_sandbox, ["samples"]), (migrate_md2word_main_sandbox, [])):
                with self.subTest(module=module.__name__):
                    args = module.parse_args(["--sandbox-root", sandbox, *command])
                    self.assertEqual(args.sandbox_root, sandbox)

    def test_environment_supplies_sandbox_root(self) -> None:
        with TemporaryDirectory() as tmp_dir, mock.patch.dict(os.environ, {"MD2WORD_SANDBOX_ROOT": tmp_dir}):
            self.assertEqual(audit_conversion_sandbox.parse_args(["samples"]).sandbox_root, tmp_dir)
            self.assertEqual(migrate_md2word_main_sandbox.parse_args([]).sandbox_root, tmp_dir)

    def test_explicit_sandbox_root_overrides_environment(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            sandbox = str(root / "explicit")
            with mock.patch.dict(os.environ, {"MD2WORD_SANDBOX_ROOT": str(root / "environment")}):
                self.assertEqual(
                    audit_conversion_sandbox.parse_args(["--sandbox-root", sandbox, "samples"]).sandbox_root,
                    sandbox,
                )
                self.assertEqual(
                    migrate_md2word_main_sandbox.parse_args(["--sandbox-root", sandbox]).sandbox_root,
                    sandbox,
                )

    def test_missing_or_empty_sandbox_configuration_has_chinese_error(self) -> None:
        for environment in ({}, {"MD2WORD_SANDBOX_ROOT": ""}):
            for module, command in ((audit_conversion_sandbox, ["samples"]), (migrate_md2word_main_sandbox, [])):
                with self.subTest(module=module.__name__, environment=environment):
                    stderr = io.StringIO()
                    with mock.patch.dict(os.environ, environment, clear=True), mock.patch("sys.stderr", stderr):
                        with self.assertRaises(SystemExit) as raised:
                            module.parse_args(command)
                    self.assertEqual(raised.exception.code, 2)
                    self.assertIn("必须通过 --sandbox-root 或环境变量 MD2WORD_SANDBOX_ROOT 指定沙盒目录", stderr.getvalue())


class ConversionSandboxAuditTests(TestCase):
    def test_drift_report_classifies_changed_and_one_sided_files(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            official = root / "official"
            sandbox = root / "sandbox"
            (official / "app" / "conversion").mkdir(parents=True)
            (sandbox / "app" / "conversion").mkdir(parents=True)
            (official / "app" / "conversion" / "same.py").write_text("same\n", encoding="utf-8")
            (sandbox / "app" / "conversion" / "same.py").write_text("same\n", encoding="utf-8")
            (official / "app" / "conversion" / "changed.py").write_text("official\n", encoding="utf-8")
            (sandbox / "app" / "conversion" / "changed.py").write_text("sandbox\n", encoding="utf-8")
            (official / "app" / "conversion" / "official_only.py").write_text("official\n", encoding="utf-8")
            (sandbox / "app" / "conversion" / "sandbox_only.py").write_text("sandbox\n", encoding="utf-8")
            (sandbox / "app" / "conversion" / "ignored.pyc").write_bytes(b"bytecode")

            report = audit_conversion_sandbox.build_drift_report(
                official,
                sandbox,
                ["app/conversion"],
            )

        self.assertTrue(report.has_drift)
        self.assertEqual(report.same_files, ["app/conversion/same.py"])
        self.assertEqual(report.changed_files, ["app/conversion/changed.py"])
        self.assertEqual(report.official_only_files, ["app/conversion/official_only.py"])
        self.assertEqual(report.sandbox_only_files, ["app/conversion/sandbox_only.py"])

    def test_sample_inventory_reports_pdfs_and_mineru_packages(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            sandbox = Path(tmp_dir)
            (sandbox / "test_pdf").mkdir()
            (sandbox / "test_pdf" / "OPA228_P1.pdf").write_bytes(b"%PDF-1.4\n")
            package = sandbox / "mineru_result" / "OPA228_P1.pdf-uuid"
            (package / "images").mkdir(parents=True)
            (package / "abc_content_list_v2.json").write_text("[]", encoding="utf-8")
            (package / "abc_content_list.json").write_text("[]", encoding="utf-8")
            (package / "abc_model.json").write_text("{}", encoding="utf-8")
            (package / "layout.json").write_text("{}", encoding="utf-8")
            (package / "block_list.json").write_text("[]", encoding="utf-8")
            (package / "full.md").write_text("# title\n", encoding="utf-8")
            (package / "images" / "plot.jpg").write_bytes(b"image")

            report = audit_conversion_sandbox.build_sample_inventory(sandbox)

        self.assertEqual(report.pdfs, ["OPA228_P1.pdf"])
        self.assertEqual(len(report.mineru_packages), 1)
        package_report = report.mineru_packages[0]
        self.assertEqual(package_report.candidate_pdf, "OPA228_P1.pdf")
        self.assertTrue(package_report.has_content_list_v2)
        self.assertTrue(package_report.has_content_list)
        self.assertTrue(package_report.has_model_json)
        self.assertTrue(package_report.has_layout_json)
        self.assertTrue(package_report.has_block_list_json)
        self.assertTrue(package_report.has_full_markdown)
        self.assertEqual(package_report.image_count, 1)

    def test_thin_shell_report_blocks_active_duplicate_sources(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            sandbox = Path(tmp_dir)
            for relative_path in ("mineru_to_docx.py", "sandbox_config.json", "README.md"):
                (sandbox / relative_path).write_text("", encoding="utf-8")
            for relative_path in ("test_pdf", "mineru_result", "out", "app"):
                (sandbox / relative_path).mkdir(parents=True)

            report = audit_conversion_sandbox.build_thin_shell_report(sandbox)

        self.assertFalse(report.ok)
        self.assertEqual(report.active_duplicate_paths, ["app"])
        self.assertEqual(report.missing_expected_paths, [])


class Md2wordMainMigrationTests(TestCase):
    def test_readme_example_uses_configured_sandbox_root(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            sandbox = root / 'sandbox " with spaces'
            readme = migrate_md2word_main_sandbox.build_readme(root / "official", sandbox)
            example = json.loads(readme.split("```json\n", 1)[1].split("\n```", 1)[0])
            self.assertEqual(Path(example["input_path"]).parent, sandbox / "mineru_result")
            self.assertNotIn("${", example["input_path"])

    def test_migration_archives_duplicate_sources_and_writes_thin_shell(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            official = root / "official"
            sandbox = root / "md2word_main"
            (official / "app" / "conversion").mkdir(parents=True)
            for relative_path in ("app/conversion", "cli_core", "resources", "tests"):
                (sandbox / relative_path).mkdir(parents=True)
                (sandbox / relative_path / "old.py").write_text("old\n", encoding="utf-8")
            for relative_path in ("test_pdf", "mineru_result", "out"):
                (sandbox / relative_path).mkdir(parents=True)
            (sandbox / "mineru_result" / "OPA228_P1.pdf-d1491424-9662-411d-8e39-fa6bcbd785a4").mkdir()

            result = migrate_md2word_main_sandbox.migrate_sandbox(
                sandbox_root=sandbox,
                official_root=official,
                apply=True,
            )

            thin_report = audit_conversion_sandbox.build_thin_shell_report(sandbox)

            self.assertTrue(thin_report.ok)
            self.assertFalse((sandbox / "app").exists())
            self.assertFalse((sandbox / "cli_core").exists())
            self.assertFalse((sandbox / "resources").exists())
            self.assertTrue((sandbox / "_legacy_duplicate_core" / "app" / "conversion" / "old.py").exists())
            self.assertTrue((sandbox / "_legacy_duplicate_core" / "cli_core" / "old.py").exists())
            self.assertTrue((sandbox / "_legacy_duplicate_core" / "resources" / "old.py").exists())
            self.assertTrue((sandbox / "mineru_to_docx.py").exists())
            self.assertTrue((sandbox / "config.py").exists())
            self.assertTrue((sandbox / "sandbox_config.json").exists())
            self.assertTrue((sandbox / "tests" / "test_thin_shell.py").exists())
            self.assertIn("app -> _legacy_duplicate_core/app", result.moved_paths)

            second_result = migrate_md2word_main_sandbox.migrate_sandbox(
                sandbox_root=sandbox,
                official_root=official,
                apply=True,
            )
            readme = (sandbox / "README.md").read_text(encoding="utf-8")
            entrypoint = (sandbox / "mineru_to_docx.py").read_text(encoding="utf-8")

            self.assertEqual(second_result.moved_paths, [])
            self.assertFalse((sandbox / "_legacy_duplicate_core" / "tests.2").exists())
            self.assertIn("run_local_mineru_debug_config.py", readme)
            self.assertIn("已标记为 deprecated", readme)
            self.assertIn("已废弃", entrypoint)
            self.assertIn("run_local_mineru_debug_config.py", entrypoint)
            self.assertNotIn("run_local_mineru_conversion", entrypoint)

class LocalTranslationIntegrityTests(TestCase):
    """本地工具导出、严格响应和同步零回填边界。"""

    def make_case(self, *, technical=True):
        temporary = TemporaryDirectory(prefix="local_translation_integrity_")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        package = root / "package"
        package.mkdir()
        texts = ["Amplifier OPA228 uses 10 V.", "Supply 5 V."] if technical else ["Quiet amplifier", "Stable supply"]
        (package / "content_list_v2.json").write_text(json.dumps([
            {"type": "text", "text": text, "page_idx": index} for index, text in enumerate(texts)
        ]), encoding="utf-8")
        request_path = root / "request.json"
        response_path = root / "response.json"
        output = root / "out.docx"
        kwargs = dict(
            input_path=str(package), output_path=str(output), template_path=None, layout_config_path=None,
            subscript_config=None, no_template=True, use_mineru_header_footer=False,
            document_language="en", translation_mode="en2zh", translation_request_output=str(request_path),
            translation_max_pages=1, translation_max_chars=500,
        )
        with mock.patch.object(formal_mineru_conversion, "_build_openai_provider", side_effect=RuntimeError("离线导出")):
            with self.assertRaisesRegex(RuntimeError, "离线导出"):
                formal_mineru_conversion.run_conversion(**kwargs)
        payload = json.loads(request_path.read_text(encoding="utf-8"))
        kwargs["translation_response"] = str(response_path)
        return kwargs, payload, response_path, output, texts

    def test_v2_export_matches_actual_encoded_requests_and_page_plan(self):
        kwargs, payload, response, output, texts = self.make_case()
        self.assertEqual(payload["schema_version"], "document-ir-local-translation-request/v2")
        self.assertEqual(len(payload["batches"]), 2)
        self.assertNotIn("OPA228", json.dumps(payload))
        self.assertIn("MD2W_PT_v1", payload["items"][0]["text"])
        self.assertGreater(payload["batches"][0]["encoded_char_count"], payload["batches"][0]["char_count"])
        response.write_text(json.dumps({"batches": [
            {"batch_id": batch["batch_id"], "items": [{**item, "text": "译文：" + item["text"]} for item in batch["items"]]}
            for batch in payload["batches"]
        ]}), encoding="utf-8")
        translate = formal_mineru_conversion.LocalTranslationResponseProvider.translate
        with mock.patch.object(formal_mineru_conversion.LocalTranslationResponseProvider, "translate", autospec=True, side_effect=translate) as calls:
            result = formal_mineru_conversion.run_conversion(**kwargs)
        self.assertTrue(output.exists())
        actual = [[{"id": item.id, "text": item.text} for item in call.args[1].items] for call in calls.call_args_list]
        self.assertEqual(actual, [batch["items"] for batch in payload["batches"]])
        translated = json.loads(result.document_ir_path.read_text(encoding="utf-8"))
        self.assertEqual([block["text"] for block in translated["blocks"]], ["译文：" + text for text in texts])
        self.assertEqual(len(actual), 2)

    def test_invalid_local_envelope_rejected_before_any_apply_or_output(self):
        from app.domains.translation.document_ir_translator import DocumentIRTranslationService
        mutations = {
            "missing": lambda p: {"items": p["items"][:1]},
            "extra": lambda p: {"items": p["items"] + [{"id": "extra", "text": "extra"}]},
            "duplicate": lambda p: {"items": [p["items"][0], p["items"][0]]},
            "order": lambda p: {"items": list(reversed(p["items"]))},
            "extra_batch": lambda p: {"batches": [{"items": batch["items"]} for batch in p["batches"]] + [{"items": []}]},
            "missing_batch": lambda p: {"batches": [{"items": p["batches"][0]["items"]}]},
            "batch_order": lambda p: {"batches": [{"items": batch["items"]} for batch in reversed(p["batches"])]},
            "type": lambda p: {"items": [{**p["items"][0], "text": 42}, p["items"][1]]},
            "field": lambda p: {"items": [{**p["items"][0], "extra": "bad"}, p["items"][1]]},
            "wrapper": lambda p: {"response": {"items": p["items"]}},
        }
        for name, mutation in mutations.items():
            with self.subTest(name=name):
                kwargs, payload, response, output, _texts = self.make_case()
                response.write_text(json.dumps(mutation(payload)), encoding="utf-8")
                with mock.patch.object(DocumentIRTranslationService, "apply_replacements") as apply:
                    with self.assertRaises((ValueError, RuntimeError)):
                        formal_mineru_conversion.run_conversion(**kwargs)
                apply.assert_not_called()
                self.assertFalse(output.exists())
                self.assertFalse(output.with_suffix(".document-ir.json").exists())

    def test_old_technical_response_is_not_repaired_but_plain_text_response_remains_valid(self):
        from app.domains.translation.document_ir_translator import DocumentIRTranslationService, DocumentIRTranslationError
        kwargs, payload, response, output, texts = self.make_case()
        response.write_text(json.dumps({"items": [{**item, "text": text} for item, text in zip(payload["items"], texts)]}), encoding="utf-8")
        with mock.patch.object(DocumentIRTranslationService, "apply_replacements") as apply:
            with self.assertRaises(DocumentIRTranslationError) as raised:
                formal_mineru_conversion.run_conversion(**kwargs)
        self.assertEqual(raised.exception.code, "translation_integrity_placeholder_missing")
        apply.assert_not_called()
        self.assertFalse(output.exists())
        kwargs, payload, response, output, _texts = self.make_case(technical=False)
        response.write_text(json.dumps({"items": [{**item, "text": "安静且稳定"} for item in payload["items"]]}), encoding="utf-8")
        result = formal_mineru_conversion.run_conversion(**kwargs)
        self.assertTrue(output.exists())
        self.assertIn("安静且稳定", result.document_ir_path.read_text(encoding="utf-8"))

    def test_duplicate_json_keys_and_added_technical_content_have_zero_apply(self):
        from app.domains.translation.document_ir_translator import DocumentIRTranslationService
        for name in ("duplicate_key", "technical_injection"):
            with self.subTest(name=name):
                kwargs, payload, response, output, _texts = self.make_case()
                if name == "duplicate_key":
                    text = '{"items": [], "items": ' + json.dumps(payload["items"]) + '}'
                else:
                    payload["items"][1]["text"] += " extra 999 V"
                    text = json.dumps({"items": payload["items"]})
                response.write_text(text, encoding="utf-8")
                with mock.patch.object(DocumentIRTranslationService, "apply_replacements") as apply:
                    with self.assertRaises((ValueError, RuntimeError)):
                        formal_mineru_conversion.run_conversion(**kwargs)
                apply.assert_not_called()
                self.assertFalse(output.exists())
