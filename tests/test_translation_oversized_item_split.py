"""P1-05：超长单条翻译单元内部安全拆分、截断自适应重试与分片审计聚合测试。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

from app.domains.document_jobs import review_content
from app.domains.document_jobs.models import DocumentJobRecord
from app.domains.translation.document_ir_translator import (
    DocumentIRTranslationError,
    DocumentIRTranslationService,
)
from app.domains.translation.integrity import TranslationIntegrityError
from app.domains.translation.item_splitter import (
    OVERSIZED_ITEM_PRESERVED_SOURCE_FLAG,
    plan_item_split,
    reassemble_item_chunks,
)
from app.domains.translation.models import (
    TermVersionSnapshot,
    TranslationProviderResult,
    TranslationTermEntry,
    TranslationTextItem,
)
from app.domains.translation.protected_tokens import encode
from app.domains.translation.provider import TranslationProviderResponseError
from app.services.auth.models import AuthenticatedUser
from app.services.document_ir.models import DocumentIR, DocumentIRBlock, DocumentIRMetadata
from tests.test_fastapi_jobs_backend import build_test_runtime


class PrefixProvider:
    """仅给自然语言加安全前缀并保留所有受保护占位符；可选在首次调用注入截断故障。"""

    def __init__(self, *, fail_first_with_truncation: bool = False) -> None:
        self.requests = []
        self.fail_first_with_truncation = fail_first_with_truncation
        self._failed_once = False

    def translate(self, request):
        self.requests.append(request)
        if self.fail_first_with_truncation and not self._failed_once:
            self._failed_once = True
            raise TranslationProviderResponseError(
                "响应在输出末尾被截断。",
                finish_reason="length",
                usage={"prompt_tokens": 100, "completion_tokens": 50},
                response_id="resp_truncated",
                content='{"items": [{"id": "block_0001.text", "text": "译',
                suspected_truncation=True,
            )
        return TranslationProviderResult(
            items=tuple(TranslationTextItem(id=item.id, text=f"译：{item.text}") for item in request.items),
            finish_reason="stop",
            usage={"prompt_tokens": 20, "completion_tokens": 25},
        )


def _operator() -> AuthenticatedUser:
    return AuthenticatedUser(
        id="operator",
        username="operator",
        role="operator",
        tenant_id="tenant",
        company_id="company",
    )


class OversizedItemSplitterTests(unittest.TestCase):
    def test_splitter_never_splits_formulas_or_protected_tokens_and_reassembles_losslessly(self) -> None:
        text = (
            "The device OPA228 operates at 25°C with supply $V_{OUT} = 5.0\\text{ V}$ "
            "and register 0x3F[7:0].\n"
            "Second sentence describes low noise performance at 10 kHz and 3.3 V typical, "
            "keeping stable gain across all temperatures.\n"
            "Third paragraph explains continuous output calibration and thermal protection."
        )
        item = TranslationTextItem(id="b1.text", text=text)
        plan = plan_item_split(item, max_encoded_chars=110, max_chunks=16, oversized_policy="split_or_preserve")
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan.mode, "chunked")
        self.assertGreaterEqual(len(plan.chunks), 3)
        for chunk in plan.chunks:
            encoded_len = len(encode((TranslationTextItem(id=chunk.chunk_id, text=chunk.text),)).items[0].text)
            self.assertLessEqual(encoded_len, 110)
            self.assertTrue(chunk.text.strip())
            # 保护跨度必须完整落于单一片中，绝不被劈裂。
            if "$" in chunk.text:
                self.assertIn("$V_{OUT} = 5.0\\text{ V}$", chunk.text)
            if "0x3F" in chunk.text:
                self.assertIn("0x3F[7:0]", chunk.text)
        reassembled = reassemble_item_chunks(plan, {chunk.chunk_id: chunk.text for chunk in plan.chunks})
        self.assertEqual(reassembled, text)

    def test_unsplitable_oversized_formula_respects_policy(self) -> None:
        huge_formula = "$" + " + ".join(f"x_{i}" for i in range(40)) + "$"
        item = TranslationTextItem(id="b1.text", text=huge_formula)
        # 预算小于单个占位符编码长度（len("{{MD2W_PT_v1_0_1}}") == 18），物理上不可安全拆分。
        preserved = plan_item_split(item, max_encoded_chars=10, oversized_policy="split_or_preserve")
        self.assertIsNotNone(preserved)
        assert preserved is not None
        self.assertEqual(preserved.mode, "preserved_source")

        strict_plan = plan_item_split(item, max_encoded_chars=10, oversized_policy="strict")
        self.assertIsNone(strict_plan)

    def test_sync_translate_splits_oversized_paragraph_and_table_cell_preserving_ids_and_terms(self) -> None:
        long_para = (
            "The operational amplifier OPA228 delivers high precision at 5 V. "
            "Its thermal shutdown circuit activates smoothly during overload conditions. "
            "Engineers can configure bias currents accurately for industrial measurement."
        )
        long_cell = (
            "Output voltage remains stable across 25°C to 85°C under nominal load. "
            "Use low impedance decoupling capacitors near VDD pins for best accuracy."
        )
        doc = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_sync", source_file_id="src_1", document_language="en"),
            blocks=[
                DocumentIRBlock(id="b1", type="paragraph", order=0, page_index=0, text=long_para),
                DocumentIRBlock(
                    id="b2",
                    type="table",
                    order=1,
                    page_index=0,
                    html=f"<table><tr><th>Parameter</th><th>Description</th></tr><tr><td>Offset</td><td>{long_cell}</td></tr></table>",
                ),
                DocumentIRBlock(id="b3", type="paragraph", order=2, page_index=0, text="Short summary."),
            ],
        )
        provider = PrefixProvider()
        service = DocumentIRTranslationService(provider, max_chars_per_request=90)
        term_version = TermVersionSnapshot(
            term_version_id="en2zh@v1",
            language_pair="en2zh",
            version="v1",
            snapshot_hash="sha256:" + "a" * 64,
            entries=(
                TranslationTermEntry(
                    language_pair="en2zh",
                    source_term="operational amplifier",
                    target_term="运算放大器",
                    version="v1",
                ),
            ),
        )
        targets_small, items_small, batches = service.build_translation_plan(
            doc, max_pages_per_batch=5, max_chars_per_batch=90, batch_id_prefix="b",
        )
        targets_large, items_large = service.extract_translation_items(doc)
        # 逻辑 item_id 绝不随预算变化。
        self.assertEqual([t.item_id for t in targets_small], [t.item_id for t in targets_large])
        self.assertEqual([i.id for i in items_small], [i.id for i in items_large])
        # 超长段落与超长单元格各独占一个单 item 批。
        oversized_batches = [b for b in batches if b.item_ids in {("b1.text",), ("b2.html.0003",)}]
        self.assertEqual(len(oversized_batches), 2)

        translated = service.translate(doc, term_version=term_version)
        self.assertIn("OPA228", translated.blocks[0].text or "")
        self.assertIn("5 V", translated.blocks[0].text or "")
        self.assertIn("译：", translated.blocks[0].text or "")
        # 验证 HTML 骨架未破坏且技术单位完整还原。
        translated_soup = BeautifulSoup(translated.blocks[1].html or "", "html.parser")
        self.assertEqual(len(translated_soup.find_all("td")), 2)
        cell_text = translated_soup.find_all("td")[1].get_text()
        self.assertIn("25°C", cell_text)
        self.assertIn("85°C", cell_text)
        self.assertIn("VDD", cell_text)
        self.assertIn("译：", cell_text)
        # 命中术语 trace 保留原逻辑 segment_id。
        matched_requests = [req for req in provider.requests if req.term_traces]
        self.assertTrue(matched_requests)
        self.assertEqual(matched_requests[0].term_traces[0].segment_id, "b1.text")

    def test_sync_translate_preserved_source_vs_strict_mode(self) -> None:
        doc = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_pol", source_file_id="src_1", document_language="en"),
            blocks=[DocumentIRBlock(id="b1", type="paragraph", order=0, page_index=0, text="Supply $V_{OUT}=5\\text{ V}$")],
        )
        preserve_service = DocumentIRTranslationService(
            PrefixProvider(), max_chars_per_request=10, oversized_item_policy="split_or_preserve",
        )
        translated = preserve_service.translate(doc, term_version=None)
        self.assertEqual(translated.blocks[0].text, "Supply $V_{OUT}=5\\text{ V}$")
        self.assertIn(OVERSIZED_ITEM_PRESERVED_SOURCE_FLAG, translated.quality_flags)

        strict_service = DocumentIRTranslationService(
            PrefixProvider(), max_chars_per_request=10, oversized_item_policy="strict",
        )
        with self.assertRaises(DocumentIRTranslationError) as caught:
            strict_service.translate(doc, term_version=None)
        self.assertEqual(caught.exception.code, "translation_request_budget_exceeded")


class WorkerOversizedSplitAndReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="oversized_worker_")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.counter = 0

    def _run_worker_case(
        self,
        *,
        source_blocks: list[dict],
        max_chars: int,
        provider: PrefixProvider,
        oversized_item_policy: str = "split_or_preserve",
        debug_full_text: bool = True,
    ):
        self.counter += 1
        runtime = build_test_runtime(
            self.root / str(self.counter),
            jobs_artifact_storage_backend="local_object",
        )
        runtime.settings.translation_max_chars = max_chars
        runtime.settings.translation_oversized_item_policy = oversized_item_policy
        runtime.settings.translation_provider_batch_max_attempts = 3
        execution = runtime.document_job_execution_service
        service = DocumentIRTranslationService(
            provider,
            max_chars_per_request=max_chars,
            oversized_item_policy=oversized_item_policy,
        )
        execution.translation_batches.deps.document_ir_translation_service = service
        source_pdf = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant", company_id="company", job_id="job", created_by="operator",
            file_type="source_pdf", filename="source.pdf", mime_type="application/pdf", content=b"source-pdf",
        )
        job = runtime.document_job_repository.create_document_job(DocumentJobRecord(
            id="job", tenant_id="tenant", company_id="company", created_by="operator",
            source_file_id=source_pdf.id, mode="en2zh_pdf_to_word", document_language="en",
            status="running", stage="ir_converting", debug_full_text_enabled=debug_full_text,
            template_version_id=execution.rendering.template_read_service.resolve_template_version(None).template_version_id,
        ))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("content_list_v2.json", json.dumps(source_blocks))
        raw = runtime.file_upload_service.register_generated_content(
            tenant_id=job.tenant_id, company_id=job.company_id, job_id=job.id, created_by=job.created_by,
            file_type="mineru_raw_result", filename="mineru.zip", mime_type="application/zip", content=buffer.getvalue(),
        )
        zip_path = self.root / f"source-{self.counter}.zip"
        zip_path.write_bytes(buffer.getvalue())
        document = execution.document_ir_service.convert_zip(
            zip_path, job_id=job.id, source_file_id=job.source_file_id, document_language="en",
            translation_item_scope="annotations-v1",
        ).document
        with patch.object(execution.rendering, "render_and_save_word", side_effect=lambda j, **kw: runtime.document_job_repository.update_document_job(j.id, status="succeeded", stage="completed")):
            job = execution._register_source_ir_and_enqueue_translation(
                job, raw_file=raw, document_ir=document, image_file_ids=[], image_archive_file=None, trace_id=None,
            )
            # 依次执行全部可运行批次直至收敛（支持截断重试）。
            for _ in range(10):
                batches = runtime.document_job_translation_batch_repository.list_translation_batches(job.id)
                pending = [b for b in batches if b.status in {"pending", "queued"} or (b.status == "failed" and b.retryable)]
                if not pending:
                    break
                for batch in pending:
                    if batch.status == "failed" and batch.retryable:
                        execution.translation_batches.generation.enqueue_runnable(
                            runtime.document_job_repository.get_document_job(job.id),
                            generation=batch.generation,
                            trace_id=None,
                        )
                    execution.translation_batches.execute_translation_batch(batch.id)
        final_job = runtime.document_job_repository.get_document_job(job.id)
        return runtime, final_job

    def test_worker_chunked_execution_closes_review_blocks_and_translation_qa_loop(self) -> None:
        long_text = (
            "The high-speed amplifier OPA228 operates reliably at 5 V and 25°C. "
            "It provides ultra-low distortion over the full industrial range. "
            "Keep feedback traces short near GND to maintain phase margin."
        )
        provider = PrefixProvider()
        runtime, job = self._run_worker_case(
            source_blocks=[{"type": "text", "text": long_text, "page_idx": 0}],
            max_chars=95,
            provider=provider,
        )
        self.assertEqual(job.status, "succeeded")
        self.assertGreaterEqual(len(provider.requests), 3)
        # 复核块列表必须完整校验分片日志并标为 translation=available。
        blocks_resp = review_content.list_blocks(runtime.document_job_use_cases.quality_review, job.id, user=_operator())
        self.assertEqual(blocks_resp.content_snapshot.translation.availability, "available")
        detail = review_content.get_block(
            runtime.document_job_use_cases.quality_review,
            job.id,
            blocks_resp.items[0].block_id,
            user=_operator(),
            snapshot_id=blocks_resp.content_snapshot.snapshot_id,
        )
        batch_parts = [part.batch for part in detail.items if part.kind == "batch" and part.batch is not None]
        self.assertEqual(len(batch_parts), 1)
        self.assertEqual(batch_parts[0].integrity_status, "passed")
        # 翻译 QA 调试归档必须按 chunk_index 无损拼接原文和译文。
        qa = runtime.document_job_use_cases.translation_qa.get_translation_qa(job.id, user=_operator(), limit=20)
        self.assertTrue(qa.summary.source_comparison_available)
        self.assertEqual(len(qa.segments), 1)
        self.assertIn("OPA228", qa.segments[0].final_text)
        self.assertIn("GND", qa.segments[0].final_text)
        self.assertGreater(len(qa.segments[0].source_text or ""), 120)
        self.assertGreater(len(qa.segments[0].ai_translation_text or ""), 120)

    def test_single_item_truncation_retries_with_adaptive_chunk_splitting(self) -> None:
        text = (
            "First sentence explains input bias current at 25°C. "
            "Second sentence describes output swing at 10 V supply. "
            "Third sentence details package thermal resistance."
        )
        provider = PrefixProvider(fail_first_with_truncation=True)
        runtime, job = self._run_worker_case(
            source_blocks=[{"type": "text", "text": text, "page_idx": 0}],
            max_chars=500,
            provider=provider,
        )
        self.assertEqual(job.status, "succeeded")
        # 第 1 次整条调用被截断，第 2 次 attempt 自动缩片拆为 >=2 片并全部成功。
        self.assertGreaterEqual(len(provider.requests), 3)
        self.assertEqual(provider.requests[0].items[0].id.endswith("#c0000"), False)
        self.assertTrue(provider.requests[1].items[0].id.endswith("#c0000"))
        blocks_resp = review_content.list_blocks(runtime.document_job_use_cases.quality_review, job.id, user=_operator())
        self.assertEqual(blocks_resp.content_snapshot.translation.availability, "available")

    def test_worker_unsplitable_item_preserves_source_and_records_quality_flag(self) -> None:
        provider = PrefixProvider()
        runtime, job = self._run_worker_case(
            source_blocks=[{"type": "text", "text": "Supply 5 V", "page_idx": 0}],
            max_chars=10,
            provider=provider,
            oversized_item_policy="split_or_preserve",
        )
        self.assertEqual(job.status, "succeeded")
        self.assertEqual(provider.requests, [])
        ir_file = runtime.document_file_repository.get_document_file(job.document_ir_file_id)
        translated_ir = json.loads(runtime.file_upload_service.read_file_content(ir_file))
        self.assertIn(OVERSIZED_ITEM_PRESERVED_SOURCE_FLAG, translated_ir["quality_flags"])
        self.assertEqual(translated_ir["blocks"][0]["text"], "Supply 5 V")
        blocks_resp = review_content.list_blocks(runtime.document_job_use_cases.quality_review, job.id, user=_operator())
        self.assertEqual(blocks_resp.content_snapshot.translation.availability, "available")


if __name__ == "__main__":
    unittest.main()
