"""Batch 3A 定向回归测试：翻译批次防卡死、软超时闭环、预览 busy 重试、prefork 停机、唯一 task_id、周期扫尾与清理锁。"""

from __future__ import annotations

from datetime import timedelta
import logging
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from billiard.exceptions import SoftTimeLimitExceeded
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.domains.document_jobs import _failure_policy as failure_policy
from app.domains.document_jobs.execution import (
    CeleryDocumentJobTaskQueue,
    CeleryDocumentTranslationBatchTaskQueue,
    build_document_job_task_id,
    enqueue_with_task_id,
)
from app.domains.document_jobs.execution_support import DocumentJobLifecycle
from app.domains.document_jobs.models import (
    DocumentJobCallbackMessage,
    DocumentJobPreparedResult,
    DocumentJobRecord,
    DocumentJobStageLease,
    DocumentJobTranslationBatchRecord,
)
from app.domains.document_jobs.preview_state import PreviewRun, WordPreviewState
from app.domains.document_jobs.recovery import (
    PERIODIC_RECOVERY_SWEEP_LOCK_NAME,
    DocumentJobRecoveryService,
    is_periodic_recovery_sweep_active,
)
from app.domains.document_jobs.stage_lease import (
    StageLeaseGuard,
    cleanup_worker_shutdown_flag,
    is_worker_shutting_down,
    prepare_worker_shutdown_flag,
    request_worker_shutdown,
    reset_worker_shutdown_for_tests,
)
from app.domains.document_jobs.workflow import TranslationRootPlan
from app.domains.document_jobs.translation_execution._support import translation_batch_error_code
from app.domains.document_jobs.translation_execution.generation import TranslationGenerationCoordinator
from app.domains.document_jobs.translation_execution.provider_call import TranslationBatchRunner
from app.domains.files.cleanup_lock import (
    FILE_ORPHAN_RECONCILIATION_EXECUTE_LOCK_NAME,
    FILE_RETENTION_CLEANUP_EXECUTE_LOCK_NAME,
    FileRetentionCleanupLockService,
)
from app.domains.files.models import DocumentFileRecord
from app.domains.resources.models import utc_now
from app.domains.translation.document_ir_translator import (
    DocumentIRTranslationService,
    TranslationWorkerShutdownError,
)
from app.domains.translation.models import TranslationProviderRequest, TranslationTextItem
from app.main import build_runtime, create_app
from app.services.document_ir.models import DocumentIR, DocumentIRBlock, DocumentIRMetadata, DocumentIRPage
from app.workers.document_tasks import preview_busy_retry_countdown
from scripts.ops import reconcile_orphan_artifacts
from tests.test_fastapi_jobs_backend import build_auth_header, build_auth_users_json, build_test_runtime


def _make_runtime(tmp_dir: str, **overrides):
    settings = Settings(
        data_dir=tmp_dir,
        jobs_repository_backend=overrides.pop("jobs_repository_backend", "database"),
        document_jobs_worker_backend=overrides.pop("document_jobs_worker_backend", "disabled"),
        startup_recovery_mode=overrides.pop("startup_recovery_mode", "disabled"),
        auth_jwt_secret_key=overrides.pop("auth_jwt_secret_key", "test-secret-key-for-batch3a-signing-0123456789"),
        auth_internal_users_file="",
        auth_internal_users_json=overrides.pop("auth_internal_users_json", build_auth_users_json()),
        **overrides,
    )
    return build_runtime(settings, initialize=True)


def _make_root_plan(batch: DocumentJobTranslationBatchRecord) -> TranslationRootPlan:
    return TranslationRootPlan(
        batch_id=batch.id,
        job_id=batch.job_id,
        generation=batch.generation,
        job_retry_count=batch.job_retry_count,
        source_document_ir_file_id=batch.source_document_ir_file_id,
        language_pair=batch.language_pair,
        item_ids=tuple(batch.item_ids),
        item_count=batch.item_count,
        char_count=batch.char_count,
        page_start=batch.page_start,
        page_end=batch.page_end,
        split_level=batch.split_level,
        deterministic_batch_count=batch.deterministic_batch_count,
        provider_call_budget=batch.provider_call_budget,
        max_attempts=batch.max_attempts,
    )


def _make_job(
    job_id: str = "docjob_b3a_01",
    *,
    status: str = "running",
    stage: str = "translating",
    retry_count: int = 0,
    updated_at=None,
    timeout_at=None,
    dispatched_task_id: str | None = None,
    stage_lease: DocumentJobStageLease | None = None,
    stage_lease_sequence: int = 0,
    prepared_result: DocumentJobPreparedResult | None = None,
    word_preview_state: WordPreviewState | None = None,
) -> DocumentJobRecord:
    now = utc_now()
    return DocumentJobRecord(
        id=job_id,
        tenant_id="tenant_default",
        company_id="company_default",
        created_by="user_1",
        source_file_id="file_src_1",
        mode="en2zh_pdf_to_word",
        document_language="en",
        status=status,
        stage=stage,
        retry_count=retry_count,
        template_version_id="default@v1",
        term_version_id="en2zh@v1",
        source_document_ir_file_id="file_src_ir_1",
        document_ir_file_id="file_ir_1" if prepared_result is not None else None,
        prepared_result=prepared_result,
        word_preview_state=word_preview_state,
        stage_lease=stage_lease,
        stage_lease_sequence=stage_lease_sequence,
        dispatched_task_id=dispatched_task_id,
        timeout_at=timeout_at,
        created_at=updated_at or now,
        updated_at=updated_at or now,
    )


def _make_batch(
    batch_id: str = "tbatch_b3a_01",
    *,
    job_id: str = "docjob_b3a_01",
    generation: int = 0,
    status: str = "pending",
    attempt_count: int = 0,
    max_attempts: int = 2,
    lease_owner: str | None = None,
    lease_expires_at=None,
    dispatched_task_id: str | None = None,
    updated_at=None,
) -> DocumentJobTranslationBatchRecord:
    now = utc_now()
    return DocumentJobTranslationBatchRecord(
        id=batch_id,
        job_id=job_id,
        job_retry_count=generation,
        generation=generation,
        root_batch_id=batch_id,
        status=status,
        page_start=1,
        page_end=1,
        item_ids=["b1"],
        item_count=1,
        char_count=10,
        attempt_count=attempt_count,
        max_attempts=max_attempts,
        deterministic_batch_count=1,
        provider_call_budget=4,
        source_document_ir_file_id="file_src_ir_1",
        language_pair="en2zh",
        lease_owner=lease_owner,
        leased_at=now if lease_owner else None,
        lease_expires_at=lease_expires_at,
        dispatched_task_id=dispatched_task_id,
        created_at=updated_at or now,
        updated_at=updated_at or now,
    )


