"""Schema S2 纯索引读路径三后端等价性、时区微秒、大小写敏感保护与保留期保序回归测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import get_args
import unittest
from unittest.mock import patch

from app.domains.audit.models import AuditEvent
from app.domains.document_jobs.models import (
    DocumentJobCancellationSettlement,
    DocumentJobRecord,
)
from app.domains.document_jobs.publication import (
    PUBLICATION_ENVELOPE,
    PublicationExpectedSource,
    PublicationRecord,
)
from app.domains.files.models import (
    ACTIVE_DOCUMENT_FILE_STATUSES,
    DocumentFileRecord,
    DocumentFileStatus,
)
from app.domains.files.result_registration import normalize_expires_at_utc_us
from app.domains.files.retention import DocumentFileRetentionPlanner
from app.infrastructure.persistence import (
    build_file_persistence_adapters,
    build_mysql_persistence_adapters,
    build_sqlite_persistence_adapters,
)
from app.infrastructure.persistence.mysql import MysqlPersistenceConfig
from tests.test_database_job_repository import _FakeMysqlDatabase


_TZ_SHANGHAI = timezone(timedelta(hours=8))
_TZ_NEW_YORK = timezone(timedelta(hours=-5))


def _sha(seed: str) -> str:
    return f"sha256:{hashlib.sha256(seed.encode('utf-8')).hexdigest()}"


def _make_file(
    file_id: str,
    *,
    job_id: str | None = None,
    file_type: str = "generated_word",
    storage_provider: str = "local_file",
    size_bytes: int = 1024,
    status: str = "uploaded",
    expires_at: datetime | None = None,
    deletion_claim: str | None = None,
    created_at: datetime | None = None,
) -> DocumentFileRecord:
    base_created = created_at or datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    return DocumentFileRecord(
        id=file_id,
        tenant_id="tenant-1",
        company_id="company-1",
        created_by="user-1",
        job_id=job_id,
        file_type=file_type,
        original_filename=f"{file_id}.bin",
        mime_type="application/octet-stream",
        storage_provider=storage_provider,
        bucket="bucket-1" if storage_provider == "s3" else "",
        object_key=f"document-jobs/tenant-1/{job_id or 'shared'}/{file_type}/{file_id}/data.bin",
        size_bytes=size_bytes,
        checksum_sha256=_sha(file_id),
        status=status,
        expires_at=expires_at,
        deletion_claim=deletion_claim,
        created_at=base_created,
        updated_at=base_created,
    )


def _make_job(
    job_id: str,
    *,
    source_file_id: str,
    status: str = "running",
    stage: str = "parsing",
    archived_at: datetime | None = None,
    deletion_state: str = "active",
    cancellation_settlement: DocumentJobCancellationSettlement | None = None,
    created_at: datetime | None = None,
    result_file_id: str | None = None,
) -> DocumentJobRecord:
    base_created = created_at or datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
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
        deletion_state=deletion_state,
        cancellation_settlement=cancellation_settlement,
        created_at=base_created,
        updated_at=base_created,
    )


class SchemaS2IndexedQueriesTests(unittest.TestCase):
    """覆盖 Schema S2 DDL-1/2/3 纯索引读切流的三后端等价性、时区/大小写边界与旧模式回退。"""

    def test_active_document_file_statuses_enum_closure(self) -> None:
        all_statuses = set(get_args(DocumentFileStatus))
        self.assertEqual(set(ACTIVE_DOCUMENT_FILE_STATUSES) | {"deleted"}, all_statuses)
        self.assertNotIn("deleted", ACTIVE_DOCUMENT_FILE_STATUSES)

    def test_normalize_expires_at_utc_us_timezone_and_microsecond_boundaries(self) -> None:
        self.assertIsNone(normalize_expires_at_utc_us(None))
        self.assertEqual(normalize_expires_at_utc_us(datetime(1970, 1, 1, tzinfo=timezone.utc)), 0)
        # Epoch 之前 1 微秒必须严格向下取整为 -1（禁止浮点乘 1_000_000 丢精度）。
        self.assertEqual(normalize_expires_at_utc_us("1969-12-31T23:59:59.999999Z"), -1)
        expected = normalize_expires_at_utc_us(datetime(2026, 12, 5, 0, 0, 0, 123456, tzinfo=timezone.utc))
        self.assertEqual(normalize_expires_at_utc_us(" 2026-12-05T08:00:00.123456+08:00 "), expected)
        self.assertEqual(normalize_expires_at_utc_us("2026-12-05T00:00:00.123456z"), expected)
        self.assertEqual(normalize_expires_at_utc_us(datetime(2026, 12, 5, 0, 0, 0, 123456)), expected)
        for bad in ("", "   ", 12345):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_expires_at_utc_us(bad)  # type: ignore[arg-type]

    def test_three_backend_and_mysql_dual_mode_parity_for_ddl1_ddl2_ddl3(self) -> None:
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        snapshots: dict[str, dict[str, object]] = {}

        for mode in ("file", "sqlite", "mysql_v2_off", "mysql_v2_on"):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                root = Path(tmp)
                fake_db: _FakeMysqlDatabase | None = None
                if mode == "file":
                    adapters = build_file_persistence_adapters(root / "file")
                elif mode == "sqlite":
                    adapters = build_sqlite_persistence_adapters(root / "meta.sqlite3")
                else:
                    fake_db = _FakeMysqlDatabase()
                    cfg = MysqlPersistenceConfig(
                        host="127.0.0.1",
                        port=3306,
                        user="md2word",
                        password="",
                        database="md2word_test",
                        indexed_reads_v2_enabled=(mode == "mysql_v2_on"),
                    )
                    adapters = build_mysql_persistence_adapters(cfg, connect_factory=fake_db.connect)

                file_repo = adapters.document_file_repository
                job_repo = adapters.document_job_repository

                # 1. 准备覆盖全部状态、时区偏移、排序反序与删除声明的 document_files。
                src_pub = _make_file(
                    "f_pub_src",
                    file_type="source_pdf",
                    size_bytes=500,
                    status="uploaded",
                    expires_at=now - timedelta(days=2),
                    created_at=datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc),
                )
                res_pub = _make_file(
                    "f_pub_res",
                    job_id="job_published",
                    file_type="generated_word",
                    size_bytes=800,
                    status="uploaded",
                    expires_at=now - timedelta(days=3),
                    created_at=datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc),
                )
                # 故意让较早创建的 f_exp_early 的 expires_at 晚于较晚创建的 f_exp_late，验证按 (created_at, id) 保序。
                exp_early = _make_file(
                    "f_exp_early",
                    storage_provider="local_file",
                    size_bytes=300,
                    status="uploaded",
                    expires_at=datetime(2026, 12, 5, 19, 30, 0, tzinfo=_TZ_SHANGHAI),  # UTC 11:30 <= 12:00，带 +08:00 偏移
                    created_at=datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc),
                )
                exp_late = _make_file(
                    "f_exp_late",
                    storage_provider="s3",
                    size_bytes=400,
                    status="expired",
                    expires_at=datetime(2026, 12, 4, 1, 0, 0, tzinfo=_TZ_NEW_YORK),
                    created_at=datetime(2026, 12, 2, 10, 0, 0, tzinfo=timezone.utc),
                )
                future_pending = _make_file(
                    "f_future_pending",
                    size_bytes=200,
                    status="pending_upload",
                    expires_at=now + timedelta(days=5),
                    created_at=datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc),
                )
                claimed = _make_file(
                    "f_claimed",
                    size_bytes=150,
                    status="uploaded",
                    expires_at=now - timedelta(days=5),
                    deletion_claim="claim-1",
                    created_at=datetime(2026, 12, 3, 11, 0, 0, tzinfo=timezone.utc),
                )
                deleted = _make_file(
                    "f_deleted",
                    size_bytes=9999,
                    status="deleted",
                    expires_at=now - timedelta(days=5),
                    created_at=datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc),
                )
                no_expiry = _make_file(
                    "f_no_expiry",
                    size_bytes=50,
                    status="uploaded",
                    expires_at=None,
                    created_at=datetime(2026, 12, 3, 13, 0, 0, tzinfo=timezone.utc),
                )
                for rec in (src_pub, res_pub, exp_early, exp_late, future_pending, claimed, deleted, no_expiry):
                    file_repo.create_document_file(rec)

                # 2. 写入一条不可变发布记录，校验双写映射表与读写一致性（同时覆盖已到期但受保护的排除口径）。
                published_job = _make_job(
                    "job_published",
                    source_file_id=src_pub.id,
                    result_file_id=res_pub.id,
                    status="succeeded",
                    stage="completed",
                    created_at=datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc),
                )
                job_repo.create_document_job(published_job)
                pub_record = PublicationRecord(
                    id="pub_s2_1",
                    job_id=published_job.id,
                    tenant_id="tenant-1",
                    company_id="company-1",
                    generation=0,
                    trace_id="trace-s2-1",
                    source_file_id=src_pub.id,
                    source_sha256=src_pub.checksum_sha256,
                    result_file_id=res_pub.id,
                    result_sha256=res_pub.checksum_sha256,
                    request_id="req-s2-1",
                    submission_sha256=_sha("sub-s2-1"),
                    expected_source=PublicationExpectedSource(
                        generation=0,
                        result_file_id=res_pub.id,
                        result_sha256=res_pub.checksum_sha256,
                        file_review_source_revision=0,
                        receipt_sha256=_sha("rcpt-s2-1"),
                        review_record_id="rev-s2-1",
                        review_sequence=1,
                        preview_run_id="run-s2-1",
                        preview_revision=1,
                        quality_summary_sha256=_sha("qs-s2-1"),
                    ),
                    files=(src_pub, res_pub),
                    protected_file_ids=(src_pub.id, res_pub.id),
                    review_record_id="rev-s2-1",
                    review_sequence=1,
                    published_by="admin",
                    published_at=now - timedelta(hours=1),
                    note="s2-parity",
                    quality={},
                    preview={},
                    configuration={"declared_resources": {}, "translation": {"batches": []}},
                    audit=AuditEvent(
                        audit_id="aud-s2-1",
                        action="document_job.publish",
                        target_type="document_job",
                        target_id=published_job.id,
                        actor_id="admin",
                        actor_role="admin",
                        trace_id="trace-s2-1",
                    ),
                )
                if mode == "file":
                    job_path = job_repo.backend.document_jobs_dir / published_job.id / "job.json"
                    raw_job = job_repo.backend.read_json(job_path, {})
                    raw_job[PUBLICATION_ENVELOPE] = [pub_record.model_dump(mode="json")]
                    job_repo.backend.write_json(job_path, raw_job)
                else:
                    with job_repo.backend.connect() as conn:
                        job_repo._insert_publication(conn, pub_record)

                # 3. 构造活跃/已归档/待结算/已结算与混合时区任务，验证 DDL-3 双查询与 UTC 统一排序。
                job_running_shanghai = _make_job(
                    "job_run_sh",
                    source_file_id=exp_early.id,
                    status="running",
                    stage="parsing",
                    # +08:00 10:00 == UTC 02:00，早于 UTC 03:00 的 job_pending_utc。
                    created_at=datetime(2026, 12, 4, 10, 0, 0, tzinfo=_TZ_SHANGHAI),
                )
                job_pending_utc = _make_job(
                    "job_pending_utc",
                    source_file_id=exp_late.id,
                    status="pending",
                    stage="uploaded",
                    created_at=datetime(2026, 12, 4, 3, 0, 0, tzinfo=timezone.utc),
                )
                job_archived_running = _make_job(
                    "job_archived_running",
                    source_file_id="src_unused_1",
                    status="running",
                    stage="parsing",
                    archived_at=now - timedelta(hours=2),
                    created_at=datetime(2026, 12, 4, 1, 0, 0, tzinfo=timezone.utc),
                )
                job_canceled_unsettled = _make_job(
                    "job_canceled_unsettled",
                    source_file_id="src_unused_2",
                    status="canceled",
                    stage="canceled",
                    archived_at=now - timedelta(hours=1),
                    cancellation_settlement=DocumentJobCancellationSettlement(
                        state="pending_settlement",
                        requested_at=now - timedelta(hours=1),
                    ),
                    created_at=datetime(2026, 12, 4, 4, 0, 0, tzinfo=timezone.utc),
                )
                job_canceled_settled = _make_job(
                    "job_canceled_settled",
                    source_file_id="src_unused_3",
                    status="canceled",
                    stage="canceled",
                    cancellation_settlement=DocumentJobCancellationSettlement(
                        state="settled",
                        requested_at=now - timedelta(hours=3),
                        settled_at=now - timedelta(hours=2),
                    ),
                    created_at=datetime(2026, 12, 4, 5, 0, 0, tzinfo=timezone.utc),
                )
                job_deleted_holder = _make_job(
                    "job_deleted_holder",
                    source_file_id=future_pending.id,
                    status="failed",
                    stage="failed",
                    deletion_state="deleted",
                    created_at=datetime(2026, 12, 4, 6, 0, 0, tzinfo=timezone.utc),
                )
                for job in (
                    job_running_shanghai,
                    job_pending_utc,
                    job_archived_running,
                    job_canceled_unsettled,
                    job_canceled_settled,
                    job_deleted_holder,
                ):
                    job_repo.create_document_job(job)

                # 4. 验证超 100 批分块（115 个候选 ID）保护查与共享源查。
                bulk_ids = [f"nonexistent_{i:03d}" for i in range(113)] + [src_pub.id, res_pub.id]
                if fake_db is not None:
                    fake_db.executed_sql.clear()
                protected_set = file_repo.list_protected_file_ids(bulk_ids)
                self.assertEqual(protected_set, {src_pub.id, res_pub.id})
                if mode == "mysql_v2_on":
                    assert fake_db is not None
                    prot_queries = [
                        s for s in fake_db.executed_sql if "from document_job_publication_protected_files" in s
                    ]
                    self.assertEqual(len(prot_queries), 2)  # 100 + 15

                active_bytes = file_repo.sum_active_document_file_bytes()
                self.assertEqual(active_bytes, 500 + 800 + 300 + 400 + 200 + 150 + 50)

                planner = DocumentFileRetentionPlanner(file_repo, retention_days=7)
                if mode in ("sqlite", "mysql_v2_on"):
                    with patch.object(
                        file_repo, "list_document_files", side_effect=AssertionError("索引模式不得全表拉取 list_document_files")
                    ):
                        plan = planner.build_plan(now=now)
                else:
                    plan = planner.build_plan(now=now)

                # 校验候选按 (created_at, id) 升序，且保留原 +08:00 / -05:00 时区显示。
                self.assertEqual([c.file_id for c in plan.candidates], ["f_exp_early", "f_exp_late"])
                self.assertEqual(plan.candidates[0].expires_at.utcoffset(), timedelta(hours=8))
                self.assertIn("+08:00", plan.candidates[0].reason)
                self.assertEqual(plan.candidates[1].expires_at.utcoffset(), timedelta(hours=-5))

                # 校验共享文件识别（含 >100 批分块，忽略已删除任务 job_deleted_holder）。
                extra_files = [_make_file(f"bulk_f_{i:03d}", job_id="job_target_del") for i in range(105)]
                shared = job_repo.find_shared_document_file_ids(
                    [exp_early, future_pending, *extra_files],
                    exclude_job_id="job_target_del",
                )
                self.assertEqual(shared, {exp_early.id})

                # 校验活跃与待结算任务列表：一致读快照、零 OR 与严格 UTC 升序。
                if fake_db is not None:
                    fake_db.executed_sql.clear()
                active_jobs = job_repo.list_active_or_unsettled_document_jobs()
                active_ids = [job.id for job in active_jobs]
                self.assertEqual(active_ids, ["job_run_sh", "job_pending_utc", "job_canceled_unsettled"])
                if mode == "mysql_v2_on":
                    assert fake_db is not None
                    self.assertIn("set transaction isolation level repeatable read", fake_db.executed_sql)
                    self.assertIn("start transaction with consistent snapshot, read only", fake_db.executed_sql)
                    self.assertFalse(any(" or " in s and "from document_jobs" in s for s in fake_db.executed_sql))

                snapshots[mode] = {
                    "active_bytes": active_bytes,
                    "protected_single": (
                        file_repo.is_document_file_protected(src_pub.id),
                        job_repo.is_document_file_protected(res_pub.id),
                        file_repo.is_document_file_protected(exp_early.id),
                    ),
                    "retention_counts": file_repo.summarize_document_file_retention_counts(),
                    "expired_ids": sorted(
                        r.id for r in file_repo.list_expired_document_file_candidates(
                            now_utc_us=normalize_expires_at_utc_us(now) or 0
                        )
                    ),
                    "totals": plan.totals,
                    "candidates": [c.to_dict() for c in plan.candidates],
                    "shared": sorted(shared),
                    "active_ids": active_ids,
                }

        baseline = snapshots["file"]
        for mode in ("sqlite", "mysql_v2_off", "mysql_v2_on"):
            self.assertEqual(snapshots[mode], baseline, f"{mode} 与 file 后端结果存在差异")

    def test_case_sensitive_protection_and_retention_count_subtraction(self) -> None:
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        for mode in ("sqlite", "mysql_v2_on"):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                if mode == "sqlite":
                    adapters = build_sqlite_persistence_adapters(Path(tmp) / "meta.sqlite3")
                    sqlite_backend = adapters.document_file_repository.backend
                else:
                    fake_db = _FakeMysqlDatabase()
                    cfg = MysqlPersistenceConfig(
                        host="127.0.0.1",
                        port=3306,
                        user="md2word",
                        password="",
                        database="md2word_test",
                        indexed_reads_v2_enabled=True,
                    )
                    adapters = build_mysql_persistence_adapters(cfg, connect_factory=fake_db.connect)

                file_repo = adapters.document_file_repository
                # document_files 中存放小写 file_case_a 与大写 File_Case_B（均带到期时间）。
                file_lower_a = _make_file("file_case_a", expires_at=now - timedelta(days=1))
                file_upper_b = _make_file("File_Case_B", expires_at=now - timedelta(days=1))
                file_repo.create_document_file(file_lower_a)
                file_repo.create_document_file(file_upper_b)

                # 映射表中受保护的是：大写 File_Case_A（不应误扣小写 file_case_a），
                # 以及同时存在 File_Case_B 与 file_case_b（对 File_Case_B 只能精确扣减 1 次）。
                if mode == "sqlite":
                    with sqlite_backend.connect() as conn:
                        conn.executemany(
                            "INSERT INTO document_job_publication_protected_files (file_id, publication_id) VALUES (?, ?)",
                            [("File_Case_A", "pub-1"), ("File_Case_B", "pub-2"), ("file_case_b", "pub-3")],
                        )
                else:
                    fake_db.document_job_publication_protected_files.update(
                        {("File_Case_A", "pub-1"), ("File_Case_B", "pub-2"), ("file_case_b", "pub-3")}
                    )

                self.assertFalse(file_repo.is_document_file_protected("file_case_a"))
                self.assertTrue(file_repo.is_document_file_protected("File_Case_A"))
                self.assertTrue(file_repo.is_document_file_protected("File_Case_B"))
                self.assertEqual(
                    file_repo.list_protected_file_ids(["file_case_a", "File_Case_A", "File_Case_B"]),
                    {"File_Case_A", "File_Case_B"},
                )

                counts = file_repo.summarize_document_file_retention_counts()
                self.assertEqual(counts["files_seen"], 2)
                self.assertEqual(counts["already_deleted_files"], 0)
                # 仅 File_Case_B 被精确扣除，file_case_a 保留为可到期文件。
                self.assertEqual(counts["files_with_expires_at"], 1)

                plan = DocumentFileRetentionPlanner(file_repo, retention_days=7).build_plan(now=now)
                self.assertEqual(plan.totals["files_with_expires_at"], 1)
                self.assertEqual([c.file_id for c in plan.candidates], ["file_case_a"])

    def test_retention_planner_fallback_for_custom_stub_and_mysql_v2_off(self) -> None:
        now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
        rec = _make_file("stub_f1", expires_at=now - timedelta(days=1))

        class _MinimalRepoStub:
            def list_document_files(self):
                return [rec]

            def is_document_file_protected(self, file_id: str) -> bool:
                return False

        plan_stub = DocumentFileRetentionPlanner(_MinimalRepoStub(), retention_days=7).build_plan(now=now)  # type: ignore[arg-type]
        self.assertEqual(plan_stub.totals["candidate_files"], 1)
        self.assertEqual(plan_stub.candidates[0].file_id, "stub_f1")

        fake_db = _FakeMysqlDatabase()
        cfg = MysqlPersistenceConfig(
            host="127.0.0.1",
            port=3306,
            user="md2word",
            password="",
            database="md2word_test",
            indexed_reads_v2_enabled=False,
        )
        adapters = build_mysql_persistence_adapters(cfg, connect_factory=fake_db.connect)
        adapters.document_file_repository.create_document_file(rec)
        fake_db.executed_sql.clear()
        plan_off = DocumentFileRetentionPlanner(adapters.document_file_repository, retention_days=7).build_plan(now=now)
        self.assertEqual(plan_off.totals["candidate_files"], 1)
        self.assertFalse(any("document_job_publication_protected_files" in s for s in fake_db.executed_sql))
        self.assertFalse(any("expires_at_utc_us" in s for s in fake_db.executed_sql))


if __name__ == "__main__":
    unittest.main()
