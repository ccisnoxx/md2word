"""第三批 B：独立无密网络隔离 PDF Converter 沙箱服务端、远端客户端、4 处入口接线与失败关闭测试。"""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import hashlib
import io
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError
import uvicorn

from app.core.config import REPO_ROOT, Settings
from app.core.errors import ApplicationError
from app.core.startup_guard import build_sanitized_startup_config_summary, validate_runtime_guardrails
from app.infrastructure.pdf_crop import poppler_tools_available
from app.infrastructure.pdf_sandbox_client import (
    RemotePdfPageRasterizer,
    RemotePdfSandboxClient,
    RemotePdfTableCropProvider,
)
from app.main import build_runtime
from app.sandbox.pdf_server import PdfSandboxServerSettings, create_pdf_sandbox_app
from app.sandbox.schemas import SANDBOX_TOKEN_HEADER
from app.services.auth.models import AuthenticatedUser
from app.services.document_ir.pdf_value_column_observer import PdfObservationUnavailable
from app.services.document_ir.table_placeholder import PdfCropRequest, PdfCropSource, TablePlaceholderError, checksum

SAMPLE_PDF = REPO_ROOT / "tests/fixtures/golden_samples/pdfs/OPA228_P1.pdf"


class _LoopbackSandboxServer:
    """在本地回环随机端口启动真实 FastAPI/Uvicorn pdf-sandbox 实例，用于端到端协议测试。"""

    def __init__(self, settings: PdfSandboxServerSettings) -> None:
        self.app = create_pdf_sandbox_app(settings)
        self.request_paths: list[str] = []

        @self.app.middleware("http")
        async def _record_path(request, call_next):
            self.request_paths.append(request.url.path)
            return await call_next(request)

        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self._server.serve(sockets=[self._sock])),
            daemon=True,
        )

    def __enter__(self) -> "_LoopbackSandboxServer":
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        if not self._server.started:
            raise RuntimeError("本地测试 pdf-sandbox Uvicorn 未在预期时间内启动。")
        return self

    def __exit__(self, *_exc) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)
        self._sock.close()


