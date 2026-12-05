"""第三批 A：HttpOnly Access/Refresh Cookie 会话、Double-Submit/Origin CSRF、刷新与登出回归测试。"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.startup_guard import build_sanitized_startup_config_summary, validate_runtime_guardrails
from app.main import build_runtime, create_app
from app.services.auth.service import TokenValidationError
from tests import test_fastapi_jobs_backend as fixtures


class CookieAuthAndCsrfTests(unittest.TestCase):
    """验证浏览器端 HttpOnly Cookie 会话、CSRF 防护、刷新轮换、登出、改密清 Cookie 与 Bearer 兼容。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def _make_runtime(self, **overrides):
        kwargs = {
            "_env_file": None,
            "app_env": "test",
            "data_dir": str(self.root / overrides.pop("subdir", "data")),
            "auth_jwt_secret_key": "PrimaryCookieAuthSecretKeyForBatch3A123456",
            "auth_internal_users_json": fixtures.build_auth_users_json(),
        }
        kwargs.update(overrides)
        return build_runtime(Settings(**kwargs), initialize=True)

    def test_cookie_settings_validation_and_strict_prod_guard(self) -> None:
        # 空字符串 AUTH_COOKIE_SECURE 自动归一化为 None，生产为 True、开发为 False。
        dev_cfg = Settings(_env_file=None, app_env="dev", auth_cookie_secure="")
        self.assertIsNone(dev_cfg.auth_cookie_secure)
        self.assertFalse(dev_cfg.effective_auth_cookie_secure)

        prod_cfg = Settings(_env_file=None, app_env="prod", auth_cookie_secure="")
        self.assertTrue(prod_cfg.effective_auth_cookie_secure)

        # SameSite=none 必须配 Secure=true。
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, app_env="dev", auth_cookie_samesite="none", auth_cookie_secure=False)

        # Cookie 名冲突或非法字符均拒绝。
        with self.assertRaises(ValidationError):
            Settings(
                _env_file=None,
                auth_access_cookie_name="dup",
                auth_refresh_cookie_name="dup",
            )
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, auth_access_cookie_name="bad;name")

        # AUTH_COOKIE_DOMAIN 必须在启动阶段拦截协议头、分号、尾点与非 ASCII 字符。
        self.assertEqual(Settings(_env_file=None, auth_cookie_domain="").auth_cookie_domain, "")
        self.assertEqual(Settings(_env_file=None, auth_cookie_domain=" .Example.Test ").auth_cookie_domain, ".example.test")
        for invalid_domain in (
            "https://example.test",
            "example.test; Path=/",
            "测试.example.test",
            "example.test.",
            "..",
            "example.test:8443",
        ):
            with self.assertRaises(ValidationError, msg=f"应拒绝非法域名: {invalid_domain}"):
                Settings(_env_file=None, auth_cookie_domain=invalid_domain)

        # 严格生产护栏阻止生产环境显式关闭 AUTH_COOKIE_SECURE。
        strict_bad = Settings(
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
            pdf_sandbox_token="SandboxSecretToken123456",
            auth_cookie_enabled=True,
            auth_cookie_secure=False,
        )
        with self.assertRaisesRegex(RuntimeError, "AUTH_COOKIE_SECURE"):
            validate_runtime_guardrails(strict_bad)

        summary = build_sanitized_startup_config_summary(prod_cfg)
        self.assertTrue(summary["auth_cookie_enabled"])
        self.assertTrue(summary["auth_cookie_secure"])
        self.assertEqual(summary["auth_cookie_samesite"], "lax")
        self.assertEqual(summary["auth_cookie_access_token_expire_minutes"], 30)

    def test_token_type_isolation_between_access_and_refresh_jwt(self) -> None:
        runtime = self._make_runtime()
        user = runtime.auth_service.authenticate("admin", "admin-pass")
        access = runtime.auth_service.issue_access_token(user, expire_minutes=30)
        refresh = runtime.auth_service.issue_refresh_token(user)

        # Access 令牌不能用作 Refresh，Refresh 令牌不能用作 Access。
        self.assertEqual(runtime.auth_service.authenticate_bearer_token(access.access_token).id, user.id)
        self.assertEqual(runtime.auth_service.authenticate_refresh_token(refresh.access_token).id, user.id)
        with self.assertRaises(TokenValidationError):
            runtime.auth_service.authenticate_bearer_token(refresh.access_token)
        with self.assertRaises(TokenValidationError):
            runtime.auth_service.authenticate_refresh_token(access.access_token)

    def test_cookie_login_csrf_refresh_logout_and_change_password_lifecycle(self) -> None:
        runtime = self._make_runtime()
        with TestClient(create_app(runtime)) as client:
            # 1. 登录同时返回兼容 AuthTokenResponse 并下发 3 个安全属性合规 Cookie。
            login_resp = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin-pass"})
            self.assertEqual(login_resp.status_code, 200, login_resp.text)
            self.assertTrue(login_resp.json()["access_token"])
            set_cookie_headers = login_resp.headers.get_list("set-cookie")
            joined_cookies = "\n".join(set_cookie_headers)
            self.assertIn("md2word_access_token=", joined_cookies)
            self.assertIn("Path=/api", joined_cookies)
            self.assertIn("md2word_refresh_token=", joined_cookies)
            self.assertIn("Path=/api/v1/auth", joined_cookies)
            self.assertIn("md2word_csrf_token=", joined_cookies)
            self.assertIn("HttpOnly", joined_cookies)
            self.assertIn("SameSite=lax", joined_cookies)

            csrf_token = client.cookies.get("md2word_csrf_token")
            self.assertIsNotNone(csrf_token)
            assert csrf_token is not None

            # 2. 仅凭 HttpOnly Access Cookie 即可调用 GET /auth/me（无需 Authorization 头）。
            me_resp = client.get("/api/v1/auth/me")
            self.assertEqual(me_resp.status_code, 200, me_resp.text)
            self.assertEqual(me_resp.json()["username"], "admin")

            # 3. Cookie 态写请求必须校验 CSRF：缺头、伪造、非 ASCII、跨站 Origin 或 null Origin 均返回 403 csrf_failed。
            no_csrf = client.post(
                "/api/v1/files/upload-url",
                json={"filename": "a.pdf", "mime_type": "application/pdf", "size_bytes": 128},
            )
            self.assertEqual(no_csrf.status_code, 403, no_csrf.text)
            self.assertEqual(no_csrf.json()["error_code"], "csrf_failed")

            bad_csrf = client.post(
                "/api/v1/files/upload-url",
                headers={"X-CSRF-Token": "wrong-csrf-token-123456"},
                json={"filename": "a.pdf", "mime_type": "application/pdf", "size_bytes": 128},
            )
            self.assertEqual(bad_csrf.status_code, 403, bad_csrf.text)
            self.assertEqual(bad_csrf.json()["error_code"], "csrf_failed")

            non_ascii_csrf = client.post(
                "/api/v1/files/upload-url",
                headers={b"x-csrf-token": b"csrf-token-caf\xe9-123456"},
                json={"filename": "a.pdf", "mime_type": "application/pdf", "size_bytes": 128},
            )
            self.assertEqual(non_ascii_csrf.status_code, 403, non_ascii_csrf.text)
            self.assertEqual(non_ascii_csrf.json()["error_code"], "csrf_failed")

            evil_origin = client.post(
                "/api/v1/files/upload-url",
                headers={"X-CSRF-Token": csrf_token, "Origin": "https://evil.example"},
                json={"filename": "a.pdf", "mime_type": "application/pdf", "size_bytes": 128},
            )
            self.assertEqual(evil_origin.status_code, 403, evil_origin.text)
            self.assertEqual(evil_origin.json()["error_code"], "csrf_failed")

            null_origin = client.post(
                "/api/v1/files/upload-url",
                headers={"X-CSRF-Token": csrf_token, "Origin": "null"},
                json={"filename": "a.pdf", "mime_type": "application/pdf", "size_bytes": 128},
            )
            self.assertEqual(null_origin.status_code, 403, null_origin.text)

            # 携带合法 X-CSRF-Token + 同源 Origin 的 Cookie 写请求成功。
            ok_write = client.post(
                "/api/v1/files/upload-url",
                headers={"X-CSRF-Token": csrf_token, "Origin": "http://testserver"},
                json={"filename": "a.pdf", "mime_type": "application/pdf", "size_bytes": 128},
            )
            self.assertEqual(ok_write.status_code, 201, ok_write.text)

            # 4. 刷新端点校验 CSRF 并轮换新 Cookie，响应体不包含明文 access_token。
            refresh_no_csrf = client.post("/api/v1/auth/refresh")
            self.assertEqual(refresh_no_csrf.status_code, 403, refresh_no_csrf.text)
            self.assertEqual(refresh_no_csrf.json()["error_code"], "csrf_failed")

            refresh_ok = client.post("/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf_token})
            self.assertEqual(refresh_ok.status_code, 200, refresh_ok.text)
            refresh_body = refresh_ok.json()
            self.assertEqual(refresh_body["username"], "admin")
            self.assertNotIn("access_token", refresh_body)
            new_csrf = client.cookies.get("md2word_csrf_token")
            self.assertIsNotNone(new_csrf)
            assert new_csrf is not None
            self.assertNotEqual(new_csrf, csrf_token)

            # 5. 无效 Authorization 头绝不静默降级到有效 Cookie。
            bad_bearer = client.get("/api/v1/auth/me", headers={"Authorization": "Bearer bad.jwt.token"})
            self.assertEqual(bad_bearer.status_code, 401, bad_bearer.text)

            # 6. 登出需校验 CSRF（Cookie 态），清理全部 3 个 Cookie 并记录 auth.logout 审计。
            logout_no_csrf = client.post("/api/v1/auth/logout")
            self.assertEqual(logout_no_csrf.status_code, 403, logout_no_csrf.text)

            logout_ok = client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": new_csrf})
            self.assertEqual(logout_ok.status_code, 200, logout_ok.text)
            self.assertEqual(logout_ok.json(), {"status": "ok"})
            self.assertEqual(client.get("/api/v1/auth/me").status_code, 401)
            audit_actions = [evt.action for evt in runtime.audit_event_repository.list_audit_events()]
            self.assertIn("auth.logout", audit_actions)

            # 7. 重新登录后改密：递增 token_version 且清 Cookie，旧 Refresh Cookie 立即失效并触发 401 清 Cookie。
            login_again = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin-pass"})
            self.assertEqual(login_again.status_code, 200)
            old_refresh = client.cookies.get("md2word_refresh_token")
            csrf_before_pw = client.cookies.get("md2word_csrf_token")
            assert old_refresh is not None and csrf_before_pw is not None

            change_pw = client.post(
                "/api/v1/auth/change-password",
                headers={"X-CSRF-Token": csrf_before_pw},
                json={"current_password": "admin-pass", "new_password": "new-admin-pass-123"},
            )
            self.assertEqual(change_pw.status_code, 200, change_pw.text)
            self.assertEqual(client.get("/api/v1/auth/me").status_code, 401)

            # 尝试重放改密前的 Refresh Cookie：必须返回 401 且响应携带 3 条清 Cookie 头。
            client.cookies.set("md2word_refresh_token", old_refresh, path="/api/v1/auth")
            client.cookies.set("md2word_csrf_token", csrf_before_pw, path="/")
            replay_refresh = client.post("/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf_before_pw})
            self.assertEqual(replay_refresh.status_code, 401, replay_refresh.text)
            clear_headers = replay_refresh.headers.get_list("set-cookie")
            self.assertGreaterEqual(len(clear_headers), 3)

    def test_bearer_scripts_bypass_csrf_and_cookie_disable_switch_and_dual_key_refresh(self) -> None:
        # 1. 关闭 AUTH_COOKIE_ENABLED 时不发 Cookie，但 Bearer 写请求无需 CSRF 仍正常通过。
        disabled_runtime = self._make_runtime(subdir="disabled", auth_cookie_enabled=False)
        with TestClient(create_app(disabled_runtime)) as client:
            login_resp = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin-pass"})
            self.assertEqual(login_resp.status_code, 200)
            self.assertEqual(login_resp.headers.get_list("set-cookie"), [])
            bearer = login_resp.json()["access_token"]

            ok_upload_auth = client.post(
                "/api/v1/files/upload-url",
                headers={"Authorization": f"Bearer {bearer}"},
                json={"filename": "cli.pdf", "mime_type": "application/pdf", "size_bytes": 64},
            )
            self.assertEqual(ok_upload_auth.status_code, 201, ok_upload_auth.text)
            self.assertEqual(client.post("/api/v1/auth/refresh").status_code, 404)

        # 2. 双密钥平滑轮换：旧主密钥签发的 Refresh Cookie 在配置 AUTH_JWT_PREVIOUS_SECRET_KEY 时可无缝刷新。
        old_secret = "OldCookieRotationSecretKeyForBatch3A12345"
        new_secret = "NewCookieRotationSecretKeyForBatch3A67890"
        old_runtime = self._make_runtime(subdir="rot_old", auth_jwt_secret_key=old_secret)
        old_user = old_runtime.auth_service.authenticate("admin", "admin-pass")
        old_refresh = old_runtime.auth_service.issue_refresh_token(old_user).access_token

        rotated_runtime = self._make_runtime(
            subdir="rot_new",
            auth_jwt_secret_key=new_secret,
            auth_jwt_previous_secret_key=old_secret,
        )
        with TestClient(create_app(rotated_runtime)) as client:
            csrf = "rotated-csrf-token-value-123456"
            client.cookies.set("md2word_refresh_token", old_refresh, path="/api/v1/auth")
            client.cookies.set("md2word_csrf_token", csrf, path="/")
            refreshed = client.post("/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf})
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertEqual(refreshed.json()["username"], "admin")

    def test_expired_or_missing_access_cookie_on_admin_routes_returns_401_not_403_or_503(self) -> None:
        for subdir, admin_token, expected_cli_status in (
            ("admin_with_token", "AdminSharedSecretTokenForBatch3A", 403),
            ("admin_without_token", "", 503),
        ):
            runtime = self._make_runtime(subdir=subdir, admin_token=admin_token)
            with TestClient(create_app(runtime)) as client:
                login_resp = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin-pass"})
                self.assertEqual(login_resp.status_code, 200)
                access_set_cookie = next(
                    item for item in login_resp.headers.get_list("set-cookie") if item.startswith("md2word_access_token=")
                )
                # Access Cookie 传输层 Max-Age 对齐 7 天刷新窗，确保 30 分钟后仍携带过期 JWT 触发统一 401 token_expired。
                self.assertIn(f"Max-Age={runtime.settings.auth_refresh_token_expire_minutes * 60}", access_set_cookie)
                csrf_token = client.cookies.get("md2word_csrf_token")
                assert csrf_token is not None

                # 1. Access JWT 超过 30 分钟过期：管理/治理路由必须返回 401 token_expired（绝不回落 403/503）。
                admin_user = runtime.auth_service.authenticate("admin", "admin-pass")
                expired_access = runtime.auth_service.issue_access_token(
                    admin_user,
                    expire_minutes=-5,
                ).access_token
                client.cookies.set("md2word_access_token", expired_access, path="/api")
                for path in ("/api/v1/term-rule-sets", "/api/v1/templates/default/versions"):
                    resp = client.get(path)
                    self.assertEqual(resp.status_code, 401, f"{subdir} {path}: {resp.text}")
                    self.assertEqual(resp.json()["error_code"], "token_expired")

                # 2. 即使浏览器仅残留 CSRF Cookie 而丢失 Access Cookie，也应返回 401（写请求仍先检 CSRF）。
                client.cookies.delete("md2word_access_token", path="/api")
                missing_access_get = client.get("/api/v1/term-rule-sets")
                self.assertEqual(missing_access_get.status_code, 401, missing_access_get.text)
                self.assertEqual(missing_access_get.json()["error_code"], "unauthorized")

                missing_access_post_no_csrf = client.post("/api/v1/term-rules/sync-files")
                self.assertEqual(missing_access_post_no_csrf.status_code, 403, missing_access_post_no_csrf.text)
                self.assertEqual(missing_access_post_no_csrf.json()["error_code"], "csrf_failed")

                missing_access_post_with_csrf = client.post(
                    "/api/v1/term-rules/sync-files",
                    headers={"X-CSRF-Token": csrf_token},
                )
                self.assertEqual(missing_access_post_with_csrf.status_code, 401, missing_access_post_with_csrf.text)
                self.assertEqual(missing_access_post_with_csrf.json()["error_code"], "unauthorized")

            # 3. 纯 CLI 无任何 Cookie 且无 X-Admin-Token 时保留历史 403/503 语义；带有效 X-Admin-Token 正常通过。
            with TestClient(create_app(runtime)) as cli_client:
                anon = cli_client.get("/api/v1/templates/default/versions")
                self.assertEqual(anon.status_code, expected_cli_status, anon.text)
                if admin_token:
                    ok_cli = cli_client.get(
                        "/api/v1/templates/default/versions",
                        headers={"X-Admin-Token": admin_token},
                    )
                    self.assertEqual(ok_cli.status_code, 200, ok_cli.text)

    def test_trusted_proxy_x_forwarded_proto_allows_same_origin_https_and_rejects_untrusted_spoof(self) -> None:
        runtime = self._make_runtime(
            subdir="proxy_https",
            app_cors_origins="",
            auth_login_trusted_proxies="198.51.100.0/24",
            auth_cookie_secure=False,
        )
        app = create_app(runtime)

        # 受信任反代转发 X-Forwarded-Proto=https 时，同源 https Origin 写请求与刷新正常放行。
        with TestClient(app, base_url="http://md2word.example.test", client=("198.51.100.10", 50000)) as trusted_client:
            login_resp = trusted_client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin-pass"})
            self.assertEqual(login_resp.status_code, 200)
            csrf = trusted_client.cookies.get("md2word_csrf_token")
            assert csrf is not None

            refresh_https = trusted_client.post(
                "/api/v1/auth/refresh",
                headers={
                    "X-CSRF-Token": csrf,
                    "X-Forwarded-Proto": "https",
                    "Origin": "https://md2word.example.test",
                },
            )
            self.assertEqual(refresh_https.status_code, 200, refresh_https.text)

        # 非受信任直连客户端伪造 X-Forwarded-Proto=https 时，必须拒绝 https Origin。
        with TestClient(app, base_url="http://md2word.example.test", client=("203.0.113.9", 50000)) as untrusted_client:
            login_resp = untrusted_client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin-pass"})
            self.assertEqual(login_resp.status_code, 200)
            csrf = untrusted_client.cookies.get("md2word_csrf_token")
            assert csrf is not None

            spoofed_refresh = untrusted_client.post(
                "/api/v1/auth/refresh",
                headers={
                    "X-CSRF-Token": csrf,
                    "X-Forwarded-Proto": "https",
                    "Origin": "https://md2word.example.test",
                },
            )
            self.assertEqual(spoofed_refresh.status_code, 403, spoofed_refresh.text)
            self.assertEqual(spoofed_refresh.json()["error_code"], "csrf_failed")


if __name__ == "__main__":
    unittest.main()
