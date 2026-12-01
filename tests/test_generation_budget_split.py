"""第一批 P1-04 定向回归：失败重试配额与人工新代配额拆分、总代次上限、历史账本水化与三后端一致性。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.clients.mineru_client import MinerUError
from app.domains.document_jobs.new_generation import (
    GENERATION_REQUESTS_ENVELOPE,
    NewGenerationAcceptance,
    NewGenerationConflict,
    NewGenerationLedgerEntry,
    NewGenerationSubmission,
    TableValueColumnReplay,
    derive_generation_counters,
    hydrate_job_from_payload,
    new_generation_eligibility_reason,
    new_generation_request_sha256,
)
from app.domains.document_jobs.review import ReviewExpectedSource, digest, observed_review_source
from app.domains.document_jobs.table_evidence import verify_report
from app.domains.audit.models import AuditEvent
from app.domains.resources.models import utc_now
from app.infrastructure.persistence.mysql.backend import MysqlPersistenceBackend, MysqlPersistenceConfig
from app.infrastructure.persistence.mysql.document_jobs import MysqlDocumentJobRepository
from app.main import create_app
from app.services.document_ir.table_value_column_review import TableValueColumnCorrection, TableValueColumnReview
from app.services.tables.models import VALUE_COLUMN_SPAN_AMBIGUOUS
from tests import test_fastapi_jobs_backend as fixtures
from tests.document_job_list_query_v2_publication_fixtures import RecordingPreviewProvider, V2PublicationFixture
from tests.test_document_job_list_query_v2_writers import FakeMysqlConnection
from tests.test_pdf_crop import _source as make_pdf_source
from tests.test_table_value_column_span import _GS008_ROWS
from tests.test_table_value_column_span_delivery import _gs008_package


def _simple_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(
            "content_list.json",
            json.dumps([{"type": "text", "text": "Simple body for budget split test.", "page_idx": 0}]),
        )
    return buf.getvalue()


class GenerationBudgetSplitTests(V2PublicationFixture, unittest.TestCase):
    """验证失败重试配额、人工新代配额与总代次安全上限解耦，以及历史记录账本还原。"""

    def test_two_failed_retries_do_not_block_manual_new_generation_and_new_gen_resets_retry_budget(self) -> None:
        for backend in ("file", "database"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as directory:
                runtime = fixtures.build_test_runtime(
                    Path(directory),
                    jobs_repository_backend=backend,
                    auth_jwt_secret_key="test-jwt-secret",
                    auth_internal_users_json=fixtures.build_auth_users_json(),
                    document_jobs_worker_backend="eager",
                    p0_document_job_max_retries=2,
                )
                runtime.settings.document_job_max_manual_generations = 2
                runtime.settings.document_job_max_total_generations = 10
                execution = runtime.document_job_execution_service
                execution.fake_mineru_client.result_zip_bytes = _simple_zip()
                execution.settings.word_preview_backend = "sandboxed"
                execution.rendering.results.word_preview_service.provider = RecordingPreviewProvider()

                mineru_plan = {"fail_remaining": 2}
                original_download = execution.fake_mineru_client.download_result_zip

                def flaky_download(*args, **kwargs):
                    if mineru_plan["fail_remaining"] > 0:
                        mineru_plan["fail_remaining"] -= 1
                        raise MinerUError("simulated transient mineru error")
                    return original_download(*args, **kwargs)

                with (
                    patch.object(execution.fake_mineru_client, "download_result_zip", side_effect=flaky_download),
                    TestClient(create_app(runtime)) as client,
                ):
                    headers = fixtures.build_auth_header(client, username="admin", password="admin-pass")
                    source = fixtures.FastAPIJobsBackendTests._upload_source_pdf(
                        self, client, headers, pdf_content=make_pdf_source(media="0 0 612 792").content,
                    )
                    # 第 0 代：失败（消耗 fail #1）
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
                    job0 = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                    self.assertEqual(job0["status"], "failed")
                    self.assertEqual(
                        (job0["retry_count"], job0["failure_retry_count"], job0["current_generation_retry_count"], job0["manual_generation_count"]),
                        (0, 0, 0, 0),
                    )
                    self.assertTrue(job0["available_actions"]["retry"]["enabled"])

                    # 重试 #1 -> 第 1 代失败（消耗 fail #2）
                    r1 = client.post(f"/api/v1/document-jobs/{job_id}/retry", headers=headers, json={"reason": "network"})
                    self.assertEqual(r1.status_code, 200, r1.text)
                    job1 = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                    self.assertEqual(job1["status"], "failed")
                    self.assertEqual(
                        (job1["retry_count"], job1["failure_retry_count"], job1["current_generation_retry_count"], job1["manual_generation_count"]),
                        (1, 1, 1, 0),
                    )
                    self.assertTrue(job1["available_actions"]["retry"]["enabled"])

                    # 重试 #2 -> 第 2 代成功（此时 current_generation_retry_count == 2，已耗尽初始代次失败重试额度）
                    r2 = client.post(f"/api/v1/document-jobs/{job_id}/retry", headers=headers, json={"reason": "network2"})
                    self.assertEqual(r2.status_code, 200, r2.text)
                    job2 = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                    self.assertEqual(job2["status"], "succeeded", job2.get("error_message"))
                    self.assertEqual(
                        (job2["retry_count"], job2["failure_retry_count"], job2["current_generation_retry_count"], job2["manual_generation_count"]),
                        (2, 2, 2, 0),
                    )
                    # 关键断言：2 次失败重试后，人工新代必须仍然可用！
                    self.assertTrue(job2["available_actions"]["new_generation"]["enabled"], job2["available_actions"]["new_generation"])

                    # 发起人工新代 #1 -> 故意触发 1 次短暂失败，验证人工新代重置了本代失败重试配额！
                    review2 = client.get(f"/api/v1/document-jobs/{job_id}/review", headers=headers).json()
                    expected2 = {
                        k: review2["source"][k]
                        for k in ("generation", "result_file_id", "result_sha256", "file_review_source_revision", "receipt_sha256")
                    }
                    mineru_plan["fail_remaining"] = 1
                    ng1 = client.post(
                        f"/api/v1/document-jobs/{job_id}/new-generation",
                        headers=headers,
                        json={"request_id": str(uuid4()), "note": "人工核定后生成新代 1", "expected_source": expected2},
                    )
                    self.assertEqual(ng1.status_code, 202, ng1.text)
                    job3 = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                    self.assertEqual(job3["status"], "failed")
                    self.assertEqual(
                        (job3["retry_count"], job3["failure_retry_count"], job3["current_generation_retry_count"], job3["manual_generation_count"]),
                        (3, 2, 0, 1),
                    )
                    self.assertTrue(job3["available_actions"]["retry"]["enabled"])

                    # 对失败的人工新代 #1 执行失败重试 -> 第 4 代成功！
                    r3 = client.post(f"/api/v1/document-jobs/{job_id}/retry", headers=headers, json={"reason": "retry manual gen"})
                    self.assertEqual(r3.status_code, 200, r3.text)
                    job4 = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                    self.assertEqual(job4["status"], "succeeded", job4.get("error_message"))
                    self.assertEqual(
                        (job4["retry_count"], job4["failure_retry_count"], job4["current_generation_retry_count"], job4["manual_generation_count"]),
                        (4, 3, 1, 1),
                    )
                    self.assertTrue(job4["available_actions"]["new_generation"]["enabled"])

                    # 发起人工新代 #2 -> 第 5 代成功（manual_generation_count 达到上限 2）
                    review4 = client.get(f"/api/v1/document-jobs/{job_id}/review", headers=headers).json()
                    expected4 = {
                        k: review4["source"][k]
                        for k in ("generation", "result_file_id", "result_sha256", "file_review_source_revision", "receipt_sha256")
                    }
                    ng2 = client.post(
                        f"/api/v1/document-jobs/{job_id}/new-generation",
                        headers=headers,
                        json={"request_id": str(uuid4()), "note": "人工核定后生成新代 2", "expected_source": expected4},
                    )
                    self.assertEqual(ng2.status_code, 202, ng2.text)
                    job5 = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                    self.assertEqual(job5["status"], "succeeded", job5.get("error_message"))
                    self.assertEqual(
                        (job5["retry_count"], job5["failure_retry_count"], job5["current_generation_retry_count"], job5["manual_generation_count"]),
                        (5, 3, 0, 2),
                    )
                    self.assertFalse(job5["available_actions"]["new_generation"]["enabled"])
                    self.assertEqual(
                        job5["available_actions"]["new_generation"]["disabled_reason_code"],
                        "new_generation_budget_exhausted",
                    )
                    self.assertEqual(
                        job5["available_actions"]["new_generation"]["disabled_reason"],
                        "任务的人工新代配额已用尽。",
                    )

                    # 第 3 次人工新代必须按 409 / new_generation_budget_exhausted 拒绝
                    review5 = client.get(f"/api/v1/document-jobs/{job_id}/review", headers=headers).json()
                    expected5 = {
                        k: review5["source"][k]
                        for k in ("generation", "result_file_id", "result_sha256", "file_review_source_revision", "receipt_sha256")
                    }
                    ng3 = client.post(
                        f"/api/v1/document-jobs/{job_id}/new-generation",
                        headers=headers,
                        json={"request_id": str(uuid4()), "note": "超额人工新代", "expected_source": expected5},
                    )
                    self.assertEqual(ng3.status_code, 409, ng3.text)
                    self.assertEqual(ng3.json()["error"]["reason_code"], "new_generation_budget_exhausted")

    def test_replay_table_value_columns_succeeds_after_exhausting_failure_retries(self) -> None:
        """验证 2 次失败重试耗尽后，同包表格值列核定（replay_table_value_columns）仍可发起新代并在失败后保真重试。"""
        for kind in ("file", "sqlite"):
            with (
                self.subTest(kind=kind),
                patch.dict("os.environ", {
                    "DOCUMENT_TABLE_VALUE_PDF_BINDING_ENABLED": "true",
                    "DOCUMENT_TABLE_VALUE_PDF_BINDING_COMPANY_ALLOWLIST": '[["tenant_default","company_default"]]',
                }),
                self.runtime(kind=kind, source_package=_gs008_package(_GS008_ROWS)) as (
                    runtime, execution, _, job, _, client, _,
                ),
            ):
                runtime.settings.p0_document_job_max_retries = 2
                runtime.settings.document_job_max_manual_generations = 2
                runtime.settings.document_job_max_total_generations = 10
                job = self.install_publication_resources(runtime, execution, job)
                jobs = runtime.document_job_repository
                files = runtime.document_file_repository

                # 先模拟 2 次失败重试后才在第 2 代成功（耗尽初始代次失败重试额度）
                jobs.update_document_job(
                    job.id,
                    status="failed",
                    stage="failed",
                    failed_stage="parsing",
                    error_code="mineru_failed",
                )
                retried1 = jobs.retry_document_job(
                    job.id, expected_retry_count=0, max_retries=2, max_total_generations=10,
                    retry_count=1, status="running", stage="parsed",
                )
                self.assertIsNotNone(retried1)
                jobs.update_document_job(
                    job.id,
                    status="failed",
                    stage="failed",
                    failed_stage="parsing",
                    error_code="mineru_failed",
                )
                retried2 = jobs.retry_document_job(
                    job.id, expected_retry_count=1, max_retries=2, max_total_generations=10,
                    retry_count=2, status="running", stage="parsed",
                )
                self.assertIsNotNone(retried2)
                current = execution.execute_job(job.id)
                self.assertEqual(current.status, "succeeded", current.error_message)
                self.assertEqual(
                    (current.retry_count, current.failure_retry_count, current.current_generation_retry_count, current.manual_generation_count),
                    (2, 2, 2, 0),
                )

                # 构造合法同包值列核定提交（TableValueColumnReplay），验证在耗尽失败重试配额后仍可接纳
                result = files.get_document_file(current.result_file_id)
                source = files.get_document_file(current.source_file_id)
                raw = files.get_document_file(current.mineru_raw_result_file_id)
                verified = verify_report(
                    current, result, file_repository=files, job_repository=jobs,
                    file_service=runtime.file_upload_service,
                )
                original, = (table.validation for table in verified.envelope.report.tables)
                fragment, = original.fragments
                finding = next(item for item in original.findings if item.flag.code == VALUE_COLUMN_SPAN_AMBIGUOUS)
                cell = next(item for item in original.cells if item.id == finding.evidence.cell_id)
                review = TableValueColumnReview(
                    schema_version="table-value-column-review/v1",
                    source_pdf_sha256=source.checksum_sha256.removeprefix("sha256:"),
                    content_list_sha256=original.source_content_sha256,
                    json_pointer=fragment.json_pointer,
                    page_index=fragment.page_index,
                    raw_html_sha256=fragment.raw_html_sha256,
                    normalizer_version=original.normalizer_version,
                    corrections=(TableValueColumnCorrection(
                        source_row_index=cell.source_row_index,
                        source_cell_index=cell.source_cell_index,
                        content_sha256=cell.content_sha256,
                        original_column_range=(cell.column, cell.column + cell.colspan),
                        target_column=5,
                        target_header="TYP",
                    ),),
                )
                intent = TableValueColumnReplay(
                    source_file_id=source.id,
                    source_file_sha256=source.checksum_sha256,
                    raw_file_id=raw.id,
                    raw_sha256=raw.checksum_sha256,
                    reviews=(review,),
                )
                submission = NewGenerationSubmission(
                    request_id=str(uuid4()),
                    actor_id="user_admin",
                    note="耗尽失败重试后的表格值列人工核定",
                    expected_source=observed_review_source(current, result),
                    expected_request_snapshot_sha256=digest(current.request_snapshot),
                    source_file=source,
                    trace_id="budget-split-replay",
                    audit_id=f"audit_{uuid4().hex}",
                    table_value_column_replay=intent,
                    table_value_column_request_sha256=digest([review.model_dump(mode="json")]),
                    table_value_column_files=(*verified.files, raw),
                )
                _, accepted, replayed = jobs.accept_document_job_new_generation(
                    current.id, submission=submission, max_manual_generations=2, max_total_generations=10,
                )
                self.assertFalse(replayed)
                self.assertEqual(
                    (accepted.retry_count, accepted.failure_retry_count, accepted.current_generation_retry_count, accepted.manual_generation_count),
                    (3, 2, 0, 1),
                )
                frozen_intent = jobs.get_document_job_table_value_column_replay(current.id, 3)
                self.assertEqual(frozen_intent, intent)

                # 若该同包新代中途失败，重试仍能继续并保留原冻结同包重放意图
                jobs.update_document_job(current.id, status="failed", stage="failed", failed_stage="ir_converting")
                retried_after_replay = jobs.retry_document_job(
                    current.id, expected_retry_count=3, max_retries=2, max_total_generations=10,
                    retry_count=4, status="running", stage="parsed",
                )
                self.assertIsNotNone(retried_after_replay)
                self.assertEqual(
                    (retried_after_replay.retry_count, retried_after_replay.failure_retry_count,
                     retried_after_replay.current_generation_retry_count, retried_after_replay.manual_generation_count),
                    (4, 3, 1, 1),
                )
                self.assertEqual(jobs.get_document_job_table_value_column_replay(current.id, 4), intent)

    def test_total_generation_ceiling_blocks_both_retry_and_manual_new_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            runtime = fixtures.build_test_runtime(
                Path(directory),
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
                p0_document_job_max_retries=5,
            )
            runtime.settings.document_job_max_manual_generations = 5
            runtime.settings.document_job_max_total_generations = 2
            execution = runtime.document_job_execution_service
            execution.fake_mineru_client.result_zip_bytes = _simple_zip()
            execution.settings.word_preview_backend = "sandboxed"
            execution.rendering.results.word_preview_service.provider = RecordingPreviewProvider()

            with TestClient(create_app(runtime)) as client:
                headers = fixtures.build_auth_header(client, username="admin", password="admin-pass")
                source = fixtures.FastAPIJobsBackendTests._upload_source_pdf(
                    self, client, headers, pdf_content=make_pdf_source(media="0 0 612 792").content,
                )
                created = client.post(
                    "/api/v1/document-jobs",
                    headers=headers,
                    json={"source_file_id": source["id"], "translation_mode": "direct", "document_language": "en"},
                )
                job_id = created.json()["job_id"]
                runtime.document_job_repository.update_document_job(
                    job_id,
                    retry_count=2,
                    prepared_result=None,
                    failure_retry_count=1,
                    current_generation_retry_count=1,
                    manual_generation_count=1,
                )
                job = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                self.assertFalse(job["available_actions"]["new_generation"]["enabled"])
                self.assertEqual(
                    job["available_actions"]["new_generation"]["disabled_reason_code"],
                    "new_generation_budget_exhausted",
                )

                runtime.document_job_repository.update_document_job(
                    job_id, status="failed", stage="failed", failed_stage="parsing", error_code="mineru_failed",
                )
                failed_job = client.get(f"/api/v1/document-jobs/{job_id}", headers=headers).json()
                self.assertFalse(failed_job["available_actions"]["retry"]["enabled"])
                self.assertIn("总代次", failed_job["available_actions"]["retry"]["disabled_reason"])

    def test_legacy_payload_without_new_counter_fields_hydrates_consistently_across_file_sqlite_mysql(self) -> None:
        now = utc_now()
        with self.runtime(kind="sqlite") as (runtime, execution, _, job, _, _, _):
            current = execution.execute_job(job.id)
            self.assertEqual(current.status, "succeeded", current.error_message)
            result_file = runtime.document_file_repository.get_document_file(current.result_file_id)
            source_file = runtime.document_file_repository.get_document_file(current.source_file_id)

            # 构造模拟旧版本持久化的 raw payload：无新计数字段，但有 1 条人工新代账本（accepted_generation=1）且后续又重试 1 次（retry_count=2）。
            req_id = str(uuid4())
            expected_source = ReviewExpectedSource(
                generation=0,
                result_file_id=result_file.id,
                result_sha256=result_file.checksum_sha256,
                file_review_source_revision=result_file.review_source_revision,
                receipt_sha256=observed_review_source(current, result_file).receipt_sha256,
            )
            sub_sha = new_generation_request_sha256(
                job_id=current.id, actor_id="user_admin", expected_source=expected_source, note="历史人工新代",
            )
            audit_id = f"audit_{uuid4().hex}"
            acceptance = NewGenerationAcceptance(
                request_id=req_id,
                job_id=current.id,
                tenant_id=current.tenant_id,
                company_id=current.company_id,
                actor_id="user_admin",
                note="历史人工新代",
                submission_sha256=sub_sha,
                expected_source=expected_source,
                request_snapshot_sha256=digest(current.request_snapshot),
                accepted_generation=1,
                accepted_at=now,
                audit_id=audit_id,
            )
            entry = NewGenerationLedgerEntry(
                acceptance=acceptance,
                audit=AuditEvent(
                    audit_id=audit_id,
                    actor_id="user_admin",
                    actor_role="admin",
                    action="document_job.new_generation.accepted",
                    target_type="document_job",
                    target_id=current.id,
                    reason="历史人工新代",
                    trace_id="trace_legacy",
                    created_at=now,
                    details={"request_id": req_id, "source_generation": 0, "accepted_generation": 1},
                ),
            )
            raw_payload = current.model_dump(mode="json")
            raw_payload["retry_count"] = 2
            raw_payload["prepared_result"] = None
            raw_payload.pop("failure_retry_count", None)
            raw_payload.pop("current_generation_retry_count", None)
            raw_payload.pop("manual_generation_count", None)
            raw_payload[GENERATION_REQUESTS_ENVELOPE] = {req_id: entry.model_dump(mode="json")}

            # 1. 纯函数与无账本老记录推导
            no_ledger = dict(raw_payload)
            no_ledger.pop(GENERATION_REQUESTS_ENVELOPE)
            hydrated_no_ledger = hydrate_job_from_payload(no_ledger)
            counters_no_ledger = derive_generation_counters(hydrated_no_ledger)
            self.assertEqual((counters_no_ledger.failure_retry_count, counters_no_ledger.current_generation_retry_count, counters_no_ledger.manual_generation_count), (2, 2, 0))
            self.assertIsNone(new_generation_eligibility_reason(hydrated_no_ledger, max_manual_generations=5, max_total_generations=20))

            # 2. 含历史账本记录在 SQLite 与 MySQL 仓储中均还原为 (failure=1, cur=1, manual=1)
            serialized = json.dumps(raw_payload, ensure_ascii=False)
            with runtime.document_job_repository.backend.connect() as conn:
                conn.execute("UPDATE document_jobs SET payload = ? WHERE job_id = ?", (serialized, current.id))
            sqlite_loaded = runtime.document_job_repository.get_document_job(current.id)
            self.assertEqual(
                (sqlite_loaded.failure_retry_count, sqlite_loaded.current_generation_retry_count, sqlite_loaded.manual_generation_count),
                (1, 1, 1),
            )

            # MySQL 仓储适配层（经 FakeMysqlConnection 复用真实 SQL 适配器读取路径）
            fake_mysql = FakeMysqlConnection(serialized)
            mysql_backend = MysqlPersistenceBackend(
                MysqlPersistenceConfig(host="unused", port=3306, user="unused", password="", database="unused"),
                initialize=False,
                connect_factory=lambda: fake_mysql,
            )
            mysql_repo = MysqlDocumentJobRepository(mysql_backend)
            mysql_loaded = mysql_repo.get_document_job(current.id)
            self.assertEqual(
                (mysql_loaded.failure_retry_count, mysql_loaded.current_generation_retry_count, mysql_loaded.manual_generation_count),
                (1, 1, 1),
            )

            # 3. 验证 File 仓储一致水化
            with tempfile.TemporaryDirectory() as file_dir:
                file_runtime = fixtures.build_test_runtime(
                    Path(file_dir), jobs_repository_backend="file", document_jobs_worker_backend="disabled",
                )
                job_path = file_runtime.document_job_repository.backend.document_jobs_dir / current.id / "job.json"
                file_runtime.document_job_repository.backend.write_json(job_path, raw_payload)
                file_loaded = file_runtime.document_job_repository.get_document_job(current.id)
                self.assertEqual(
                    (file_loaded.failure_retry_count, file_loaded.current_generation_retry_count, file_loaded.manual_generation_count),
                    (1, 1, 1),
                )


if __name__ == "__main__":
    unittest.main()
