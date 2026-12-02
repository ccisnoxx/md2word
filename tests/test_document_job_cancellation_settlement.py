"""第四批 Phase D 定向测试：取消传播、队列撤回、流式下载与分片翻译协作中止、回调收敛对账及告警。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.clients.mineru_client import MinerUClient, MinerUDownloadCanceledError, _MinerUResultSession
from app.domains.document_jobs.models import (
    DocumentJobCancellationSettlement,
    DocumentJobRecord,
    DocumentJobTranslationBatchRecord,
)
from app.domains.translation.document_ir_translator import (
    DocumentIRTranslationService,
    TranslationCanceledError,
)
from app.domains.translation.models import TranslationProviderResult, TranslationTextItem
from app.main import create_app
from app.services.document_ir.models import DocumentIR, DocumentIRBlock, DocumentIRMetadata, DocumentIRPage
from tests.test_document_job_deletion_state_machine import _upload_pdf
from tests.test_fastapi_jobs_backend import (
    build_auth_header,
    build_auth_users_json,
    build_test_runtime,
)


class _RecordingQueue:
    """记录 enqueue 与 revoke 调用的测试队列。"""

    def __init__(self) -> None:
        self.enqueued: list[str] = []
        self.revoked: list[str] = []

    def enqueue(self, target_id: str, *, trace_id: str | None, run_inline: bool = True) -> str | None:
        self.enqueued.append(target_id)
        return f"rec:{target_id}"

    def revoke(self, task_id: str) -> bool:
        self.revoked.append(task_id)
        return True


class _FakeStreamResponse:
    status_code = 200
    headers: dict[str, str] = {}

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.chunks_yielded = 0
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self) -> None:
        self.closed = True

    def iter_content(self, chunk_size: int = 1024):
        for chunk in self._chunks:
            self.chunks_yielded += 1
            yield chunk


class _CountingTranslationProvider:
    def __init__(self, on_call=None) -> None:
        self.calls: int = 0
        self._on_call = on_call

    def translate(self, request):
        self.calls += 1
        if self._on_call is not None:
            self._on_call(self.calls)
        return TranslationProviderResult(
            items=tuple(TranslationTextItem(id=item.id, text=f"译:{item.text}") for item in request.items),
            finish_reason="stop",
            usage={"prompt_tokens": 10, "completion_tokens": 10},
        )


class DocumentJobCancellationSettlementTests(TestCase):
    def _build_runtime_app(self, tmp: Path):
        runtime = build_test_runtime(
            tmp,
            jobs_repository_backend="database",
            jobs_artifact_storage_backend="local_object",
            auth_jwt_secret_key="test-jwt-secret",
            auth_internal_users_json=build_auth_users_json(),
            document_jobs_worker_backend="disabled",
        )
        return runtime, create_app(runtime)

    def test_cancel_queued_job_revokes_queue_and_settles_immediately(self):
        with TemporaryDirectory() as tmp:
            runtime, app = self._build_runtime_app(Path(tmp))
            job_queue = _RecordingQueue()
            runtime.document_job_use_cases.lifecycle_commands.task_queue = job_queue

            with TestClient(app) as client:
                operator_headers = build_auth_header(client)
                source_file = _upload_pdf(client, operator_headers, "cancel-queued.pdf")
                create_resp = client.post(
                    "/api/v1/document-jobs",
                    headers=operator_headers,
                    json={"source_file_id": source_file["id"]},
                )
                self.assertEqual(create_resp.status_code, 201)
                job_id = create_resp.json()["job_id"]

                cancel_resp = client.post(f"/api/v1/document-jobs/{job_id}/cancel", headers=operator_headers)
                self.assertEqual(cancel_resp.status_code, 200, cancel_resp.text)
                body = cancel_resp.json()
                self.assertEqual(body["status"], "canceled")
                settlement = body["cancellation_settlement"]
                self.assertIsNotNone(settlement)
                self.assertEqual(settlement["state"], "settled")
                self.assertFalse(settlement["external_work_may_continue"])
                self.assertEqual(settlement["settlement_reason"], "no_in_flight_external_work")
                self.assertIn(f"document-job-{job_id}", job_queue.revoked)

            events = runtime.document_job_event_repository.list_document_job_events(job_id)
            event_types = [ev.event_type for ev in events]
            self.assertIn("job_canceled", event_types)
            self.assertIn("job_cancellation_settled", event_types)
            self.assertNotIn("job_cancel_external_work_may_continue", event_types)

    def test_cancel_propagates_to_translation_batches_and_marks_running_batch_pending_settlement(self):
        with TemporaryDirectory() as tmp:
            runtime, app = self._build_runtime_app(Path(tmp))
            batch_queue = _RecordingQueue()
            runtime.document_job_use_cases.lifecycle_commands.translation_batch_task_queue = batch_queue

            with TestClient(app) as client:
                operator_headers = build_auth_header(client)
                source_file = _upload_pdf(client, operator_headers, "cancel-translating.pdf")
                job_id = client.post(
                    "/api/v1/document-jobs",
                    headers=operator_headers,
                    json={"source_file_id": source_file["id"]},
                ).json()["job_id"]
                now = datetime.now(timezone.utc)
                runtime.document_job_repository.update_document_job(
                    job_id,
                    status="running",
                    stage="translating",
                    started_at=now,
                    updated_at=now,
                )
                queued_batch = DocumentJobTranslationBatchRecord(
                    id="tbatch_queued_01",
                    job_id=job_id,
                    tenant_id="tenant_default",
                    company_id="company_default",
                    generation=0,
                    job_retry_count=0,
                    source_document_ir_file_id="file_src_ir",
                    root_batch_id="tbatch_queued_01",
                    item_ids=["b1"],
                    item_count=1,
                    language_pair="en->zh",
                    status="queued",
                )
                running_batch = DocumentJobTranslationBatchRecord(
                    id="tbatch_running_01",
                    job_id=job_id,
                    tenant_id="tenant_default",
                    company_id="company_default",
                    generation=0,
                    job_retry_count=0,
                    source_document_ir_file_id="file_src_ir",
                    root_batch_id="tbatch_running_01",
                    item_ids=["b2"],
                    item_count=1,
                    language_pair="en->zh",
                    status="running",
                    attempt_count=1,
                    lease_owner="worker-1",
                    leased_at=now,
                    lease_expires_at=now + timedelta(minutes=5),
                )
                runtime.document_job_translation_batch_repository.create_translation_batch(queued_batch)
                runtime.document_job_translation_batch_repository.create_translation_batch(running_batch)

                cancel_resp = client.post(f"/api/v1/document-jobs/{job_id}/cancel", headers=operator_headers)
                self.assertEqual(cancel_resp.status_code, 200, cancel_resp.text)
                settlement = cancel_resp.json()["cancellation_settlement"]
                self.assertEqual(settlement["state"], "pending_settlement")
                self.assertTrue(settlement["external_work_may_continue"])
                self.assertEqual(settlement["pending_external_sources"], ["translation_batch"])
                self.assertIn("document-translation-batch-tbatch_queued_01", batch_queue.revoked)

            stored_queued = runtime.document_job_translation_batch_repository.get_translation_batch("tbatch_queued_01")
            stored_running = runtime.document_job_translation_batch_repository.get_translation_batch("tbatch_running_01")
            self.assertEqual(stored_queued.status, "canceled")
            self.assertEqual(stored_running.status, "running")
            event_types = [ev.event_type for ev in runtime.document_job_event_repository.list_document_job_events(job_id)]
            self.assertIn("job_cancel_external_work_may_continue", event_types)

    def test_mineru_streaming_download_aborts_cooperatively_and_cleans_temp_file(self):
        with TemporaryDirectory() as tmp:
            client = MinerUClient(
                api_token="dummy",
                result_host_allowlist=("cdn-mineru.openxlab.org.cn",),
            )
            fake_resp = _FakeStreamResponse([b"chunk-1-", b"chunk-2-", b"chunk-3-"])
            checks = {"count": 0}

            def _should_cancel() -> bool:
                checks["count"] += 1
                # 启动前放行，首个分块放行，第二个分块前触发取消。
                return checks["count"] >= 3

            output_path = Path(tmp) / "partial.zip"
            with patch.object(_MinerUResultSession, "get", return_value=fake_resp):
                with self.assertRaises(MinerUDownloadCanceledError):
                    client.download_result_zip(
                        "https://cdn-mineru.openxlab.org.cn/results/demo.zip",
                        output_path,
                        should_cancel=_should_cancel,
                    )
            self.assertFalse(output_path.exists())
            self.assertEqual(fake_resp.chunks_yielded, 2)

    def test_chunked_single_item_translation_stops_between_chunks_when_canceled(self):
        cancel_flag = {"canceled": False}

        def _on_provider_call(call_index: int) -> None:
            if call_index >= 1:
                cancel_flag["canceled"] = True

        provider = _CountingTranslationProvider(on_call=_on_provider_call)
        translator = DocumentIRTranslationService(provider)
        long_text = " ".join(f"Sentence number {i} describes electrical ratings." for i in range(1, 25))
        doc_ir = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(
                job_id="docjob_chunk_cancel",
                source_file_id="file_src_01",
                source_filename="demo.pdf",
                document_language="en",
            ),
            pages=[DocumentIRPage(index=1, width=595, height=842)],
            blocks=[
                DocumentIRBlock(
                    id="blk_long",
                    type="paragraph",
                    page=1,
                    order=0,
                    text=long_text,
                )
            ],
        )
        item = TranslationTextItem(id="block:blk_long:text", text=long_text)
        with self.assertRaises(TranslationCanceledError):
            translator.execute_single_item_chunked(
                doc_ir,
                item,
                term_version=None,
                language_pair="en->zh",
                prompt=None,
                batch_id="tbatch_chunk_cancel",
                max_chars_per_request=240,
                force_chunk_limit=240,
                should_cancel=lambda: cancel_flag["canceled"],
            )
        # 首个分片调用结束后检测到取消，绝不再对后续分片发起 Provider 请求。
        self.assertEqual(provider.calls, 1)

    def test_mineru_in_flight_cancel_auto_settles_on_ignored_callback_and_overdue_triggers_ops_alert(self):
        with TemporaryDirectory() as tmp:
            runtime, app = self._build_runtime_app(Path(tmp))
            runtime.settings.cancellation_settlement_alert_after_seconds = 60

            with TestClient(app) as client:
                operator_headers = build_auth_header(client)
                admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                source_file = _upload_pdf(client, operator_headers, "mineru-cancel.pdf")
                job_id = client.post(
                    "/api/v1/document-jobs",
                    headers=operator_headers,
                    json={"source_file_id": source_file["id"]},
                ).json()["job_id"]
                now = datetime.now(timezone.utc)
                runtime.document_job_repository.update_document_job(
                    job_id,
                    status="running",
                    stage="parsing",
                    mineru_batch_id="batch_in_flight_01",
                    mineru_data_id=job_id,
                    started_at=now,
                    updated_at=now,
                )

                cancel_resp = client.post(f"/api/v1/document-jobs/{job_id}/cancel", headers=operator_headers)
                self.assertEqual(cancel_resp.status_code, 200)
                settlement = cancel_resp.json()["cancellation_settlement"]
                self.assertEqual(settlement["state"], "pending_settlement")
                self.assertTrue(settlement["external_work_may_continue"])
                self.assertEqual(settlement["pending_external_sources"], ["mineru_parse"])
                self.assertTrue(
                    any(
                        action["target_type"] == "mineru_provider" and action["outcome"] == "unsupported_by_provider"
                        for action in settlement["propagation_actions"]
                    )
                )

                # 回拨 requested_at 超过告警阈值，验证 /health/ops-alerts 报出未收敛取消任务告警。
                canceled_job = runtime.document_job_repository.get_document_job(job_id)
                assert canceled_job is not None and canceled_job.cancellation_settlement is not None
                aged_settlement = canceled_job.cancellation_settlement.model_copy(
                    update={"requested_at": now - timedelta(seconds=120)}
                )
                runtime.document_job_repository.update_document_job(
                    job_id,
                    cancellation_settlement=aged_settlement,
                    updated_at=now,
                )
                alerts_resp = client.get("/api/v1/health/ops-alerts", headers=admin_headers)
                self.assertEqual(alerts_resp.status_code, 200)
                alert_codes = [a["code"] for a in alerts_resp.json()["alerts"]]
                self.assertIn("canceled_job_external_work_unsettled", alert_codes)

                # MinerU 迟到回调到达后被忽略，并自动推进对账状态为 settled。
                latest_job = runtime.document_job_repository.get_document_job(job_id)
                assert latest_job is not None
                settled_job, _msg, _created, _wake = runtime.document_job_execution_service.mineru.enqueue_mineru_callback_for_job(
                    latest_job,
                    {
                        "batch_id": "batch_in_flight_01",
                        "data_id": job_id,
                        "state": "done",
                        "full_zip_url": "https://cdn-mineru.openxlab.org.cn/results/late.zip",
                    },
                    trace_id="trace_late_cb",
                )
                self.assertIsNotNone(settled_job.cancellation_settlement)
                self.assertEqual(settled_job.cancellation_settlement.state, "settled")
                self.assertFalse(settled_job.cancellation_settlement.external_work_may_continue)
                self.assertEqual(settled_job.cancellation_settlement.settlement_reason, "mineru_callback_ignored_after_cancel")

                # 收敛后 ops-alerts 告警自动消失。
                alerts_after = client.get("/api/v1/health/ops-alerts", headers=admin_headers).json()["alerts"]
                self.assertNotIn("canceled_job_external_work_unsettled", [a["code"] for a in alerts_after])
