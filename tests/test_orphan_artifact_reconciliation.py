"""第四批 Phase C 定向测试：写路径即时回滚止血、6 类孤儿扫描、宽限期保护、双阶段对账与 CLI 冒烟。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.domains.files.models import DocumentFileRecord
from app.domains.files.orphan_reconciliation import (
    ORPHAN_RECONCILE_CONFIRMATION_PHRASE,
    OrphanReconciliationService,
)
from app.domains.files.service import FileUploadService
from app.main import create_app
from tests.test_document_job_deletion_state_machine import _canonical_key, _seed_job_artifact, _upload_pdf
from tests.test_fastapi_jobs_backend import (
    build_auth_header,
    build_auth_users_json,
    build_test_runtime,
)
from tests.test_s3_physical_deletion import _FakeS3Client


def _age_file_mtime(path: Path, seconds_ago: int) -> None:
    past = (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).timestamp()
    os.utime(path, (past, past))


class OrphanArtifactReconciliationTests(TestCase):
    def test_register_generated_content_rolls_back_local_object_when_metadata_write_fails(self):
        with TemporaryDirectory() as tmp:
            runtime = build_test_runtime(
                Path(tmp),
                jobs_repository_backend="database",
                jobs_artifact_storage_backend="local_object",
            )
            root = runtime.file_upload_service.local_storage_roots()["local_object"]
            with patch.object(
                runtime.document_file_repository,
                "create_document_file",
                side_effect=RuntimeError("simulated db outage"),
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated db outage"):
                    runtime.file_upload_service.register_generated_content(
                        tenant_id="tenant_default",
                        company_id="company_default",
                        job_id="docjob_rollback_01",
                        created_by="user_operator",
                        file_type="quality_report",
                        filename="report.json",
                        mime_type="application/json",
                        content=b'{"ok":true}',
                    )
            # 元数据写入失败后，物理目录中不得遗留本次新写对象。
            leftovers = [p for p in root.rglob("*") if p.is_file()]
            self.assertEqual(leftovers, [])

    def test_scan_and_reconcile_six_categories_grace_period_and_explicit_non_authoritative_gate(self):
        with TemporaryDirectory() as tmp:
            runtime = build_test_runtime(
                Path(tmp),
                jobs_repository_backend="database",
                jobs_artifact_storage_backend="local_object",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=build_auth_users_json(),
                document_jobs_worker_backend="eager",
                jobs_artifact_s3_bucket="prod-bucket",
                integration_s3_deletion_enabled=True,
                integration_s3_deletion_dry_run=False,
                integration_s3_deletion_kill_switch=False,
            )
            runtime.settings.file_deletion_claim_lease_seconds = 60
            app = create_app(runtime)
            fake_s3 = _FakeS3Client()
            old_ts = datetime.now(timezone.utc) - timedelta(hours=3)
            fake_s3.uploads.append(
                {
                    "Key": "document-files/tenant_default/file_mpu_01/huge.pdf",
                    "UploadId": "mpu_stale_001",
                    "Initiated": old_ts,
                }
            )

            with TestClient(app) as client:
                operator_headers = build_auth_header(client)
                admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                source_file = _upload_pdf(client, operator_headers, "orphan-demo.pdf")
                job_id = client.post(
                    "/api/v1/document-jobs",
                    headers=operator_headers,
                    json={"source_file_id": source_file["id"]},
                ).json()["job_id"]
                job = runtime.document_job_repository.get_document_job(job_id)
                assert job is not None

                # 1. storage_object_without_metadata：超宽限期 + 宽限期内各 1 个。
                obj_root = runtime.file_upload_service.local_storage_roots()["local_object"]
                old_orphan_path = obj_root / "document-jobs/tenant_default/docjob_ghost/quality_report/file_ghost_01/ghost.json"
                old_orphan_path.parent.mkdir(parents=True, exist_ok=True)
                old_orphan_path.write_bytes(b"ghost")
                _age_file_mtime(old_orphan_path, seconds_ago=7200)

                fresh_orphan_path = obj_root / "document-jobs/tenant_default/docjob_ghost/quality_report/file_fresh_01/fresh.json"
                fresh_orphan_path.parent.mkdir(parents=True, exist_ok=True)
                fresh_orphan_path.write_bytes(b"fresh")

                # 2. metadata_without_storage_object（缺物理对象，超过宽限期）
                meta_only = _seed_job_artifact(
                    runtime,
                    job=job,
                    file_id="file_meta_missing_obj",
                    file_type="ai_call_log",
                    filename="missing.json",
                    write_local_object=False,
                )
                runtime.document_file_repository.update_document_file(meta_only.id, updated_at=old_ts)

                # 3. stale_pending_upload（未完成上传 / CAS 落选候选）
                stale_pending = _seed_job_artifact(
                    runtime,
                    job=job,
                    file_id="file_stale_pending_01",
                    file_type="generated_word",
                    filename="lost_cas.docx",
                    status="pending_upload",
                    metadata={"document_job_result_protocol": 1},
                )
                runtime.document_file_repository.update_document_file(stale_pending.id, updated_at=old_ts)

                # 4. stale_deletion_claim（悬挂 deletion_claim 超过租约与宽限期）
                stale_claim = _seed_job_artifact(
                    runtime,
                    job=job,
                    file_id="file_stale_claim_01",
                    file_type="quality_report",
                    filename="stuck.json",
                )
                runtime.document_file_repository.reserve_document_file_deletion(
                    stale_claim.id,
                    claim_id="claim_stuck_01",
                    now=old_ts,
                )

                # 5. non_authoritative_obsolete（终态任务的历史旧代非权威产物）
                obsolete_ir = _seed_job_artifact(
                    runtime,
                    job=job,
                    file_id="file_obsolete_ir_01",
                    file_type="document_ir",
                    filename="old_gen.ir.json",
                )
                runtime.document_file_repository.update_document_file(obsolete_ir.id, updated_at=old_ts)

                # 受发布保护的非权威文件绝不能进入孤儿候选。
                protected_old = _seed_job_artifact(
                    runtime,
                    job=job,
                    file_id="file_protected_old_01",
                    file_type="generated_word",
                    filename="pub_keep.docx",
                )
                runtime.document_file_repository.update_document_file(protected_old.id, updated_at=old_ts)

                # 非 Admin 禁止访问。
                self.assertEqual(client.post("/api/v1/files/orphans/scan", headers=operator_headers).status_code, 403)

                with patch.object(FileUploadService, "_s3_client", return_value=fake_s3), patch.object(
                    runtime.document_file_repository,
                    "is_document_file_protected",
                    side_effect=lambda fid: fid == protected_old.id,
                ):
                    scan_resp = client.post(
                        "/api/v1/files/orphans/scan",
                        headers=admin_headers,
                        json={"grace_seconds": 3600, "include_s3": True},
                    )
                    self.assertEqual(scan_resp.status_code, 200, scan_resp.text)
                    scan = scan_resp.json()
                    counts = scan["counts_by_category"]
                    self.assertEqual(counts["storage_object_without_metadata"], 1)
                    self.assertEqual(counts["metadata_without_storage_object"], 1)
                    self.assertEqual(counts["stale_pending_upload"], 1)
                    self.assertEqual(counts["stale_deletion_claim"], 1)
                    self.assertEqual(counts["non_authoritative_obsolete"], 1)
                    self.assertEqual(counts["stale_multipart_uploads"], 1)
                    # 宽限期内对象和受发布保护文件均不得命中。
                    candidate_file_ids = {c["file_id"] for c in scan["candidates"] if c["file_id"]}
                    self.assertNotIn(protected_old.id, candidate_file_ids)
                    self.assertNotIn(job.result_file_id, candidate_file_ids)
                    # 公开响应不泄露绝对路径。
                    self.assertNotIn(str(obj_root), scan_resp.text)

                    # dry_run 默认无副作用。
                    dry_resp = client.post(
                        "/api/v1/files/orphans/reconcile",
                        headers=admin_headers,
                        json={"grace_seconds": 3600, "include_s3": True},
                    )
                    self.assertEqual(dry_resp.status_code, 200)
                    dry_body = dry_resp.json()
                    self.assertTrue(dry_body["dry_run"])
                    self.assertFalse(dry_body["safety"]["physical_delete_executed"])
                    self.assertTrue(old_orphan_path.exists())
                    self.assertTrue(fresh_orphan_path.exists())

                    # preview_hash 不匹配应返回 409。
                    bad_hash_resp = client.post(
                        "/api/v1/files/orphans/reconcile",
                        headers=admin_headers,
                        json={
                            "dry_run": False,
                            "grace_seconds": 3600,
                            "include_s3": True,
                            "preview_hash": "deadbeef",
                            "reason": "test stale hash",
                            "confirmation": ORPHAN_RECONCILE_CONFIRMATION_PHRASE,
                        },
                    )
                    self.assertEqual(bad_hash_resp.status_code, 409)

                    # 默认 categories（不含 non_authoritative_obsolete）执行对账。
                    exec_default = client.post(
                        "/api/v1/files/orphans/reconcile",
                        headers=admin_headers,
                        json={
                            "dry_run": False,
                            "grace_seconds": 3600,
                            "include_s3": True,
                            "preview_hash": dry_body["preview_hash"],
                            "reason": "clean confirmed orphans",
                            "confirmation": ORPHAN_RECONCILE_CONFIRMATION_PHRASE,
                        },
                    )
                    self.assertEqual(exec_default.status_code, 200, exec_default.text)
                    exec_body = exec_default.json()
                    self.assertEqual(exec_body["totals"]["failed"], 0)
                    self.assertEqual(exec_body["totals"]["reconciled"], 5)
                    self.assertFalse(old_orphan_path.exists())
                    self.assertTrue(fresh_orphan_path.exists())
                    self.assertEqual(runtime.document_file_repository.get_document_file(meta_only.id).status, "deleted")
                    self.assertEqual(runtime.document_file_repository.get_document_file(stale_pending.id).status, "deleted")
                    self.assertEqual(runtime.document_file_repository.get_document_file(stale_claim.id).status, "deleted")
                    self.assertEqual(len(fake_s3.aborted_uploads), 1)
                    # 未显式指定 non_authoritative_obsolete 时必须保持不动。
                    self.assertEqual(runtime.document_file_repository.get_document_file(obsolete_ir.id).status, "uploaded")

                    # 显式指定 categories=["non_authoritative_obsolete"] 才允许清理历史非权威产物。
                    obs_scan = client.post(
                        "/api/v1/files/orphans/scan",
                        headers=admin_headers,
                        json={"categories": ["non_authoritative_obsolete"], "grace_seconds": 3600},
                    ).json()
                    obs_exec = client.post(
                        "/api/v1/files/orphans/reconcile",
                        headers=admin_headers,
                        json={
                            "dry_run": False,
                            "categories": ["non_authoritative_obsolete"],
                            "grace_seconds": 3600,
                            "preview_hash": obs_scan["preview_hash"],
                            "reason": "prune old non-authoritative ir",
                            "confirmation": ORPHAN_RECONCILE_CONFIRMATION_PHRASE,
                        },
                    )
                    self.assertEqual(obs_exec.status_code, 200, obs_exec.text)
                    self.assertEqual(runtime.document_file_repository.get_document_file(obsolete_ir.id).status, "deleted")
                    self.assertEqual(runtime.document_file_repository.get_document_file(protected_old.id).status, "uploaded")

            audit_actions = [ev.action for ev in runtime.audit_event_repository.list_audit_events()]
            self.assertIn("file_orphan.reconcile", audit_actions)

    def test_cli_reconcile_orphan_artifacts_dry_run_smoke(self):
        with TemporaryDirectory() as tmp:
            env = {
                **os.environ,
                "JOBS_REPOSITORY_BACKEND": "file",
                "JOBS_ARTIFACT_STORAGE_BACKEND": "local_object",
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parents[1] / "scripts/ops/reconcile_orphan_artifacts.py"),
                    "--data-dir",
                    tmp,
                    "--grace-seconds",
                    "60",
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["mode"], "dry_run_scan")
            self.assertEqual(parsed["grace_seconds"], 60)
            self.assertTrue(parsed["safety"]["read_only"])
            self.assertIn("preview_hash", parsed)
