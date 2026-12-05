"""第二批 R1：Worker 大文件流式读盘导出与持久化临时目录白名单清理回归测试。"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.domains.document_jobs.models import DocumentJobRecord
from app.domains.document_jobs.table_value_column_sources import export_table_value_mineru_result_to_path
from app.domains.files.models import DocumentFileRecord
from app.domains.files.temp_cleanup import StaleTempFileCleaner
from app.domains.resources.models import utc_now
from app.main import build_runtime
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.table_placeholder import checksum
from scripts.ops import cleanup_stale_temp_files
from tests import test_fastapi_jobs_backend as fixtures


class _FakeS3IterChunksBody:
    """模拟 boto3 StreamingBody（支持 iter_chunks 与 close，可选中途故障）。"""

    def __init__(self, chunks: list[bytes], *, fail_after: int | None = None) -> None:
        self._chunks = chunks
        self._fail_after = fail_after
        self.closed = False
        self.chunk_sizes_requested: list[int] = []

    def iter_chunks(self, chunk_size: int = 1024):
        self.chunk_sizes_requested.append(chunk_size)
        for index, chunk in enumerate(self._chunks):
            if self._fail_after is not None and index >= self._fail_after:
                raise RuntimeError("模拟 S3 流式读取中断")
            yield chunk

    def read(self, *_args, **_kwargs) -> bytes:  # pragma: no cover - 仅防回归误用整包 read()
        raise AssertionError("支持 iter_chunks 时不应调用整包 read()")

    def close(self) -> None:
        self.closed = True


class _FakeS3ReadOnlyBody:
    """模拟仅实现分块 read(size) 与 close() 的 S3 响应流。"""

    def __init__(self, data: bytes) -> None:
        self._stream = io.BytesIO(data)
        self.closed = False
        self.read_calls = 0

    def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        return self._stream.read(size)

    def close(self) -> None:
        self.closed = True


class WorkerStreamingExportTests(unittest.TestCase):
    """验证 FileUploadService.export_file_to_path 与 Worker 3 处大文件读盘热点零整包入内存。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def _make_runtime(self):
        settings = Settings(
            _env_file=None,
            app_env="test",
            data_dir=str(self.root / "data"),
            jobs_artifact_storage_backend="local_object",
            auth_jwt_secret_key="synthetic-worker-stream-export-secret",
            auth_internal_users_json=fixtures.build_auth_users_json(),
        )
        return build_runtime(settings, initialize=True)

    def test_export_file_to_path_local_and_s3_streams_and_cleans_partial_on_error(self) -> None:
        runtime = self._make_runtime()
        payload = b"PDF-STREAM-" * 5000
        expected_sha = f"sha256:{hashlib.sha256(payload).hexdigest()}"

        record = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant-a",
            company_id="company-a",
            job_id="job-stream-1",
            created_by="user-a",
            file_type="mineru_raw_result",
            filename="result.zip",
            mime_type="application/zip",
            content=payload,
        )

        # 1. 本地分块导出
        local_target = self.root / "out" / "local.zip"
        with patch("app.domains.files.service._STREAM_CHUNK_BYTES", 4096):
            size_bytes, actual_sha = runtime.file_upload_service.export_file_to_path(record, local_target)
        self.assertEqual(size_bytes, len(payload))
        self.assertEqual(actual_sha, expected_sha)
        self.assertEqual(local_target.read_bytes(), payload)

        # 2. 已预留删除的文件必须拒绝且不落盘；目标路径为符号链接同样拒绝
        claimed = record.model_copy(update={"deletion_claim": "claim-1"})
        claimed_target = self.root / "out" / "claimed.zip"
        with self.assertRaises(ApplicationError) as ctx:
            runtime.file_upload_service.export_file_to_path(claimed, claimed_target)
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertFalse(claimed_target.exists())

        outside_file = self.root / "outside_guard.txt"
        outside_file.write_text("do-not-overwrite", encoding="utf-8")
        symlink_target = self.root / "out" / "link.zip"
        symlink_target.parent.mkdir(parents=True, exist_ok=True)
        symlink_target.symlink_to(outside_file)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            runtime.file_upload_service.export_file_to_path(record, symlink_target)
        self.assertEqual(outside_file.read_text(encoding="utf-8"), "do-not-overwrite")

        # 3. S3 iter_chunks 流式导出与关闭
        s3_record = record.model_copy(update={"storage_provider": "s3", "bucket": "demo-bucket"})
        s3_body = _FakeS3IterChunksBody([payload[:10000], b"", payload[10000:]])
        fake_s3 = Mock()
        fake_s3.get_object.return_value = {"Body": s3_body}
        s3_target = self.root / "out" / "s3_iter.zip"
        with patch.object(runtime.file_upload_service, "_s3_client", return_value=fake_s3):
            size_bytes, actual_sha = runtime.file_upload_service.export_file_to_path(s3_record, s3_target)
        self.assertEqual((size_bytes, actual_sha), (len(payload), expected_sha))
        self.assertEqual(s3_target.read_bytes(), payload)
        self.assertTrue(s3_body.closed)

        # 4. S3 仅支持 read(size) 的兼容回退
        s3_read_body = _FakeS3ReadOnlyBody(payload)
        fake_s3.get_object.return_value = {"Body": s3_read_body}
        s3_read_target = self.root / "out" / "s3_read.zip"
        with patch("app.domains.files.service._STREAM_CHUNK_BYTES", 4096), patch.object(
            runtime.file_upload_service, "_s3_client", return_value=fake_s3
        ):
            size_bytes, actual_sha = runtime.file_upload_service.export_file_to_path(s3_record, s3_read_target)
        self.assertEqual((size_bytes, actual_sha), (len(payload), expected_sha))
        self.assertGreater(s3_read_body.read_calls, 2)
        self.assertTrue(s3_read_body.closed)

        # 5. S3 中途读取异常时必须清理半成品并关闭流
        broken_body = _FakeS3IterChunksBody([payload[:4096], payload[4096:]], fail_after=1)
        fake_s3.get_object.return_value = {"Body": broken_body}
        broken_target = self.root / "out" / "broken.zip"
        with patch.object(runtime.file_upload_service, "_s3_client", return_value=fake_s3):
            with self.assertRaisesRegex(RuntimeError, "模拟 S3 流式读取中断"):
                runtime.file_upload_service.export_file_to_path(s3_record, broken_target)
        self.assertTrue(broken_body.closed)
        self.assertFalse(broken_target.exists())

    def test_mineru_parse_and_ir_conversion_use_streaming_export_instead_of_read_file_content(self) -> None:
        runtime = self._make_runtime()
        pdf_bytes = fixtures.make_pdf_bytes(page_count=1)
        source_file = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant-a",
            company_id="company-a",
            job_id="job-stream-2",
            created_by="user-a",
            file_type="source_pdf",
            filename="datasheet.pdf",
            mime_type="application/pdf",
            content=pdf_bytes,
        )

        # 构造最小合法 MinerU ZIP 包。
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("content_list.json", json.dumps([{"type": "text", "text": "hello", "page_idx": 0}]))
        raw_zip_bytes = zip_buf.getvalue()
        raw_file = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant-a",
            company_id="company-a",
            job_id="job-stream-2",
            created_by="user-a",
            file_type="mineru_raw_result",
            filename="mineru_raw_result.zip",
            mime_type="application/zip",
            content=raw_zip_bytes,
            metadata={
                "source_file_id": source_file.id,
                "mineru_batch_id": "batch-1",
                "mineru_data_id": "job-stream-2",
                "retry_count": 0,
            },
        )

        # 1. 验证 MinerUExecution.run_parse 提交源 PDF 不再调用 read_file_content()，且规范化含路径穿越的 original_filename
        runtime.document_file_repository.update_document_file(
            source_file.id,
            original_filename="../../escape_dir/datasheet.pdf",
        )
        now = utc_now()
        parse_job = DocumentJobRecord(
            id="job-stream-2",
            tenant_id="tenant-a",
            company_id="company-a",
            created_by="user-a",
            source_file_id=source_file.id,
            template_version_id="tpl-1",
            status="running",
            stage="parsing",
            started_at=now,
            timeout_at=now + timedelta(minutes=15),
        )
        runtime.document_job_repository.create_document_job(parse_job)
        uploaded_payloads: list[bytes] = []
        uploaded_names: list[str] = []

        class _FakeMinerUClient:
            def upload_files_batch(self, paths, **_kwargs):
                uploaded_path = Path(paths[0])
                uploaded_names.append(uploaded_path.name)
                uploaded_payloads.append(uploaded_path.read_bytes())
                return "batch-1", ["https://mineru.net/upload/1"]

            def query_batch_extract_results(self, _batch_id):
                return {"batch_id": "batch-1", "extract_result": [{"data_id": "job-stream-2", "state": "running"}]}

        runtime.document_job_execution_service.mineru.mineru_client_factory = _FakeMinerUClient
        with patch.object(
            runtime.file_upload_service,
            "read_file_content",
            side_effect=AssertionError("源 PDF 上传阶段不应调用整包 read_file_content"),
        ), patch.object(
            runtime.file_upload_service,
            "export_file_to_path",
            wraps=runtime.file_upload_service.export_file_to_path,
        ) as export_spy:
            updated = runtime.document_job_execution_service.mineru.run_parse(parse_job, trace_id="trace-1")

        self.assertEqual(uploaded_names, ["datasheet.pdf"])
        self.assertEqual(uploaded_payloads, [pdf_bytes])
        self.assertIsNotNone(updated.mineru_upload_binding)
        self.assertEqual(updated.mineru_upload_binding.source_pdf_sha256, source_file.checksum_sha256)
        export_spy.assert_called_once()

        # 2. 验证 export_table_value_mineru_result_to_path 流式导出并在内容篡改时删半成品失败关闭
        ir_job = runtime.document_job_repository.update_document_job(
            updated.id,
            status="running",
            stage="ir_converting",
            mineru_raw_result_file_id=raw_file.id,
            mineru_batch_id="batch-1",
            mineru_data_id="job-stream-2",
        )
        stream_zip_target = self.root / "table_value_raw.zip"
        with patch.object(
            runtime.file_upload_service,
            "read_file_content",
            side_effect=AssertionError("值列绑定分支不应调用整包 read_file_content"),
        ):
            eligible = export_table_value_mineru_result_to_path(
                ir_job,
                raw_file,
                target_path=stream_zip_target,
                job_repository=runtime.document_job_repository,
                file_repository=runtime.document_file_repository,
                file_service=runtime.file_upload_service,
            )
        self.assertTrue(eligible)
        self.assertEqual(stream_zip_target.read_bytes(), raw_zip_bytes)

        # 3. 验证 DocumentJobExecutionService._convert_and_save_document_ir 普通分支同样走流式导出
        observed_zip_bytes: list[bytes] = []

        def _fake_convert_zip(zip_path: Path, **_kwargs):
            observed_zip_bytes.append(zip_path.read_bytes())
            raise RuntimeError("止步于 convert_zip 入口以验证已流式落盘")

        with patch.object(
            Settings, "allows_table_value_pdf_binding", return_value=False
        ), patch.object(
            runtime.file_upload_service,
            "read_file_content",
            side_effect=AssertionError("普通 IR 转换分支不应调用整包 read_file_content"),
        ), patch.object(
            runtime.file_upload_service,
            "export_file_to_path",
            wraps=runtime.file_upload_service.export_file_to_path,
        ) as ir_export_spy, patch.object(
            runtime.document_job_execution_service.document_ir_service,
            "convert_zip",
            side_effect=_fake_convert_zip,
        ):
            failed_job = runtime.document_job_execution_service._convert_and_save_document_ir(ir_job, trace_id="trace-2")
        self.assertEqual(failed_job.status, "failed")
        self.assertEqual(failed_job.stage, "failed")
        self.assertEqual(failed_job.failed_stage, "ir_converting")
        self.assertEqual(failed_job.error_code, "document_ir_failed")
        self.assertEqual(failed_job.error_message, "Worker 执行失败（RuntimeError），详见事件 trace_id。")
        self.assertNotIn("止步于 convert_zip", failed_job.error_message or "")
        self.assertIsNone(failed_job.stage_lease)
        persisted = runtime.document_job_repository.get_document_job(ir_job.id)
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted.status, "failed")
        self.assertIsNone(persisted.stage_lease)
        self.assertEqual(observed_zip_bytes, [raw_zip_bytes])
        ir_export_spy.assert_called_once()

        # 模拟导出后校验失败：使用当前落盘快照避免旧内存态触发绑定失配，目标路径必须被清理。
        corrupted_target = self.root / "table_value_corrupted.zip"
        tampered_file = runtime.document_file_repository.update_document_file(
            raw_file.id,
            checksum_sha256=checksum(b"different-zip-bytes"),
        )
        with self.assertRaisesRegex(DocumentIntegrityError, "mineru_raw_result_content_mismatch"):
            export_table_value_mineru_result_to_path(
                persisted,
                tampered_file,
                target_path=corrupted_target,
                job_repository=runtime.document_job_repository,
                file_repository=runtime.document_file_repository,
                file_service=runtime.file_upload_service,
            )
        self.assertFalse(corrupted_target.exists())


