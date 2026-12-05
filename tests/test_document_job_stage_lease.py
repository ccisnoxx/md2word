"""验证第二批 B：DocumentJob 主任务阶段租约、全链路 Fencing、Callback 防毒化、Celery 防饿死与 R3 候选复用。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import logging
from pathlib import Path
import tempfile
from threading import Barrier, Event, current_thread
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.startup_guard import build_sanitized_startup_config_summary
from app.domains.document_jobs.callback_state import (
    claim_callback_message_state,
    release_callback_message_lease_state,
)
from app.domains.document_jobs.execution import DocumentJobExecutionService
from app.domains.document_jobs.models import (
    DocumentJobCallbackMessage,
    DocumentJobRecord,
    DocumentJobStageLease,
)
from app.domains.document_jobs.new_generation import (
    GENERATION_REQUESTS_ENVELOPE,
    NewGenerationSubmission,
    accept_new_generation,
)
from app.domains.document_jobs.recovery import DocumentJobRecoveryService
from app.domains.document_jobs.render_execution import build_result_artifact_identity_key
from app.domains.document_jobs.result_state import patched_job, prepare_result, retry_job
from app.domains.document_jobs.review import digest, observed_review_source
from app.domains.document_jobs.stage_lease import (
    StageLeaseGuard,
    claim_stage_lease,
    has_active_stage_lease,
    release_stage_lease,
    renew_stage_lease,
)
from app.domains.files.models import DocumentFileRecord
from app.domains.resources.models import utc_now
from app.infrastructure.persistence import (
    build_file_persistence_adapters,
    build_mysql_persistence_adapters,
    build_sqlite_persistence_adapters,
)
from app.main import create_app
from app.workers.document_tasks import (
    run_document_job,
    stage_lease_retry_countdown,
)
from tests import test_database_job_repository as persistence
from tests import test_document_job_execution_stages as stages
from tests import test_document_job_result_persistence as result_persistence
from tests import test_fastapi_jobs_backend as fixtures


class _SimulatedCrash(BaseException):
    """模拟进程硬退出，触发 StageLeaseGuard 上下文退出但不进入业务 except 失败收口。"""


def _make_job(
    job_id: str = "job_sl_001",
    *,
    status: str = "running",
    stage: str = "parsing",
    retry_count: int = 0,
    document_ir_file_id: str | None = None,
    mineru_batch_id: str | None = None,
    mineru_data_id: str | None = None,
    timeout_at: datetime | None = None,
    with_timeout: bool = True,
    stage_lease: DocumentJobStageLease | None = None,
    stage_lease_sequence: int = 0,
    updated_at: datetime | None = None,
) -> DocumentJobRecord:
    now = updated_at or utc_now()
    resolved_timeout = (
        timeout_at
        if timeout_at is not None
        else (now + timedelta(minutes=20) if with_timeout and status in {"queued", "running"} else None)
    )
    return DocumentJobRecord(
        id=job_id,
        tenant_id="tenant_default",
        company_id="company_default",
        created_by="user_operator",
        source_file_id=f"file_src_{job_id}",
        mode="direct_pdf_to_word",
        template_version_id="default@1",
        status=status,
        stage=stage,
        progress=15,
        retry_count=retry_count,
        document_ir_file_id=document_ir_file_id,
        mineru_batch_id=mineru_batch_id,
        mineru_data_id=mineru_data_id,
        timeout_at=resolved_timeout,
        stage_lease=stage_lease,
        stage_lease_sequence=stage_lease_sequence,
        created_at=now,
        updated_at=now,
    )


def _make_candidate(
    file_id: str = "file_cand_1",
    *,
    job_id: str = "job_sl_001",
    generation: int = 0,
    ir_id: str = "file_ir_1",
) -> DocumentFileRecord:
    now = utc_now()
    return DocumentFileRecord(
        id=file_id,
        tenant_id="tenant_default",
        company_id="company_default",
        job_id=job_id,
        created_by="user_operator",
        file_type="generated_word",
        storage_provider="local_file",
        bucket="local-file",
        object_key=f"document-files/tenant_default/{file_id}/result.docx",
        original_filename="result.docx",
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        size_bytes=7,
        checksum_sha256=f"sha256:{hashlib.sha256(b'payload').hexdigest()}",
        etag=f"sha256:{hashlib.sha256(b'payload').hexdigest()}",
        status="uploaded",
        expires_at=now + timedelta(days=1),
        created_at=now,
        updated_at=now,
        metadata={
            "document_job_result_protocol": 1,
            "retry_count": generation,
            "document_ir_file_id": ir_id,
            "source_integrity": {},
            "docx_quality": {},
            "blocking_quality_flags": [],
        },
    )


def _make_callback(
    message_id: str = "cb_001",
    *,
    job_id: str = "job_sl_001",
    status: str = "pending",
    job_retry_count: int = 0,
) -> DocumentJobCallbackMessage:
    now = utc_now()
    return DocumentJobCallbackMessage(
        id=message_id,
        job_id=job_id,
        kind="mineru_result_callback",
        status=status,
        job_retry_count=job_retry_count,
        dedupe_key=f"dedupe:{message_id}",
        payload={
            "batch_id": "batch-cb-1",
            "data_id": job_id,
            "state": "done",
            "full_zip_url": "https://cdn.example.invalid/mineru/result.zip",
        },
        created_at=now,
        updated_at=now,
    )


class StageLeaseStateMachineTests(TestCase):
    """纯状态机、模型不变式、配置校验与心跳线程退出单测。"""

    def test_claim_renew_release_monotonic_fencing_and_cross_stage_renew(self):
        t0 = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)
        job = _make_job(stage="rendering", updated_at=t0, timeout_at=t0 + timedelta(minutes=10))

        first = claim_stage_lease(
            job,
            expected_generation=0,
            allowed_stages={"rendering", "quality_checking", "uploading"},
            subphase="rendering",
            lease_owner="worker-1",
            ttl_seconds=90,
            now=t0,
        )
        self.assertTrue(first.acquired)
        self.assertIsNotNone(first.lease)
        self.assertEqual(first.lease.fencing_token, 1)
        self.assertEqual(first.job.stage_lease_sequence, 1)
        self.assertEqual(first.job.updated_at, t0)
        self.assertTrue(has_active_stage_lease(first.job, now=t0 + timedelta(seconds=30)))

        # 活跃未过期租约拒绝同一/不同持有者重复抢占
        blocked = claim_stage_lease(
            first.job,
            expected_generation=0,
            allowed_stages={"rendering"},
            subphase="rendering",
            lease_owner="worker-1",
            ttl_seconds=90,
            now=t0 + timedelta(seconds=30),
        )
        self.assertFalse(blocked.acquired)
        self.assertEqual(blocked.active_holder_expires_at, first.lease.expires_at)

        # 跨阶段推进保留租约并允许在允许阶段集合内续期
        checking = patched_job(
            first.job,
            {"stage": "quality_checking", "progress": 80, "updated_at": t0 + timedelta(seconds=10)},
            keep_stage_lease=True,
        )
        self.assertIsNotNone(checking.stage_lease)
        self.assertEqual(checking.stage_lease.stage, "quality_checking")

        renewed = renew_stage_lease(
            checking,
            expected_generation=0,
            allowed_stages={"rendering", "quality_checking", "uploading"},
            subphase="rendering",
            lease_owner="worker-1",
            lease_token=first.lease.lease_token,
            ttl_seconds=90,
            now=t0 + timedelta(seconds=40),
        )
        self.assertIsNotNone(renewed)
        self.assertEqual(renewed.stage_lease.stage, "quality_checking")
        self.assertEqual(renewed.updated_at, t0 + timedelta(seconds=10))
        self.assertEqual(renewed.stage_lease.expires_at, t0 + timedelta(seconds=130))

        # 过期后由新 Worker 接管：fencing_token 单调递增
        takeover = claim_stage_lease(
            renewed,
            expected_generation=0,
            allowed_stages={"rendering", "quality_checking", "uploading"},
            subphase="rendering",
            lease_owner="worker-2",
            ttl_seconds=90,
            now=t0 + timedelta(seconds=131),
        )
        self.assertTrue(takeover.acquired)
        self.assertEqual(takeover.lease.fencing_token, 2)
        self.assertEqual(takeover.job.stage_lease_sequence, 2)

        # 旧持有者尝试释放绝不能误清 worker-2 的租约
        self.assertIsNone(
            release_stage_lease(
                takeover.job,
                lease_owner="worker-1",
                lease_token=first.lease.lease_token,
            )
        )
        released = release_stage_lease(
            takeover.job,
            lease_owner="worker-2",
            lease_token=takeover.lease.lease_token,
        )
        self.assertIsNotNone(released)
        self.assertIsNone(released.stage_lease)
        self.assertEqual(released.stage_lease_sequence, 2)

        # 释放后再次抢占仍从 stage_lease_sequence 单调递增到 3
        third = claim_stage_lease(
            released,
            expected_generation=0,
            allowed_stages={"rendering", "quality_checking", "uploading"},
            subphase="rendering",
            lease_owner="worker-3",
            ttl_seconds=90,
            now=t0 + timedelta(seconds=135),
        )
        self.assertTrue(third.acquired)
        self.assertEqual(third.lease.fencing_token, 3)
        self.assertEqual(third.job.stage_lease_sequence, 3)

    def test_patched_job_omitting_stage_preserves_lease_and_control_plane_clears_lease(self):
        t0 = utc_now()
        job = _make_job(stage="uploading", document_ir_file_id="ir_1", updated_at=t0)
        claimed = claim_stage_lease(
            job,
            expected_generation=0,
            allowed_stages={"uploading"},
            subphase="rendering",
            lease_owner="worker-1",
            ttl_seconds=90,
            now=t0,
        )
        leased = claimed.job
        token = claimed.lease.lease_token

        # 省略 stage 的同阶段补丁（如仅改 progress / document_ir_file_id）不得误清 stage_lease
        same_stage = patched_job(leased, {"progress": 88, "updated_at": t0 + timedelta(seconds=1)})
        self.assertEqual(same_stage.stage_lease, leased.stage_lease)

        # 跨阶段且未声明 keep_stage_lease 时强制清租约
        crossed = patched_job(leased, {"stage": "rendering", "updated_at": t0 + timedelta(seconds=2)})
        self.assertIsNone(crossed.stage_lease)

        # 终态（failed / canceled / succeeded）强制清租约
        for terminal_patch in (
            {"status": "failed", "stage": "failed", "failed_stage": "uploading"},
            {"status": "canceled", "stage": "canceled"},
            {"status": "succeeded", "stage": "completed", "result_file_id": "file_res_1"},
        ):
            terminal = patched_job(leased, {**terminal_patch, "updated_at": t0 + timedelta(seconds=3)})
            self.assertIsNone(terminal.stage_lease)

        # prepare_result 校验 expected_stage_lease_token 并原子清租约
        candidate = _make_candidate(job_id=leased.id, generation=0, ir_id="ir_1")
        self.assertIsNone(
            prepare_result(
                leased,
                expected_retry_count=0,
                expected_document_ir_file_id="ir_1",
                expected_stage_lease_token="wrong-token",
                candidate=candidate,
            )
        )
        prepared = prepare_result(
            leased,
            expected_retry_count=0,
            expected_document_ir_file_id="ir_1",
            expected_stage_lease_token=token,
            candidate=candidate,
        )
        self.assertIsNotNone(prepared)
        self.assertIsNone(prepared.stage_lease)
        self.assertIsNotNone(prepared.prepared_result)

        # retry_job 与 accept_new_generation 均清租约且保留 stage_lease_sequence
        failed_job = patched_job(
            leased,
            {"status": "failed", "stage": "failed", "failed_stage": "uploading"},
        )
        retried = retry_job(
            failed_job,
            expected_retry_count=0,
            max_retries=2,
            generation_payload=failed_job.model_dump(mode="json"),
            status="queued",
            stage="uploaded",
            retry_count=1,
            updated_at=t0 + timedelta(seconds=5),
        )
        self.assertIsNotNone(retried)
        self.assertIsNone(retried.stage_lease)
        self.assertEqual(retried.stage_lease_sequence, 1)

        succeeded_job = patched_job(
            leased,
            {"status": "succeeded", "stage": "completed", "result_file_id": "file_res_1"},
        )
        source_file = DocumentFileRecord(
            id=succeeded_job.source_file_id,
            tenant_id=succeeded_job.tenant_id,
            company_id=succeeded_job.company_id,
            job_id=succeeded_job.id,
            created_by=succeeded_job.created_by,
            file_type="source_pdf",
            storage_provider="local_file",
            bucket="local-file",
            object_key="source.pdf",
            original_filename="source.pdf",
            mime_type="application/pdf",
            size_bytes=12,
            checksum_sha256="sha256:" + "a" * 64,
            status="uploaded",
            expires_at=t0 + timedelta(days=7),
            created_at=t0,
            updated_at=t0,
        )
        submission = NewGenerationSubmission(
            request_id=str(uuid4()),
            actor_id=succeeded_job.created_by,
            note="触发新代次",
            expected_source=observed_review_source(succeeded_job, None),
            expected_request_snapshot_sha256=digest(succeeded_job.request_snapshot),
            source_file=source_file,
            audit_id="audit_sl_new_gen",
            trace_id="trace_sl_new_gen",
        )
        next_gen, _entry = accept_new_generation(
            succeeded_job,
            submission,
            current_files={source_file.id: source_file},
            max_manual_generations=3,
            now=t0 + timedelta(seconds=10),
        )
        self.assertIsNone(next_gen.stage_lease)
        self.assertEqual(next_gen.stage_lease_sequence, 1)

    def test_model_invariants_reject_invalid_stage_lease_combinations(self):
        t0 = utc_now()
        lease = DocumentJobStageLease(
            generation=0,
            stage="parsing",
            subphase="mineru_upload",
            lease_owner="worker-1",
            lease_token="stl_abc",
            fencing_token=1,
            acquired_at=t0,
            heartbeat_at=t0,
            expires_at=t0 + timedelta(seconds=60),
        )
        # 非 running 不允许携带 stage_lease
        with self.assertRaises(ValidationError):
            _make_job(status="failed", stage="failed", stage_lease=lease, stage_lease_sequence=1)
        # generation != retry_count 拒绝
        with self.assertRaises(ValidationError):
            _make_job(status="running", stage="parsing", retry_count=1, stage_lease=lease, stage_lease_sequence=1)
        # fencing_token > stage_lease_sequence 拒绝
        with self.assertRaises(ValidationError):
            _make_job(status="running", stage="parsing", retry_count=0, stage_lease=lease, stage_lease_sequence=0)
        # fencing_token < 1 拒绝
        with self.assertRaises(ValidationError):
            DocumentJobStageLease(
                generation=0,
                stage="parsing",
                subphase="mineru_upload",
                lease_owner="worker-1",
                lease_token="stl_bad",
                fencing_token=0,
                acquired_at=t0,
                heartbeat_at=t0,
                expires_at=t0 + timedelta(seconds=60),
            )

    def test_claim_handles_naive_timeout_and_null_timeout(self):
        t0 = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)
        job_no_timeout = _make_job(stage="parsing", with_timeout=False, updated_at=t0)
        res = claim_stage_lease(
            job_no_timeout,
            expected_generation=0,
            allowed_stages={"parsing"},
            subphase="mineru_upload",
            lease_owner="worker-1",
            ttl_seconds=60,
            now=t0,
        )
        self.assertTrue(res.acquired)

        # naive timeout_at 已过期时应拒绝抢占且不报 naive/aware TypeError
        expired_naive = _make_job(
            stage="parsing",
            timeout_at=datetime(2026, 12, 5, 9, 59, 0),
            updated_at=t0,
        )
        res_expired = claim_stage_lease(
            expired_naive,
            expected_generation=0,
            allowed_stages={"parsing"},
            subphase="mineru_upload",
            lease_owner="worker-1",
            ttl_seconds=60,
            now=t0,
        )
        self.assertFalse(res_expired.acquired)

    def test_stage_lease_guard_heartbeat_stops_on_non_recoverable_error_and_zero_interval(self):
        job = _make_job(stage="rendering")
        claimed_res = claim_stage_lease(
            job,
            expected_generation=0,
            allowed_stages={"rendering"},
            subphase="rendering",
            lease_owner="worker-guard",
            ttl_seconds=60,
        )

        # 1) renew_interval_seconds=0 不启动后台线程
        repo_zero = Mock()
        repo_zero.claim_document_job_stage_lease.return_value = claimed_res
        with StageLeaseGuard(
            repo_zero,
            job,
            allowed_stages={"rendering"},
            subphase="rendering",
            ttl_seconds=60,
            renew_interval_seconds=0,
            lease_owner="worker-guard",
        ) as guard:
            self.assertTrue(guard.acquired)
            self.assertIsNone(guard._thread)
            guard.mark_released()
        repo_zero.release_document_job_stage_lease.assert_not_called()

        # 2) 心跳遇连接池关闭 / FileNotFoundError 立即退出循环，不空转
        for fatal_error in (RuntimeError("MySQL 连接池已关闭。"), FileNotFoundError("目录已销毁")):
            with self.subTest(error=type(fatal_error).__name__):
                called = Event()
                repo_err = Mock()
                repo_err.claim_document_job_stage_lease.return_value = claimed_res

                def _fail_renew(*args, **kwargs):
                    called.set()
                    raise fatal_error

                repo_err.renew_document_job_stage_lease.side_effect = _fail_renew
                guard = StageLeaseGuard(
                    repo_err,
                    job,
                    allowed_stages={"rendering"},
                    subphase="rendering",
                    ttl_seconds=60,
                    renew_interval_seconds=0,
                    lease_owner="worker-guard",
                )
                with guard:
                    # 关闭后台线程后直接驱动 _heartbeat_loop，确定性验证遇到不可恢复错误仅调用一次即退出
                    with patch.object(guard._stop_event, "wait", side_effect=[False, False, False]):
                        guard._heartbeat_loop()
                self.assertTrue(called.is_set())
                self.assertEqual(repo_err.renew_document_job_stage_lease.call_count, 1)

    def test_stage_lease_settings_validation_and_startup_summary(self):
        with self.assertRaises(ValidationError):
            Settings(
                document_job_stage_lease_seconds=30,
                document_job_stage_lease_renew_interval_seconds=30,
            )
        valid = Settings(
            document_job_stage_lease_seconds=90,
            document_job_stage_lease_renew_interval_seconds=0,
            document_job_stage_lease_retry_max_delay_seconds=20,
        )
        summary = build_sanitized_startup_config_summary(valid)
        self.assertEqual(summary["document_job_stage_lease_seconds"], 90)
        self.assertEqual(summary["document_job_stage_lease_renew_interval_seconds"], 0)
        self.assertEqual(summary["document_job_stage_lease_retry_max_delay_seconds"], 20)


class StageLeaseConcurrencyAndCallbackTests(TestCase):
    """File（真实 .lock）与 SQLite（双独立连接）并发互斥、Callback 防毒化与翻译同步重入测试。"""

    def _build_adapters(self, kind: str, root: Path):
        if kind == "file":
            return build_file_persistence_adapters(root)
        return build_sqlite_persistence_adapters(root / "metadata.sqlite3")

    def _build_execution(self, adapters, root: Path, *, mineru_client_factory, document_ir_service=None):
        settings = Settings(
            data_dir=str(root),
            document_job_stage_lease_seconds=90,
            document_job_stage_lease_renew_interval_seconds=0,
        )
        from app.domains.files import FileUploadService
        from app.domains.document_jobs.execution_support import DocumentJobLifecycle

        file_service = FileUploadService(
            settings=settings,
            repository=adapters.document_file_repository,
        )
        lifecycle = DocumentJobLifecycle(
            settings=settings,
            job_repository=adapters.document_job_repository,
            event_repository=adapters.document_job_event_repository,
            logger=logging.getLogger("business"),
        )
        # 构造最小可用的执行服务，直连真实持久化后端
        from app.domains.document_jobs.preview import DocumentJobPreviewService
        from app.domains.templates.read_service import TemplateReadService
        from app.services.document_ir import MinerUToDocumentIRService
        from app.services.renderer import DocumentIRWordRenderer

        ir_svc = document_ir_service or MinerUToDocumentIRService()
        execution = DocumentJobExecutionService(
            settings=settings,
            job_repository=adapters.document_job_repository,
            event_repository=adapters.document_job_event_repository,
            file_repository=adapters.document_file_repository,
            file_service=file_service,
            callback_message_store=adapters.document_job_callback_message_store,
            translation_batch_repository=adapters.document_job_translation_batch_repository,
            document_ir_service=ir_svc,
            template_read_service=TemplateReadService(settings),
            word_renderer=DocumentIRWordRenderer(),
            word_preview_service=Mock(),
            mineru_config_resolver=Mock(),
            mineru_client_factory=mineru_client_factory,
        )
        return settings, file_service, execution

    def test_mineru_upload_concurrent_mutex_never_falls_through_to_query(self):
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                adapters_a = self._build_adapters(kind, root)
                adapters_b = self._build_adapters(kind, root)

                entered = Event()
                release = Event()
                upload_calls: list[str] = []
                query_calls: list[Any] = []

                class _FakeMinerUClient:
                    def upload_files_batch(self, paths, **kwargs):
                        upload_calls.append(current_thread().name)
                        entered.set()
                        if not release.wait(10):
                            raise RuntimeError("upload 屏障超时")
                        return "batch_unique_1", ["https://upload.example.invalid/1"]

                    def query_batch_extract_results(self, batch_id):
                        query_calls.append(batch_id)
                        return {
                            "batch_id": batch_id,
                            "extract_result": [{"data_id": "job_up_1", "state": "running"}],
                        }

                _, file_service, exec_a = self._build_execution(
                    adapters_a, root, mineru_client_factory=_FakeMinerUClient,
                )
                _, _, exec_b = self._build_execution(
                    adapters_b, root, mineru_client_factory=_FakeMinerUClient,
                )
                src = file_service.register_generated_content(
                    tenant_id="tenant_default",
                    company_id="company_default",
                    job_id="job_up_1",
                    created_by="user_operator",
                    file_type="source_pdf",
                    filename="sample.pdf",
                    mime_type="application/pdf",
                    content=b"%PDF-1.4\n%%EOF\n",
                    metadata={},
                )
                job = _make_job("job_up_1", stage="parsing").model_copy(update={"source_file_id": src.id})
                adapters_a.document_job_repository.create_document_job(job)

                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="uploader-a") as pool:
                    fut = pool.submit(exec_a.mineru.run_parse, job, trace_id="trace-a")
                    try:
                        self.assertTrue(entered.wait(10))
                        # 第二个独立连接 Worker B 尝试 run_parse：必须立即让出且严禁调用 query_batch_extract_results(None)
                        yielded = exec_b.mineru.run_parse(job, trace_id="trace-b")
                        self.assertEqual(yielded.status, "running")
                        self.assertEqual(yielded.stage, "parsing")
                        self.assertIsNotNone(yielded.stage_lease)
                        self.assertEqual(query_calls, [])
                        release.set()
                        done = fut.result(timeout=10)
                    finally:
                        release.set()

                self.assertEqual(len(upload_calls), 1)
                self.assertEqual(done.mineru_batch_id, "batch_unique_1")
                self.assertIsNone(done.stage_lease)
                self.assertEqual(query_calls, ["batch_unique_1"])

    def test_mineru_download_active_lease_releases_callback_to_pending_and_replays_after_crash(self):
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                adapters_poll = self._build_adapters(kind, root)
                adapters_cb = self._build_adapters(kind, root)

                entered_dl = Event()
                release_dl = Event()
                download_attempts: list[str] = []
                query_calls: list[str] = []

                zip_bytes = fixtures.make_mineru_zip_bytes()

                class _FakeMinerUClient:
                    def query_batch_extract_results(self, batch_id):
                        query_calls.append(f"{current_thread().name}:{batch_id}")
                        return {
                            "batch_id": batch_id,
                            "extract_result": [
                                {
                                    "data_id": "job_dl_1",
                                    "state": "done",
                                    "full_zip_url": "https://cdn.example.invalid/mineru/result.zip",
                                }
                            ],
                        }

                    def download_result_zip(self, url, target_path, *, should_cancel=None):
                        download_attempts.append(current_thread().name)
                        if current_thread().name.startswith("poller-crash"):
                            entered_dl.set()
                            if not release_dl.wait(10):
                                raise RuntimeError("download 屏障超时")
                            raise _SimulatedCrash("模拟轮询下载中途硬崩溃")
                        Path(target_path).write_bytes(zip_bytes)
                        return Path(target_path)

                _, _, exec_poll = self._build_execution(
                    adapters_poll, root, mineru_client_factory=_FakeMinerUClient,
                )
                _, _, exec_cb = self._build_execution(
                    adapters_cb, root, mineru_client_factory=_FakeMinerUClient,
                )
                job = _make_job(
                    "job_dl_1",
                    stage="parsing",
                    mineru_batch_id="batch-cb-1",
                    mineru_data_id="job_dl_1",
                )
                adapters_poll.document_job_repository.create_document_job(job)
                cb = _make_callback("cb_dl_1", job_id="job_dl_1", status="pending")
                adapters_cb.document_job_callback_message_store.put_or_get_callback_message(cb)

                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="poller-crash") as pool:
                    fut = pool.submit(exec_poll.mineru.run_parse, job, trace_id="trace-poll")
                    try:
                        self.assertTrue(entered_dl.wait(10))
                        # 轮询正持有 mineru_download 活跃租约：Callback 路径必须释放回 pending，绝不误标 ignored，
                        # 且 execute_job 必须直接返回而不跌落调用 run_parse/query_batch_extract_results。
                        query_count_before_cb = len(query_calls)
                        yielded = exec_cb.execute_job("job_dl_1", trace_id="trace-cb-blocked")
                        self.assertEqual(yielded.status, "running")
                        self.assertEqual(yielded.stage, "parsing")
                        self.assertIsNotNone(yielded.stage_lease)
                        self.assertEqual(len(query_calls), query_count_before_cb)

                        stored_cb = adapters_cb.document_job_callback_message_store.list_callback_messages("job_dl_1")[0]
                        self.assertEqual(stored_cb.status, "pending")
                        self.assertIsNone(stored_cb.lease_owner)
                        self.assertIsNone(stored_cb.lease_token)

                        # 模拟轮询下载崩溃（StageLeaseGuard.__exit__ 会释放租约，同时覆盖过期接管前态）
                        release_dl.set()
                        with self.assertRaises(_SimulatedCrash):
                            fut.result(timeout=10)
                    finally:
                        release_dl.set()

                # 轮询崩溃后再次重放回调：原 pending 回调消息顺利完成下载并推进至 parsed，标记 processed
                replayed = exec_cb.mineru.process_replayable_callback_messages(
                    adapters_cb.document_job_repository.get_document_job("job_dl_1"),
                    trace_id="trace-cb-replay",
                )
                self.assertEqual(replayed.status, "running")
                self.assertEqual(replayed.stage, "parsed")
                self.assertIsNotNone(replayed.mineru_raw_result_file_id)
                self.assertIsNone(replayed.stage_lease)
                final_cb = adapters_cb.document_job_callback_message_store.list_callback_messages("job_dl_1")[0]
                self.assertEqual(final_cb.status, "processed")

    def test_callback_lease_lost_with_released_or_expired_peer_returns_pending_never_ignored(self):
        """High #1 回归：Callback 下载期间失锁且任务仍在同代 running/parsing（无论对方租约活跃或已释放）均回退 pending，绝不毒化为 ignored。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters = self._build_adapters("sqlite", root)
            zip_bytes = fixtures.make_mineru_zip_bytes()
            call_count = 0

            class _LeaseLosingClient:
                def download_result_zip(self, url, target_path, *, should_cancel=None):
                    nonlocal call_count
                    call_count += 1
                    if call_count == 1:
                        # 模拟租约已被其他 Worker 接管随后又释锁（stage_lease=None），同时当前下载因失锁触发 CAS 落败
                        adapters.document_job_repository.update_document_job("job_cb_lost", stage_lease=None)
                    Path(target_path).write_bytes(zip_bytes)
                    return Path(target_path)

            _, _, execution = self._build_execution(
                adapters, root, mineru_client_factory=_LeaseLosingClient,
            )
            job = _make_job(
                "job_cb_lost",
                stage="parsing",
                mineru_batch_id="batch-cb-1",
                mineru_data_id="job_cb_lost",
            )
            adapters.document_job_repository.create_document_job(job)
            cb = _make_callback("cb_lost_1", job_id="job_cb_lost", status="pending")
            adapters.document_job_callback_message_store.put_or_get_callback_message(cb)

            # 首次消费因 CAS 落败未推进到 parsed，但任务仍在同代 running/parsing -> 回调必须回退 pending
            first = execution.mineru.process_replayable_callback_messages(job, trace_id="trace-lost-1")
            self.assertEqual((first.status, first.stage), ("running", "parsing"))
            cb_after_first = adapters.document_job_callback_message_store.list_callback_messages("job_cb_lost")[0]
            self.assertEqual(cb_after_first.status, "pending")
            self.assertIsNone(cb_after_first.lease_token)

            # 第二次重放顺利拿到新租约并消费成功 -> processed
            second = execution.mineru.process_replayable_callback_messages(first, trace_id="trace-lost-2")
            self.assertEqual((second.status, second.stage), ("running", "parsed"))
            cb_after_second = adapters.document_job_callback_message_store.list_callback_messages("job_cb_lost")[0]
            self.assertEqual(cb_after_second.status, "processed")

    def test_polling_query_error_does_not_fail_active_mineru_download_holder(self):
        """Medium #4 回归：轮询查询 MinerU 抛瞬时异常时若已有活跃 mineru_download 持有者，必须让出而不误杀任务。"""
        from app.clients.mineru_client import MinerUError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters = self._build_adapters("sqlite", root)
            repo = adapters.document_job_repository

            class _TransientFailQueryClient:
                def query_batch_extract_results(self, batch_id):
                    # 模拟外部轮询在途期间回调 Worker 抢占了 mineru_download 活跃租约
                    repo.claim_document_job_stage_lease(
                        "job_poll_err",
                        expected_generation=0,
                        allowed_stages={"parsing"},
                        subphase="mineru_download",
                        lease_owner="cb-downloader",
                        ttl_seconds=90,
                    )
                    raise MinerUError("模拟瞬时 502 查询错误")

            _, _, execution = self._build_execution(
                adapters, root, mineru_client_factory=_TransientFailQueryClient,
            )
            job = _make_job(
                "job_poll_err",
                stage="parsing",
                mineru_batch_id="batch-err-1",
                mineru_data_id="job_poll_err",
            )
            repo.create_document_job(job)

            result = execution.mineru.run_parse(job, trace_id="trace-poll-err")
            self.assertEqual(result.status, "running")
            self.assertEqual(result.stage, "parsing")
            self.assertIsNotNone(result.stage_lease)
            self.assertEqual(result.stage_lease.lease_owner, "cb-downloader")

    def test_ir_converting_recheck_translation_releases_lease_before_start_generation(self):
        """Medium #2 回归：ir_converting 抢锁后二次检查发现 source_document_ir_file_id 已存在时，须先释放租约再调 start_generation。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters = self._build_adapters("sqlite", root)
            repo = adapters.document_job_repository
            _, _, execution = self._build_execution(
                adapters, root, mineru_client_factory=Mock(),
            )
            stale_job = _make_job("job_ir_recheck", stage="ir_converting").model_copy(
                update={"mode": "en2zh_pdf_to_word", "source_document_ir_file_id": None},
            )
            repo.create_document_job(stale_job)
            # 另一 Worker 在我们抢锁前已写入 source_document_ir_file_id，而我们手里是旧快照
            repo.update_document_job("job_ir_recheck", source_document_ir_file_id="file_src_ir_ready")

            observed_leases: list[Any] = []

            def spy_start(job_record, source_document_ir=None, *, trace_id=None):
                persisted = repo.get_document_job(job_record.id)
                observed_leases.append(persisted.stage_lease)
                return persisted

            with patch.object(execution.translation_batches, "start_generation", side_effect=spy_start):
                out = execution._convert_and_save_document_ir(stale_job, trace_id="trace-ir-recheck")
            self.assertEqual(observed_leases, [None])
            self.assertIsNone(out.stage_lease)

    def test_ir_converting_concurrent_mutex_and_translation_synchronous_reentry(self):
        # 1) 双连接并发进入 ir_converting：convert 最多执行一次
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                adapters_a = self._build_adapters(kind, root)
                adapters_b = self._build_adapters(kind, root)
                entered = Event()
                release = Event()
                convert_calls: list[str] = []

                from app.services.document_ir import MinerUToDocumentIRService

                real_ir = MinerUToDocumentIRService()

                class _SpyIRService:
                    def __getattr__(self, name):
                        return getattr(real_ir, name)

                    def convert_zip(self, *args, **kwargs):
                        convert_calls.append(current_thread().name)
                        entered.set()
                        if not release.wait(10):
                            raise RuntimeError("ir_converting 屏障超时")
                        return real_ir.convert_zip(*args, **kwargs)

                _, file_service, exec_a = self._build_execution(
                    adapters_a, root, mineru_client_factory=Mock(), document_ir_service=_SpyIRService(),
                )
                _, _, exec_b = self._build_execution(
                    adapters_b, root, mineru_client_factory=Mock(), document_ir_service=_SpyIRService(),
                )
                src = file_service.register_generated_content(
                    tenant_id="tenant_default",
                    company_id="company_default",
                    job_id="job_ir_1",
                    created_by="user_operator",
                    file_type="source_pdf",
                    filename="sample.pdf",
                    mime_type="application/pdf",
                    content=b"%PDF-1.4\n%%EOF\n",
                    metadata={},
                )
                raw = file_service.register_generated_content(
                    tenant_id="tenant_default",
                    company_id="company_default",
                    job_id="job_ir_1",
                    created_by="user_operator",
                    file_type="mineru_raw_result",
                    filename="mineru.zip",
                    mime_type="application/zip",
                    content=fixtures.make_mineru_zip_bytes(),
                    metadata={"source_file_id": src.id, "retry_count": 0},
                )
                job = _make_job("job_ir_1", stage="ir_converting").model_copy(
                    update={"source_file_id": src.id, "mineru_raw_result_file_id": raw.id},
                )
                adapters_a.document_job_repository.create_document_job(job)

                with ThreadPoolExecutor(max_workers=1, thread_name_prefix="ir-worker-a") as pool:
                    fut = pool.submit(exec_a._convert_and_save_document_ir, job, trace_id="trace-ir-a")
                    try:
                        self.assertTrue(entered.wait(10))
                        yielded = exec_b._convert_and_save_document_ir(job, trace_id="trace-ir-b")
                        self.assertEqual(yielded.stage, "ir_converting")
                        self.assertIsNotNone(yielded.stage_lease)
                        release.set()
                        finished = fut.result(timeout=10)
                    finally:
                        release.set()

                self.assertEqual(len(convert_calls), 1)
                self.assertEqual(finished.stage, "rendering")
                self.assertIsNotNone(finished.document_ir_file_id)
                self.assertIsNone(finished.stage_lease)

        # 2) 翻译模式 ir_converting 退出 StageLeaseGuard 后再调用 start_generation，同步重入无死锁
        stage_helper = stages.DocumentJobExecutionStageTests()
        with stage_helper._runtime(annotated=True, versioned=True) as (runtime, execution, provider, client, headers):
            observed_leases_in_start: list[Any] = []
            orig_start = execution.translation_batches.start_generation

            def spy_start(job_record, source_document_ir=None, *, trace_id=None):
                persisted = runtime.document_job_repository.get_document_job(job_record.id)
                observed_leases_in_start.append(persisted.stage_lease)
                return orig_start(job_record, source_document_ir, trace_id=trace_id)

            with patch.object(execution.translation_batches, "start_generation", side_effect=spy_start):
                job_id = stage_helper._create(client, headers, mode="en2zh", language="en")
            final_job = runtime.document_job_repository.get_document_job(job_id)
            self.assertEqual(final_job.status, "succeeded", final_job.error_message)
            self.assertTrue(observed_leases_in_start)
            self.assertTrue(all(lease is None for lease in observed_leases_in_start))


class StageLeaseZombieFencingTests(TestCase):
    """僵尸 Worker 租约过期被接管后，推进/降级/选定结果与失败收口全链路 Fencing 防误杀测试。"""

    def test_stale_worker_cannot_fail_or_overwrite_new_lease_owner(self):
        helper = result_persistence.DocumentJobResultPersistenceTests()
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), helper._runtime(kind) as (
                root, runtime, execution, job, client, headers,
            ):
                repo = runtime.document_job_repository
                entered_a = Event()
                release_a = Event()
                entered_b = Event()
                release_b = Event()
                original_render = execution.rendering.word_renderer.render_to_result

                def gated_render(*args, **kwargs):
                    name = current_thread().name
                    if name.startswith("zombie-a"):
                        entered_a.set()
                        if not release_a.wait(15):
                            raise RuntimeError("zombie-a 屏障超时")
                        # 租约过期并被 Worker B 接管后，僵尸 A 抛出异常进入 mark_failed
                        raise RuntimeError("僵尸 Worker A 的迟到崩溃")
                    if name.startswith("active-b"):
                        entered_b.set()
                        if not release_b.wait(15):
                            raise RuntimeError("active-b 屏障超时")
                    return original_render(*args, **kwargs)

                with patch.object(
                    execution.rendering.word_renderer, "render_to_result", side_effect=gated_render,
                ), ThreadPoolExecutor(max_workers=1, thread_name_prefix="zombie-a") as pool_a, ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="active-b",
                ) as pool_b:
                    fut_a = pool_a.submit(execution.execute_job, job.id)
                    try:
                        self.assertTrue(entered_a.wait(15))
                        # 将 Worker A 的租约置为已过期，允许 Worker B 接管
                        snap_a = repo.get_document_job(job.id)
                        self.assertIsNotNone(snap_a.stage_lease)
                        token_a = snap_a.stage_lease.lease_token
                        repo.update_document_job(
                            job.id,
                            stage_lease=snap_a.stage_lease.model_copy(
                                update={"expires_at": utc_now() - timedelta(seconds=5)},
                            ),
                        )

                        fut_b = pool_b.submit(execution.execute_job, job.id)
                        self.assertTrue(entered_b.wait(15))
                        snap_b = repo.get_document_job(job.id)
                        self.assertIsNotNone(snap_b.stage_lease)
                        self.assertNotEqual(snap_b.stage_lease.lease_token, token_a)
                        self.assertEqual(snap_b.stage_lease.fencing_token, snap_a.stage_lease.fencing_token + 1)

                        # 释放僵尸 Worker A 让其抛异常并调用 mark_failed(expected_stage_lease_token=token_a)
                        release_a.set()
                        result_a = fut_a.result(timeout=15)
                        # 僵尸 Worker A 的失败提交必须被 Fencing 拦截，绝不可误杀仍在运行的 Worker B！
                        mid = repo.get_document_job(job.id)
                        self.assertEqual(mid.status, "running")
                        self.assertIsNotNone(mid.stage_lease)
                        self.assertEqual(mid.stage_lease.lease_token, snap_b.stage_lease.lease_token)
                        self.assertEqual(result_a.status, "running")

                        # 额外验证 fail_stage_attempt 与普通推进携带旧 token 均被拦截
                        rejected = execution.lifecycle.fail_stage_attempt(
                            snap_a,
                            RuntimeError("迟到失败"),
                            trace_id="trace-stale",
                            expected_stage_lease_token=token_a,
                        )
                        self.assertEqual(rejected.status, "running")
                        self.assertEqual(
                            repo.get_document_job(job.id).stage_lease.lease_token,
                            snap_b.stage_lease.lease_token,
                        )

                        # 释放 Worker B 正常跑完成功
                        release_b.set()
                        result_b = fut_b.result(timeout=15)
                    finally:
                        release_a.set()
                        release_b.set()

                self.assertEqual(result_b.status, "succeeded", result_b.error_message)
                self.assertIsNone(result_b.stage_lease)

    def test_zombie_worker_rejected_on_degradation_commit_and_prepare_result(self):
        """验证僵尸 Worker 携带旧 token 调用对象降级提交与 prepare_document_job_result 均被拒且不影响新持有者。"""
        with tempfile.TemporaryDirectory() as tmp:
            adapters = build_sqlite_persistence_adapters(Path(tmp) / "metadata.sqlite3")
            repo = adapters.document_job_repository
            now = utc_now()
            job = _make_job("job_fencing_ops", stage="uploading", document_ir_file_id="ir_1", updated_at=now)
            repo.create_document_job(job)
            claim_a = repo.claim_document_job_stage_lease(
                job.id,
                expected_generation=0,
                allowed_stages={"uploading"},
                subphase="rendering",
                lease_owner="worker-a",
                ttl_seconds=60,
                now=now,
            )
            self.assertTrue(claim_a.acquired)
            claim_b = repo.claim_document_job_stage_lease(
                job.id,
                expected_generation=0,
                allowed_stages={"uploading"},
                subphase="rendering",
                lease_owner="worker-b",
                ttl_seconds=60,
                now=now + timedelta(seconds=61),
            )
            self.assertTrue(claim_b.acquired)

            # 旧 token 降级切 IR 写回被拒
            self.assertIsNone(
                repo.update_document_job_if_current(
                    job.id,
                    allowed_statuses={"running"},
                    allowed_stages={"uploading"},
                    expected_retry_count=0,
                    expected_document_ir_file_id="ir_1",
                    expected_stage_lease_token=claim_a.lease.lease_token,
                    require_no_prepared_result=True,
                    keep_stage_lease=True,
                    document_ir_file_id="ir_degraded_zombie",
                    updated_at=now + timedelta(seconds=62),
                )
            )
            # 旧 token prepare_document_job_result 被拒
            cand = _make_candidate(job_id=job.id, generation=0, ir_id="ir_1")
            self.assertIsNone(
                repo.prepare_document_job_result(
                    job.id,
                    expected_retry_count=0,
                    expected_document_ir_file_id="ir_1",
                    expected_stage_lease_token=claim_a.lease.lease_token,
                    candidate=cand,
                )
            )
            # Worker B 租约与 IR 指针完好无损
            latest = repo.get_document_job(job.id)
            self.assertEqual(latest.document_ir_file_id, "ir_1")
            self.assertEqual(latest.stage_lease.lease_token, claim_b.lease.lease_token)
            self.assertIsNone(latest.prepared_result)

    def test_control_plane_timeout_preempts_active_stage_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapters = build_sqlite_persistence_adapters(Path(tmp) / "metadata.sqlite3")
            repo = adapters.document_job_repository
            now = utc_now()
            job = _make_job("job_preempt", stage="rendering", timeout_at=now - timedelta(seconds=1))
            repo.create_document_job(job.model_copy(update={"timeout_at": now + timedelta(seconds=60)}))
            claimed = repo.claim_document_job_stage_lease(
                "job_preempt",
                expected_generation=0,
                allowed_stages={"rendering"},
                subphase="rendering",
                lease_owner="worker-active",
                ttl_seconds=90,
                now=now,
            )
            self.assertTrue(claimed.acquired)
            repo.update_document_job("job_preempt", timeout_at=now - timedelta(seconds=1))

            from app.domains.document_jobs.execution_support import DocumentJobLifecycle

            lifecycle = DocumentJobLifecycle(
                settings=Settings(data_dir=tmp),
                job_repository=repo,
                event_repository=adapters.document_job_event_repository,
                logger=logging.getLogger("business"),
            )
            timed_out = lifecycle.mark_timed_out(
                repo.get_document_job("job_preempt"),
                trace_id="trace-timeout",
            )
            self.assertEqual(timed_out.status, "failed")
            self.assertEqual(timed_out.error_code, "document_job_timeout")
            self.assertIsNone(timed_out.stage_lease)


class StageLeaseCeleryAndRecoveryTests(TestCase):
    """Celery 防饿死续投（含刚过期接管、超时主动收口与无超时上限）及 Recovery 联动测试。"""

    def test_stage_lease_retry_countdown_covers_active_expired_timeout_and_null_timeout_cap(self):
        settings = Settings(
            document_job_stage_lease_seconds=90,
            document_job_stage_lease_renew_interval_seconds=30,
            document_job_stage_lease_retry_max_delay_seconds=25,
        )
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)

        # 1) 活跃未过期租约：返回有界延时（不超过 max_delay_seconds）
        active_lease = DocumentJobStageLease(
            generation=0,
            stage="rendering",
            subphase="rendering",
            lease_owner="worker-a",
            lease_token="stl_1",
            fencing_token=1,
            acquired_at=now,
            heartbeat_at=now,
            expires_at=now + timedelta(seconds=80),
        )
        job_active = _make_job(
            stage="rendering",
            timeout_at=now + timedelta(minutes=10),
            stage_lease=active_lease,
            stage_lease_sequence=1,
        )
        self.assertEqual(stage_lease_retry_countdown(settings, job_active, now=now), 25)

        # 2) 距租约到期不足 max_delay：按剩余时间 + 2s 安全缓冲返回
        near_expiry = active_lease.model_copy(update={"expires_at": now + timedelta(seconds=7)})
        self.assertEqual(
            stage_lease_retry_countdown(
                settings,
                job_active.model_copy(update={"stage_lease": near_expiry}),
                now=now,
            ),
            9,
        )

        # 3) 租约刚过期（expires_at <= now）但任务仍 running 未超时：返回 1s 立即接管
        just_expired = active_lease.model_copy(update={"expires_at": now - timedelta(seconds=1)})
        self.assertEqual(
            stage_lease_retry_countdown(
                settings,
                job_active.model_copy(update={"stage_lease": just_expired}),
                now=now,
            ),
            1,
        )

        # 4) 任务已超时（timeout_at <= now）：返回 None 不再续投
        timed_out_job = job_active.model_copy(update={"timeout_at": now - timedelta(seconds=1)})
        self.assertIsNone(stage_lease_retry_countdown(settings, timed_out_job, now=now))

        # 5) timeout_at is None 时受最大续投上限保护，防止无限空转
        no_timeout_job = _make_job(
            stage="rendering",
            with_timeout=False,
            stage_lease=active_lease,
            stage_lease_sequence=1,
        )
        self.assertEqual(stage_lease_retry_countdown(settings, no_timeout_job, now=now, current_retries=0), 25)
        self.assertIsNone(stage_lease_retry_countdown(settings, no_timeout_job, now=now, current_retries=100))

    def test_run_document_job_retries_on_active_lease_and_proactively_settles_timeout(self):
        settings = Settings(
            document_job_stage_lease_seconds=90,
            document_job_stage_lease_renew_interval_seconds=30,
            document_job_stage_lease_retry_max_delay_seconds=15,
        )
        now = utc_now()

        # 1) 活跃租约让出 -> 触发 _task.retry(countdown=...) 且不增加 job.retry_count
        active_lease = DocumentJobStageLease(
            generation=0,
            stage="rendering",
            subphase="rendering",
            lease_owner="worker-a",
            lease_token="stl_active",
            fencing_token=1,
            acquired_at=now,
            heartbeat_at=now,
            expires_at=now + timedelta(seconds=60),
        )
        yielded_job = _make_job(
            "job_celery_1",
            stage="rendering",
            retry_count=0,
            timeout_at=now + timedelta(minutes=10),
            stage_lease=active_lease,
            stage_lease_sequence=1,
        )
        runtime = Mock()
        runtime.settings = settings
        runtime.document_job_execution_service.execute_job.return_value = yielded_job

        class _RetryTriggered(Exception):
            def __init__(self, countdown):
                self.countdown = countdown

        with patch("app.workers.document_tasks._task_runtime", return_value=runtime), patch.object(
            run_document_job, "retry", side_effect=lambda countdown=None, **kw: _RetryTriggered(countdown),
        ):
            with self.assertRaises(_RetryTriggered) as ctx:
                run_document_job.run("job_celery_1", trace_id="trace-c1")
        self.assertGreaterEqual(ctx.exception.countdown, 1)
        self.assertLessEqual(ctx.exception.countdown, 15)
        self.assertEqual(yielded_job.retry_count, 0)

        # 2) 返回 running 且 timeout_at <= now -> 主动调用 mark_job_timed_out（带代次与期限双护栏）收口终态
        expired_job = yielded_job.model_copy(update={"timeout_at": now - timedelta(seconds=2)})
        settled_job = expired_job.model_copy(
            update={"status": "failed", "stage": "failed", "error_code": "document_job_timeout", "stage_lease": None},
        )
        runtime2 = Mock()
        runtime2.settings = settings
        runtime2.document_job_execution_service.execute_job.return_value = expired_job
        runtime2.document_job_execution_service.mark_job_timed_out.return_value = settled_job

        with patch("app.workers.document_tasks._task_runtime", return_value=runtime2):
            out = run_document_job.run("job_celery_1", trace_id="trace-c2")
        runtime2.document_job_execution_service.mark_job_timed_out.assert_called_once_with(
            "job_celery_1",
            trace_id="trace-c2",
            expected_retry_count=0,
            require_expired_timeout=True,
        )
        self.assertEqual(out["status"], "failed")

        # 3) Low #5a 回归：若任务已换代到 retry_count=1 且新代未超时，旧代次主动超时收口绝不误杀新代
        with tempfile.TemporaryDirectory() as tmp:
            adapters = build_sqlite_persistence_adapters(Path(tmp) / "metadata.sqlite3")
            repo = adapters.document_job_repository
            next_gen_job = _make_job(
                "job_gen_guard",
                stage="rendering",
                retry_count=1,
                timeout_at=now + timedelta(minutes=15),
            )
            repo.create_document_job(next_gen_job)
            exec_svc = StageLeaseConcurrencyAndCallbackTests()._build_execution(
                adapters, Path(tmp), mineru_client_factory=Mock(),
            )[2]
            guarded = exec_svc.mark_job_timed_out(
                "job_gen_guard",
                trace_id="trace-stale-timeout",
                expected_retry_count=0,
                require_expired_timeout=True,
            )
            self.assertEqual(guarded.status, "running")
            self.assertEqual(guarded.retry_count, 1)

    def test_recovery_is_stale_active_job_respects_active_and_expired_stage_lease(self):
        now = utc_now()
        service = DocumentJobRecoveryService(
            settings=Settings(),
            job_repository=Mock(),
            event_repository=Mock(),
            callback_message_store=Mock(),
            task_queue=Mock(),
        )
        # 活跃未过期租约：即使 updated_at 很旧也绝不被判 stale
        active_lease = DocumentJobStageLease(
            generation=0,
            stage="rendering",
            subphase="rendering",
            lease_owner="worker-live",
            lease_token="stl_live",
            fencing_token=1,
            acquired_at=now - timedelta(minutes=10),
            heartbeat_at=now - timedelta(seconds=10),
            expires_at=now + timedelta(seconds=50),
        )
        live_job = _make_job(
            stage="rendering",
            updated_at=now - timedelta(minutes=20),
            stage_lease=active_lease,
            stage_lease_sequence=1,
        )
        self.assertFalse(service._is_stale_active_job(live_job))

        # 已过期租约：即使 updated_at 刚刷新，也立即判 stale 触发加速接管
        expired_lease = active_lease.model_copy(update={"expires_at": now - timedelta(seconds=2)})
        dead_job = _make_job(
            stage="rendering",
            updated_at=now - timedelta(seconds=5),
            stage_lease=expired_lease,
            stage_lease_sequence=1,
        )
        self.assertTrue(service._is_stale_active_job(dead_job))


class ResultCandidateVerifiedReuseTests(TestCase):
    """决策 2B-1：R3 候选产物 6 步完整核验复用、各类失败安全回退与 Legacy 窄查询测试。"""

    def _interrupt_after_object_write(self, helper, runtime, execution, job):
        original_write = runtime.file_upload_service._write_object

        def interrupt(record, content):
            value = original_write(record, content)
            if record.file_type == "generated_word":
                raise _SimulatedCrash("模拟 candidate 对象写完后、prepare 前崩溃")
            return value

        with patch.object(runtime.file_upload_service, "_write_object", side_effect=interrupt):
            with self.assertRaises(_SimulatedCrash):
                execution.execute_job(job.id)
        before_files = helper._files(runtime, job.id, "generated_word")
        self.assertEqual(len(before_files), 1)
        return before_files[0]

    def test_verified_reuse_skips_rerender_and_emits_no_spurious_rollback_event(self):
        helper = result_persistence.DocumentJobResultPersistenceTests()
        with helper._runtime("sqlite") as (root, runtime, execution, job, client, headers):
            candidate = self._interrupt_after_object_write(helper, runtime, execution, job)
            self.assertIn("artifact_identity_key", candidate.metadata)
            before_job = runtime.document_job_repository.get_document_job(job.id)
            self.assertEqual(before_job.stage, "uploading")
            self.assertIsNone(before_job.prepared_result)

            restarted = helper._build_runtime(root, "sqlite")
            new_exec = restarted.document_job_execution_service
            with patch.object(
                new_exec.rendering.word_renderer,
                "render_to_result",
                wraps=new_exec.rendering.word_renderer.render_to_result,
            ) as render_spy, patch.object(
                restarted.file_upload_service,
                "_write_object",
                wraps=restarted.file_upload_service._write_object,
            ) as write_spy:
                final = new_exec.execute_job(job.id)

            self.assertEqual(final.status, "succeeded", final.error_message)
            self.assertEqual(final.result_file_id, candidate.id)
            render_spy.assert_not_called()
            word_writes = [c for c in write_spy.call_args_list if c.args[0].file_type == "generated_word"]
            self.assertEqual(word_writes, [])
            self.assertEqual(len(helper._files(restarted, job.id, "generated_word")), 1)
            events = restarted.document_job_event_repository.list_document_job_events(job.id)
            self.assertFalse(
                any(
                    ev.event_type == "stage_started"
                    and ev.stage == "rendering"
                    and ev.payload.get("recovery_from") is not None
                    for ev in events
                )
            )

    def test_reuse_gate_rejects_corrupt_missing_expired_evidence_provenance_and_renderer_drift(self):
        helper = result_persistence.DocumentJobResultPersistenceTests()
        cases = (
            "missing_object",
            "corrupt_object",
            "expired_candidate",
            "deletion_claimed_candidate",
            "missing_evidence",
            "tampered_provenance",
            "renderer_impl_changed",
            "ir_changed_after_degradation",
        )
        for case in cases:
            with self.subTest(case=case), helper._runtime("sqlite") as (
                root, runtime, execution, job, client, headers,
            ):
                candidate = self._interrupt_after_object_write(helper, runtime, execution, job)
                obj_path = runtime.file_upload_service.resolve_file_object_path(candidate)

                if case == "missing_object":
                    obj_path.unlink()
                elif case == "corrupt_object":
                    obj_path.write_bytes(b"tampered-docx-bytes")
                elif case == "expired_candidate":
                    runtime.document_file_repository.update_document_file(
                        candidate.id,
                        expires_at=utc_now() - timedelta(minutes=1),
                    )
                elif case == "deletion_claimed_candidate":
                    runtime.document_file_repository.reclaim_document_file_deletion(
                        candidate.id,
                        new_claim_id="del_1",
                        now=utc_now(),
                        allow_pending_upload=True,
                    )
                elif case == "missing_evidence":
                    stripped = {
                        k: v for k, v in candidate.metadata.items()
                        if k not in {"table_evidence", "table_evidence_report", "table_evidence_summary"}
                    }
                    runtime.document_file_repository.update_document_file(candidate.id, metadata=stripped)
                elif case == "tampered_provenance":
                    prov_id = candidate.metadata["publication_provenance_file_id"]
                    prov_record = runtime.document_file_repository.get_document_file(prov_id)
                    prov_path = runtime.file_upload_service.resolve_file_object_path(prov_record)
                    prov_path.write_bytes(b'{"tampered": true}')
                elif case == "ir_changed_after_degradation":
                    # 模拟降级切换新 IR 文件：旧 IR 候选绝不可误命中
                    old_ir = runtime.document_file_repository.get_document_file(job.document_ir_file_id)
                    new_ir = runtime.file_upload_service.register_generated_content(
                        tenant_id=job.tenant_id,
                        company_id=job.company_id,
                        job_id=job.id,
                        created_by=job.created_by,
                        file_type="document_ir",
                        filename=old_ir.original_filename,
                        mime_type="application/json",
                        content=runtime.file_upload_service.read_file_content(old_ir),
                        metadata=dict(old_ir.metadata),
                    )
                    runtime.document_job_repository.update_document_job(job.id, document_ir_file_id=new_ir.id)

                restarted = helper._build_runtime(root, "sqlite")
                new_exec = restarted.document_job_execution_service
                patch_ctx = (
                    patch(
                        "app.domains.document_jobs.render_execution.renderer_implementation_identity",
                        return_value={"schema_version": "renderer-python-code/v1", "implementation_sha256": "drifted-impl", "modules": {}},
                    )
                    if case == "renderer_impl_changed"
                    else patch("app.domains.document_jobs.render_execution._sha256_bytes", wraps=lambda b: f"sha256:{hashlib.sha256(b).hexdigest()}" if b is not None else None)
                )
                with patch_ctx, patch.object(
                    new_exec.rendering.word_renderer,
                    "render_to_result",
                    wraps=new_exec.rendering.word_renderer.render_to_result,
                ) as render_spy:
                    final = new_exec.execute_job(job.id)

                self.assertEqual(final.status, "succeeded", final.error_message)
                self.assertNotEqual(final.result_file_id, candidate.id)
                self.assertEqual(render_spy.call_count, 1)
                self.assertEqual(len(helper._files(restarted, job.id, "generated_word")), 2)

    def test_verify_result_candidate_object_s3_etag_extraction_and_missing_etag_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=tmp)
            adapters = build_sqlite_persistence_adapters(Path(tmp) / "metadata.sqlite3")
            from app.domains.files import FileUploadService

            file_service = FileUploadService(
                settings=settings,
                repository=adapters.document_file_repository,
            )
            payload = b"hello-docx-bytes"
            record = _make_candidate().model_copy(
                update={
                    "storage_provider": "s3",
                    "bucket": "bucket-test",
                    "object_key": "jobs/job_sl_001/result.docx",
                    "size_bytes": len(payload),
                    "checksum_sha256": f"sha256:{hashlib.sha256(payload).hexdigest()}",
                    "status": "pending_upload",
                    "etag": None,
                }
            )

            # 1) get_object 自带 ETag -> 一次读取直接返回剥引号 ETag
            s3_with_etag = Mock()
            s3_with_etag.get_object.return_value = {"Body": io.BytesIO(payload), "ETag": '"etag-from-get"'}
            with patch.object(file_service, "_s3_client", return_value=s3_with_etag):
                self.assertEqual(file_service.verify_result_candidate_object(record), "etag-from-get")
            s3_with_etag.head_object.assert_not_called()

            # 2) get_object 缺 ETag -> 回退 head_object 提取 ETag
            s3_head_fallback = Mock()
            s3_head_fallback.get_object.return_value = {"Body": io.BytesIO(payload)}
            s3_head_fallback.head_object.return_value = {"ETag": '"etag-from-head"'}
            with patch.object(file_service, "_s3_client", return_value=s3_head_fallback):
                self.assertEqual(file_service.verify_result_candidate_object(record), "etag-from-head")

            # 3) get_object 与 head_object 均缺 ETag -> 严格返回 None 拒绝复用
            s3_no_etag = Mock()
            s3_no_etag.get_object.return_value = {"Body": io.BytesIO(payload)}
            s3_no_etag.head_object.return_value = {}
            with patch.object(file_service, "_s3_client", return_value=s3_no_etag):
                self.assertIsNone(file_service.verify_result_candidate_object(record))

            # 4) 字节损坏 -> 返回 None
            s3_corrupt = Mock()
            s3_corrupt.get_object.return_value = {"Body": io.BytesIO(b"corrupted"), "ETag": '"etag-bad"'}
            with patch.object(file_service, "_s3_client", return_value=s3_corrupt):
                self.assertIsNone(file_service.verify_result_candidate_object(record))

    def test_legacy_get_existing_result_file_uses_narrow_job_query_without_full_scan(self):
        helper = result_persistence.DocumentJobResultPersistenceTests()
        with helper._runtime("sqlite") as (root, runtime, execution, job, client, headers):
            with patch.object(
                runtime.document_file_repository,
                "list_document_files",
                side_effect=AssertionError("禁止回退到全表 list_document_files() 扫描"),
            ), patch.object(
                runtime.document_file_repository,
                "list_document_files_for_job",
                wraps=runtime.document_file_repository.list_document_files_for_job,
            ) as narrow_spy:
                self.assertIsNone(execution.rendering.results.get_existing_result_file(job))
            narrow_spy.assert_called_once_with(job.id, file_types=("generated_word",))

    def test_reuse_prepare_toctou_expiry_falls_back_to_fresh_render(self):
        """Medium #3 回归：候选通过 6 步核验但在 prepare_document_job_result 临期抛错时，必须 fail-closed 回退重渲染而非直接判失败。"""
        helper = result_persistence.DocumentJobResultPersistenceTests()
        with helper._runtime("sqlite") as (root, runtime, execution, job, client, headers):
            candidate = self._interrupt_after_object_write(helper, runtime, execution, job)
            restarted = helper._build_runtime(root, "sqlite")
            new_exec = restarted.document_job_execution_service
            orig_prepare = restarted.document_job_repository.prepare_document_job_result
            prepare_calls = 0

            def flaky_prepare(*args, **kwargs):
                nonlocal prepare_calls
                prepare_calls += 1
                if prepare_calls == 1:
                    raise ValueError("候选结果已过期。")
                return orig_prepare(*args, **kwargs)

            with patch.object(
                restarted.document_job_repository,
                "prepare_document_job_result",
                side_effect=flaky_prepare,
            ), patch.object(
                new_exec.rendering.word_renderer,
                "render_to_result",
                wraps=new_exec.rendering.word_renderer.render_to_result,
            ) as render_spy:
                final = new_exec.execute_job(job.id)

            self.assertEqual(final.status, "succeeded", final.error_message)
            self.assertEqual(prepare_calls, 2)
            self.assertEqual(render_spy.call_count, 1)
            self.assertNotEqual(final.result_file_id, candidate.id)
            self.assertEqual(len(helper._files(restarted, job.id, "generated_word")), 2)

    def test_artifact_identity_key_changes_when_template_layout_subscript_logo_or_renderer_changes(self):
        """验证 build_result_artifact_identity_key 对所有实际物化渲染输入与渲染器实现变更均敏感。"""
        from app.domains.templates.read_service import TemplateVersionSelection

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tpl_a = root / "tpl_a.docx"
            tpl_b = root / "tpl_b.docx"
            cfg_a = root / "cfg_a.yaml"
            cfg_b = root / "cfg_b.yaml"
            sub_a = root / "sub_a.yaml"
            sub_b = root / "sub_b.yaml"
            tpl_a.write_bytes(b"docx-v1")
            tpl_b.write_bytes(b"docx-v2")
            cfg_a.write_bytes(b"layout: v1\n")
            cfg_b.write_bytes(b"layout: v2\n")
            sub_a.write_bytes(b"rules: v1\n")
            sub_b.write_bytes(b"rules: v2\n")

            job = _make_job("job_idkey", stage="rendering", document_ir_file_id="ir_1")
            ir_file = _make_candidate("ir_1", job_id="job_idkey", ir_id="ir_1").model_copy(
                update={"file_type": "document_ir"},
            )
            sel_a = TemplateVersionSelection(
                template_id="default",
                version=1,
                template_version_id="default@1",
                template_path=tpl_a,
                layout_config_path=cfg_a,
                render_policy={},
            )
            base_kwargs = dict(
                job=job,
                ir_file=ir_file,
                template_selection=sel_a,
                render_resources=None,
                subscript_config_path=sub_a,
                logo_content=b"logo-v1",
                layout_strategy="strict_single_column/v1",
                wide_table_landscape_enabled=True,
                image_budget=Settings().image_resource_budget(),
                resources_publishable=True,
                legacy_internal_only=False,
                renderer_implementation_sha256="impl-v1",
            )
            base_key = build_result_artifact_identity_key(**base_kwargs)

            variants = {
                "template_docx": {
                    **base_kwargs,
                    "template_selection": TemplateVersionSelection(
                        template_id="default", version=1, template_version_id="default@1",
                        template_path=tpl_b, layout_config_path=cfg_a, render_policy={},
                    ),
                },
                "layout_config": {
                    **base_kwargs,
                    "template_selection": TemplateVersionSelection(
                        template_id="default", version=1, template_version_id="default@1",
                        template_path=tpl_a, layout_config_path=cfg_b, render_policy={},
                    ),
                },
                "subscript_rules": {**base_kwargs, "subscript_config_path": sub_b},
                "logo": {**base_kwargs, "logo_content": b"logo-v2"},
                "renderer_impl": {**base_kwargs, "renderer_implementation_sha256": "impl-v2"},
            }
            for label, kwargs in variants.items():
                with self.subTest(changed=label):
                    self.assertNotEqual(build_result_artifact_identity_key(**kwargs), base_key)


