from __future__ import annotations

import io
import ipaddress
import json
import logging
import os
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from requests.adapters import HTTPAdapter

from app.clients.mineru_client import MinerUClient, MinerUError
from app.clients.mineru_result_url import (
    MinerUDnsResolutionError,
    validate_mineru_result_url,
    validate_mineru_upload_url,
)
from app.core.config import Settings
from app.main import build_runtime
from tests.test_mineru_download_boundary import DownloadTransport


UPLOAD_SECRET = "synthetic-upload-presign-secret"
PUBLIC_TEST_IP = "93.184.216.34"


def _private_v4(first: int, second: int, third: int, fourth: int) -> str:
    return str(ipaddress.IPv4Address((first << 24) | (second << 16) | (third << 8) | fourth))


class MinerUUploadBoundaryTests(unittest.TestCase):
    """验证 MinerU 上传出站地址策略、隔离 Session、禁重定向、DNS 私网拒绝及 POST 零自动重试。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.pdf_path = self.root / "sample.pdf"
        self.pdf_path.write_bytes(b"%PDF-1.4\nsample-body")
        self.log_text = io.StringIO()
        handler = logging.StreamHandler(self.log_text)
        logger = logging.getLogger("system")
        self.addCleanup(logger.setLevel, logger.level)
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)

    def _make_client(
        self,
        *,
        upload_hosts=("mineru.net", "cdn-mineru.openxlab.org.cn", "aliyuncs.com"),
        upload_trust_env: bool = False,
        host_ip_resolver=None,
    ) -> MinerUClient:
        client = MinerUClient(
            api_token=f"api-{UPLOAD_SECRET}",
            user_token=f"uid-{UPLOAD_SECRET}",
            result_host_allowlist=("mineru.net", "cdn-mineru.openxlab.org.cn"),
            upload_host_allowlist=upload_hosts,
            upload_trust_env=upload_trust_env,
            host_ip_resolver=host_ip_resolver or (lambda _host, _port: (PUBLIC_TEST_IP,)),
        )
        self.addCleanup(client.session.close)
        return client

    def _batch_response(self, upload_url: str, *, batch_id: str = "batch-upload-1") -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response.url = f"{MinerUClient.API_BASE}{MinerUClient.PATH_BATCH_UPLOAD}"
        response._content = json.dumps(
            {"code": 0, "data": {"batch_id": batch_id, "file_urls": [upload_url]}}
        ).encode("utf-8")
        return response

    def test_upload_url_validator_rejects_disallowed_schemes_hosts_ports_and_ips(self) -> None:
        private_a = _private_v4(10, 0, 0, 8)
        private_b = _private_v4(172, 16, 1, 2)
        private_c = _private_v4(192, 168, 1, 9)
        invalid_urls = [
            "",
            "http://bucket.oss-cn-shanghai.aliyuncs.com/file.pdf",
            "https://evil.example/file.pdf",
            "https://aliyuncs.com.evil.example/file.pdf",
            f"https://user:{UPLOAD_SECRET}@mineru.net/file.pdf",
            "https://mineru.net:8443/file.pdf",
            "https://127.0.0.1/file.pdf",
            "https://169.254.169.254/latest/meta-data/",
            f"https://{private_a}/file.pdf",
            "https://[::1]/file.pdf",
            r"https://evil.com\.mineru.net/file.pdf",
            "https://bad..mineru.net/file.pdf",
        ]
        for url in invalid_urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    validate_mineru_upload_url(url, ("mineru.net", "aliyuncs.com"))

        with self.assertRaises(ValueError):
            validate_mineru_result_url(r"https://evil.com\.mineru.net/result.zip", ("mineru.net",))

        for disallowed_ip in (
            "127.0.0.1",
            "169.254.169.254",
            private_a,
            private_b,
            private_c,
            "::1",
            "fe80::1",
            f"::ffff:{private_a}",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
        ):
            with self.subTest(disallowed_ip=disallowed_ip):
                with self.assertRaises(ValueError):
                    validate_mineru_upload_url(
                        "https://bucket.oss-cn-shanghai.aliyuncs.com/file.pdf",
                        ("aliyuncs.com",),
                        ip_resolver=lambda _host, _port, ip=disallowed_ip: (ip,),
                    )
                with self.assertRaises(ValueError):
                    validate_mineru_result_url(
                        "https://mineru.net/result.zip",
                        ("mineru.net",),
                        ip_resolver=lambda _host, _port, ip=disallowed_ip: (ip,),
                    )

        # 白名单中即使误配 IP 字面量或通配符也会被忽略并拒绝。
        with self.assertRaises(ValueError):
            validate_mineru_upload_url("https://127.0.0.1/file.pdf", ("127.0.0.1", "*"))

    def test_upload_rejects_disallowed_url_with_zero_put_requests_and_redacted_error(self) -> None:
        client = self._make_client()
        evil_url = f"http://127.0.0.1/leak?token={UPLOAD_SECRET}"
        sent_requests: list[requests.PreparedRequest] = []

        def fake_send(_adapter, request, **_kwargs):
            sent_requests.append(request)
            if request.method == "POST":
                return self._batch_response(evil_url)
            self.fail("违规上传目标不应收到任何 PUT 请求")

        with patch.object(HTTPAdapter, "send", autospec=True, side_effect=fake_send):
            try:
                client.upload_files_batch([self.pdf_path])
            except MinerUError as exc:
                self.assertNotIn(UPLOAD_SECRET, str(exc))
                self.assertNotIn("127.0.0.1", str(exc))
                self.assertNotIn(UPLOAD_SECRET, traceback.format_exc())
                self.assertNotIn(UPLOAD_SECRET, self.log_text.getvalue())
            else:
                self.fail("违规上传 URL 必须被拒绝")
        self.assertEqual([req.method for req in sent_requests], ["POST"])

    def test_upload_rejects_private_dns_resolution_and_blocks_redirects(self) -> None:
        private_ip = _private_v4(10, 1, 2, 3)
        client_dns = self._make_client(host_ip_resolver=lambda _host, _port: (private_ip,))
        upload_url = f"https://bucket.oss-cn-shanghai.aliyuncs.com/doc.pdf?signature={UPLOAD_SECRET}"
        dns_requests: list[requests.PreparedRequest] = []

        def fake_send_dns(_adapter, request, **_kwargs):
            dns_requests.append(request)
            if request.method == "POST":
                return self._batch_response(upload_url)
            self.fail("解析到私网 IP 时不得发出 PUT 请求")

        with patch.object(HTTPAdapter, "send", autospec=True, side_effect=fake_send_dns):
            with self.assertRaises(MinerUError) as raised:
                client_dns.upload_files_batch([self.pdf_path])
        self.assertNotIn(UPLOAD_SECRET, str(raised.exception))
        self.assertEqual([req.method for req in dns_requests], ["POST"])

        # 合法首跳返回 302 时不得跟随重定向发送 PDF 正文。
        client_redirect = self._make_client()
        redirect_requests: list[requests.PreparedRequest] = []

        def fake_send_redirect(_adapter, request, **_kwargs):
            redirect_requests.append(request)
            if request.method == "POST":
                return self._batch_response(upload_url)
            response = requests.Response()
            response.status_code = 302
            response.url = request.url
            response.request = request
            response.headers["Location"] = "https://bucket.oss-cn-shanghai.aliyuncs.com/other.pdf"
            return response

        with patch.object(HTTPAdapter, "send", autospec=True, side_effect=fake_send_redirect):
            with self.assertRaises(MinerUError) as raised_redirect:
                client_redirect.upload_files_batch([self.pdf_path])
        self.assertIn("HTTP 302", str(raised_redirect.exception))
        self.assertNotIn(UPLOAD_SECRET, str(raised_redirect.exception))
        self.assertEqual([req.method for req in redirect_requests], ["POST", "PUT"])

    def test_upload_isolates_headers_and_respects_trust_env_toggle(self) -> None:
        upload_url = f"https://bucket.oss-cn-shanghai.aliyuncs.com/doc.pdf?signature={UPLOAD_SECRET}"

        for trust_env in (False, True):
            with self.subTest(trust_env=trust_env):
                client = self._make_client(upload_trust_env=trust_env)
                client.session.cookies.set("api_cookie", UPLOAD_SECRET, domain="mineru.net")
                put_requests: list[tuple[requests.PreparedRequest, dict]] = []

                def fake_send(_adapter, request, **kwargs):
                    if request.method == "POST":
                        return self._batch_response(upload_url)
                    put_requests.append((request, kwargs))
                    response = requests.Response()
                    response.status_code = 200
                    response.url = request.url
                    response.request = request
                    return response

                with patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.test:8080"}), patch.object(
                    HTTPAdapter, "send", autospec=True, side_effect=fake_send,
                ):
                    batch_id, urls = client.upload_files_batch([self.pdf_path])

                self.assertEqual(batch_id, "batch-upload-1")
                self.assertEqual(urls, [upload_url])
                self.assertEqual(len(put_requests), 1)
                put_request, put_options = put_requests[0]
                for forbidden_header in ("Authorization", "token", "Cookie", "Content-Type"):
                    self.assertNotIn(forbidden_header, put_request.headers)
                if trust_env:
                    self.assertEqual(put_options["proxies"].get("https"), "http://proxy.test:8080")
                else:
                    self.assertEqual(put_options["proxies"], {})

    def test_retry_only_allows_get_and_blocks_post_auto_retry(self) -> None:
        client = self._make_client()
        https_adapter = client.session.get_adapter("https://mineru.net")
        retry = https_adapter.max_retries
        self.assertEqual(retry.allowed_methods, frozenset({"GET"}))
        self.assertFalse(retry.is_retry("POST", 502))
        self.assertFalse(retry.is_retry("PUT", 503))
        self.assertTrue(retry.is_retry("GET", 502))

    def test_download_rejects_private_dns_and_ip_literal(self) -> None:
        private_ip = _private_v4(192, 168, 10, 5)
        client = self._make_client(host_ip_resolver=lambda _host, _port: (private_ip,))
        output = self.root / "out.zip"
        transport = DownloadTransport([(200, None, b"zip", False)])
        with transport.installed():
            with self.assertRaises(MinerUError):
                client.download_result_zip("https://mineru.net/result.zip", output)
        self.assertEqual(transport.requests, [])
        self.assertFalse(output.exists())

    def test_production_factory_injects_upload_allowlist_and_trust_env(self) -> None:
        settings = Settings(
            _env_file=None,
            app_env="test",
            data_dir=str(self.root / "runtime"),
            mineru_api_token="api-token-factory",
            mineru_uid="uid-factory",
            mineru_result_host_allowlist="mineru.net",
            mineru_upload_host_allowlist="custom-upload.aliyuncs.com,mineru.net",
            mineru_upload_trust_env=True,
            jobs_artifact_storage_backend="local_object",
        )
        runtime = build_runtime(settings, initialize=False)
        client = runtime.document_job_execution_service.mineru.build_mineru_client()
        self.addCleanup(client.session.close)
        self.assertEqual(client.result_host_allowlist, ("mineru.net",))
        self.assertEqual(client.upload_host_allowlist, ("custom-upload.aliyuncs.com", "mineru.net"))
        self.assertTrue(client.upload_trust_env)

    def test_dns_resolution_failure_reports_dns_error_distinct_from_policy_violation(self) -> None:
        def failing_dns(_host: str, _port: int):
            raise MinerUDnsResolutionError("MinerU 目标地址域名解析失败")

        client = self._make_client(host_ip_resolver=failing_dns)
        upload_url = f"https://bucket.oss-cn-shanghai.aliyuncs.com/doc.pdf?signature={UPLOAD_SECRET}"
        with patch.object(HTTPAdapter, "send", autospec=True, return_value=self._batch_response(upload_url)):
            with self.assertRaises(MinerUError) as upload_err:
                client.upload_files_batch([self.pdf_path])
        self.assertIn("域名解析失败", str(upload_err.exception))
        self.assertNotIn("安全策略", str(upload_err.exception))
        self.assertNotIn(UPLOAD_SECRET, str(upload_err.exception))

        output = self.root / "dns_fail.zip"
        with self.assertRaises(MinerUError) as download_err:
            client.download_result_zip(f"https://mineru.net/result.zip?signature={UPLOAD_SECRET}", output)
        self.assertIn("域名解析失败", str(download_err.exception))
        self.assertNotIn("安全策略", str(download_err.exception))
        self.assertNotIn(UPLOAD_SECRET, str(download_err.exception))
        self.assertFalse(output.exists())
