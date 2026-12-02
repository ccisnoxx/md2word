"""第四批 Phase A 定向测试：幂等 S3 物理删除闭环、三层安全门控、Multipart 中止与悬挂删除预留接管。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from botocore.exceptions import ClientError

from app.domains.files.models import DocumentFileRecord
from app.domains.files.s3_deletion import S3ObjectDeleter
from app.domains.files.service import (
    FileUploadService,
    RETENTION_DELETE_CONFIRMATION_PHRASE,
)
from tests.test_fastapi_jobs_backend import build_test_runtime


def _client_error(code: str, status_code: int, *, headers: dict[str, str] | None = None) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": "mock s3 error"},
            "ResponseMetadata": {
                "HTTPStatusCode": status_code,
                "RequestId": f"req-{code.lower()}",
                "HTTPHeaders": headers or {},
            },
        },
        "S3Operation",
    )


class _FakeS3Client:
    """可控内存 S3 客户端：支持版本化对象、ETag、DeleteMarker、二次验证故障与 Multipart。"""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str, str | None], dict[str, object]] = {}
        self.uploads: list[dict[str, object]] = []
        self.aborted_uploads: list[tuple[str, str, str]] = []
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.fail_second_head_still_present: bool = False
        self.delete_error: Exception | None = None

    def put_fake(
        self,
        bucket: str,
        key: str,
        *,
        etag: str = "etag-1",
        version_id: str | None = None,
    ) -> None:
        self.objects[(bucket, key, version_id)] = {"ETag": f'"{etag}"', "VersionId": version_id}

    def head_object(self, **kwargs):
        self.calls.append(("head_object", dict(kwargs)))
        bucket = kwargs["Bucket"]
        key = kwargs["Key"]
        version_id = kwargs.get("VersionId")
        entry = self.objects.get((bucket, key, version_id))
        if entry is None:
            raise _client_error("NoSuchKey", 404)
        response = {
            "ETag": entry["ETag"],
            "ResponseMetadata": {"HTTPStatusCode": 200, "RequestId": "req-head-ok"},
        }
        if entry.get("VersionId"):
            response["VersionId"] = entry["VersionId"]
        return response

    def delete_object(self, **kwargs):
        self.calls.append(("delete_object", dict(kwargs)))
        if self.delete_error is not None:
            raise self.delete_error
        bucket = kwargs["Bucket"]
        key = kwargs["Key"]
        version_id = kwargs.get("VersionId")
        if not self.fail_second_head_still_present:
            self.objects.pop((bucket, key, version_id), None)
        response: dict[str, object] = {
            "DeleteMarker": version_id is None,
            "ResponseMetadata": {"HTTPStatusCode": 204, "RequestId": "req-del-ok"},
        }
        if version_id is not None:
            response["VersionId"] = version_id
        return response

    def list_objects_v2(self, **kwargs):
        self.calls.append(("list_objects_v2", dict(kwargs)))
        bucket = kwargs["Bucket"]
        prefix = kwargs.get("Prefix", "")
        contents = []
        for (obj_bucket, obj_key, _version_id), entry in self.objects.items():
            if obj_bucket != bucket:
                continue
            if prefix and not obj_key.startswith(prefix):
                continue
            contents.append(
                {
                    "Key": obj_key,
                    "Size": entry.get("Size", 10),
                    "LastModified": entry.get("LastModified", datetime.now(timezone.utc)),
                }
            )
        return {"Contents": contents, "IsTruncated": False}

    def list_multipart_uploads(self, **kwargs):
        self.calls.append(("list_multipart_uploads", dict(kwargs)))
        prefix = kwargs.get("Prefix", "")
        matched = [item for item in self.uploads if not prefix or str(item["Key"]).startswith(prefix)]
        return {"Uploads": matched}

    def abort_multipart_upload(self, **kwargs):
        self.calls.append(("abort_multipart_upload", dict(kwargs)))
        self.aborted_uploads.append((kwargs["Bucket"], kwargs["Key"], kwargs["UploadId"]))
        return {"ResponseMetadata": {"HTTPStatusCode": 204, "RequestId": "req-abort-ok"}}


class S3PhysicalDeletionTests(TestCase):
    """验证 P1-09 幂等 S3 物理删除闭环及悬挂 deletion_claim 租约接管。"""

    def _make_expired_s3_record(
        self,
        runtime,
        *,
        file_id: str,
        object_key: str,
        etag: str = "etag-1",
        version_id: str | None = None,
    ) -> DocumentFileRecord:
        now = datetime.now(timezone.utc)
        metadata: dict[str, object] = {}
        if version_id is not None:
            metadata["s3_version_id"] = version_id
        record = DocumentFileRecord(
            id=file_id,
            tenant_id="tenant_default",
            company_id="company_default",
            job_id="docjob_s3_1",
            file_type="document_ir",
            storage_provider="s3",
            bucket="test-s3-bucket",
            object_key=object_key,
            original_filename="ir.json",
            mime_type="application/json",
            size_bytes=512,
            checksum_sha256="sha256:" + "a" * 64,
            etag=etag,
            status="expired",
            expires_at=now - timedelta(hours=2),
            metadata=metadata,
            created_by="user_admin",
            created_at=now - timedelta(days=2),
            updated_at=now - timedelta(hours=2),
        )
        return runtime.document_file_repository.create_document_file(record)

    def test_real_s3_delete_executes_head_delete_head_and_writes_receipt(self) -> None:
        with TemporaryDirectory() as temp_dir:
            runtime = build_test_runtime(
                Path(temp_dir),
                jobs_artifact_storage_backend="s3",
                jobs_artifact_s3_bucket="test-s3-bucket",
                jobs_artifact_s3_key_prefix="prod-prefix",
                integration_s3_deletion_enabled=True,
                integration_s3_deletion_dry_run=False,
                integration_s3_deletion_kill_switch=False,
            )
            fake_s3 = _FakeS3Client()
            key = "prod-prefix/document-jobs/tenant_default/docjob_s3_1/document_ir/file_s3_real_1/ir.json"
            fake_s3.put_fake("test-s3-bucket", key, etag="etag-abc", version_id="ver-001")
            record = self._make_expired_s3_record(
                runtime,
                file_id="file_s3_real_1",
                object_key=key,
                etag="etag-abc",
                version_id="ver-001",
            )

            with patch.object(FileUploadService, "_s3_client", return_value=fake_s3):
                report = runtime.file_upload_service.execute_retention_physical_delete(
                    [record.id],
                    reason="清理过期 S3 产物",
                    confirmation=RETENTION_DELETE_CONFIRMATION_PHRASE,
                )

            self.assertEqual(report.totals["deleted"], 1)
            self.assertEqual(report.totals["failed"], 0)
            item = report.items[0]
            self.assertEqual(item.outcome, "deleted")
            self.assertTrue(item.deleted)
            self.assertEqual(item.status_after, "deleted")
            self.assertIsNotNone(item.s3_delete_contract)
            assert item.s3_delete_contract is not None
            self.assertEqual(item.s3_delete_contract.contract_version, "s3-delete-v1")
            self.assertEqual(item.s3_delete_contract.adapter_mode, "real")
            self.assertTrue(item.s3_delete_contract.verified_absent)
            self.assertEqual(item.s3_delete_contract.provider_request_id, "req-del-ok")
            self.assertEqual([op for op, _ in fake_s3.calls], ["head_object", "delete_object", "head_object"])
            self.assertEqual(fake_s3.calls[1][1]["VersionId"], "ver-001")

            persisted = runtime.document_file_repository.get_document_file(record.id)
            assert persisted is not None
            self.assertEqual(persisted.status, "deleted")
            self.assertEqual(persisted.metadata.get("artifact_lifecycle"), "deleted")
            self.assertEqual(persisted.metadata["s3_delete_receipt"]["outcome"], "deleted")
            self.assertTrue(persisted.metadata["s3_delete_receipt"]["verified_absent"])

    def test_s3_delete_verification_failure_keeps_claim_and_allows_reclaim_retry(self) -> None:
        with TemporaryDirectory() as temp_dir:
            runtime = build_test_runtime(
                Path(temp_dir),
                jobs_artifact_storage_backend="s3",
                jobs_artifact_s3_bucket="test-s3-bucket",
                integration_s3_deletion_enabled=True,
                integration_s3_deletion_dry_run=False,
                integration_s3_deletion_kill_switch=False,
            )
            runtime.settings.file_deletion_claim_lease_seconds = 10
            fake_s3 = _FakeS3Client()
            key = "document-jobs/tenant_default/docjob_s3_1/document_ir/file_s3_retry_1/ir.json"
            fake_s3.put_fake("test-s3-bucket", key, etag="etag-1")
            fake_s3.fail_second_head_still_present = True
            record = self._make_expired_s3_record(runtime, file_id="file_s3_retry_1", object_key=key, etag="etag-1")

            with patch.object(FileUploadService, "_s3_client", return_value=fake_s3):
                first = runtime.file_upload_service.execute_document_job_physical_delete(
                    [record.id],
                    allow_reclaim=True,
                )

            self.assertEqual(first.totals["failed"], 1)
            self.assertEqual(first.items[0].outcome, "failed")
            self.assertEqual(first.items[0].error_code, "s3_delete_verification_failed")
            claim_id = first.items[0].claim_id
            self.assertIsNotNone(claim_id)
            after_first = runtime.document_file_repository.get_document_file(record.id)
            assert after_first is not None
            # 二次 HeadObject 未确认缺席时，绝不能标记 metadata 为 deleted。
            self.assertNotEqual(after_first.status, "deleted")
            self.assertEqual(after_first.deletion_claim, claim_id)

            # 恢复对象可删除，使用同一 claim_id 重试续删并成功收敛为 deleted。
            fake_s3.fail_second_head_still_present = False
            with patch.object(FileUploadService, "_s3_client", return_value=fake_s3):
                second = runtime.file_upload_service.execute_document_job_physical_delete(
                    [record.id],
                    claim_ids_by_file_id={record.id: str(claim_id)},
                    allow_reclaim=True,
                )
            self.assertEqual(second.totals["deleted"], 1)
            self.assertEqual(second.items[0].status_after, "deleted")

    def test_s3_dry_run_kill_switch_etag_mismatch_and_already_missing(self) -> None:
        with TemporaryDirectory() as temp_dir:
            # 1. dry_run：仅 HeadObject 核验，零 DeleteObject，零 metadata 修改。
            rt_dry = build_test_runtime(
                Path(temp_dir) / "dry",
                jobs_artifact_storage_backend="s3",
                jobs_artifact_s3_bucket="test-s3-bucket",
                integration_s3_deletion_enabled=True,
                integration_s3_deletion_dry_run=True,
            )
            fake_s3 = _FakeS3Client()
            key = "document-jobs/tenant_default/docjob_s3_1/document_ir/file_s3_dry_1/ir.json"
            fake_s3.put_fake("test-s3-bucket", key, etag="etag-dry")
            rec_dry = self._make_expired_s3_record(rt_dry, file_id="file_s3_dry_1", object_key=key, etag="etag-dry")
            with patch.object(FileUploadService, "_s3_client", return_value=fake_s3):
                dry_report = rt_dry.file_upload_service.execute_retention_physical_delete(
                    [rec_dry.id],
                    reason="dry run",
                    confirmation=RETENTION_DELETE_CONFIRMATION_PHRASE,
                )
            self.assertEqual(dry_report.items[0].outcome, "dry_run_verified")
            self.assertFalse(dry_report.items[0].deleted)
            self.assertFalse(dry_report.items[0].metadata_updated)
            self.assertEqual([op for op, _ in fake_s3.calls], ["head_object"])

            # 2. kill_switch：熔断零网络调用。
            rt_kill = build_test_runtime(
                Path(temp_dir) / "kill",
                jobs_artifact_storage_backend="s3",
                jobs_artifact_s3_bucket="test-s3-bucket",
                integration_s3_deletion_enabled=True,
                integration_s3_deletion_dry_run=False,
                integration_s3_deletion_kill_switch=True,
            )
            fake_s3.calls.clear()
            key_kill = "document-jobs/tenant_default/docjob_s3_1/document_ir/file_s3_kill_1/ir.json"
            fake_s3.put_fake("test-s3-bucket", key_kill, etag="etag-dry")
            rec_kill = self._make_expired_s3_record(rt_kill, file_id="file_s3_kill_1", object_key=key_kill, etag="etag-dry")
            with patch.object(FileUploadService, "_s3_client", return_value=fake_s3):
                kill_report = rt_kill.file_upload_service.execute_retention_physical_delete(
                    [rec_kill.id],
                    reason="kill switch",
                    confirmation=RETENTION_DELETE_CONFIRMATION_PHRASE,
                )
            self.assertEqual(kill_report.items[0].outcome, "skipped_s3_kill_switch")
            self.assertEqual(fake_s3.calls, [])

            # 3. ETag 不符拒绝误删；对象已不存在按 already_missing 幂等收尾。
            rt_real = build_test_runtime(
                Path(temp_dir) / "real",
                jobs_artifact_storage_backend="s3",
                jobs_artifact_s3_bucket="test-s3-bucket",
                integration_s3_deletion_enabled=True,
                integration_s3_deletion_dry_run=False,
            )
            fake_s3.calls.clear()
            key_mismatch = "document-jobs/tenant_default/docjob_s3_1/document_ir/file_s3_mismatch/ir.json"
            fake_s3.put_fake("test-s3-bucket", key_mismatch, etag="etag-actual")
            rec_mismatch = self._make_expired_s3_record(
                rt_real, file_id="file_s3_mismatch", object_key=key_mismatch, etag="etag-expected-different"
            )
            missing_key = "document-jobs/tenant_default/docjob_s3_1/document_ir/file_s3_missing/ir.json"
            rec_missing = self._make_expired_s3_record(
                rt_real, file_id="file_s3_missing", object_key=missing_key, etag="etag-none"
            )
            with patch.object(FileUploadService, "_s3_client", return_value=fake_s3):
                mismatch_report = rt_real.file_upload_service.execute_document_job_physical_delete(
                    [rec_mismatch.id, rec_missing.id],
                )
            by_id = {item.file_id: item for item in mismatch_report.items}
            self.assertEqual(by_id[rec_mismatch.id].outcome, "failed")
            self.assertEqual(by_id[rec_mismatch.id].error_code, "s3_etag_mismatch")
            self.assertEqual(by_id[rec_missing.id].outcome, "already_missing")
            self.assertEqual(by_id[rec_missing.id].status_after, "deleted")

    def test_stale_multipart_uploads_respects_grace_dry_run_and_abort(self) -> None:
        with TemporaryDirectory() as temp_dir:
            runtime = build_test_runtime(
                Path(temp_dir),
                jobs_artifact_storage_backend="s3",
                jobs_artifact_s3_bucket="test-s3-bucket",
                jobs_artifact_s3_key_prefix="app-prefix",
                integration_s3_deletion_enabled=True,
                integration_s3_deletion_dry_run=False,
            )
            fake_s3 = _FakeS3Client()
            now = datetime.now(timezone.utc)
            fake_s3.uploads = [
                {"Key": "app-prefix/document-files/old.pdf", "UploadId": "up-old", "Initiated": now - timedelta(hours=3)},
                {"Key": "app-prefix/document-files/new.pdf", "UploadId": "up-new", "Initiated": now - timedelta(minutes=5)},
            ]
            deleter = S3ObjectDeleter(runtime.settings, lambda: fake_s3)
            dry_items = deleter.list_and_abort_stale_multipart_uploads(
                bucket="test-s3-bucket",
                prefix="app-prefix",
                older_than=now - timedelta(hours=1),
                dry_run=True,
            )
            self.assertEqual(len(dry_items), 1)
            self.assertEqual(dry_items[0].upload_id, "up-old")
            self.assertEqual(dry_items[0].outcome, "dry_run")
            self.assertEqual(fake_s3.aborted_uploads, [])

            aborted_items = deleter.list_and_abort_stale_multipart_uploads(
                bucket="test-s3-bucket",
                prefix="app-prefix",
                older_than=now - timedelta(hours=1),
                dry_run=False,
            )
            self.assertEqual(len(aborted_items), 1)
            self.assertEqual(aborted_items[0].outcome, "aborted")
            self.assertEqual(fake_s3.aborted_uploads, [("test-s3-bucket", "app-prefix/document-files/old.pdf", "up-old")])
