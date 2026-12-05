"""第二批 R3：生产启动配置护栏、未知业务前缀环境变量告警与脱敏启动配置摘要回归测试。"""

from __future__ import annotations

from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.core.config import REPO_ROOT, Settings
from app.core.startup_guard import (
    build_sanitized_startup_config_summary,
    detect_unknown_env_vars,
    validate_runtime_guardrails,
)
from app.main import build_runtime


class StartupConfigGuardTests(unittest.TestCase):
    """验证占位符拦截、严格生产护栏、未知变量告警脱敏及启动摘要零明文密钥。"""

    def _valid_strict_prod_settings(self, data_dir: str, **overrides) -> Settings:
        kwargs = {
            "_env_file": None,
            "app_env": "prod",
            "data_dir": data_dir,
            "production_strict_config_guard": True,
            "jobs_repository_backend": "mysql",
            "jobs_mysql_auto_schema_init": False,
            "document_jobs_worker_backend": "celery",
            "jobs_access_mode": "token",
            "jobs_ops_access_mode": "admin",
            "jobs_access_token": "J" * 32,
            "admin_token": "A" * 32,
            "auth_jwt_secret_key": "S" * 40,
            "jobs_mysql_password": "P" * 24,
            "mineru_callback_url": "https://md2word.example/api/v1/mineru-callbacks/result",
            "mineru_uid": "mineru-uid-prod-1",
            "auth_login_rate_limit_enabled": True,
            "auth_login_trusted_proxies": "127.0.0.1",
            "app_cors_origins": "https://md2word.example.com",
            "document_jobs_celery_broker_url": "redis://:RedisProdSecret1234@redis:6379/0",
            "pdf_sandbox_backend": "remote",
            "pdf_sandbox_url": "http://pdf-sandbox:8090",
            "pdf_sandbox_token": "SandboxSecretToken123456",
        }
        kwargs.update(overrides)
        return Settings(**kwargs)

    def test_placeholder_secrets_are_always_blocked_in_production_like_even_without_strict_guard(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            for field_name, env_label in (
                ("auth_jwt_secret_key", "AUTH_JWT_SECRET_KEY"),
                ("admin_token", "ADMIN_TOKEN"),
                ("jobs_access_token", "JOBS_ACCESS_TOKEN"),
                ("jobs_mysql_password", "JOBS_MYSQL_PASSWORD"),
                ("pdf_sandbox_token", "PDF_SANDBOX_TOKEN"),
            ):
                with self.subTest(field_name=field_name):
                    placeholder_value = "CHANGE-ME-secret-value-do-not-echo"
                    settings = Settings(
                        _env_file=None,
                        app_env="prod",
                        data_dir=temp_dir,
                        jobs_access_mode="token",
                        production_strict_config_guard=False,
                        **{field_name: placeholder_value},
                    )
                    with self.assertRaises(RuntimeError) as ctx:
                        build_runtime(settings)
                    message = str(ctx.exception)
                    self.assertIn(env_label, message)
                    # 错误消息不得回显任何占位符密钥值本身。
                    self.assertNotIn(placeholder_value, message)

            # 非生产环境（dev/test）允许占位符，便于本地快速联调。
            dev_settings = Settings(
                _env_file=None,
                app_env="dev",
                data_dir=temp_dir,
                auth_jwt_secret_key="change-me-dev",
            )
            validate_runtime_guardrails(dev_settings)

    def test_strict_guard_blocks_each_missing_production_requirement(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            # 完整配置应通过护栏。
            validate_runtime_guardrails(self._valid_strict_prod_settings(temp_dir))

            cases = (
                ({"jobs_repository_backend": "file"}, "JOBS_REPOSITORY_BACKEND"),
                ({"jobs_mysql_password": ""}, "JOBS_MYSQL_PASSWORD"),
                ({"jobs_mysql_auto_schema_init": True}, "JOBS_MYSQL_AUTO_SCHEMA_INIT"),
                ({"document_jobs_worker_backend": "eager"}, "DOCUMENT_JOBS_WORKER_BACKEND"),
                ({"auth_jwt_secret_key": "short-secret"}, "AUTH_JWT_SECRET_KEY"),
                ({"jobs_access_token": "short-jobs"}, "JOBS_ACCESS_TOKEN"),
                ({"admin_token": "short-admin"}, "ADMIN_TOKEN"),
                ({"mineru_uid": ""}, "MINERU_UID"),
                ({"auth_login_trusted_proxies": ""}, "AUTH_LOGIN_TRUSTED_PROXIES"),
                ({"auth_login_trusted_proxies": ","}, "AUTH_LOGIN_TRUSTED_PROXIES"),
                ({"auth_login_trusted_proxies": " , , "}, "AUTH_LOGIN_TRUSTED_PROXIES"),
                (
                    {"pdf_sandbox_backend": "local"},
                    "PDF_SANDBOX_BACKEND",
                ),
                (
                    {"pdf_sandbox_backend": "remote", "pdf_sandbox_url": "http://pdf-sandbox:8090", "pdf_sandbox_token": ""},
                    "PDF_SANDBOX_TOKEN",
                ),
                (
                    {"document_jobs_celery_broker_url": "redis://redis:6379/0"},
                    "DOCUMENT_JOBS_CELERY_BROKER_URL",
                ),
                (
                    {"document_jobs_celery_result_backend": "redis://redis:6379/1"},
                    "DOCUMENT_JOBS_CELERY_RESULT_BACKEND",
                ),
            )
            for overrides, expected_token in cases:
                with self.subTest(overrides=overrides):
                    settings = self._valid_strict_prod_settings(temp_dir, **overrides)
                    with self.assertRaisesRegex(RuntimeError, expected_token):
                        validate_runtime_guardrails(settings)

            # 损坏或缺失必填字段的 mineru_config.json 必须被严格护栏拦截，不可绕过。
            runtime_cfg = Path(temp_dir) / "config" / "mineru_config.json"
            runtime_cfg.parent.mkdir(parents=True, exist_ok=True)
            runtime_cfg.write_text('{"api_token":"x","uid":"u"}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "mineru_config.json"):
                validate_runtime_guardrails(self._valid_strict_prod_settings(temp_dir, mineru_uid=""))

            # 完整合法的 MinerUConfigRecord 运行时文件存在时应放行启动。
            runtime_cfg.write_text(
                json.dumps(
                    {
                        "api_token": "runtime-token-1",
                        "uid": "runtime-uid-1",
                        "updated_at": "2026-12-04T00:00:00Z",
                        "updated_by": "admin",
                    }
                ),
                encoding="utf-8",
            )
            validate_runtime_guardrails(self._valid_strict_prod_settings(temp_dir, mineru_uid=""))

    def test_unknown_business_prefix_env_var_warns_only_key_names_and_env_example_has_zero_false_positives(self) -> None:
        # 1. 解析仓库根目录 .env.example，确保所有样例键零误报。
        example_keys: dict[str, str] = {}
        for line in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            example_keys[key.strip()] = value.strip()
        self.assertEqual(detect_unknown_env_vars(example_keys), ())

        # 2. 注入拼写错误的业务变量与敏感值：日志仅输出键名，严禁泄露值。
        secret_value = "SUPER-SECRET-TYPO-VALUE-999"
        stderr_buf = io.StringIO()
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings(_env_file=None, app_env="test", data_dir=temp_dir)
            with patch.dict(
                os.environ,
                {
                    "MINERU_UPLOAD_HOST_ALLOWLST": secret_value,
                    "DOCUMENT_JOB_MAX_TOTAL_GENERATONS": "10",
                    "UNRELATED_SHELL_VAR": "ignored",
                },
                clear=False,
            ), redirect_stderr(stderr_buf):
                build_runtime(settings, initialize=False)

        joined_logs = stderr_buf.getvalue()
        self.assertIn("MINERU_UPLOAD_HOST_ALLOWLST", joined_logs)
        self.assertIn("DOCUMENT_JOB_MAX_TOTAL_GENERATONS", joined_logs)
        self.assertNotIn("UNRELATED_SHELL_VAR", joined_logs)
        self.assertNotIn(secret_value, joined_logs)

    def test_sanitized_startup_config_summary_emits_structured_metadata_without_raw_secrets(self) -> None:
        jwt_secret = "SyntheticJwtSecretValueForSummaryCheck123456"
        admin_secret = "SyntheticAdminTokenForSummaryCheck123456"
        mysql_password = "SyntheticMysqlPasswordForSummaryCheck123456"
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings(
                _env_file=None,
                app_env="test",
                data_dir=temp_dir,
                jobs_repository_backend="file",
                auth_jwt_secret_key=jwt_secret,
                admin_token=admin_secret,
                jobs_mysql_password=mysql_password,
                auth_login_trusted_proxies="127.0.0.1",
            )
            summary = build_sanitized_startup_config_summary(settings)
            self.assertTrue(summary["jwt_secret_configured"])
            self.assertEqual(len(summary["jwt_secret_fingerprint"]), 12)
            self.assertEqual(summary["login_trusted_proxies_count"], 1)
            self.assertEqual(summary["mysql_pool_size"], 8)

            serialized = json.dumps(summary, ensure_ascii=False)
            for raw_secret in (jwt_secret, admin_secret, mysql_password):
                self.assertNotIn(raw_secret, serialized)

            # build_runtime(..., initialize=True) 应输出单条脱敏摘要日志。
            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                build_runtime(settings, initialize=True)
            summary_lines = [
                line for line in stderr_buf.getvalue().splitlines() if "运行时启动配置摘要" in line
            ]
            self.assertEqual(len(summary_lines), 1)
            for raw_secret in (jwt_secret, admin_secret, mysql_password):
                self.assertNotIn(raw_secret, summary_lines[0])

    def test_strict_guard_enabled_by_default_in_production_like_and_escape_hatch_emits_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            # 1. 未显式配置 production_strict_config_guard 时，近生产默认启用严格护栏；startup_recovery_gate_ready 保持 False。
            default_prod = Settings(
                _env_file=None,
                app_env="prod",
                data_dir=temp_dir,
                jobs_access_mode="token",
                jobs_access_token="J" * 32,
                jobs_repository_backend="file",
            )
            self.assertTrue(default_prod.production_strict_config_guard)
            self.assertFalse(default_prod.startup_recovery_gate_ready)
            with self.assertRaisesRegex(RuntimeError, "JOBS_REPOSITORY_BACKEND"):
                build_runtime(default_prod, initialize=False)

            default_public = Settings(
                _env_file=None,
                app_env="dev",
                public_deployment_mode="single_tenant_public",
                data_dir=temp_dir,
                jobs_access_mode="token",
                jobs_access_token="J" * 32,
                jobs_repository_backend="file",
            )
            with self.assertRaisesRegex(RuntimeError, "JOBS_REPOSITORY_BACKEND"):
                validate_runtime_guardrails(default_public)

            # 2. 显式关闭严格护栏作为逃生开关时，启动必须输出脱敏告警日志，且 /health/ready 与 /health/ops-alerts 持续可见。
            escaped_prod = Settings(
                _env_file=None,
                app_env="prod",
                data_dir=temp_dir,
                jobs_access_mode="token",
                jobs_access_token="J" * 32,
                jobs_repository_backend="file",
                production_strict_config_guard=False,
            )
            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                runtime = build_runtime(escaped_prod, initialize=False)
            try:
                self.assertIn("production_strict_config_guard_disabled", stderr_buf.getvalue())
                checks = runtime.health_service.build_dependency_checks()
                self.assertIn("production_strict_config_guard_disabled", checks["readiness_warnings"])
                ops_alerts = runtime.health_service.build_ops_alerts_response()
                matched = [item for item in ops_alerts.alerts if item.code == "production_strict_config_guard_disabled"]
                self.assertEqual(len(matched), 1)
                self.assertEqual(matched[0].severity, "warning")
            finally:
                runtime.close()


if __name__ == "__main__":
    unittest.main()
