"""第四批 Phase E 定向测试：启动恢复状态机（background/blocking/disabled）、/health/ready 门禁与 /health/ops-alerts。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.domains.document_jobs.models import DocumentJobRecord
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
            original_list = runtime.document_job_repository.list_document_jobs

            def _slow_list_once():
                if not entered.is_set():
                    entered.set()
                    release.wait(timeout=5.0)
                return original_list()

            with patch.object(runtime.document_job_repository, "list_document_jobs", side_effect=_slow_list_once):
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
            original_list = runtime.document_job_repository.list_document_jobs
            failed_once = {"done": False}

            def _fail_first_list():
                if not failed_once["done"]:
                    failed_once["done"] = True
                    raise RuntimeError("mysql://secret_user:secret_pass@db/md2word down")
                return original_list()

            with patch.object(
                runtime.document_job_repository,
                "list_document_jobs",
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
