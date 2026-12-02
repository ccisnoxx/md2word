"""第四批 Phase B 定向测试：任务删除可恢复状态机、全量 16 类历史产物覆盖、发布/共享保护与部分失败续删。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import get_args
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.domains.files.models import DocumentFileRecord, DocumentFileType
from app.domains.files.service import FileUploadService
from app.main import create_app
from tests.test_fastapi_jobs_backend import (
    build_auth_header,
    build_auth_users_json,
    build_test_runtime,
    make_pdf_bytes,
)
from tests.test_s3_physical_deletion import _FakeS3Client


def _canonical_key(tenant_id: str, job_id: str, file_type: str, file_id: str, filename: str) -> str:
    if file_type == "source_pdf":
        return f"document-files/{tenant_id}/{file_id}/{filename}"
    return f"document-jobs/{tenant_id}/{job_id}/{file_type}/{file_id}/{filename}"


def _seed_job_artifact(
    runtime,
    *,
    job,
    file_id: str,
    file_type: DocumentFileType,
    filename: str,
    content: bytes = b"artifact-bytes",
    status: str = "uploaded",
    storage_provider: str = "local_object",
    bucket: str = "local-objects",
    metadata: dict | None = None,
    write_local_object: bool = True,
) -> DocumentFileRecord:
    now = datetime.now(timezone.utc)
    key = _canonical_key(job.tenant_id, job.id, file_type, file_id, filename)
    record = DocumentFileRecord(
        id=file_id,
        tenant_id=job.tenant_id,
        company_id=job.company_id,
        job_id=job.id,
        file_type=file_type,
        original_filename=filename,
        mime_type="application/octet-stream",
        storage_provider=storage_provider,
        bucket=bucket,
        object_key=key,
        size_bytes=len(content),
        checksum_sha256="sha256:" + ("a" * 64),
        etag="etag-test",
        status=status,
        uploaded_by=job.created_by,
        created_at=now,
        updated_at=now,
        expires_at=now + timedelta(days=30),
        metadata=dict(metadata or {}),
    )
    if write_local_object and storage_provider == "local_object":
        path = runtime.file_upload_service.resolve_file_object_path(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return runtime.document_file_repository.create_document_file(record)


def _upload_pdf(client: TestClient, headers: dict[str, str], filename: str = "demo.pdf") -> dict:
    payload = make_pdf_bytes(page_count=1)
    init_resp = client.post(
        "/api/v1/files/upload-url",
        headers=headers,
        json={
            "filename": filename,
            "mime_type": "application/pdf",
            "size_bytes": len(payload),
        },
    )
    assert init_resp.status_code == 201, init_resp.text
    upload_path = init_resp.json()["upload_url"].replace("http://testserver", "")
    put_resp = client.put(
        upload_path,
        headers={**headers, "Content-Type": "application/pdf"},
        content=payload,
    )
    assert put_resp.status_code == 201, put_resp.text
    return put_resp.json()["file"]


class DocumentJobDeletionStateMachineTests(TestCase):
    def _build_runtime_and_job(
        self,
        temp_dir: Path,
        *,
        jobs_repository_backend: str = "file",
        extra_runtime_kwargs: dict | None = None,
    ):
        runtime = build_test_runtime(
            temp_dir,
            jobs_repository_backend=jobs_repository_backend,
            jobs_artifact_storage_backend="local_object",
            auth_jwt_secret_key="test-jwt-secret",
            auth_internal_users_json=build_auth_users_json(),
            document_jobs_worker_backend="eager",
            **(extra_runtime_kwargs or {}),
        )
        app = create_app(runtime)
        return runtime, app

    def test_delete_covers_all_16_file_types_historical_generations_and_terminal_pending_upload(self):
        with TemporaryDirectory() as tmp:
            runtime, app = self._build_runtime_and_job(Path(tmp), jobs_repository_backend="database")
            with TestClient(app) as client:
                operator_headers = build_auth_header(client)
                admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                source_file = _upload_pdf(client, operator_headers, "all-types.pdf")
                create_resp = client.post(
                    "/api/v1/document-jobs",
                    headers=operator_headers,
                    json={"source_file_id": source_file["id"]},
                )
                self.assertEqual(create_resp.status_code, 201)
                job_id = create_resp.json()["job_id"]
                job = runtime.document_job_repository.get_document_job(job_id)
                assert job is not None

                # 为全部 16 类 DocumentFileType（含多代旧 IR、降级 IR、图片、质检、翻译批次、日志、调试包与终态 pending_upload）播种实物。
                seeded_ids: list[str] = []
                for idx, file_type in enumerate(get_args(DocumentFileType)):
                    if file_type == "source_pdf":
                        continue
                    fid = f"file_alltypes_{idx:02d}"
                    _seed_job_artifact(
                        runtime,
                        job=job,
                        file_id=fid,
                        file_type=file_type,
                        filename=f"hist_{idx:02d}_{file_type}.bin",
                    )
                    seeded_ids.append(fid)
                # 再额外添加一个旧代落选 pending_upload 内部产物。
                pending_fid = "file_pending_candidate_old"
                _seed_job_artifact(
                    runtime,
                    job=job,
                    file_id=pending_fid,
                    file_type="generated_word",
                    filename="orphan_candidate.docx",
                    status="pending_upload",
                )
                seeded_ids.append(pending_fid)

                preview_resp = client.post(f"/api/v1/document-jobs/{job_id}/delete-preview", headers=admin_headers)
                self.assertEqual(preview_resp.status_code, 200)
                preview = preview_resp.json()
                self.assertEqual(preview["deletion_state"], "active")
                preview_by_id = {item["file_id"]: item for item in preview["files"]}
                for fid in seeded_ids:
                    self.assertIn(fid, preview_by_id, f"遗漏历史产物 {fid}")
                    self.assertEqual(preview_by_id[fid]["action"], "delete")
                    # 公开响应不得泄漏任何存储路径或 object_key。
                    self.assertNotIn("object_key", preview_by_id[fid])

                exec_resp = client.post(
                    f"/api/v1/document-jobs/{job_id}/delete",
                    headers=admin_headers,
                    json={"preview_hash": preview["preview_hash"]},
                )
                self.assertEqual(exec_resp.status_code, 200)
                executed = exec_resp.json()
                self.assertEqual(executed["deletion_state"], "deleted")
                self.assertEqual(executed["totals"]["failed"], 0)
                self.assertGreaterEqual(executed["totals"]["deleted"], len(seeded_ids))
                for item in executed["files"]:
                    self.assertNotIn("object_key", item)
                self.assertNotIn("object_key", executed["job"]["deletion_summary"] or {})

            stored_job = runtime.document_job_repository.get_document_job(job_id)
            assert stored_job is not None
            self.assertEqual(stored_job.effective_deletion_state, "deleted")
            self.assertIsNotNone(stored_job.deleted_at)
            for fid in seeded_ids:
                stored_file = runtime.document_file_repository.get_document_file(fid)
                assert stored_file is not None
                self.assertEqual(stored_file.status, "deleted")
                self.assertFalse(runtime.file_upload_service.resolve_file_object_path(stored_file).exists())

    def test_delete_preview_and_execute_preserve_publication_protected_and_shared_files(self):
        with TemporaryDirectory() as tmp:
            runtime, app = self._build_runtime_and_job(Path(tmp), jobs_repository_backend="database")
            with TestClient(app) as client:
                operator_headers = build_auth_header(client)
                admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                shared_source = _upload_pdf(client, operator_headers, "shared.pdf")
                job1_id = client.post(
                    "/api/v1/document-jobs",
                    headers=operator_headers,
                    json={"source_file_id": shared_source["id"]},
                ).json()["job_id"]
                clone_resp = client.post(
                    f"/api/v1/document-jobs/{job1_id}/clone",
                    headers=operator_headers,
                    json={},
                )
                self.assertEqual(clone_resp.status_code, 201, clone_resp.text)
                job2_id = clone_resp.json()["job_id"]
                self.assertNotEqual(job1_id, job2_id)

                job1 = runtime.document_job_repository.get_document_job(job1_id)
                assert job1 is not None
                protected_file = _seed_job_artifact(
                    runtime,
                    job=job1,
                    file_id="file_pub_protected",
                    file_type="generated_word",
                    filename="published.docx",
                )
                removable_log = _seed_job_artifact(
                    runtime,
                    job=job1,
                    file_id="file_owned_log",
                    file_type="ai_call_log",
                    filename="call.json",
                )

                with patch.object(
                    runtime.document_file_repository,
                    "is_document_file_protected",
                    side_effect=lambda fid: fid == protected_file.id,
                ):
                    preview_resp = client.post(f"/api/v1/document-jobs/{job1_id}/delete-preview", headers=admin_headers)
                    self.assertEqual(preview_resp.status_code, 200)
                    preview_by_id = {item["file_id"]: item for item in preview_resp.json()["files"]}
                    self.assertEqual(preview_by_id[shared_source["id"]]["action"], "keep")
                    self.assertEqual(preview_by_id[shared_source["id"]]["keep_category"], "shared_resource")
                    self.assertEqual(preview_by_id[protected_file.id]["action"], "keep")
                    self.assertEqual(preview_by_id[protected_file.id]["keep_category"], "publication_protected")
                    self.assertEqual(preview_by_id[removable_log.id]["action"], "delete")

                    exec_resp = client.post(
                        f"/api/v1/document-jobs/{job1_id}/delete",
                        headers=admin_headers,
                        json={"preview_hash": preview_resp.json()["preview_hash"]},
                    )
                    self.assertEqual(exec_resp.status_code, 200)
                    self.assertEqual(exec_resp.json()["deletion_state"], "deleted")

            self.assertEqual(runtime.document_file_repository.get_document_file(removable_log.id).status, "deleted")
            self.assertEqual(runtime.document_file_repository.get_document_file(protected_file.id).status, "uploaded")
            self.assertTrue(runtime.file_upload_service.resolve_file_object_path(protected_file).exists())
            shared_record = runtime.document_file_repository.get_document_file(shared_source["id"])
            assert shared_record is not None
            self.assertEqual(shared_record.status, "uploaded")
            self.assertTrue(runtime.file_upload_service.resolve_file_object_path(shared_record).exists())

    def test_delete_handles_more_than_60_files_via_chunked_execution(self):
        with TemporaryDirectory() as tmp:
            runtime, app = self._build_runtime_and_job(Path(tmp), jobs_repository_backend="file")
            with TestClient(app) as client:
                operator_headers = build_auth_header(client)
                admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                source_file = _upload_pdf(client, operator_headers, "many-pages.pdf")
                job_id = client.post(
                    "/api/v1/document-jobs",
                    headers=operator_headers,
                    json={"source_file_id": source_file["id"]},
                ).json()["job_id"]
                job = runtime.document_job_repository.get_document_job(job_id)
                assert job is not None

                bulk_ids = []
                for idx in range(65):
                    fid = f"file_bulk_{idx:03d}"
                    _seed_job_artifact(
                        runtime,
                        job=job,
                        file_id=fid,
                        file_type="word_preview_page",
                        filename=f"page_{idx:03d}.png",
                    )
                    bulk_ids.append(fid)

                preview_resp = client.post(f"/api/v1/document-jobs/{job_id}/delete-preview", headers=admin_headers)
                self.assertEqual(preview_resp.status_code, 200)
                exec_resp = client.post(
                    f"/api/v1/document-jobs/{job_id}/delete",
                    headers=admin_headers,
                    json={"preview_hash": preview_resp.json()["preview_hash"]},
                )
                self.assertEqual(exec_resp.status_code, 200)
                payload = exec_resp.json()
                self.assertEqual(payload["deletion_state"], "deleted")
                self.assertEqual(payload["totals"]["failed"], 0)
                self.assertGreaterEqual(payload["totals"]["deleted"], 65)

            for fid in bulk_ids:
                self.assertEqual(runtime.document_file_repository.get_document_file(fid).status, "deleted")

    def test_partial_local_delete_failure_transitions_to_delete_failed_isolates_job_and_recovers_on_retry(self):
        for backend in ("file", "database"):
            with self.subTest(backend=backend), TemporaryDirectory() as tmp:
                runtime, app = self._build_runtime_and_job(Path(tmp), jobs_repository_backend=backend)
                with TestClient(app) as client:
                    operator_headers = build_auth_header(client)
                    admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                    source_file = _upload_pdf(client, operator_headers, f"partial-{backend}.pdf")
                    job_id = client.post(
                        "/api/v1/document-jobs",
                        headers=operator_headers,
                        json={"source_file_id": source_file["id"]},
                    ).json()["job_id"]
                    job = runtime.document_job_repository.get_document_job(job_id)
                    assert job is not None

                    flaky_file = _seed_job_artifact(
                        runtime,
                        job=job,
                        file_id="file_flaky_local",
                        file_type="quality_report",
                        filename="flaky.json",
                    )
                    good_file = _seed_job_artifact(
                        runtime,
                        job=job,
                        file_id="file_good_local",
                        file_type="ai_call_log",
                        filename="good.json",
                    )

                    preview_1 = client.post(f"/api/v1/document-jobs/{job_id}/delete-preview", headers=admin_headers)
                    self.assertEqual(preview_1.status_code, 200)

                    # 注入仅针对 flaky_file 物理路径的 unlink OSError，真实演练保留 deletion_claim 与续删接管。
                    flaky_path = runtime.file_upload_service.resolve_file_object_path(flaky_file)
                    original_unlink = Path.unlink

                    def _flaky_unlink(path_self: Path, *args, **kwargs):
                        if path_self.resolve() == flaky_path.resolve():
                            raise OSError("simulated disk permission error")
                        return original_unlink(path_self, *args, **kwargs)

                    with patch.object(Path, "unlink", autospec=True, side_effect=_flaky_unlink):
                        exec_1 = client.post(
                            f"/api/v1/document-jobs/{job_id}/delete",
                            headers=admin_headers,
                            json={"preview_hash": preview_1.json()["preview_hash"]},
                        )

                    self.assertEqual(exec_1.status_code, 200)
                    body_1 = exec_1.json()
                    self.assertEqual(body_1["deletion_state"], "delete_failed")
                    self.assertIsNone(body_1["job"]["deleted_at"])
                    self.assertEqual(body_1["totals"]["failed"], 1)
                    failed_items = [item for item in body_1["files"] if item["outcome"] == "failed"]
                    self.assertEqual(len(failed_items), 1)
                    self.assertEqual(failed_items[0]["file_id"], flaky_file.id)
                    self.assertTrue(failed_items[0]["error_code"])
                    for item in body_1["files"]:
                        self.assertNotIn("object_key", item)
                    self.assertNotIn("object_key", body_1["job"]["deletion_summary"] or {})
                    self.assertNotIn("simulated disk permission error", exec_1.text)

                    # delete_failed 状态下应立即对默认列表与所有非删除动作隔离。
                    list_ids = [item["id"] for item in client.get("/api/v1/document-jobs", headers=admin_headers).json()["items"]]
                    self.assertNotIn(job_id, list_ids)
                    self.assertIn(client.get(f"/api/v1/document-jobs/{job_id}/download-url", headers=admin_headers).status_code, (404, 409))
                    self.assertIn(client.delete(f"/api/v1/document-jobs/{job_id}", headers=admin_headers).status_code, (404, 409))
                    self.assertIn(client.post(f"/api/v1/document-jobs/{job_id}/clone", headers=admin_headers).status_code, (404, 409))

                    stored_mid = runtime.document_job_repository.get_document_job(job_id)
                    assert stored_mid is not None
                    self.assertEqual(stored_mid.effective_deletion_state, "delete_failed")
                    self.assertIsNone(stored_mid.deleted_at)
                    mid_events = runtime.document_job_event_repository.list_document_job_events(job_id)
                    self.assertTrue(any(ev.event_type == "job_delete_failed" for ev in mid_events))
                    self.assertEqual(runtime.document_file_repository.get_document_file(good_file.id).status, "deleted")
                    self.assertEqual(runtime.document_file_repository.get_document_file(flaky_file.id).status, "uploaded")

                    # 故障排除后，Admin 可复用原 delete-preview → delete 断点续删收敛为 deleted。
                    preview_2 = client.post(f"/api/v1/document-jobs/{job_id}/delete-preview", headers=admin_headers)
                    self.assertEqual(preview_2.status_code, 200)
                    p2_body = preview_2.json()
                    self.assertEqual(p2_body["deletion_state"], "delete_failed")
                    p2_by_id = {item["file_id"]: item for item in p2_body["files"]}
                    self.assertEqual(p2_by_id[flaky_file.id]["action"], "delete")
                    self.assertEqual(p2_by_id[good_file.id]["action"], "keep")
                    self.assertEqual(p2_by_id[good_file.id]["keep_category"], "already_deleted")

                    exec_2 = client.post(
                        f"/api/v1/document-jobs/{job_id}/delete",
                        headers=admin_headers,
                        json={"preview_hash": p2_body["preview_hash"]},
                    )
                    self.assertEqual(exec_2.status_code, 200)
                    body_2 = exec_2.json()
                    self.assertEqual(body_2["deletion_state"], "deleted")
                    self.assertIsNotNone(body_2["job"]["deleted_at"])
                    self.assertEqual(body_2["totals"]["failed"], 0)

                    # 收敛 deleted 后不可再删除。
                    preview_3 = client.post(f"/api/v1/document-jobs/{job_id}/delete-preview", headers=admin_headers)
                    self.assertEqual(preview_3.status_code, 409)

                stored_done = runtime.document_job_repository.get_document_job(job_id)
                assert stored_done is not None
                self.assertEqual(stored_done.effective_deletion_state, "deleted")
                self.assertIsNotNone(stored_done.deleted_at)
                done_events = runtime.document_job_event_repository.list_document_job_events(job_id)
                self.assertTrue(any(ev.event_type == "job_deleted" for ev in done_events))
                self.assertEqual(runtime.document_file_repository.get_document_file(flaky_file.id).status, "deleted")

    def test_s3_verification_failure_causes_delete_failed_and_retry_reclaims_claim_to_converge(self):
        with TemporaryDirectory() as tmp:
            runtime, app = self._build_runtime_and_job(
                Path(tmp),
                jobs_repository_backend="database",
                extra_runtime_kwargs={
                    "integration_s3_deletion_enabled": True,
                    "integration_s3_deletion_dry_run": False,
                    "integration_s3_deletion_kill_switch": False,
                },
            )
            fake_s3 = _FakeS3Client()
            with TestClient(app) as client:
                operator_headers = build_auth_header(client)
                admin_headers = build_auth_header(client, username="admin", password="admin-pass")
                source_file = _upload_pdf(client, operator_headers, "s3-retry.pdf")
                job_id = client.post(
                    "/api/v1/document-jobs",
                    headers=operator_headers,
                    json={"source_file_id": source_file["id"]},
                ).json()["job_id"]
                job = runtime.document_job_repository.get_document_job(job_id)
                assert job is not None

                s3_file = _seed_job_artifact(
                    runtime,
                    job=job,
                    file_id="file_s3_verify_retry",
                    file_type="generated_word",
                    filename="remote.docx",
                    storage_provider="s3",
                    bucket="prod-bucket",
                    write_local_object=False,
                )
                fake_s3.put_fake("prod-bucket", s3_file.object_key, etag="etag-test")
                fake_s3.fail_second_head_still_present = True

                with patch.object(FileUploadService, "_s3_client", return_value=fake_s3):
                    preview_1 = client.post(f"/api/v1/document-jobs/{job_id}/delete-preview", headers=admin_headers)
                    self.assertEqual(preview_1.status_code, 200)
                    exec_1 = client.post(
                        f"/api/v1/document-jobs/{job_id}/delete",
                        headers=admin_headers,
                        json={"preview_hash": preview_1.json()["preview_hash"]},
                    )
                    self.assertEqual(exec_1.status_code, 200)
                    self.assertEqual(exec_1.json()["deletion_state"], "delete_failed")
                    self.assertEqual(exec_1.json()["totals"]["failed"], 1)
                    # S3 二次验证失败，元数据绝不能标 deleted。
                    self.assertEqual(runtime.document_file_repository.get_document_file(s3_file.id).status, "uploaded")

                    # 恢复 S3 后端一致性后再次重试，收敛为 deleted。
                    fake_s3.fail_second_head_still_present = False
                    preview_2 = client.post(f"/api/v1/document-jobs/{job_id}/delete-preview", headers=admin_headers)
                    self.assertEqual(preview_2.status_code, 200)
                    exec_2 = client.post(
                        f"/api/v1/document-jobs/{job_id}/delete",
                        headers=admin_headers,
                        json={"preview_hash": preview_2.json()["preview_hash"]},
                    )
                    self.assertEqual(exec_2.status_code, 200)
                    self.assertEqual(exec_2.json()["deletion_state"], "deleted")
                    self.assertEqual(exec_2.json()["totals"]["failed"], 0)

            s3_after = runtime.document_file_repository.get_document_file(s3_file.id)
            assert s3_after is not None
            self.assertEqual(s3_after.status, "deleted")
            self.assertIn("s3_delete_receipt", s3_after.metadata)
            self.assertEqual(s3_after.metadata["s3_delete_receipt"]["outcome"], "deleted")
