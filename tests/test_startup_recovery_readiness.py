"""第四批 Phase E 定向测试：启动恢复状态机（background/blocking/disabled）、/health/ready 门禁与 /health/ops-alerts。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app.core.runtime import AppRuntime
from app.domains.document_jobs.models import DocumentJobCallbackMessage, DocumentJobRecord
from app.domains.document_jobs.recovery import (
    STARTUP_RECOVERY_FULL_LOCK_NAME,
    DocumentJobRecoveryService,
)
from app.main import create_app
from tests.test_document_job_deletion_state_machine import _upload_pdf
from tests.test_fastapi_jobs_backend import (
    build_auth_header,
    build_auth_users_json,
    build_test_runtime,
)


class _DummyQueue:
    def __init__(self, *, fail_job_ids: set[str] | None = None) -> None:
        self.enqueued: list[str] = []
        self.fail_job_ids = fail_job_ids or set()

    def enqueue(self, job_id: str, *, trace_id: str | None, run_inline: bool = True) -> str | None:
        if job_id in self.fail_job_ids:
            raise RuntimeError("broker reject")
        self.enqueued.append(job_id)
        return f"queued:{job_id}"


class StartupRecoveryReadinessTests(TestCase):
    def _make_runtime(
        self,
        tmp: Path,
        *,
        mode: str = "background",
        gate_ready: bool = False,
        worker_backend: str = "eager",
        app_env: str = "dev",
    ):
        runtime = build_test_runtime(
            tmp,
            app_env=app_env,
            jobs_repository_backend="database",
            jobs_artifact_storage_backend="local_object",
            auth_jwt_secret_key="test-jwt-secret",
            auth_internal_users_json=build_auth_users_json(),
            document_jobs_worker_backend=worker_backend,
            jobs_access_mode="token" if app_env == "prod" else "open",
            jobs_access_token="tok-prod-test" if app_env == "prod" else "",
        )
        runtime.settings.startup_recovery_mode = mode
        runtime.settings.startup_recovery_gate_ready = gate_ready
        return runtime

    def test_disabled_mode_marks_skipped_ready_and_live_stays_200(self):
        with TemporaryDirectory() as tmp:
            runtime = self._make_runtime(Path(tmp), mode="disabled")
            with patch.object(runtime.document_job_recovery_service, "run_startup_recovery") as mock_run:
                with TestClient(create_app(runtime)) as client:
                    live = client.get("/api/v1/health/live")
                    self.assertEqual(live.status_code, 200)
                    self.assertEqual(live.json()["status"], "ok")

                    ready = client.get("/api/v1/health/ready")
                    self.assertEqual(ready.status_code, 200)
                    checks = ready.json()["dependency_checks"]
                    self.assertEqual(checks["startup_recovery_mode"], "disabled")
                    self.assertEqual(checks["startup_recovery_status"], "skipped")
                    self.assertTrue(checks["startup_recovery_ready"])
                    self.assertEqual(checks["startup_recovery"]["skipped_reason"], "startup_recovery_disabled")
                mock_run.assert_not_called()

    def test_blocking_mode_completes_before_serving_first_request(self):
        with TemporaryDirectory() as tmp:
            runtime = self._make_runtime(Path(tmp), mode="blocking")
            queue = _DummyQueue()
            runtime.document_job_recovery_service.task_queue = queue
            now = datetime.now(timezone.utc)
            runtime.document_job_repository.create_document_job(
                DocumentJobRecord(
                    id="docjob_recover_block_01",
                    tenant_id="tenant_default",
                    company_id="company_default",
                    created_by="user_operator",
                    source_file_id="file_src_block_01",
                    template_version_id="default@2",
                    status="queued",
                    stage="uploaded",
                    created_at=now,
                    updated_at=now,
                )
            )
            with TestClient(create_app(runtime)) as client:
                checks = client.get("/api/v1/health/ready").json()["dependency_checks"]
                self.assertEqual(checks["startup_recovery_mode"], "blocking")
                self.assertEqual(checks["startup_recovery_status"], "succeeded")
                self.assertTrue(checks["startup_recovery_ready"])
                self.assertEqual(checks["startup_recovery"]["scanned_jobs"], 1)
                self.assertEqual(checks["startup_recovery"]["queued_jobs"], 1)
                self.assertEqual(queue.enqueued, ["docjob_recover_block_01"])

    def test_background_mode_with_gate_ready_blocks_job_creation_until_recovery_finishes(self):
        with TemporaryDirectory() as tmp:
            runtime = self._make_runtime(Path(tmp), mode="background", gate_ready=True, app_env="prod")
            entered = threading.Event()
            release = threading.Event()
            original_list = runtime.document_job_repository.list_active_or_unsettled_document_jobs

            def _slow_list_once():
                if not entered.is_set():
                    entered.set()
                    release.wait(timeout=5.0)
                return original_list()

            with patch.object(
                runtime.document_job_repository,
                "list_active_or_unsettled_document_jobs",
                side_effect=_slow_list_once,
            ):
                with TestClient(create_app(runtime)) as client:
                    self.assertTrue(entered.wait(timeout=3.0), "后台恢复未进入执行状态")
                    # /health/live 始终返回 200。
                    self.assertEqual(client.get("/api/v1/health/live").status_code, 200)

                    # 恢复进行中，/health/ready 与 POST /document-jobs 均体现阻断。
                    checks_running = client.get("/api/v1/health/ready").json()["dependency_checks"]
                    self.assertEqual(checks_running["startup_recovery_status"], "running")
                    self.assertFalse(checks_running["startup_recovery_ready"])
                    self.assertIn("startup_recovery_not_ready", checks_running["readiness_blockers"])
                    self.assertIn("startup_recovery_not_ready", checks_running["p0_document_jobs_blockers"])

                    operator_headers = build_auth_header(client)
                    source_file = _upload_pdf(client, operator_headers, "gated.pdf")
                    create_blocked = client.post(
                        "/api/v1/document-jobs",
                        headers=operator_headers,
                        json={"source_file_id": source_file["id"]},
                    )
                    self.assertEqual(create_blocked.status_code, 503)
                    self.assertIn("startup_recovery_not_ready", create_blocked.text)

                    # 放行恢复线程后，/health/ready 立即转为 ready。
                    release.set()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        checks_done = client.get("/api/v1/health/ready").json()["dependency_checks"]
                        if checks_done["startup_recovery_ready"]:
                            break
                        time.sleep(0.05)
                    self.assertEqual(checks_done["startup_recovery_status"], "succeeded")
                    self.assertTrue(checks_done["startup_recovery_ready"])
                    self.assertNotIn("startup_recovery_not_ready", checks_done["readiness_blockers"])

    def test_degraded_and_failed_recovery_surface_in_ready_and_ops_alerts_without_leaking_secrets(self):
        # 1) 单任务重投失败 -> degraded (warning)
        with TemporaryDirectory() as tmp:
            runtime = self._make_runtime(Path(tmp), mode="blocking")
            runtime.document_job_recovery_service.task_queue = _DummyQueue(fail_job_ids={"docjob_bad_01"})
            now = datetime.now(timezone.utc)
            runtime.document_job_repository.create_document_job(
                DocumentJobRecord(
                    id="docjob_bad_01",
                    tenant_id="tenant_default",
                    company_id="company_default",
                    created_by="user_operator",
                    source_file_id="file_src_bad_01",
                    template_version_id="default@2",
                    status="queued",
                    stage="uploaded",
                    created_at=now,
                    updated_at=now,
                )
            )
            with TestClient(create_app(runtime)) as client:
                admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                checks = client.get("/api/v1/health/ready").json()["dependency_checks"]
                self.assertEqual(checks["startup_recovery_status"], "degraded")
                self.assertTrue(checks["startup_recovery_ready"])
                self.assertIn("startup_recovery_degraded", checks["readiness_warnings"])

                alerts = client.get("/api/v1/health/ops-alerts", headers=admin_headers).json()["alerts"]
                matched = [a for a in alerts if a["code"] == "startup_recovery_degraded"]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0]["severity"], "warning")

        # 2) 顶层异常 -> failed (critical + 脱敏 error_code；gate_ready=True 时进入 blockers)
        with TemporaryDirectory() as tmp:
            runtime = self._make_runtime(Path(tmp), mode="blocking", gate_ready=True)
            runtime.document_job_recovery_service.task_queue = _DummyQueue()
            original_list = runtime.document_job_repository.list_active_or_unsettled_document_jobs
            failed_once = {"done": False}

            def _fail_first_list():
                if not failed_once["done"]:
                    failed_once["done"] = True
                    raise RuntimeError("mysql://secret_user:secret_pass@db/md2word down")
                return original_list()

            with patch.object(
                runtime.document_job_repository,
                "list_active_or_unsettled_document_jobs",
                side_effect=_fail_first_list,
            ):
                with TestClient(create_app(runtime)) as client:
                    admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                    ready_resp = client.get("/api/v1/health/ready")
                    self.assertEqual(ready_resp.status_code, 200)
                    checks = ready_resp.json()["dependency_checks"]
                    self.assertEqual(checks["startup_recovery_status"], "failed")
                    self.assertFalse(checks["startup_recovery_ready"])
                    self.assertEqual(checks["startup_recovery"]["error_code"], "RuntimeError")
                    self.assertIn("startup_recovery_failed", checks["readiness_blockers"])
                    # 绝不泄露原始凭据/连接串。
                    self.assertNotIn("secret_pass", ready_resp.text)

                    alerts_resp = client.get("/api/v1/health/ops-alerts", headers=admin_headers)
                    self.assertEqual(alerts_resp.status_code, 200)
                    self.assertNotIn("secret_pass", alerts_resp.text)
                    matched = [a for a in alerts_resp.json()["alerts"] if a["code"] == "startup_recovery_failed"]
                    self.assertEqual(len(matched), 1)
                    self.assertEqual(matched[0]["severity"], "critical")

    def test_startup_recovery_uses_narrow_queries_without_full_scan_and_cleans_terminal_callbacks(self):
        with TemporaryDirectory() as tmp:
            runtime = self._make_runtime(Path(tmp), mode="blocking")
            queue = _DummyQueue()
            runtime.document_job_recovery_service.task_queue = queue
            now = datetime.now(timezone.utc)
            # 1) 活跃排队任务；2) 已成功但残留 pending callback 的终态任务；3) 已成功且无 callback 的历史任务。
            runtime.document_job_repository.create_document_job(
                DocumentJobRecord(
                    id="docjob_narrow_active",
                    tenant_id="tenant_default",
                    company_id="company_default",
                    created_by="user_operator",
                    source_file_id="file_src_active",
                    template_version_id="default@2",
                    status="queued",
                    stage="uploaded",
                    created_at=now,
                    updated_at=now,
                )
            )
            runtime.document_job_repository.create_document_job(
                DocumentJobRecord(
                    id="docjob_narrow_terminal_cb",
                    tenant_id="tenant_default",
                    company_id="company_default",
                    created_by="user_operator",
                    source_file_id="file_src_term_cb",
                    template_version_id="default@2",
                    status="succeeded",
                    stage="completed",
                    created_at=now,
                    updated_at=now,
                )
            )
            runtime.document_job_repository.create_document_job(
                DocumentJobRecord(
                    id="docjob_narrow_terminal_clean",
                    tenant_id="tenant_default",
                    company_id="company_default",
                    created_by="user_operator",
                    source_file_id="file_src_term_clean",
                    template_version_id="default@2",
                    status="succeeded",
                    stage="completed",
                    created_at=now,
                    updated_at=now,
                )
            )
            runtime.document_job_callback_message_store.put_or_get_callback_message(
                DocumentJobCallbackMessage(
                    id="doccb_terminal_leftover",
                    job_id="docjob_narrow_terminal_cb",
                    job_retry_count=0,
                    dedupe_key="dedupe_terminal_leftover",
                    payload={"state": "done"},
                )
            )

            with patch.object(
                runtime.document_job_repository,
                "list_document_jobs",
                side_effect=AssertionError("启动恢复不得全表调用 list_document_jobs()"),
            ):
                full_result = runtime.document_job_recovery_service.run_startup_recovery(trace_id="startup")
                polling_result = runtime.document_job_recovery_service.run_startup_recovery(
                    trace_id="worker_startup",
                    polling_only=True,
                )

            self.assertEqual(full_result.scanned_jobs, 2)
            self.assertEqual(full_result.queued_jobs, 1)
            self.assertEqual(full_result.ignored_callback_messages, 1)
            self.assertEqual(queue.enqueued, ["docjob_narrow_active"])
            cb = runtime.document_job_callback_message_store.get_callback_message("doccb_terminal_leftover")
            assert cb is not None
            self.assertEqual(cb.status, "ignored")
            self.assertEqual(polling_result.scanned_jobs, 0)

    def test_startup_recovery_cluster_lock_prevents_concurrent_and_cooldown_duplicates(self):
        with TemporaryDirectory() as tmp:
            runtime = self._make_runtime(Path(tmp), mode="blocking")
            now = datetime.now(timezone.utc)
            runtime.document_job_repository.create_document_job(
                DocumentJobRecord(
                    id="docjob_cluster_01",
                    tenant_id="tenant_default",
                    company_id="company_default",
                    created_by="user_operator",
                    source_file_id="file_src_cluster_01",
                    template_version_id="default@2",
                    status="running",
                    stage="parsing",
                    mineru_batch_id="batch_cluster_01",
                    created_at=now,
                    updated_at=now,
                )
            )
            queue = _DummyQueue()
            lock_repo = runtime.file_retention_cleanup_lock_repository
            runtime.settings.startup_recovery_cooldown_seconds = 60

            svc_a = DocumentJobRecoveryService(
                runtime.settings,
                runtime.document_job_repository,
                runtime.document_job_event_repository,
                runtime.document_job_callback_message_store,
                queue,
                coordination_lock_repository=lock_repo,
            )
            svc_b = DocumentJobRecoveryService(
                runtime.settings,
                runtime.document_job_repository,
                runtime.document_job_event_repository,
                runtime.document_job_callback_message_store,
                queue,
                coordination_lock_repository=lock_repo,
            )

            # 1) 并发双实例启动恢复：持锁期间第二个实例跳过（startup_recovery_lock_held），仅投递一次。
            entered = threading.Event()
            release = threading.Event()
            orig_load = svc_a._load_startup_recovery_candidates

            def _slow_load(*, polling_only: bool):
                entered.set()
                release.wait(timeout=5.0)
                return orig_load(polling_only=polling_only)

            with patch.object(svc_a, "_load_startup_recovery_candidates", side_effect=_slow_load):
                holder_result = {}

                def _run_a():
                    holder_result["res"] = svc_a.run_startup_recovery(trace_id="api-a")

                thread_a = threading.Thread(target=_run_a)
                thread_a.start()
                self.assertTrue(entered.wait(timeout=3.0))

                second_result = svc_b.run_startup_recovery(trace_id="api-b")
                self.assertEqual(second_result.skipped_reason, "startup_recovery_lock_held")
                self.assertEqual(svc_b.startup_recovery_tracker.snapshot().status, "skipped")
                self.assertTrue(svc_b.startup_recovery_tracker.snapshot().ready)

                release.set()
                thread_a.join(timeout=5.0)
                self.assertFalse(thread_a.is_alive())

            self.assertEqual(holder_result["res"].queued_jobs, 1)
            self.assertEqual(queue.enqueued, ["docjob_cluster_01"])

            # 2) 冷却期内同作用域与 worker_polling 均跳过重复投递。
            cooldown_full = svc_b.run_startup_recovery(trace_id="api-c")
            self.assertEqual(cooldown_full.skipped_reason, "startup_recovery_recently_completed")
            cooldown_polling = svc_b.run_startup_recovery(trace_id="worker-1", polling_only=True)
            self.assertEqual(cooldown_polling.skipped_reason, "startup_recovery_recently_completed")
            self.assertEqual(queue.enqueued, ["docjob_cluster_01"])

            # 3) 前序失败（degraded）释放锁且不写入冷却，后续实例可立即接管。
            lock_record = lock_repo.get_lock(STARTUP_RECOVERY_FULL_LOCK_NAME)
            assert lock_record is not None
            lock_repo.save_lock(lock_record.model_copy(update={"metadata": {}}))
            failing_svc = DocumentJobRecoveryService(
                runtime.settings,
                runtime.document_job_repository,
                runtime.document_job_event_repository,
                runtime.document_job_callback_message_store,
                _DummyQueue(fail_job_ids={"docjob_cluster_01"}),
                coordination_lock_repository=lock_repo,
            )
            degraded_result = failing_svc.run_startup_recovery(trace_id="api-fail")
            self.assertEqual(degraded_result.failed_jobs, 1)
            after_fail_lock = lock_repo.get_lock(STARTUP_RECOVERY_FULL_LOCK_NAME)
            assert after_fail_lock is not None
            self.assertEqual(after_fail_lock.status, "released")
            self.assertNotIn("last_succeeded_at", after_fail_lock.metadata)

            takeover_result = svc_b.run_startup_recovery(trace_id="api-takeover")
            self.assertIsNone(takeover_result.skipped_reason)
            self.assertEqual(takeover_result.queued_jobs, 1)

    def test_api_shutdown_joins_background_recovery_before_closing_runtime_and_logs_close_errors(self):
        with TemporaryDirectory() as tmp:
            runtime = self._make_runtime(Path(tmp), mode="background")
            runtime.document_job_recovery_service.coordination_lock_repository = runtime.file_retention_cleanup_lock_repository
            runtime.document_job_recovery_service.task_queue = _DummyQueue()
            now = datetime.now(timezone.utc)
            for idx in range(2):
                runtime.document_job_repository.create_document_job(
                    DocumentJobRecord(
                        id=f"docjob_shutdown_{idx}",
                        tenant_id="tenant_default",
                        company_id="company_default",
                        created_by="user_operator",
                        source_file_id=f"file_shutdown_{idx}",
                        template_version_id="default@2",
                        status="queued",
                        stage="uploaded",
                        created_at=now + timedelta(seconds=idx),
                        updated_at=now + timedelta(seconds=idx),
                    )
                )

            events: list[str] = []
            entered = threading.Event()
            orig_preview = runtime.document_job_recovery_service.preview_replay

            def _slow_preview(job_id: str):
                entered.set()
                # 等待停机信号触发（模拟长恢复循环中收到 shutdown）。
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    time.sleep(0.02)
                    stop_ev = getattr(app.state, "startup_recovery_stop_event", None)
                    if stop_ev is not None and stop_ev.is_set():
                        break
                return orig_preview(job_id)

            orig_run = runtime.document_job_recovery_service.run_startup_recovery

            def _tracked_run(*args, **kwargs):
                try:
                    return orig_run(*args, **kwargs)
                finally:
                    events.append("recovery_exited")

            orig_close = AppRuntime.close

            def _tracked_close(self_runtime: AppRuntime):
                if self_runtime is runtime:
                    events.append("runtime_closed")
                orig_close(self_runtime)

            with patch.object(
                runtime.document_job_recovery_service, "preview_replay", side_effect=_slow_preview
            ), patch.object(
                runtime.document_job_recovery_service, "run_startup_recovery", side_effect=_tracked_run
            ), patch.object(
                AppRuntime, "close", autospec=True, side_effect=_tracked_close
            ), patch("app.main.build_runtime", return_value=runtime):
                app = create_app()
                with TestClient(app) as client:
                    self.assertEqual(client.get("/api/v1/health/live").status_code, 200)
                    self.assertTrue(entered.wait(timeout=3.0))
                # TestClient 退出触发 lifespan finally：恢复线程必须先退出，随后才调用 runtime.close()。
                self.assertEqual(events, ["recovery_exited", "runtime_closed"])
                snapshot = runtime.document_job_recovery_service.startup_recovery_tracker.snapshot()
                self.assertEqual(snapshot.status, "skipped")
                self.assertEqual(snapshot.skipped_reason, "startup_recovery_aborted_on_shutdown")
                lock_record = runtime.file_retention_cleanup_lock_repository.get_lock(STARTUP_RECOVERY_FULL_LOCK_NAME)
                assert lock_record is not None
                self.assertEqual(lock_record.status, "released")
                self.assertNotIn("last_succeeded_at", lock_record.metadata)

            # 验证 AppRuntime.close() 在单资源关闭抛错时记录脱敏告警且继续关闭其余资源。
            broken_queue = Mock()
            broken_queue.close.side_effect = RuntimeError("redis://:super-secret-pass@redis/0 closed")
            healthy_adapters = Mock()
            minimal_runtime = AppRuntime.__new__(AppRuntime)
            minimal_runtime.document_job_task_queue = broken_queue
            minimal_runtime.translation_batch_task_queue = None
            minimal_runtime.persistence_adapters = healthy_adapters
            log_stream = io.StringIO()
            handler = logging.StreamHandler(log_stream)
            sys_logger = logging.getLogger("system")
            sys_logger.addHandler(handler)
            try:
                minimal_runtime.close()
            finally:
                sys_logger.removeHandler(handler)
            healthy_adapters.close.assert_called_once()
            logged = log_stream.getvalue()
            self.assertIn("document_job_task_queue", logged)
            self.assertIn("RuntimeError", logged)
            self.assertNotIn("super-secret-pass", logged)