def _make_prepared_result(job_id: str = "docjob_b3a_01", generation: int = 0) -> DocumentJobPreparedResult:
    now = utc_now()
    docx_file = DocumentFileRecord(
        id="file_docx_1",
        tenant_id="tenant_default",
        company_id="company_default",
        created_by="user_1",
        job_id=job_id,
        file_type="generated_word",
        original_filename="out.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        size_bytes=128,
        checksum_sha256="sha256:" + "a" * 64,
        storage_provider="local_file",
        bucket="",
        object_key=f"jobs/{job_id}/out.docx",
        status="uploaded",
        expires_at=now + timedelta(days=7),
    )
    return DocumentJobPreparedResult(
        generation=generation,
        document_ir_file_id="file_ir_1",
        file=docx_file,
    )


def _make_preview_state(
    *,
    run_status: str = "running",
    artifact_stage: str | None = "registering",
    lease_expires_at=None,
    next_retry_at=None,
    run_deadline_at=None,
    retryable: bool = True,
) -> WordPreviewState:
    now = utc_now()
    run = PreviewRun(
        run_id="prun_01",
        request_fingerprint="sha256:" + "b" * 64,
        requested_by="system",
        reason_sha256="sha256:" + "c" * 64,
        status=run_status,
        attempt_count=1,
        max_attempts=3,
        next_retry_at=next_retry_at,
        run_deadline_at=run_deadline_at or (now + timedelta(minutes=5)),
        lease_token="ptok_01" if run_status == "running" else None,
        lease_expires_at=lease_expires_at,
        started_at=now,
        retryable=retryable,
        artifact_stage=artifact_stage,
    )
    return WordPreviewState(
        source_generation=0,
        source_result_file_id="file_docx_1",
        source_docx_sha256="sha256:" + "a" * 64,
        profile_id="default",
        profile_sha256="sha256:" + "d" * 64,
        revision=1,
        current_request_key="initial",
        max_runs_per_result=3,
        runs_by_request_key={"initial": run},
    )


