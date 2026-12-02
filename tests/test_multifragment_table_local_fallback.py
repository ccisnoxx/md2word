"""跨页多片段逻辑表对象级恢复与精确片段定位测试（P2-2 / V5-V7）。"""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from docx import Document
from fastapi.testclient import TestClient

from app.domains.translation.document_ir_translator import DocumentIRTranslationService
from app.domains.translation.models import TranslationTextItem
from app.main import create_app
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.models import DocumentIR
from app.services.failure_context import attach_failure_context
from app.services.renderer.errors import TableRenderError
from app.services.renderer.layout_plan import SINGLE_COLUMN_LAYOUT_STRATEGY
from app.services.renderer.render_evidence import validate_persisted_renderer_content
from app.services.renderer.word_renderer import DocumentIRWordRenderer
from tests import test_fastapi_jobs_backend as fixtures
from tests.document_job_list_query_v2_publication_fixtures import RecordingPreviewProvider
from tests.test_pdf_crop import _source as make_pdf_source
from tests.test_translation_integrity_execution import ControlledProvider

PAGE1_TABLE_HTML = (
    "<table><tr><th>Parameter</th><th>MIN</th><th>MAX</th></tr>"
    "<tr><td>Gain</td><td>1.0</td><td>2.0</td></tr></table>"
)
PAGE2_TABLE_HTML = (
    "<table><tr><th>Parameter</th><th>MIN</th><th>MAX</th></tr>"
    "<tr><td>Bandwidth</td><td>10</td><td>20</td></tr></table>"
)


def _make_continuation_provider() -> ControlledProvider:
    """保持中文标准续表题注前缀（表 4-1 / 续），使翻译后跨页逻辑表仍合并为同一原生 TableRenderUnit。"""
    provider = ControlledProvider()

    def _transform(request, items):
        result = []
        for req_item, out_item in zip(request.items, items):
            if req_item.text.startswith("Table "):
                translated = req_item.text.replace("Table ", "表 ", 1).replace("(continued)", "（续）")
                result.append(TranslationTextItem(id=out_item.id, text=translated))
            else:
                result.append(out_item)
        return tuple(result)

    provider.transform = _transform
    return provider


def _two_page_logical_table_zip() -> bytes:
    """构造跨 2 页且构成单个 LogicalTableGroup 的 MinerU v2 压缩包。"""
    pages = [
        [
            {
                "type": "paragraph",
                "bbox": [40, 40, 960, 120],
                "content": {"paragraph_content": [{"type": "text", "content": "Intro before multipage table."}]},
            },
            {
                "type": "table",
                "bbox": [40, 650, 960, 960],
                "content": {
                    "table_caption": [{"type": "text", "content": "Table 4-1. Electrical Limits"}],
                    "html": PAGE1_TABLE_HTML,
                },
            },
        ],
        [
            {
                "type": "table",
                "bbox": [40, 40, 960, 340],
                "content": {
                    "table_caption": [{"type": "text", "content": "Table 4-1. Electrical Limits (continued)"}],
                    "html": PAGE2_TABLE_HTML,
                },
            },
            {
                "type": "paragraph",
                "bbox": [40, 420, 960, 520],
                "content": {"paragraph_content": [{"type": "text", "content": "Outro after multipage table."}]},
            },
        ],
    ]
    layout = {"pdf_info": [{"page_idx": idx, "page_size": [1000, 1000]} for idx in range(2)]}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("sample_content_list_v2.json", json.dumps(pages))
        archive.writestr("layout.json", json.dumps(layout))
    return buf.getvalue()


