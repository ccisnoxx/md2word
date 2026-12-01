"""第一批 P1-02/P1-03 定向回归：单遍对象预检批量收敛、写期动态上限、耗时预算与异常白名单失败关闭。"""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient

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
from app.services.renderer.errors import TableRenderError
from app.services.renderer.layout_plan import STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY
from app.services.renderer.render_evidence import validate_persisted_renderer_content
from app.services.renderer.render_preparation import preflight_single_column_render_objects
from app.services.renderer.word_renderer import DocumentIRWordRenderer
from tests import test_fastapi_jobs_backend as fixtures
from tests.document_job_list_query_v2_publication_fixtures import RecordingPreviewProvider
from tests.test_pdf_crop import _source as make_pdf_source
from tests.test_translation_integrity_execution import ControlledProvider

HEALTHY_TABLE_HTML = (
    "<table><tr><th>Param</th><th>Value</th></tr>"
    "<tr><td>VDD</td><td>3.3V</td></tr></table>"
)


def _xml_control_bad_table_html(index: int) -> str:
    # 含 XML 1.0 非法控制字符 \x0b：可通过 HTML 规范化与翻译，但在 OOXML 渲染前/写期必触发可恢复表格渲染失败。
    return (
        "<table><tr><th>Param</th><th>Spec</th></tr>"
        f"<tr><td>BadItem{index}</td><td>Bad\x0bVal{index}</td></tr></table>"
    )