class Batch3AConfigAndIsolationTests(unittest.TestCase):
    """验证 Batch 3A 配置护栏、Compose 停机配置与 recovery.py 零 FastAPI 依赖。"""

    def test_settings_validators_for_stale_queued_and_periodic_sweep(self):
        with self.assertRaises(ValidationError):
            Settings(translation_batch_queued_stale_seconds=10)
        with self.assertRaises(ValidationError):
            Settings(periodic_recovery_sweep_interval_seconds=5)

        disabled = Settings(
            translation_batch_queued_stale_seconds=0,
            periodic_recovery_sweep_interval_seconds=0,
        )
        self.assertEqual(disabled.translation_batch_queued_stale_seconds, 0)
        self.assertEqual(disabled.periodic_recovery_sweep_interval_seconds, 0)

    def test_recovery_module_does_not_import_fastapi(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, app.domains.document_jobs.recovery; assert 'fastapi' not in sys.modules",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_prod_compose_worker_sets_stop_grace_period(self):
        compose_text = Path("docker/prod/docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("stop_grace_period: ${MD2WORD_WORKER_STOP_GRACE_PERIOD:-120s}", compose_text)


class Batch3ATranslationResilienceTests(unittest.TestCase):
    """验证 R-P0-1 翻译批次 queued 入队回退、updated_at 刷新、滞留回收与软超时/停机收口。"""

    def tearDown(self) -> None:
        reset_worker_shutdown_for_tests()

    def test_enqueue_translation_batch_refreshes_updated_at_and_reclaims_only_truly_stale_queued(self):
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp, translation_batch_queued_stale_seconds=120)
            try:
                old_time = utc_now() - timedelta(seconds=300)
                job = _make_job(updated_at=old_time)
                runtime.document_job_repository.create_document_job(job)
                batch = _make_batch(status="pending", updated_at=old_time)
                runtime.document_job_translation_batch_repository.create_translation_batch(batch)

                plan = _make_root_plan(batch)
                queued = runtime.document_job_translation_batch_repository.enqueue_translation_batch(
                    batch.id,
                    expected_generation=0,
                    expected_attempt_count=0,
                    provider_call_budget=4,
                    expected_plans=(plan,),
                    dispatched_task_id="document-translation-batch-tbatch_b3a_01-a0-11223344",
                )
                self.assertIsNotNone(queued)
                assert queued is not None
                self.assertEqual(queued.status, "queued")
                self.assertEqual(queued.dispatched_task_id, "document-translation-batch-tbatch_b3a_01-a0-11223344")
                # 刚从 pending 排队超 300s 后入队时，updated_at 必须被刷新为当前时间。
                self.assertGreater(queued.updated_at, old_time + timedelta(seconds=200))

                class _StubPlanner:
                    def read_source(self, _job, _file_id):
                        return None, None

                    def build_expected_plans(self, _job, _ir):
                        return (plan,)

                deps = SimpleNamespace(
                    settings=runtime.settings,
                    job_repository=runtime.document_job_repository,
                    translation_batch_repository=runtime.document_job_translation_batch_repository,
                    translation_batch_task_queue=None,
                    lifecycle=DocumentJobLifecycle(
                        runtime.settings,
                        runtime.document_job_repository,
                        runtime.document_job_event_repository,
                        logging.getLogger("test"),
                    ),
                )
                coordinator = TranslationGenerationCoordinator(
                    deps,
                    planner=_StubPlanner(),
                    artifacts=SimpleNamespace(),
                )
                # 刚入队的批次不得被误回收。
                coordinator.reset_expired_leases(job, generation=0, trace_id="t-fresh")
                fresh_after = runtime.document_job_translation_batch_repository.get_translation_batch(batch.id)
                self.assertEqual(fresh_after.status, "queued")

                # 将该批次 updated_at 拨回 200s 前模拟真正滞留的 queued 批次。
                runtime.document_job_translation_batch_repository.update_translation_batch(
                    batch.id,
                    updated_at=utc_now() - timedelta(seconds=200),
                )
                coordinator.reset_expired_leases(job, generation=0, trace_id="t-stale")
                reclaimed = runtime.document_job_translation_batch_repository.get_translation_batch(batch.id)
                self.assertEqual(reclaimed.status, "pending")
                self.assertEqual(reclaimed.attempt_count, 0)
                self.assertIsNone(reclaimed.dispatched_task_id)
            finally:
                runtime.close()

    def test_enqueue_runnable_reverts_queued_without_raising_so_job_stays_running(self):
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp)
            try:
                job = _make_job(status="running", stage="translating")
                runtime.document_job_repository.create_document_job(job)
                batch = _make_batch(status="pending")
                runtime.document_job_translation_batch_repository.create_translation_batch(batch)
                plan = _make_root_plan(batch)

                class _FailingQueue:
                    def enqueue(self, batch_id: str, *, trace_id: str | None, task_id: str | None = None):
                        raise RuntimeError("redis connection refused")

                class _StubPlanner:
                    def read_source(self, _job, _file_id):
                        return None, None

                    def build_expected_plans(self, _job, _ir):
                        return (plan,)

                deps = SimpleNamespace(
                    settings=runtime.settings,
                    job_repository=runtime.document_job_repository,
                    translation_batch_repository=runtime.document_job_translation_batch_repository,
                    translation_batch_task_queue=_FailingQueue(),
                    document_ir_translation_service=None,
                    lifecycle=DocumentJobLifecycle(
                        runtime.settings,
                        runtime.document_job_repository,
                        runtime.document_job_event_repository,
                        logging.getLogger("test"),
                    ),
                )
                coordinator = TranslationGenerationCoordinator(
                    deps,
                    planner=_StubPlanner(),
                    artifacts=SimpleNamespace(),
                )
                # 不应向上抛异常，避免 installation.py 将整条任务写死为 failed。
                coordinator.enqueue_runnable(job, generation=0, trace_id="t-broker-down")

                stored_batch = runtime.document_job_translation_batch_repository.get_translation_batch(batch.id)
                stored_job = runtime.document_job_repository.get_document_job(job.id)
                self.assertEqual(stored_batch.status, "pending")
                self.assertEqual(stored_batch.attempt_count, 0)
                self.assertIsNone(stored_batch.dispatched_task_id)
                self.assertEqual(stored_job.status, "running")
                self.assertEqual(stored_job.stage, "translating")
            finally:
                runtime.close()

    def test_soft_time_limit_propagates_through_chunked_translator_and_error_code(self):
        self.assertEqual(translation_batch_error_code(SoftTimeLimitExceeded()), "translation_batch_timeout")
        self.assertEqual(
            translation_batch_error_code(TranslationWorkerShutdownError("shutdown")),
            "translation_batch_worker_shutting_down",
        )

        class _TimeoutProvider:
            def translate(self, _request: TranslationProviderRequest):
                raise SoftTimeLimitExceeded()

        translator = DocumentIRTranslationService(_TimeoutProvider())
        long_text = " ".join(
            f"Sentence {idx} describes typical datasheet electrical characteristics." for idx in range(25)
        )
        ir = DocumentIR(
            metadata=DocumentIRMetadata(
                job_id="docjob_chunk_01",
                source_file_id="file_src_chunk_1",
                document_language="en",
                source_filename="a.pdf",
                page_count=1,
            ),
            pages=[DocumentIRPage(index=1)],
            blocks=[
                DocumentIRBlock(
                    id="b1",
                    type="paragraph",
                    page=1,
                    order=0,
                    text=long_text,
                )
            ],
        )
        item = TranslationTextItem(id="block:b1:text", text=long_text)
        with self.assertRaises(SoftTimeLimitExceeded):
            translator.execute_single_item_chunked(
                ir,
                item,
                term_version=None,
                language_pair="en->zh",
                prompt=None,
                batch_id="tbatch_chunk_01",
                max_chars_per_request=240,
                force_chunk_limit=240,
                normalize_provider_error=True,
            )

        # 分片间停机检测必须抛出独立 TranslationWorkerShutdownError，绝不混入取消异常。
        with self.assertRaises(TranslationWorkerShutdownError):
            translator.execute_single_item_chunked(
                ir,
                item,
                term_version=None,
                language_pair="en->zh",
                prompt=None,
                batch_id="tbatch_chunk_01",
                max_chars_per_request=240,
                force_chunk_limit=240,
                normalize_provider_error=True,
                should_cancel=lambda: False,
                should_abort=lambda: True,
            )

    def test_provider_call_soft_timeout_and_shutdown_release_lease_properly(self):
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp)
            try:
                job = _make_job(status="running", stage="translating")
                runtime.document_job_repository.create_document_job(job)
                batch = _make_batch(status="queued", attempt_count=0)
                runtime.document_job_translation_batch_repository.create_translation_batch(batch)
                plan = _make_root_plan(batch)

                class _TimeoutProvider:
                    def translate(self, _request):
                        raise SoftTimeLimitExceeded()

                class _StubTranslationService:
                    provider = _TimeoutProvider()

                    def extract_translation_items(self, _ir):
                        return (), [TranslationTextItem(id="b1", text="hello")]

                    def needs_single_item_split(self, _ir, _item, *, max_chars):
                        return False

                    def build_provider_request(self, *_args, **_kwargs):
                        return SimpleNamespace(
                            request=SimpleNamespace(),
                            table_context_summary=None,
                            source_items=(),
                            encoded_batch=SimpleNamespace(),
                        )

                captured_errors = []

                class _StubFailures:
                    def handle_failure(self, claimed, _job, *, error, **_kwargs):
                        captured_errors.append(error)
                        return runtime.document_job_translation_batch_repository.update_translation_batch(
                            claimed.id,
                            status="failed",
                            error_code=translation_batch_error_code(error),
                            retryable=True,
                            lease_owner=None,
                            leased_at=None,
                            lease_expires_at=None,
                        )

                class _StubPlanner:
                    def read_source(self, _job, _file_id):
                        return SimpleNamespace(id="file_src_ir_1"), SimpleNamespace()

                    def build_expected_plans(self, _job, _ir):
                        return (plan,)

                    def resolve_term_version(self, _job):
                        return None

                    def profile_for_job(self, _job, *, language_pair):
                        return None

                    def profile_batch_limits(self, _profile):
                        return (10, 4000)

                class _StubBinder:
                    def binding(self, *_args, **_kwargs):
                        return SimpleNamespace()

                deps = SimpleNamespace(
                    settings=runtime.settings,
                    job_repository=runtime.document_job_repository,
                    translation_batch_repository=runtime.document_job_translation_batch_repository,
                    document_ir_translation_service=_StubTranslationService(),
                    translation_audit_service=None,
                    lifecycle=DocumentJobLifecycle(
                        runtime.settings,
                        runtime.document_job_repository,
                        runtime.document_job_event_repository,
                        logging.getLogger("test"),
                    ),
                )
                coordinator = TranslationGenerationCoordinator(
                    deps,
                    planner=_StubPlanner(),
                    artifacts=SimpleNamespace(),
                )
                runner = TranslationBatchRunner(
                    deps,
                    planner=_StubPlanner(),
                    binder=_StubBinder(),
                    artifacts=SimpleNamespace(),
                    generation=coordinator,
                    failures=_StubFailures(),
                )
                failed = runner.run(batch.id, trace_id="t-soft-timeout")
                self.assertEqual(len(captured_errors), 1)
                self.assertIsInstance(captured_errors[0], SoftTimeLimitExceeded)
                self.assertEqual(failed.status, "failed")
                self.assertEqual(failed.error_code, "translation_batch_timeout")
                self.assertIsNone(failed.lease_owner)

                # 场景 2：Worker 停机在 claim 前将 queued 原子回退为 pending，避免 Celery ACK 吞掉消息滞留。
                batch2 = _make_batch(
                    batch_id="tbatch_b3a_02",
                    status="queued",
                    attempt_count=0,
                    dispatched_task_id="document-translation-batch-tbatch_b3a_02-a0-12345678",
                )
                runtime.document_job_translation_batch_repository.create_translation_batch(batch2)
                request_worker_shutdown()
                skipped = runner.run(batch2.id, trace_id="t-shutdown-skip")
                self.assertEqual(skipped.status, "pending")
                self.assertEqual(skipped.attempt_count, 0)
                self.assertIsNone(skipped.dispatched_task_id)

                # 场景 3：ABA CAS 保护 — 批次被重投为新 task_id 与新鲜 updated_at 后，旧快照回退/回收必须被拒绝。
                reset_worker_shutdown_for_tests()
                fresh_tid = "document-translation-batch-tbatch_b3a_02-a0-new99999"
                runtime.document_job_translation_batch_repository.update_translation_batch(
                    batch2.id,
                    status="queued",
                    dispatched_task_id=fresh_tid,
                    updated_at=utc_now(),
                )
                aba_rejected = runtime.document_job_translation_batch_repository.update_translation_batch_if_current(
                    batch2.id,
                    allowed_statuses={"queued"},
                    expected_generation=0,
                    expected_attempt_count=0,
                    expected_dispatched_task_id="document-translation-batch-tbatch_b3a_02-a0-old00000",
                    require_updated_before=utc_now() - timedelta(seconds=120),
                    status="pending",
                    dispatched_task_id=None,
                )
                self.assertIsNone(aba_rejected)
                still_fresh = runtime.document_job_translation_batch_repository.get_translation_batch(batch2.id)
                self.assertEqual(still_fresh.status, "queued")
                self.assertEqual(still_fresh.dispatched_task_id, fresh_tid)
            finally:
                runtime.close()

    def test_provider_call_shutdown_concurrent_cancel_settles_and_chunk0_shutdown_preserves_attempt(self):
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp)
            try:
                # 场景 A：claim 后尚未调 Provider 且并发收到 cancel + shutdown，必须优先完成取消对账。
                job = _make_job("docjob_b3a_sc", status="running", stage="translating")
                runtime.document_job_repository.create_document_job(job)
                batch = _make_batch("tbatch_b3a_sc", job_id=job.id, status="queued", attempt_count=0)
                runtime.document_job_translation_batch_repository.create_translation_batch(batch)
                plan = _make_root_plan(batch)

                class _CancelAndShutdownService:
                    provider = SimpleNamespace()

                    def extract_translation_items(self, _ir):
                        return (), [TranslationTextItem(id="b1", text="hello")]

                    def needs_single_item_split(self, _ir, _item, *, max_chars):
                        # 在 claim 完成后、provider 调用前同时模拟用户取消与 Worker 停机。
                        runtime.document_job_repository.update_document_job(
                            job.id,
                            status="canceled",
                            stage="canceled",
                            canceled_at=utc_now(),
                        )
                        request_worker_shutdown()
                        return False

                class _StubPlanner:
                    def read_source(self, _job, _file_id):
                        return SimpleNamespace(id="file_src_ir_1"), SimpleNamespace()

                    def build_expected_plans(self, _job, _ir):
                        return (plan,)

                    def resolve_term_version(self, _job):
                        return None

                    def profile_for_job(self, _job, *, language_pair):
                        return None

                    def profile_batch_limits(self, _profile):
                        return (10, 4000)

                deps = SimpleNamespace(
                    settings=runtime.settings,
                    job_repository=runtime.document_job_repository,
                    translation_batch_repository=runtime.document_job_translation_batch_repository,
                    document_ir_translation_service=_CancelAndShutdownService(),
                    translation_audit_service=None,
                    lifecycle=DocumentJobLifecycle(
                        runtime.settings,
                        runtime.document_job_repository,
                        runtime.document_job_event_repository,
                        logging.getLogger("test"),
                    ),
                )
                coordinator = TranslationGenerationCoordinator(
                    deps,
                    planner=_StubPlanner(),
                    artifacts=SimpleNamespace(),
                )
                runner = TranslationBatchRunner(
                    deps,
                    planner=_StubPlanner(),
                    binder=SimpleNamespace(binding=lambda *_a, **_k: SimpleNamespace()),
                    artifacts=SimpleNamespace(),
                    generation=coordinator,
                    failures=SimpleNamespace(handle_failure=lambda *_a, **_k: self.fail("取消态不应走失败路径")),
                )
                canceled = runner.run(batch.id, trace_id="t-cancel-shutdown")
                self.assertEqual(canceled.status, "canceled")

                # 场景 B：分片路径 chunk 0 前命中 should_abort() 不应误扣 attempt_count。
                reset_worker_shutdown_for_tests()
                job2 = _make_job("docjob_b3a_c0", status="running", stage="translating")
                runtime.document_job_repository.create_document_job(job2)
                batch2 = _make_batch("tbatch_b3a_c0", job_id=job2.id, status="queued", attempt_count=1, max_attempts=2)
                runtime.document_job_translation_batch_repository.create_translation_batch(batch2)
                plan2 = _make_root_plan(batch2)

                class _Chunk0AbortService:
                    provider = SimpleNamespace()

                    def extract_translation_items(self, _ir):
                        return (), [TranslationTextItem(id="b1", text="hello")]

                    def needs_single_item_split(self, _ir, _item, *, max_chars):
                        return True

                    def execute_single_item_chunked(self, *_args, **_kwargs):
                        raise TranslationWorkerShutdownError("chunk0 abort", provider_called=False)

                deps2 = SimpleNamespace(
                    settings=runtime.settings,
                    job_repository=runtime.document_job_repository,
                    translation_batch_repository=runtime.document_job_translation_batch_repository,
                    document_ir_translation_service=_Chunk0AbortService(),
                    translation_audit_service=None,
                    lifecycle=deps.lifecycle,
                )
                planner2 = SimpleNamespace(
                    read_source=lambda _j, _f: (SimpleNamespace(id="file_src_ir_1"), SimpleNamespace()),
                    build_expected_plans=lambda _j, _ir: (plan2,),
                    resolve_term_version=lambda _j: None,
                    profile_for_job=lambda _j, *, language_pair: None,
                    profile_batch_limits=lambda _p: (10, 4000),
                )
                runner2 = TranslationBatchRunner(
                    deps2,
                    planner=planner2,
                    binder=SimpleNamespace(binding=lambda *_a, **_k: SimpleNamespace()),
                    artifacts=SimpleNamespace(),
                    generation=TranslationGenerationCoordinator(deps2, planner=planner2, artifacts=SimpleNamespace()),
                    failures=SimpleNamespace(handle_failure=lambda *_a, **_k: self.fail("未调用 Provider 不应扣尝试次数")),
                )
                released = runner2.run(batch2.id, trace_id="t-chunk0-abort")
                self.assertEqual(released.status, "pending")
                self.assertEqual(released.attempt_count, 1)
                self.assertIsNone(released.lease_owner)
            finally:
                runtime.close()


