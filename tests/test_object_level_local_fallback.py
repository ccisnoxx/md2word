"""对象级局部兜底、无源图缺失提示（missing_notice）与翻译模式打通回归（V4/V5/V6/V7）。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient
from PIL import Image

from app.domains.translation.document_ir_translator import DocumentIRTranslationService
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
from app.services.renderer.layout_plan import SINGLE_COLUMN_LAYOUT_STRATEGY
from app.services.renderer.render_evidence import (
    build_renderer_evidence,
    validate_persisted_renderer_content,
)
from app.services.renderer.render_evidence_validation import ensure_renderer_integrity
from app.services.renderer.table_renderer import TableRenderError
from app.services.renderer.word_renderer import DocumentIRRenderOptions, DocumentIRWordRenderer
from tests import test_fastapi_jobs_backend as fixtures
from tests.document_job_list_query_v2_publication_fixtures import RecordingPreviewProvider
from tests.test_pdf_crop import _source as make_pdf_source
from tests.test_translation_integrity_execution import ControlledProvider

ILLEGAL_MERGE_HTML = '<table><tr><td rowspan="3">Param</td><td>Value</td></tr><tr><td>Tail</td></tr></table>'
UNRENDERABLE_TABLE_HTML = "<table></table>"
VALID_TABLE_HTML = "<table><tr><th>Symbol</th><th>Min</th><th>Max</th></tr><tr><td>VCC</td><td>3.0</td><td>5.5</td></tr></table>"


def _make_png(color: str = "teal") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (120, 80), color).save(buf, format="PNG")
    return buf.getvalue()


def _zip_package(blocks: list[dict], *, members: dict[str, bytes] | None = None, middle: dict | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("content_list.json", json.dumps(blocks))
        if middle is not None:
            archive.writestr("middle.json", json.dumps(middle))
        for name, data in (members or {}).items():
            archive.writestr(name, data)
    return buf.getvalue()


class ObjectLevelLocalFallbackTests(unittest.TestCase):
    """覆盖 V4 坏表局部兜底（有图/无图）、V5 缺图无回退兜底、V6 翻译模式打通与渲染期单对象降级、V7 未登记丢失底线。"""

    def _run_eager_job(
        self,
        zip_bytes: bytes,
        *,
        translation_mode: str = "direct",
        provider: ControlledProvider | None = None,
        layout_strategy: str = SINGLE_COLUMN_LAYOUT_STRATEGY,
    ):
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            runtime.settings.default_render_layout_strategy = layout_strategy
            execution = runtime.document_job_execution_service
            execution.fake_mineru_client.result_zip_bytes = zip_bytes
            execution.settings.word_preview_backend = "sandboxed"
            execution.rendering.results.word_preview_service.provider = RecordingPreviewProvider()
            if provider is not None:
                execution.translation_batches.deps.document_ir_translation_service = DocumentIRTranslationService(provider)
            with TestClient(create_app(runtime)) as client:
                headers = fixtures.build_auth_header(client)
                source = fixtures.FastAPIJobsBackendTests._upload_source_pdf(
                    self, client, headers, pdf_content=make_pdf_source(media="0 0 612 792").content,
                )
                created = client.post(
                    "/api/v1/document-jobs",
                    headers=headers,
                    json={
                        "source_file_id": source["id"],
                        "translation_mode": translation_mode,
                        "document_language": "en",
                    },
                )
                self.assertEqual(created.status_code, 201, created.text)
                job_id = created.json()["job_id"]
                job = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                review = client.get(f"/api/v1/document-jobs/{job_id}/review", headers=headers).json()
                approve_status = None
                if job["status"] == "succeeded" and review.get("source"):
                    expected = {
                        key: review["source"][key]
                        for key in ("generation", "result_file_id", "result_sha256", "file_review_source_revision", "receipt_sha256")
                    }
                    approve_status = client.patch(
                        f"/api/v1/document-jobs/{job_id}/review",
                        headers=headers,
                        json={"status": "approved", "expected_source": expected},
                    ).status_code
                download_resp = client.get(f"/api/v1/document-jobs/{job_id}/download-url", headers=headers)
                docx_bytes = None
                if download_resp.status_code == 200:
                    docx_bytes = client.get(download_resp.json()["download_url"]).content
                record = runtime.document_job_repository.get_document_job(job_id)
                result_file = (
                    runtime.document_file_repository.get_document_file(record.result_file_id)
                    if record and record.result_file_id else None
                )
                ir_file = (
                    runtime.document_file_repository.get_document_file(record.document_ir_file_id)
                    if record and record.document_ir_file_id else None
                )
                ir_bytes = runtime.file_upload_service.read_file_content(ir_file) if ir_file else None
                files = [f for f in runtime.document_file_repository.list_document_files() if f.job_id == job_id]
                events = runtime.document_job_event_repository.list_document_job_events(job_id)
                return {
                    "job": job,
                    "approve_status": approve_status,
                    "docx": docx_bytes,
                    "result_metadata": result_file.metadata if result_file else None,
                    "ir_bytes": ir_bytes,
                    "files": files,
                    "events": events,
                }

    def test_v4_bad_table_without_source_image_outputs_missing_notice_and_blocks_publication(self):
        # 缺 middle.json 坐标与参考图，使源 PDF 裁图不可用，触发对象级 missing_notice。
        blocks = [
            {"type": "text", "text": "Editable intro paragraph.", "page_idx": 0},
            {
                "type": "table", "html": UNRENDERABLE_TABLE_HTML, "page_idx": 0,
                "table_caption": ["Table 1. Broken Merge Table"],
                "table_footnote": ["Note 1: Verify against original PDF."],
            },
            {"type": "text", "text": "Editable outro paragraph.", "page_idx": 0},
        ]
        outcome = self._run_eager_job(_zip_package(blocks))
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))
        # 正式批准/发布必须被阻断。
        self.assertGreaterEqual(outcome["approve_status"], 400)
        # 不能发生整页栅格降级，同页前后正文保持可编辑。
        self.assertFalse(any(f.metadata.get("origin") == "pdf_page_raster" for f in outcome["files"]))

        word = Document(io.BytesIO(outcome["docx"]))
        texts = [p.text for p in word.paragraphs if p.text.strip()]
        self.assertIn("Editable intro paragraph.", texts)
        self.assertIn("Editable outro paragraph.", texts)
        self.assertTrue(any("Table 1. Broken Merge Table" in t for t in texts))
        self.assertTrue(any("Note 1: Verify against original PDF." in t for t in texts))
        self.assertTrue(any("表格结构异常且无可用源图" in t and "第 1 页" in t for t in texts))
        self.assertEqual(len(word.tables), 0)

        # 验证表格证据与持久化重读验真全部一致。
        meta = outcome["result_metadata"]
        self.assertEqual(meta["table_evidence"]["tables"][0]["render_state"], "missing_notice")
        self.assertEqual(meta["table_evidence"]["tables"][0]["status"], "blocked")
        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        validate_persisted_renderer_content(ir, outcome["docx"], meta)

    def test_v4_mixed_native_table_with_empty_continuation_without_pdf_preserves_native_and_appends_notice(self):
        # 复现真实跨页 datasheet 场景：首页主表 HTML 有效，次页空表被归一化收编为续表片段（block_id=None），
        # 且缺少参考图与源 PDF 裁图条件。单栏策略下应保留首页原生表并在其后追加续表缺失提示，同时阻断发布。
        blocks = [
            {"type": "text", "text": "Paragraph before mixed table.", "page_idx": 0},
            {
                "type": "table",
                "table_body": VALID_TABLE_HTML,
                "table_caption": ["Table 2. Electrical Characteristics"],
                "table_footnote": ["Note 2: TA = 25 C."],
                "page_idx": 0,
            },
            {
                "type": "table",
                "html": "",
                "img_path": "images/",
                "bbox": [50, 80, 760, 320],
                "page_idx": 1,
            },
            {"type": "text", "text": "Paragraph after mixed table.", "page_idx": 1},
        ]
        outcome = self._run_eager_job(_zip_package(blocks))
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))
        self.assertGreaterEqual(outcome["approve_status"], 400)
        self.assertFalse(any(f.metadata.get("origin") == "pdf_page_raster" for f in outcome["files"]))

        word = Document(io.BytesIO(outcome["docx"]))
        self.assertEqual(len(word.tables), 1)
        table_text = " ".join(cell.text for row in word.tables[0].rows for cell in row.cells)
        self.assertIn("VCC", table_text)
        texts = [p.text for p in word.paragraphs if p.text.strip()]
        self.assertIn("Paragraph before mixed table.", texts)
        self.assertIn("Paragraph after mixed table.", texts)
        self.assertTrue(any("Table 2. Electrical Characteristics" in t for t in texts))
        self.assertTrue(any("Note 2: TA = 25 C." in t for t in texts))
        self.assertTrue(any("第 2 页" in t and "续表片段内容为空且无可用源图" in t for t in texts))

        meta = outcome["result_metadata"]
        self.assertEqual(meta["table_evidence"]["tables"][0]["render_state"], "mixed")
        self.assertEqual(meta["table_evidence"]["tables"][0]["status"], "blocked")
        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        self.assertEqual(len(ir.metadata.missing_asset_notices), 1)
        validate_persisted_renderer_content(ir, outcome["docx"], meta)

    def test_v4_merge_flaw_table_repairs_to_editable_native_table_instead_of_image(self):
        # 含 rowspan 越界但单元格可读的表格，单栏策略下即使存在参考图也应容错修复为原生可编辑表格，不转成不可编辑图片。
        ref_png = _make_png("navy")
        blocks = [
            {"type": "text", "text": "Intro before flawed merge table.", "page_idx": 0, "bbox": [50, 60, 760, 110]},
            {
                "type": "table", "html": ILLEGAL_MERGE_HTML, "page_idx": 0,
                "bbox": [50, 160, 760, 360],
                "img_path": "images/table_ref.png",
                "table_caption": ["Table 1. Merge Flaw Repaired"],
            },
            {"type": "text", "text": "Outro after flawed merge table.", "page_idx": 0, "bbox": [50, 400, 760, 460]},
        ]
        middle = {"pdf_info": [{"page_idx": 0, "page_size": [612, 792]}]}
        outcome = self._run_eager_job(
            _zip_package(blocks, members={"images/table_ref.png": ref_png}, middle=middle),
        )
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        word = Document(io.BytesIO(outcome["docx"]))
        self.assertEqual(len(word.tables), 1)
        self.assertEqual(len(word.inline_shapes), 0)
        table_text = " ".join(cell.text for row in word.tables[0].rows for cell in row.cells)
        self.assertIn("Param", table_text)
        self.assertIn("Value", table_text)
        self.assertIn("Tail", table_text)
        meta = outcome["result_metadata"]
        self.assertEqual(meta["table_evidence"]["tables"][0]["render_state"], "native")
        self.assertIn("table_merge_geometry_repaired", meta["table_rendering"]["warning_flags"])
        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        validate_persisted_renderer_content(ir, outcome["docx"], meta)

    def test_v4_multipage_premerged_continuation_v2_clears_false_positive_placeholders(self):
        # 复现真实 3 页跨页表：MinerU 已合并进首页（含 rowspan、<td>表头、内联公式），次两页无续表题且 lines_deleted=True。
        p0_pre = (
            "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
            '<tr><td rowspan="2">1</td><td>f_{CLK}</td><td>Clock A</td></tr>'
            "<tr><td>VDD</td><td>Supply</td></tr></table>"
        )
        p1_pre = (
            "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
            "<tr><td>2</td><td>DIN</td><td>Data in</td></tr></table>"
        )
        p2_pre = (
            "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
            "<tr><td>3</td><td>DOUT</td><td>Data out</td></tr></table>"
        )
        merged_layout = (
            "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
            '<tr><td rowspan="2">1</td><td>f_{CLK}</td><td>Clock A</td></tr>'
            "<tr><td>VDD</td><td>Supply</td></tr>"
            "<tr><td>2</td><td>DIN</td><td>Data in</td></tr>"
            "<tr><td>3</td><td>DOUT</td><td>Data out</td></tr></table>"
        )
        merged_v2 = merged_layout.replace("<td>f_{CLK}</td>", "<td> $f_{CLK}$ </td>")
        content_v2 = [
            [{
                "type": "table",
                "bbox": [100, 100, 900, 600],
                "content": {
                    "html": merged_v2,
                    "image_source": {"path": "images/"},
                    "table_caption": [{"type": "text", "content": "表 1 管脚功能"}],
                },
            }],
            [{
                "type": "table",
                "bbox": [100, 100, 900, 500],
                "content": {"html": "", "image_source": {"path": "images/"}},
            }],
            [{
                "type": "table",
                "bbox": [100, 100, 900, 300],
                "content": {"html": "", "image_source": {"path": "images/"}},
            }],
        ]
        def _ltbl(idx: int, bbox: list[int], html_val: str | None, *, caption: str | None = None, deleted: bool = False):
            children = []
            if caption:
                children.append({"type": "table_caption", "lines": [{"spans": [{"type": "text", "content": caption}]}]})
            body: dict = {
                "type": "table_body", "index": idx, "bbox": bbox,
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
                    "page_idx": 0, "page_size": [500, 800],
                    "preproc_blocks": [_ltbl(0, [50, 80, 450, 480], p0_pre, caption="表 1 管脚功能")],
                    "para_blocks": [_ltbl(0, [50, 80, 450, 480], merged_layout, caption="表 1 管脚功能")],
                },
                {
                    "page_idx": 1, "page_size": [500, 800],
                    "preproc_blocks": [_ltbl(0, [50, 80, 450, 400], p1_pre)],
                    "para_blocks": [_ltbl(0, [50, 80, 450, 400], None, deleted=True)],
                },
                {
                    "page_idx": 2, "page_size": [500, 800],
                    "preproc_blocks": [_ltbl(0, [50, 80, 450, 240], p2_pre)],
                    "para_blocks": [_ltbl(0, [50, 80, 450, 240], None, deleted=True)],
                },
            ]
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("sample_content_list_v2.json", json.dumps(content_v2))
            archive.writestr("layout.json", json.dumps(layout))
        outcome = self._run_eager_job(buf.getvalue())
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        word = Document(io.BytesIO(outcome["docx"]))
        self.assertEqual(len(word.tables), 1)
        self.assertEqual(len(word.tables[0].rows), 5)
        self.assertEqual(len(word.inline_shapes), 0)
        meta = outcome["result_metadata"]
        self.assertEqual(meta["table_evidence"]["tables"][0]["render_state"], "native")
        self.assertEqual(meta["table_evidence"]["tables"][0]["placeholders"], [])
        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        group = ir.metadata.logical_table_groups[0]
        self.assertEqual(group.fragments[1].upstream_coverage.schema_version, "mineru-premerged-table-coverage/v2")
        self.assertEqual(group.fragments[2].upstream_coverage.schema_version, "mineru-premerged-table-coverage/v2")
        validate_persisted_renderer_content(ir, outcome["docx"], meta)

    def test_v4_bad_table_with_reference_image_keeps_surrounding_text_editable(self):
        ref_png = _make_png("navy")
        blocks = [
            {"type": "text", "text": "Keep me editable before table.", "page_idx": 0, "bbox": [50, 60, 760, 110]},
            {
                "type": "table", "html": UNRENDERABLE_TABLE_HTML, "page_idx": 0,
                "bbox": [50, 160, 760, 360],
                "img_path": "images/table_ref.png",
            },
            {"type": "text", "text": "Keep me editable after table.", "page_idx": 0, "bbox": [50, 400, 760, 460]},
        ]
        middle = {"pdf_info": [{"page_idx": 0, "page_size": [612, 792]}]}
        outcome = self._run_eager_job(
            _zip_package(blocks, members={"images/table_ref.png": ref_png}, middle=middle),
        )
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual(job["quality_status"], "warning")
        word = Document(io.BytesIO(outcome["docx"]))
        texts = [p.text for p in word.paragraphs if p.text.strip()]
        self.assertIn("Keep me editable before table.", texts)
        self.assertIn("Keep me editable after table.", texts)
        self.assertEqual(len(word.inline_shapes), 1)
        self.assertFalse(any(f.metadata.get("origin") == "pdf_page_raster" for f in outcome["files"]))

    def test_v5_missing_image_without_crop_outputs_missing_notice_keeps_captions_and_blocks_publish(self):
        blocks = [
            {"type": "text", "text": "Paragraph before missing image.", "page_idx": 0},
            {
                "type": "image", "img_path": "images/not_found.png", "page_idx": 0,
                "image_caption": ["Figure 1. Pinout Diagram"],
                "image_footnote": ["Note: Top view."],
            },
            {"type": "text", "text": "Paragraph after missing image.", "page_idx": 0},
        ]
        outcome = self._run_eager_job(_zip_package(blocks))
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))
        self.assertGreaterEqual(outcome["approve_status"], 400)
        self.assertFalse(any(f.metadata.get("origin") == "pdf_page_raster" for f in outcome["files"]))

        word = Document(io.BytesIO(outcome["docx"]))
        texts = [p.text for p in word.paragraphs if p.text.strip()]
        self.assertIn("Paragraph before missing image.", texts)
        self.assertIn("Paragraph after missing image.", texts)
        self.assertTrue(any("Figure 1. Pinout Diagram" in t for t in texts))
        self.assertTrue(any("Note: Top view." in t for t in texts))
        self.assertTrue(any("图片缺失或无法提取" in t and "第 1 页" in t for t in texts))
        self.assertEqual(len(word.inline_shapes), 0)

        meta = outcome["result_metadata"]
        base = job["quality_summary"]["checks_v1"]["document_base"]
        self.assertIn("image_missing_source_notice", base["warning_codes"])
        self.assertGreaterEqual(base["counts"]["blocker_count"], 1)
        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        validate_persisted_renderer_content(ir, outcome["docx"], meta)

    def test_v6_translation_mode_supports_bad_table_missing_image_and_render_stage_object_fallback(self):
        # 1. 建 IR 阶段遇坏表（无源图）+ 缺失图片（无裁图）+ 正常表 + 正文 -> 翻译全链路成功且题注/正文均已译。
        blocks = [
            {"type": "text", "text": "Device overview description.", "page_idx": 0},
            {
                "type": "table", "html": UNRENDERABLE_TABLE_HTML, "page_idx": 0,
                "table_caption": ["Table 1. Complex Pin Table"],
                "table_footnote": ["Footnote: Check package drawing."],
            },
            {
                "type": "image", "img_path": "images/missing_curve.png", "page_idx": 0,
                "image_caption": ["Figure 1. Efficiency Curve"],
            },
            {
                "type": "table", "html": VALID_TABLE_HTML, "page_idx": 0,
                "table_caption": ["Table 2. Supply Ratings"],
            },
        ]
        provider = ControlledProvider()
        outcome = self._run_eager_job(_zip_package(blocks), translation_mode="en2zh", provider=provider)
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))
        self.assertGreaterEqual(outcome["approve_status"], 400)

        word = Document(io.BytesIO(outcome["docx"]))
        texts = [p.text for p in word.paragraphs if p.text.strip()]
        self.assertIn("译文：Device overview description.", texts)
        self.assertTrue(any("译文：Table 1. Complex Pin Table" in t for t in texts))
        self.assertTrue(any("译文：Footnote: Check package drawing." in t for t in texts))
        self.assertTrue(any("译文：Figure 1. Efficiency Curve" in t for t in texts))
        self.assertTrue(any("表内文字未自动翻译" in t for t in texts))
        self.assertTrue(any("图片缺失或无法提取" in t for t in texts))
        # 正常表仍以原生可编辑表格输出。
        self.assertEqual(len(word.tables), 1)
        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        validate_persisted_renderer_content(ir, outcome["docx"], outcome["result_metadata"])

        # 2. 渲染阶段单张原生表抛 TableRenderError（翻译模式）：仅该表降级为 missing_notice，同页译文正文保持可编辑！
        render_fail_blocks = [
            {"type": "text", "text": "Translated body must survive.", "page_idx": 0},
            {"type": "table", "html": VALID_TABLE_HTML, "page_idx": 0, "table_caption": ["Table 3. Runtime Failure"]},
        ]
        original_render_unit = DocumentIRWordRenderer._render_native_unit
        fail_once = {"done": False}

        def fail_first_table(renderer_self, document, unit, contract, blocks_map, config, context, *, page_break_before=False):
            if not fail_once["done"]:
                fail_once["done"] = True
                raise TableRenderError("table_render_failed", block_index=unit.anchor_block_index)
            return original_render_unit(
                renderer_self, document, unit, contract, blocks_map, config, context, page_break_before=page_break_before,
            )

        provider2 = ControlledProvider()
        with patch.object(DocumentIRWordRenderer, "_render_native_unit", fail_first_table):
            outcome2 = self._run_eager_job(_zip_package(render_fail_blocks), translation_mode="en2zh", provider=provider2)
        self.assertEqual(outcome2["job"]["status"], "succeeded", outcome2["job"].get("error_message"))
        self.assertEqual(outcome2["job"]["quality_status"], "blocked")
        word2 = Document(io.BytesIO(outcome2["docx"]))
        texts2 = [p.text for p in word2.paragraphs if p.text.strip()]
        self.assertIn("译文：Translated body must survive.", texts2)
        self.assertTrue(any("已保留可编辑文本转录" in t and "译文未按原表结构完整回填" in t for t in texts2))
        self.assertTrue(any("|" in t and "译文：" in t for t in texts2))
        self.assertFalse(any(f.metadata.get("origin") == "pdf_page_raster" for f in outcome2["files"]))
        ir2 = DocumentIR.model_validate_json(outcome2["ir_bytes"])
        validate_persisted_renderer_content(ir2, outcome2["docx"], outcome2["result_metadata"])

    def test_v7_unregistered_missing_image_or_spoofed_notice_still_fails_closed(self):
        # 1. 伪造块级 missing_asset_notice 标记但未在 metadata.missing_asset_notices 登记，建模型直接拒绝。
        with self.assertRaises(ValueError):
            DocumentIR(
                schema_version="document-ir/v2",
                metadata=DocumentIRMetadata(job_id="job_spoof", source_file_id="file_src", document_language="en"),
                pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
                blocks=[
                    DocumentIRBlock(
                        id="b_img", type="image", order=0, page_index=0, asset_ref=None,
                        metadata={"missing_asset_notice": True},
                        layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 50, 300, 300)),
                    ),
                ],
            )

        # 2. 计划内正常图片如果未提供字节（静默缺图），完整性校验必须抛 DocumentIntegrityError 失败关闭。
        img_bytes = _make_png("blue")
        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_drop", source_file_id="file_src", document_language="en"),
            pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
            blocks=[
                DocumentIRBlock(
                    id="b_img", type="image", order=0, page_index=0, asset_ref="asset_ok",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 50, 400, 300)),
                ),
            ],
            assets=[DocumentIRAsset(id="asset_ok", kind="image", source_path="images/ok.png", mime_type="image/png")],
        )
        renderer = DocumentIRWordRenderer()
        # 渲染时模拟丢失图片内容，verify_image_report / build_renderer_evidence 必须失败关闭。
        result = renderer.render_to_result(
            ir, template_path=None, config_path=None, image_loader=lambda _asset: None,
            options=DocumentIRRenderOptions(layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        with self.assertRaises((DocumentIntegrityError, ValueError)):
            evidence = build_renderer_evidence(ir, result.content, render_result=result)
            ensure_renderer_integrity(evidence)

        # 3. 计划内正常图片渲染成功后，若外部篡改 DOCX 删掉图片 inline 元素，持久化验真必须失败关闭。
        good = renderer.render_to_result(
            ir, template_path=None, config_path=None, image_loader=lambda _asset: img_bytes,
            options=DocumentIRRenderOptions(layout_strategy=SINGLE_COLUMN_LAYOUT_STRATEGY),
        )
        good_evidence = build_renderer_evidence(ir, good.content, render_result=good)
        ensure_renderer_integrity(good_evidence)
        tampered = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(good.content), "r") as src, zipfile.ZipFile(tampered, "w") as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "word/document.xml":
                    data = data.replace(b"wp:inline", b"wp:removed")
                dst.writestr(info, data)
        with self.assertRaises((DocumentIntegrityError, ValueError)):
            validate_persisted_renderer_content(ir, tampered.getvalue(), good_evidence)


if __name__ == "__main__":
    unittest.main()