class StageLeaseMysqlContractTests(TestCase):
    """Fake MySQL 阶段租约与 Callback 释放原语契约测试。"""

    def test_mysql_stage_lease_and_callback_release_contract(self):
        fake_db = persistence._FakeMysqlDatabase()
        adapters = build_mysql_persistence_adapters(
            persistence._mysql_config(),
            connect_factory=fake_db.connect,
        )
        repo = adapters.document_job_repository
        t0 = utc_now()
        job = _make_job("job_mysql_sl", status="succeeded", stage="completed", updated_at=t0).model_copy(
            update={"result_file_id": "missing-result"},
        )
        repo.create_document_job(job)
        src_file = DocumentFileRecord(
            id=job.source_file_id,
            tenant_id=job.tenant_id,
            company_id=job.company_id,
            job_id=job.id,
            created_by=job.created_by,
            file_type="source_pdf",
            storage_provider="local_file",
            bucket="local-file",
            object_key=f"document-files/{job.tenant_id}/{job.source_file_id}/source.pdf",
            original_filename="source.pdf",
            mime_type="application/pdf",
            size_bytes=12,
            checksum_sha256="sha256:" + "a" * 64,
            status="uploaded",
            expires_at=t0 + timedelta(days=7),
            created_at=t0,
            updated_at=t0,
        )
        adapters.document_file_repository.create_document_file(src_file)
        submission = NewGenerationSubmission(
            request_id=str(uuid4()),
            actor_id=job.created_by,
            note="验证 MySQL 账本保真",
            expected_source=observed_review_source(job, None),
            expected_request_snapshot_sha256=digest(job.request_snapshot),
            source_file=src_file,
            audit_id="audit_mysql_sl",
            trace_id="trace_mysql_sl",
        )
        repo.accept_document_job_new_generation(job.id, submission=submission, max_manual_generations=3)
        repo.update_document_job(job.id, status="running", stage="parsing", timeout_at=t0 + timedelta(minutes=20))

        # 注入未知历史字段并保留真实 _generation_requests_v1 私有账本，确认租约读写完整保真
        raw_before = json.loads(fake_db.document_jobs[job.id]["payload"])
        expected_ledger = raw_before[GENERATION_REQUESTS_ENVELOPE]
        self.assertTrue(expected_ledger)
        raw_before["legacy_extra"] = "preserve-me"
        fake_db.document_jobs[job.id]["payload"] = json.dumps(raw_before, ensure_ascii=False)
        before_row = dict(fake_db.document_jobs[job.id])

        claimed = repo.claim_document_job_stage_lease(
            job.id,
            expected_generation=1,
            allowed_stages={"parsing"},
            subphase="mineru_upload",
            lease_owner="mysql-worker-1",
            ttl_seconds=60,
            now=t0,
        )
        self.assertTrue(claimed.acquired)
        self.assertEqual(claimed.lease.fencing_token, 1)
        after_claim_row = fake_db.document_jobs[job.id]
        # 验证非 payload 列完全零改动
        for col in ("updated_at", "list_query_json", "list_descriptor_key", "list_receipt_key", "list_table_snapshot_key"):
            self.assertEqual(after_claim_row[col], before_row[col])
        after_claim_raw = json.loads(after_claim_row["payload"])
        self.assertEqual(after_claim_raw[GENERATION_REQUESTS_ENVELOPE], expected_ledger)
        self.assertEqual(after_claim_raw["legacy_extra"], "preserve-me")

        # 续期与释放均保持账本与列不变
        renewed = repo.renew_document_job_stage_lease(
            job.id,
            expected_generation=1,
            allowed_stages={"parsing"},
            subphase="mineru_upload",
            lease_owner="mysql-worker-1",
            lease_token=claimed.lease.lease_token,
            ttl_seconds=60,
            now=t0 + timedelta(seconds=15),
        )
        self.assertIsNotNone(renewed)
        released = repo.release_document_job_stage_lease(
            job.id,
            lease_owner="mysql-worker-1",
            lease_token=claimed.lease.lease_token,
        )
        self.assertIsNotNone(released)
        self.assertIsNone(released.stage_lease)
        self.assertEqual(
            json.loads(fake_db.document_jobs[job.id]["payload"])[GENERATION_REQUESTS_ENVELOPE],
            expected_ledger,
        )

        # Callback 释放原语（running -> pending）与终态保护
        cb_store = adapters.document_job_callback_message_store
        cb = _make_callback("cb_mysql_1", job_id=job.id, status="pending", job_retry_count=1)
        cb_store.put_or_get_callback_message(cb)
        claimed_cb = cb_store.mark_callback_message_running(
            cb.id,
            lease_owner="cb-worker-1",
            lease_token="cbt_1",
            leased_at=t0,
            lease_expires_at=t0 + timedelta(seconds=60),
            updated_at=t0,
            now=t0,
        )
        self.assertIsNotNone(claimed_cb)
        self.assertEqual(claimed_cb.status, "running")
        # token 失配拒绝释放
        self.assertIsNone(
            cb_store.release_callback_message_lease(
                cb.id,
                expected_lease_owner="cb-worker-1",
                expected_lease_token="wrong-token",
                expected_attempts=claimed_cb.attempts,
                updated_at=t0 + timedelta(seconds=1),
            )
        )
        # 合法释放回 pending
        released_cb = cb_store.release_callback_message_lease(
            cb.id,
            expected_lease_owner="cb-worker-1",
            expected_lease_token="cbt_1",
            expected_attempts=claimed_cb.attempts,
            updated_at=t0 + timedelta(seconds=2),
        )
        self.assertIsNotNone(released_cb)
        self.assertEqual(released_cb.status, "pending")
        self.assertIsNone(released_cb.lease_owner)
        self.assertIsNone(released_cb.lease_token)
        # 终态（processed）拒绝被 release_callback_message_lease 篡改
        reclaimed = cb_store.mark_callback_message_running(
            cb.id,
            lease_owner="cb-worker-2",
            lease_token="cbt_2",
            leased_at=t0 + timedelta(seconds=3),
            lease_expires_at=t0 + timedelta(seconds=63),
            updated_at=t0 + timedelta(seconds=3),
            now=t0 + timedelta(seconds=3),
        )
        cb_store.mark_callback_message_processed(
            cb.id,
            expected_lease_owner="cb-worker-2",
            expected_lease_token="cbt_2",
            expected_attempts=reclaimed.attempts,
            updated_at=t0 + timedelta(seconds=4),
        )
        self.assertIsNone(
            cb_store.release_callback_message_lease(
                cb.id,
                expected_lease_owner="cb-worker-2",
                expected_lease_token="cbt_2",
                expected_attempts=reclaimed.attempts,
                updated_at=t0 + timedelta(seconds=5),
            )
        )

    def test_file_backend_stage_lease_preserves_private_ledger_and_updated_at(self):
        """验证 File 后端 claim/renew/release 完整保留 _generation_requests_v1 账本且不修改 updated_at。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters = build_file_persistence_adapters(root)
            repo = adapters.document_job_repository
            t0 = utc_now()
            job = _make_job("job_file_ledger", status="succeeded", stage="completed", updated_at=t0).model_copy(
                update={"result_file_id": "missing-result"},
            )
            repo.create_document_job(job)
            src_file = DocumentFileRecord(
                id=job.source_file_id,
                tenant_id=job.tenant_id,
                company_id=job.company_id,
                job_id=job.id,
                created_by=job.created_by,
                file_type="source_pdf",
                storage_provider="local_file",
                bucket="local-file",
                object_key=f"document-files/{job.tenant_id}/{job.source_file_id}/source.pdf",
                original_filename="source.pdf",
                mime_type="application/pdf",
                size_bytes=12,
                checksum_sha256="sha256:" + "a" * 64,
                status="uploaded",
                expires_at=t0 + timedelta(days=7),
                created_at=t0,
                updated_at=t0,
            )
            adapters.document_file_repository.create_document_file(src_file)
            submission = NewGenerationSubmission(
                request_id=str(uuid4()),
                actor_id=job.created_by,
                note="验证 File 后端账本保真",
                expected_source=observed_review_source(job, None),
                expected_request_snapshot_sha256=digest(job.request_snapshot),
                source_file=src_file,
                audit_id="audit_file_sl",
                trace_id="trace_file_sl",
            )
            repo.accept_document_job_new_generation(job.id, submission=submission, max_manual_generations=3)
            repo.update_document_job(job.id, status="running", stage="rendering", timeout_at=t0 + timedelta(minutes=20))

            job_json_path = root / "document_jobs" / job.id / "job.json"
            before_raw = json.loads(job_json_path.read_text(encoding="utf-8"))
            expected_ledger = before_raw[GENERATION_REQUESTS_ENVELOPE]
            before_updated_at = before_raw["updated_at"]

            claimed = repo.claim_document_job_stage_lease(
                job.id,
                expected_generation=1,
                allowed_stages={"rendering"},
                subphase="rendering",
                lease_owner="file-worker-1",
                ttl_seconds=60,
                now=t0,
            )
            self.assertTrue(claimed.acquired)
            renewed = repo.renew_document_job_stage_lease(
                job.id,
                expected_generation=1,
                allowed_stages={"rendering"},
                subphase="rendering",
                lease_owner="file-worker-1",
                lease_token=claimed.lease.lease_token,
                ttl_seconds=60,
                now=t0 + timedelta(seconds=10),
            )
            self.assertIsNotNone(renewed)
            released = repo.release_document_job_stage_lease(
                job.id,
                lease_owner="file-worker-1",
                lease_token=claimed.lease.lease_token,
            )
            self.assertIsNotNone(released)

            after_raw = json.loads(job_json_path.read_text(encoding="utf-8"))
            self.assertEqual(after_raw[GENERATION_REQUESTS_ENVELOPE], expected_ledger)
            self.assertEqual(after_raw["updated_at"], before_updated_at)
            self.assertIsNone(after_raw["stage_lease"])
            self.assertEqual(after_raw["stage_lease_sequence"], 1)