class Batch3APreviewBusyTimeoutShutdownAndTaskIdTests(unittest.TestCase):
    """验证 R-P0-2 预览 busy 重试与 R-P0-3 跨进程停机、软超时租约防误杀及唯一 task_id。"""

    def tearDown(self) -> None:
        reset_worker_shutdown_for_tests()

    def test_preview_busy_retry_countdown_covers_running_and_next_retry_after_many_polls(self):
        settings = Settings(document_job_stage_lease_retry_max_delay_seconds=30)
        now = utc_now()
        prepared = _make_prepared_result()

        # 类型 A：running(registering) 活跃预览租约，且历经 20 次 MinerU 轮询后仍可续投。
        state_running = _make_preview_state(
            run_status="running",
            artifact_stage="registering",
            lease_expires_at=now + timedelta(seconds=12),
        )
        job_running = _make_job(
            status="running",
            stage="uploading",
            timeout_at=now + timedelta(minutes=10),
            prepared_result=prepared,
            word_preview_state=state_running,
        )
        delay_running = preview_busy_retry_countdown(settings, job_running, now=now, current_retries=20)
        self.assertEqual(delay_running, 13)

        # 类型 B：pending/failed(retryable=True) + next_retry_at > now 退避等待态；非重试 failed 返回 None。
        state_retry_wait = _make_preview_state(
            run_status="failed",
            artifact_stage="not_started",
            lease_expires_at=None,
            next_retry_at=now + timedelta(seconds=8),
            retryable=True,
        )
        job_retry_wait = _make_job(
            status="running",
            stage="uploading",
            timeout_at=now + timedelta(minutes=10),
            prepared_result=prepared,
            word_preview_state=state_retry_wait,
        )
        delay_wait = preview_busy_retry_countdown(settings, job_retry_wait, now=now, current_retries=25)
        self.assertEqual(delay_wait, 9)

        state_non_retryable = _make_preview_state(
            run_status="failed",
            artifact_stage="not_started",
            lease_expires_at=None,
            next_retry_at=now + timedelta(seconds=8),
            retryable=False,
        )
        job_non_retryable = _make_job(
            status="running",
            stage="uploading",
            timeout_at=now + timedelta(minutes=10),
            prepared_result=prepared,
            word_preview_state=state_non_retryable,
        )
        self.assertIsNone(preview_busy_retry_countdown(settings, job_non_retryable, now=now))

        # 已超 job.timeout_at 时停止续投。
        job_expired = _make_job(
            status="running",
            stage="uploading",
            timeout_at=now - timedelta(seconds=1),
            prepared_result=prepared,
            word_preview_state=state_running,
        )
        self.assertIsNone(preview_busy_retry_countdown(settings, job_expired, now=now))

    def test_prefork_shutdown_flag_file_signals_child_and_stage_lease_guard(self):
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp)
            try:
                job = _make_job(status="running", stage="rendering")
                runtime.document_job_repository.create_document_job(job)
                flag_path = prepare_worker_shutdown_flag()
                self.assertFalse(is_worker_shutting_down())

                with StageLeaseGuard(
                    runtime.document_job_repository,
                    job,
                    allowed_stages={"rendering"},
                    subphase="rendering",
                    ttl_seconds=90,
                    renew_interval_seconds=0,
                ) as guard:
                    self.assertTrue(guard.acquired)
                    self.assertFalse(guard.should_abort())
                    # 模拟 MainProcess 落盘标记文件，而 prefork 子进程内存中 Event 未置位。
                    flag_path.write_text("shutting_down\n", encoding="utf-8")
                    self.assertTrue(is_worker_shutting_down())
                    self.assertTrue(guard.should_abort())

                # 退出 StageLeaseGuard 后租约已主动释放，允许健康副本秒级接管。
                after = runtime.document_job_repository.get_document_job(job.id)
                self.assertIsNone(after.stage_lease)
                cleanup_worker_shutdown_flag()
                self.assertFalse(flag_path.exists())
                self.assertFalse(is_worker_shutting_down())
            finally:
                runtime.close()

    def test_mark_timed_out_respects_stage_lease_token_and_failure_policy_maps_soft_timeout(self):
        self.assertEqual(
            failure_policy.render_failure(SoftTimeLimitExceeded(), "rendering", validating_legacy=False),
            ("rendering", "document_job_timeout", None),
        )
        self.assertEqual(
            failure_policy.stage_attempt_failure(SoftTimeLimitExceeded(), "ir_converting")[:2],
            ("ir_converting", "document_job_timeout"),
        )

        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp)
            try:
                now = utc_now()
                active_lease = DocumentJobStageLease(
                    generation=0,
                    stage="rendering",
                    subphase="rendering",
                    lease_owner="worker-new",
                    lease_token="stl_new_token",
                    fencing_token=2,
                    acquired_at=now,
                    heartbeat_at=now,
                    expires_at=now + timedelta(seconds=90),
                )
                job = _make_job(
                    status="running",
                    stage="rendering",
                    stage_lease=active_lease,
                    stage_lease_sequence=2,
                )
                runtime.document_job_repository.create_document_job(job)
                lifecycle = DocumentJobLifecycle(
                    runtime.settings,
                    runtime.document_job_repository,
                    runtime.document_job_event_repository,
                    logging.getLogger("test"),
                )

                # 陈旧失租 Worker 持旧 token 触发软超时，绝不能误杀新 Worker 正在执行的任务。
                rejected = lifecycle.mark_timed_out(
                    job,
                    trace_id="t-stale-worker",
                    expected_stage_lease_token="stl_old_token",
                )
                self.assertEqual(rejected.status, "running")
                self.assertEqual(rejected.stage_lease.lease_token, "stl_new_token")

                # 合法持锁 Worker 触发软超时则准确收口为 document_job_timeout。
                timed_out = lifecycle.mark_timed_out(
                    job,
                    trace_id="t-owner-worker",
                    expected_stage_lease_token="stl_new_token",
                )
                self.assertEqual(timed_out.status, "failed")
                self.assertEqual(timed_out.error_code, "document_job_timeout")
            finally:
                runtime.close()

    def test_unique_task_id_dispatch_and_legacy_stub_compatibility(self):
        tid_g0 = build_document_job_task_id("docjob_1", generation=0)
        tid_g1 = build_document_job_task_id("docjob_1", generation=1)
        self.assertNotEqual(tid_g0, tid_g1)
        self.assertTrue(tid_g0.startswith("document-job-docjob_1-g0-"))
        self.assertTrue(tid_g1.startswith("document-job-docjob_1-g1-"))

        captured = []

        class _LegacyStubQueue:
            def enqueue(self, job_id: str, *, trace_id: str | None = None):
                captured.append((job_id, trace_id))
                return f"stub:{job_id}"

        res = enqueue_with_task_id(
            _LegacyStubQueue(),
            "docjob_1",
            trace_id="tr_1",
            run_inline=False,
            task_id=tid_g0,
        )
        self.assertEqual(res, "stub:docjob_1")
        self.assertEqual(captured, [("docjob_1", "tr_1")])

        # 验证 Celery 队列 adapter 使用传入的唯一 task_id 而非静态 ID。
        sent_task_ids = []

        class _FakeCeleryApp:
            def send_task(self, _name, *, args, kwargs, queue, task_id):
                sent_task_ids.append(task_id)
                return SimpleNamespace(id=task_id)

        settings = Settings()
        job_q = CeleryDocumentJobTaskQueue(settings)
        batch_q = CeleryDocumentTranslationBatchTaskQueue(settings)
        with patch.object(job_q, "_get_celery_app", return_value=_FakeCeleryApp()), patch.object(
            batch_q, "_get_celery_app", return_value=_FakeCeleryApp()
        ):
            r1 = job_q.enqueue("docjob_1", trace_id="tr", task_id=tid_g0)
            r2 = job_q.enqueue("docjob_1", trace_id="tr", task_id=tid_g1)
            rb = batch_q.enqueue("tbatch_1", trace_id="tr")
        self.assertEqual(r1, tid_g0)
        self.assertEqual(r2, tid_g1)
        self.assertTrue(rb.startswith("document-translation-batch-tbatch_1-a0-"))
        self.assertEqual(sent_task_ids[:2], [tid_g0, tid_g1])


