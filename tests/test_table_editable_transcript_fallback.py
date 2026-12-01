"""第二批 Phase D（B2-06）专项回归测试：失败表可编辑逐格转录回退（转换期/渲染期/翻译追溯/优先级阶梯/防篡改）。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from docx import Document
from fastapi.testclient import TestClient
from PIL import Image

from app.domains.translation.document_ir_translator import DocumentIRTranslationService
from app.main import create_app
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.models import (
    DocumentIR,
    DocumentIRBlock,
    DocumentIRBlockLayout,
    DocumentIRMetadata,
    DocumentIRPage,
)
from app.services.renderer.layout_plan import STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY
from app.services.renderer.render_evidence import validate_persisted_renderer_content
from app.services.renderer.table_renderer import (
    MAX_TRANSCRIPT_ROWS,
    TRANSCRIPT_TRUNCATED_NOTICE,
    TableRenderError,
    extract_editable_table_transcript,
)
from app.services.renderer.word_renderer import DocumentIRWordRenderer
from tests import test_fastapi_jobs_backend as fixtures
from tests.document_job_list_query_v2_publication_fixtures import RecordingPreviewProvider
from tests.test_pdf_crop import _source as make_pdf_source
from tests.test_translation_integrity_execution import ControlledProvider

_W_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}

NESTED_BAD_TABLE_HTML = (
    "<table>"
    "<tr><th>Symbol</th><th>Parameter</th><th>Value</th></tr>"
    "<tr><td>VDD</td><td>Core Supply"
    "<table><tr><td>Min</td><td>3.0V</td></tr><tr><td>Max</td><td>3.6V</td></tr></table>"
    "</td><td>3.3V<script>alert(1)</script></td></tr>"
    "<tr><td>ICC</td><td>Quiescent\x00Current</td><td>12uA</td></tr>"
    "</table>"
)


def _make_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (240, 120), (40, 90, 130)).save(buf, format="PNG")
    return buf.getvalue()


def _zip_package(blocks: list[dict], *, members: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("content_list.json", json.dumps(blocks, ensure_ascii=False))
        for name, data in (members or {}).items():
            archive.writestr(name, data)
    return buf.getvalue()


def _tamper_docx_text(docx_bytes: bytes, old: str, new: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as src, zipfile.ZipFile(buf, "w") as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "word/document.xml":
                root = ET.fromstring(data)
                replaced = False
                for t_node in root.findall(".//w:t", _W_NS):
                    if t_node.text and old in t_node.text:
                        t_node.text = t_node.text.replace(old, new, 1)
                        replaced = True
                        break
                assert replaced, f"未在 DOCX 中找到待篡改文本：{old}"
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            dst.writestr(info, data)
    return buf.getvalue()


class TableEditableTranscriptFallbackTests(unittest.TestCase):
    """覆盖 B2-06 失败表可编辑逐格转录的全部合同与边界条件。"""

    def _run_eager_job(
        self,
        zip_bytes: bytes,
        *,
        translation_mode: str = "direct",
        provider=None,
    ) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            runtime.settings.default_render_layout_strategy = STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY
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
                    json={"source_file_id": source["id"], "translation_mode": translation_mode, "document_language": "en"},
                )
                self.assertEqual(created.status_code, 201, created.text)
                job_id = created.json()["job_id"]
                job = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                approve_resp = client.post(
                    f"/api/v1/document-jobs/{job_id}/review/approve",
                    headers=headers,
                    json={"reason": "attempt_approve"},
                )
                review_blocks_resp = client.get(
                    f"/api/v1/document-jobs/{job_id}/review/blocks",
                    headers=headers,
                )
                review_blocks_body = review_blocks_resp.json() if review_blocks_resp.status_code == 200 else None
                block_details = {}
                if review_blocks_body is not None:
                    snapshot_id = review_blocks_body["content_snapshot"]["snapshot_id"]
                    for item in review_blocks_body["items"]:
                        if item["block_type"] == "table":
                            det = client.get(
                                f"/api/v1/document-jobs/{job_id}/review/blocks/{item['block_id']}",
                                headers=headers,
                                params={"snapshot_id": snapshot_id, "limit": 50},
                            )
                            if det.status_code == 200:
                                block_details[item["block_id"]] = det.json()
                record = runtime.document_job_repository.get_document_job(job_id)
                result_file = runtime.document_file_repository.get_document_file(record.result_file_id)
                docx_bytes = runtime.file_upload_service.read_file_content(result_file)
                ir_file = runtime.document_file_repository.get_document_file(record.document_ir_file_id)
                ir_bytes = runtime.file_upload_service.read_file_content(ir_file)
                return {
                    "job": job,
                    "approve_status": approve_resp.status_code,
                    "review_blocks_status": review_blocks_resp.status_code,
                    "review_blocks_body": review_blocks_body,
                    "block_details": block_details,
                    "docx": docx_bytes,
                    "result_metadata": result_file.metadata,
                    "ir_bytes": ir_bytes,
                }

    def test_extractor_handles_nested_tables_strips_unsafe_and_illegal_xml_and_enforces_bounds(self):
        lines = extract_editable_table_transcript(NESTED_BAD_TABLE_HTML)
        self.assertEqual(
            lines,
            [
                "Symbol | Parameter | Value",
                "VDD | Core Supply | 3.3V",
                "Min | 3.0V",
                "Max | 3.6V",
                "ICC | QuiescentCurrent | 12uA",
            ],
        )
        self.assertEqual(extract_editable_table_transcript("<table><tr><td>   </td></tr></table>"), [])
        self.assertEqual(extract_editable_table_transcript(""), [])

        # 超 200 行截断并追加固定截断提示。
        many_rows = "<table>" + "".join(f"<tr><td>R{i}</td><td>V{i}</td></tr>" for i in range(MAX_TRANSCRIPT_ROWS + 15)) + "</table>"
        bounded = extract_editable_table_transcript(many_rows)
        self.assertEqual(len(bounded), MAX_TRANSCRIPT_ROWS + 1)
        self.assertEqual(bounded[-1], TRANSCRIPT_TRUNCATED_NOTICE)

    def test_conversion_stage_nested_bad_table_without_image_falls_back_to_editable_transcript_and_blocks_tampering(self):
        blocks = [
            {"type": "text", "text": "Intro before broken nested table.", "page_idx": 0},
            {
                "type": "table",
                "html": NESTED_BAD_TABLE_HTML,
                "page_idx": 0,
                "table_caption": ["Table 1. Nested Electrical Specs"],
                "table_footnote": ["Note 1: Verify values against original PDF."],
            },
            {"type": "text", "text": "Outro after broken nested table.", "page_idx": 0},
        ]
        outcome = self._run_eager_job(_zip_package(blocks))
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))
        self.assertGreaterEqual(outcome["approve_status"], 400)

        # DOCX 含固定中文提示段、逐行 | 分隔可编辑转录段、以及原题注与附注。
        word = Document(io.BytesIO(outcome["docx"]))
        self.assertEqual(len(word.tables), 0)
        texts = [p.text for p in word.paragraphs if p.text.strip()]
        self.assertIn("Intro before broken nested table.", texts)
        self.assertIn("Outro after broken nested table.", texts)
        self.assertTrue(any("Table 1. Nested Electrical Specs" in t for t in texts))
        self.assertTrue(any("Note 1: Verify values against original PDF." in t for t in texts))
        self.assertTrue(any("已保留可编辑文本转录" in t and "第 1 页" in t for t in texts))
        self.assertIn("Symbol | Parameter | Value", texts)
        self.assertIn("VDD | Core Supply | 3.3V", texts)
        self.assertIn("ICC | QuiescentCurrent | 12uA", texts)
        self.assertFalse(any("alert(1)" in t for t in texts))

        # 证据与质量：preserved_as / render_state / blocker flag / review_blocks 全部对齐。
        meta = outcome["result_metadata"]
        table_ev = meta["table_evidence"]["tables"][0]
        self.assertEqual(table_ev["render_state"], "editable_transcript")
        self.assertEqual(table_ev["status"], "blocked")
        self.assertTrue(any(f["code"] == "table_editable_transcript_fallback" and f["severity"] == "blocker" for f in table_ev["flags"]))
        self.assertEqual(outcome["review_blocks_status"], 200)
        table_block = next(item for item in outcome["review_blocks_body"]["items"] if item["block_type"] == "table")
        self.assertEqual(table_block.get("render_degradation"), "editable_transcript")

        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        self.assertEqual(ir.metadata.table_structure_reviews[0].preserved_as, "editable_transcript")
        validate_persisted_renderer_content(ir, outcome["docx"], meta)

        # 反例：篡改 DOCX 中转录正文某一行必须被持久化验真拒收。
        tampered_docx = _tamper_docx_text(outcome["docx"], "3.3V", "9.9V")
        with self.assertRaises(DocumentIntegrityError):
            validate_persisted_renderer_content(ir, tampered_docx, meta)

    def test_priority_cascade_prefers_reference_image_over_transcript_and_keeps_empty_table_as_missing_notice(self):
        # 1) 同一张嵌套坏表但携带合法参考图 -> 严格遵守 TABLE-004，优先保留 reference_image。
        blocks_with_ref = [
            {
                "type": "table",
                "html": NESTED_BAD_TABLE_HTML,
                "img_path": "images/ref_tbl.png",
                "page_idx": 0,
                "table_caption": ["Table 2. Nested With Reference Image"],
            }
        ]
        outcome_ref = self._run_eager_job(_zip_package(blocks_with_ref, members={"images/ref_tbl.png": _make_png()}))
        self.assertEqual(outcome_ref["job"]["status"], "succeeded", outcome_ref["job"].get("error_message"))
        ir_ref = DocumentIR.model_validate_json(outcome_ref["ir_bytes"])
        self.assertEqual(ir_ref.metadata.table_structure_reviews[0].preserved_as, "reference_image")
        self.assertEqual(outcome_ref["result_metadata"]["table_evidence"]["tables"][0]["render_state"], "placeholder")

        # 2) 空坏表无可用源图 -> 保持 missing_notice（不伪造空转录）。
        blocks_empty = [{"type": "table", "html": "<table></table>", "page_idx": 0}]
        outcome_empty = self._run_eager_job(_zip_package(blocks_empty))
        self.assertEqual(outcome_empty["job"]["status"], "succeeded", outcome_empty["job"].get("error_message"))
        ir_empty = DocumentIR.model_validate_json(outcome_empty["ir_bytes"])
        self.assertEqual(ir_empty.metadata.table_structure_reviews[0].preserved_as, "missing_notice")
        self.assertEqual(outcome_empty["result_metadata"]["table_evidence"]["tables"][0]["render_state"], "missing_notice")

    def test_render_stage_failure_in_translation_mode_preserves_translated_transcript_and_review_trace(self):
        blocks = [
            {"type": "text", "text": "Leading text.", "page_idx": 0},
            {
                "type": "table",
                "html": "<table><tr><th>Param</th><th>Typ</th></tr><tr><td>Gain</td><td>80dB</td></tr></table>",
                "page_idx": 0,
                "table_caption": ["Table 3. Amplifier Gain"],
            },
        ]
        original_render_unit = DocumentIRWordRenderer._render_native_unit
        failed = {"done": False}

        def _fail_once(renderer_self, document, unit, contract, blocks_map, config, context, *, page_break_before=False):
            if not failed["done"]:
                failed["done"] = True
                raise TableRenderError("table_render_failed", block_index=unit.anchor_block_index)
            return original_render_unit(
                renderer_self, document, unit, contract, blocks_map, config, context, page_break_before=page_break_before,
            )

        with patch.object(DocumentIRWordRenderer, "_render_native_unit", _fail_once):
            outcome = self._run_eager_job(_zip_package(blocks), translation_mode="en2zh", provider=ControlledProvider())

        self.assertTrue(failed["done"])
        self.assertEqual(outcome["job"]["status"], "succeeded", outcome["job"].get("error_message"))
        self.assertEqual((outcome["job"]["quality_status"], outcome["job"]["delivery_status"]), ("blocked", "internal_draft"))
        self.assertGreaterEqual(outcome["approve_status"], 400)

        word = Document(io.BytesIO(outcome["docx"]))
        texts = [p.text for p in word.paragraphs if p.text.strip()]
        self.assertTrue(any("已保留可编辑文本转录" in t and "译文未按原表结构完整回填" in t for t in texts))
        self.assertTrue(any("译文：Param | 译文：Typ" in t for t in texts))
        self.assertTrue(any("译文：Gain | 译文：80dB" in t for t in texts))

        # /review/blocks 与块详情可追溯降级前译文，并显式标出 render_degradation="editable_transcript"。
        self.assertEqual(outcome["review_blocks_status"], 200)
        table_block = next(item for item in outcome["review_blocks_body"]["items"] if item["block_type"] == "table")
        self.assertEqual(table_block.get("render_degradation"), "editable_transcript")
        detail = outcome["block_details"][table_block["block_id"]]
        target_table_texts = [p["text"] for p in detail["items"] if p["kind"] == "table_text" and p["side"] == "target"]
        self.assertTrue(any("译文：Gain" in text for text in target_table_texts))

        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        validate_persisted_renderer_content(ir, outcome["docx"], outcome["result_metadata"])

    def test_spoofed_empty_editable_transcript_is_rejected_by_model_validator(self):
        with self.assertRaises(ValueError):
            DocumentIR(
                schema_version="document-ir/v2",
                metadata=DocumentIRMetadata(job_id="job_bad_tr", source_file_id="f1", document_language="zh"),
                pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
                blocks=[
                    DocumentIRBlock(
                        id="b_tbl",
                        type="table",
                        order=0,
                        page_index=0,
                        html=None,
                        text="",
                        metadata={"missing_asset_notice": True, "editable_table_transcript": True},
                        layout=DocumentIRBlockLayout(page_index=0, bbox=(40, 40, 960, 200)),
                    )
                ],
            )


if __name__ == "__main__":
    unittest.main()
