from __future__ import annotations

import ipaddress
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.dependencies import (
    require_admin_actor,
    require_current_user_or_admin_token_user,
    require_jobs_actor,
)
from app.core.config import Settings
from app.core.errors import ApiError
from app.main import build_runtime, create_app
from app.services.auth.rate_limit import (
    LoginRateLimiter,
    parse_trusted_proxy_networks,
    resolve_login_client_ip,
    sanitize_log_identifier,
)
from app.services.auth.service import InvalidCredentialsError, verify_password as real_verify_password
from tests import test_fastapi_jobs_backend as fixtures


class AuthAndTokenHardeningTests(unittest.TestCase):
    """验证共享 Token 常量时间比对、X-Actor-Id 降级、等成本哈希与登录限流。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def _build_runtime(self, **overrides):
        settings = Settings(
            _env_file=None,
            app_env="test",
            data_dir=str(self.root / overrides.pop("subdir", "runtime")),
            jobs_access_mode=overrides.pop("jobs_access_mode", "token"),
            jobs_access_token=overrides.pop("jobs_access_token", "synthetic-jobs-token"),
            admin_token=overrides.pop("admin_token", "synthetic-admin-token"),
            auth_jwt_secret_key="synthetic-jwt-signing-secret-for-tests",
            auth_internal_users_json=fixtures.build_auth_users_json(),
            **overrides,
        )
        return build_runtime(settings, initialize=True)

    def test_shared_tokens_use_constant_time_compare_and_demote_x_actor_id(self) -> None:
        runtime = self._build_runtime()
        with patch("app.api.dependencies.secrets.compare_digest", wraps=__import__("secrets").compare_digest) as spy:
            jobs_actor = require_jobs_actor(
                runtime,
                authorization=None,
                x_jobs_token="synthetic-jobs-token",
                x_admin_token=None,
                x_actor_id="spoofed-bot\r\n\t" + "x" * 100,
            )
            admin_actor = require_admin_actor(
                runtime,
                authorization=None,
                x_admin_token="synthetic-admin-token",
                x_actor_id="spoofed-admin",
            )
            synthetic_user = require_current_user_or_admin_token_user(
                runtime,
                authorization=None,
                x_admin_token="synthetic-admin-token",
                x_actor_id="spoofed-superadmin",
            )

        self.assertGreaterEqual(spy.call_count, 3)
        self.assertEqual(jobs_actor.actor_id, "jobs-client")
        self.assertEqual(jobs_actor.source, "jobs_token")
        self.assertIsNotNone(jobs_actor.claimed_actor_id)
        self.assertNotIn("\r", jobs_actor.claimed_actor_id)
        self.assertNotIn("\n", jobs_actor.claimed_actor_id)
        self.assertLessEqual(len(jobs_actor.claimed_actor_id), 64)

        self.assertEqual(admin_actor.actor_id, "admin")
        self.assertEqual(admin_actor.source, "admin_token")
        self.assertEqual(admin_actor.claimed_actor_id, "spoofed-admin")

        self.assertEqual(synthetic_user.id, "admin")
        self.assertEqual(synthetic_user.username, "admin")

        # 审计服务应记录权威 actor_id="admin"，并将自报标识仅写入 details["claimed_actor_id"]。
        event_with_claim = runtime.audit_service.record(
            actor=admin_actor,
            action="test.admin_action",
            target_type="test",
            target_id="1",
            trace_id="trace-1",
            details={"scope": "unit"},
        )
        self.assertEqual(event_with_claim.actor_id, "admin")
        self.assertEqual(event_with_claim.details, {"scope": "unit", "claimed_actor_id": "spoofed-admin"})

        # 未携带 X-Actor-Id 时不注入多余键。
        plain_admin = require_admin_actor(
            runtime, authorization=None, x_admin_token="synthetic-admin-token", x_actor_id=None
        )
        event_without_claim = runtime.audit_service.record(
            actor=plain_admin,
            action="test.admin_action_plain",
            target_type="test",
            target_id="2",
            trace_id="trace-2",
        )
        self.assertEqual(event_without_claim.actor_id, "admin")
        self.assertIsNone(event_without_claim.details)

    def test_authenticate_runs_equal_cost_pbkdf2_for_missing_and_disabled_users(self) -> None:
        runtime = self._build_runtime(subdir="timing")
        disabled = runtime.internal_user_repository.get_internal_user_by_username("operator")
        assert disabled is not None
        disabled.status = "disabled"
        runtime.internal_user_repository.save_internal_user(disabled)

        with patch("app.services.auth.service.verify_password", wraps=real_verify_password) as spy:
            with self.assertRaises(InvalidCredentialsError):
                runtime.auth_service.authenticate("nonexistent-user", "wrong-pass")
            self.assertEqual(spy.call_count, 1)

            with self.assertRaises(InvalidCredentialsError):
                runtime.auth_service.authenticate("operator", "operator-pass")
            self.assertEqual(spy.call_count, 2)

    def test_login_rate_limiter_enforces_account_and_ip_windows_and_clears_on_success(self) -> None:
        now = [1000.0]
        limiter = LoginRateLimiter(
            enabled=True,
            window_seconds=60,
            max_attempts_per_ip=4,
            max_attempts_per_account=2,
            clock=lambda: now[0],
        )

        # 账号维度：2 次失败后被限流，推进窗口后恢复。
        self.assertIsNone(limiter.check_allowed("203.0.113.10", "admin"))
        limiter.record_failure("203.0.113.10", "admin")
        limiter.record_failure("203.0.113.10", "admin")
        wait = limiter.check_allowed("203.0.113.10", "admin")
        self.assertIsNotNone(wait)
        self.assertGreaterEqual(wait, 1)

        # 另一账号仍允许，但在同一 IP 累计到 4 次后触发 IP 维度限流。
        self.assertIsNone(limiter.check_allowed("203.0.113.10", "operator"))
        limiter.record_failure("203.0.113.10", "operator")
        limiter.record_failure("203.0.113.10", "bob")
        self.assertIsNotNone(limiter.check_allowed("203.0.113.10", "charlie"))

        # 成功清零账号维度计数，但不清零 IP 维度计数。
        limiter.clear_account_failures("203.0.113.10", "admin")
        self.assertIsNotNone(limiter.check_allowed("203.0.113.10", "admin"))

        # 时间推进超过窗口后自动解除。
        now[0] += 61.0
        self.assertIsNone(limiter.check_allowed("203.0.113.10", "admin"))

    def test_login_endpoint_returns_429_rate_limited_with_retry_after_and_isolates_runtimes(self) -> None:
        runtime_a = self._build_runtime(
            subdir="rl_a",
            auth_login_rate_limit_window_seconds=120,
            auth_login_rate_limit_max_attempts_per_account=2,
            auth_login_rate_limit_max_attempts_per_ip=10,
        )
        runtime_b = self._build_runtime(
            subdir="rl_b",
            auth_login_rate_limit_window_seconds=120,
            auth_login_rate_limit_max_attempts_per_account=2,
            auth_login_rate_limit_max_attempts_per_ip=10,
        )

        with TestClient(create_app(runtime_a)) as client_a, TestClient(create_app(runtime_b)) as client_b:
            for _ in range(2):
                failed = client_a.post(
                    "/api/v1/auth/login",
                    json={"username": "admin", "password": "wrong-password"},
                )
                self.assertEqual(failed.status_code, 401)

            with patch.object(runtime_a.auth_service, "authenticate", side_effect=AssertionError("限流后不得调用密码校验")):
                blocked = client_a.post(
                    "/api/v1/auth/login",
                    json={"username": "admin", "password": "wrong-password"},
                )
            self.assertEqual(blocked.status_code, 429)
            payload = blocked.json()
            self.assertEqual(payload["error_code"], "rate_limited")
            self.assertEqual(payload["error"]["code"], "rate_limited")
            self.assertGreaterEqual(int(blocked.headers["Retry-After"]), 1)

            # 独立 AppRuntime 实例互不干扰，仍可正常登录。
            ok = client_b.post(
                "/api/v1/auth/login",
                json={"username": "admin", "password": "admin-pass"},
            )
            self.assertEqual(ok.status_code, 200, ok.text)

    def test_non_ascii_shared_token_returns_403_instead_of_500(self) -> None:
        runtime = self._build_runtime(subdir="non_ascii")
        for fn, kwargs in (
            (
                require_admin_actor,
                {"authorization": None, "x_admin_token": "bad\xe9token", "x_actor_id": None},
            ),
            (
                require_jobs_actor,
                {"authorization": None, "x_jobs_token": "bad\xe9token", "x_admin_token": None, "x_actor_id": None},
            ),
        ):
            with self.subTest(fn=fn.__name__):
                with self.assertRaises(ApiError) as raised:
                    fn(runtime, **kwargs)
                self.assertEqual(raised.exception.status_code, 403)
                self.assertEqual(raised.exception.code, "forbidden")

    def test_empty_password_on_missing_or_active_user_fails_as_invalid_credentials_not_500(self) -> None:
        runtime = self._build_runtime(subdir="empty_pass")
        for username in ("ghost-user", "admin"):
            with self.subTest(username=username):
                with self.assertRaises(InvalidCredentialsError):
                    runtime.auth_service.authenticate(username, "")

        # HTTP 登录入口拒绝空串或超长用户名（422），不会撑爆限流器内存。
        with TestClient(create_app(runtime)) as client:
            empty_resp = client.post("/api/v1/auth/login", json={"username": "ghost", "password": ""})
            self.assertEqual(empty_resp.status_code, 422)
            huge_resp = client.post("/api/v1/auth/login", json={"username": "a" * 300, "password": "secret"})
            self.assertEqual(huge_resp.status_code, 422)

    def test_rate_limiter_uses_fixed_size_keys_and_sanitizes_log_identifier(self) -> None:
        limiter = LoginRateLimiter(enabled=True, window_seconds=60, max_attempts_per_ip=5, max_attempts_per_account=2)
        huge_username = "x" * 100_000
        limiter.record_failure("203.0.113.20", huge_username)
        stored_keys = list(limiter._account_failures.keys())
        self.assertEqual(len(stored_keys), 1)
        self.assertLessEqual(len(stored_keys[0]), 97)
        self.assertEqual(sanitize_log_identifier("bad\r\nFAKE LOG\t" + "z" * 100), ("badFAKE LOG" + "z" * 100)[:64])

    def test_trusted_proxy_resolution_prevents_spoofing_and_rejects_wildcard(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, auth_login_trusted_proxies="*")

        gateway_ip = str(ipaddress.IPv4Address((172 << 24) | (18 << 16) | 1))
        docker_cidr = f"{ipaddress.IPv4Address((172 << 24) | (16 << 16))}/12"
        trusted = parse_trusted_proxy_networks(f"127.0.0.1,{docker_cidr}")

        # 客户端在 X-Forwarded-For 左端伪造假 IP，自右向左剥离受信任代理后仍精确取得真实源 IP。
        resolved, warn = resolve_login_client_ip(
            gateway_ip,
            f"198.51.100.99, 93.184.216.55, {gateway_ip}",
            trusted,
        )
        self.assertEqual(resolved, "93.184.216.55")
        self.assertFalse(warn)

        # 直连非可信公网客户端伪造 X-Forwarded-For 时完全忽略头，仅取直连 peer IP。
        spoofed_ip, spoof_warn = resolve_login_client_ip("93.184.216.77", "198.51.100.1", trusted)
        self.assertEqual(spoofed_ip, "93.184.216.77")
        self.assertFalse(spoof_warn)

        # 未配置受信任代理但收到私网 peer + X-Forwarded-For 时保留 peer 并给出运维告警信号。
        untrusted_gw, gw_warn = resolve_login_client_ip(gateway_ip, "93.184.216.55", ())
        self.assertEqual(untrusted_gw, gateway_ip)
        self.assertTrue(gw_warn)

    def test_login_endpoint_merges_multiple_x_forwarded_for_headers_end_to_end(self) -> None:
        gateway_ip = str(ipaddress.IPv4Address((172 << 24) | (18 << 16) | 1))
        docker_cidr = f"{ipaddress.IPv4Address((172 << 24) | (16 << 16))}/12"
        runtime = self._build_runtime(
            subdir="multi_xff",
            auth_login_trusted_proxies=f"127.0.0.1,{docker_cidr}",
            auth_login_rate_limit_max_attempts_per_ip=2,
            auth_login_rate_limit_max_attempts_per_account=10,
        )
        # 模拟经过受信任代理发送多条同名 X-Forwarded-For 头：攻击者不断变化第一条伪造头，
        # 第二条由代理追加的真实源 IP 不变，服务端必须合并所有头并锁定真实源 IP。
        with TestClient(create_app(runtime), client=(gateway_ip, 50000)) as client:
            for idx in range(2):
                resp = client.post(
                    "/api/v1/auth/login",
                    headers=[
                        ("X-Forwarded-For", f"93.184.216.{10 + idx}"),
                        ("X-Forwarded-For", "93.184.216.200"),
                    ],
                    json={"username": f"user-{idx}", "password": "wrong"},
                )
                self.assertEqual(resp.status_code, 401)

            blocked = client.post(
                "/api/v1/auth/login",
                headers=[
                    ("X-Forwarded-For", "93.184.216.99"),
                    ("X-Forwarded-For", "93.184.216.200"),
                ],
                json={"username": "user-2", "password": "wrong"},
            )
            self.assertEqual(blocked.status_code, 429)
            self.assertEqual(blocked.json()["error_code"], "rate_limited")
