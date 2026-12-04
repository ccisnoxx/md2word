from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import build_runtime, create_app
from tests import test_fastapi_jobs_backend as fixtures


class FileUploadSpoolTests(unittest.TestCase):
    """验证 PDF 上传经流式临时文件 spool、复用 _write_object_from_path，并在所有分支清理临时文件。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def _make_runtime(self, *, max_bytes: int = 52_428_800):
        settings = Settings(
            _env_file=None,
            app_env="test",
            data_dir=str(self.root / "data"),
            jobs_artifact_storage_backend="local_object",
            jobs_upload_max_bytes=max_bytes,
            auth_jwt_secret_key="synthetic-upload-spool-jwt-secret",
            auth_internal_users_json=fixtures.build_auth_users_json(),
        )
        return build_runtime(settings, initialize=True)

    def _authorize_upload(self, client: TestClient, headers: dict[str, str], pdf_bytes: bytes, *, with_checksum: bool = False):
        payload: dict[str, object] = {
            "filename": "datasheet.pdf",
            "mime_type": "application/pdf",
            "size_bytes": len(pdf_bytes),
        }
        if with_checksum:
            payload["checksum_sha256"] = f"sha256:{hashlib.sha256(pdf_bytes).hexdigest()}"
        response = client.post("/api/v1/files/upload-url", headers=headers, json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def test_upload_streams_via_spool_file_reuses_path_writer_and_cleans_tmp(self) -> None:
        runtime = self._make_runtime()
        pdf_bytes = fixtures.make_pdf_bytes(page_count=2)
        expected_sha = f"sha256:{hashlib.sha256(pdf_bytes).hexdigest()}"

        with TestClient(create_app(runtime)) as client:
            headers = fixtures.build_auth_header(client)
            auth = self._authorize_upload(client, headers, pdf_bytes, with_checksum=True)
            upload_path = auth["upload_url"].replace("http://testserver", "")

            with patch.object(
                runtime.file_upload_service,
                "_write_object",
                side_effect=AssertionError("流式上传路径不应再调用整包 bytes _write_object"),
            ), patch.object(
                runtime.file_upload_service,
                "_write_object_from_path",
                wraps=runtime.file_upload_service._write_object_from_path,
            ) as path_writer:
                uploaded = client.put(
                    upload_path,
                    headers={**headers, "Content-Type": "application/pdf"},
                    content=pdf_bytes,
                )

            self.assertEqual(uploaded.status_code, 201, uploaded.text)
            body = uploaded.json()["file"]
            self.assertEqual(body["status"], "uploaded")
            self.assertEqual(body["size_bytes"], len(pdf_bytes))
            self.assertEqual(body["checksum_sha256"], expected_sha)
            self.assertEqual(body["metadata"]["page_count"], 2)
            path_writer.assert_called_once()
            self.assertEqual(list((runtime.settings.tmp_dir / "upload_spools").glob("upload_spool_*")), [])

            record = runtime.document_file_repository.get_document_file(body["id"])
            assert record is not None
            self.assertEqual(runtime.file_upload_service.read_file_content(record), pdf_bytes)

    def test_oversized_and_invalid_uploads_abort_cleanly_without_leaving_spool_files(self) -> None:
        pdf_bytes = fixtures.make_pdf_bytes(page_count=1)
        runtime = self._make_runtime(max_bytes=len(pdf_bytes) + 16)

        with TestClient(create_app(runtime)) as client:
            headers = fixtures.build_auth_header(client)
            auth = self._authorize_upload(client, headers, pdf_bytes)
            upload_path = auth["upload_url"].replace("http://testserver", "")

            # 超限流式中止返回 413 且无残留临时文件。
            too_large = client.put(
                upload_path,
                headers={**headers, "Content-Type": "application/pdf"},
                content=b"%PDF-1.4\n" + (b"A" * (len(pdf_bytes) + 64)),
            )
            self.assertEqual(too_large.status_code, 413, too_large.text)
            self.assertEqual(too_large.json()["error_code"], "file_too_large")
            self.assertEqual(list((runtime.settings.tmp_dir / "upload_spools").glob("upload_spool_*")), [])

            # 非 PDF 内容失败返回 400 且无残留临时文件。
            not_pdf = client.put(
                upload_path,
                headers={**headers, "Content-Type": "application/pdf"},
                content=b"X" * len(pdf_bytes),
            )
            self.assertEqual(not_pdf.status_code, 400, not_pdf.text)
            self.assertEqual(list((runtime.settings.tmp_dir / "upload_spools").glob("upload_spool_*")), [])

    def test_preflight_rejects_missing_or_already_uploaded_file_before_spooling(self) -> None:
        runtime = self._make_runtime()
        pdf_bytes = fixtures.make_pdf_bytes(page_count=1)
        with TestClient(create_app(runtime)) as client:
            headers = fixtures.build_auth_header(client)
            with patch("app.domains.files.router._spool_body_to_temp_file", side_effect=AssertionError("无效 file_id 不得落盘")):
                missing = client.put(
                    "/api/v1/files/file_nonexistent/content",
                    headers={**headers, "Content-Type": "application/pdf"},
                    content=pdf_bytes,
                )
            self.assertEqual(missing.status_code, 404, missing.text)

            auth = self._authorize_upload(client, headers, pdf_bytes)
            upload_path = auth["upload_url"].replace("http://testserver", "")
            first = client.put(upload_path, headers={**headers, "Content-Type": "application/pdf"}, content=pdf_bytes)
            self.assertEqual(first.status_code, 201, first.text)

            with patch("app.domains.files.router._spool_body_to_temp_file", side_effect=AssertionError("已上传文件不得再次落盘")):
                second = client.put(upload_path, headers={**headers, "Content-Type": "application/pdf"}, content=pdf_bytes)
            self.assertEqual(second.status_code, 409, second.text)

    def test_pdfinfo_uses_isolated_temp_dir_instead_of_shared_spool_dir(self) -> None:
        from app.domains.files.validation import read_pdf_page_count_from_path

        spool_dir = self.root / "shared_spools"
        spool_dir.mkdir()
        pdf_path = spool_dir / "sample.pdf"
        pdf_path.write_bytes(fixtures.make_pdf_bytes(page_count=1))

        captured_temp_dirs: list[Path] = []
        from app.domains.files import validation as validation_mod

        real_capture = validation_mod.run_poppler_capture

        def spy_capture(*args, **kwargs):
            captured_temp_dirs.append(kwargs["temp_dir"])
            return real_capture(*args, **kwargs)

        with patch.object(validation_mod, "run_poppler_capture", side_effect=spy_capture):
            pages = read_pdf_page_count_from_path(pdf_path)

        self.assertEqual(pages, 1)
        self.assertEqual(len(captured_temp_dirs), 1)
        self.assertNotEqual(captured_temp_dirs[0].resolve(), spool_dir.resolve())
        self.assertFalse(captured_temp_dirs[0].exists(), "pdfinfo 独立临时环境目录应在调用结束后自动清理。")

    def test_upload_authorized_content_keeps_legacy_bytes_compatibility(self) -> None:
        runtime = self._make_runtime()
        pdf_bytes = fixtures.make_pdf_bytes(page_count=1)
        with TestClient(create_app(runtime)) as client:
            headers = fixtures.build_auth_header(client)
            auth = self._authorize_upload(client, headers, pdf_bytes)

        user = runtime.auth_service.authenticate("operator", "operator-pass")
        record = runtime.file_upload_service.upload_authorized_content(
            file_id=auth["file"]["id"],
            user=user,
            content=pdf_bytes,
            content_type="application/pdf",
        )
        self.assertEqual(record.status, "uploaded")
        self.assertEqual(record.metadata["page_count"], 1)
