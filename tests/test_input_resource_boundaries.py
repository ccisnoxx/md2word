from __future__ import annotations

import hashlib
import io
import json
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from botocore.exceptions import ClientError
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.mineru_callback_guards import normalize_mineru_callback_payload, verify_mineru_callback_request
from app.clients.mineru_client import MinerUClient, MinerUError
from app.core.errors import ApplicationError
from app.domains.files.service import FileUploadService
from app.domains.files.validation import read_pdf_page_count, validate_pdf_upload
from app.main import create_app
from tests import test_fastapi_jobs_backend as fixtures
from tests.test_mineru_download_boundary import DownloadTransport, SECRET, START_URL


REPO_ROOT = Path(__file__).resolve().parents[1]


class PdfRealPageCountTests(unittest.TestCase):
    """验证 PDF 上传校验使用 pdfinfo 真实页数并在损坏或工具缺失时失败关闭。"""

    def test_real_sample_pdfs_report_accurate_single_page_counts(self) -> None:
        samples = [
            REPO_ROOT / "tests/fixtures/golden_samples/pdfs/OPA228_P1.pdf",
            REPO_ROOT / "tests/fixtures/golden_samples/pdfs/OPA228_P2.pdf",
            REPO_ROOT / "tests/fixtures/golden_samples/pdfs/OPA228_P6.pdf",
            REPO_ROOT / "tests/fixtures/golden_samples/pdfs/OPA228_P7.pdf",
            REPO_ROOT / "tests/fixtures/p1_translation_samples/pdfs/en-datasheet-smoke.pdf",
        ]
        for path in samples:
            with self.subTest(sample=path.name):
                content = path.read_bytes()
                self.assertEqual(read_pdf_page_count(content), 1)
                result = validate_pdf_upload(
                    filename=path.name,
                    content_type="application/pdf",
                    content=content,
                    max_bytes=50 * 1024 * 1024,
                    max_pages=1,
                )
                self.assertEqual(result.page_count, 1)

    def test_multipage_pdf_enforces_max_pages(self) -> None:
        three_page_pdf = fixtures.make_pdf_bytes(page_count=3)
        self.assertEqual(read_pdf_page_count(three_page_pdf), 3)
        with self.assertRaises(ApplicationError) as raised:
            validate_pdf_upload(
                filename="three.pdf",
                content_type="application/pdf",
                content=three_page_pdf,
                max_bytes=1024 * 1024,
                max_pages=2,
            )
        self.assertEqual(raised.exception.code, "invalid_request")
        self.assertIn("页数超过限制", raised.exception.message)

    def test_corrupted_pdf_and_missing_pdfinfo_fail_closed(self) -> None:
        with self.assertRaises(ApplicationError) as corrupt:
            validate_pdf_upload(
                filename="broken.pdf",
                content_type="application/pdf",
                content=b"%PDF-1.4\n/Type /Page\nnot-a-valid-xref",
                max_bytes=1024 * 1024,
                max_pages=10,
            )
        self.assertEqual(corrupt.exception.code, "invalid_request")

        with patch("app.domains.files.validation.shutil.which", return_value=None):
            with self.assertRaises(ApplicationError) as missing_tool:
                read_pdf_page_count(fixtures.make_pdf_bytes(page_count=1))
        self.assertEqual(missing_tool.exception.code, "service_unavailable")