class Batch3APeriodicSweeperTests(unittest.TestCase):
    """验证集群锁保护的低频周期扫尾：各类滞留自愈、集群互斥、防风暴节流与健康观测。"""

    def test_periodic_sweep_recovers_stalled_jobs_skips_active_leases_and_throttles_repeats(self):
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                periodic_recovery_sweep_enabled=True,
                periodic_recovery_sweep_interval_seconds=60,
                periodic_recovery_sweep_cooldown_seconds=0,
                periodic_recovery_sweep_queued_grace_seconds=60,
                translation_batch_queued_stale_seconds=120,
            )
            try:
                enqueued: list[tuple[str, str | None]] = []

                class _CaptureQueue:
                    def enqueue(self, job_id: str, *, trace_id: str | None = None, run_inline: bool = False, task_id: str | None = None):
                        enqueued.append((job_id, task_id))
                        return task_id or f"q:{job_id}"

                now = utc_now()
                # 1. 超宽限 queued 任务 -> 应补投
                job_queued = _make_job(
                    "docjob_sw_queued",
                    status="queued",
                    stage="uploaded",
                    updated_at=now - timedelta(seconds=120),
                )
                # 2. <600s 但存在滞留 queued 翻译批次的 translating 任务 -> 应补投
                job_translating = _make_job(
                    "docjob_sw_trans",
                    status="running",
                    stage="translating",
                    updated_at=now - timedelta(seconds=180),
                )
                stale_batch = _make_batch(
                    "tbatch_sw_stale",
                    job_id="docjob_sw_trans",
                    status="queued",
                    updated_at=now - timedelta(seconds=180),
                )
                # 3. <600s 但预览租约已过期的 uploading 任务 -> 应补投
                job_preview_expired = _make_job(
                    "docjob_sw_prev",
                    status="running",
                    stage="uploading",
                    updated_at=now - timedelta(seconds=100),
                    prepared_result=_make_prepared_result("docjob_sw_prev"),
                    word_preview_state=_make_preview_state(
                        run_status="running",
                        lease_expires_at=now - timedelta(seconds=10),
                    ),
                )
                # 4. 持有活跃 stage_lease 的正常执行任务 -> 必须跳过
                active_lease = DocumentJobStageLease(
                    generation=0,
                    stage="rendering",
                    subphase="rendering",
                    lease_owner="worker-healthy",
                    lease_token="stl_healthy",
                    fencing_token=1,
                    acquired_at=now,
                    heartbeat_at=now,
                    expires_at=now + timedelta(seconds=90),
                )
                job_active = _make_job(
                    "docjob_sw_active",
                    status="running",
                    stage="rendering",
                    updated_at=now - timedelta(seconds=900),
                    stage_lease=active_lease,
                    stage_lease_sequence=1,
                )
                # 5. 终态任务残留 pending callback -> 应忽略清理
                job_terminal = _make_job(
                    "docjob_sw_done",
                    status="failed",
                    stage="failed",
                    updated_at=now - timedelta(seconds=300),
                )
                callback_msg = DocumentJobCallbackMessage(
                    id="cb_sw_01",
                    job_id="docjob_sw_done",
                    status="pending",
                    dedupe_key="dedupe_sw_01",
                )

                for j in (job_queued, job_translating, job_preview_expired, job_active, job_terminal):
                    runtime.document_job_repository.create_document_job(j)
                runtime.document_job_translation_batch_repository.create_translation_batch(stale_batch)
                runtime.document_job_callback_message_store.put_or_get_callback_message(callback_msg)

                recovery = DocumentJobRecoveryService(
                    runtime.settings,
                    runtime.document_job_repository,
                    runtime.document_job_event_repository,
                    runtime.document_job_callback_message_store,
                    _CaptureQueue(),
                    translation_batch_repository=runtime.document_job_translation_batch_repository,
                    coordination_lock_repository=runtime.file_retention_cleanup_lock_repository,
                )

                # 第一轮扫尾：精确命中 3 个滞留活跃任务 + 1 个终态回调，跳过活跃持锁任务，且绝不覆写 job.updated_at。
                orig_queued_updated_at = job_queued.updated_at
                r1 = recovery.run_periodic_recovery_sweep(trace_id="sweep-1")
                self.assertIsNone(r1.skipped_reason)
                self.assertEqual(r1.queued_jobs, 3)
                self.assertEqual(r1.ignored_callback_messages, 1)
                enqueued_ids = {jid for jid, _tid in enqueued}
                self.assertEqual(enqueued_ids, {"docjob_sw_queued", "docjob_sw_trans", "docjob_sw_prev"})
                self.assertNotIn("docjob_sw_active", enqueued_ids)
                self.assertTrue(all(tid and "-sweep-" in tid for _jid, tid in enqueued))
                refreshed_queued = runtime.document_job_repository.get_document_job("docjob_sw_queued")
                self.assertEqual(refreshed_queued.updated_at, orig_queued_updated_at)

                # 立即运行第二轮扫尾（cooldown=0）：因 dispatched_task_id 编码 -sweep-<epoch>-，不得重复补投风暴。
                enqueued.clear()
                r2 = recovery.run_periodic_recovery_sweep(trace_id="sweep-2")
                self.assertIsNone(r2.skipped_reason)
                self.assertEqual(r2.queued_jobs, 0)
                self.assertEqual(enqueued, [])

                # 反饿死验证：即使前方存在 >= max_jobs 个更老的健康持锁任务，后续滞留任务仍被发现补投。
                runtime.settings.periodic_recovery_sweep_max_jobs_per_run = 1
                job_queued_late = _make_job(
                    "docjob_sw_late",
                    status="queued",
                    stage="uploaded",
                    updated_at=now - timedelta(seconds=90),
                )
                runtime.document_job_repository.create_document_job(job_queued_late)
                r_starve = recovery.run_periodic_recovery_sweep(trace_id="sweep-starve")
                self.assertEqual(r_starve.queued_jobs, 1)
                self.assertEqual({jid for jid, _tid in enqueued}, {"docjob_sw_late"})

                # 入队失败时必须回退 -sweep- 标记，避免错误节流毒化下轮扫尾。
                job_fail_enq = _make_job(
                    "docjob_sw_failq",
                    status="queued",
                    stage="uploaded",
                    updated_at=now - timedelta(seconds=120),
                )
                runtime.document_job_repository.create_document_job(job_fail_enq)

                class _BoomQueue:
                    def enqueue(self, *_args, **_kwargs):
                        raise RuntimeError("redis down")

                recovery_boom = DocumentJobRecoveryService(
                    runtime.settings,
                    runtime.document_job_repository,
                    runtime.document_job_event_repository,
                    runtime.document_job_callback_message_store,
                    _BoomQueue(),
                    translation_batch_repository=runtime.document_job_translation_batch_repository,
                    coordination_lock_repository=runtime.file_retention_cleanup_lock_repository,
                )
                r_boom = recovery_boom.run_periodic_recovery_sweep(trace_id="sweep-boom")
                self.assertEqual(r_boom.failed_jobs, 1)
                after_boom = runtime.document_job_repository.get_document_job("docjob_sw_failq")
                self.assertIsNone(after_boom.dispatched_task_id)

                # 集群锁已被其他副本持有时应跳过。
                lock_svc = FileRetentionCleanupLockService(
                    runtime.file_retention_cleanup_lock_repository,
                    lock_name=PERIODIC_RECOVERY_SWEEP_LOCK_NAME,
                )
                held = lock_svc.acquire(owner_id="peer-api-replica", ttl_seconds=120)
                try:
                    r3 = recovery.run_periodic_recovery_sweep(trace_id="sweep-3")
                    self.assertEqual(r3.skipped_reason, "periodic_recovery_lock_held")
                finally:
                    lock_svc.release(owner_id=held.owner_id, fencing_token=held.fencing_token)

                # stop_event 已置位时协作跳过。
                stopped = Event()
                stopped.set()
                r4 = recovery.run_periodic_recovery_sweep(trace_id="sweep-4", stop_event=stopped)
                self.assertEqual(r4.skipped_reason, "periodic_recovery_aborted_on_shutdown")

                # 健康检查透出 periodic_recovery_sweep 快照且与真实启停口径一致。
                runtime.health_service.periodic_recovery_tracker = recovery.periodic_recovery_tracker
                checks = runtime.health_service.build_dependency_checks()
                self.assertIn("periodic_recovery_sweep", checks)
                self.assertFalse(checks["periodic_recovery_sweep_enabled"])
                self.assertTrue(
                    is_periodic_recovery_sweep_active(
                        Settings(
                            document_jobs_worker_backend="celery",
                            startup_recovery_mode="background",
                            periodic_recovery_sweep_enabled=True,
                            periodic_recovery_sweep_interval_seconds=60,
                        )
                    )
                )
            finally:
                runtime.close()


