"""单栏原生容错表经翻译后的 IR 认证、渲染闭环与防篡改回归（P1-1）。"""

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
from pydantic import ValidationError

from app.domains.translation.document_ir_translator import DocumentIRTranslationService
from app.main import create_app
from app.services.document_ir.models import DocumentIR
from app.services.document_ir.table_placeholder import TablePlaceholderError
from app.services.document_ir.table_structure_recovery import validate_structure_reviews
from app.services.renderer.layout_plan import SINGLE_COLUMN_LAYOUT_STRATEGY
from app.services.renderer.render_evidence import validate_persisted_renderer_content
from tests import test_fastapi_jobs_backend as fixtures
from tests.document_job_list_query_v2_publication_fixtures import RecordingPreviewProvider
from tests.test_pdf_crop import _source as make_pdf_source
from tests.test_translation_integrity_execution import ControlledProvider

ILLEGAL_MERGE_HTML = '<table><tr><td rowspan="3">Param</td><td>Value</td></tr><tr><td>Tail</td></tr></table>'
IMPLICIT_CLOSE_HTML = "<table><tr><td>Alpha</td><td>Beta"
MERGE_WITH_EQ_HTML = (
    '<table><tr><td rowspan="3">Supply <eq>V_{CC}</eq></td><td>Nominal</td></tr>'
    "<tr><td>Tail</td></tr></table>"
)


