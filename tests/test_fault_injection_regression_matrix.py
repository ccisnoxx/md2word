"""第五批 Phase C 固定故障注入组合回归矩阵：覆盖审计第 8 节全部 11 类跨层故障场景。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

from fastapi.testclient import TestClient

from app.clients.mineru_client import MinerUError
from app.domains.document_jobs import review_content
from app.domains.document_jobs.models import DocumentJobRecord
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
from app.domains.files.orphan_reconciliation import ORPHAN_RECONCILE_CONFIRMATION_PHRASE
from app.domains.files.service import FileUploadService
from app.domains.translation.document_ir_translator import (
    DocumentIRTranslationError,
    DocumentIRTranslationService,
)
from app.domains.translation.models import TranslationProviderResult, TranslationTextItem
from app.domains.translation.provider import TranslationProviderCallError
from app.domains.translation.table_context import REASON_DOM_MAPPING_MISMATCH
from app.main import create_app
from app.services.auth.models import AuthenticatedUser
from app.services.document_ir.models import (
    DocumentIR,
    DocumentIRBlock,
    DocumentIRMetadata,
    DocumentIRPage,
)
from app.services.renderer.layout_plan import STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY
from scripts.dev.docx_physical_audit import inspect_docx_physical_integrity
from scripts.dev.formal_mineru_conversion import DeterministicOfflineTranslationProvider
from tests import test_fastapi_jobs_backend as fixtures
from tests.document_job_list_query_v2_publication_fixtures import (
    RecordingPreviewProvider,
    V2PublicationFixture,
)
from tests.test_document_job_deletion_state_machine import _seed_job_artifact, _upload_pdf
from tests.test_pdf_crop import _source as make_pdf_source
from tests.test_s3_physical_deletion import _FakeS3Client


def _operator_user() -> AuthenticatedUser:
    return AuthenticatedUser(
        id="operator",
        username="operator",
        role="operator",
        tenant_id="tenant",
        company_id="company",
    )


def _bad_tables_and_missing_images_zip(bad_tables: int, missing_images: int) -> bytes:
    """构造含 N 个独立非法控制字符坏表与 M 个缺失图片源资产的 MinerU v2 包。"""
    blocks: list[dict] = [
        {
            "type": "title",
            "bbox": [40, 30, 420, 60],
            "content": {"title_content": [{"type": "text", "content": "1. Multi-Fault Draft Test"}], "level": 1},
        },
        {
            "type": "table",
            "bbox": [40, 80, 500, 170],
            "content": {
                "table_caption": [{"type": "text", "content": "Table 0 Healthy"}],
                "html": "<table><tr><th>Param</th><th>Value</th></tr><tr><td>VCC</td><td>3.3 V</td></tr></table>",
            },
        },
    ]
    for idx in range(1, bad_tables + 1):
        blocks.append({
            "type": "table",
            "bbox": [40, 180 + (idx % 4) * 120, 500, 280 + (idx % 4) * 120],
            "content": {
                "table_caption": [{"type": "text", "content": f"Table {idx} Bad Control Char"}],
                "html": (
                    "<table><tr><th>Item</th><th>Spec</th></tr>"
                    f"<tr><td>BadRow{idx}</td><td>Bad\x0bValue{idx}</td></tr></table>"
                ),
            },
        })
    for idx in range(1, missing_images + 1):
        blocks.append({
            "type": "image",
            "bbox": [40, 200 + (idx % 4) * 100, 300, 290 + (idx % 4) * 100],
            "content": {
                "image_source": {"path": f"images/missing_fig_{idx}.png"},
                "image_caption": [{"type": "text", "content": f"Figure {idx} Missing"}],
            },
        })
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("sample_content_list_v2.json", json.dumps([blocks]))
    return buf.getvalue()


def _simple_v2_zip() -> bytes:
    pages = [[
        {
            "type": "title",
            "bbox": [40, 40, 420, 66],
            "content": {"title_content": [{"type": "text", "content": "1. Simple Case"}], "level": 1},
        },
        {
            "type": "paragraph",
            "bbox": [40, 90, 500, 120],
            "content": {"paragraph_content": [{"type": "text", "content": "Simple body text 3.3 V."}]},
        },
    ]]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("sample_content_list_v2.json", json.dumps(pages))
    return buf.getvalue()


class FaultInjectionRegressionMatrixTests(V2PublicationFixture, unittest.TestCase):
    """覆盖审计第 8 节 11 类故障注入与端到端边界组合。"""

    def test_ten_bad_tables_and_ten_missing_images_converge_to_downloadable_draft(self) -> None:
        """故障注入 #1/#2：10 个独立坏表 + 10 个缺图在严格单栏下经预检一次性收敛为可下载草稿，突破旧 5 轮上限。"""
        zip_bytes = _bad_tables_and_missing_images_zip(bad_tables=10, missing_images=10)
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            runtime.settings.default_render_layout_strategy = STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY
            runtime.settings.render_degradation_max_attempts = 5
            execution = runtime.document_job_execution_service
            execution.fake_mineru_client.result_zip_bytes = zip_bytes
            execution.settings.word_preview_backend = "sandboxed"
            execution.rendering.results.word_preview_service.provider = RecordingPreviewProvider()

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
                detail = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                self.assertEqual(detail["status"], "succeeded")
                self.assertTrue(detail["available_actions"]["download"]["enabled"])

                # 拉取实际生成的 DOCX 与 IR，验证 9 项 DOCX 实物检查全部通过
                job_record = runtime.document_job_repository.get_document_job(job_id)
                assert job_record is not None and job_record.result_file_id and job_record.document_ir_file_id
                docx_file = runtime.document_file_repository.get_document_file(job_record.result_file_id)
                ir_file = runtime.document_file_repository.get_document_file(job_record.document_ir_file_id)
                assert docx_file is not None and ir_file is not None
                docx_bytes = runtime.file_upload_service.resolve_file_object_path(docx_file).read_bytes()
                ir = DocumentIR.model_validate_json(
                    runtime.file_upload_service.resolve_file_object_path(ir_file).read_text(encoding="utf-8")
                )
                audit = inspect_docx_physical_integrity(
                    docx_bytes,
                    layout_strategy=STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
                    renderer_metadata=docx_file.metadata.get("renderer_evidence") or docx_file.metadata,
                    document_ir=ir,
                )
                self.assertTrue(audit["physical_ok"], audit["physical_failures"])
                self.assertEqual(audit["two_col_sections"], 0)
                self.assertEqual(audit["column_breaks"], 0)

    def test_internal_attribute_error_in_renderer_fails_closed(self) -> None:
        """故障注入 #3：表格写期抛出内部 AttributeError 必须失败关闭，绝不可降级成可下载草稿。"""
        zip_bytes = _simple_v2_zip()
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

            with (
                patch(
                    "app.services.renderer.word_renderer.DocumentIRWordRenderer.render_to_result",
                    side_effect=AttributeError("simulated internal programmer defect"),
                ),
                TestClient(create_app(runtime)) as client,
            ):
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
                detail = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                self.assertEqual(detail["status"], "failed")
                self.assertFalse(detail["available_actions"]["download"]["enabled"])

    def test_two_auto_retries_exhausted_still_allows_manual_new_generation(self) -> None:
        """故障注入 #11：耗尽 2 次失败重试后仍允许发起人工新代，且人工新代成功产出。"""
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                jobs_repository_backend="database",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
                p0_document_job_max_retries=2,
            )
            runtime.settings.document_job_max_manual_generations = 2
            runtime.settings.document_job_max_total_generations = 10
            execution = runtime.document_job_execution_service
            execution.fake_mineru_client.result_zip_bytes = _simple_v2_zip()
            execution.settings.word_preview_backend = "sandboxed"
            execution.rendering.results.word_preview_service.provider = RecordingPreviewProvider()

            mineru_plan = {"fail_remaining": 2}
            original_download = execution.fake_mineru_client.download_result_zip

            def flaky_download(url: str, target_path: Path, **_kwargs):
                if mineru_plan["fail_remaining"] > 0:
                    mineru_plan["fail_remaining"] -= 1
                    raise MinerUError("simulated transient network failure")
                return original_download(url, target_path)

            with (
                patch.object(execution.fake_mineru_client, "download_result_zip", side_effect=flaky_download),
                TestClient(create_app(runtime)) as client,
            ):
                headers = fixtures.build_auth_header(client, username="admin", password="admin-pass")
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
                self.install_publication_resources(
                    runtime, execution, runtime.document_job_repository.get_document_job(job_id)
                )
                # 重试 #1（失败）与重试 #2（成功，耗尽当前代 2 次重试配额）
                self.assertEqual(client.post(f"/api/v1/document-jobs/{job_id}/retry", headers=headers, json={"reason": "net1"}).status_code, 200)
                self.assertEqual(client.post(f"/api/v1/document-jobs/{job_id}/retry", headers=headers, json={"reason": "net2"}).status_code, 200)
                job_after_retries = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                self.assertEqual(job_after_retries["status"], "succeeded", job_after_retries.get("error_message"))
                self.assertEqual(job_after_retries["failure_retry_count"], 2)
                self.assertEqual(job_after_retries["manual_generation_count"], 0)
                self.assertTrue(job_after_retries["available_actions"]["new_generation"]["enabled"])

                # 发起人工新代应不受历史 2 次失败重试阻塞
                review_cur = client.get(f"/api/v1/document-jobs/{job_id}/review", headers=headers).json()
                expected_source = {
                    k: review_cur["source"][k]
                    for k in ("generation", "result_file_id", "result_sha256", "file_review_source_revision", "receipt_sha256")
                }
                ng_resp = client.post(
                    f"/api/v1/document-jobs/{job_id}/new-generation",
                    headers=headers,
                    json={
                        "request_id": str(uuid4()),
                        "note": "manual revision after retries",
                        "expected_source": expected_source,
                    },
                )
                self.assertEqual(ng_resp.status_code, 202, ng_resp.text)
                job_after_manual = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                self.assertEqual(job_after_manual["status"], "succeeded", job_after_manual.get("error_message"))
                self.assertEqual(job_after_manual["manual_generation_count"], 1)
                self.assertEqual(job_after_manual["current_generation_retry_count"], 0)

    def test_oversized_item_split_provider_timeout_and_table_context_best_effort_vs_strict(self) -> None:
        """故障注入 #7/#8：超长单条翻译内部拆分、Provider 超时显式抛错、表格上下文 best_effort 回退与 strict 失败关闭。"""
        long_sentences = " ".join(
            f"Precision low-noise operational amplifier stage description sentence number {idx}."
            for idx in range(1, 35)
        )
        doc = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(job_id="job_tx", source_file_id="src_tx", document_language="en"),
            pages=[DocumentIRPage(index=0)],
            blocks=[
                DocumentIRBlock(id="blk_long", type="paragraph", order=0, page_index=0, text=long_sentences),
                DocumentIRBlock(
                    id="blk_tbl",
                    type="table",
                    order=1,
                    page_index=0,
                    html="<table><tr><th>Parameter</th><th>Value</th></tr><tr><td>Supply</td><td>5 V</td></tr></table>",
                ),
            ],
        )

        # 1. 超长单条翻译（max_chars_per_request=400 远小于长段落长度）在内部安全拆分并重组通过完整性校验
        svc_split = DocumentIRTranslationService(
            DeterministicOfflineTranslationProvider(),
            max_chars_per_request=400,
            table_context_mode="best_effort",
        )
        translated_doc = svc_split.translate(doc, term_version=None, language_pair="en2zh", max_pages_per_batch=5)
        self.assertIn("译文 ", translated_doc.blocks[0].text or "")
        self.assertIn("5 V", translated_doc.blocks[1].html or "")

        # 2. Provider 超时显式传播为可识别请求超时异常，不静默吞错
        class _TimeoutProvider:
            def translate(self, request):
                raise TranslationProviderCallError("simulated upstream timeout", error_code="translation_provider_timeout")

        svc_timeout = DocumentIRTranslationService(_TimeoutProvider(), max_chars_per_request=4000)
        with self.assertRaises(DocumentIRTranslationError) as timeout_ctx:
            svc_timeout.translate(doc, term_version=None, language_pair="en2zh")
        self.assertEqual(timeout_ctx.exception.code, "translation_provider_failed")

        # 3. 表格上下文构造失配：best_effort 逐表回退成功完成，strict 失败关闭
        with patch(
            "app.domains.translation.table_context.TableContextBuilder._build_single_table_html_contexts",
            return_value=({}, REASON_DOM_MAPPING_MISMATCH),
        ):
            svc_best_effort = DocumentIRTranslationService(
                DeterministicOfflineTranslationProvider(),
                table_context_mode="best_effort",
            )
            res_be = svc_best_effort.translate(doc, term_version=None, language_pair="en2zh")
            self.assertIn("译文 ", res_be.blocks[0].text or "")

            svc_strict = DocumentIRTranslationService(
                DeterministicOfflineTranslationProvider(),
                table_context_mode="strict",
            )
            with self.assertRaises((DocumentIRTranslationError, RuntimeError)):
                svc_strict.translate(doc, term_version=None, language_pair="en2zh")

    def test_large_doc_101st_table_locate_and_over_1mib_evidence_compaction(self) -> None:
        """故障注入 #9/#10：第 101 张表存在问题时可一步直达定位，且 >1 MiB 超大表证据自动裁剪不触发 409。"""
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(Path(directory), jobs_artifact_storage_backend="local_object")
            source_pdf = runtime.file_upload_service.register_generated_content(
                tenant_id="tenant", company_id="company", job_id="job_105_tables", created_by="operator",
                file_type="source_pdf", filename="source.pdf", mime_type="application/pdf", content=b"%PDF-1.4\n",
            )
            blocks = [
                DocumentIRBlock(
                    id=f"tbl_{idx:04d}",
                    type="table",
                    order=idx,
                    page_index=idx // 5,
                    html=f"<table><tr><th>K</th><th>V</th></tr><tr><td>T{idx}</td><td>{idx} V</td></tr></table>",
                    metadata={"quality_flags": ["table_missing_source_notice"]} if idx == 100 else {},
                )
                for idx in range(105)
            ]
            ir = DocumentIR(
                schema_version="document-ir/v2",
                metadata=DocumentIRMetadata(job_id="job_105_tables", source_file_id=source_pdf.id, document_language="en"),
                pages=[DocumentIRPage(index=p) for p in range(21)],
                blocks=blocks,
            )
            ir_file = runtime.file_upload_service.register_generated_content(
                tenant_id="tenant", company_id="company", job_id="job_105_tables", created_by="operator",
                file_type="document_ir", filename="document_ir_v2.json", mime_type="application/json",
                content=ir.model_dump_json().encode("utf-8"),
                metadata={"source_file_id": source_pdf.id, "retry_count": 0},
            )
            job = runtime.document_job_repository.create_document_job(DocumentJobRecord(
                id="job_105_tables", tenant_id="tenant", company_id="company", created_by="operator",
                source_file_id=source_pdf.id, mode="direct_pdf_to_word", document_language="en",
                status="succeeded", stage="completed", document_ir_file_id=ir_file.id,
                template_version_id=runtime.template_read_service.resolve_template_version(None).template_version_id,
            ))
            user = _operator_user()

            # 直接定位第 101 张表（索引 100，跨过前 100 张默认页边界）
            located = review_content.locate_block(
                runtime.document_job_use_cases.quality_review, job.id, user=user, block_id="tbl_0100", limit=50,
            )
            self.assertEqual(located.block.block_id, "tbl_0100")
            self.assertEqual(located.index_in_filtered, 100)
            self.assertEqual(located.window_start, 100)

            # 构造 > 1 MiB 单张表证据并验证紧凑裁剪后安全通过 _page 分页预算（无 409）
            huge_cells = [DocumentQualityCellShapeResponse(grid_span=1, vertical_merge=None) for _ in range(16)]
            huge_rows = [
                DocumentQualityRowShapeResponse(cells=huge_cells, header=(r == 0), cant_split=True)
                for r in range(2200)
            ]
            huge_findings = [
                DocumentQualityTableValueFindingResponse(
                    finding_id=f"find_{i:04d}",
                    code="table_semantics:value_column_span_ambiguous",
                    fragment_id="frag_001",
                    cell_id=f"cell_{i:04d}",
                    source_page_index=0,
                    source_row_index=i,
                    column=1,
                    end_column=3,
                    columns=[
                        DocumentQualityValueColumnResponse(column=1, label="MIN", group_start_column=1),
                        DocumentQualityValueColumnResponse(column=2, label="TYP", group_start_column=1),
                    ],
                    value="5.0",
                    unit="mV",
                )
                for i in range(400)
            ]
            huge_table = DocumentQualityTableItemResponse(
                table_id="grp_over_1mib",
                logical_group_id="grp_over_1mib",
                member_block_ids=["tbl_0100"],
                anchor_block_id="tbl_0100",
                source_spans=[],
                source_grid=DocumentQualityGridResponse(rows=2200, columns=16, header_rows=[0], rowspan_count=0, colspan_count=0),
                references=[],
                outputs=[
                    DocumentQualityNativeTableResponse(
                        output_table_key="out_100",
                        anchor_block_id="tbl_0100",
                        table_index=100,
                        grid_columns=16,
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
            raw_size = len(huge_table.model_dump_json().encode("utf-8"))
            self.assertGreater(raw_size, 1024 * 1024)
            compacted = review_content._compact_table_part(huge_table)
            self.assertTrue(compacted.detail_truncated)
            self.assertLessEqual(len(compacted.model_dump_json().encode("utf-8")), review_content.MAX_TABLE_PART_BYTES)
            part = review_content.Part(kind="table", side="shared", field="table", table=compacted)
            paged_items, _ = review_content._page(iter([part]), 0, 20)
            self.assertEqual(len(paged_items), 1)

    def test_s3_partial_delete_failure_retry_and_orphan_reconciliation(self) -> None:
        """故障注入 #4/#5/#6：S3 部分删除失败进入 delete_failed 后复调同一接口收敛，且元数据写失败不留脏对象 + 孤儿对账清理非权威文件。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime = fixtures.build_test_runtime(
                Path(tmp),
                jobs_repository_backend="database",
                jobs_artifact_storage_backend="local_object",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
                jobs_artifact_s3_bucket="matrix-bucket",
                integration_s3_deletion_enabled=True,
                integration_s3_deletion_dry_run=False,
                integration_s3_deletion_kill_switch=False,
            )
            runtime.settings.file_deletion_claim_lease_seconds = 60

            # 1. 元数据写失败即时物理回滚，不留孤儿文件
            root = runtime.file_upload_service.local_storage_roots()["local_object"]
            with patch.object(
                runtime.document_file_repository,
                "create_document_file",
                side_effect=RuntimeError("simulated metadata db failure"),
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated metadata db failure"):
                    runtime.file_upload_service.register_generated_content(
                        tenant_id="tenant_default",
                        company_id="company_default",
                        job_id="docjob_meta_fail",
                        created_by="user_operator",
                        file_type="quality_report",
                        filename="report.json",
                        mime_type="application/json",
                        content=b'{"check":1}',
                    )
            self.assertEqual([p for p in root.rglob("*") if p.is_file()], [])

            # 2. S3 删除首轮部分失败 -> delete_failed -> 同一 DELETE 链路幂等重试收敛至 deleted
            fake_s3 = _FakeS3Client()
            with (
                patch.object(FileUploadService, "_s3_client", return_value=fake_s3),
                TestClient(create_app(runtime)) as client,
            ):
                op_headers = fixtures.build_auth_header(client)
                admin_headers = fixtures.build_auth_header(client, username="admin", password="admin-pass")
                src = _upload_pdf(client, op_headers, "s3-delete-retry.pdf")
                job_id = client.post(
                    "/api/v1/document-jobs",
                    headers=op_headers,
                    json={"source_file_id": src["id"]},
                ).json()["job_id"]
                job = runtime.document_job_repository.get_document_job(job_id)
                assert job is not None

                s3_rec = _seed_job_artifact(
                    runtime,
                    job=job,
                    file_id="file_s3_fail_once",
                    file_type="quality_report",
                    filename="s3_report.json",
                    storage_provider="s3",
                    bucket="matrix-bucket",
                    write_local_object=False,
                )
                fake_s3.put_fake(s3_rec.bucket, s3_rec.object_key, etag="etag-test")
                fake_s3.fail_second_head_still_present = True

                # 首轮删除：S3 二次确认失败 -> 任务进入 delete_failed
                preview1 = client.post(f"/api/v1/document-jobs/{job_id}/delete-preview", headers=admin_headers)
                self.assertEqual(preview1.status_code, 200, preview1.text)
                del1 = client.post(
                    f"/api/v1/document-jobs/{job_id}/delete",
                    headers=admin_headers,
                    json={"preview_hash": preview1.json()["preview_hash"]},
                )
                self.assertEqual(del1.status_code, 200, del1.text)
                self.assertEqual(del1.json()["deletion_state"], "delete_failed")
                self.assertGreaterEqual(del1.json()["totals"]["failed"], 1)

                # 解除故障后复调同一删除接口 -> 收敛为 deleted
                fake_s3.fail_second_head_still_present = False
                preview2 = client.post(f"/api/v1/document-jobs/{job_id}/delete-preview", headers=admin_headers)
                self.assertEqual(preview2.status_code, 200, preview2.text)
                del2 = client.post(
                    f"/api/v1/document-jobs/{job_id}/delete",
                    headers=admin_headers,
                    json={"preview_hash": preview2.json()["preview_hash"]},
                )
                self.assertEqual(del2.status_code, 200, del2.text)
                self.assertEqual(del2.json()["deletion_state"], "deleted")
                self.assertEqual(del2.json()["totals"]["failed"], 0)
                self.assertEqual(runtime.document_file_repository.get_document_file(s3_rec.id).status, "deleted")

                # 3. 模拟 CAS 切换失败遗留的非权威旧产物，验证孤儿对账可识别并清理
                src2 = _upload_pdf(client, op_headers, "cas-orphan.pdf")
                job2_id = client.post(
                    "/api/v1/document-jobs",
                    headers=op_headers,
                    json={"source_file_id": src2["id"]},
                ).json()["job_id"]
                job2 = runtime.document_job_repository.get_document_job(job2_id)
                assert job2 is not None
                stale_rec = _seed_job_artifact(
                    runtime,
                    job=job2,
                    file_id="file_non_auth_cas",
                    file_type="generated_word",
                    filename="stale_cas.docx",
                    metadata={"retry_count": 0},
                )
                stale_ts = datetime.now(timezone.utc) - timedelta(hours=3)
                runtime.document_file_repository.update_document_file(
                    stale_rec.id,
                    updated_at=stale_ts,
                )

                scan_resp = client.post(
                    "/api/v1/files/orphans/scan",
                    headers=admin_headers,
                    json={
                        "grace_seconds": 60,
                        "include_s3": False,
                        "categories": ["non_authoritative_obsolete"],
                    },
                )
                self.assertEqual(scan_resp.status_code, 200, scan_resp.text)
                scan_payload = scan_resp.json()
                self.assertGreaterEqual(scan_payload["counts_by_category"]["non_authoritative_obsolete"], 1)

                reconcile_resp = client.post(
                    "/api/v1/files/orphans/reconcile",
                    headers=admin_headers,
                    json={
                        "dry_run": False,
                        "grace_seconds": 60,
                        "include_s3": False,
                        "categories": ["non_authoritative_obsolete"],
                        "preview_hash": scan_payload["preview_hash"],
                        "reason": "clean stale cas non-authoritative artifact",
                        "confirmation": ORPHAN_RECONCILE_CONFIRMATION_PHRASE,
                    },
                )
                self.assertEqual(reconcile_resp.status_code, 200, reconcile_resp.text)
                reconcile_body = reconcile_resp.json()
                self.assertGreaterEqual(reconcile_body["totals"]["deleted"], 1)
                self.assertEqual(reconcile_body["totals"]["failed"], 0)
                self.assertEqual(runtime.document_file_repository.get_document_file(stale_rec.id).status, "deleted")
                # 当前权威主件未被误删
                self.assertIsNotNone(job2.result_file_id)
                auth_rec = runtime.document_file_repository.get_document_file(job2.result_file_id)
                self.assertIsNotNone(auth_rec)
                self.assertEqual(auth_rec.status, "uploaded")

    def test_cancellation_settlement_and_startup_recovery_readiness(self) -> None:
        """组合验证取消任务结算审计与启动恢复就绪态门禁。"""
        with tempfile.TemporaryDirectory() as tmp:
            runtime = fixtures.build_test_runtime(
                Path(tmp),
                jobs_repository_backend="database",
                jobs_artifact_storage_backend="local_object",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="disabled",
            )
            runtime.settings.startup_recovery_mode = "blocking"
            runtime.settings.startup_recovery_gate_ready = True

            with TestClient(create_app(runtime)) as client:
                # 1. blocking 模式下首请求到达时启动恢复已完成且 /health/ready 返回 200
                ready = client.get("/api/v1/health/ready")
                self.assertEqual(ready.status_code, 200)
                checks = ready.json()["dependency_checks"]
                self.assertEqual(checks["startup_recovery_mode"], "blocking")
                self.assertTrue(checks["startup_recovery_ready"])

                # 2. 取消任务记录完整 cancellation_settlement 对账字段
                op_headers = fixtures.build_auth_header(client)
                src = _upload_pdf(client, op_headers, "cancel-settle.pdf")
                created = client.post(
                    "/api/v1/document-jobs",
                    headers=op_headers,
                    json={"source_file_id": src["id"]},
                )
                self.assertEqual(created.status_code, 201, created.text)
                job_id = created.json()["job_id"]
                cancel_resp = client.post(
                    f"/api/v1/document-jobs/{job_id}/cancel",
                    headers=op_headers,
                    json={"reason": "user canceled in matrix test"},
                )
                self.assertEqual(cancel_resp.status_code, 200, cancel_resp.text)
                canceled = cancel_resp.json()
                self.assertEqual(canceled["status"], "canceled")
                self.assertIsNotNone(canceled.get("cancellation_settlement"))

    def test_incidents_endpoint_and_job_response_handle_legacy_none_generation_counters(self) -> None:
        """回归测试：历史或未水化任务的代次计数器为 None 时，DocumentJobResponse 与 /incidents 异常队列均正常归一化返回。"""
        from app.domains.document_jobs.views.jobs import DocumentJobResponse

        with tempfile.TemporaryDirectory() as tmp:
            runtime = fixtures.build_test_runtime(
                Path(tmp),
                jobs_repository_backend="database",
                jobs_artifact_storage_backend="local_object",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="disabled",
            )
            with TestClient(create_app(runtime)) as client:
                admin_headers = fixtures.build_auth_header(client, username="admin", password="admin-pass")
                src = _upload_pdf(client, admin_headers, "legacy-incident.pdf")
                created = client.post(
                    "/api/v1/document-jobs",
                    headers=admin_headers,
                    json={"source_file_id": src["id"]},
                )
                self.assertEqual(created.status_code, 201, created.text)
                job_id = created.json()["job_id"]
                failed_job = runtime.document_job_repository.update_document_job(
                    job_id,
                    status="failed",
                    stage="failed",
                    failed_stage="parsing",
                    error_code="mineru_failed",
                    error_message="simulated failure",
                    retry_count=2,
                    failure_retry_count=None,
                    current_generation_retry_count=None,
                    manual_generation_count=None,
                )
                assert failed_job is not None

                # 直接解包含 None 计数器的任务字典构造 DocumentJobResponse 不应抛 ValidationError
                direct_resp = DocumentJobResponse(
                    **{
                        **failed_job.model_dump(mode="python"),
                        "failure_retry_count": None,
                        "current_generation_retry_count": None,
                        "manual_generation_count": None,
                        "deletion_state": None,
                    }
                )
                self.assertEqual(direct_resp.failure_retry_count, 2)
                self.assertEqual(direct_resp.current_generation_retry_count, 2)
                self.assertEqual(direct_resp.manual_generation_count, 0)
                self.assertEqual(direct_resp.deletion_state, "active")

                # 真实 HTTP /api/v1/document-job-incidents 必须返回 200 且带正确归一化计数器
                inc_resp = client.get("/api/v1/document-job-incidents", headers=admin_headers)
                self.assertEqual(inc_resp.status_code, 200, inc_resp.text)
                items = inc_resp.json()["items"]
                matched = [item for item in items if item["job"]["id"] == job_id]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["job"]["failure_retry_count"], 2)
                self.assertEqual(matched[0]["job"]["current_generation_retry_count"], 2)
                self.assertEqual(matched[0]["job"]["manual_generation_count"], 0)


if __name__ == "__main__":
    unittest.main()
