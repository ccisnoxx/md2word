from __future__ import annotations

"""Batch 3B 回归测试：覆盖热路径全表扫消除、只读快照去写锁、单次读合并、落盘流式与 S3 客户端复用。"""

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from app.core.config import Settings
from app.domains.audit.models import AuditEvent
from app.domains.document_jobs.execution import DocumentJobExecutionService
from app.domains.document_jobs.models import (
    DocumentJobCancellationSettlement,
    DocumentJobRecord,
    DocumentJobTranslationBatchRecord,
)
from app.domains.document_jobs.new_generation import (
    GENERATION_REQUESTS_ENVELOPE,
    NewGenerationAcceptance,
    NewGenerationLedgerEntry,
    new_generation_request_sha256,
)
from app.domains.document_jobs.preview import DocumentJobPreviewService
from app.domains.document_jobs.preview_state import PreviewClaim, PreviewPolicy
from app.domains.document_jobs.publication import (
    PublicationConflict,
    PublicationExpectedSource,
    PublicationRecord,
    PublicationSubmission,
)
from app.domains.document_jobs.review import ReviewExpectedSource, digest
from app.domains.document_jobs.use_cases.access import DocumentJobAccess
from app.domains.document_jobs.use_cases.lifecycle_commands import DocumentJobLifecycleCommands
from app.domains.files.models import DocumentFileRecord
from app.domains.files.orphan_reconciliation import OrphanCandidate, OrphanReconciliationService
from app.domains.files.quota_policy import FileQuotaPolicyDryRunService
from app.domains.files.retention import DocumentFileRetentionPlanner
from app.domains.files.service import FileUploadService
from app.infrastructure.persistence import (
    build_file_persistence_adapters,
    build_mysql_persistence_adapters,
    build_sqlite_persistence_adapters,
)
from app.infrastructure.persistence.mysql.backend import MysqlPersistenceBackend
from app.infrastructure.persistence.mysql.document_jobs import (
    MysqlDocumentJobRepository,
    MysqlDocumentJobTranslationBatchRepository,
)
from app.services.health_service import HealthService
from app.services.preview.models import PreviewPage, PreviewResult
from app.infrastructure.persistence.mysql import MysqlPersistenceConfig
from tests.test_database_job_repository import (
    _FakeMysqlDatabase,
    _mysql_config,
)


def _sha(text: str) -> str:
    return f"sha256:{hashlib.sha256(text.encode('utf-8')).hexdigest()}"


def _make_file(
    file_id: str,
    *,
    job_id: str | None = "job-1",
    tenant_id: str = "tenant-1",
    company_id: str = "company-1",
    file_type: str = "generated_word",
    storage_provider: str = "local_object",
    bucket: str = "",
    object_key: str | None = None,
    size_bytes: int = 128,
    status: str = "uploaded",
    expires_at: datetime | None = None,
    deletion_claim: str | None = None,
) -> DocumentFileRecord:
    if object_key is None:
        if file_type == "source_pdf":
            object_key = f"document-files/{tenant_id}/{file_id}/source.pdf"
        else:
            object_key = f"document-jobs/{tenant_id}/{job_id or 'shared'}/{file_type}/{file_id}/artifact.bin"
    return DocumentFileRecord(
        id=file_id,
        tenant_id=tenant_id,
        company_id=company_id,
        job_id=job_id,
        file_type=file_type,
        storage_provider=storage_provider,
        bucket=bucket,
        object_key=object_key,
        original_filename=f"{file_id}.bin",
        mime_type="application/octet-stream",
        size_bytes=size_bytes,
        checksum_sha256=_sha(file_id),
        status=status,
        created_by="user-1",
        expires_at=expires_at,
        deletion_claim=deletion_claim,
    )


def _make_job(
    job_id: str,
    *,
    source_file_id: str = "src-1",
    status: str = "queued",
    stage: str = "uploaded",
    archived_at: datetime | None = None,
    deletion_state: str = "active",
    cancellation_settlement: DocumentJobCancellationSettlement | None = None,
    updated_at: datetime | None = None,
    **extra: object,
) -> DocumentJobRecord:
    now = updated_at or datetime.now(timezone.utc)
    return DocumentJobRecord(
        id=job_id,
        tenant_id="tenant-1",
        company_id="company-1",
        created_by="user-1",
        source_file_id=source_file_id,
        template_version_id="default@2",
        mode="en2zh_pdf_to_word",
        status=status,
        stage=stage,
        archived_at=archived_at,
        deletion_state=deletion_state,
        cancellation_settlement=cancellation_settlement,
        created_at=now,
        updated_at=now,
        **extra,
    )


def _insert_raw_publication_sqlite(
    conn: sqlite3.Connection,
    *,
    publication_id: str,
    job_id: str,
    source_file_id: str,
    result_file_id: str,
    protected_file_ids_json: str,
    request_id: str = "req-1",
    generation: int = 0,
    payload: str = "{}",
    populate_mapping: bool = True,
) -> None:
    conn.execute(
        "INSERT INTO document_job_publications "
        "(publication_id, job_id, tenant_id, company_id, generation, source_file_id, result_file_id, "
        "result_sha256, request_id, published_at, protected_file_ids, payload) "
        "VALUES (?, ?, 'tenant-1', 'company-1', ?, ?, ?, ?, ?, '2026-12-05T00:00:00+00:00', ?, ?)",
        (
            publication_id,
            job_id,
            generation,
            source_file_id,
            result_file_id,
            _sha(result_file_id),
            request_id,
            protected_file_ids_json,
            payload,
        ),
    )
    if populate_mapping:
        try:
            parsed = json.loads(protected_file_ids_json)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            pairs = [(fid, publication_id) for fid in dict.fromkeys(parsed) if isinstance(fid, str) and fid]
            if pairs:
                conn.executemany(
                    "INSERT INTO document_job_publication_protected_files (file_id, publication_id) "
                    "VALUES (?, ?) ON CONFLICT(file_id, publication_id) DO NOTHING",
                    pairs,
                )


def _insert_raw_publication_fake_mysql(
    db: _FakeMysqlDatabase,
    *,
    publication_id: str,
    job_id: str,
    source_file_id: str,
    result_file_id: str,
    protected_file_ids_json: str,
    request_id: str = "req-1",
    generation: int = 0,
    payload: str = "{}",
    populate_mapping: bool = True,
) -> None:
    db.document_job_publications[publication_id] = {
        "publication_id": publication_id,
        "job_id": job_id,
        "tenant_id": "tenant-1",
        "company_id": "company-1",
        "generation": generation,
        "source_file_id": source_file_id,
        "result_file_id": result_file_id,
        "result_sha256": _sha(result_file_id),
        "request_id": request_id,
        "published_at": "2026-12-05T00:00:00+00:00",
        "protected_file_ids": protected_file_ids_json,
        "payload": payload,
    }
    if populate_mapping:
        try:
            parsed = json.loads(protected_file_ids_json)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            for fid in dict.fromkeys(parsed):
                if isinstance(fid, str) and fid:
                    db.document_job_publication_protected_files.add((fid, publication_id))


