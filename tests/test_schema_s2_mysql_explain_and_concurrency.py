"""Schema S2 真实 MySQL 8.4 硬门禁：6 条 EXPLAIN 索引计划、_bin/_ci 大小写隔离、多线程并发与 v1->v2 四阶段演练。"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
import threading
import unittest

import pymysql

from app.core.config import Settings
from app.domains.audit.models import AuditEvent
from app.domains.document_jobs.models import (
    DocumentJobCancellationSettlement,
    DocumentJobRecord,
)
from app.domains.document_jobs.publication import (
    PublicationExpectedSource,
    PublicationRecord,
)
from app.domains.files.models import ACTIVE_DOCUMENT_FILE_STATUSES, DocumentFileRecord
from app.domains.files.result_registration import normalize_expires_at_utc_us
from app.domains.files.retention import DocumentFileRetentionPlanner
from app.infrastructure.persistence.factory import build_persistence_adapters
from app.infrastructure.persistence.mysql.backend import (
    MysqlPersistenceBackend,
    MysqlPersistenceConfig,
)
from app.infrastructure.persistence.mysql.document_jobs import MysqlDocumentJobRepository
from app.infrastructure.persistence.mysql.files import MysqlDocumentFileRepository
from app.infrastructure.persistence.mysql.schema import (
    MYSQL_SCHEMA_BACKFILL_VERSION,
    MYSQL_SCHEMA_VERSION,
)
from scripts.ops import migrate_mysql_schema
from tests.test_document_job_list_query_v2_mysql import _temporary_schema


def _sha(seed: str) -> str:
    return f"sha256:{hashlib.sha256(seed.encode('utf-8')).hexdigest()}"


def _make_file(
    file_id: str,
    *,
    job_id: str | None = None,
    file_type: str = "generated_word",
    size_bytes: int = 256,
    status: str = "uploaded",
    expires_at: datetime | None = None,
    deletion_claim: str | None = None,
    created_at: datetime | None = None,
) -> DocumentFileRecord:
    base_ts = created_at or datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    return DocumentFileRecord(
        id=file_id,
        tenant_id="tenant-1",
        company_id="company-1",
        created_by="user-1",
        job_id=job_id,
        file_type=file_type,
        original_filename=f"{file_id}.bin",
        mime_type="application/octet-stream",
        storage_provider="local_file",
        bucket="",
        object_key=f"document-jobs/tenant-1/{job_id or 'shared'}/{file_type}/{file_id}/data.bin",
        size_bytes=size_bytes,
        checksum_sha256=_sha(file_id),
        status=status,
        expires_at=expires_at,
        deletion_claim=deletion_claim,
        created_at=base_ts,
        updated_at=base_ts,
    )


def _make_job(
    job_id: str,
    *,
    source_file_id: str,
    status: str = "succeeded",
    stage: str = "completed",
    archived_at: datetime | None = None,
    cancellation_settlement: DocumentJobCancellationSettlement | None = None,
    created_at: datetime | None = None,
    result_file_id: str | None = None,
) -> DocumentJobRecord:
    base_ts = created_at or datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    return DocumentJobRecord(
        id=job_id,
        tenant_id="tenant-1",
        company_id="company-1",
        created_by="user-1",
        source_file_id=source_file_id,
        result_file_id=result_file_id,
        template_version_id="default@2",
        mode="en2zh_pdf_to_word",
        status=status,
        stage=stage,
        archived_at=archived_at,
        cancellation_settlement=cancellation_settlement,
        created_at=base_ts,
        updated_at=base_ts,
    )


def _make_publication(pub_id: str, *, job: DocumentJobRecord, src: DocumentFileRecord, res: DocumentFileRecord) -> PublicationRecord:
    now = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)
    return PublicationRecord(
        id=pub_id,
        job_id=job.id,
        tenant_id=job.tenant_id,
        company_id=job.company_id,
        generation=0,
        trace_id=f"trace-{pub_id}",
        source_file_id=src.id,
        source_sha256=src.checksum_sha256,
        result_file_id=res.id,
        result_sha256=res.checksum_sha256,
        request_id=f"req-{pub_id}",
        submission_sha256=_sha(f"sub-{pub_id}"),
        expected_source=PublicationExpectedSource(
            generation=0,
            result_file_id=res.id,
            result_sha256=res.checksum_sha256,
            file_review_source_revision=0,
            receipt_sha256=_sha(f"rcpt-{pub_id}"),
            review_record_id=f"rev-{pub_id}",
            review_sequence=1,
            preview_run_id=f"run-{pub_id}",
            preview_revision=1,
            quality_summary_sha256=_sha(f"qs-{pub_id}"),
        ),
        files=(src, res),
        protected_file_ids=(src.id, res.id),
        review_record_id=f"rev-{pub_id}",
        review_sequence=1,
        published_by="admin",
        published_at=now,
        note="mysql-s2-gate",
        quality={},
        preview={},
        configuration={"declared_resources": {}, "translation": {"batches": []}},
        audit=AuditEvent(
            audit_id=f"aud-{pub_id}",
            action="document_job.publish",
            target_type="document_job",
            target_id=job.id,
            actor_id="admin",
            actor_role="admin",
            trace_id=f"trace-{pub_id}",
        ),
    )


class SchemaS2MysqlExplainAndConcurrencyTests(unittest.TestCase):
    """需显式配置 MD2WORD_TEST_MYSQL=1 与 127.0.0.1 MySQL 8.4 实例方执行；未配置时 SkipTest。"""

    def _connect_factory(self, options: dict, schema: str):
        def _connect():
            return pymysql.connect(**options, database=schema, autocommit=False)

        return _connect

    def _make_config(
        self,
        options: dict,
        schema: str,
        *,
        indexed_reads_v2_enabled: bool = True,
        auto_schema_init: bool = False,
        pool_size: int = 0,
    ) -> MysqlPersistenceConfig:
        return MysqlPersistenceConfig(
            host=options["host"],
            port=options["port"],
            user=options["user"],
            password=options["password"],
            database=schema,
            pool_size=pool_size,
            auto_schema_init=auto_schema_init,
            indexed_reads_v2_enabled=indexed_reads_v2_enabled,
        )

    def test_all_six_explain_plans_and_bin_ci_collation_isolation(self) -> None:
        with _temporary_schema(os.environ) as (options, schema):
            connect = self._connect_factory(options, schema)
            backend = MysqlPersistenceBackend(
                self._make_config(options, schema, indexed_reads_v2_enabled=True, auto_schema_init=True),
                connect_factory=connect,
                initialize=True,
            )
            file_repo = MysqlDocumentFileRepository(backend)
            job_repo = MysqlDocumentJobRepository(backend)
            now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
            now_us = normalize_expires_at_utc_us(now)
            assert now_us is not None

            # 注入高选择性噪声行（每表 400+ 行）+ 少量目标行，防止小表全扫误导优化器。
            with backend.connect() as conn, conn.cursor() as cursor:
                prot_pairs = [(f"noise_prot_{i:04d}", f"pub_noise_{i:04d}") for i in range(400)]
                prot_pairs.extend([
                    ("target_prot_1", "pub_target_1"),
                    ("target_prot_2", "pub_target_2"),
                    ("File_Bin_Case", "pub_case_1"),
                ])
                cursor.executemany(
                    "INSERT INTO document_job_publication_protected_files (file_id, publication_id) "
                    "VALUES (%s, %s)",
                    prot_pairs,
                )

            # 400 条 deleted + 100 条未到期 uploaded + 5 条已到期目标 uploaded + 1 条小写大小写对比行。
            for i in range(400):
                file_repo.create_document_file(
                    _make_file(
                        f"noise_del_{i:04d}",
                        status="deleted",
                        size_bytes=1000,
                        deletion_claim="claim-del",
                        expires_at=None,
                    )
                )
            for i in range(100):
                file_repo.create_document_file(
                    _make_file(
                        f"noise_future_{i:04d}",
                        status="uploaded",
                        size_bytes=500,
                        expires_at=now + timedelta(days=30),
                    )
                )
            for i in range(5):
                file_repo.create_document_file(
                    _make_file(
                        f"target_exp_{i:02d}",
                        status="uploaded",
                        size_bytes=256,
                        expires_at=now - timedelta(days=1),
                    )
                )
            file_repo.create_document_file(
                _make_file(
                    "file_bin_case",
                    status="uploaded",
                    size_bytes=128,
                    expires_at=now - timedelta(days=1),
                )
            )

            # 350 条已归档 succeeded + 50 条已归档 running + 100 条已结算 canceled + 3 条活跃 + 2 条待结算 canceled。
            for i in range(350):
                job_repo.create_document_job(
                    _make_job(
                        f"noise_done_{i:04d}",
                        source_file_id=f"noise_src_{i:04d}",
                        status="succeeded",
                        stage="completed",
                        archived_at=now - timedelta(days=5),
                    )
                )
            for i in range(50):
                job_repo.create_document_job(
                    _make_job(
                        f"noise_arch_run_{i:04d}",
                        source_file_id=f"noise_arun_{i:04d}",
                        status="running",
                        stage="parsing",
                        archived_at=now - timedelta(days=4),
                    )
                )
            for i in range(100):
                job_repo.create_document_job(
                    _make_job(
                        f"noise_settled_{i:04d}",
                        source_file_id=f"noise_csrc_{i:04d}",
                        status="canceled",
                        stage="canceled",
                        cancellation_settlement=DocumentJobCancellationSettlement(
                            state="settled",
                            requested_at=now - timedelta(days=2),
                            settled_at=now - timedelta(days=1),
                        ),
                    )
                )
            for idx, st in enumerate(("pending", "queued", "running")):
                job_repo.create_document_job(
                    _make_job(f"target_active_{idx}", source_file_id=f"target_src_{idx}", status=st, stage="parsing")
                )
            for idx in range(2):
                job_repo.create_document_job(
                    _make_job(
                        f"target_unsettled_{idx}",
                        source_file_id=f"target_usrc_{idx}",
                        status="canceled",
                        stage="canceled",
                        cancellation_settlement=DocumentJobCancellationSettlement(
                            state="pending_settlement",
                            requested_at=now - timedelta(hours=1),
                        ),
                    )
                )

            with backend.connect() as conn, conn.cursor() as cursor:
                cursor.execute(
                    "ANALYZE TABLE document_job_publication_protected_files, document_files, document_jobs"
                )
                cursor.fetchall()

                def _explain(sql: str, params: tuple = ()) -> dict:
                    self.assertNotIn("force index", sql.lower())
                    cursor.execute(f"EXPLAIN {sql}", params)
                    rows = cursor.fetchall()
                    self.assertEqual(len(rows), 1)
                    return rows[0]

                # 1. 单条保护查：type=ref, key=PRIMARY, Using index
                e1 = _explain(
                    "SELECT 1 AS protected FROM document_job_publication_protected_files "
                    "WHERE file_id = %s LIMIT 1",
                    ("target_prot_1",),
                )
                self.assertEqual(e1["type"], "ref")
                self.assertEqual(e1["key"], "PRIMARY")
                self.assertIn("Using index", str(e1.get("Extra") or ""))

                # 2. 批量保护查（>=2 ID）：type=range, key=PRIMARY, Using index
                e2 = _explain(
                    "SELECT DISTINCT file_id FROM document_job_publication_protected_files "
                    "WHERE file_id IN (%s, %s, %s)",
                    ("target_prot_1", "target_prot_2", "missing_prot"),
                )
                self.assertEqual(e2["type"], "range")
                self.assertEqual(e2["key"], "PRIMARY")
                self.assertIn("Using index", str(e2.get("Extra") or ""))

                # 3. 活跃文件字节汇总：key=idx_document_files_status_size, Using index
                active_ph = ", ".join(["%s"] * len(ACTIVE_DOCUMENT_FILE_STATUSES))
                e3 = _explain(
                    "SELECT COALESCE(SUM(CASE WHEN size_bytes > 0 THEN size_bytes ELSE 0 END), 0) AS total_bytes "
                    f"FROM document_files WHERE status IN ({active_ph})",
                    ACTIVE_DOCUMENT_FILE_STATUSES,
                )
                self.assertEqual(e3["key"], "idx_document_files_status_size")
                self.assertIn(e3["type"], ("range", "index"))
                self.assertIn("Using index", str(e3.get("Extra") or ""))

                # 4. 已到期候选查：type=range, key=idx_document_files_status_expires
                e4 = _explain(
                    f"SELECT payload FROM document_files WHERE status IN ({active_ph}) "
                    "AND has_deletion_claim = 0 AND expires_at_utc_us IS NOT NULL AND expires_at_utc_us <= %s",
                    (*ACTIVE_DOCUMENT_FILE_STATUSES, now_us),
                )
                self.assertEqual(e4["type"], "range")
                self.assertEqual(e4["key"], "idx_document_files_status_expires")

                # 5. 共享源文件批查（>=2 ID）：type=range, key=idx_document_jobs_source_file_id
                e5 = _explain(
                    "SELECT payload FROM document_jobs WHERE source_file_id IN (%s, %s) AND job_id != %s",
                    ("target_src_0", "target_src_1", "exclude_job"),
                )
                self.assertEqual(e5["type"], "range")
                self.assertEqual(e5["key"], "idx_document_jobs_source_file_id")

                # 6. 活跃与待结算取消任务双查：
                e6a = _explain(
                    "SELECT job_id, created_at, payload FROM document_jobs "
                    "WHERE archived = 0 AND status IN ('pending', 'queued', 'running')"
                )
                self.assertEqual(e6a["type"], "range")
                self.assertEqual(e6a["key"], "idx_document_jobs_archived_status")

                e6b = _explain(
                    "SELECT job_id, created_at, payload FROM document_jobs "
                    "WHERE status = 'canceled' AND cancellation_settlement_state = 'pending_settlement'"
                )
                self.assertEqual(e6b["type"], "ref")
                self.assertEqual(e6b["key"], "idx_document_jobs_cancel_settlement")

            # 真实 MySQL 8.4 _bin / _ci 隔离核验：无 1267 异常且大小写严格精确。
            self.assertTrue(file_repo.is_document_file_protected("File_Bin_Case"))
            self.assertFalse(file_repo.is_document_file_protected("file_bin_case"))
            counts = file_repo.summarize_document_file_retention_counts()
            self.assertEqual(counts["files_seen"], 506)
            self.assertEqual(counts["already_deleted_files"], 400)
            self.assertEqual(counts["files_with_expires_at"], 106)
            plan = DocumentFileRetentionPlanner(file_repo, retention_days=7).build_plan(now=now)
            self.assertEqual(len(plan.candidates), 6)
            self.assertIn("file_bin_case", [c.file_id for c in plan.candidates])

    def test_concurrent_publish_protection_expiration_and_deletion_no_deadlock(self) -> None:
        with _temporary_schema(os.environ) as (options, schema):
            connect = self._connect_factory(options, schema)
            backend = MysqlPersistenceBackend(
                self._make_config(options, schema, indexed_reads_v2_enabled=True, auto_schema_init=True, pool_size=4),
                connect_factory=connect,
                initialize=True,
            )
            file_repo = MysqlDocumentFileRepository(backend)
            job_repo = MysqlDocumentJobRepository(backend)
            now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)

            targets: list[tuple[DocumentJobRecord, DocumentFileRecord, DocumentFileRecord, PublicationRecord]] = []
            for idx in range(12):
                src = _make_file(f"conc_src_{idx:02d}", file_type="source_pdf", expires_at=now - timedelta(minutes=10))
                res = _make_file(f"conc_res_{idx:02d}", job_id=f"conc_job_{idx:02d}", expires_at=now - timedelta(minutes=10))
                file_repo.create_document_file(src)
                file_repo.create_document_file(res)
                job = _make_job(f"conc_job_{idx:02d}", source_file_id=src.id, result_file_id=res.id)
                job_repo.create_document_job(job)
                pub = _make_publication(f"conc_pub_{idx:02d}", job=job, src=src, res=res)
                targets.append((job, src, res, pub))

            barrier = threading.Barrier(2)
            errors: list[BaseException] = []
            published_res_ids: set[str] = set()

            def _publisher() -> None:
                try:
                    barrier.wait(timeout=10)
                    for job, src, res, pub in targets:
                        # 复用与 publish_document_job 相同的行锁序：先锁 job，再按字典序锁文件，直接使用锁内当前读记录（绝不在锁内重借连接）。
                        published = False
                        with job_repo._locked_job_with_payload(job.id) as (conn, _j, _p):
                            locked_files = {
                                item.id: item
                                for item in job_repo._lock_file_records(conn, sorted([src.id, res.id]))
                            }
                            locked_src = locked_files.get(src.id)
                            locked_res = locked_files.get(res.id)
                            if (
                                locked_src is not None
                                and locked_res is not None
                                and locked_src.status == "uploaded"
                                and locked_res.status == "uploaded"
                                and locked_src.deletion_claim is None
                                and locked_res.deletion_claim is None
                            ):
                                job_repo._insert_publication(conn, pub)
                                published = True
                        if published:
                            published_res_ids.add(res.id)
                except BaseException as exc:
                    errors.append(exc)

            def _cleaner() -> None:
                try:
                    barrier.wait(timeout=10)
                    planner = DocumentFileRetentionPlanner(file_repo, retention_days=7)
                    for idx, (_job, src, res, _pub) in enumerate(targets):
                        fid = res.id
                        _ = file_repo.is_document_file_protected(fid)
                        _ = file_repo.list_protected_file_ids([fid, src.id])
                        _ = job_repo.find_shared_document_file_ids([src, res], exclude_job_id=f"other_del_{idx:02d}")
                        if idx % 3 == 0:
                            planner.mark_expired(now=now)
                        try:
                            file_repo.reserve_document_file_deletion(fid, claim_id=f"claim-{idx}", now=now)
                        except ValueError:
                            # 发布保护或状态冲突属预期并发拒绝，绝不能出现数据库死锁或锁超时。
                            pass
                except BaseException as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=_publisher)
            t2 = threading.Thread(target=_cleaner)
            t1.start()
            t2.start()
            t1.join(timeout=30)
            t2.join(timeout=30)
            backend.close()

            self.assertEqual(errors, [], f"并发发布/清理出现未预期异常（含死锁/锁超时）: {errors}")
            # 任何已发布文件绝不能被并发过期、持有 deletion_claim 或被删。
            check_backend = MysqlPersistenceBackend(
                self._make_config(options, schema, indexed_reads_v2_enabled=True, auto_schema_init=False),
                connect_factory=connect,
                initialize=False,
            )
            check_files = MysqlDocumentFileRepository(check_backend)
            for res_id in published_res_ids:
                self.assertTrue(check_files.is_document_file_protected(res_id))
                rec = check_files.get_document_file(res_id)
                self.assertIsNotNone(rec)
                assert rec is not None
                self.assertEqual(rec.status, "uploaded")
                self.assertIsNone(rec.deletion_claim)
            check_backend.close()

    def test_end_to_end_v1_to_v2_four_phase_rollout(self) -> None:
        with _temporary_schema(os.environ) as (options, schema):
            connect = self._connect_factory(options, schema)
            # 先按 v2 建全库，再将库降级回 v1 形态（删 S2 映射表与 6 列、登记 2026.12.05-v1、注入存量 v1 业务数据）。
            init_backend = MysqlPersistenceBackend(
                self._make_config(options, schema, indexed_reads_v2_enabled=False, auto_schema_init=True),
                connect_factory=connect,
                initialize=True,
            )
            init_backend.close()

            now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
            legacy_src = _make_file("v1_src", file_type="source_pdf", size_bytes=300, expires_at=now - timedelta(days=2))
            legacy_res = _make_file("v1_res", job_id="v1_job", size_bytes=700, expires_at=now - timedelta(days=2))
            legacy_exp = _make_file("v1_exp", size_bytes=400, expires_at=now - timedelta(days=1))
            legacy_job = _make_job(
                "v1_job",
                source_file_id=legacy_src.id,
                result_file_id=legacy_res.id,
                status="canceled",
                stage="canceled",
                cancellation_settlement=DocumentJobCancellationSettlement(
                    state="pending_settlement",
                    requested_at=now - timedelta(hours=2),
                ),
            )
            legacy_pub = _make_publication("v1_pub", job=legacy_job, src=legacy_src, res=legacy_res)

            with connect() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("DROP TABLE document_job_publication_protected_files")
                    cursor.execute("ALTER TABLE document_jobs DROP INDEX idx_document_jobs_source_file_id")
                    cursor.execute("ALTER TABLE document_jobs DROP INDEX idx_document_jobs_cancel_settlement")
                    cursor.execute("ALTER TABLE document_jobs DROP COLUMN source_file_id")
                    cursor.execute("ALTER TABLE document_jobs DROP COLUMN cancellation_settlement_state")
                    cursor.execute("ALTER TABLE document_files DROP INDEX idx_document_files_status_size")
                    cursor.execute("ALTER TABLE document_files DROP INDEX idx_document_files_status_expires")
                    cursor.execute("ALTER TABLE document_files DROP COLUMN status")
                    cursor.execute("ALTER TABLE document_files DROP COLUMN size_bytes")
                    cursor.execute("ALTER TABLE document_files DROP COLUMN expires_at_utc_us")
                    cursor.execute("ALTER TABLE document_files DROP COLUMN has_deletion_claim")
                    cursor.execute("DELETE FROM schema_migrations")
                    cursor.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (%s, %s)",
                        ("2026.12.05-v1", now.isoformat()),
                    )
                    # 按 v1 写形态注入老数据。
                    for f in (legacy_src, legacy_res, legacy_exp):
                        cursor.execute(
                            "INSERT INTO document_files (file_id, payload, created_at, updated_at, job_id, file_type, normalized_object_key) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                            (f.id, f.model_dump_json(), f.created_at.isoformat(), f.updated_at.isoformat(), f.job_id, f.file_type, f.object_key),
                        )
                    cursor.execute(
                        "INSERT INTO document_jobs (job_id, payload, created_at, updated_at, status, archived, mineru_data_id, mineru_batch_id) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (legacy_job.id, legacy_job.model_dump_json(), legacy_job.created_at.isoformat(), legacy_job.updated_at.isoformat(), "canceled", 0, None, None),
                    )
                    cursor.execute(
                        "INSERT INTO document_job_publications (publication_id, job_id, tenant_id, company_id, generation, "
                        "source_file_id, result_file_id, result_sha256, request_id, published_at, protected_file_ids, payload) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (
                            legacy_pub.id, legacy_pub.job_id, legacy_pub.tenant_id, legacy_pub.company_id, legacy_pub.generation,
                            legacy_pub.source_file_id, legacy_pub.result_file_id, legacy_pub.result_sha256, legacy_pub.request_id,
                            legacy_pub.published_at.isoformat(), json.dumps(list(legacy_pub.protected_file_ids)), legacy_pub.model_dump_json(),
                        ),
                    )
                conn.commit()

            base_settings_kwargs = dict(
                _env_file=None,
                app_env="test",
                jobs_repository_backend="mysql",
                jobs_mysql_host=options["host"],
                jobs_mysql_port=options["port"],
                jobs_mysql_user=options["user"],
                jobs_mysql_password=options["password"],
                jobs_mysql_database=schema,
                jobs_mysql_auto_schema_init=False,
            )
            settings_v2_off = Settings(**base_settings_kwargs, jobs_mysql_indexed_reads_v2_enabled=False)
            settings_v2_on = Settings(**base_settings_kwargs, jobs_mysql_indexed_reads_v2_enabled=True)

            # Phase 1: --schema-only（保留旧 v1 行，写 v2 结构版本，绝不写 backfill_verified）。
            out_p1 = io.StringIO()
            with redirect_stdout(out_p1):
                rc1 = migrate_mysql_schema.main(["--schema-only", "--json"], settings=settings_v2_off, connect_factory=connect)
            self.assertEqual(rc1, 0)
            p1_json = json.loads(out_p1.getvalue())
            self.assertTrue(p1_json["version_registered"])
            self.assertFalse(p1_json["backfill_verified_registered"])
            with connect() as conn, conn.cursor() as cursor:
                cursor.execute("SELECT version FROM schema_migrations")
                versions_p1 = {str(r["version"]) for r in cursor.fetchall()}
            self.assertEqual(versions_p1, {"2026.12.05-v1", MYSQL_SCHEMA_VERSION})
            self.assertNotIn(MYSQL_SCHEMA_BACKFILL_VERSION, versions_p1)

            # Phase 2: Dual-Write（开关关）API/Worker 放行，开关开 API/Worker 均阻断。
            adapters_off = build_persistence_adapters(settings_v2_off, mysql_connect_factory=connect, initialize=True)
            adapters_off.document_file_repository.create_document_file(
                _make_file("v2_dual_file", size_bytes=200, expires_at=now - timedelta(hours=1))
            )
            adapters_off.close()
            with self.assertRaisesRegex(RuntimeError, "回填校验里程碑未就绪"):
                build_persistence_adapters(settings_v2_on, mysql_connect_factory=connect, initialize=True)
            with self.assertRaisesRegex(RuntimeError, "回填校验里程碑未就绪"):
                build_persistence_adapters(settings_v2_on, mysql_connect_factory=connect, initialize=False)

            # Phase 3: 在开关为 true 的 Settings 下执行 --backfill-only 不自锁，完成三表回填与零漂移校验并解锁里程碑。
            out_p3 = io.StringIO()
            with redirect_stdout(out_p3):
                rc3 = migrate_mysql_schema.main(
                    ["--backfill-only", "--batch-size", "10", "--json"],
                    settings=settings_v2_on,
                    connect_factory=connect,
                )
            self.assertEqual(rc3, 0)
            p3_json = json.loads(out_p3.getvalue())
            self.assertTrue(p3_json["backfill_verified_registered"])
            self.assertTrue(p3_json["verification"]["ok"])
            with connect() as conn, conn.cursor() as cursor:
                cursor.execute("SELECT version FROM schema_migrations")
                versions_p3 = {str(r["version"]) for r in cursor.fetchall()}
            self.assertEqual(versions_p3, {"2026.12.05-v1", MYSQL_SCHEMA_VERSION, MYSQL_SCHEMA_BACKFILL_VERSION})

            out_check = io.StringIO()
            with redirect_stdout(out_check):
                rc_chk = migrate_mysql_schema.main(
                    ["--check-only", "--verify-backfill", "--json"],
                    settings=settings_v2_on,
                    connect_factory=connect,
                )
            self.assertEqual(rc_chk, 0)

            # Phase 4: 开启读开关，API 与 Worker 均放行，且新旧读结果 100% 等价。
            adapters_on = build_persistence_adapters(settings_v2_on, mysql_connect_factory=connect, initialize=True)
            worker_on = build_persistence_adapters(settings_v2_on, mysql_connect_factory=connect, initialize=False)
            adapters_cmp_off = build_persistence_adapters(settings_v2_off, mysql_connect_factory=connect, initialize=False)
            try:
                self.assertTrue(adapters_on.document_file_repository.is_document_file_protected("v1_res"))
                self.assertEqual(
                    adapters_on.document_file_repository.sum_active_document_file_bytes(),
                    adapters_cmp_off.document_file_repository.sum_active_document_file_bytes(),
                )
                plan_on = DocumentFileRetentionPlanner(adapters_on.document_file_repository, retention_days=7).build_plan(now=now)
                plan_off = DocumentFileRetentionPlanner(adapters_cmp_off.document_file_repository, retention_days=7).build_plan(now=now)
                self.assertEqual(plan_on.totals, plan_off.totals)
                self.assertEqual([c.to_dict() for c in plan_on.candidates], [c.to_dict() for c in plan_off.candidates])
                self.assertEqual(
                    [j.id for j in adapters_on.document_job_repository.list_active_or_unsettled_document_jobs()],
                    [j.id for j in adapters_cmp_off.document_job_repository.list_active_or_unsettled_document_jobs()],
                )
            finally:
                adapters_on.close()
                worker_on.close()
                adapters_cmp_off.close()


if __name__ == "__main__":
    unittest.main()