def _premerged_upstream_coverage_zip() -> bytes:
    """构造带 upstream_coverage 空续片的跨 2 页逻辑表，用于验证主片降级时同步清理上游覆盖。"""
    p0_pre = (
        "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
        "<tr><td>1</td><td>VDD</td><td>Supply</td></tr></table>"
    )
    p1_pre = (
        "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
        "<tr><td>2</td><td>GND</td><td>Ground</td></tr></table>"
    )
    merged = (
        "<table><tr><td>Pin</td><td>Signal</td><td>Desc</td></tr>"
        "<tr><td>1</td><td>VDD</td><td>Supply</td></tr>"
        "<tr><td>2</td><td>GND</td><td>Ground</td></tr></table>"
    )
    content_v2 = [
        [
            {
                "type": "paragraph",
                "bbox": [40, 20, 960, 70],
                "content": {"paragraph_content": [{"type": "text", "content": "Before premerged table."}]},
            },
            {
                "type": "table",
                "bbox": [100, 100, 900, 600],
                "content": {
                    "html": merged,
                    "image_source": {"path": "images/"},
                    "table_caption": [{"type": "text", "content": "Table 1. Pin Map"}],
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
                "content": {"paragraph_content": [{"type": "text", "content": "After premerged table."}]},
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
                "preproc_blocks": [_ltbl(0, [50, 80, 450, 480], p0_pre, caption="Table 1. Pin Map")],
                "para_blocks": [_ltbl(0, [50, 80, 450, 480], merged, caption="Table 1. Pin Map")],
            },
            {
                "page_idx": 1,
                "page_size": [500, 800],
                "preproc_blocks": [_ltbl(0, [50, 80, 450, 320], p1_pre)],
                "para_blocks": [_ltbl(0, [50, 80, 450, 320], None, deleted=True)],
            },
        ],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("sample_content_list_v2.json", json.dumps(content_v2))
        archive.writestr("layout.json", json.dumps(layout))
    return buf.getvalue()


def _two_separate_tables_zip() -> bytes:
    """构造同页两张相互独立的表格（分属两个 LogicalTableGroup），用于测试跨组降级拒绝。"""
    blocks = [
        {"type": "table", "html": PAGE1_TABLE_HTML, "page_idx": 0, "table_caption": ["Table 1. First"]},
        {"type": "text", "text": "Separator text.", "page_idx": 0},
        {"type": "table", "html": PAGE2_TABLE_HTML, "page_idx": 0, "table_caption": ["Table 2. Second"]},
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("content_list.json", json.dumps(blocks))
    return buf.getvalue()


class MultiFragmentTableLocalFallbackTests(unittest.TestCase):
    """验证单栏策略下多片段逻辑表的单片段精准降级、整组降级及失败关闭负例。"""

    def _run_eager_job(
        self,
        zip_bytes: bytes,
        *,
        translation_mode: str = "direct",
        provider: ControlledProvider | None = None,
    ) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            runtime.settings.default_render_layout_strategy = SINGLE_COLUMN_LAYOUT_STRATEGY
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
                review_blocks_resp = client.get(
                    f"/api/v1/document-jobs/{job_id}/review/blocks",
                    headers=headers,
                )
                review_blocks_status = review_blocks_resp.status_code
                review_blocks_body = review_blocks_resp.json() if review_blocks_status == 200 else None
                block_details: dict[str, dict] = {}
                if review_blocks_body and review_blocks_body.get("content_snapshot"):
                    snapshot_id = review_blocks_body["content_snapshot"]["snapshot_id"]
                    for item in review_blocks_body["items"]:
                        if item["block_type"] == "table":
                            detail_resp = client.get(
                                f"/api/v1/document-jobs/{job_id}/review/blocks/{item['block_id']}",
                                headers=headers,
                                params={"snapshot_id": snapshot_id, "limit": 50},
                            )
                            self.assertEqual(detail_resp.status_code, 200, detail_resp.text)
                            block_details[item["block_id"]] = detail_resp.json()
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
                docx_bytes = (
                    client.get(download_resp.json()["download_url"]).content
                    if download_resp.status_code == 200 else None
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
                files = [f for f in runtime.document_file_repository.list_document_files() if f.job_id == job_id]
                events = runtime.document_job_event_repository.list_document_job_events(job_id)
                return {
                    "job": job,
                    "approve_status": approve_status,
                    "review_blocks_status": review_blocks_status,
                    "review_blocks_body": review_blocks_body,
                    "block_details": block_details,
                    "docx": docx_bytes,
                    "result_metadata": result_file.metadata if result_file else None,
                    "ir_bytes": ir_bytes,
                    "files": files,
                    "events": events,
                }

    def test_v5_second_fragment_writer_failure_degrades_only_bad_fragment_in_direct_and_translation(self) -> None:
        original_append = DocumentIRWordRenderer._append_native_rows

        for mode in ("direct", "en2zh"):
            with self.subTest(mode=mode):
                failed_once = {"done": False}

                def fail_fragment_two(renderer_self, table, fragment, width, config, context, **kwargs):
                    if not failed_once["done"] and fragment.source.source_span.page_index == 1:
                        failed_once["done"] = True
                        raise TableRenderError("table_render_failed", block_index=fragment.block_index)
                    return original_append(renderer_self, table, fragment, width, config, context, **kwargs)

                provider = _make_continuation_provider() if mode == "en2zh" else None
                with patch.object(DocumentIRWordRenderer, "_append_native_rows", fail_fragment_two):
                    outcome = self._run_eager_job(
                        _two_page_logical_table_zip(),
                        translation_mode=mode,
                        provider=provider,
                    )

                self.assertTrue(failed_once["done"])
                job = outcome["job"]
                self.assertEqual(job["status"], "succeeded", job.get("error_message"))
                self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))
                self.assertEqual(outcome["review_blocks_status"], 200)
                blocks_body = outcome["review_blocks_body"]
                table_blocks = [item for item in blocks_body["items"] if item["block_type"] == "table"]
                self.assertEqual(len(table_blocks), 2)
                # 仅第 2 片段被降级为 editable_transcript（保留可读单元格转录），第 1 片段保持原生且不标记 render_degradation。
                self.assertNotIn("render_degradation", table_blocks[0])
                self.assertEqual(table_blocks[1].get("render_degradation"), "editable_transcript")
                if mode == "en2zh":
                    self.assertEqual(blocks_body["content_snapshot"]["translation"]["availability"], "available")
                    degrade_ev = next(
                        ev for ev in outcome["events"]
                        if ev.event_type == "file_registered" and ev.payload.get("missing_notice_block_ids")
                    )
                    self.assertEqual(
                        blocks_body["content_snapshot"].get("degraded_target_source_ir_file_id"),
                        degrade_ev.payload["degraded_from_document_ir_file_id"],
                    )
                    degraded_detail = outcome["block_details"][table_blocks[1]["block_id"]]
                    target_table_texts = [
                        part["text"]
                        for part in degraded_detail["items"]
                        if part["kind"] == "table_text" and part["side"] == "target"
                    ]
                    self.assertTrue(any("Bandwidth" in text for text in target_table_texts))
                    self.assertTrue(any(text.startswith("译文：") for text in target_table_texts))
                    batch_parts = [part for part in degraded_detail["items"] if part["kind"] == "batch"]
                    self.assertTrue(batch_parts)
                    self.assertTrue(all(part["batch"]["integrity_status"] == "passed" for part in batch_parts))
                else:
                    self.assertNotIn("degraded_target_source_ir_file_id", blocks_body["content_snapshot"])
                self.assertGreaterEqual(outcome["approve_status"], 400)
                self.assertFalse(any(f.metadata.get("origin") == "pdf_page_raster" for f in outcome["files"]))

                word = Document(io.BytesIO(outcome["docx"]))
                # 第 1 片段保持原生可编辑表格，第 2 片段降级为可见缺失提示。
                self.assertEqual(len(word.tables), 1)
                table_text = " ".join(cell.text for row in word.tables[0].rows for cell in row.cells)
                self.assertIn("Gain", table_text)
                self.assertNotIn("Bandwidth", table_text)

                texts = [p.text for p in word.paragraphs if p.text.strip()]
                expected_intro = "译文：Intro before multipage table." if mode == "en2zh" else "Intro before multipage table."
                expected_outro = "译文：Outro after multipage table." if mode == "en2zh" else "Outro after multipage table."
                self.assertIn(expected_intro, texts)
                self.assertIn(expected_outro, texts)
                self.assertTrue(any("第 2 页" in t and "已保留可编辑文本转录" in t for t in texts))
                self.assertTrue(any("Bandwidth" in t and "|" in t for t in texts))

                meta = outcome["result_metadata"]
                self.assertEqual(meta["table_evidence"]["tables"][0]["render_state"], "mixed")
                self.assertEqual(meta["table_evidence"]["tables"][0]["status"], "blocked")

                degrade_events = [
                    ev for ev in outcome["events"]
                    if ev.event_type == "file_registered" and ev.payload.get("missing_notice_block_ids")
                ]
                self.assertEqual(len(degrade_events), 1)
                self.assertEqual(len(degrade_events[0].payload["missing_notice_block_ids"]), 1)
                self.assertEqual(degrade_events[0].payload["failure_context"]["source_page_index"], 1)

                ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
                self.assertEqual(len(ir.metadata.missing_asset_notices), 1)
                validate_persisted_renderer_content(ir, outcome["docx"], meta)

    def test_v6_whole_logical_table_setup_failure_degrades_group_as_local_unit_in_direct_and_translation(self) -> None:
        original_add_table = DocumentIRWordRenderer._add_configured_table

        for mode in ("direct", "en2zh"):
            with self.subTest(mode=mode):
                failed_once = {"done": False}

                def fail_table_setup(renderer_self, document, rows, cols, width, config, **kwargs):
                    if not failed_once["done"]:
                        failed_once["done"] = True
                        raise TableRenderError("table_render_failed")
                    return original_add_table(renderer_self, document, rows, cols, width, config, **kwargs)

                provider = _make_continuation_provider() if mode == "en2zh" else None
                with patch.object(DocumentIRWordRenderer, "_add_configured_table", fail_table_setup):
                    outcome = self._run_eager_job(
                        _two_page_logical_table_zip(),
                        translation_mode=mode,
                        provider=provider,
                    )

                self.assertTrue(failed_once["done"])
                job = outcome["job"]
                self.assertEqual(job["status"], "succeeded", job.get("error_message"))
                self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))
                self.assertEqual(outcome["review_blocks_status"], 200)
                blocks_body = outcome["review_blocks_body"]
                table_blocks = [item for item in blocks_body["items"] if item["block_type"] == "table"]
                self.assertEqual(len(table_blocks), 2)
                self.assertTrue(all(item.get("render_degradation") == "editable_transcript" for item in table_blocks))
                if mode == "en2zh":
                    self.assertEqual(blocks_body["content_snapshot"]["translation"]["availability"], "available")
                    degrade_ev = next(
                        ev for ev in outcome["events"]
                        if ev.event_type == "file_registered" and ev.payload.get("missing_notice_block_ids")
                    )
                    self.assertEqual(
                        blocks_body["content_snapshot"].get("degraded_target_source_ir_file_id"),
                        degrade_ev.payload["degraded_from_document_ir_file_id"],
                    )
                    for degraded_block in table_blocks:
                        detail = outcome["block_details"][degraded_block["block_id"]]
                        target_table_texts = [
                            part["text"]
                            for part in detail["items"]
                            if part["kind"] == "table_text" and part["side"] == "target"
                        ]
                        self.assertTrue(any(text.startswith("译文：") for text in target_table_texts))
                else:
                    self.assertNotIn("degraded_target_source_ir_file_id", blocks_body["content_snapshot"])
                self.assertGreaterEqual(outcome["approve_status"], 400)
                self.assertFalse(any(f.metadata.get("origin") == "pdf_page_raster" for f in outcome["files"]))

                word = Document(io.BytesIO(outcome["docx"]))
                self.assertEqual(len(word.tables), 0)
                texts = [p.text for p in word.paragraphs if p.text.strip()]
                expected_intro = "译文：Intro before multipage table." if mode == "en2zh" else "Intro before multipage table."
                expected_outro = "译文：Outro after multipage table." if mode == "en2zh" else "Outro after multipage table."
                self.assertIn(expected_intro, texts)
                self.assertIn(expected_outro, texts)
                self.assertTrue(any("第 1 页" in t and "已保留可编辑文本转录" in t for t in texts))
                self.assertTrue(any("第 2 页" in t and "已保留可编辑文本转录" in t for t in texts))

                meta = outcome["result_metadata"]
                self.assertEqual(meta["table_evidence"]["tables"][0]["render_state"], "editable_transcript")
                self.assertEqual(meta["table_evidence"]["tables"][0]["status"], "blocked")

                degrade_events = [
                    ev for ev in outcome["events"]
                    if ev.event_type == "file_registered" and ev.payload.get("missing_notice_block_ids")
                ]
                self.assertEqual(len(degrade_events), 1)
                self.assertEqual(len(degrade_events[0].payload["missing_notice_block_ids"]), 2)

                ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
                self.assertEqual(len(ir.metadata.missing_asset_notices), 2)
                validate_persisted_renderer_content(ir, outcome["docx"], meta)

    def test_v6_premerged_upstream_coverage_table_degrades_cleanly_without_orphans(self) -> None:
        original_add_table = DocumentIRWordRenderer._add_configured_table
        failed_once = {"done": False}

        def fail_once(renderer_self, document, rows, cols, width, config, **kwargs):
            if not failed_once["done"]:
                failed_once["done"] = True
                raise TableRenderError("table_render_failed")
            return original_add_table(renderer_self, document, rows, cols, width, config, **kwargs)

        with patch.object(DocumentIRWordRenderer, "_add_configured_table", fail_once):
            outcome = self._run_eager_job(_premerged_upstream_coverage_zip())

        self.assertTrue(failed_once["done"])
        job = outcome["job"]
        self.assertEqual(job["status"], "succeeded", job.get("error_message"))
        self.assertEqual((job["quality_status"], job["delivery_status"]), ("blocked", "internal_draft"))

        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        group = ir.metadata.logical_table_groups[0]
        self.assertTrue(all(fragment.upstream_coverage is None for fragment in group.fragments))
        self.assertEqual(len(ir.metadata.missing_asset_notices), 1)
        meta = outcome["result_metadata"]
        # 主片保留可编辑文本转录、空续片无文本落缺失提示，逻辑表整体状态为 mixed。
        self.assertEqual(meta["table_evidence"]["tables"][0]["render_state"], "mixed")
        validate_persisted_renderer_content(ir, outcome["docx"], meta)

    def test_v6_mixed_empty_continuation_owner_still_degrades_without_duplicate_notice(self) -> None:
        # 主表第 1 页有效、第 2 页为空续表（建 IR 时已为第 1 页主块挂上 missing_asset_notice），
        # 运行期若主表渲染也失败，应顺利降级为整组 missing_notice 且不产生重复 MissingAssetNotice。
        blocks = [
            {"type": "text", "text": "Before mixed failure.", "page_idx": 0},
            {"type": "table", "table_body": PAGE1_TABLE_HTML, "table_caption": ["Table 2. Mixed"], "page_idx": 0},
            {"type": "table", "html": "", "img_path": "images/", "bbox": [50, 80, 760, 320], "page_idx": 1},
            {"type": "text", "text": "After mixed failure.", "page_idx": 1},
        ]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("content_list.json", json.dumps(blocks))

        original_add_table = DocumentIRWordRenderer._add_configured_table
        failed_once = {"done": False}

        def fail_once(renderer_self, document, rows, cols, width, config, **kwargs):
            if not failed_once["done"]:
                failed_once["done"] = True
                raise TableRenderError("table_render_failed")
            return original_add_table(renderer_self, document, rows, cols, width, config, **kwargs)

        with patch.object(DocumentIRWordRenderer, "_add_configured_table", fail_once):
            outcome = self._run_eager_job(buf.getvalue())

        self.assertTrue(failed_once["done"])
        self.assertEqual(outcome["job"]["status"], "succeeded", outcome["job"].get("error_message"))
        ir = DocumentIR.model_validate_json(outcome["ir_bytes"])
        self.assertEqual(len(ir.metadata.missing_asset_notices), 1)
        meta = outcome["result_metadata"]
        # 主片保留可编辑文本转录、空续片无文本落缺失提示，逻辑表整体状态为 mixed。
        self.assertEqual(meta["table_evidence"]["tables"][0]["render_state"], "mixed")
        validate_persisted_renderer_content(ir, outcome["docx"], meta)

    def test_v7_cross_group_block_ids_and_integrity_error_refuse_object_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            runtime.settings.default_render_layout_strategy = SINGLE_COLUMN_LAYOUT_STRATEGY
            execution = runtime.document_job_execution_service
            execution.fake_mineru_client.result_zip_bytes = _two_separate_tables_zip()
            with TestClient(create_app(runtime)) as client:
                headers = fixtures.build_auth_header(client)
                source = fixtures.FastAPIJobsBackendTests._upload_source_pdf(
                    self, client, headers, pdf_content=make_pdf_source(media="0 0 612 792").content,
                )
                created = client.post(
                    "/api/v1/document-jobs",
                    headers=headers,
                    json={"source_file_id": source["id"], "translation_mode": "direct", "document_language": "en"},
                )
                self.assertEqual(created.status_code, 201, created.text)
                job_id = created.json()["job_id"]
                job = runtime.document_job_repository.get_document_job(job_id)
                ir_file = runtime.document_file_repository.get_document_file(job.document_ir_file_id)
                ir = DocumentIR.model_validate_json(runtime.file_upload_service.read_file_content(ir_file))

                table_ids = [block.id for block in ir.blocks if block.type == "table"]
                self.assertEqual(len(table_ids), 2)
                self.assertEqual(len(ir.metadata.logical_table_groups), 2)

                # 1. 跨组多块异常即使属于可恢复表错误也绝不允许降级。
                cross_group_error = TableRenderError("table_render_failed")
                attach_failure_context(
                    cross_group_error,
                    operation_index=0,
                    operation_kind="logical_table",
                    section_id="section:0001",
                    block_ids=table_ids,
                    source_page_index=0,
                    unit_id="unit:test",
                )
                degraded = execution.rendering._degrade_render_failure_object(
                    job, ir_file, ir, cross_group_error, trace_id=None,
                )
                self.assertIsNone(degraded)

                # 2. DocumentIntegrityError 属于契约完整性错误，绝不允许降级。
                integrity_error = DocumentIntegrityError(
                    "ir_docx_integrity:table_count_mismatch",
                    {"blocking_quality_flags": ["ir_docx_integrity:table_count_mismatch"]},
                )
                attach_failure_context(
                    integrity_error,
                    operation_index=0,
                    operation_kind="logical_table",
                    section_id="section:0001",
                    block_ids=[table_ids[0]],
                    source_page_index=0,
                    unit_id="unit:test",
                )
                degraded_integrity = execution.rendering._degrade_render_failure_object(
                    job, ir_file, ir, integrity_error, trace_id=None,
                )
                self.assertIsNone(degraded_integrity)

                # 3. 未知内部程序缺陷（AttributeError/TypeError/IndexError/AssertionError/裸 RuntimeError）绝不允许降级。
                for internal_error in (
                    AttributeError("simulated internal attr bug"),
                    TypeError("simulated internal type bug"),
                    IndexError("simulated internal index bug"),
                    KeyError("simulated_missing_key"),
                    AssertionError("simulated assertion bug"),
                    RuntimeError("simulated unclassified runtime bug"),
                    ValueError("simulated unclassified value bug"),
                ):
                    with self.subTest(error_type=type(internal_error).__name__):
                        attach_failure_context(
                            internal_error,
                            operation_index=0,
                            operation_kind="logical_table",
                            section_id="section:0001",
                            block_ids=[table_ids[0]],
                            source_page_index=0,
                            unit_id="unit:test",
                        )
                        self.assertIsNone(
                            execution.rendering._degrade_render_failure_object(
                                job, ir_file, ir, internal_error, trace_id=None,
                            )
                        )

    def test_v8_translation_multihop_degradation_chain_and_tamper_guards(self) -> None:
        """验证翻译模式多跳对象级降级链可追溯复核，且环链/跨代/跨任务/非降级内容篡改均失败关闭。"""
        original_add_table = DocumentIRWordRenderer._add_configured_table
        failure_count = {"count": 0}

        def fail_first_two_tables(renderer_self, document, rows, cols, width, config, **kwargs):
            if failure_count["count"] < 2:
                failure_count["count"] += 1
                raise TableRenderError("table_render_failed")
            return original_add_table(renderer_self, document, rows, cols, width, config, **kwargs)

        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            runtime.settings.default_render_layout_strategy = SINGLE_COLUMN_LAYOUT_STRATEGY
            execution = runtime.document_job_execution_service
            execution.fake_mineru_client.result_zip_bytes = _two_separate_tables_zip()
            execution.settings.word_preview_backend = "sandboxed"
            execution.rendering.results.word_preview_service.provider = RecordingPreviewProvider()
            execution.translation_batches.deps.document_ir_translation_service = DocumentIRTranslationService(
                _make_continuation_provider()
            )
            with TestClient(create_app(runtime)) as client:
                headers = fixtures.build_auth_header(client)
                source = fixtures.FastAPIJobsBackendTests._upload_source_pdf(
                    self, client, headers, pdf_content=make_pdf_source(media="0 0 612 792").content,
                )
                with patch.object(DocumentIRWordRenderer, "_add_configured_table", fail_first_two_tables):
                    created = client.post(
                        "/api/v1/document-jobs",
                        headers=headers,
                        json={
                            "source_file_id": source["id"],
                            "translation_mode": "en2zh",
                            "document_language": "en",
                        },
                    )
                self.assertEqual(created.status_code, 201, created.text)
                self.assertEqual(failure_count["count"], 2)
                job_id = created.json()["job_id"]

                # 确认形成两跳降级链：final(ir_v2) -> mid(ir_v1) -> root(ir_v0)。
                record = runtime.document_job_repository.get_document_job(job_id)
                final_file = runtime.document_file_repository.get_document_file(record.document_ir_file_id)
                mid_id = final_file.metadata.get("degraded_from_document_ir_file_id")
                self.assertIsInstance(mid_id, str)
                mid_file = runtime.document_file_repository.get_document_file(mid_id)
                root_id = mid_file.metadata.get("degraded_from_document_ir_file_id")
                self.assertIsInstance(root_id, str)
                root_file = runtime.document_file_repository.get_document_file(root_id)
                self.assertNotIn("degraded_from_document_ir_file_id", root_file.metadata)

                # 正例：两跳降级链下 /review/blocks 与两张降级表详情均返回 200，且可读取降级前译文。
                listed = client.get(f"/api/v1/document-jobs/{job_id}/review/blocks", headers=headers)
                self.assertEqual(listed.status_code, 200, listed.text)
                body = listed.json()
                self.assertEqual(body["content_snapshot"]["degraded_target_source_ir_file_id"], root_id)
                self.assertEqual(body["content_snapshot"]["translation"]["availability"], "available")
                table_blocks = [item for item in body["items"] if item["block_type"] == "table"]
                self.assertEqual(len(table_blocks), 2)
                self.assertTrue(all(item.get("render_degradation") == "editable_transcript" for item in table_blocks))
                snapshot_id = body["content_snapshot"]["snapshot_id"]
                for table_block in table_blocks:
                    detail = client.get(
                        f"/api/v1/document-jobs/{job_id}/review/blocks/{table_block['block_id']}",
                        headers=headers,
                        params={"snapshot_id": snapshot_id, "limit": 50},
                    )
                    self.assertEqual(detail.status_code, 200, detail.text)
                    target_texts = [
                        part["text"]
                        for part in detail.json()["items"]
                        if part["kind"] == "table_text" and part["side"] == "target"
                    ]
                    self.assertTrue(any(text.startswith("译文：") for text in target_texts))

                # 负例 1：降级链成环必须返回 409。
                original_root_meta = dict(root_file.metadata)
                try:
                    runtime.document_file_repository.update_document_file(
                        root_file.id,
                        metadata={**original_root_meta, "degraded_from_document_ir_file_id": final_file.id},
                    )
                    resp_cycle = client.get(f"/api/v1/document-jobs/{job_id}/review/blocks", headers=headers)
                    self.assertEqual(resp_cycle.status_code, 409, resp_cycle.text)
                finally:
                    runtime.document_file_repository.update_document_file(
                        root_file.id,
                        metadata=dict(original_root_meta),
                    )

                # 负例 2：父 IR 属于不同代次（retry_count 不匹配）必须返回 409。
                try:
                    runtime.document_file_repository.update_document_file(
                        root_file.id,
                        metadata={**original_root_meta, "retry_count": (original_root_meta.get("retry_count") or 0) + 1},
                    )
                    resp_gen = client.get(f"/api/v1/document-jobs/{job_id}/review/blocks", headers=headers)
                    self.assertEqual(resp_gen.status_code, 409, resp_gen.text)
                finally:
                    runtime.document_file_repository.update_document_file(
                        root_file.id,
                        metadata=dict(original_root_meta),
                    )

                # 负例 3：降级链指向跨任务文件必须返回 403。
                other_file = runtime.file_upload_service.register_generated_content(
                    tenant_id=record.tenant_id,
                    company_id=record.company_id,
                    job_id="other_job_id",
                    created_by=record.created_by,
                    file_type="document_ir",
                    filename="other.json",
                    mime_type="application/json",
                    content=runtime.file_upload_service.read_file_content(root_file),
                    metadata=dict(original_root_meta),
                )
                original_mid_meta = dict(mid_file.metadata)
                try:
                    runtime.document_file_repository.update_document_file(
                        mid_file.id,
                        metadata={**original_mid_meta, "degraded_from_document_ir_file_id": other_file.id},
                    )
                    resp_cross = client.get(f"/api/v1/document-jobs/{job_id}/review/blocks", headers=headers)
                    self.assertEqual(resp_cross.status_code, 403, resp_cross.text)
                finally:
                    runtime.document_file_repository.update_document_file(
                        mid_file.id,
                        metadata=dict(original_mid_meta),
                    )

                # 负例 4：最终 IR 篡改非降级正文块（即使同步伪造校验和与大小）仍必须被白名单核验拒绝返回 409。
                final_path = runtime.file_upload_service.resolve_file_object_path(final_file)
                original_final_bytes = final_path.read_bytes()
                original_checksum = final_file.checksum_sha256
                original_size = final_file.size_bytes
                tampered_ir = DocumentIR.model_validate_json(original_final_bytes)
                for block in tampered_ir.blocks:
                    if block.type == "paragraph" and block.text:
                        block.text = "篡改后的正文"
                        break
                tampered_bytes = tampered_ir.model_dump_json(indent=2).encode("utf-8")
                try:
                    final_path.write_bytes(tampered_bytes)
                    runtime.document_file_repository.update_document_file(
                        final_file.id,
                        checksum_sha256=f"sha256:{hashlib.sha256(tampered_bytes).hexdigest()}",
                        size_bytes=len(tampered_bytes),
                    )
                    resp_tamper = client.get(f"/api/v1/document-jobs/{job_id}/review/blocks", headers=headers)
                    self.assertEqual(resp_tamper.status_code, 409, resp_tamper.text)
                finally:
                    final_path.write_bytes(original_final_bytes)
                    runtime.document_file_repository.update_document_file(
                        final_file.id,
                        checksum_sha256=original_checksum,
                        size_bytes=original_size,
                    )

                # 负例 5：降级链指向不存在的父文件必须返回 409。
                try:
                    runtime.document_file_repository.update_document_file(
                        mid_file.id,
                        metadata={**original_mid_meta, "degraded_from_document_ir_file_id": "missing_parent_ir"},
                    )
                    resp_missing = client.get(f"/api/v1/document-jobs/{job_id}/review/blocks", headers=headers)
                    self.assertEqual(resp_missing.status_code, 409, resp_missing.text)
                finally:
                    runtime.document_file_repository.update_document_file(
                        mid_file.id,
                        metadata=dict(original_mid_meta),
                    )

                # 恢复后再次读取应回到 200。
                restored = client.get(f"/api/v1/document-jobs/{job_id}/review/blocks", headers=headers)
                self.assertEqual(restored.status_code, 200, restored.text)


if __name__ == "__main__":
    unittest.main()
