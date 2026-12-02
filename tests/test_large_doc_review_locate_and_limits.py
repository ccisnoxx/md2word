"""P1-06：大文档复核直达定位、ReviewManifest 强键缓存、超大表防 409 与翻译日志超限局部降级测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.domains.document_jobs import review_content
from app.domains.document_jobs.models import DocumentJobRecord, DocumentJobTranslationBatchRecord
from app.domains.document_jobs.views.quality_review import (
    DocumentQualityCellShapeResponse,
    DocumentQualityGridResponse,
    DocumentQualityNativeTableResponse,
    DocumentQualityRowShapeResponse,
    DocumentQualityTableFlagResponse,
    DocumentQualityTableItemResponse,
    DocumentQualityTableValueFindingResponse,
    DocumentQualityValueColumnResponse,
)
from app.domains.resources.models import utc_now
from app.main import create_app
from app.services.auth.models import AuthenticatedUser
from app.services.document_ir.models import DocumentIR, DocumentIRBlock, DocumentIRMetadata, DocumentIRPage
from tests.test_fastapi_jobs_backend import build_test_runtime


def _user(*, user_id: str = "operator", tenant_id: str = "tenant", company_id: str = "company") -> AuthenticatedUser:
    return AuthenticatedUser(
        id=user_id,
        username=user_id,
        role="operator",
        tenant_id=tenant_id,
        company_id=company_id,
    )


class LargeDocReviewLocateAndLimitsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="large_doc_review_")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.counter = 0

    def _build_large_direct_job(self, *, block_count: int = 160):
        self.counter += 1
        runtime = build_test_runtime(self.root / str(self.counter), jobs_artifact_storage_backend="local_object")
        source_pdf = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant", company_id="company", job_id="job_large", created_by="operator",
            file_type="source_pdf", filename="source.pdf", mime_type="application/pdf", content=b"%PDF-1.4\n",
        )
        pages = [DocumentIRPage(index=idx) for idx in range(16)]
        blocks = [
            DocumentIRBlock(
                id=f"blk_{idx:04d}",
                type="paragraph",
                order=idx,
                page_index=idx // 10,
                text=f"Paragraph content #{idx} token_{idx:04d} operating at 5 V.",
                metadata={"quality_flags": ["formula_text_fallback"]} if idx in {120, 145} else {},
            )
            for idx in range(block_count)
        ]
        ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_large", source_file_id=source_pdf.id, document_language="en"),
            pages=pages,
            blocks=blocks,
        )
        ir_file = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant", company_id="company", job_id="job_large", created_by="operator",
            file_type="document_ir", filename="document_ir_v2.json", mime_type="application/json",
            content=ir.model_dump_json().encode("utf-8"),
            metadata={"source_file_id": source_pdf.id, "retry_count": 0},
        )
        job = runtime.document_job_repository.create_document_job(DocumentJobRecord(
            id="job_large", tenant_id="tenant", company_id="company", created_by="operator",
            source_file_id=source_pdf.id, mode="direct_pdf_to_word", document_language="en",
            status="succeeded", stage="completed", document_ir_file_id=ir_file.id,
            template_version_id=runtime.template_read_service.resolve_template_version(None).template_version_id,
        ))
        return runtime, job, ir_file

    def test_locate_block_by_id_page_and_query_and_continue_pagination(self) -> None:
        runtime, job, _ir_file = self._build_large_direct_job(block_count=160)
        user = _user()

        first_page = review_content.list_blocks(runtime.document_job_use_cases.quality_review, job.id, user=user, limit=50)
        self.assertEqual(first_page.total, 160)
        self.assertEqual(len(first_page.items), 50)
        # 首屏即可拿到全文档 0..15 全部源页索引与全文档问题统计。
        self.assertEqual(first_page.available_source_pages, list(range(16)))
        self.assertEqual(first_page.problem_counts, {"flagged": 2, "blocker": 0, "warning": 2, "info": 0})
        self.assertIsNotNone(first_page.review_manifest_sha256)

        # 直接定位第 120 块（落在第 3 页窗口 [100..149]），一步返回目标窗口与前后块指针。
        located = review_content.locate_block(
            runtime.document_job_use_cases.quality_review, job.id, user=user, block_id="blk_0120", limit=50,
        )
        self.assertEqual(located.block.block_id, "blk_0120")
        self.assertEqual(located.index_in_filtered, 120)
        self.assertEqual(located.window_start, 100)
        self.assertEqual(located.prev_block_id, "blk_0119")
        self.assertEqual(located.next_block_id, "blk_0121")
        self.assertEqual(len(located.window_items), 50)
        self.assertEqual(located.window_items[20].block_id, "blk_0120")
        self.assertIsNotNone(located.page_cursor)
        self.assertIsNotNone(located.next_cursor)

        # 使用 locate 返回的 next_cursor 直接续拉最后一页 [150..159]，验证游标 filter_sha256 100% 兼容。
        tail = review_content.list_blocks(
            runtime.document_job_use_cases.quality_review, job.id, user=user, limit=50, cursor=located.next_cursor,
        )
        self.assertEqual([item.block_id for item in tail.items], [f"blk_{idx:04d}" for idx in range(150, 160)])
        self.assertIsNone(tail.next_cursor)

        # 按源页定位（第 14 页 → blk_0140）与按关键字筛选（q=token_0145）。
        by_page = review_content.locate_block(
            runtime.document_job_use_cases.quality_review, job.id, user=user, source_page_index=14, limit=50,
        )
        self.assertEqual(by_page.block.block_id, "blk_0140")
        filtered = review_content.list_blocks(
            runtime.document_job_use_cases.quality_review, job.id, user=user, q="token_0145",
        )
        self.assertEqual([item.block_id for item in filtered.items], ["blk_0145"])

        # 验证 HTTP 路由顺序：/review/blocks/locate 不被 /{block_id} 抢占。
        app = create_app(runtime=runtime)
        from app.api.dependencies import require_current_user
        app.dependency_overrides[require_current_user] = lambda: user
        client = TestClient(app)
        resp = client.get(f"/api/v1/document-jobs/{job.id}/review/blocks/locate", params={"block_id": "blk_0120", "limit": 50})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["block"]["block_id"], "blk_0120")

    def test_review_manifest_cache_reuses_reads_and_invalidates_on_file_or_auth_change(self) -> None:
        runtime, job, ir_file = self._build_large_direct_job(block_count=80)
        user = _user()
        service = runtime.document_job_use_cases.quality_review

        # 第一次请求构建并写入缓存；第二次连续翻页必须命中缓存、不再重复解析 IR 字节。
        with patch.object(review_content, "read_artifact", wraps=review_content.read_artifact) as spy_read:
            first = review_content.list_blocks(service, job.id, user=user, limit=25)
            first_reads = spy_read.call_count
            self.assertGreaterEqual(first_reads, 1)
            second = review_content.list_blocks(service, job.id, user=user, limit=25, cursor=first.next_cursor)
            self.assertEqual(len(second.items), 25)
            self.assertEqual(spy_read.call_count, first_reads)

        # 跨租户访问绝不绕过权限门禁。
        other_user = _user(user_id="attacker", tenant_id="other_tenant", company_id="other_company")
        with self.assertRaises(Exception) as caught:
            review_content.list_blocks(service, job.id, user=other_user, limit=25)
        self.assertEqual(getattr(caught.exception, "code", None), "forbidden")

        # 文件过期后缓存立即失效，拒绝返回陈旧缓存。
        runtime.document_file_repository.update_document_file(
            ir_file.id, expires_at=utc_now() - timedelta(minutes=1),
        )
        with self.assertRaises(Exception) as expired_caught:
            review_content.list_blocks(service, job.id, user=user, limit=25)
        self.assertEqual(getattr(expired_caught.exception, "reason_code", None), "review_content_unavailable")

    def test_oversized_table_part_is_compacted_and_never_raises_409_limit_exceeded(self) -> None:
        # 构造序列化体积 > 1.2 MiB 的巨型表格（大量输出行与 200 条值列发现），验证瘦身后 <= 256 KiB 且保留关键摘要。
        huge_rows = [
            DocumentQualityRowShapeResponse(
                header=(row_idx == 0),
                cant_split=True,
                cells=[DocumentQualityCellShapeResponse(grid_span=1, vertical_merge=None) for _ in range(18)],
            )
            for row_idx in range(1600)
        ]
        huge_findings = [
            DocumentQualityTableValueFindingResponse(
                finding_id=f"find_{idx:04d}",
                code="table_semantics:value_column_span_ambiguous",
                fragment_id="frag_001",
                cell_id=f"cell_{idx:04d}",
                source_page_index=0,
                source_row_index=idx,
                column=1,
                end_column=3,
                columns=[
                    DocumentQualityValueColumnResponse(column=1, label="MIN", group_start_column=1),
                    DocumentQualityValueColumnResponse(column=2, label="TYP", group_start_column=1),
                ],
                value="5.0",
                unit="V",
            )
            for idx in range(200)
        ]
        huge_table = DocumentQualityTableItemResponse(
            table_id="tbl_giant",
            logical_group_id="grp_giant",
            member_block_ids=["blk_0000"],
            anchor_block_id="blk_0000",
            source_spans=[],
            source_grid=DocumentQualityGridResponse(rows=1600, columns=18, header_rows=[0], rowspan_count=0, colspan_count=0),
            references=[],
            outputs=[
                DocumentQualityNativeTableResponse(
                    output_table_key="out_0",
                    anchor_block_id="blk_0000",
                    table_index=0,
                    grid_columns=18,
                    rows=huge_rows,
                    fragments=[],
                )
            ],
            placeholders=[],
            render_state="native",
            flags=[
                DocumentQualityTableFlagResponse(
                    producer="table_validator",
                    code="table_semantics:value_column_span_ambiguous",
                    severity="warning",
                    fragment_id="frag_001",
                )
            ],
            unknown_flag_count=0,
            status="warning",
            value_column_findings=huge_findings,
        )
        raw_bytes = len(huge_table.model_dump_json().encode("utf-8"))
        self.assertGreater(raw_bytes, review_content.MAX_RESPONSE_BYTES)

        compacted = review_content._compact_table_part(huge_table)
        compacted_bytes = len(compacted.model_dump_json().encode("utf-8"))
        self.assertLessEqual(compacted_bytes, review_content.MAX_TABLE_PART_BYTES)
        self.assertTrue(compacted.detail_truncated)
        self.assertEqual(compacted.omitted_output_row_count, 1600)
        self.assertEqual(compacted.outputs[0].rows, [])
        self.assertEqual(compacted.source_grid.rows, 1600)

        # 验证经 _page 打包到 block detail 时不再抛 _ContentLimit（即 HTTP 200 而非 409）。
        part = review_content.Part(kind="table", side="shared", field="table", table=compacted)
        items, next_index = review_content._page(iter([part]), 0, 20)
        self.assertEqual(len(items), 1)
        self.assertIsNone(next_index)

    def test_translation_log_budget_exceeded_degrades_only_translation_component(self) -> None:
        self.counter += 1
        runtime = build_test_runtime(self.root / str(self.counter), jobs_artifact_storage_backend="local_object")
        source_pdf = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant", company_id="company", job_id="job_tlog", created_by="operator",
            file_type="source_pdf", filename="source.pdf", mime_type="application/pdf", content=b"%PDF-1.4\n",
        )
        src_ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(
                job_id="job_tlog", source_file_id=source_pdf.id, document_language="en",
                translation_item_scope="annotations-v1",
            ),
            pages=[DocumentIRPage(index=0)],
            blocks=[DocumentIRBlock(id="blk_0001", type="paragraph", order=0, page_index=0, text="Hello 5 V")],
        )
        tgt_ir = src_ir.model_copy(deep=True)
        tgt_ir.blocks[0].text = "你好 5 V"
        tgt_ir.metadata.translation_items_applied = True
        tgt_ir.metadata.document_language = "zh"

        src_ir_file = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant", company_id="company", job_id="job_tlog", created_by="operator",
            file_type="document_ir", filename="source_ir.json", mime_type="application/json",
            content=src_ir.model_dump_json().encode("utf-8"),
            metadata={"source_file_id": source_pdf.id, "retry_count": 0, "translation": {"role": "source", "applied": False}},
        )
        log_file = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant", company_id="company", job_id="job_tlog", created_by="operator",
            file_type="ai_call_log", filename="call.json", mime_type="application/json",
            content=json.dumps({"schema_version": "ai-call-log/v1", "padding": "x" * 2048}).encode("utf-8"),
            metadata={"batch_id": "batch_1", "attempt": 1, "retry_count": 0, "status": "succeeded"},
        )
        tgt_ir_file = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant", company_id="company", job_id="job_tlog", created_by="operator",
            file_type="document_ir", filename="final_ir.json", mime_type="application/json",
            content=tgt_ir.model_dump_json().encode("utf-8"),
            metadata={
                "source_file_id": source_pdf.id,
                "retry_count": 0,
                "translation": {
                    "role": "translated",
                    "applied": True,
                    "source_document_ir_file_id": src_ir_file.id,
                    "batch_ids": ["batch_1"],
                    "ai_call_log_file_ids": [log_file.id],
                },
            },
        )
        job = runtime.document_job_repository.create_document_job(DocumentJobRecord(
            id="job_tlog", tenant_id="tenant", company_id="company", created_by="operator",
            source_file_id=source_pdf.id, mode="en2zh_pdf_to_word", document_language="en",
            status="succeeded", stage="completed",
            source_document_ir_file_id=src_ir_file.id, document_ir_file_id=tgt_ir_file.id,
            template_version_id=runtime.template_read_service.resolve_template_version(None).template_version_id,
        ))
        runtime.document_job_translation_batch_repository.create_translation_batch(DocumentJobTranslationBatchRecord(
            id="batch_1", job_id=job.id, job_retry_count=0, generation=0, root_batch_id="batch_1",
            status="succeeded", item_ids=["blk_0001.text"], item_count=1, char_count=9,
            attempt_count=1, source_document_ir_file_id=src_ir_file.id, language_pair="en2zh",
            ai_call_log_file_ids=[log_file.id],
        ))

        with patch.object(review_content, "MAX_LOG_TOTAL_BYTES", 512):
            resp = review_content.list_blocks(runtime.document_job_use_cases.quality_review, job.id, user=_user())
        # 仅 translation 局部降级；整篇源/译文与块列表依然可用！
        self.assertEqual(resp.availability, "available")
        self.assertEqual(len(resp.items), 1)
        self.assertEqual(resp.content_snapshot.source_content.availability, "available")
        self.assertEqual(resp.content_snapshot.target_content.availability, "available")
        self.assertEqual(resp.content_snapshot.translation.availability, "unavailable")
        self.assertEqual(resp.content_snapshot.translation.reason_code, "review_content_limit_exceeded")


if __name__ == "__main__":
    unittest.main()