class MinerUCallbackFieldBindingTests(unittest.TestCase):
    """验证 MinerU 回调业务字段严格绑定签名 content，拒绝外层覆盖或偷渡。"""

    def test_outer_state_or_url_conflict_is_rejected_during_normalization(self) -> None:
        signed_data = {
            "batch_id": "batch-1",
            "extract_result": [
                {
                    "data_id": "docjob_1",
                    "state": "done",
                    "full_zip_url": "https://mineru.net/signed.zip",
                }
            ],
        }
        content = json.dumps(signed_data, ensure_ascii=False)
        for mutation in (
            {"state": "failed"},
            {"full_zip_url": "https://cdn-mineru.openxlab.org.cn/other.zip"},
            {"batch_id": "batch-other"},
            {"data_id": "docjob_other"},
            {"data": {"batch_id": "batch-1", "state": "failed"}},
        ):
            with self.subTest(mutation=mutation):
                payload = {"batch_id": "batch-1", "content": content, **mutation}
                with self.assertRaises(HTTPException) as raised:
                    verify_mineru_callback_request(payload)
                self.assertEqual(raised.exception.status_code, 400)

    def test_outer_field_absent_from_signed_content_is_rejected(self) -> None:
        content = json.dumps(
            {"batch_id": "batch-1", "extract_result": [{"data_id": "docjob_1", "state": "running"}]},
            ensure_ascii=False,
        )
        with self.assertRaises(HTTPException) as raised:
            normalize_mineru_callback_payload(
                {
                    "batch_id": "batch-1",
                    "full_zip_url": "https://mineru.net/injected.zip",
                    "content": content,
                }
            )
        self.assertEqual(raised.exception.status_code, 400)

    def test_matching_outer_fields_are_accepted(self) -> None:
        content = json.dumps(
            {
                "batch_id": "batch-1",
                "extract_result": [
                    {"data_id": "docjob_1", "state": "done", "full_zip_url": "https://mineru.net/signed.zip"}
                ],
            },
            ensure_ascii=False,
        )
        normalized = verify_mineru_callback_request(
            {
                "batch_id": "batch-1",
                "data_id": "docjob_1",
                "state": "DONE",
                "full_zip_url": "https://mineru.net/signed.zip",
                "content": content,
            }
        )
        self.assertEqual(normalized["batch_id"], "batch-1")
        self.assertEqual(normalized["data_id"], "docjob_1")
        self.assertEqual(normalized["state"], "done")
        self.assertEqual(normalized["full_zip_url"], "https://mineru.net/signed.zip")

    def test_callback_endpoint_rejects_outer_state_override_even_with_valid_checksum(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime = fixtures.build_test_runtime(
                Path(temp_dir),
                jobs_artifact_storage_backend="local_object",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
                mineru_api_token="token-123",
                mineru_callback_url="https://md2word.example/api/v1/mineru-callbacks/result",
                mineru_uid="mineru-user-1",
            )
            runtime.document_job_execution_service.fake_mineru_client.query_state = "running"
            runtime.document_job_execution_service.fake_mineru_client.query_full_zip_url = None
            with TestClient(create_app(runtime)) as client:
                headers = fixtures.build_auth_header(client)
                pdf = fixtures.make_pdf_bytes(page_count=1)
                auth = client.post(
                    "/api/v1/files/upload-url",
                    headers=headers,
                    json={"filename": "source.pdf", "mime_type": "application/pdf", "size_bytes": len(pdf)},
                )
                self.assertEqual(auth.status_code, 201, auth.text)
                upload_path = auth.json()["upload_url"].replace("http://testserver", "")
                uploaded = client.put(upload_path, headers={**headers, "Content-Type": "application/pdf"}, content=pdf)
                self.assertEqual(uploaded.status_code, 201, uploaded.text)
                created = client.post(
                    "/api/v1/document-jobs",
                    headers=headers,
                    json={"source_file_id": uploaded.json()["file"]["id"]},
                )
                self.assertEqual(created.status_code, 201, created.text)
                job_id = created.json()["job_id"]
                waiting = runtime.document_job_repository.get_document_job(job_id)

                payload, content = fixtures.build_callback_payload(
                    batch_id=waiting.mineru_batch_id,
                    data_id=job_id,
                    state="done",
                    full_zip_url="https://mineru.net/signed.zip",
                )
                payload["checksum"] = fixtures.build_callback_checksum(
                    uid="mineru-user-1",
                    seed=waiting.mineru_callback_seed,
                    content=content,
                )
                for tampered in (
                    {**payload, "state": "failed"},
                    {**payload, "full_zip_url": "https://cdn-mineru.openxlab.org.cn/tampered.zip"},
                ):
                    with self.subTest(tampered_keys=sorted(tampered.keys())):
                        response = client.post("/api/v1/mineru-callbacks/result", json=tampered)
                        self.assertEqual(response.status_code, 400, response.text)

                self.assertEqual(runtime.document_job_callback_message_store.list_replayable_callback_messages(job_id), [])
                current_job = runtime.document_job_repository.get_document_job(job_id)
                self.assertEqual((current_job.status, current_job.stage), ("running", "parsing"))

                # 签名 content 本身声明 failed 且无外层冲突时，仍可正常入队并由 Worker 标记失败。
                failed_payload, failed_content = fixtures.build_callback_payload(
                    batch_id=waiting.mineru_batch_id,
                    data_id=job_id,
                    state="failed",
                )
                failed_payload["checksum"] = fixtures.build_callback_checksum(
                    uid="mineru-user-1",
                    seed=waiting.mineru_callback_seed,
                    content=failed_content,
                )
                accepted = client.post("/api/v1/mineru-callbacks/result", json=failed_payload)
                self.assertEqual(accepted.status_code, 200, accepted.text)
                worker_failed = runtime.document_job_execution_service.execute_job(job_id, trace_id="trace-signed-failed")
                self.assertEqual((worker_failed.status, worker_failed.failed_stage, worker_failed.error_code), ("failed", "parsing", "mineru_failed"))


class MinerUDownloadSizeAndStreamingTests(unittest.TestCase):
    """验证 MinerU 结果下载硬字节上限与流式落盘登记（避免整包 read_bytes）。"""

    def test_declared_and_streamed_oversize_zip_rejected_safely(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            client = MinerUClient(
                api_token=f"api-{SECRET}",
                result_host_allowlist=("mineru.net",),
                max_result_bytes=128,
            )
            self.addCleanup(client.session.close)

            # 1. 响应头声明超限时，未创建/截断目标文件且释放资源。
            output_header = root / "declared.zip"
            output_header.write_bytes(b"sentinel")
            transport_header = DownloadTransport([(200, None, b"x" * 200, False)])
            original_send = transport_header.send

            def send_with_length(adapter, request, **kwargs):
                response = original_send(adapter, request, **kwargs)
                response.headers["Content-Length"] = "200"
                return response

            transport_header.send = send_with_length
            with transport_header.installed():
                with self.assertRaises(MinerUError) as raised:
                    client.download_result_zip(START_URL, output_header)
            self.assertIn("上限", str(raised.exception))
            self.assertNotIn(SECRET, str(raised.exception))
            self.assertNotIn(SECRET, traceback.format_exc())
            self.assertEqual(output_header.read_bytes(), b"sentinel")
            self.assertEqual(len(transport_header.closed_sessions), 1)
            self.assertTrue(all(response.raw.closed for response in transport_header.responses))

            # 2. 未声明 Content-Length 的分块流超限时立即中止并清理不完整文件。
            output_stream = root / "streamed.zip"
            transport_stream = DownloadTransport([(200, None, b"a" * 512, False)])
            with transport_stream.installed():
                with self.assertRaises(MinerUError) as raised_stream:
                    client.download_result_zip(START_URL, output_stream)
            self.assertIn("上限", str(raised_stream.exception))
            self.assertNotIn(SECRET, str(raised_stream.exception))
            self.assertFalse(output_stream.exists())
            self.assertEqual(len(transport_stream.closed_sessions), 1)
            self.assertTrue(all(response.raw.closed for response in transport_stream.responses))

            # 3. 恰好等于上限时允许下载成功。
            exact_body = b"z" * 128
            output_exact = root / "exact.zip"
            transport_exact = DownloadTransport([(200, None, exact_body, False)])
            with transport_exact.installed():
                client.download_result_zip(START_URL, output_exact)
            self.assertEqual(output_exact.read_bytes(), exact_body)

    def test_register_generated_content_streams_from_path_for_local_and_s3(self) -> None:
        payload = b"PK\x03\x04" + bytes(range(256)) * 200
        expected_sha = f"sha256:{hashlib.sha256(payload).hexdigest()}"

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source_file = root / "mineru_raw_result.zip"
            source_file.write_bytes(payload)

            # 本地对象存储：流式写入，不调用 Path.read_bytes。
            local_runtime = fixtures.build_test_runtime(root / "local", jobs_artifact_storage_backend="local_object")
            real_read_bytes = Path.read_bytes

            def forbid_source_read_bytes(path_self: Path) -> bytes:
                if path_self == source_file:
                    raise AssertionError("不得整包 read_bytes() 读取待登记大文件")
                return real_read_bytes(path_self)

            with patch.object(Path, "read_bytes", autospec=True, side_effect=forbid_source_read_bytes):
                stored = local_runtime.file_upload_service.register_generated_content(
                    tenant_id="tenant_default",
                    company_id="company_default",
                    job_id="docjob_stream",
                    created_by="user_1",
                    file_type="mineru_raw_result",
                    filename="mineru_raw_result.zip",
                    mime_type="application/zip",
                    source_path=source_file,
                )
            self.assertEqual(stored.size_bytes, len(payload))
            self.assertEqual(stored.checksum_sha256, expected_sha)
            self.assertEqual(local_runtime.file_upload_service.read_file_content(stored), payload)

            # S3 对象存储：以文件流上传，并覆盖 412 冲突比对。
            s3_runtime = fixtures.build_test_runtime(
                root / "s3",
                jobs_artifact_storage_backend="s3",
                jobs_artifact_s3_bucket="bucket-stream",
            )
            uploaded_chunks: list[bytes] = []

            def fake_put_object(**kwargs):
                body = kwargs["Body"]
                self.assertTrue(hasattr(body, "read"))
                uploaded_chunks.append(body.read())
                return {"ETag": '"etag-stream"'}

            s3_mock = Mock(spec=["put_object", "get_object"])
            s3_mock.put_object.side_effect = fake_put_object
            with patch.object(FileUploadService, "_s3_client", return_value=s3_mock):
                s3_stored = s3_runtime.file_upload_service.register_generated_content(
                    tenant_id="tenant_default",
                    company_id="company_default",
                    job_id="docjob_stream",
                    created_by="user_1",
                    file_type="mineru_raw_result",
                    filename="mineru_raw_result.zip",
                    mime_type="application/zip",
                    source_path=source_file,
                )
            self.assertEqual(uploaded_chunks, [payload])
            self.assertEqual(s3_stored.etag, "etag-stream")
            self.assertEqual(s3_stored.checksum_sha256, expected_sha)

            # S3 412 内容冲突拒绝覆盖。
            s3_mock.put_object.side_effect = ClientError(
                {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}},
                "PutObject",
            )
            s3_mock.get_object.return_value = {"Body": io.BytesIO(b"different-content")}
            with patch.object(FileUploadService, "_s3_client", return_value=s3_mock):
                with self.assertRaises(ApplicationError) as conflict:
                    s3_runtime.file_upload_service.register_generated_content(
                        tenant_id="tenant_default",
                        company_id="company_default",
                        job_id="docjob_stream",
                        created_by="user_1",
                        file_type="mineru_raw_result",
                        filename="mineru_raw_result.zip",
                        mime_type="application/zip",
                        source_path=source_file,
                    )
            self.assertEqual(conflict.exception.code, "conflict")

    def test_worker_enforces_result_max_bytes_and_streams_without_read_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime = fixtures.build_test_runtime(
                Path(temp_dir),
                jobs_artifact_storage_backend="local_object",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
                mineru_api_token="token-123",
            )
            runtime.settings.mineru_result_max_bytes = 64
            execution = runtime.document_job_execution_service
            client = execution.mineru.build_mineru_client()
            self.addCleanup(client.session.close)
            self.assertEqual(client.max_result_bytes, 64)
            execution.mineru.mineru_client_factory = lambda: client

            transport = DownloadTransport([(200, None, b"x" * 200, False)])
            with patch.object(client, "upload_files_batch", return_value=("batch-cap", [])), patch.object(
                client,
                "query_batch_extract_results",
                return_value={
                    "batch_id": "batch-cap",
                    "extract_result": [{"state": "done", "full_zip_url": START_URL}],
                },
            ), transport.installed(), TestClient(create_app(runtime)) as api:
                headers = fixtures.build_auth_header(api)
                pdf = fixtures.make_pdf_bytes(page_count=1)
                auth = api.post(
                    "/api/v1/files/upload-url",
                    headers=headers,
                    json={"filename": "source.pdf", "mime_type": "application/pdf", "size_bytes": len(pdf)},
                )
                upload_path = auth.json()["upload_url"].replace("http://testserver", "")
                uploaded = api.put(upload_path, headers={**headers, "Content-Type": "application/pdf"}, content=pdf)
                created = api.post(
                    "/api/v1/document-jobs",
                    headers=headers,
                    json={"source_file_id": uploaded.json()["file"]["id"]},
                )
                job_id = created.json()["job_id"]

            failed_job = runtime.document_job_repository.get_document_job(job_id)
            self.assertEqual((failed_job.status, failed_job.failed_stage, failed_job.error_code), ("failed", "parsing", "mineru_failed"))
            self.assertIsNone(failed_job.mineru_raw_result_file_id)
            self.assertNotIn(SECRET, failed_job.error_message)

    def test_worker_registers_downloaded_raw_zip_via_streaming_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime = fixtures.build_test_runtime(
                Path(temp_dir),
                jobs_artifact_storage_backend="local_object",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
                mineru_api_token="token-123",
            )
            real_read_bytes = Path.read_bytes

            def forbid_raw_zip_read_bytes(path_self: Path) -> bytes:
                # 只禁止对下载临时目录里的 raw_zip_path 调用 read_bytes()；后续阶段从对象存储读取不受限。
                if path_self.name == "mineru_raw_result.zip" and not path_self.is_relative_to(runtime.settings.data_path):
                    raise AssertionError("MinerUExecution 不得调用 raw_zip_path.read_bytes()")
                return real_read_bytes(path_self)

            with patch.object(Path, "read_bytes", autospec=True, side_effect=forbid_raw_zip_read_bytes), TestClient(
                create_app(runtime)
            ) as api:
                headers = fixtures.build_auth_header(api)
                pdf = fixtures.make_pdf_bytes(page_count=1)
                auth = api.post(
                    "/api/v1/files/upload-url",
                    headers=headers,
                    json={"filename": "source.pdf", "mime_type": "application/pdf", "size_bytes": len(pdf)},
                )
                upload_path = auth.json()["upload_url"].replace("http://testserver", "")
                uploaded = api.put(upload_path, headers={**headers, "Content-Type": "application/pdf"}, content=pdf)
                created = api.post(
                    "/api/v1/document-jobs",
                    headers=headers,
                    json={"source_file_id": uploaded.json()["file"]["id"]},
                )
                job_id = created.json()["job_id"]

            finished = runtime.document_job_repository.get_document_job(job_id)
            self.assertEqual(finished.status, "succeeded", finished.error_message)
            self.assertIsNotNone(finished.mineru_raw_result_file_id)


if __name__ == "__main__":
    unittest.main()