class PdfSandboxTests(unittest.TestCase):
    """验证 PDF 沙箱配置、鉴权、限流、4 处 Poppler 远端入口及严格失败关闭。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def test_pdf_sandbox_settings_validation_and_strict_prod_guard(self) -> None:
        # 默认保持 local，向后兼容。
        default_cfg = Settings(_env_file=None)
        self.assertEqual(default_cfg.pdf_sandbox_backend, "local")

        # remote 模式必须配置合法 URL。
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, pdf_sandbox_backend="remote", pdf_sandbox_url="")
        for bad_url in (
            "ftp://pdf-sandbox:8090",
            "http://user:pass@pdf-sandbox:8090",
            "http://pdf-sandbox:8090?foo=bar",
            "http://pdf-sandbox:8090#frag",
            "http://pdf-sandbox:badport",
            "http://pdf-sandbox:8090/../etc",
            "http://pdf sandbox:8090",
        ):
            with self.assertRaises(ValidationError, msg=f"应拒绝非法 URL: {bad_url}"):
                Settings(_env_file=None, pdf_sandbox_url=bad_url)

        # 非空 PDF_SANDBOX_TOKEN 必须为 16..256 位可见 ASCII。
        for bad_token in ("short", "a" * 15 + " ", "令牌" * 10):
            with self.assertRaises(ValidationError, msg=f"应拒绝非法 token: {bad_token!r}"):
                Settings(_env_file=None, pdf_sandbox_token=bad_token)

        # 近生产阻断 change-me 占位符；严格生产护栏在 remote 模式强制要求 PDF_SANDBOX_TOKEN。
        placeholder_cfg = Settings(
            _env_file=None,
            app_env="prod",
            data_dir=str(self.root / "placeholder"),
            jobs_access_mode="token",
            pdf_sandbox_backend="remote",
            pdf_sandbox_url="http://pdf-sandbox:8090/",
            pdf_sandbox_token="change-me-sandbox-token-1234",
        )
        self.assertEqual(placeholder_cfg.pdf_sandbox_url, "http://pdf-sandbox:8090")
        with self.assertRaisesRegex(RuntimeError, "PDF_SANDBOX_TOKEN"):
            validate_runtime_guardrails(placeholder_cfg)

        strict_missing_token = Settings(
            _env_file=None,
            app_env="prod",
            data_dir=str(self.root / "strict"),
            production_strict_config_guard=True,
            jobs_repository_backend="mysql",
            jobs_mysql_auto_schema_init=False,
            jobs_mysql_password="P" * 24,
            document_jobs_worker_backend="celery",
            jobs_access_mode="token",
            jobs_ops_access_mode="admin",
            jobs_access_token="J" * 32,
            admin_token="A" * 32,
            auth_jwt_secret_key="S" * 40,
            auth_login_trusted_proxies="127.0.0.1",
            app_cors_origins="https://md2word.example.com",
            document_jobs_celery_broker_url="redis://:RedisProdSecret1234@redis:6379/0",
            pdf_sandbox_backend="remote",
            pdf_sandbox_url="http://pdf-sandbox:8090",
            pdf_sandbox_token="",
        )
        with self.assertRaisesRegex(RuntimeError, "PDF_SANDBOX_TOKEN"):
            validate_runtime_guardrails(strict_missing_token)

        token_value = "SandboxSecretTokenValueForTest1234"
        valid_remote = strict_missing_token.model_copy(update={"pdf_sandbox_token": token_value})
        validate_runtime_guardrails(valid_remote)

        summary = build_sanitized_startup_config_summary(valid_remote)
        self.assertEqual(summary["pdf_sandbox_backend"], "remote")
        self.assertTrue(summary["pdf_sandbox_url_configured"])
        self.assertTrue(summary["pdf_sandbox_token_configured"])
        self.assertNotIn(token_value, json.dumps(summary))

    def test_sandbox_server_auth_size_limit_and_concurrency_guard(self) -> None:
        token = "SandboxServerAuthToken12345678"
        app = create_pdf_sandbox_app(
            PdfSandboxServerSettings(
                pdf_sandbox_token=token,
                pdf_sandbox_max_request_bytes=1_048_576,
                pdf_sandbox_max_concurrency=1,
                pdf_sandbox_slot_wait_seconds=0.05,
            )
        )
        with TestClient(app) as client:
            # /health/live 免鉴权，便于 Compose 存活探针调用。
            live = client.get("/health/live")
            self.assertEqual(live.status_code, 200)
            self.assertEqual(live.json(), {"status": "ok"})

            # /health/ready 与 /v1/pdf/* 强制校验内部令牌且拦截非 ASCII 防 500。
            self.assertEqual(client.get("/health/ready").status_code, 401)
            self.assertEqual(
                client.get("/health/ready", headers={SANDBOX_TOKEN_HEADER: "wrong-token-12345678"}).status_code,
                401,
            )
            self.assertEqual(
                client.get("/health/ready", headers={b"x-pdf-sandbox-token": b"bad-\xe9-token-123456"}).status_code,
                401,
            )
            ready = client.get("/health/ready", headers={SANDBOX_TOKEN_HEADER: token})
            self.assertIn(ready.status_code, (200, 503))
            self.assertIn("poppler_tools_available", ready.json())

            # 空体、非 PDF、SHA-256 不匹配与超限 413。
            headers = {SANDBOX_TOKEN_HEADER: token, "Content-Type": "application/pdf"}
            self.assertEqual(client.post("/v1/pdf/page-count", headers=headers, content=b"").status_code, 400)
            self.assertEqual(client.post("/v1/pdf/page-count", headers=headers, content=b"not a pdf").status_code, 400)
            bad_sha = client.post(
                "/v1/pdf/page-count",
                headers={**headers, "X-Pdf-Sha256": "sha256:" + "0" * 64},
                content=b"%PDF-1.4\n%%EOF",
            )
            self.assertEqual(bad_sha.status_code, 400)

            oversized = client.post(
                "/v1/pdf/page-count",
                headers=headers,
                content=b"%PDF-" + b"0" * (1_048_576 + 10),
            )
            self.assertEqual(oversized.status_code, 413)
            self.assertEqual(oversized.json()["error_code"], "payload_too_large")

            # 沙箱自身也必须阻断 change-me* 占位符令牌。
            with self.assertRaises(ValidationError):
                PdfSandboxServerSettings(pdf_sandbox_token="change-me-sandbox-placeholder")

            # 双 PDF 比对端点：缺 X-Source-Size-Bytes 返 400；超大 source_size 或无 Content-Length 的 chunked 超限流均返 413。
            self.assertEqual(
                client.post(
                    "/v1/pdf/compare-pages",
                    headers={SANDBOX_TOKEN_HEADER: token},
                    content=b"%PDF-1.4\n%%EOF",
                ).status_code,
                400,
            )
            oversized_compare = client.post(
                "/v1/pdf/compare-pages",
                headers={
                    SANDBOX_TOKEN_HEADER: token,
                    "X-Source-Size-Bytes": str(1_048_576 + 1),
                },
                content=b"",
            )
            self.assertEqual(oversized_compare.status_code, 413)

            def _oversized_chunked_body():
                yield b"%PDF-1.4\n%%EOF"
                for _ in range(18):
                    yield b"%PDF-" + (b"x" * 65_531)

            chunked_compare = client.post(
                "/v1/pdf/compare-pages",
                headers={
                    SANDBOX_TOKEN_HEADER: token,
                    "Content-Type": "application/octet-stream",
                    "X-Source-Size-Bytes": "14",
                },
                content=_oversized_chunked_body(),
            )
            self.assertEqual(chunked_compare.status_code, 413)
            self.assertEqual(chunked_compare.json()["error_code"], "payload_too_large")

            # 并发槽位耗尽时快速返回 429 sandbox_busy。
            semaphore: asyncio.Semaphore = app.state.sandbox_semaphore
            semaphore._value = 0
            try:
                busy = client.post("/v1/pdf/page-count", headers=headers, content=b"%PDF-1.4\n%%EOF")
                self.assertEqual(busy.status_code, 429)
                self.assertEqual(busy.json()["error_code"], "sandbox_busy")
            finally:
                semaphore._value = 1

    @unittest.skipUnless(poppler_tools_available() and SAMPLE_PDF.is_file(), "端到端沙箱实测需要本地 Poppler 与样本 PDF")
    def test_remote_sandbox_end_to_end_covers_all_four_poppler_call_sites(self) -> None:
        token = "EndToEndSandboxToken1234567890"
        sample_bytes = SAMPLE_PDF.read_bytes()
        sample_sha256 = checksum(sample_bytes)

        with _LoopbackSandboxServer(PdfSandboxServerSettings(pdf_sandbox_token=token)) as sandbox:
            settings = Settings(
                _env_file=None,
                app_env="test",
                data_dir=str(self.root / "e2e"),
                pdf_sandbox_backend="remote",
                pdf_sandbox_url=sandbox.base_url,
                pdf_sandbox_token=token,
            )
            runtime = build_runtime(settings, initialize=True)
            self.assertIsInstance(runtime.document_ir_service.pdf_crop_provider, RemotePdfTableCropProvider)
            self.assertIsInstance(runtime.document_ir_service.page_rasterizer, RemotePdfPageRasterizer)
            self.assertIsNotNone(runtime.document_ir_service.pdf_value_column_observer)
            self.assertIsNotNone(runtime.document_ir_service.pdf_page_comparator)

            # 1. 健康检查探测远端 /health/ready，并验证短 TTL 缓存生效（连续两次仅发 1 次探针）。
            checks = runtime.health_service.build_dependency_checks()
            checks_cached = runtime.health_service.build_dependency_checks()
            self.assertTrue(checks["pdf_crop_tools_available"])
            self.assertTrue(checks_cached["pdf_crop_tools_available"])
            self.assertEqual(sandbox.request_paths.count("/health/ready"), 1)
            self.assertEqual(checks["pdf_sandbox_backend"], "remote")
            self.assertTrue(checks["pdf_sandbox_ready"])
            self.assertIsNone(checks["pdf_sandbox_error"])
            self.assertEqual(getattr(runtime.document_ir_service.page_rasterizer, "DPI", None), 144)

            # 2. 入口 1：FileUploadService 流式上传页数校验走远端 /v1/pdf/page-count。
            user = AuthenticatedUser(
                id="user_1",
                username="operator",
                role="operator",
                tenant_id="tenant_default",
                company_id="company_default",
                department_id="default_department",
                token_scopes=["document_jobs:create"],
            )
            auth = runtime.file_upload_service.create_upload_authorization(
                user=user,
                filename="OPA228_P1.pdf",
                mime_type="application/pdf",
                size_bytes=len(sample_bytes),
                checksum_sha256=sample_sha256,
                job_id=None,
            )
            spool_path = self.root / "spool.pdf"
            spool_path.write_bytes(sample_bytes)
            uploaded = runtime.file_upload_service.upload_authorized_content(
                file_id=auth.record.id,
                user=user,
                source_path=spool_path,
                content_type="application/pdf",
                precomputed_size_bytes=len(sample_bytes),
                precomputed_sha256=sample_sha256,
            )
            self.assertEqual(uploaded.metadata["page_count"], 1)

            # 3. 入口 2a/2b：表格裁切与整页栅格走远端 /v1/pdf/crop 与 /v1/pdf/rasterize。
            source = PdfCropSource(file_id=uploaded.id, content=sample_bytes, checksum_sha256=sample_sha256)
            observer_fn = runtime.document_ir_service.pdf_value_column_observer
            assert observer_fn is not None
            observed = observer_fn(SAMPLE_PDF, page_index=0, deadline=time.monotonic() + 15.0)
            self.assertEqual(observed.page_count, 1)
            self.assertGreater(observed.width, 0)
            self.assertGreater(observed.height, 0)

            crop_provider = runtime.document_ir_service.pdf_crop_provider
            assert crop_provider is not None
            cropped = crop_provider.crop(
                PdfCropRequest(
                    source=source,
                    page_index=0,
                    bbox=(10.0, 10.0, min(120.0, observed.width - 10.0), min(120.0, observed.height - 10.0)),
                    frame=(observed.width, observed.height),
                )
            )
            self.assertTrue(cropped.content.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(cropped.provider, "poppler-pdftoppm/v1")

            rasterizer = runtime.document_ir_service.page_rasterizer
            assert rasterizer is not None
            raster_png = rasterizer.rasterize(source, 0)
            self.assertTrue(raster_png.startswith(b"\x89PNG\r\n\x1a\n"))

            # 4. 入口 4：双 PDF 版面等价比对走远端 /v1/pdf/compare-pages。
            comparator_fn = runtime.document_ir_service.pdf_page_comparator
            assert comparator_fn is not None
            comparison = comparator_fn(SAMPLE_PDF, spool_path, deadline=time.monotonic() + 20.0)
            self.assertIsNotNone(comparison)
            assert comparison is not None
            self.assertEqual(comparison.page_count, 1)

            # 确认全部 6 条远端端点均被实际命中。
            for expected_path in (
                "/health/ready",
                "/v1/pdf/page-count",
                "/v1/pdf/observe-value-columns",
                "/v1/pdf/crop",
                "/v1/pdf/rasterize",
                "/v1/pdf/compare-pages",
            ):
                self.assertIn(expected_path, sandbox.request_paths)

    def test_remote_sandbox_fail_closed_never_falls_back_to_local_poppler(self) -> None:
        # 启动返回畸形/损坏响应的伪造沙箱端点，验证客户端严格失败关闭且零本地 Poppler 回退。
        class _BadSandboxHandler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(401)
                self.end_headers()

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                if self.path.startswith("/v1/pdf/crop") or self.path.startswith("/v1/pdf/rasterize"):
                    # 返回损坏 PNG 字节，验证客户端二次校验拒绝。
                    body = b"corrupted-not-a-png"
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/v1/pdf/observe-value-columns"):
                    # 返回含未知字段的 JSON，验证 extra=forbid 拒绝。
                    body = b'{"width": 100, "height": 100, "page_count": 1, "extractor_version": "v1", "evil": true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(503)
                self.end_headers()

            def log_message(self, format, *args):  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), _BadSandboxHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{server.server_port}"
            client = RemotePdfSandboxClient(base_url=base_url, token="ValidSandboxToken123456")
            pdf_bytes = b"%PDF-1.4\n%%EOF"
            pdf_path = self.root / "bad_test.pdf"
            pdf_path.write_bytes(pdf_bytes)
            source = PdfCropSource(file_id="f1", content=pdf_bytes, checksum_sha256=checksum(pdf_bytes))

            with patch(
                "app.infrastructure.poppler_runner.run_poppler_capture",
                side_effect=AssertionError("remote 模式严禁回退本地 run_poppler_capture"),
            ), patch(
                "app.infrastructure.poppler_runner.run_poppler_to_file",
                side_effect=AssertionError("remote 模式严禁回退本地 run_poppler_to_file"),
            ):
                ready, reason = client.check_ready(timeout=1.0)
                self.assertFalse(ready)
                self.assertEqual(reason, "pdf_sandbox_auth_failed")

                with self.assertRaises(ApplicationError) as page_err:
                    client.read_page_count_from_path(pdf_path)
                self.assertEqual(page_err.exception.code, "service_unavailable")

                with self.assertRaises(TablePlaceholderError) as crop_err:
                    client.crop_table(PdfCropRequest(source=source, page_index=0, bbox=(0, 0, 10, 10), frame=(100, 100)))
                self.assertEqual(crop_err.exception.code, "table_placeholder_integrity_failed")

                with self.assertRaises(TablePlaceholderError) as raster_err:
                    client.rasterize_page(source, 0)
                self.assertEqual(raster_err.exception.code, "table_placeholder_integrity_failed")

                with self.assertRaises(PdfObservationUnavailable):
                    client.observe_value_columns(pdf_path, page_index=0, deadline=time.monotonic() + 5.0)

                with self.assertRaises(PdfObservationUnavailable):
                    client.compare_pages(pdf_path, pdf_path, deadline=time.monotonic() + 5.0)

                # 确认 HealthService 在远端鉴权失败时将 pdf_crop_tools_available 置为 False。
                runtime = build_runtime(
                    Settings(
                        _env_file=None,
                        app_env="test",
                        data_dir=str(self.root / "health_fail"),
                        pdf_sandbox_backend="remote",
                        pdf_sandbox_url=base_url,
                        pdf_sandbox_token="ValidSandboxToken123456",
                    ),
                    initialize=True,
                )
                checks = runtime.health_service.build_dependency_checks()
                self.assertFalse(checks["pdf_crop_tools_available"])
                self.assertEqual(checks["pdf_sandbox_error"], "pdf_sandbox_auth_failed")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_remote_client_verifies_crop_dimensions_output_sha256_text_unavailable_and_timeout(self) -> None:
        # 构造合法 1x1 PNG（尺寸与请求 20x20 裁切框不符），以及缺失 X-Output-Sha256、pdf_text_unavailable 场景。
        buf = io.BytesIO()
        Image.new("RGB", (1, 1), color=(255, 255, 255)).save(buf, format="PNG")
        tiny_png = buf.getvalue()
        tiny_sha256 = f"sha256:{hashlib.sha256(tiny_png).hexdigest()}"
        seen_timeout_queries: list[str] = []

        class _EdgeHandler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                seen_timeout_queries.append(self.path)
                if self.path.startswith("/v1/pdf/crop"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(tiny_png)))
                    self.send_header("X-Output-Sha256", tiny_sha256)
                    self.end_headers()
                    self.wfile.write(tiny_png)
                    return
                if self.path.startswith("/v1/pdf/rasterize"):
                    # 省略 X-Output-Sha256 头，客户端必须拒绝。
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(tiny_png)))
                    self.end_headers()
                    self.wfile.write(tiny_png)
                    return
                if self.path.startswith("/v1/pdf/observe-value-columns"):
                    payload = json.dumps(
                        {
                            "error_code": "observation_unavailable",
                            "detail": "无文本层",
                            "reason": "pdf_text_unavailable",
                        }
                    ).encode("utf-8")
                    self.send_response(422)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), _EdgeHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = RemotePdfSandboxClient(
                base_url=f"http://127.0.0.1:{server.server_port}",
                token="EdgeSandboxToken12345678",
                request_timeout_seconds=90.0,
            )
            pdf_bytes = b"%PDF-1.4\n%%EOF"
            pdf_path = self.root / "edge.pdf"
            pdf_path.write_bytes(pdf_bytes)
            source = PdfCropSource(file_id="f_edge", content=pdf_bytes, checksum_sha256=checksum(pdf_bytes))

            # 1. 合法 1x1 PNG 但尺寸不匹配请求 bbox=(0,0,10,10)（期望 20x20）必须拒绝，且透传 timeout_seconds=90.0。
            with self.assertRaises(TablePlaceholderError) as crop_err:
                client.crop_table(PdfCropRequest(source=source, page_index=0, bbox=(0, 0, 10, 10), frame=(100, 100)))
            self.assertEqual(crop_err.exception.code, "table_placeholder_crop_failed")
            self.assertIn("timeout_seconds=90.0", seen_timeout_queries[0])

            # 2. 缺失 X-Output-Sha256 的 PNG 必须按完整性失败拒绝。
            with self.assertRaises(TablePlaceholderError) as raster_err:
                client.rasterize_page(source, 0)
            self.assertEqual(raster_err.exception.code, "table_placeholder_integrity_failed")

            # 3. 远端返回 pdf_text_unavailable 原因码必须原样保留。
            with self.assertRaises(PdfObservationUnavailable) as obs_err:
                client.observe_value_columns(pdf_path, page_index=0, deadline=time.monotonic() + 80.0)
            self.assertEqual(obs_err.exception.reason, "pdf_text_unavailable")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
