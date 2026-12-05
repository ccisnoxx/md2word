"""第四批 A：边缘鉴权、健康脱敏、CORS/安全头、请求体上限、错误防泄露与生产文档开关回归测试。"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.errors import not_found_http_exception
from app.core.config import Settings
from app.core.startup_guard import build_sanitized_startup_config_summary, validate_runtime_guardrails
from app.main import build_runtime, create_app
from tests import test_fastapi_jobs_backend as fixtures


class EdgeAuthAndHttpSecurityBatch4ATests(unittest.TestCase):
    """覆盖 Batch 4A 全部后端边缘安全、鉴权与 HTTP 护栏契约。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def _build_settings(self, **overrides) -> Settings:
        kwargs = {
            "_env_file": None,
            "app_env": "test",
            "data_dir": str(self.root / "data"),
            "jobs_artifact_storage_backend": "local_object",
            "auth_jwt_secret_key": "synthetic-batch4a-jwt-secret-key-0001",
            "auth_internal_users_json": fixtures.build_auth_users_json(),
            "admin_token": "synthetic-batch4a-admin-token-0001",
            "app_cors_origins": "https://portal.example.com",
        }
        kwargs.update(overrides)
        return Settings(**kwargs)

    def test_seven_readonly_business_routes_and_health_metrics_require_auth(self) -> None:
        runtime = build_runtime(self._build_settings(), initialize=True)
        app = create_app(runtime)
        with TestClient(app) as auth_client:
            operator_headers = fixtures.build_auth_header(auth_client, username="operator", password="operator-pass")
            admin_headers = fixtures.build_auth_header(auth_client, username="admin", password="admin-pass")
        token_headers = {"X-Admin-Token": "synthetic-batch4a-admin-token-0001"}

        with TestClient(app) as client:
            protected_read_paths = [
                ("/api/v1/templates", True),
                ("/api/v1/templates/default", True),
                ("/api/v1/templates/default/download", True),
                ("/api/v1/translation-term-sets", False),
                ("/api/v1/translation-term-sets/default", False),
                ("/api/v1/translation-term-sets/default/draft", False),
                ("/api/v1/term-rule-categories", True),
            ]
            for path, expect_200 in protected_read_paths:
                with self.subTest(path=path):
                    client.cookies.clear()
                    anon = client.get(path)
                    self.assertIn(anon.status_code, (401, 403), f"{path} 匿名请求必须被拒: {anon.status_code}")

                    # 模拟浏览器态仅残留 CSRF Cookie 时返回 401 以触发静默刷新。
                    browser_hint = client.get(path, cookies={"md2word_csrf_token": "csrf_hint_1234567890"})
                    self.assertEqual(browser_hint.status_code, 401, f"{path}: {browser_hint.text}")
                    client.cookies.clear()

                    ok_user = client.get(path, headers=operator_headers)
                    ok_token = client.get(path, headers=token_headers)
                    if expect_200:
                        self.assertEqual(ok_user.status_code, 200, f"{path}: {ok_user.text}")
                        self.assertEqual(ok_token.status_code, 200, f"{path}: {ok_token.text}")
                    else:
                        # file 后端未启用 MySQL 术语集版本服务时通过鉴权后应落入业务 503，而非 401/403。
                        self.assertEqual(ok_user.status_code, 503, f"{path}: {ok_user.text}")
                        self.assertEqual(ok_token.status_code, 503, f"{path}: {ok_token.text}")

            # 模板下载响应必须具备防嗅探、禁缓存与不泄 Referrer 响应头。
            dl = client.get("/api/v1/templates/default/download", headers=operator_headers)
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(dl.headers.get("cache-control"), "private, no-store")
            self.assertEqual(dl.headers.get("referrer-policy"), "no-referrer")

            # /api/v1/health/metrics 仅允许管理员 JWT 或 X-Admin-Token。
            client.cookies.clear()
            self.assertEqual(client.get("/api/v1/health/metrics").status_code, 401)
            op_metrics = client.get("/api/v1/health/metrics", headers=operator_headers)
            self.assertEqual(op_metrics.status_code, 403)
            self.assertEqual(op_metrics.json()["error_code"], "role_forbidden")
            self.assertEqual(client.get("/api/v1/health/metrics", headers=admin_headers).status_code, 200)
            self.assertEqual(client.get("/api/v1/health/metrics", headers=token_headers).status_code, 200)

    def test_health_ready_sanitizes_jobs_dir_without_exposing_host_absolute_path(self) -> None:
        # 绝对 data_dir 时不得泄露宿主机绝对路径。
        abs_runtime = build_runtime(self._build_settings(), initialize=True)
        with TestClient(create_app(abs_runtime)) as client:
            ready = client.get("/api/v1/health/ready")
            self.assertEqual(ready.status_code, 200)
            self.assertEqual(ready.json()["jobs_dir"], "<configured>")
            self.assertNotIn(str(self.root), ready.text)

        # 相对 data_dir 返回规范相对路径。
        rel_settings = self._build_settings(data_dir="var/batch4a_rel_check")
        rel_runtime = build_runtime(rel_settings, initialize=False)
        self.assertEqual(rel_runtime.health_service._sanitized_jobs_dir_label(), "var/batch4a_rel_check/jobs")

    def test_cors_validation_strict_guardrails_and_prod_api_docs_switch(self) -> None:
        # 任意环境下 APP_CORS_ORIGINS 禁止通配符 *、尾斜杠、空白、非法端口与非法 scheme。
        for bad_origins in (
            "*",
            "https://portal.example.com,*",
            "https://*.example.com",
            "https://portal.example.com/",
            "https://:443",
            "https://portal.example.com:abc",
            "ftp://portal.example.com",
        ):
            with self.subTest(bad_origins=bad_origins), self.assertRaises(ValidationError):
                self._build_settings(app_cors_origins=bad_origins)

        # 大写 scheme/host 会自动归一化为小写以匹配浏览器 Origin。
        normalized_settings = self._build_settings(app_cors_origins="HTTPS://Portal.Example.COM:8443")
        self.assertEqual(normalized_settings.cors_origins, ["https://portal.example.com:8443"])

        # 严格生产模式下禁止 http://、回环网段、未指定地址与 *.localhost 源。
        strict_base = dict(
            app_env="prod",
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
            auth_login_trusted_proxies="127.0.0.1/32",
            document_jobs_celery_broker_url="redis://:RedisProdSecret1234@redis:6379/0",
            pdf_sandbox_backend="remote",
            pdf_sandbox_url="http://pdf-sandbox:8090",
            pdf_sandbox_token="SandboxSecretToken123456",
        )
        for bad_prod_cors in (
            "http://portal.example.com",
            "https://localhost:3000",
            "https://app.localhost",
            "https://127.0.0.1",
            "https://127.0.0.2",
            "https://[::1]",
            "https://[::]",
        ):
            with self.subTest(bad_prod_cors=bad_prod_cors):
                settings = self._build_settings(app_cors_origins=bad_prod_cors, **strict_base)
                with self.assertRaisesRegex(RuntimeError, "APP_CORS_ORIGINS"):
                    validate_runtime_guardrails(settings)

        valid_strict = self._build_settings(app_cors_origins="https://portal.example.com", **strict_base)
        validate_runtime_guardrails(valid_strict)
        summary = build_sanitized_startup_config_summary(valid_strict)
        self.assertFalse(summary["api_docs_enabled"])
        self.assertEqual(summary["app_max_request_body_bytes"], 2 * 1024 * 1024)

        # production_like 默认关闭 /docs、/redoc、/openapi.json；显式开启时恢复（轻量 file 夹具显式关闭严格拓扑护栏）。
        prod_settings = self._build_settings(
            app_env="prod",
            jobs_access_mode="token",
            jobs_access_token="J" * 32,
            production_strict_config_guard=False,
        )
        prod_runtime = build_runtime(prod_settings, initialize=False)
        with TestClient(create_app(prod_runtime)) as prod_client:
            for doc_path in ("/docs", "/redoc", "/openapi.json"):
                self.assertEqual(prod_client.get(doc_path).status_code, 404, doc_path)

        prod_docs_on = self._build_settings(
            app_env="prod",
            jobs_access_mode="token",
            jobs_access_token="J" * 32,
            production_strict_config_guard=False,
            app_enable_api_docs=True,
        )
        with TestClient(create_app(build_runtime(prod_docs_on, initialize=False))) as docs_client:
            self.assertEqual(docs_client.get("/openapi.json").status_code, 200)

        # 本地 test 默认仍开启文档端点。
        dev_runtime = build_runtime(self._build_settings(), initialize=False)
        with TestClient(create_app(dev_runtime)) as dev_client:
            self.assertEqual(dev_client.get("/openapi.json").status_code, 200)

    def test_security_headers_trace_id_validation_422_redaction_and_global_500_handler(self) -> None:
        runtime = build_runtime(self._build_settings(), initialize=True)
        app = create_app(runtime)

        from pydantic import BaseModel, field_validator

        class _ValueErrorPayload(BaseModel):
            secret_token: str

            @field_validator("secret_token")
            @classmethod
            def _reject(cls, value: str) -> str:
                raise ValueError("secret_token 格式不符合要求")

        @app.post("/api/v1/_synthetic_ctx_validation")
        def _ctx_validation(payload: _ValueErrorPayload):
            return {"ok": True, "len": len(payload.secret_token)}

        @app.get("/api/v1/_synthetic_unhandled_boom")
        def _boom():
            raise RuntimeError("secret-internal-detail-/private/var/secret.key")

        with TestClient(app, raise_server_exceptions=False) as client:
            # 1. 合法 X-Trace-Id 透传 + 默认安全头齐全。
            ok = client.get("/api/v1/health/live", headers={"X-Trace-Id": "trace_valid-01.ok"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.headers.get("x-trace-id"), "trace_valid-01.ok")
            self.assertEqual(ok.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(ok.headers.get("x-frame-options"), "DENY")
            self.assertEqual(ok.headers.get("referrer-policy"), "strict-origin-when-cross-origin")
            self.assertIn("frame-ancestors 'none'", ok.headers.get("content-security-policy", ""))

            # 2. 非法 X-Trace-Id（空白/超长/非法符号）会被自动替换为 32 位安全 hex。
            for bad_trace in ("bad trace with space", "a" * 65, "bad;inject=1"):
                res = client.get("/api/v1/health/live", headers={"X-Trace-Id": bad_trace})
                actual = res.headers.get("x-trace-id", "")
                self.assertRegex(actual, r"^[0-9a-f]{32}$")
                self.assertNotEqual(actual, bad_trace)

            # 3. 422 全局剔除 input，避免登录密码与 AI Provider 密钥回显。
            bad_login = client.post(
                "/api/v1/auth/login",
                json={"username": "", "password": "SuperSecretPassword-999"},
            )
            self.assertEqual(bad_login.status_code, 422)
            self.assertNotIn("SuperSecretPassword-999", bad_login.text)
            for item in bad_login.json()["detail"]:
                self.assertNotIn("input", item)

            # 3b. 带 Pydantic ValueError ctx.error 的 422 正常 JSON 序列化（不炸 500）且不回显 input。
            ctx_422 = client.post(
                "/api/v1/_synthetic_ctx_validation",
                json={"secret_token": "SensitiveCtxToken-777"},
            )
            self.assertEqual(ctx_422.status_code, 422)
            self.assertNotIn("SensitiveCtxToken-777", ctx_422.text)
            for item in ctx_422.json()["detail"]:
                self.assertNotIn("input", item)

            # 4. 未捕获异常收敛为统一脱敏 500 JSON，带 X-Trace-Id、安全头与合法跨域 CORS 头，不泄露内部消息。
            boom = client.get(
                "/api/v1/_synthetic_unhandled_boom",
                headers={"X-Trace-Id": "trace_boom_500", "Origin": "https://portal.example.com"},
            )
            self.assertEqual(boom.status_code, 500)
            self.assertEqual(boom.headers.get("x-trace-id"), "trace_boom_500")
            self.assertEqual(boom.headers.get("access-control-allow-origin"), "https://portal.example.com")
            self.assertEqual(boom.headers.get("access-control-allow-credentials"), "true")
            self.assertEqual(boom.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(boom.headers.get("x-frame-options"), "DENY")
            boom_payload = boom.json()
            self.assertEqual(boom_payload["error_code"], "internal_error")
            self.assertEqual(boom_payload["trace_id"], "trace_boom_500")
            self.assertNotIn("secret-internal-detail", boom.text)

        # 5. not_found_http_exception 过滤两段及以上操作系统绝对路径，保留业务中文提示。
        os_err = not_found_http_exception(FileNotFoundError("[Errno 2] No such file: '/app/var/secret/a.docx'"))
        self.assertEqual(os_err.detail, "请求的资源不存在。")
        short_path_err = not_found_http_exception(FileNotFoundError("模板配置文件不存在: /app/bad.yaml"))
        self.assertEqual(short_path_err.detail, "请求的资源不存在。")
        domain_err = not_found_http_exception(FileNotFoundError("模板不存在: custom_tpl"))
        self.assertEqual(domain_err.detail, "模板不存在: custom_tpl")

    def test_asgi_request_body_limit_and_callback_invalid_json(self) -> None:
        settings = self._build_settings(
            app_max_request_body_bytes=65_536,
            mineru_callback_max_body_bytes=16_384,
        )
        runtime = build_runtime(settings, initialize=True)
        app = create_app(runtime)

        with TestClient(app, raise_server_exceptions=False) as client:
            # 1. Content-Length 超出默认 64 KiB 上限直接 413（带 X-Trace-Id 与安全头）。
            oversized = client.post(
                "/api/v1/auth/login",
                content=b"{" + b"a" * 70_000 + b"}",
                headers={"Content-Type": "application/json", "X-Trace-Id": "trace_413_cl"},
            )
            self.assertEqual(oversized.status_code, 413)
            self.assertEqual(oversized.json()["error_code"], "file_too_large")
            self.assertEqual(oversized.headers.get("x-trace-id"), "trace_413_cl")
            self.assertEqual(oversized.headers.get("x-content-type-options"), "nosniff")

            # 1b. 未携带 X-Trace-Id 命中 413 时，响应头与 JSON body 的 trace_id 必须完全一致。
            oversized_no_trace = client.post(
                "/api/v1/auth/login",
                content=b"{" + b"b" * 70_000 + b"}",
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(oversized_no_trace.status_code, 413)
            self.assertEqual(
                oversized_no_trace.headers.get("x-trace-id"),
                oversized_no_trace.json()["trace_id"],
            )

            # 2. Chunked 流式传输（无 Content-Length）在回调与 Pydantic JSON 路由上均被拦截为统一 413（不被吞成 400）。
            def _chunked_stream():
                for _ in range(10):
                    yield b"x" * 2_048

            chunked_res = client.post(
                "/api/v1/mineru-callbacks/result",
                content=_chunked_stream(),
                headers={"Content-Type": "application/json", "X-Trace-Id": "trace_413_chunked"},
            )
            self.assertEqual(chunked_res.status_code, 413)
            self.assertEqual(chunked_res.json()["error_code"], "file_too_large")
            self.assertEqual(chunked_res.headers.get("x-trace-id"), "trace_413_chunked")

            def _chunked_pydantic_stream():
                yield b'{"username":"u","password":"'
                for _ in range(35):
                    yield b"p" * 2_048
                yield b'"}'

            chunked_login = client.post(
                "/api/v1/auth/login",
                content=_chunked_pydantic_stream(),
                headers={"Content-Type": "application/json", "X-Trace-Id": "trace_413_login_chunked"},
            )
            self.assertEqual(chunked_login.status_code, 413)
            self.assertEqual(chunked_login.json()["error_code"], "file_too_large")
            self.assertEqual(chunked_login.headers.get("x-trace-id"), "trace_413_login_chunked")

            # 3. 畸形回调 JSON 返回 400 invalid_request 而非 500。
            bad_json = client.post(
                "/api/v1/mineru-callbacks/result",
                content=b"{not-valid-json",
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(bad_json.status_code, 400)
            self.assertEqual(bad_json.json()["error_code"], "invalid_request")

    def test_nginx_site_config_removes_cors_open_and_enforces_security_headers(self) -> None:
        nginx_conf = (Path(__file__).resolve().parents[1] / "deploy" / "nginx" / "md2word-api.962850.xyz.conf").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("cors-open.conf", nginx_conf)
        self.assertIn('X-Content-Type-Options "nosniff"', nginx_conf)
        self.assertIn('X-Frame-Options "DENY"', nginx_conf)
        self.assertIn("Content-Security-Policy", nginx_conf)
        self.assertIn("frame-ancestors 'none'", nginx_conf)
        self.assertIn("client_max_body_size 2m;", nginx_conf)
        self.assertIn("client_max_body_size 4m;", nginx_conf)
        self.assertIn("client_max_body_size 64m;", nginx_conf)
        self.assertIn("add_header_inherit off;", nginx_conf)


if __name__ == "__main__":
    unittest.main()
