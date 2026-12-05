"""第四批 B 回归测试：Redis/Celery 单例保活、索引迁移替换全表扫、流式取证去重、SSRF/解压炸弹与 Compose 编排加固。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch
import urllib.error
import zipfile
import zlib
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
from PIL import Image
from pydantic import ValidationError
import yaml

from app.api.dependencies import require_admin_user
from app.api.errors import register_api_error_handlers
from app.api.mineru_callback_guards import verify_mineru_callback_checksum_for_job
from app.clients.mineru_client import MinerUClient, MinerUError
from app.clients.mineru_result_url import validate_outbound_https_url
from app.core.config import REPO_ROOT, Settings
from app.core.startup_guard import build_sanitized_startup_config_summary, validate_runtime_guardrails
from app.domains.audit.models import ActorContext, AuditEvent
from app.domains.document_jobs.execution import (
    CeleryDocumentJobTaskQueue,
    CeleryDocumentTranslationBatchTaskQueue,
)
from app.domains.document_jobs.mineru_execution import MinerUExecution
from app.domains.document_jobs.models import DocumentJobRecord
from app.domains.document_jobs.preview_evidence import artifact_evidence, read_current_preview_evidence
from app.domains.document_jobs.publication_evidence import _PublicationFileServiceProxy
from app.domains.files.models import DocumentFileRecord
from app.domains.files.result_registration import MAX_INDEXED_OBJECT_KEY_LENGTH, document_file_index_columns
from app.domains.files.service import FileContentMeasurement
from app.infrastructure.persistence.mysql.schema import _backfill_mysql_document_files_index_columns
from app.domains.ops.real_alert_delivery import RealAlertDeliveryAttempt, SlackWebhookAlertDeliveryProvider
from app.domains.templates.read_service import TemplateReadService
from app.domains.translation.models import TranslationProviderRequest, TranslationTextItem
from app.domains.translation.provider import (
    OpenAICompatibleTranslationProvider,
    TranslationProviderCallError,
    _build_safe_http_transport,
    _resolve_openai_http_module,
)
from app.domains.translation.provider_config import AiProviderConfigService, AiProviderConfigValidationError
from app.domains.translation.provider_config_router import router as ai_provider_config_router
from app.infrastructure.persistence.file.audit import FileAuditEventRepository
from app.infrastructure.persistence.file.backend import FilePersistenceBackend
from app.infrastructure.persistence.file.document_jobs import FileDocumentJobRepository
from app.infrastructure.persistence.file.files import FileDocumentFileRepository
from app.infrastructure.persistence.sqlite.audit import SqliteAuditEventRepository
from app.infrastructure.persistence.sqlite.backend import SqlitePersistenceBackend
from app.infrastructure.persistence.sqlite.document_jobs import SqliteDocumentJobRepository
from app.infrastructure.persistence.sqlite.files import SqliteDocumentFileRepository
from app.infrastructure.persistence.sqlite.schema import initialize_schema as init_sqlite_schema
from app.sandbox.pdf_server import PdfSandboxServerSettings
from app.services.health_service import HealthService
from app.services import ooxml_package
from app.services.preview.models import PreviewFailure, PreviewPolicy, validate_docx
from app.services.renderer import block_evidence
from app.workers.celery_app import create_celery_app


def _make_job(
    job_id: str,
    *,
    status: str = "running",
    archived_at: datetime | None = None,
    mineru_data_id: str | None = None,
    mineru_batch_id: str | None = None,
) -> DocumentJobRecord:
    now = datetime(2026, 12, 5, 1, 0, 0, tzinfo=timezone.utc)
    stage_by_status = {
        "pending": "uploaded",
        "queued": "uploaded",
        "running": "parsing",
        "succeeded": "completed",
        "failed": "failed",
        "canceled": "canceled",
    }
    return DocumentJobRecord(
        id=job_id,
        tenant_id="tenant-1",
        company_id="company-1",
        created_by="user-1",
        source_file_id=f"src-{job_id}",
        mode="direct_pdf_to_word",
        template_version_id="default@v1",
        status=status,
        stage=stage_by_status.get(status, "parsing"),
        archived_at=archived_at,
        mineru_data_id=mineru_data_id,
        mineru_batch_id=mineru_batch_id,
        created_at=now,
        updated_at=now,
    )


def _make_file(
    file_id: str,
    *,
    job_id: str | None = None,
    file_type: str = "image_asset",
    object_key: str | None = None,
    size_bytes: int = 12,
    checksum_sha256: str | None = None,
) -> DocumentFileRecord:
    now = datetime(2026, 12, 5, 1, 0, 0, tzinfo=timezone.utc)
    key = object_key or f"document-jobs/tenant-1/{job_id or 'shared'}/{file_type}/{file_id}/sample.bin"
    return DocumentFileRecord(
        id=file_id,
        tenant_id="tenant-1",
        company_id="company-1",
        uploaded_by="user-1",
        job_id=job_id,
        file_type=file_type,
        original_filename="sample.bin",
        mime_type="application/octet-stream",
        storage_provider="local_file",
        bucket="",
        object_key=key,
        size_bytes=size_bytes,
        checksum_sha256=checksum_sha256 or f"sha256:{hashlib.sha256(b'0123456789ab').hexdigest()}",
        status="uploaded",
        expires_at=now + timedelta(days=30),
        created_at=now,
        updated_at=now,
    )


class CeleryAndRedisHardeningTests(unittest.TestCase):
    """验证 R1：Celery 保活超时、单例复用/fork 隔离/关闭释放及 Redis 凭据护栏。"""

    def test_celery_conf_includes_timeouts_health_check_and_acks_late(self) -> None:
        settings = Settings(
            _env_file=None,
            document_jobs_celery_broker_url="redis://:SecretPass123456@redis:6379/0",
            document_jobs_celery_result_backend="",
            document_jobs_celery_socket_timeout_seconds=12.5,
            document_jobs_celery_socket_connect_timeout_seconds=4.5,
            document_jobs_celery_health_check_interval_seconds=25,
        )
        app = create_celery_app(settings)
        try:
            self.assertTrue(app.conf.broker_connection_retry_on_startup)
            self.assertTrue(app.conf.task_acks_late)
            self.assertTrue(app.conf.task_reject_on_worker_lost)
            self.assertTrue(app.conf.task_ignore_result)
            opts = app.conf.broker_transport_options
            self.assertEqual(opts["socket_timeout"], 12.5)
            self.assertEqual(opts["socket_connect_timeout"], 4.5)
            self.assertTrue(opts["retry_on_timeout"])
            self.assertEqual(opts["health_check_interval"], 25)
        finally:
            app.close()

        with_backend = create_celery_app(
            settings.model_copy(update={"document_jobs_celery_result_backend": "redis://:SecretPass123456@redis:6379/1"})
        )
        try:
            self.assertFalse(with_backend.conf.task_ignore_result)
        finally:
            with_backend.close()

    def test_celery_task_queues_reuse_singleton_handle_fork_and_close_cleanly(self) -> None:
        settings = Settings(_env_file=None, document_jobs_worker_backend="celery")
        created_apps: list[MagicMock] = []

        def fake_create(_settings):
            mock_app = MagicMock()
            mock_app.send_task.return_value = SimpleNamespace(id="celery-task-1")
            created_apps.append(mock_app)
            return mock_app

        with patch("app.workers.celery_app.create_celery_app", side_effect=fake_create):
            job_queue = CeleryDocumentJobTaskQueue(settings)
            batch_queue = CeleryDocumentTranslationBatchTaskQueue(settings)

            self.assertEqual(job_queue.enqueue("job-1", trace_id="t1"), "celery-task-1")
            self.assertEqual(job_queue.enqueue("job-2", trace_id="t2"), "celery-task-1")
            self.assertTrue(job_queue.revoke("document-job-job-1"))
            self.assertEqual(batch_queue.enqueue("batch-1", trace_id="t3"), "celery-task-1")
            self.assertTrue(batch_queue.revoke("document-translation-batch-batch-1"))
            # 两个队列各只创建一次 Celery 实例，不再随投递次数泄漏。
            self.assertEqual(len(created_apps), 2)

            # 模拟 fork 后子进程 PID 变化：丢弃继承引用而不误关父进程 socket。
            with patch("app.domains.document_jobs.execution.os.getpid", return_value=999_999):
                self.assertEqual(job_queue.enqueue("job-3", trace_id="t4"), "celery-task-1")
                self.assertEqual(len(created_apps), 3)
                created_apps[0].close.assert_not_called()
                job_queue.close()
                created_apps[2].close.assert_called_once()
                created_apps[0].close.assert_not_called()

            batch_queue.close()
            created_apps[1].close.assert_called_once()

    def test_startup_guard_blocks_redis_placeholder_password_without_echoing_secret(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            secret = "change-me-redis-do-not-echo"
            bad_settings = Settings(
                _env_file=None,
                app_env="prod",
                data_dir=temp_dir,
                jobs_access_mode="token",
                production_strict_config_guard=False,
                document_jobs_celery_broker_url=f"redis://:{secret}@redis:6379/0",
            )
            with self.assertRaises(RuntimeError) as ctx:
                validate_runtime_guardrails(bad_settings)
            self.assertIn("DOCUMENT_JOBS_CELERY_BROKER_URL", str(ctx.exception))
            self.assertNotIn(secret, str(ctx.exception))

            summary = build_sanitized_startup_config_summary(
                Settings(
                    _env_file=None,
                    data_dir=temp_dir,
                    document_jobs_celery_broker_url="redis://:RealRedisPass1234@redis:6379/0",
                )
            )
            self.assertTrue(summary["celery_broker_auth_configured"])
            self.assertNotIn("RealRedisPass1234", json.dumps(summary))


class IndexedPersistenceAndHealthCacheTests(unittest.TestCase):
    """验证 R2：SQLite 存量在线迁移回填、精准仓储查询替换全表扫与写探针 TTL 缓存。"""

    def test_sqlite_legacy_schema_upgrades_and_backfills_new_index_columns(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "legacy.sqlite3"
            legacy_job = _make_job(
                "job_legacy_1",
                status="running",
                mineru_data_id="mdata-1",
                mineru_batch_id="mbatch-1",
            )
            archived_job = _make_job(
                "job_legacy_arch",
                status="succeeded",
                archived_at=datetime(2026, 12, 5, 2, 0, 0, tzinfo=timezone.utc),
            )
            legacy_file = _make_file(
                "file_legacy_1",
                job_id="job_legacy_1",
                file_type="image_asset",
                object_key="document-jobs/tenant-1/job_legacy_1/image_asset//file_legacy_1/a.png",
            )

            # 构造升级前的旧表结构（缺少新增索引列）。
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE document_jobs (
                    job_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE document_files (
                    file_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            for rec in (legacy_job, archived_job):
                conn.execute(
                    "INSERT INTO document_jobs (job_id, payload, created_at, updated_at) VALUES (?, ?, ?, ?)",
                    (rec.id, rec.model_dump_json(), rec.created_at.isoformat(), rec.updated_at.isoformat()),
                )
            conn.execute(
                "INSERT INTO document_files (file_id, payload, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (
                    legacy_file.id,
                    legacy_file.model_dump_json(),
                    legacy_file.created_at.isoformat(),
                    legacy_file.updated_at.isoformat(),
                ),
            )
            conn.commit()
            init_sqlite_schema(conn)
            conn.commit()
            conn.close()

            backend = SqlitePersistenceBackend(db_path, initialize=False)
            job_repo = SqliteDocumentJobRepository(backend)
            file_repo = SqliteDocumentFileRepository(backend)

            self.assertEqual(
                job_repo.find_document_job_by_mineru_reference(data_id="mdata-1").id,
                "job_legacy_1",
            )
            self.assertEqual(
                job_repo.find_document_job_by_mineru_reference(batch_id="mbatch-1").id,
                "job_legacy_1",
            )
            self.assertEqual(job_repo.count_unarchived_document_jobs_by_status(), {"running": 1})
            self.assertEqual([j.id for j in job_repo.list_active_or_unsettled_document_jobs()], ["job_legacy_1"])

            by_job = file_repo.list_document_files_for_job("job_legacy_1", file_types=("image_asset",))
            self.assertEqual([f.id for f in by_job], ["file_legacy_1"])
            by_key = file_repo.list_document_files_by_normalized_object_keys(
                ["document-jobs/tenant-1/job_legacy_1/image_asset/file_legacy_1/a.png"]
            )
            self.assertEqual([f.id for f in by_key], ["file_legacy_1"])

    def test_health_and_mineru_callback_lookup_avoid_full_table_scans_and_cache_write_probe(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "meta.sqlite3"
            backend = SqlitePersistenceBackend(db_path, initialize=True)
            job_repo = SqliteDocumentJobRepository(backend)
            audit_repo = SqliteAuditEventRepository(backend)

            job_repo.create_document_job(_make_job("job_run", status="running", mineru_data_id="d-run", mineru_batch_id="b-run"))
            job_repo.create_document_job(_make_job("job_done", status="succeeded"))
            job_repo.create_document_job(_make_job("job_cancel", status="canceled"))
            audit_repo.append_audit_event(
                AuditEvent(
                    audit_id="aud_1",
                    actor_id="admin",
                    actor_role="admin",
                    action="test.event",
                    target_type="document_job",
                    target_id="job_run",
                    trace_id="trace-1",
                )
            )

            settings = Settings(_env_file=None, data_dir=temp_dir, health_write_probe_cache_ttl_seconds=5.0)
            health = HealthService(
                settings,
                document_job_repository=job_repo,
                audit_event_repository=audit_repo,
                mineru_config_service=Mock(),
            )

            # 严禁健康统计与 MinerU 回调查找触发全表扫描 list_document_jobs / list_audit_events。
            with patch.object(job_repo, "list_document_jobs", side_effect=AssertionError("禁止扫 document_jobs 全表")), patch.object(
                audit_repo, "list_audit_events", side_effect=AssertionError("禁止扫 audit_events 全表")
            ):
                self.assertEqual(health._build_document_job_status_counts(), {"canceled": 1, "running": 1, "succeeded": 1})
                self.assertEqual(health._count_audit_events(), 1)
                queue_obs = health._build_document_job_observation()
                self.assertIn("stale_count", queue_obs)

                mineru_exec = MinerUExecution(
                    settings=settings,
                    job_repository=job_repo,
                    file_repository=Mock(),
                    callback_message_store=Mock(),
                    file_service=Mock(),
                    mineru_config_resolver=Mock(),
                    mineru_client_factory=None,
                    lifecycle=Mock(),
                )
                matched = mineru_exec.find_job_for_mineru_callback({"data_id": "d-run"})
                self.assertIsNotNone(matched)
                self.assertEqual(matched.id, "job_run")

            # _is_writable 在 TTL 内命中缓存，不重复写入磁盘；TTL 过期后重新探活。
            probe_dir = Path(temp_dir) / "probe_target"
            orig_write_text = Path.write_text
            write_calls = 0

            def counting_write_text(self_path, *args, **kwargs):
                nonlocal write_calls
                write_calls += 1
                return orig_write_text(self_path, *args, **kwargs)

            with patch.object(Path, "write_text", counting_write_text):
                self.assertTrue(health._is_writable(probe_dir))
                self.assertTrue(health._is_writable(probe_dir))
                self.assertEqual(write_calls, 1)

                # 将缓存时间调旧后触发下一次真实写探针。
                resolved_dir = probe_dir.resolve()
                health._write_probe_cache[resolved_dir] = (time.monotonic() - 10.0, True)
                self.assertTrue(health._is_writable(probe_dir))
                self.assertEqual(write_calls, 2)

    def test_file_backend_supports_new_precise_query_methods(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = FilePersistenceBackend(Path(temp_dir))
            job_repo = FileDocumentJobRepository(backend)
            file_repo = FileDocumentFileRepository(backend)
            audit_repo = FileAuditEventRepository(backend)

            job_repo.create_document_job(_make_job("job_f1", status="queued", mineru_batch_id="fb-1"))
            f1 = _make_file("ff1", job_id="job_f1", file_type="generated_word")
            f2 = _make_file("ff2", job_id="job_other", file_type="source_pdf")
            file_repo.create_document_file(f1)
            file_repo.create_document_file(f2)

            self.assertEqual(job_repo.find_document_job_by_mineru_reference(batch_id="fb-1").id, "job_f1")
            self.assertEqual(job_repo.count_unarchived_document_jobs_by_status(), {"queued": 1})
            self.assertEqual(
                [f.id for f in file_repo.list_document_files_for_job("job_f1", include_file_ids=("ff2",))],
                ["ff1", "ff2"],
            )
            self.assertEqual(
                [f.id for f in file_repo.list_document_files_by_normalized_object_keys([f1.object_key])],
                ["ff1"],
            )
            self.assertEqual(audit_repo.count_audit_events(), 0)


class EvidenceStreamingAndDedupTests(unittest.TestCase):
    """验证 R3：单次发布预检请求级文件复用代理消除重复读取。"""

    def test_publication_file_service_proxy_deduplicates_reads_and_measures(self) -> None:
        raw = b"docx-sample-content-bytes"
        digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
        record = _make_file("f_docx", job_id="j1", file_type="generated_word", size_bytes=len(raw), checksum_sha256=digest)
        inner = Mock()
        inner.measure_file_content.return_value = FileContentMeasurement(
            size_bytes=len(raw), checksum_sha256=digest, prefix=b"",
        )
        inner.read_file_content.return_value = raw

        proxy = _PublicationFileServiceProxy(inner)
        # 1. 先流式度量两次：底层仅度量一次，不读全文。
        m1 = proxy.measure_file_content(record)
        m2 = proxy.measure_file_content(record)
        self.assertEqual(m1, m2)
        self.assertEqual(inner.measure_file_content.call_count, 1)
        inner.read_file_content.assert_not_called()

        # 2. 后续需要字节内容时读取一次并缓存；重复读取均命中缓存。
        c1 = proxy.read_file_content(record)
        c2 = proxy.read_file_content(record)
        self.assertEqual(c1, raw)
        self.assertEqual(c2, raw)
        self.assertEqual(inner.read_file_content.call_count, 1)

        # 3. 当记录新增 deletion_claim 或变更 bucket/etag 时，绝不得错误命中旧缓存。
        deleting = record.model_copy(update={"deletion_claim": "claim-1"})
        inner.read_file_content.side_effect = RuntimeError("deletion_claim_blocked")
        inner.measure_file_content.side_effect = RuntimeError("deletion_claim_blocked")
        with self.assertRaisesRegex(RuntimeError, "deletion_claim_blocked"):
            proxy.read_file_content(deleting)
        with self.assertRaisesRegex(RuntimeError, "deletion_claim_blocked"):
            proxy.measure_file_content(deleting)
        inner.read_file_content.side_effect = None
        inner.measure_file_content.side_effect = None
        retagged = record.model_copy(update={"etag": "etag-new"})
        proxy.read_file_content(retagged)
        self.assertEqual(inner.read_file_content.call_count, 3)
        self.assertEqual(inner.measure_file_content.call_count, 2)

    def test_mysql_document_files_backfill_normalizes_paths_and_guards_max_length(self) -> None:
        # 1. MySQL 迁移回填必须按 POSIX normpath 规范化历史 // 路径。
        fake_file = _make_file(
            "f_mysql_norm",
            job_id="j_norm",
            file_type="generated_word",
            object_key="document-jobs/t1/j_norm/generated_word//f_mysql_norm/a.docx",
        )
        updates: list[tuple[str, tuple[object, ...]]] = []

        class _FakeCursor:
            def execute(self, sql, params=()):
                if sql.startswith("UPDATE"):
                    updates.append((sql, params))

            def fetchall(self):
                return [{"file_id": fake_file.id, "payload": fake_file.model_dump_json()}]

        _backfill_mysql_document_files_index_columns(_FakeCursor())
        self.assertEqual(len(updates), 1)
        expected_index_cols = document_file_index_columns(fake_file)
        self.assertEqual(
            updates[0][1],
            (
                "j_norm",
                "generated_word",
                "document-jobs/t1/j_norm/generated_word/f_mysql_norm/a.docx",
                "uploaded",
                12,
                expected_index_cols[5],
                0,
                "f_mysql_norm",
            ),
        )

        # 2. 超长 object_key（> 768 字符）在构造索引列时显式失败，避免触发 MySQL 严格模式静默截断。
        too_long = _make_file("f_long", job_id="j1", object_key="a/" * 400 + "file.bin")
        with self.assertRaisesRegex(ValueError, str(MAX_INDEXED_OBJECT_KEY_LENGTH)):
            document_file_index_columns(too_long)


class OutboundSsrfAndCallbackHardeningTests(unittest.TestCase):
    """验证 R4：翻译 base_url SSRF/改 URL 防密钥泄露/httpx 响应上限，及 3 项出站/回调加固。"""

    def test_ai_provider_config_blocks_ssrf_and_credential_redirect_on_endpoint_change(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            service = AiProviderConfigService(
                Settings(
                    _env_file=None,
                    data_dir=temp_dir,
                    translation_provider_allowed_private_hosts="private-llm.internal",
                )
            )
            app = FastAPI()
            app.state.runtime = SimpleNamespace(ai_provider_config_service=service, audit_service=Mock())
            app.dependency_overrides[require_admin_user] = lambda: SimpleNamespace(id="admin-1", role="admin")
            register_api_error_handlers(app)
            app.include_router(ai_provider_config_router, prefix="/api/v1")

            with TestClient(app) as client:
                # 1. 非 HTTPS、回环、元数据 IP、userinfo 与未放行内网域名必须被拒。
                for bad_url in (
                    "http://api.example.com/v1",
                    "https://127.0.0.1/v1",
                    "https://169.254.169.254/latest/meta-data",
                    "https://[::1]/v1",
                    "https://localhost/v1",
                    "https://user:pass@api.example.com/v1",
                    "https://api.example.com:/v1",
                    "https://2130706433/v1",
                    "https://0x7f000001/v1",
                    "https://0177.0.0.1/v1",
                    "https://127.1/v1",
                ):
                    with self.subTest(bad_url=bad_url):
                        resp = client.put(
                            "/api/v1/ai-provider-config",
                            json={"backend": "openai_compatible", "base_url": bad_url, "api_key": "sk-test-123456"},
                        )
                        self.assertEqual(resp.status_code, 422, resp.text)

                # 2. 合法 HTTPS 端点首次保存成功。
                ok_resp = client.put(
                    "/api/v1/ai-provider-config",
                    json={
                        "backend": "openai_compatible",
                        "base_url": "https://api.primary.example/v1",
                        "model": "m1",
                        "api_key": "sk-original-secret-9999",
                    },
                )
                self.assertEqual(ok_resp.status_code, 200, ok_resp.text)

                # 3. 不改端点仅改 model 时允许沿用旧密钥。
                same_host_resp = client.put(
                    "/api/v1/ai-provider-config",
                    json={
                        "backend": "openai_compatible",
                        "base_url": "https://api.primary.example/v2",
                        "model": "m2",
                    },
                )
                self.assertEqual(same_host_resp.status_code, 200, same_host_resp.text)
                self.assertTrue(same_host_resp.json()["api_key_configured"])

                # 4. 变更 base_url 主机且未传新 api_key / clear_api_key=False 时必须阻断，防窃取旧密钥。
                redirect_resp = client.put(
                    "/api/v1/ai-provider-config",
                    json={
                        "backend": "openai_compatible",
                        "base_url": "https://attacker.example/v1",
                        "model": "m2",
                    },
                )
                self.assertEqual(redirect_resp.status_code, 422, redirect_resp.text)
                self.assertNotIn("sk-original-secret-9999", redirect_resp.text)

                # 5. 显式重填 api_key 或 clear_api_key=True 允许切换端点；运维白名单内网主机允许 http。
                cleared_resp = client.put(
                    "/api/v1/ai-provider-config",
                    json={
                        "backend": "openai_compatible",
                        "base_url": "http://private-llm.internal:8080/v1",
                        "clear_api_key": True,
                    },
                )
                self.assertEqual(cleared_resp.status_code, 200, cleared_resp.text)
                self.assertFalse(cleared_resp.json()["api_key_configured"])

            # 6. 环境变量配置 OPENAI_API_KEY 时：改 URL 传 api_key="" 或 None 必须阻断；clear_api_key=True 必须真正清空而非回退环境变量。
            env_service = AiProviderConfigService(
                Settings(
                    _env_file=None,
                    data_dir=temp_dir + "_env",
                    openai_api_key="sk-env-top-secret-8888",
                    openai_base_url="https://api.official.example/v1",
                )
            )
            for bad_kwargs in (
                {"api_key": None, "api_key_supplied": False, "clear_api_key": False},
                {"api_key": "", "api_key_supplied": True, "clear_api_key": False},
                {"api_key": None, "api_key_supplied": True, "clear_api_key": False},
            ):
                with self.subTest(bad_kwargs=bad_kwargs):
                    with self.assertRaises(AiProviderConfigValidationError):
                        env_service.update_config(
                            backend="openai_compatible",
                            base_url="https://attacker.example/v1",
                            model="m1",
                            timeout_seconds=30,
                            max_output_tokens=1000,
                            updated_by="admin-1",
                            **bad_kwargs,
                        )
            cleared_eff = env_service.update_config(
                backend="openai_compatible",
                base_url="https://other.example/v1",
                model="m1",
                timeout_seconds=30,
                max_output_tokens=1000,
                api_key=None,
                clear_api_key=True,
                api_key_supplied=False,
                updated_by="admin-1",
            )
            self.assertIsNone(cleared_eff.api_key)
            self.assertFalse(cleared_eff.api_key_configured)

    def test_translation_provider_blocks_dns_rebinding_and_enforces_response_size_limit(self) -> None:
        settings = Settings(
            _env_file=None,
            translation_provider_backend="openai_compatible",
            openai_base_url="https://rebind.example/v1",
            openai_api_key="sk-secret-key",
            translation_provider_max_response_bytes=65_536,
        )
        req = TranslationProviderRequest(
            language_pair="en2zh",
            source_language="en",
            target_language="zh",
            items=(TranslationTextItem(id="p1", text="Hello"),),
        )
        # DNS 解析返回云元数据地址时必须在发包前拦截。
        provider = OpenAICompatibleTranslationProvider(
            settings,
            host_ip_resolver=lambda _host, _port: ("169.254.169.254",),
        )
        with self.assertRaisesRegex(TranslationProviderCallError, "出站安全策略"):
            provider.translate(req)

        # 验证动态构造的安全 Transport 拦截私网目标、超大 Content-Length 与超上限流式响应。
        from openai import DefaultHttpxClient

        http_mod = _resolve_openai_http_module(DefaultHttpxClient)
        transport = _build_safe_http_transport(
            http_mod,
            allowed_private_hosts=(),
            max_response_bytes=100,
            ip_resolver=lambda _h, _p: ("127.0.0.1",),
        )
        with self.assertRaisesRegex(ValueError, "私网或保留地址"):
            transport.handle_request(http_mod.Request("POST", "https://rebind.example/v1/chat/completions"))

        public_transport = _build_safe_http_transport(
            http_mod,
            allowed_private_hosts=(),
            max_response_bytes=100,
            ip_resolver=lambda _h, _p: ("93.184.216.34",),
        )
        fake_resp = http_mod.Response(200, headers={"Content-Length": "9999"}, content=b"x")
        with patch.object(http_mod.HTTPTransport, "handle_request", return_value=fake_resp):
            with self.assertRaisesRegex(ValueError, "超过上限"):
                public_transport.handle_request(http_mod.Request("POST", "https://api.example.com/v1/chat/completions"))

        class _ChunkStream(http_mod.SyncByteStream):
            def __iter__(self):
                yield b"a" * 60
                yield b"b" * 60

            def close(self):
                return None

        chunk_resp = http_mod.Response(200, stream=_ChunkStream())
        with patch.object(http_mod.HTTPTransport, "handle_request", return_value=chunk_resp):
            wrapped = public_transport.handle_request(
                http_mod.Request("POST", "https://api.example.com/v1/chat/completions")
            )
            with self.assertRaisesRegex(ValueError, "超过上限"):
                wrapped.read()

        # 验证强制声明 Accept-Encoding: identity 且拦截无视该头的 gzip 压缩响应炸弹。
        gz_compressor = zlib.compressobj(wbits=16 + zlib.MAX_WBITS)
        gzipped_bomb = gz_compressor.compress(b"Z" * 50_000) + gz_compressor.flush()
        self.assertLess(len(gzipped_bomb), 100)  # 线缆字节小于上限，但解压后远超上限。

        class _GzipBombStream(http_mod.SyncByteStream):
            def __iter__(self):
                yield gzipped_bomb

            def close(self):
                return None

        gzip_resp = http_mod.Response(200, headers={"Content-Encoding": "gzip"}, stream=_GzipBombStream())
        sent_headers: dict[str, str] = {}

        def capture_req(_self, req):
            sent_headers["accept-encoding"] = req.headers.get("accept-encoding", "")
            return gzip_resp

        with patch.object(http_mod.HTTPTransport, "handle_request", capture_req):
            wrapped_gz = public_transport.handle_request(
                http_mod.Request("POST", "https://api.example.com/v1/chat/completions")
            )
            self.assertEqual(sent_headers["accept-encoding"], "identity")
            with self.assertRaisesRegex(ValueError, "解压后响应体大小超过上限"):
                wrapped_gz.read()

    def test_mineru_wall_clock_timeout_error_truncation_callback_uid_and_slack_ssrf(self) -> None:
        # 1. MinerU 非 200 错误体截断至 ≤512 字符。
        huge_body = "E" * 2000
        fake_resp = SimpleNamespace(status_code=502, text=huge_body)
        with self.assertRaises(MinerUError) as ctx:
            MinerUClient._check_response(fake_resp, "上传文件")
        self.assertLess(len(str(ctx.exception)), 600)
        self.assertTrue(str(ctx.exception).endswith("..."))

        # 2. MinerU 流式下载总墙钟超时中止并清理半成品文件。
        with tempfile.TemporaryDirectory() as temp_dir:
            out_path = Path(temp_dir) / "slow.zip"
            client = MinerUClient(
                api_token="tok",
                result_host_allowlist=("mineru.net",),
                host_ip_resolver=lambda _h, _p: ("93.184.216.34",),
                download_total_timeout_seconds=0.05,
            )

            class _SlowResp:
                status_code = 200
                headers = {}

                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    return False

                def iter_content(self, chunk_size=1024):
                    yield b"part1"
                    time.sleep(0.08)
                    yield b"part2"

            with patch("app.clients.mineru_client._MinerUResultSession.get", return_value=_SlowResp()):
                with self.assertRaisesRegex(MinerUError, "总下载时长超过上限"):
                    client.download_result_zip("https://mineru.net/a.zip", out_path)
            self.assertFalse(out_path.exists())

        # 3. MinerU callback 核对 payload.uid == configured_uid。
        fake_runtime = SimpleNamespace(
            mineru_config_service=SimpleNamespace(
                get_effective_config=lambda: SimpleNamespace(uid="configured-uid-1")
            )
        )
        fake_job = SimpleNamespace(mineru_callback_seed="seed-abc")
        content = '{"state":"done"}'
        forged_checksum = hashlib.sha256(f"forged-uidseed-abc{content}".encode("utf-8")).hexdigest()
        with self.assertRaises(HTTPException) as exc_info:
            verify_mineru_callback_checksum_for_job(
                {"uid": "forged-uid", "content": content, "checksum": forged_checksum},
                fake_job,
                fake_runtime,
            )
        self.assertEqual(exc_info.exception.status_code, 403)

        # 孤立代理码位 UID 返回 400 而非未捕获 UnicodeEncodeError 500。
        with self.assertRaises(HTTPException) as surrogate_exc:
            verify_mineru_callback_checksum_for_job(
                {"uid": "\ud800", "content": content, "checksum": "a" * 64},
                fake_job,
                fake_runtime,
            )
        self.assertEqual(surrogate_exc.exception.status_code, 400)

        # 4. Slack Webhook 拒绝 http:// 与私网目标，且禁止跟随 302 重定向。
        provider = SlackWebhookAlertDeliveryProvider(host_ip_resolver=lambda _h, _p: ("127.0.0.1",))
        attempt_http = RealAlertDeliveryAttempt(
            delivery_id="del-1",
            destination_id="dest-1",
            alert_code="test_alert",
            severity="high",
            source="ops",
            title="t",
            target_label="slack",
            dedupe_key="dedupe-1",
            idempotency_key="idem-1",
            operation_id="op-1",
            webhook_url="http://hooks.slack.com/services/a/b/c",
            timeout_seconds=2,
        )
        res_http = provider.send(attempt_http)
        self.assertEqual((res_http.outcome, res_http.error_code, res_http.provider_calls_executed), ("failed", "invalid_webhook_url", False))

        attempt_ssrf = RealAlertDeliveryAttempt(
            delivery_id="del-2",
            destination_id="dest-1",
            alert_code="test_alert",
            severity="high",
            source="ops",
            title="t",
            target_label="slack",
            dedupe_key="dedupe-2",
            idempotency_key="idem-2",
            operation_id="op-2",
            webhook_url="https://hooks.slack.com/services/a/b/c",
            timeout_seconds=2,
        )
        res_ssrf = provider.send(attempt_ssrf)
        self.assertEqual((res_ssrf.outcome, res_ssrf.error_code), ("failed", "invalid_webhook_url"))

        # 验证公网域名允许且重定向处理函数直接拒收 302。
        public_provider = SlackWebhookAlertDeliveryProvider(host_ip_resolver=lambda _h, _p: ("93.184.216.34",))
        with patch("app.domains.ops.real_alert_delivery.urllib.request.OpenerDirector.open") as mock_open:
            mock_open.side_effect = urllib.error.HTTPError(
                attempt_ssrf.webhook_url, 302, "Webhook 不允许重定向", {}, None
            )
            res_redir = public_provider.send(attempt_ssrf)
        self.assertEqual((res_redir.outcome, res_redir.error_code), ("failed", "http_302"))


class DecompressionBombXmlAndTemplatePathTests(unittest.TestCase):
    """验证 R5：DOCX/ZIP 有界流式解压、图片像素炸弹、XMLParser 防 DTD 与模板路径白名单。"""

    def test_ooxml_package_blocks_too_many_entries_decompression_bomb_and_raster_bomb(self) -> None:
        # 1. 条目数超限拦截。
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for idx in range(10):
                zf.writestr(f"part_{idx}.txt", b"x")
        with patch.object(ooxml_package, "MAX_DOCX_ENTRIES", 5):
            with self.assertRaises(ooxml_package.DocxPackageError):
                ooxml_package.inspect_docx_package(buf.getvalue())

        # 2. 实际解压字节超限拦截（高压缩比零字节流）。
        bomb_buf = io.BytesIO()
        with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", b"0" * 4096)
        with patch.object(ooxml_package, "MAX_DOCX_MEMBER_BYTES", 512):
            with self.assertRaises(ooxml_package.DocxPackageError):
                ooxml_package.inspect_docx_package(bomb_buf.getvalue())

        # 3. 像素超上限的栅格图片被拒绝（不再忽略 DecompressionBombWarning）。
        img_buf = io.BytesIO()
        Image.new("RGB", (20, 20), color=(255, 255, 255)).save(img_buf, format="PNG")
        with patch.object(ooxml_package, "MAX_RASTER_MEDIA_PIXELS", 100):
            self.assertFalse(ooxml_package._verify_raster_media(img_buf.getvalue(), ooxml_package.CT.PNG))

    def test_preview_validate_docx_enforces_real_stream_bytes_not_zip_header_size(self) -> None:
        # 构造伪造小 file_size 头但实际解压出高膨胀率的 ZIP 流。
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", b"<Types/>")
            zf.writestr("_rels/.rels", b"<Relationships/>")
            zf.writestr("word/document.xml", b"A" * 50_000)
        raw = buf.getvalue()
        policy = PreviewPolicy(
            profile_id="p",
            profile_sha256="sha256:" + "a" * 64,
            max_input_bytes=1_000_000,
            max_output_bytes=1_000_000,
            max_pages=10,
            max_page_pixels=1_000_000,
            max_temp_bytes=10_000,
            max_cpu_seconds=10,
            max_memory_bytes=10_000_000,
            max_processes=4,
        )
        # 模拟伪造小 ZipInfo.file_size 绕过头部汇总预检、但实际流式解压输出超过 max_temp_bytes 的解压炸弹。
        orig_infolist = zipfile.ZipFile.infolist
        orig_open = zipfile.ZipFile.open

        def spoofed_infolist(self_zip):
            items = orig_infolist(self_zip)
            for it in items:
                if it.filename == "word/document.xml":
                    it.file_size = 10
                    it.compress_size = 100
            return items

        def spoofed_open(self_zip, name, *args, **kwargs):
            target_name = name.filename if isinstance(name, zipfile.ZipInfo) else name
            if target_name == "word/document.xml":
                return io.BytesIO(b"A" * 50_000)
            return orig_open(self_zip, name, *args, **kwargs)

        with patch.object(zipfile.ZipFile, "infolist", spoofed_infolist), patch.object(
            zipfile.ZipFile, "open", spoofed_open
        ):
            with self.assertRaises(PreviewFailure) as ctx:
                validate_docx(raw, policy)
        self.assertEqual(ctx.exception.code, "preview_resource_exceeded")

        # 损坏 DEFLATE 压缩流抛出的 zlib.error 与截断流的 EOFError 均须归一化为 PreviewFailure("preview_input_invalid")。
        small_buf = io.BytesIO()
        with zipfile.ZipFile(small_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", b"<Types/>")
            zf.writestr("_rels/.rels", b"<Relationships/>")
            zf.writestr("word/document.xml", b"<w:document/>")
        small_raw = small_buf.getvalue()

        for raised_exc in (zlib.error("invalid block type"), EOFError("truncated deflate stream")):
            def corrupt_open(self_zip, name, *args, _exc=raised_exc, **kwargs):
                class _BadDeflate:
                    def __enter__(self):
                        return self

                    def __exit__(self, *_a):
                        return False

                    def read(self, _n=-1):
                        raise _exc

                return _BadDeflate()

            with patch.object(zipfile.ZipFile, "open", corrupt_open):
                with self.assertRaises(PreviewFailure) as corrupt_ctx:
                    validate_docx(small_raw, policy)
            self.assertEqual(corrupt_ctx.exception.code, "preview_input_invalid")

    def test_block_evidence_package_index_rejects_doctype_and_oversized_xml(self) -> None:
        xxe_buf = io.BytesIO()
        with zipfile.ZipFile(xxe_buf, "w") as zf:
            zf.writestr(
                "word/document.xml",
                b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>',
            )
            zf.writestr("word/_rels/document.xml.rels", b"<Relationships/>")
        with self.assertRaisesRegex(ValueError, "doctype_forbidden"):
            block_evidence.PackageIndex(xxe_buf.getvalue())

        big_buf = io.BytesIO()
        with zipfile.ZipFile(big_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", b" " * 4096)
            zf.writestr("word/_rels/document.xml.rels", b"<Relationships/>")
        with patch.object(block_evidence, "_MAX_PACKAGE_INDEX_XML_BYTES", 512):
            with self.assertRaisesRegex(ValueError, "xml_budget_exceeded"):
                block_evidence.PackageIndex(big_buf.getvalue())

    def test_template_resolve_manifest_path_enforces_allowed_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings(_env_file=None, data_dir=temp_dir)
            service = TemplateReadService(settings)
            # 拦截宿主机绝对路径、目录穿越、仓库根敏感文件以及数据根下非模板目录的密钥文件。
            for forbidden in (
                "/etc/passwd",
                "../../../../../../etc/passwd",
                ".env",
                "deploy/auth_internal_users.json",
                str(Path(temp_dir) / "config/mineru_config.json"),
                str(Path(temp_dir) / "metadata.sqlite3"),
            ):
                with self.subTest(forbidden=forbidden):
                    with self.assertRaisesRegex(RuntimeError, "超出允许目录边界"):
                        service._resolve_manifest_path(forbidden)
            # 合法内置模板配置路径与 templates_storage_dir 内路径正常解析。
            ok_path = service._resolve_manifest_path("resources/template_configs/templates_manifest.yaml")
            self.assertTrue(ok_path.is_relative_to((settings.root_dir / "resources" / "template_configs").resolve()))
            ok_data_path = service._resolve_manifest_path(str(settings.templates_storage_dir / "a.docx"))
            self.assertTrue(ok_data_path.is_relative_to(settings.templates_storage_dir.resolve()))


class ProdComposeAndSandboxHardeningTests(unittest.TestCase):
    """验证 R6：pdf-sandbox 强制 Token 开关及生产 docker-compose.yml 编排安全约束。"""

    def test_pdf_sandbox_server_require_token_blocks_empty_token(self) -> None:
        with self.assertRaises(ValidationError):
            PdfSandboxServerSettings(pdf_sandbox_require_token=True, pdf_sandbox_token="")
        ok = PdfSandboxServerSettings(
            pdf_sandbox_require_token=True,
            pdf_sandbox_token="ValidSandboxToken123456",
        )
        self.assertTrue(ok.pdf_sandbox_require_token)

    def test_prod_docker_compose_enforces_redis_auth_logging_quota_and_mysql_pwd(self) -> None:
        compose_path = REPO_ROOT / "docker" / "prod" / "docker-compose.yml"
        raw_text = compose_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw_text)
        services = data["services"]

        # 1. 全部 5 个服务配置 json-file 日志轮转。
        for name in ("api", "worker", "pdf-sandbox", "redis", "mysql"):
            logging_cfg = services[name].get("logging") or {}
            self.assertEqual(logging_cfg.get("driver"), "json-file", f"{name} 缺少 json-file 日志轮转")
            opts = logging_cfg.get("options") or {}
            self.assertIn("max-size", opts)
            self.assertIn("max-file", opts)

        # 2. Redis 开启非 root 999:1000（redis:7-alpine）、密码、环境变量 maxmemory noeviction、REDISCLI_AUTH 与最小权限/资源上限。
        redis_svc = services["redis"]
        self.assertEqual(redis_svc.get("user"), "999:1000")
        self.assertIn("MD2WORD_REDIS_MAXMEMORY", redis_svc.get("environment", {}))
        redis_cmd = " ".join(redis_svc["command"])
        self.assertIn("--requirepass", redis_cmd)
        self.assertIn("--maxmemory", redis_cmd)
        self.assertIn("noeviction", redis_cmd)
        redis_hc = " ".join(redis_svc["healthcheck"]["test"])
        self.assertIn("REDISCLI_AUTH=", redis_hc)
        self.assertNotIn(" -a ", redis_hc)
        self.assertEqual(redis_svc.get("cap_drop"), ["ALL"])
        self.assertIn("no-new-privileges:true", redis_svc.get("security_opt", []))
        self.assertIn("mem_limit", redis_svc)
        self.assertIn("pids_limit", redis_svc)

        # 3. MySQL 探活改用 MYSQL_PWD，不在命令行暴露 -p 密码。
        mysql_hc = " ".join(services["mysql"]["healthcheck"]["test"])
        self.assertIn("MYSQL_PWD=", mysql_hc)
        self.assertNotIn("-p$$MYSQL_ROOT_PASSWORD", mysql_hc)

        # 4. pdf-sandbox 强制 Token 与内存配额对齐（2g / 2 并发 / 768 MiB）。
        sandbox_env = services["pdf-sandbox"]["environment"]
        self.assertEqual(str(sandbox_env.get("PDF_SANDBOX_REQUIRE_TOKEN")).lower(), "true")
        self.assertIn(":?", str(sandbox_env.get("PDF_SANDBOX_TOKEN")))
        self.assertIn(":-2", str(sandbox_env.get("PDF_SANDBOX_MAX_CONCURRENCY")))
        self.assertIn(":-805306368", str(sandbox_env.get("POPPLER_LINUX_MAX_MEMORY_BYTES")))
        self.assertIn(":-2g", str(services["pdf-sandbox"].get("mem_limit")))

        # 5. Worker 补齐健康检查、依赖 pdf-sandbox 健康启动且不再挂载 auth_internal_users.json。
        worker_svc = services["worker"]
        self.assertIn("healthcheck", worker_svc)
        self.assertEqual(worker_svc["depends_on"]["pdf-sandbox"]["condition"], "service_healthy")
        self.assertEqual(worker_svc["environment"].get("AUTH_INTERNAL_USERS_FILE"), "")
        self.assertFalse(
            any("auth_internal_users.json" in str(vol) for vol in worker_svc.get("volumes", []))
        )