class StaleTempFileCleanerTests(unittest.TestCase):
    """验证持久化临时目录白名单清理的 dry-run、宽限期、活跃子文件保护、符号链接拒绝与非受管保护。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.tmp_dir = self.root / "data" / "tmp"
        self.spool_dir = self.tmp_dir / "upload_spools"
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self.now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
        self.stale_ts = (self.now - timedelta(hours=3)).timestamp()
        self.recent_ts = (self.now - timedelta(minutes=10)).timestamp()

    def _set_mtime(self, path: Path, ts: float) -> None:
        os.utime(path, (ts, ts))

    def test_cleaner_respects_allowlist_grace_active_child_and_symlinks(self) -> None:
        # 1. 陈旧上传 spool 文件 -> 命中删除
        stale_spool = self.spool_dir / "upload_spool_old.pdf"
        stale_spool.write_bytes(b"12345")
        self._set_mtime(stale_spool, self.stale_ts)

        # 2. 近期上传 spool 文件 -> 跳过
        recent_spool = self.spool_dir / "upload_spool_new.pdf"
        recent_spool.write_bytes(b"12345")
        self._set_mtime(recent_spool, self.recent_ts)

        # 3. 陈旧受管目录（含 word-preview- 前缀）-> 命中删除
        stale_dir = self.tmp_dir / "document_job_mineru_abc"
        stale_dir.mkdir()
        stale_inner = stale_dir / "source.pdf"
        stale_inner.write_bytes(b"abcdefghij")
        self._set_mtime(stale_inner, self.stale_ts)
        self._set_mtime(stale_dir, self.stale_ts)

        stale_preview_dir = self.tmp_dir / "word-preview-old"
        stale_preview_dir.mkdir()
        self._set_mtime(stale_preview_dir, self.stale_ts)

        # 4. 根目录 mtime 陈旧，但内部子文件近期写入 -> 视为活跃任务必须保留
        active_dir = self.tmp_dir / "document_job_ir_active"
        active_dir.mkdir()
        active_inner = active_dir / "part.bin"
        active_inner.write_bytes(b"working")
        self._set_mtime(active_inner, self.recent_ts)
        self._set_mtime(active_dir, self.stale_ts)

        # 5. 非受管模板文件 -> 即使陈旧也绝不删除
        unmanaged_template = self.tmp_dir / "template_default.docx"
        unmanaged_template.write_bytes(b"template")
        self._set_mtime(unmanaged_template, self.stale_ts)

        # 6. 顶层符号链接与目录内嵌套符号链接 -> 均须跳过且不删除目标
        outside_target = self.root / "outside_secret.txt"
        outside_target.write_text("keep-me", encoding="utf-8")
        top_symlink = self.tmp_dir / "pdfinfo_env_link"
        top_symlink.symlink_to(outside_target)

        dir_with_symlink = self.tmp_dir / "table_crop_with_link"
        dir_with_symlink.mkdir()
        nested_symlink = dir_with_symlink / "escape"
        nested_symlink.symlink_to(outside_target)
        self._set_mtime(dir_with_symlink, self.stale_ts)

        cleaner = StaleTempFileCleaner(self.tmp_dir, grace_seconds=3600)

        # 先 dry_run：零删除
        preview = cleaner.cleanup(dry_run=True, now=self.now)
        self.assertTrue(preview.dry_run)
        self.assertEqual(preview.matched_files, 1)
        self.assertEqual(preview.matched_directories, 2)
        self.assertEqual(preview.deleted_files, 0)
        self.assertEqual(preview.deleted_directories, 0)
        self.assertEqual(preview.reclaimed_bytes, 15)
        self.assertEqual(preview.skipped_recent, 2)
        self.assertEqual(preview.skipped_unmanaged, 1)
        self.assertEqual(preview.skipped_symlinks, 2)
        self.assertEqual(
            preview.candidate_names,
            ("document_job_mineru_abc", "upload_spools/upload_spool_old.pdf", "word-preview-old"),
        )
        self.assertTrue(stale_spool.exists())
        self.assertTrue(stale_dir.exists())

        # 再 execute：仅删除陈旧受管文件与目录
        executed = cleaner.cleanup(dry_run=False, now=self.now)
        self.assertFalse(executed.dry_run)
        self.assertEqual(executed.deleted_files, 1)
        self.assertEqual(executed.deleted_directories, 2)
        self.assertEqual(executed.reclaimed_bytes, 15)
        self.assertEqual(executed.failed_entries, 0)
        self.assertFalse(stale_spool.exists())
        self.assertFalse(stale_dir.exists())
        self.assertFalse(stale_preview_dir.exists())
        self.assertTrue(recent_spool.exists())
        self.assertTrue(active_dir.exists())
        self.assertTrue(unmanaged_template.exists())
        self.assertTrue(top_symlink.is_symlink())
        self.assertTrue(dir_with_symlink.exists())
        self.assertTrue(outside_target.exists())

    def test_cli_defaults_to_dry_run_and_outputs_sanitized_json(self) -> None:
        stale_spool = self.spool_dir / "upload_spool_cli.pdf"
        stale_spool.write_bytes(b"payload")
        self._set_mtime(stale_spool, self.stale_ts)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cleanup_stale_temp_files.main(
                ["--data-dir", str(self.root / "data"), "--grace-seconds", "60", "--json"]
            )
        self.assertEqual(rc, 0)
        raw_out = buf.getvalue()
        self.assertNotIn(str(self.root), raw_out)
        report = json.loads(raw_out)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["matched_files"], 1)
        self.assertEqual(report["deleted_files"], 0)
        self.assertTrue(stale_spool.exists())

        buf_exec = io.StringIO()
        with redirect_stdout(buf_exec):
            rc_exec = cleanup_stale_temp_files.main(
                ["--data-dir", str(self.root / "data"), "--grace-seconds", "60", "--execute", "--json"]
            )
        self.assertEqual(rc_exec, 0)
        report_exec = json.loads(buf_exec.getvalue())
        self.assertFalse(report_exec["dry_run"])
        self.assertEqual(report_exec["deleted_files"], 1)
        self.assertFalse(stale_spool.exists())

        # 悬空符号链接作为 tmp_dir 必须计入 skipped_symlinks=1。
        broken_tmp = self.root / "broken_tmp_link"
        broken_tmp.symlink_to(self.root / "nonexistent_target")
        broken_report = StaleTempFileCleaner(broken_tmp).cleanup(dry_run=True, now=self.now)
        self.assertEqual(broken_report.skipped_symlinks, 1)

        # CLI 负 --grace-seconds 返回退出码 2 而非原始堆栈。
        rc_bad = cleanup_stale_temp_files.main(["--data-dir", str(self.root / "data"), "--grace-seconds", "-5"])
        self.assertEqual(rc_bad, 2)


if __name__ == "__main__":
    unittest.main()