def _zip_package(blocks: list[dict], *, middle: dict | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("content_list.json", json.dumps(blocks))
        if middle is not None:
            archive.writestr("middle.json", json.dumps(middle))
    return buf.getvalue()


class TranslatedNativeTableStructureRecoveryTests(unittest.TestCase):
    """验证原生容错表（invalid_table_merge / invalid_table_html）在译后重读、渲染与防篡改边界。"""

    def _run_eager_job(
        self,
        html: str,
        *,
        translation_mode: str,
        provider: ControlledProvider | None = None,
    ) -> dict:
        blocks = [
            {"type": "text", "text": "Intro before table.", "page_idx": 0, "bbox": [50, 60, 760, 110]},
            {
                "type": "table",
                "html": html,
                "page_idx": 0,
                "bbox": [50, 160, 760, 360],
                "table_caption": ["Table 1. Fault Tolerant Table"],
            },
            {"type": "text", "text": "Outro after table.", "page_idx": 0, "bbox": [50, 400, 760, 460]},
        ]
        middle = {"pdf_info": [{"page_idx": 0, "page_size": [612, 792]}]}
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            runtime.settings.default_render_layout_strategy = SINGLE_COLUMN_LAYOUT_STRATEGY
            execution = runtime.document_job_execution_service
            execution.fake_mineru_client.result_zip_bytes = _zip_package(blocks, middle=middle)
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
                download_resp = client.get(f"/api/v1/document-jobs/{job_id}/download-url", headers=headers)
                docx_bytes = (
                    client.get(download_resp.json()["download_url"]).content
                    if download_resp.status_code == 200
                    else None
                )
                record = runtime.document_job_repository.get_document_job(job_id)
                result_file = (
                    runtime.document_file_repository.get_document_file(record.result_file_id)
                    if record and record.result_file_id
                    else None
                )
                ir_file = (
                    runtime.document_file_repository.get_document_file(record.document_ir_file_id)
                    if record and record.document_ir_file_id
                    else None
                )
                ir_bytes = runtime.file_upload_service.read_file_content(ir_file) if ir_file else None
                files = [f for f in runtime.document_file_repository.list_document_files() if f.job_id == job_id]
                return {
                    "job": job,
                    "docx": docx_bytes,
                    "result_metadata": result_file.metadata if result_file else None,
                    "ir_bytes": ir_bytes,
                    "files": files,
                }

    def test_merge_flaw_native_table_succeeds_in_both_direct_and_en2zh(self) -> None:
        direct_out = self._run_eager_job(ILLEGAL_MERGE_HTML, translation_mode="direct")
        self.assertEqual(direct_out["job"]["status"], "succeeded", direct_out["job"].get("error_message"))
        self.assertEqual(
            (direct_out["job"]["quality_status"], direct_out["job"]["delivery_status"]),
            ("blocked", "internal_draft"),
        )
        self.assertIsNotNone(direct_out["docx"])

        provider = ControlledProvider()
        en2zh_out = self._run_eager_job(ILLEGAL_MERGE_HTML, translation_mode="en2zh", provider=provider)
        job = en2zh_out["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))
        self.assertEqual(len(provider.requests), 1)
        self.assertIsNotNone(en2zh_out["docx"])

        word = Document(io.BytesIO(en2zh_out["docx"]))
        self.assertEqual(len(word.tables), 1)
        self.assertEqual(len(word.inline_shapes), 0)
        table_text = " ".join(cell.text for row in word.tables[0].rows for cell in row.cells)
        self.assertIn("译文：Param", table_text)
        self.assertIn("译文：Value", table_text)
        self.assertIn("译文：Tail", table_text)

        ir = DocumentIR.model_validate_json(en2zh_out["ir_bytes"])
        self.assertTrue(ir.metadata.translation_items_applied)
        review, = ir.metadata.table_structure_reviews
        self.assertEqual((review.reason, review.preserved_as), ("invalid_table_merge", "native"))
        fragment = ir.metadata.logical_table_groups[0].fragments[0]
        table_block = next(block for block in ir.blocks if block.id == fragment.render_owner_block_id)
        # 原始 raw_html 必须保持不变，不得以译文覆写原始证据。
        self.assertEqual(fragment.raw_html, ILLEGAL_MERGE_HTML)
        self.assertNotEqual(table_block.html, fragment.raw_html)
        self.assertIn("译文：Param", table_block.html or "")

        meta = en2zh_out["result_metadata"]
        self.assertEqual(meta["table_evidence"]["tables"][0]["render_state"], "native")
        self.assertIn("table_merge_geometry_repaired", meta["table_rendering"]["warning_flags"])
        validate_persisted_renderer_content(ir, en2zh_out["docx"], meta)

    def test_implicit_close_invalid_html_native_table_succeeds_in_en2zh(self) -> None:
        provider = ControlledProvider()
        outcome = self._run_eager_job(IMPLICIT_CLOSE_HTML, translation_mode="en2zh", provider=provider)
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual(len(provider.requests), 1)
        self.assertIsNotNone(outcome["docx"])

        word = Document(io.BytesIO(outcome["docx"]))
        self.assertEqual(len(word.tables), 1)
        row_texts = [cell.text for cell in word.tables[0].rows[0].cells]
        self.assertEqual(row_texts, ["译文：Alpha", "译文：Beta"])

        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        review, = ir.metadata.table_structure_reviews
        self.assertEqual((review.reason, review.preserved_as), ("invalid_table_html", "native"))
        fragment = ir.metadata.logical_table_groups[0].fragments[0]
        self.assertEqual(fragment.raw_html, IMPLICIT_CLOSE_HTML)
        validate_persisted_renderer_content(ir, outcome["docx"], outcome["result_metadata"])

    def test_merge_flaw_native_table_with_eq_subtree_preserves_math_in_en2zh(self) -> None:
        provider = ControlledProvider()
        outcome = self._run_eager_job(MERGE_WITH_EQ_HTML, translation_mode="en2zh", provider=provider)
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertIsNotNone(outcome["docx"])

        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        fragment = ir.metadata.logical_table_groups[0].fragments[0]
        table_block = next(block for block in ir.blocks if block.id == fragment.render_owner_block_id)
        self.assertEqual(fragment.raw_html, MERGE_WITH_EQ_HTML)
        self.assertIn("<eq>V_{CC}</eq>", table_block.html or "")
        self.assertIn("译文：Nominal", table_block.html or "")
        validate_persisted_renderer_content(ir, outcome["docx"], outcome["result_metadata"])

    def test_validate_structure_reviews_rejects_direct_mutation_and_translated_tampering(self) -> None:
        direct_out = self._run_eager_job(ILLEGAL_MERGE_HTML, translation_mode="direct")
        direct_ir = DocumentIR.model_validate_json(direct_out["ir_bytes"])
        direct_table = next(block for block in direct_ir.blocks if block.type == "table")
        mutated_direct = direct_ir.model_copy(deep=True)
        next(block for block in mutated_direct.blocks if block.id == direct_table.id).html = (
            '<table><tr><td rowspan="3">Changed</td><td>Value</td></tr><tr><td>Tail</td></tr></table>'
        )
        with self.assertRaises(TablePlaceholderError) as direct_err:
            validate_structure_reviews(mutated_direct)
        self.assertEqual(direct_err.exception.code, "table_placeholder_integrity_failed")
        with self.assertRaises(ValidationError):
            DocumentIR.model_validate_json(mutated_direct.model_dump_json())

        provider = ControlledProvider()
        translated_out = self._run_eager_job(MERGE_WITH_EQ_HTML, translation_mode="en2zh", provider=provider)
        translated_ir = DocumentIR.model_validate_json(translated_out["ir_bytes"])
        table_id = next(block.id for block in translated_ir.blocks if block.type == "table")

        tampered_cases = {
            "inject_script": (
                '<table><tr><td rowspan="3">译文：Supply <eq>V_{CC}</eq><script>alert(1)</script></td>'
                "<td>译文：Nominal</td></tr><tr><td>译文：Tail</td></tr></table>"
            ),
            "inject_img": (
                '<table><tr><td rowspan="3">译文：Supply <eq>V_{CC}</eq><img src="x.png"/></td>'
                "<td>译文：Nominal</td></tr><tr><td>译文：Tail</td></tr></table>"
            ),
            "alter_rowspan": (
                '<table><tr><td rowspan="2">译文：Supply <eq>V_{CC}</eq></td>'
                "<td>译文：Nominal</td></tr><tr><td>译文：Tail</td></tr></table>"
            ),
            "drop_row": (
                '<table><tr><td rowspan="3">译文：Supply <eq>V_{CC}</eq></td>'
                "<td>译文：Nominal</td></tr></table>"
            ),
            "wipe_cell": (
                '<table><tr><td rowspan="3">译文：Supply <eq>V_{CC}</eq></td>'
                "<td>   </td></tr><tr><td>译文：Tail</td></tr></table>"
            ),
            "alter_eq_subtree": (
                '<table><tr><td rowspan="3">译文：Supply <eq>V_{DD}</eq></td>'
                "<td>译文：Nominal</td></tr><tr><td>译文：Tail</td></tr></table>"
            ),
            "inject_extra_tag": (
                '<table><tr><td rowspan="3">译文：Supply <eq>V_{CC}</eq></td>'
                "<td><b>译文：Nominal</b></td></tr><tr><td>译文：Tail</td></tr></table>"
            ),
        }
        for case_name, bad_html in tampered_cases.items():
            with self.subTest(case=case_name):
                tampered = translated_ir.model_copy(deep=True)
                next(block for block in tampered.blocks if block.id == table_id).html = bad_html
                with self.assertRaises(TablePlaceholderError) as err:
                    validate_structure_reviews(tampered)
                self.assertEqual(err.exception.code, "table_placeholder_integrity_failed")
                with self.assertRaises(ValidationError):
                    DocumentIR.model_validate_json(tampered.model_dump_json())

    def test_translation_fan_in_fails_at_translation_validating_when_ir_corrupted(self) -> None:
        provider = ControlledProvider()
        original_apply = DocumentIRTranslationService.apply_replacements

        def corrupting_apply(service, document_ir, targets, replacements):
            original_apply(service, document_ir, targets, replacements)
            for block in document_ir.blocks:
                if block.type == "table":
                    block.html = "<table><tr><td>被篡改结构</td></tr></table>"

        with patch.object(DocumentIRTranslationService, "apply_replacements", corrupting_apply):
            outcome = self._run_eager_job(ILLEGAL_MERGE_HTML, translation_mode="en2zh", provider=provider)

        job = outcome["job"]
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["failed_stage"], "translation_validating")
        self.assertEqual(job["error_code"], "translation_failed")
        self.assertIn("table_placeholder_integrity_failed", job["error_message"] or "")
        self.assertIsNone(job["result_file_id"])
        self.assertFalse(
            any(
                f.file_type == "document_ir" and (f.metadata.get("translation") or {}).get("applied") is True
                for f in outcome["files"]
            )
        )


if __name__ == "__main__":
    unittest.main()