def _many_tables_zip(bad_count: int, *, xml_bad: bool = True) -> bytes:
    blocks: list[dict] = [
        {"type": "text", "text": "Intro paragraph before tables.", "page_idx": 0},
        {"type": "table", "html": HEALTHY_TABLE_HTML, "table_caption": ["Table 0. Healthy"], "page_idx": 0},
    ]
    for idx in range(bad_count):
        html = _xml_control_bad_table_html(idx + 1) if xml_bad else (
            "<table><tr><th>Param</th><th>Spec</th></tr>"
            f"<tr><td>Item{idx + 1}</td><td>Val{idx + 1}</td></tr></table>"
        )
        blocks.append(
            {
                "type": "table",
                "html": html,
                "table_caption": [f"Table {idx + 1}. Case {idx + 1}"],
                "page_idx": idx // 5,
            }
        )
    blocks.append({"type": "text", "text": "Outro paragraph after tables.", "page_idx": bad_count // 5})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("content_list.json", json.dumps(blocks))
    return buf.getvalue()


class RenderPreflightAndAllowlistTests(unittest.TestCase):
    """验证 P1-02（6/10/20 坏对象预检单跳收敛、写期动态上限、耗时预算）与 P1-03（内部缺陷与篡改失败关闭）。"""

    def _run_job(
        self,
        zip_bytes: bytes,
        *,
        translation_mode: str = "direct",
        max_attempts: int = 5,
        time_budget_seconds: float = 120.0,
    ):
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            runtime.settings.default_render_layout_strategy = STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY
            runtime.settings.render_degradation_max_attempts = max_attempts
            runtime.settings.render_degradation_time_budget_seconds = time_budget_seconds
            execution = runtime.document_job_execution_service
            execution.fake_mineru_client.result_zip_bytes = zip_bytes
            execution.settings.word_preview_backend = "sandboxed"
            execution.rendering.results.word_preview_service.provider = RecordingPreviewProvider()
            if translation_mode != "direct":
                execution.translation_batches.deps.document_ir_translation_service = DocumentIRTranslationService(
                    ControlledProvider()
                )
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
                review_blocks_resp = client.get(
                    f"/api/v1/document-jobs/{job_id}/review/blocks", headers=headers, params={"limit": 50},
                )
                review_blocks_body = review_blocks_resp.json() if review_blocks_resp.status_code == 200 else None
                first_degraded_detail = None
                if review_blocks_body:
                    degraded_item = next(
                        (
                            item for item in review_blocks_body["items"]
                            if item.get("render_degradation") in {"missing_notice", "editable_transcript"}
                        ),
                        None,
                    )
                    if degraded_item is not None:
                        snapshot_id = review_blocks_body["content_snapshot"]["snapshot_id"]
                        detail_resp = client.get(
                            f"/api/v1/document-jobs/{job_id}/review/blocks/{degraded_item['block_id']}",
                            headers=headers,
                            params={"snapshot_id": snapshot_id},
                        )
                        if detail_resp.status_code == 200:
                            first_degraded_detail = detail_resp.json()
                download_resp = client.get(f"/api/v1/document-jobs/{job_id}/download-url", headers=headers)
                docx_bytes = (
                    client.get(download_resp.json()["download_url"]).content
                    if download_resp.status_code == 200
                    else None
                )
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
                events = runtime.document_job_event_repository.list_document_job_events(job_id)
                return {
                    "job": job,
                    "docx": docx_bytes,
                    "result_metadata": result_file.metadata if result_file else None,
                    "ir_bytes": ir_bytes,
                    "events": events,
                    "review_blocks_status": review_blocks_resp.status_code,
                    "review_blocks_body": review_blocks_body,
                    "first_degraded_detail": first_degraded_detail,
                }

    def test_preflight_converges_6_10_20_independent_bad_tables_in_single_hop_and_single_render(self) -> None:
        original_render = DocumentIRWordRenderer.render_to_result
        for bad_count, mode in ((6, "direct"), (10, "en2zh"), (20, "direct")):
            with self.subTest(bad_count=bad_count, mode=mode):
                render_calls = {"count": 0}

                def counted_render(renderer_self, *args, **kwargs):
                    render_calls["count"] += 1
                    return original_render(renderer_self, *args, **kwargs)

                with patch.object(DocumentIRWordRenderer, "render_to_result", counted_render):
                    outcome = self._run_job(_many_tables_zip(bad_count, xml_bad=True), translation_mode=mode)

                job = outcome["job"]
                self.assertEqual(job["status"], "succeeded", job.get("error_message"))
                self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))
                # 预检单跳批量收敛后，仅需执行 1 次正式 Word 渲染与 1 次降级 IR 登记。
                self.assertEqual(render_calls["count"], 1)
                degrade_events = [
                    ev for ev in outcome["events"]
                    if ev.event_type == "file_registered" and ev.payload.get("missing_notice_block_ids")
                ]
                self.assertEqual(len(degrade_events), 1)
                self.assertEqual(degrade_events[0].payload["preflight_degraded_count"], bad_count)
                self.assertEqual(len(degrade_events[0].payload["missing_notice_block_ids"]), bad_count)

                word = Document(io.BytesIO(outcome["docx"]))
                # 1 张健康原生表完整保留，其余 bad_count 张转为可见缺失提示。
                self.assertEqual(len(word.tables), 1)
                ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
                self.assertEqual(len(ir.metadata.missing_asset_notices), bad_count)
                validate_persisted_renderer_content(ir, outcome["docx"], outcome["result_metadata"])

                self.assertEqual(outcome["review_blocks_status"], 200)
                if mode == "en2zh":
                    self.assertIsNotNone(outcome["review_blocks_body"]["content_snapshot"].get("degraded_target_source_ir_file_id"))
                    self.assertIsNotNone(outcome["first_degraded_detail"])
                    target_table_texts = [
                        part["text"]
                        for part in outcome["first_degraded_detail"]["items"]
                        if part["kind"] == "table_text" and part["side"] == "target"
                    ]
                    self.assertTrue(any(text.startswith("译文：") for text in target_table_texts))

    def test_write_time_dynamic_limit_recovers_beyond_5_tables_and_respects_zero_switch(self) -> None:
        original_add_table = DocumentIRWordRenderer._add_configured_table
        injected = {"count": 0}

        def fail_first_eight_tables(renderer_self, document, rows, cols, width, config, **kwargs):
            if injected["count"] < 8:
                injected["count"] += 1
                raise TableRenderError("table_render_failed")
            return original_add_table(renderer_self, document, rows, cols, width, config, **kwargs)

        with patch.object(DocumentIRWordRenderer, "_add_configured_table", fail_first_eight_tables):
            outcome = self._run_job(_many_tables_zip(8, xml_bad=False), max_attempts=5)

        self.assertEqual(injected["count"], 8)
        self.assertEqual(outcome["job"]["status"], "succeeded", outcome["job"].get("error_message"))
        self.assertEqual((outcome["job"]["quality_status"], outcome["job"]["delivery_status"]), ("blocked", "internal_draft"))
        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        self.assertEqual(len(ir.metadata.missing_asset_notices), 8)
        validate_persisted_renderer_content(ir, outcome["docx"], outcome["result_metadata"])

        # render_degradation_max_attempts=0 必须彻底关闭预检与写期降级。
        disabled_outcome = self._run_job(_many_tables_zip(2, xml_bad=True), max_attempts=0)
        self.assertEqual(disabled_outcome["job"]["status"], "failed")
        self.assertEqual(disabled_outcome["job"]["failed_stage"], "rendering")

    def test_time_budget_exceeded_fails_closed_without_partial_docx(self) -> None:
        clock = {"now": 100.0}

        def always_fail_table(renderer_self, document, rows, cols, width, config, **kwargs):
            # 在进入异常降级判断前推进虚拟时钟超出总耗时预算。
            clock["now"] += 20.0
            raise TableRenderError("table_render_failed")

        def fake_perf_counter() -> float:
            return clock["now"]

        with (
            patch.object(DocumentIRWordRenderer, "_add_configured_table", always_fail_table),
            patch("app.domains.document_jobs.render_execution.time.perf_counter", side_effect=fake_perf_counter),
        ):
            outcome = self._run_job(_many_tables_zip(2, xml_bad=False), time_budget_seconds=10.0)

        self.assertEqual(outcome["job"]["status"], "failed")
        self.assertEqual(outcome["job"]["failed_stage"], "rendering")
        self.assertIsNone(outcome["docx"])

    def test_internal_attribute_error_in_table_writer_fails_closed_not_degraded(self) -> None:
        def boom_attr_error(*args, **kwargs):
            raise AttributeError("'NoneType' object has no attribute 'grid_span'")

        with patch.object(DocumentIRWordRenderer, "_append_native_rows", boom_attr_error):
            outcome = self._run_job(_many_tables_zip(1, xml_bad=False))

        job = outcome["job"]
        self.assertEqual((job["status"], job["failed_stage"], job["error_code"]),
                         ("failed", "rendering", "document_job_unexpected_error"))
        self.assertIsNone(outcome["docx"])
        self.assertFalse(any(ev.payload.get("missing_notice_block_ids") for ev in outcome["events"]))
        self.assertEqual(job["failure_diagnostic"]["operation_kind"], "logical_table")
        self.assertEqual(job["failure_diagnostic"]["reason_code"], "AttributeError")

    def test_preflight_distinguishes_corrupt_image_vs_tampered_checksum_vs_missing_bytes(self) -> None:
        corrupt_bytes = b"not-a-valid-png-stream"
        corrupt_sha = "sha256:" + hashlib.sha256(corrupt_bytes).hexdigest()
        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_img_pf", source_file_id="file_src", document_language="en"),
            pages=[DocumentIRPage(index=0, width=1000.0, height=1000.0)],
            blocks=[
                DocumentIRBlock(
                    id="b_img_corrupt", type="image", order=0, page_index=0, asset_ref="asset_corrupt",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 50, 400, 300)),
                ),
                DocumentIRBlock(
                    id="b_img_missing", type="image", order=1, page_index=0, asset_ref="asset_missing",
                    layout=DocumentIRBlockLayout(page_index=0, bbox=(50, 350, 400, 600)),
                ),
            ],
            assets=[
                DocumentIRAsset(
                    id="asset_corrupt", kind="image", source_path="images/corrupt.png",
                    mime_type="image/png", checksum_sha256=corrupt_sha,
                ),
                DocumentIRAsset(
                    id="asset_missing", kind="image", source_path="images/missing.png",
                    mime_type="image/png", checksum_sha256=corrupt_sha,
                ),
            ],
        )

        # 1. 合法校验和但无法解码的损坏图进可恢复集合；缺失字节（None）严守 V7 不降级。
        pf = preflight_single_column_render_objects(
            ir,
            layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
            image_loader=lambda asset: corrupt_bytes if asset.id == "asset_corrupt" else None,
        )
        self.assertEqual(pf.image_block_ids, ("b_img_corrupt",))
        self.assertNotIn("b_img_missing", pf.image_block_ids)

        # 2. 校验和不符（篡改字节）必须立即抛 DocumentIntegrityError 失败关闭。
        with self.assertRaises(DocumentIntegrityError) as ctx:
            preflight_single_column_render_objects(
                ir,
                layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                image_loader=lambda asset: b"tampered-bytes" if asset.id == "asset_corrupt" else None,
            )
        self.assertIn("ir_docx_integrity:image_checksum_mismatch", ctx.exception.evidence["blocking_quality_flags"])


if __name__ == "__main__":
    unittest.main()
