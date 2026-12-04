from __future__ import annotations

from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from pydantic import ValidationError
import yaml

from app.core.config import Settings
from app.workers.celery_app import create_celery_app
from scripts.dev.run_document_worker import build_worker_main_args, check_poppler_tools, main


class DocumentWorkerEntrypointTests(TestCase):
    def test_worker_consumes_document_and_translation_batch_queues(self):
        settings = Settings(
            _env_file=None,
            document_jobs_celery_queue="document-jobs",
            document_jobs_translation_batch_celery_queue="document-translation-batches",
        )

        args = build_worker_main_args(settings)

        self.assertEqual(args, ["worker", "--loglevel=INFO", "-Q", "document-jobs,document-translation-batches"])

    def test_worker_deduplicates_when_queues_share_one_physical_queue(self):
        settings = Settings(
            _env_file=None,
            document_jobs_celery_queue="document-jobs",
            document_jobs_translation_batch_celery_queue="document-jobs",
        )

        args = build_worker_main_args(settings)

        self.assertEqual(args, ["worker", "--loglevel=INFO", "-Q", "document-jobs"])

    def test_worker_fails_fast_when_translation_batch_queue_is_missing(self):
        settings = Settings(
            _env_file=None,
            document_jobs_celery_queue="document-jobs",
            document_jobs_translation_batch_celery_queue="",
        )

        with self.assertRaisesRegex(RuntimeError, "DOCUMENT_JOBS_TRANSLATION_BATCH_CELERY_QUEUE"):
            build_worker_main_args(settings)

    def test_production_worker_does_not_start_without_poppler(self):
        settings = Settings(_env_file=None, app_env="production")
        with patch("scripts.dev.run_document_worker.poppler_tools_available", return_value=False), \
                patch("scripts.dev.run_document_worker.Settings", return_value=settings), \
                patch("scripts.dev.run_document_worker.create_celery_app") as create_celery_app, \
                self.assertRaisesRegex(RuntimeError, "Poppler"):
            main()
        create_celery_app.assert_not_called()

    def test_development_worker_only_warns_without_poppler(self):
        with patch("scripts.dev.run_document_worker.poppler_tools_available", return_value=False), \
                self.assertLogs("scripts.dev.run_document_worker", level="WARNING"):
            check_poppler_tools(Settings(_env_file=None, app_env="dev"))

    def test_remote_pdf_sandbox_worker_startup_check(self):
        remote_prod = Settings(
            _env_file=None,
            app_env="production",
            pdf_sandbox_backend="remote",
            pdf_sandbox_url="http://pdf-sandbox:8090",
            pdf_sandbox_token="WorkerSandboxToken123456",
        )
        remote_dev = remote_prod.model_copy(update={"app_env": "dev"})

        # 远端沙箱就绪时，即使本机缺少 Poppler 也正常放行。
        with patch("scripts.dev.run_document_worker.poppler_tools_available", return_value=False), \
                patch("app.infrastructure.pdf_sandbox_client.RemotePdfSandboxClient.check_ready", return_value=(True, None)):
            check_poppler_tools(remote_prod, retry_attempts=1, retry_interval_seconds=0)

        # 远端沙箱不可达或鉴权失败时，生产直接抛错阻断，开发环境只告警。
        with patch(
            "app.infrastructure.pdf_sandbox_client.RemotePdfSandboxClient.check_ready",
            return_value=(False, "pdf_sandbox_auth_failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "pdf_sandbox_auth_failed"):
                check_poppler_tools(remote_prod, retry_attempts=1, retry_interval_seconds=0)
            with self.assertLogs("scripts.dev.run_document_worker", level="WARNING"):
                check_poppler_tools(remote_dev, retry_attempts=1, retry_interval_seconds=0)

    def test_create_celery_app_applies_resource_and_visibility_limits(self):
        default_settings = Settings(_env_file=None)
        app = create_celery_app(default_settings)
        self.assertEqual(app.conf.worker_prefetch_multiplier, 1)
        self.assertEqual(app.conf.worker_concurrency, 2)
        self.assertEqual(app.conf.worker_max_tasks_per_child, 50)
        self.assertEqual(app.conf.worker_max_memory_per_child, 1_048_576)
        self.assertEqual(app.conf.broker_transport_options["visibility_timeout"], 3600)

        custom_settings = Settings(
            _env_file=None,
            p0_document_job_timeout_seconds=2400,
            document_jobs_celery_worker_prefetch_multiplier=2,
            document_jobs_celery_worker_concurrency=4,
            document_jobs_celery_worker_max_tasks_per_child=0,
            document_jobs_celery_worker_max_memory_per_child_kb=0,
        )
        custom_app = create_celery_app(custom_settings)
        self.assertEqual(custom_app.conf.worker_prefetch_multiplier, 2)
        self.assertEqual(custom_app.conf.worker_concurrency, 4)
        self.assertIsNone(custom_app.conf.worker_max_tasks_per_child)
        self.assertIsNone(custom_app.conf.worker_max_memory_per_child)
        self.assertEqual(custom_app.conf.broker_transport_options["visibility_timeout"], 4800)

        with self.assertRaises(ValidationError):
            Settings(_env_file=None, document_jobs_celery_worker_concurrency=0)
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, document_jobs_celery_worker_prefetch_multiplier=0)

    def test_prod_compose_applies_container_hardening_and_limits(self):
        compose_path = Path(__file__).resolve().parents[1] / "docker/prod/docker-compose.yml"
        compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        api_cmd = " ".join(compose["services"]["api"]["command"])
        self.assertIn("--forwarded-allow-ips=${MD2WORD_FORWARDED_ALLOW_IPS:-127.0.0.1}", api_cmd)
        self.assertEqual(compose["services"]["worker"]["environment"]["TMPDIR"], "/app/var/tmp")

        for service_name, expected_mem_var, expected_tmpfs_var in (
            ("api", "${MD2WORD_API_MEM_LIMIT:-1g}", "${MD2WORD_API_TMPFS_SIZE:-256m}"),
            ("worker", "${MD2WORD_WORKER_MEM_LIMIT:-3g}", "${MD2WORD_WORKER_TMPFS_SIZE:-512m}"),
            ("pdf-sandbox", "${MD2WORD_PDF_SANDBOX_MEM_LIMIT:-1536m}", "${MD2WORD_PDF_SANDBOX_TMPFS_SIZE:-512m}"),
        ):
            with self.subTest(service=service_name):
                service = compose["services"][service_name]
                self.assertTrue(service["read_only"])
                self.assertEqual(service["cap_drop"], ["ALL"])
                self.assertIn("no-new-privileges:true", service["security_opt"])
                self.assertIn(f"/tmp:rw,noexec,nosuid,size={expected_tmpfs_var}", service["tmpfs"])
                self.assertEqual(service["mem_limit"], expected_mem_var)
                self.assertIn("pids_limit", service)
                self.assertIn("cpus", service)

        # pdf-sandbox 必须无 .env、无对外端口、无持久卷，且仅挂载 internal: true 网络；mysql/redis 不得接入沙箱网。
        self.assertTrue(compose["networks"]["pdf-sandbox-internal"]["internal"])
        sandbox = compose["services"]["pdf-sandbox"]
        self.assertNotIn("env_file", sandbox)
        self.assertNotIn("ports", sandbox)
        self.assertNotIn("volumes", sandbox)
        self.assertEqual(sandbox["networks"], ["pdf-sandbox-internal"])
        self.assertEqual(sandbox["environment"]["TMPDIR"], "/tmp")
        self.assertIn("healthcheck", sandbox)
        self.assertEqual(set(compose["services"]["api"]["networks"]), {"default", "pdf-sandbox-internal"})
        self.assertEqual(set(compose["services"]["worker"]["networks"]), {"default", "pdf-sandbox-internal"})
        self.assertEqual(compose["services"]["mysql"]["networks"], ["default"])
        self.assertEqual(compose["services"]["redis"]["networks"], ["default"])