class Batch3BHotpathScanLockOomTests(unittest.TestCase):
    """覆盖 Batch 3B AC-1 至 AC-5 核心契约与边界条件。"""

    def test_quota_short_circuit_and_active_bytes_equivalence_across_backends(self) -> None:
        # 1. 验证三端 sum_active_document_file_bytes 与全局 status != "deleted" 公式 100% 等价。
        for backend_name in ("file", "sqlite", "mysql"):
            with self.subTest(backend=backend_name), TemporaryDirectory() as tmp:
                root = Path(tmp)
                if backend_name == "file":
                    adapters = build_file_persistence_adapters(root / "file")
                elif backend_name == "sqlite":
                    adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
                else:
                    fake_db = _FakeMysqlDatabase()
                    adapters = build_mysql_persistence_adapters(_mysql_config(), connect_factory=fake_db.connect)
                repo = adapters.document_file_repository
                records = [
                    _make_file("f_uploaded", size_bytes=100, status="uploaded"),
                    _make_file("f_expired", size_bytes=200, status="expired"),
                    _make_file("f_pending", size_bytes=300, status="pending_upload"),
                    _make_file("f_claimed", size_bytes=400, status="uploaded", deletion_claim="claim-1"),
                    _make_file("f_zero", size_bytes=0, status="uploaded"),
                    _make_file("f_deleted", size_bytes=9999, status="deleted"),
                ]
                for rec in records:
                    repo.create_document_file(rec)
                expected = sum(max(0, r.size_bytes) for r in repo.list_document_files() if r.status != "deleted")
                self.assertEqual(expected, 1000)
                self.assertEqual(repo.sum_active_document_file_bytes(), expected)

                # 2. evaluate_upload_authorization 在非 ready / kill_switch 下零查库；dry_run / ops_summary 保持真实用量。
                non_enforcing_cases = [
                    ("disabled", dict(files_quota_policy_enabled=False, files_quota_bytes=500)),
                    ("not_configured", dict(files_quota_policy_enabled=True, files_quota_bytes=0)),
                    ("invalid", dict(files_quota_policy_enabled=True, files_quota_bytes=500, files_quota_warning_threshold_ratio=0.9, files_quota_block_threshold_ratio=0.5)),
                    ("dry_run", dict(files_quota_policy_enabled=True, files_quota_policy_dry_run=True, files_quota_bytes=500)),
                    ("kill_switch", dict(files_quota_policy_enabled=True, files_quota_policy_dry_run=False, files_quota_policy_kill_switch=True, files_quota_bytes=500)),
                ]
                for case_name, overrides in non_enforcing_cases:
                    settings = Settings(_env_file=None, data_dir=str(root), **overrides)
                    svc = FileQuotaPolicyDryRunService(settings, repo)
                    with patch.object(repo, "list_document_files", side_effect=AssertionError("不得全表扫")), patch.object(
                        repo, "sum_active_document_file_bytes", side_effect=AssertionError("短路路径不得查库")
                    ):
                        decision = svc.evaluate_upload_authorization(
                            size_bytes=50,
                            file_type="source_pdf",
                            filename="a.pdf",
                            actor_role="operator",
                        )
                    self.assertFalse(decision.blocked, case_name)
                    self.assertIsNone(decision.audit_action, case_name)

                    # dry_run 与 ops_summary 仍须走 sum_active_document_file_bytes 返回真实已用字节；sqlite/mysql 不扫全表。
                    if backend_name in {"sqlite", "mysql"}:
                        with patch.object(repo, "list_document_files", side_effect=AssertionError("不得全表扫")):
                            dry = svc.dry_run(size_bytes=50, file_type="source_pdf", filename="a.pdf")
                            ops = svc.ops_summary(audit_events=[])
                    else:
                        with patch.object(repo, "sum_active_document_file_bytes", wraps=repo.sum_active_document_file_bytes) as sum_spy:
                            dry = svc.dry_run(size_bytes=50, file_type="source_pdf", filename="a.pdf")
                            ops = svc.ops_summary(audit_events=[])
                        self.assertEqual(sum_spy.call_count, 2)
                    self.assertEqual(dry.usage.current_used_size_bytes, 1000, case_name)
                    self.assertEqual(ops.usage.current_used_size_bytes, 1000, case_name)

                # 3. ready 且未开 kill switch 时走数据库端聚合且正确阻断。
                ready_settings = Settings(
                    _env_file=None,
                    data_dir=str(root),
                    files_quota_policy_enabled=True,
                    files_quota_policy_dry_run=False,
                    files_quota_policy_kill_switch=False,
                    files_quota_bytes=1000,
                )
                ready_svc = FileQuotaPolicyDryRunService(ready_settings, repo)
                if backend_name in {"sqlite", "mysql"}:
                    with patch.object(repo, "list_document_files", side_effect=AssertionError("ready 路径不得全表扫")):
                        blocked = ready_svc.evaluate_upload_authorization(
                            size_bytes=10,
                            file_type="source_pdf",
                            filename="b.pdf",
                            actor_role="operator",
                        )
                else:
                    blocked = ready_svc.evaluate_upload_authorization(
                        size_bytes=10,
                        file_type="source_pdf",
                        filename="b.pdf",
                        actor_role="operator",
                    )
                self.assertTrue(blocked.blocked)
                self.assertEqual(blocked.report.usage.current_used_size_bytes, 1000)

    def test_publication_physical_exclusive_s3_narrow_and_local_symlink_protection(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
            repo = adapters.document_file_repository
            sqlite_backend = repo.backend
            settings = Settings(
                _env_file=None,
                data_dir=str(root / "data"),
                jobs_artifact_storage_backend="local_object",
                jobs_artifact_object_store_dir=str(root / "objects"),
            )
            service = FileUploadService(settings, repo)

            # 1. 全 S3 记录走 list_document_files_by_normalized_object_keys(..., include_null_keys=True)，不扫全表。
            s3_a = _make_file("s3_a", storage_provider="s3", bucket="b1")
            s3_other = _make_file("s3_other", storage_provider="s3", bucket="b1")
            repo.create_document_file(s3_a)
            repo.create_document_file(s3_other)
            with patch.object(repo, "list_document_files", side_effect=AssertionError("全 S3 不得全表扫")):
                service.ensure_publication_physical_exclusive((s3_a,))

            # 构造一条历史 normalized_object_key IS NULL 的 S3 同 key 别名（模拟未回填历史表行），验证 include_null_keys=True 必拦截。
            s3_alias = _make_file("s3_alias", storage_provider="s3", bucket="b1", object_key=s3_a.object_key)
            with sqlite_backend.connect() as conn:
                conn.execute(
                    "INSERT INTO document_files (file_id, payload, created_at, updated_at, job_id, file_type, normalized_object_key) "
                    "VALUES (?, ?, ?, ?, ?, ?, NULL)",
                    (s3_alias.id, sqlite_backend.dump_payload(s3_alias), s3_alias.created_at.isoformat(),
                     s3_alias.updated_at.isoformat(), s3_alias.job_id, s3_alias.file_type),
                )
            with patch.object(repo, "list_document_files", side_effect=AssertionError("全 S3 不得全表扫")):
                with self.assertRaises(PublicationConflict):
                    service.ensure_publication_physical_exclusive((s3_a,))

            # 2. 本地存储含不同 object_key 指向同一物理文件的 symlink，必须保留全量 .resolve() 安全防线并拦截。
            local_primary = _make_file("loc_1", storage_provider="local_object")
            local_symlink = _make_file("loc_2", storage_provider="local_object")
            real_file = service.resolve_file_object_path(local_primary)
            real_file.parent.mkdir(parents=True, exist_ok=True)
            real_file.write_bytes(b"real-docx-bytes")
            link_file = service.resolve_file_object_path(local_symlink)
            link_file.parent.mkdir(parents=True, exist_ok=True)
            link_file.symlink_to(real_file)

            repo.create_document_file(local_primary)
            repo.create_document_file(local_symlink)
            with self.assertRaises(PublicationConflict):
                service.ensure_publication_physical_exclusive((local_primary,))

    def test_publish_document_job_uses_indexed_prior_and_null_safe_files(self) -> None:
        for backend_name in ("sqlite", "mysql"):
            with self.subTest(backend=backend_name), TemporaryDirectory() as tmp:
                root = Path(tmp)
                executed_sql: list[str] = []
                if backend_name == "sqlite":
                    adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
                    sqlite_backend = adapters.document_job_repository.backend
                    original_connect = sqlite_backend.connect

                    def traced_connect():
                        ctx = original_connect()

                        class _Wrapped:
                            def __enter__(self_inner):
                                conn = ctx.__enter__()
                                conn.set_trace_callback(lambda s: executed_sql.append(" ".join(s.lower().split())))
                                return conn

                            def __exit__(self_inner, *exc):
                                return ctx.__exit__(*exc)

                        return _Wrapped()

                    sqlite_backend.connect = traced_connect  # type: ignore[method-assign]
                else:
                    fake_db = _FakeMysqlDatabase()
                    adapters = build_mysql_persistence_adapters(_mysql_config(), connect_factory=fake_db.connect)

                file_repo = adapters.document_file_repository
                job_repo = adapters.document_job_repository

                src = _make_file("src_pub", job_id=None, file_type="source_pdf")
                res = _make_file("res_pub", job_id="job_pub", file_type="generated_word")
                file_repo.create_document_file(src)
                file_repo.create_document_file(res)

                job = _make_job(
                    "job_pub",
                    source_file_id=src.id,
                    status="succeeded",
                    stage="completed",
                    result_file_id=res.id,
                )
                job_repo.create_document_job(job)

                # 构造一条同 result_file_id 的已有发布记录，验证两条索引 prior 查询能拦截且零全表扫。
                existing_pub = PublicationRecord(
                    id="pub_existing",
                    job_id="other_job",
                    tenant_id="tenant-1",
                    company_id="company-1",
                    generation=0,
                    trace_id="t1",
                    source_file_id="other_src",
                    source_sha256=_sha("other_src"),
                    result_file_id=res.id,
                    result_sha256=res.checksum_sha256,
                    request_id="req_other",
                    submission_sha256=_sha("sub_other"),
                    expected_source=PublicationExpectedSource(
                        generation=0,
                        result_file_id=res.id,
                        result_sha256=res.checksum_sha256,
                        file_review_source_revision=0,
                        receipt_sha256=_sha("rcpt"),
                        review_record_id="rev_other",
                        review_sequence=1,
                        preview_run_id="run_other",
                        preview_revision=1,
                        quality_summary_sha256=_sha("qs"),
                    ),
                    files=(src, res),
                    protected_file_ids=("other_src", res.id),
                    review_record_id="rev_other",
                    review_sequence=1,
                    published_by="admin",
                    published_at=datetime.now(timezone.utc),
                    note="existing",
                    quality={},
                    preview={},
                    configuration={"declared_resources": {}, "translation": {"batches": []}},
                    audit=AuditEvent(
                        audit_id="aud_other",
                        action="document_job.publish",
                        target_type="document_job",
                        target_id="other_job",
                        actor_id="admin",
                        actor_role="admin",
                        trace_id="t1",
                    ),
                )
                if backend_name == "sqlite":
                    with sqlite_backend.connect() as conn:
                        _insert_raw_publication_sqlite(
                            conn,
                            publication_id=existing_pub.id,
                            job_id=existing_pub.job_id,
                            source_file_id=existing_pub.source_file_id,
                            result_file_id=existing_pub.result_file_id,
                            protected_file_ids_json=json.dumps(existing_pub.protected_file_ids),
                            request_id=existing_pub.request_id,
                            payload=existing_pub.model_dump_json(),
                        )
                else:
                    _insert_raw_publication_fake_mysql(
                        fake_db,
                        publication_id=existing_pub.id,
                        job_id=existing_pub.job_id,
                        source_file_id=existing_pub.source_file_id,
                        result_file_id=existing_pub.result_file_id,
                        protected_file_ids_json=json.dumps(existing_pub.protected_file_ids),
                        request_id=existing_pub.request_id,
                        payload=existing_pub.model_dump_json(),
                    )
                    fake_db.executed_sql.clear()

                executed_sql.clear()
                submission = PublicationSubmission(
                    record=existing_pub.model_copy(
                        update={
                            "id": "pub_new",
                            "job_id": job.id,
                            "source_file_id": src.id,
                            "request_id": "req_new",
                            "protected_file_ids": [src.id, res.id],
                        }
                    ),
                    expected_job_sha256=digest(job.model_dump(mode="json")),
                    files=(src, res),
                )
                with self.assertRaises(PublicationConflict) as ctx:
                    job_repo.publish_document_job(job.id, submission=submission)
                self.assertEqual(ctx.exception.reason_code, "publication_already_exists")

                sql_log = executed_sql if backend_name == "sqlite" else fake_db.executed_sql
                self.assertFalse(any(sql == "select payload from document_job_publications" for sql in sql_log))
                self.assertFalse(any(sql == "select payload from document_files order by file_id" for sql in sql_log))
                self.assertTrue(any("from document_job_publications where job_id =" in sql for sql in sql_log))
                self.assertTrue(any("from document_job_publications where result_file_id =" in sql for sql in sql_log))
                self.assertTrue(any("or normalized_object_key is null" in sql for sql in sql_log))

    def test_is_document_file_protected_special_chars_batch_and_corrupt_json_contract(self) -> None:
        special_ids = [
            "fid!bang",
            "fid%percent",
            "fid_under",
            r"fid\slash",
            'fid"quote',
            "文件_100%!\\中文",
        ]
        # 构造易被未转义通配符误判的干扰 ID（例如 fidXunder 对应 fid_under）。
        decoys = [
            "fidXbang",
            "fidXYZpercent",
            "fidXunder",
            "fid_other",
            "文件X100XYZ中文",
        ]
        for backend_name in ("sqlite", "mysql_v2_off", "mysql_v2_on"):
            with self.subTest(backend=backend_name), TemporaryDirectory() as tmp:
                root = Path(tmp)
                if backend_name == "sqlite":
                    adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
                    sqlite_backend = adapters.document_file_repository.backend
                    with sqlite_backend.connect() as conn:
                        _insert_raw_publication_sqlite(
                            conn,
                            publication_id="pub_special",
                            job_id="job_special",
                            source_file_id="src_plain",
                            result_file_id="res_plain",
                            protected_file_ids_json=json.dumps(["src_plain", "res_plain", *special_ids]),
                        )
                        _insert_raw_publication_sqlite(
                            conn,
                            publication_id="pub_utf8_raw",
                            job_id="job_utf8",
                            source_file_id="src_u",
                            result_file_id="res_u",
                            protected_file_ids_json=json.dumps(["src_u", "res_u", "中文直存_id"], ensure_ascii=False),
                            request_id="req-2",
                        )
                else:
                    fake_db = _FakeMysqlDatabase()
                    base_cfg = _mysql_config()
                    cfg = MysqlPersistenceConfig(
                        host=base_cfg.host,
                        port=base_cfg.port,
                        user=base_cfg.user,
                        password=base_cfg.password,
                        database=base_cfg.database,
                        indexed_reads_v2_enabled=(backend_name == "mysql_v2_on"),
                    )
                    adapters = build_mysql_persistence_adapters(cfg, connect_factory=fake_db.connect)
                    _insert_raw_publication_fake_mysql(
                        fake_db,
                        publication_id="pub_special",
                        job_id="job_special",
                        source_file_id="src_plain",
                        result_file_id="res_plain",
                        protected_file_ids_json=json.dumps(["src_plain", "res_plain", *special_ids]),
                    )
                    _insert_raw_publication_fake_mysql(
                        fake_db,
                        publication_id="pub_utf8_raw",
                        job_id="job_utf8",
                        source_file_id="src_u",
                        result_file_id="res_u",
                        protected_file_ids_json=json.dumps(["src_u", "res_u", "中文直存_id"], ensure_ascii=False),
                        request_id="req-2",
                    )

                file_repo = adapters.document_file_repository
                job_repo = adapters.document_job_repository

                for fid in (*special_ids, "中文直存_id", "src_plain", "res_plain"):
                    self.assertTrue(file_repo.is_document_file_protected(fid), f"{backend_name} 应命中 {fid}")
                    self.assertTrue(job_repo.is_document_file_protected(fid), f"{backend_name} job_repo 应命中 {fid}")
                for decoy in decoys:
                    self.assertFalse(file_repo.is_document_file_protected(decoy), f"{backend_name} 不应误判 {decoy}")
                    self.assertFalse(job_repo.is_document_file_protected(decoy), f"{backend_name} job_repo 不应误判 {decoy}")

                batch_result = file_repo.list_protected_file_ids([*special_ids, *decoys, "中文直存_id"])
                self.assertEqual(batch_result, set(special_ids) | {"中文直存_id"})

                # 损坏的 protected_file_ids 契约双模式验证：
                # - mysql_v2_off（旧读路径）：运行时必执行 json.loads 并抛 JSONDecodeError；
                # - sqlite / mysql_v2_on（S2 纯索引映射表读路径）：热读零 JSON 解析，损坏行由迁移/校验门禁前置阻断。
                if backend_name == "sqlite":
                    with sqlite_backend.connect() as conn:
                        _insert_raw_publication_sqlite(
                            conn,
                            publication_id="pub_broken",
                            job_id="job_broken",
                            source_file_id="src_broken",
                            result_file_id="res_broken",
                            protected_file_ids_json="{broken",
                            request_id="req-3",
                            populate_mapping=False,
                        )
                    self.assertFalse(file_repo.is_document_file_protected("res_broken"))
                    with self.assertRaises(ValueError):
                        sqlite_backend.initialize_schema()
                elif backend_name == "mysql_v2_off":
                    _insert_raw_publication_fake_mysql(
                        fake_db,
                        publication_id="pub_broken",
                        job_id="job_broken",
                        source_file_id="src_broken",
                        result_file_id="res_broken",
                        protected_file_ids_json="{broken",
                        request_id="req-3",
                        populate_mapping=False,
                    )
                    with self.assertRaises(json.JSONDecodeError):
                        file_repo.is_document_file_protected("res_broken")
                    with self.assertRaises(json.JSONDecodeError):
                        file_repo.list_protected_file_ids(["res_broken"])
                else:
                    from app.infrastructure.persistence.mysql.schema import (
                        MysqlIndexBackfillError,
                        backfill_mysql_publication_protected_files,
                        verify_mysql_backfill_zero_drift,
                    )

                    _insert_raw_publication_fake_mysql(
                        fake_db,
                        publication_id="pub_broken",
                        job_id="job_broken",
                        source_file_id="src_broken",
                        result_file_id="res_broken",
                        protected_file_ids_json="{broken",
                        request_id="req-3",
                        populate_mapping=False,
                    )
                    self.assertFalse(file_repo.is_document_file_protected("res_broken"))
                    with self.assertRaises(MysqlIndexBackfillError):
                        backfill_mysql_publication_protected_files(adapters.document_file_repository.backend.connect)
                    drift = verify_mysql_backfill_zero_drift(adapters.document_file_repository.backend.connect)
                    self.assertFalse(drift["ok"])
                    self.assertEqual(drift["publication_corrupt_json"], 1)

    def test_retention_and_job_deletion_avoid_full_scans_and_detect_shared_files(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
            file_repo = adapters.document_file_repository
            job_repo = adapters.document_job_repository
            settings = Settings(_env_file=None, data_dir=str(root / "data"))
            file_service = FileUploadService(settings, file_repo)

            past = datetime.now(timezone.utc) - timedelta(days=10)
            shared_src = _make_file("src_shared_under", job_id=None, file_type="source_pdf", expires_at=past)
            owned_by_other_active = _make_file("f_other_active", job_id="job_other_active", expires_at=past)
            owned_by_deleted = _make_file("f_other_deleted", job_id="job_other_deleted", expires_at=past)
            target_private = _make_file("f_private", job_id="job_target", expires_at=past)
            cross_tenant = _make_file("f_cross_tenant", job_id="job_target", tenant_id="tenant-other", expires_at=past)
            for rec in (shared_src, owned_by_other_active, owned_by_deleted, target_private, cross_tenant):
                file_repo.create_document_file(rec)

            job_target = _make_job("job_target", source_file_id=shared_src.id, status="failed", stage="failed")
            job_other_active = _make_job("job_other_active", source_file_id=shared_src.id, status="succeeded", stage="completed")
            job_other_deleted = _make_job("job_other_deleted", source_file_id=owned_by_deleted.id, status="failed", stage="failed", deletion_state="deleted")
            for job in (job_target, job_other_active, job_other_deleted):
                job_repo.create_document_job(job)

            # 1. Retention planner 走批量 list_protected_file_ids，不逐条调 is_document_file_protected。
            planner = DocumentFileRetentionPlanner(file_repo, retention_days=7)
            with patch.object(file_repo, "is_document_file_protected", side_effect=AssertionError("不得逐条查保护")), patch.object(
                file_repo, "list_protected_file_ids", wraps=file_repo.list_protected_file_ids
            ) as batch_spy:
                plan = planner.build_plan()
            batch_spy.assert_called_once()
            self.assertEqual(plan.totals["candidate_files"], 5)

            # 2. 两步法 find_shared_document_file_ids：准确识别 Step A(file.job_id) 与 Step B(source_file_id)，忽略已删除任务。
            shared_ids = job_repo.find_shared_document_file_ids(
                [shared_src, owned_by_other_active, owned_by_deleted, target_private],
                exclude_job_id="job_target",
            )
            self.assertEqual(shared_ids, {shared_src.id, owned_by_other_active.id})

            # 3. 任务删除计划全程零 list_document_files / list_document_jobs 全表扫，且过滤掉跨租户文件。
            access = DocumentJobAccess(
                job_repository=job_repo,
                file_repository=file_repo,
                file_upload_service=file_service,
            )
            lifecycle = DocumentJobLifecycleCommands(
                job_repository=job_repo,
                file_upload_service=file_service,
                events=Mock(),
                access=access,
                read_model=Mock(),
            )
            with patch.object(file_repo, "list_document_files", side_effect=AssertionError("不得全表扫 document_files")), patch.object(
                job_repo, "list_document_jobs", side_effect=AssertionError("不得全表扫 document_jobs")
            ):
                plan_files = lifecycle._build_delete_plan_files(job_target)
            by_id = {item.file_id: item for item in plan_files}
            self.assertEqual(set(by_id), {shared_src.id, target_private.id})
            self.assertEqual(by_id[shared_src.id].keep_category, "shared_resource")
            self.assertEqual(by_id[target_private.id].action, "delete")

    def test_list_active_or_unsettled_jobs_preserves_pending_and_archived_unsettled_excludes_settled(self) -> None:
        now = datetime.now(timezone.utc)
        old = now - timedelta(minutes=30)
        for backend_name in ("file", "sqlite", "mysql"):
            with self.subTest(backend=backend_name), TemporaryDirectory() as tmp:
                root = Path(tmp)
                if backend_name == "file":
                    adapters = build_file_persistence_adapters(root / "file")
                elif backend_name == "sqlite":
                    adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
                else:
                    fake_db = _FakeMysqlDatabase()
                    adapters = build_mysql_persistence_adapters(_mysql_config(), connect_factory=fake_db.connect)
                job_repo = adapters.document_job_repository

                jobs = [
                    _make_job("j_pending", status="pending", stage="uploaded", updated_at=old),
                    _make_job("j_queued", status="queued", stage="uploaded", updated_at=old),
                    _make_job("j_running", status="running", stage="parsing", updated_at=old),
                    _make_job("j_archived_running", status="running", stage="parsing", archived_at=old, updated_at=old),
                    _make_job(
                        "j_canceled_unsettled",
                        status="canceled",
                        stage="canceled",
                        cancellation_settlement=DocumentJobCancellationSettlement(
                            state="pending_settlement",
                            external_work_may_continue=True,
                            requested_at=old,
                        ),
                    ),
                    _make_job(
                        "j_archived_canceled_unsettled",
                        status="canceled",
                        stage="canceled",
                        archived_at=old,
                        cancellation_settlement=DocumentJobCancellationSettlement(
                            state="pending_settlement",
                            external_work_may_continue=True,
                            requested_at=old,
                        ),
                    ),
                    _make_job(
                        "j_canceled_settled",
                        status="canceled",
                        stage="canceled",
                        cancellation_settlement=DocumentJobCancellationSettlement(
                            state="settled",
                            external_work_may_continue=False,
                            requested_at=old,
                            settled_at=now,
                        ),
                    ),
                    _make_job("j_succeeded", status="succeeded", stage="completed"),
                ]
                for job in jobs:
                    job_repo.create_document_job(job)

                selected_ids = {job.id for job in job_repo.list_active_or_unsettled_document_jobs()}
                self.assertEqual(
                    selected_ids,
                    {
                        "j_pending",
                        "j_queued",
                        "j_running",
                        "j_canceled_unsettled",
                        "j_archived_canceled_unsettled",
                    },
                )
                if backend_name == "sqlite":
                    with job_repo.backend.connect() as conn:
                        plan_rows = conn.execute(
                            "EXPLAIN QUERY PLAN SELECT payload FROM document_jobs "
                            "WHERE (archived = 0 AND status IN ('pending', 'queued', 'running')) "
                            "OR (archived IN (0, 1) AND status = 'canceled' AND payload LIKE '%pending_settlement%') "
                            "ORDER BY created_at, job_id"
                        ).fetchall()
                    plan_text = " | ".join(str(row["detail"]) for row in plan_rows)
                    self.assertIn("idx_document_jobs_archived_status", plan_text)
                    self.assertNotIn("SCAN document_jobs", plan_text)

                # HealthService 直接消费 list_active_or_unsettled_document_jobs，同时统计未归档与已归档待结算取消任务。
                health = HealthService(
                    Settings(_env_file=None, data_dir=str(root / "data")),
                    mineru_config_service=Mock(),
                    document_job_repository=job_repo,
                )
                if backend_name in {"sqlite", "mysql"}:
                    with patch.object(job_repo, "list_document_jobs", side_effect=AssertionError("健康检查不得扫全表")):
                        obs = health._build_document_job_observation()
                else:
                    with patch.object(
                        job_repo,
                        "list_active_or_unsettled_document_jobs",
                        wraps=job_repo.list_active_or_unsettled_document_jobs,
                    ) as narrow_spy:
                        obs = health._build_document_job_observation()
                    narrow_spy.assert_called_once()
                self.assertEqual(obs["stale_count"], 3)
                self.assertEqual(obs["canceled_unsettled_count"], 2)

    def test_orphan_reconciliation_and_mineru_raw_lookup_avoid_full_file_scan(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
            file_repo = adapters.document_file_repository
            job_repo = adapters.document_job_repository
            sqlite_backend = file_repo.backend
            settings = Settings(
                _env_file=None,
                data_dir=str(root / "data"),
                jobs_artifact_storage_backend="local_object",
                jobs_artifact_object_store_dir=str(root / "objects"),
            )
            file_service = FileUploadService(settings, file_repo)

            # 1. orphan_reconciliation 单条复检走 list_document_files_by_normalized_object_keys(..., include_null_keys=True)。
            existing = _make_file("f_orphan_race", storage_provider="local_object")
            file_repo.create_document_file(existing)
            with sqlite_backend.connect() as conn:
                conn.execute("UPDATE document_files SET normalized_object_key = NULL WHERE file_id = ?", (existing.id,))

            orphan_service = OrphanReconciliationService(
                settings=settings,
                job_repository=job_repo,
                file_repository=file_repo,
                file_service=file_service,
            )
            candidate = OrphanCandidate(
                category="storage_object_without_metadata",
                candidate_id="cand-1",
                storage_provider="local_object",
                object_key=existing.object_key,
            )
            with patch.object(file_repo, "list_document_files", side_effect=AssertionError("孤儿复检不得全表扫")):
                item = orphan_service._reconcile_storage_object_without_metadata(
                    candidate,
                    now=datetime.now(timezone.utc),
                    grace_seconds=0,
                )
            self.assertEqual(item.outcome, "skipped_metadata_appeared")
            self.assertEqual(item.file_id, existing.id)

            # 2. execution._get_mineru_raw_result_file 走 list_document_files_for_job(..., file_types=("mineru_raw_result",))。
            raw_old = _make_file("raw_1", job_id="job_mineru", file_type="mineru_raw_result", status="uploaded")
            raw_new = _make_file("raw_2", job_id="job_mineru", file_type="mineru_raw_result", status="uploaded")
            file_repo.create_document_file(raw_old)
            file_repo.create_document_file(raw_new)
            job = _make_job("job_mineru", status="running", stage="ir_converting")
            exec_service = DocumentJobExecutionService(
                settings=settings,
                job_repository=job_repo,
                event_repository=adapters.document_job_event_repository,
                callback_message_store=adapters.document_job_callback_message_store,
                translation_batch_repository=adapters.document_job_translation_batch_repository,
                file_repository=file_repo,
                file_service=file_service,
                document_ir_service=Mock(),
                template_read_service=Mock(),
                word_renderer=Mock(),
                mineru_config_resolver=Mock(),
            )
            with patch.object(file_repo, "list_document_files", side_effect=AssertionError("MinerU 原始文件查找不得全表扫")):
                found = exec_service._get_mineru_raw_result_file(job)
            self.assertEqual(found.id, raw_new.id)

    def test_mysql_readonly_batch_snapshot_and_locate_job_id_and_write_job_single_select(self) -> None:
        # 1. MySQL get_translation_batch_snapshot 使用 RR + READ ONLY 一致快照且零 FOR UPDATE；_locate_batch_job_id 仅查 job_id。
        fake_db = _FakeMysqlDatabase()
        backend = MysqlPersistenceBackend(_mysql_config(), initialize=False, connect_factory=fake_db.connect)
        job_repo = MysqlDocumentJobRepository(backend)
        batch_repo = MysqlDocumentJobTranslationBatchRepository(backend)

        job = _make_job("job_snap", status="running", stage="translating")
        job_repo.create_document_job(job)
        batch = DocumentJobTranslationBatchRecord(
            id="job_snap_retry0_translation_batch_0001",
            job_id=job.id,
            job_retry_count=0,
            generation=0,
            root_batch_id="job_snap_retry0_translation_batch_0001",
            page_start=1,
            page_end=1,
            item_ids=["p1"],
            item_count=1,
            char_count=5,
            source_document_ir_file_id="src-ir",
            language_pair="en2zh",
        )
        with backend.connect() as conn:
            batch_repo._insert_record(conn, batch)

        fake_db.executed_sql.clear()
        snap_job, snap_batches = batch_repo.get_translation_batch_snapshot(job.id, generation=0)
        self.assertEqual(snap_job.id, job.id)
        self.assertEqual([b.id for b in snap_batches], [batch.id])
        self.assertGreaterEqual(len(fake_db.executed_sql), 4)
        self.assertEqual(fake_db.executed_sql[0], "set transaction isolation level repeatable read")
        self.assertEqual(fake_db.executed_sql[1], "start transaction with consistent snapshot, read only")
        self.assertFalse(any("for update" in sql for sql in fake_db.executed_sql))

        fake_db.executed_sql.clear()
        located = batch_repo._locate_batch_job_id(batch.id)
        self.assertEqual(located, job.id)
        self.assertEqual(
            fake_db.executed_sql,
            ["select job_id from document_job_translation_batches where batch_id = %s"],
        )

        # 2. MySQL & SQLite 锁内更新仅执行 1 次 SELECT payload（零二次 SELECT），且完整保留私有账本与未知顶层键。
        now_dt = datetime.now(timezone.utc)
        req_keep_id = "11111111-1111-4111-8111-111111111111"
        expected_src = ReviewExpectedSource(
            generation=0,
            result_file_id="res-0",
            result_sha256=_sha("res-0"),
            file_review_source_revision=0,
            receipt_sha256=_sha("rcpt-0"),
        )
        ledger_entry = NewGenerationLedgerEntry(
            acceptance=NewGenerationAcceptance(
                request_id=req_keep_id,
                job_id="job_write_once",
                tenant_id="tenant-1",
                company_id="company-1",
                actor_id="user-1",
                note="keep-ledger",
                submission_sha256=new_generation_request_sha256(
                    job_id="job_write_once",
                    actor_id="user-1",
                    expected_source=expected_src,
                    note="keep-ledger",
                ),
                expected_source=expected_src,
                request_snapshot_sha256=_sha("snap"),
                accepted_generation=1,
                accepted_at=now_dt,
                audit_id="aud_keep",
            ),
            audit=AuditEvent(
                audit_id="aud_keep",
                action="document_job.new_generation.accepted",
                target_type="document_job",
                target_id="job_write_once",
                actor_id="user-1",
                actor_role="operator",
                trace_id="trace-keep",
            ),
        )
        custom_envelope = {req_keep_id: ledger_entry.model_dump(mode="json")}

        # MySQL 单次 SELECT 验证
        job_m = _make_job("job_write_once", status="queued", stage="uploaded", retry_count=1)
        job_repo.create_document_job(job_m)
        raw_m = json.loads(fake_db.document_jobs[job_m.id]["payload"])
        raw_m[GENERATION_REQUESTS_ENVELOPE] = custom_envelope
        raw_m["_legacy_unknown_top_key"] = {"keep": True}
        fake_db.document_jobs[job_m.id]["payload"] = json.dumps(raw_m, ensure_ascii=False)

        fake_db.executed_sql.clear()
        job_repo.update_document_job(job_m.id, error_message="updated-mysql")
        select_payload_count = sum(
            1 for sql in fake_db.executed_sql if sql.startswith("select payload from document_jobs where job_id")
        )
        self.assertEqual(select_payload_count, 1)
        persisted_m = json.loads(fake_db.document_jobs[job_m.id]["payload"])
        self.assertEqual(persisted_m["_legacy_unknown_top_key"], {"keep": True})
        self.assertIn(req_keep_id, persisted_m[GENERATION_REQUESTS_ENVELOPE])

        # SQLite 单次 SELECT 验证
        with TemporaryDirectory() as tmp:
            sqlite_adapters = build_sqlite_persistence_adapters(Path(tmp) / "meta.sqlite3")
            sqlite_repo = sqlite_adapters.document_job_repository
            sqlite_backend = sqlite_repo.backend
            sqlite_repo.create_document_job(job_m)
            with sqlite_backend.connect() as conn:
                raw_s = json.loads(
                    conn.execute("SELECT payload FROM document_jobs WHERE job_id = ?", (job_m.id,)).fetchone()["payload"]
                )
                raw_s[GENERATION_REQUESTS_ENVELOPE] = custom_envelope
                raw_s["_legacy_unknown_top_key"] = {"keep": True}
                conn.execute(
                    "UPDATE document_jobs SET payload = ? WHERE job_id = ?",
                    (json.dumps(raw_s, ensure_ascii=False), job_m.id),
                )

            traced_sql: list[str] = []
            orig_connect = sqlite_backend.connect

            def traced_sqlite_connect():
                ctx = orig_connect()

                class _Wrapped:
                    def __enter__(self_inner):
                        conn = ctx.__enter__()
                        conn.set_trace_callback(lambda s: traced_sql.append(" ".join(s.lower().split())))
                        return conn

                    def __exit__(self_inner, *exc):
                        return ctx.__exit__(*exc)

                return _Wrapped()

            sqlite_backend.connect = traced_sqlite_connect  # type: ignore[method-assign]
            sqlite_repo.update_document_job_if_current(
                job_m.id,
                allowed_statuses={"queued"},
                allowed_stages={"uploaded"},
                status="running",
                stage="parsing",
            )
            sqlite_select_count = sum(
                1 for sql in traced_sql if sql.startswith("select payload from document_jobs where job_id")
            )
            self.assertEqual(sqlite_select_count, 1)
            with orig_connect() as conn:
                persisted_s = json.loads(
                    conn.execute("SELECT payload FROM document_jobs WHERE job_id = ?", (job_m.id,)).fetchone()["payload"]
                )
            self.assertEqual(persisted_s["_legacy_unknown_top_key"], {"keep": True})
            self.assertIn(req_keep_id, persisted_s[GENERATION_REQUESTS_ENVELOPE])

    def test_register_image_assets_archive_streams_from_tmp_dir_and_cleans_up(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            tmp_dir = root / "custom_tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
            settings = Settings(
                _env_file=None,
                data_dir=str(root / "data"),
                jobs_artifact_storage_backend="local_object",
                jobs_artifact_object_store_dir=str(root / "objects"),
            )
            file_service = FileUploadService(settings, adapters.document_file_repository)
            exec_service = DocumentJobExecutionService(
                settings=settings,
                job_repository=adapters.document_job_repository,
                event_repository=adapters.document_job_event_repository,
                callback_message_store=adapters.document_job_callback_message_store,
                translation_batch_repository=adapters.document_job_translation_batch_repository,
                file_repository=adapters.document_file_repository,
                file_service=file_service,
                document_ir_service=Mock(),
                template_read_service=Mock(),
                word_renderer=Mock(),
                mineru_config_resolver=Mock(),
            )
            job = _make_job("job_img_zip", status="running", stage="ir_converting")
            raw_file = _make_file("raw_zip", job_id=job.id, file_type="mineru_raw_result")
            image_assets = [
                SimpleNamespace(
                    asset_id="img1",
                    block_id="b1",
                    source_path="images/1.png",
                    stored_name="1.png",
                    mime_type="image/png",
                    content=b"\x89PNG\r\n\x1a\nfake-image-payload",
                )
            ]
            seen_source_paths: list[Path] = []
            real_register = file_service.register_generated_content

            def spy_register(**kwargs):
                self.assertIn("source_path", kwargs)
                self.assertIsNone(kwargs.get("content"))
                source_path = kwargs["source_path"]
                self.assertIsInstance(source_path, Path)
                self.assertEqual(source_path.parent.parent, tmp_dir)
                self.assertTrue(source_path.parent.name.startswith("md2word-img-archive-"))
                seen_source_paths.append(source_path)
                return real_register(**kwargs)

            with patch.object(Settings, "tmp_dir", new=tmp_dir), patch.object(
                file_service, "register_generated_content", side_effect=spy_register
            ):
                archived_file = exec_service._register_image_assets_archive(
                    job,
                    raw_file=raw_file,
                    image_assets=image_assets,
                    image_file_ids=["img_file_1"],
                )

            assert archived_file is not None
            self.assertEqual(len(seen_source_paths), 1)
            self.assertFalse(seen_source_paths[0].exists(), "临时 ZIP 必须在登记后自动清理")
            self.assertEqual(list(tmp_dir.iterdir()), [], "临时目录必须清空无残留")

            stored_path = file_service.resolve_file_object_path(archived_file)
            with zipfile.ZipFile(stored_path, "r") as zf:
                names = set(zf.namelist())
                self.assertEqual(names, {"manifest.json", "images/img1_1.png"})
                self.assertEqual(zf.read("images/img1_1.png"), b"\x89PNG\r\n\x1a\nfake-image-payload")

    def test_preview_uses_digest_verify_at_registration_and_completion_only(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(_env_file=None, data_dir=str(root / "data"))
            now = datetime.now(timezone.utc)
            policy = PreviewPolicy(backend="sandboxed", render_pages=True, profile_id="p1", profile_sha256=_sha("p1"))
            docx_file = _make_file("docx_1", job_id="job_prev", file_type="generated_word", size_bytes=16, expires_at=now + timedelta(days=1))
            run = SimpleNamespace(
                run_id="run-1",
                attempt_count=1,
                status="running",
                retryable=False,
                run_deadline_at=now + timedelta(minutes=5),
                lease_expires_at=now + timedelta(minutes=5),
                started_at=now,
                manifest_file_id=None,
            )
            state = SimpleNamespace(
                revision=1,
                source_generation=0,
                source_result_file_id=docx_file.id,
                source_docx_sha256=docx_file.checksum_sha256,
                profile_id=policy.profile_id,
                profile_sha256=policy.profile_sha256,
                current_request_key="req-1",
                runs_by_request_key={},
                current_run=run,
            )
            job = _make_job(
                "job_prev",
                status="succeeded",
                stage="completed",
                result_file_id=docx_file.id,
                request_snapshot={"word_preview": policy.model_dump(mode="json")},
            )
            job_with_state = SimpleNamespace(
                **job.model_dump(mode="python", exclude={"word_preview_state", "prepared_result"}),
                word_preview_state=state,
                prepared_result=SimpleNamespace(file=docx_file),
            )
            finished_run = SimpleNamespace(run_id="run-1", retryable=False, status="succeeded")
            finished_job = SimpleNamespace(
                **job.model_dump(mode="python", exclude={"word_preview_state"}),
                word_preview_state=SimpleNamespace(current_run=finished_run),
            )

            job_repo = Mock()
            job_repo.get_document_job.return_value = job
            job_repo.claim_document_job_preview.return_value = PreviewClaim(
                disposition="claimed",
                job=job_with_state,
                run=run,
                lease_token="lease-1",
            )
            job_repo.begin_document_job_preview_registration.return_value = job_with_state
            job_repo.finish_document_job_preview.return_value = finished_job

            pdf_file = _make_file("pdf_1", job_id="job_prev", file_type="word_preview_pdf", size_bytes=5)
            page_file = _make_file("page_1", job_id="job_prev", file_type="word_preview_page", size_bytes=5)
            manifest_file = _make_file("man_1", job_id="job_prev", file_type="word_preview_manifest", size_bytes=5)

            preview_output = PreviewResult(
                provider_id="prov",
                provider_version="1.0",
                profile_sha256=policy.profile_sha256,
                page_count=1,
                pdf=b"%PDF-1.4\n%%EOF",
                pages=(PreviewPage(page_index=0, width=100, height=100, content=b"\x89PNG\r\n\x1a\n"),),
            )
            provider = Mock()
            provider.render.return_value = preview_output

            svc = DocumentJobPreviewService(
                settings=settings,
                job_repository=job_repo,
                event_repository=Mock(),
                file_repository=Mock(),
                file_service=Mock(),
                provider=provider,
            )

            with patch.object(svc, "_source", return_value=(docx_file, b"PK\x03\x04fake-docx")), patch.object(
                svc, "_register", side_effect=[pdf_file, page_file, manifest_file]
            ), patch.object(svc, "_event"), patch(
                "app.domains.document_jobs.preview.validate_docx"
            ), patch(
                "app.domains.document_jobs.preview.validate_result"
            ), patch(
                "app.domains.document_jobs.preview.mapping_source", return_value=(None, None, None)
            ), patch(
                "app.domains.document_jobs.preview.mapping_binding", return_value=SimpleNamespace()
            ), patch(
                "app.domains.document_jobs.preview.build_page_mapping", return_value={"status": "ok"}
            ), patch(
                "app.domains.document_jobs.preview.artifact_evidence", return_value=([manifest_file], {})
            ) as mock_artifact_evidence, patch(
                "app.domains.document_jobs.preview.observe_current_preview",
                return_value=SimpleNamespace(available=True),
            ) as mock_observe:
                final_job, ok, _ = svc._run(
                    job,
                    request_key="req-1",
                    requested_by="user-1",
                    reason="initial",
                    independent=False,
                    resume=False,
                    trace_id="t-prev",
                )

            self.assertTrue(ok)
            self.assertIs(final_job, finished_job)
            mock_artifact_evidence.assert_called_once()
            self.assertEqual(mock_artifact_evidence.call_args.kwargs.get("verify_page_images"), False)
            self.assertEqual(mock_artifact_evidence.call_args.kwargs.get("verify_artifact_digests"), True)
            mock_observe.assert_called_once()
            self.assertEqual(mock_observe.call_args.kwargs.get("verify_page_images"), False)
            self.assertEqual(mock_observe.call_args.kwargs.get("verify_artifact_digests"), True)

    def test_s3_client_instance_cache_fork_isolation_and_streaming_body_close(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
            settings_a = Settings(
                _env_file=None,
                data_dir=str(root / "data"),
                jobs_artifact_storage_backend="s3",
                jobs_artifact_s3_bucket="bucket-1",
                jobs_artifact_s3_endpoint_url="https://s3.example.test",
                jobs_artifact_s3_region="us-east-1",
                jobs_artifact_s3_access_key_id="ak-1",
                jobs_artifact_s3_secret_access_key="sk-1",
            )
            service_a = FileUploadService(settings_a, adapters.document_file_repository)
            service_b = FileUploadService(settings_a.model_copy(), adapters.document_file_repository)

            created_clients: list[object] = []

            def fake_boto3_client(service_name: str, **kwargs):
                client = SimpleNamespace(service_name=service_name, kwargs=kwargs, seq=len(created_clients))
                created_clients.append(client)
                return client

            fake_boto3 = SimpleNamespace(client=fake_boto3_client)
            with patch.dict("sys.modules", {"boto3": fake_boto3}):
                c1 = service_a._s3_client()
                c2 = service_a._s3_client()
                self.assertIs(c1, c2, "同实例同 PID 同配置应复用 S3 client")
                self.assertEqual(len(created_clients), 1)

                # 不同实例之间完全隔离，不串扰单测或配置。
                cb = service_b._s3_client()
                self.assertIsNot(c1, cb)
                self.assertEqual(len(created_clients), 2)

                # fork 后 PID 变化必须自动重建 client。
                with patch("app.domains.files.service.os.getpid", return_value=999999):
                    c_forked = service_a._s3_client()
                self.assertIsNot(c1, c_forked)
                self.assertEqual(len(created_clients), 3)

                # 密钥变化必须失效重建。
                service_a.settings.jobs_artifact_s3_secret_access_key = "sk-rotated"
                c_rotated = service_a._s3_client()
                self.assertIsNot(c_forked, c_rotated)
                self.assertEqual(len(created_clients), 4)

            # read_file_content 在正常路径和异常路径都必须调用 body.close() 归还连接。
            s3_record = _make_file("s3_read_1", storage_provider="s3", bucket="bucket-1", object_key="k/1.bin")
            ok_body = Mock()
            ok_body.read.return_value = b"hello-s3"
            fake_s3 = Mock()
            fake_s3.get_object.return_value = {"Body": ok_body}
            with patch.object(service_a, "_s3_client", return_value=fake_s3):
                self.assertEqual(service_a.read_file_content(s3_record), b"hello-s3")
            ok_body.close.assert_called_once()

            err_body = Mock()
            err_body.read.side_effect = OSError("stream read reset")
            fake_s3.get_object.return_value = {"Body": err_body}
            with patch.object(service_a, "_s3_client", return_value=fake_s3):
                with self.assertRaises(OSError):
                    service_a.read_file_content(s3_record)
            err_body.close.assert_called_once()

    def test_use_batch_lookup_and_supports_keyword_argument_handle_slots_mocks_and_overrides(self) -> None:
        from unittest.mock import MagicMock
        from app.domains.files.result_registration import supports_keyword_argument, use_batch_lookup

        # 1. supports_keyword_argument 必须排除仅位置参数。
        def pos_only(include_null_keys: bool, /):
            return include_null_keys

        def kw_allowed(keys, *, include_null_keys: bool = False):
            return keys, include_null_keys

        self.assertFalse(supports_keyword_argument(pos_only, "include_null_keys"))
        self.assertTrue(supports_keyword_argument(kw_allowed, "include_null_keys"))

        # 2. __slots__ 对象不因 vars() 抛 TypeError；仅配置单条方法的 Mock/MagicMock 必须回退单条路径防 fail-open。
        class SlottedService:
            __slots__ = ()

            def is_publication_retained(self, record):
                return False

            def list_publication_retained_file_ids(self, records):
                return set()

        self.assertTrue(
            use_batch_lookup(
                SlottedService(),
                single_method="is_publication_retained",
                batch_method="list_publication_retained_file_ids",
            )
        )

        magic_repo = MagicMock()
        magic_repo.is_document_file_protected.return_value = True
        self.assertFalse(
            use_batch_lookup(
                magic_repo,
                single_method="is_document_file_protected",
                batch_method="list_protected_file_ids",
            )
        )

        class BaseRepo:
            def is_document_file_protected(self, file_id: str) -> bool:
                return False

            def list_protected_file_ids(self, file_ids):
                return set()

        class SubRepo(BaseRepo):
            def is_document_file_protected(self, file_id: str) -> bool:
                return True

        self.assertFalse(
            use_batch_lookup(
                SubRepo(),
                single_method="is_document_file_protected",
                batch_method="list_protected_file_ids",
            )
        )
        with patch.object(BaseRepo, "is_document_file_protected", return_value=True):
            self.assertFalse(
                use_batch_lookup(
                    BaseRepo(),
                    single_method="is_document_file_protected",
                    batch_method="list_protected_file_ids",
                )
            )


if __name__ == "__main__":
    unittest.main()
