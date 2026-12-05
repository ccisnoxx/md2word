from __future__ import annotations

import asyncio
import hashlib
from contextlib import contextmanager
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from starlette.requests import Request

from app.core.errors import ApplicationError, http_status_for
from app.domains.audit.models import ActorContext
from app.domains.files.models import DocumentFileRecord
from app.domains.files.router import _upload_content_locks, upload_file_content
from app.services.auth.models import AuthenticatedUser


class FileUploadAsyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.user = AuthenticatedUser(
            id="user_upload",
            username="upload_operator",
            role="operator",
            tenant_id="tenant_upload",
            company_id="company_upload",
        )
        self.record = DocumentFileRecord(
            id="file_upload",
            tenant_id=self.user.tenant_id,
            company_id=self.user.company_id,
            file_type="source_pdf",
            storage_provider="local_object",
            bucket="",
            object_key="source/file_upload.pdf",
            original_filename="source.pdf",
            mime_type="application/pdf",
            size_bytes=8,
            status="uploaded",
            created_by=self.user.id,
        )
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.spool_root = Path(self.temp_dir.name) / "tmp"
        self.runtime = SimpleNamespace(
            settings=SimpleNamespace(jobs_upload_max_bytes=8, tmp_dir=self.spool_root),
            file_upload_service=SimpleNamespace(upload_authorized_content=Mock(return_value=self.record)),
            audit_service=SimpleNamespace(record=Mock()),
        )

    def _request(self, *chunks: bytes) -> Request:
        loop_thread = threading.get_ident()
        messages = iter(
            {
                "type": "http.request",
                "body": chunk,
                "more_body": index < len(chunks) - 1,
            }
            for index, chunk in enumerate(chunks)
        )

        async def receive():
            self.assertEqual(threading.get_ident(), loop_thread)
            return next(messages)

        return Request(
            {
                "type": "http",
                "method": "PUT",
                "path": "/files/file_upload/content",
                "headers": [(b"content-type", b"application/pdf")],
            },
            receive,
        )

    async def test_upload_and_audit_allow_event_loop_to_progress(self) -> None:
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        phases: list[str] = []
        worker_threads: list[int] = []

        def observe_loop_progress(phase: str) -> None:
            # 同步步骤等待 loop 回调；直接在 loop 内执行时会超时，线程池执行时能立即交接。
            resumed = threading.Event()
            loop.call_soon_threadsafe(resumed.set)
            self.assertTrue(resumed.wait(timeout=2), f"{phase} 阶段阻塞了事件循环。")
            phases.append(phase)
            worker_threads.append(threading.get_ident())

        received_payloads: list[bytes] = []

        def upload(**kwargs):
            observe_loop_progress("upload")
            received_payloads.append(kwargs["source_path"].read_bytes())
            return self.record

        def audit(**kwargs):
            observe_loop_progress("audit")

        self.runtime.file_upload_service.upload_authorized_content.side_effect = upload
        self.runtime.audit_service.record.side_effect = audit

        response = await upload_file_content(
            self.record.id,
            self._request(b"%PDF", b"data"),
            self.runtime,
            self.user,
            "trace_upload",
        )

        self.assertEqual(phases, ["upload", "audit"])
        self.assertNotEqual(worker_threads[0], loop_thread)
        self.assertEqual(worker_threads[0], worker_threads[1])
        # C新增的删除预留和复核版本属于内部持久化事实，不进入现有公开文件响应。
        self.assertEqual(
            response.file.model_dump(),
            self.record.model_dump(exclude={"deletion_claim", "review_source_revision"}),
        )
        self.assertEqual(received_payloads, [b"%PDFdata"])
        call_kwargs = self.runtime.file_upload_service.upload_authorized_content.call_args.kwargs
        self.assertEqual(call_kwargs["file_id"], self.record.id)
        self.assertIs(call_kwargs["user"], self.user)
        self.assertEqual(call_kwargs["content_type"], "application/pdf")
        self.assertEqual(call_kwargs["precomputed_size_bytes"], 8)
        self.assertEqual(
            call_kwargs["precomputed_sha256"],
            f"sha256:{hashlib.sha256(b'%PDFdata').hexdigest()}",
        )
        self.assertFalse(call_kwargs["source_path"].exists(), "上传完成后必须清理 spool 临时文件。")
        self.runtime.audit_service.record.assert_called_once_with(
            actor=ActorContext(actor_id=self.user.id, actor_role=self.user.role, source="jwt"),
            action="file.upload_content",
            target_type="document_file",
            target_id=self.record.id,
            trace_id="trace_upload",
        )

    async def test_concurrent_uploads_serialize_without_blocking_event_loop(self) -> None:
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        first_upload_started = asyncio.Event()
        first_audit_started = asyncio.Event()
        second_reached_worker = asyncio.Event()
        release_upload = threading.Event()
        release_audit = threading.Event()
        process_lock = threading.Lock()
        phases: list[str] = []

        class ObservedLockPool:
            @contextmanager
            def acquire(observed, key: str):
                self.assertEqual(key, self.record.id)
                self.assertNotEqual(threading.get_ident(), loop_thread, "上传锁不能在事件循环线程获取。")
                if not process_lock.acquire(blocking=False):
                    # 确认第二个工作线程已经排队，避免靠短暂等待推测它是否执行。
                    loop.call_soon_threadsafe(second_reached_worker.set)
                    process_lock.acquire()
                try:
                    yield
                finally:
                    process_lock.release()

        def upload(**kwargs):
            name = kwargs["source_path"].read_bytes().decode("ascii")
            phases.append(f"upload_{name}")
            if name == "first":
                loop.call_soon_threadsafe(first_upload_started.set)
                self.assertTrue(release_upload.wait(timeout=5), "首个上传没有被释放。")
            else:
                loop.call_soon_threadsafe(second_reached_worker.set)
            return self.record

        def audit(**kwargs):
            name = kwargs["trace_id"]
            phases.append(f"audit_{name}")
            if name == "first":
                loop.call_soon_threadsafe(first_audit_started.set)
                self.assertTrue(release_audit.wait(timeout=5), "首个审计没有被释放。")

        self.runtime.file_upload_service.upload_authorized_content.side_effect = upload
        self.runtime.audit_service.record.side_effect = audit

        with patch("app.domains.files.router._upload_content_locks", ObservedLockPool()):
            first = asyncio.create_task(
                upload_file_content(self.record.id, self._request(b"first"), self.runtime, self.user, "first")
            )
            second = None
            try:
                await asyncio.wait_for(first_upload_started.wait(), timeout=2)
                second = asyncio.create_task(
                    upload_file_content(self.record.id, self._request(b"second"), self.runtime, self.user, "second")
                )
                await asyncio.wait_for(second_reached_worker.wait(), timeout=2)
                self.assertEqual(phases, ["upload_first"], "并发请求的同步上传段发生了重叠。")
                release_upload.set()
                await asyncio.wait_for(first_audit_started.wait(), timeout=2)
                self.assertEqual(phases, ["upload_first", "audit_first"])
                release_audit.set()
                responses = await asyncio.wait_for(asyncio.gather(first, second), timeout=2)
            finally:
                release_upload.set()
                release_audit.set()
                await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)

        self.assertEqual(phases, ["upload_first", "audit_first", "upload_second", "audit_second"])
        self.assertEqual([response.file.id for response in responses], [self.record.id, self.record.id])

    async def test_concurrent_uploads_for_different_file_ids_run_in_parallel_and_release_pool(self) -> None:
        both_inside_upload = threading.Barrier(2, timeout=3)
        second_record = self.record.model_copy(update={"id": "file_upload_other", "object_key": "source/other.pdf"})

        def upload(**kwargs):
            # 两个不同 file_id 若被全局锁串行化，Barrier 会超时失败；按 file_id 细粒度加锁则同时穿过屏障。
            both_inside_upload.wait()
            return self.record if kwargs["file_id"] == self.record.id else second_record

        self.runtime.file_upload_service.upload_authorized_content.side_effect = upload

        responses = await asyncio.wait_for(
            asyncio.gather(
                upload_file_content(self.record.id, self._request(b"file-a"), self.runtime, self.user, "trace-a"),
                upload_file_content(second_record.id, self._request(b"file-b"), self.runtime, self.user, "trace-b"),
            ),
            timeout=5,
        )

        self.assertEqual([response.file.id for response in responses], [self.record.id, second_record.id])
        self.assertEqual(len(_upload_content_locks._entries), 0)

    async def test_upload_errors_propagate_without_audit(self) -> None:
        for error in (
            ApplicationError("conflict", "文件当前状态不允许重复上传。"),
            OSError("测试对象写入失败。"),
        ):
            with self.subTest(error_type=type(error).__name__):
                self.runtime.file_upload_service.upload_authorized_content.side_effect = error
                with self.assertRaises(type(error)) as caught:
                    await upload_file_content(
                        self.record.id,
                        self._request(b"%PDFdata"),
                        self.runtime,
                        self.user,
                        "trace_upload",
                    )
                self.assertIs(caught.exception, error)
                self.runtime.audit_service.record.assert_not_called()
                self.runtime.file_upload_service.upload_authorized_content.side_effect = None
                response = await asyncio.wait_for(
                    upload_file_content(
                        self.record.id,
                        self._request(b"%PDFdata"),
                        self.runtime,
                        self.user,
                        "trace_upload",
                    ),
                    timeout=2,
                )
                self.assertEqual(response.file.id, self.record.id)
                self.runtime.audit_service.record.assert_called_once()
                self.runtime.audit_service.record.reset_mock()

    async def test_audit_error_remains_visible_after_upload(self) -> None:
        error = OSError("测试审计写入失败。")
        calls = Mock()
        calls.attach_mock(self.runtime.file_upload_service.upload_authorized_content, "upload")
        calls.attach_mock(self.runtime.audit_service.record, "audit")
        self.runtime.audit_service.record.side_effect = error

        with self.assertRaises(OSError) as caught:
            await upload_file_content(
                self.record.id,
                self._request(b"%PDFdata"),
                self.runtime,
                self.user,
                "trace_upload",
            )

        self.assertIs(caught.exception, error)
        self.assertEqual([call[0] for call in calls.mock_calls], ["upload", "audit"])
        self.runtime.audit_service.record.side_effect = None
        response = await asyncio.wait_for(
            upload_file_content(
                self.record.id,
                self._request(b"%PDFdata"),
                self.runtime,
                self.user,
                "trace_upload",
            ),
            timeout=2,
        )
        self.assertEqual(response.file.id, self.record.id)

    async def test_oversized_body_rejects_before_upload_and_audit(self) -> None:
        with self.assertRaises(ApplicationError) as caught:
            await upload_file_content(
                self.record.id,
                self._request(b"%PDF", b"large"),
                self.runtime,
                self.user,
                "trace_upload",
            )

        self.assertEqual(http_status_for(caught.exception), 413)
        self.assertEqual(caught.exception.code, "file_too_large")
        self.runtime.file_upload_service.upload_authorized_content.assert_not_called()
        self.runtime.audit_service.record.assert_not_called()
        self.assertEqual(list((self.spool_root / "upload_spools").glob("upload_spool_*")), [])


if __name__ == "__main__":
    unittest.main()