class Batch3ACleanupAndOrphanLocksTests(unittest.TestCase):
    """验证 R-P1-2a 保留清理写路由互斥锁、409 不覆写并发 run_id 历史、以及孤儿对账 API/CLI 互斥。"""

    def test_retention_execute_routes_share_lock_and_409_preserves_history(self):
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                auth_jwt_secret_key="test-secret-key-for-batch3a-signing-0123456789",
            )
            app = create_app(runtime)
            try:
                with TestClient(app) as client:
                    admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                    # 先预占 file_retention_cleanup:execute 锁模拟并发清理进行中。
                    lock_svc = FileRetentionCleanupLockService(
                        runtime.file_retention_cleanup_lock_repository,
                        lock_name=FILE_RETENTION_CLEANUP_EXECUTE_LOCK_NAME,
                    )
                    held = lock_svc.acquire(owner_id="other-admin-worker", ttl_seconds=300)
                    try:
                        resp_mark = client.post("/api/v1/files/retention/mark-expired", headers=admin_headers)
                        self.assertEqual(resp_mark.status_code, 409, resp_mark.text)

                        resp_del = client.post(
                            "/api/v1/files/retention/delete-expired",
                            headers=admin_headers,
                            json={
                                "file_ids": ["file_nonexistent"],
                                "reason": "concurrent test",
                                "confirmation": "DELETE EXPIRED FILES",
                            },
                        )
                        self.assertEqual(resp_del.status_code, 409, resp_del.text)

                        # 先创建一条 preview 历史，再在锁被占期间调用 execute，确认 409 不篡改历史状态。
                        preview_resp = client.post(
                            "/api/v1/files/retention/cleanup-runs/preview",
                            headers=admin_headers,
                            json={"file_ids": ["file_b3a_preview_01"], "max_files": 10},
                        )
                        self.assertEqual(preview_resp.status_code, 200, preview_resp.text)
                        preview_body = preview_resp.json()
                        run_id = preview_body["run_id"]
                        before_hist = runtime.file_retention_cleanup_run_history_repository.get_run(run_id)
                        self.assertIsNotNone(before_hist)

                        exec_resp = client.post(
                            "/api/v1/files/retention/cleanup-runs/execute",
                            headers=admin_headers,
                            json={
                                "run_id": run_id,
                                "file_ids": ["file_b3a_preview_01"],
                                "max_files": 10,
                                "preview_hash": preview_body["preview_hash"],
                                "reason": "concurrent execute test",
                                "confirmation": "EXECUTE FILE RETENTION CLEANUP RUN",
                            },
                        )
                        self.assertEqual(exec_resp.status_code, 409, exec_resp.text)
                        after_hist = runtime.file_retention_cleanup_run_history_repository.get_run(run_id)
                        self.assertEqual(after_hist.status, before_hist.status)
                    finally:
                        lock_svc.release(owner_id=held.owner_id, fencing_token=held.fencing_token)

                    # 释放锁后 mark-expired 正常返回 200 且自动释放锁。
                    ok_mark = client.post("/api/v1/files/retention/mark-expired", headers=admin_headers)
                    self.assertEqual(ok_mark.status_code, 200, ok_mark.text)
                    self.assertEqual(lock_svc.get_status().effective_status, "released")
            finally:
                runtime.close()

    def test_orphan_reconcile_api_and_cli_share_execute_lock_while_dry_run_stays_unblocked(self):
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp)
            app = create_app(runtime)
            try:
                with TestClient(app) as client:
                    admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                    lock_svc = FileRetentionCleanupLockService(
                        runtime.file_retention_cleanup_lock_repository,
                        lock_name=FILE_ORPHAN_RECONCILIATION_EXECUTE_LOCK_NAME,
                    )
                    held = lock_svc.acquire(owner_id="peer-orphan-job", ttl_seconds=300)
                    try:
                        # dry_run=True 保持只读不阻塞。
                        dry_resp = client.post(
                            "/api/v1/files/orphans/reconcile",
                            headers=admin_headers,
                            json={"dry_run": True},
                        )
                        self.assertEqual(dry_resp.status_code, 200, dry_resp.text)
                        preview_hash = dry_resp.json()["preview_hash"]

                        # dry_run=False 遇锁冲突返回 409。
                        exec_resp = client.post(
                            "/api/v1/files/orphans/reconcile",
                            headers=admin_headers,
                            json={
                                "dry_run": False,
                                "preview_hash": preview_hash,
                                "reason": "concurrent orphan test",
                                "confirmation": "RECONCILE ORPHAN ARTIFACTS",
                            },
                        )
                        self.assertEqual(exec_resp.status_code, 409, exec_resp.text)

                        # CLI --execute 共用同一锁名冲突返回退出码 2。
                        with patch.dict(
                            os.environ,
                            {
                                "JOBS_REPOSITORY_BACKEND": "database",
                                "DOCUMENT_JOBS_WORKER_BACKEND": "disabled",
                                "STARTUP_RECOVERY_MODE": "disabled",
                            },
                            clear=False,
                        ):
                            cli_rc = reconcile_orphan_artifacts.main(
                                [
                                    "--execute",
                                    "--data-dir",
                                    tmp,
                                    "--preview-hash",
                                    preview_hash,
                                    "--reason",
                                    "cli concurrent test",
                                    "--confirmation",
                                    "RECONCILE ORPHAN ARTIFACTS",
                                    "--json",
                                ]
                            )
                        self.assertEqual(cli_rc, 2)
                    finally:
                        lock_svc.release(owner_id=held.owner_id, fencing_token=held.fencing_token)
            finally:
                runtime.close()


if __name__ == "__main__":
    unittest.main()
