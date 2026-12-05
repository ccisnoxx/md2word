"""验证第二批 A：DocumentJob 同事务 SAVEPOINT 事件写入、外围异常隔离与可观测告警。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import logging
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

from app.core.config import Settings
from app.domains.document_jobs.event_telemetry import JobEventFailureTracker
from app.domains.document_jobs.execution_support import (
    DocumentJobLifecycle,
    build_document_job_event,
)
from app.domains.document_jobs.models import (
    DocumentJobCancellationSettlement,
    DocumentJobRecord,
)
from app.domains.resources.models import utc_now
from app.infrastructure.persistence.mysql.backend import (
    MysqlPersistenceBackend,
    MysqlPersistenceConfig,
)
from app.infrastructure.persistence.mysql.document_jobs import (
    MysqlDocumentJobEventRepository,
    MysqlDocumentJobRepository,
)
from app.infrastructure.persistence.sqlite.backend import SqlitePersistenceBackend
from app.infrastructure.persistence.sqlite.document_jobs import (
    SqliteDocumentJobEventRepository,
    SqliteDocumentJobRepository,
)
from tests import test_database_job_repository as persistence
from tests import test_fastapi_jobs_backend as fixtures


def _make_job(
    job_id: str = "job_evt_001",
    *,
    status: str = "running",
    stage: str = "parsing",
    retry_count: int = 0,
    cancellation_settlement: DocumentJobCancellationSettlement | None = None,
) -> DocumentJobRecord:
    now = utc_now()
    return DocumentJobRecord(
        id=job_id,
        tenant_id="tenant_default",
        company_id="company_default",
        created_by="user_operator",
        source_file_id=f"file_src_{job_id}",
        mode="direct_pdf_to_word",
        template_version_id="tpl_v1",
        status=status,
        stage=stage,
        progress=10,
        retry_count=retry_count,
        timeout_at=now + timedelta(minutes=20) if status in {"queued", "running"} else None,
        cancellation_settlement=cancellation_settlement,
        created_at=now,
        updated_at=now,
    )


class _FaultyFakeMysqlCursor(persistence._FakeMysqlCursor):
    """在既有 fake MySQL 游标上支持按配置注入 job_events 插入与保存点回滚故障。"""

    def __init__(
        self,
        database: "_FaultyFakeMysqlDatabase",
    ) -> None:
        super().__init__(database)
        self._fault_db = database

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        normalized = " ".join(sql.lower().split())
        if normalized.startswith("insert into job_events") and self._fault_db.fail_job_events_insert is not None:
            self._fault_db.executed_sql.append(normalized)
            self._fault_db.job_events_insert_attempts += 1
            if self._fault_db.job_events_insert_attempts >= self._fault_db.fail_on_event_attempt:
                exc = self._fault_db.fail_job_events_insert
                if self._fault_db.drop_savepoint_on_failure:
                    # 模拟 InnoDB 1213 死锁自动整笔回滚导致保存点失效。
                    self._fault_db.savepoints.clear()
                raise exc
        super().execute(sql, params)


class _FaultyFakeMysqlConnection(persistence._FakeMysqlConnection):
    def __init__(self, database: "_FaultyFakeMysqlDatabase") -> None:
        super().__init__(database)
        self._fault_db = database

    def cursor(self) -> _FaultyFakeMysqlCursor:
        return _FaultyFakeMysqlCursor(self._fault_db)


class _FaultyFakeMysqlDatabase(persistence._FakeMysqlDatabase):
    def __init__(self) -> None:
        super().__init__()
        self.fail_job_events_insert: Exception | None = None
        self.fail_on_event_attempt: int = 1
        self.drop_savepoint_on_failure: bool = False
        self.job_events_insert_attempts: int = 0
        self.connect_count: int = 0

    def connect(self) -> _FaultyFakeMysqlConnection:
        self.connect_count += 1
        return _FaultyFakeMysqlConnection(self)


class DocumentJobEventConsistencyTests(TestCase):
    def _sqlite_repos(self, temp_dir: str):
        backend = SqlitePersistenceBackend(Path(temp_dir) / "metadata.sqlite3")
        job_repo = SqliteDocumentJobRepository(backend)
        event_repo = SqliteDocumentJobEventRepository(backend)
        tracker = JobEventFailureTracker()
        job_repo.bind_event_failure_tracker(tracker)
        return backend, job_repo, event_repo, tracker

    def test_sqlite_pending_events_commit_atomically_and_skip_on_cas_miss(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            _backend, job_repo, event_repo, tracker = self._sqlite_repos(temp_dir)
            job = _make_job("job_sqlite_ok", status="running", stage="parsing")
            job_repo.create_document_job(job)

            callback_calls = 0

            def build_events(updated: DocumentJobRecord):
                nonlocal callback_calls
                callback_calls += 1
                return (
                    build_document_job_event(
                        updated,
                        event_type="stage_succeeded",
                        stage="parsing",
                        message="解析阶段已完成。",
                        payload={"mineru_raw_result_file_id": "file_raw_1"},
                        trace_id="trace-sqlite-ok",
                    ),
                )

            # CAS 失配时不调用回调，也不写事件。
            missed = job_repo.update_document_job_if_current(
                job.id,
                allowed_statuses={"running"},
                allowed_stages={"rendering"},
                expected_retry_count=0,
                pending_events=build_events,
                stage="parsed",
                updated_at=utc_now(),
            )
            self.assertIsNone(missed)
            self.assertEqual(callback_calls, 0)
            self.assertEqual(event_repo.list_document_job_events(job.id), [])

            # CAS 命中时状态与事件同事务落库。
            updated = job_repo.update_document_job_if_current(
                job.id,
                allowed_statuses={"running"},
                allowed_stages={"parsing"},
                expected_retry_count=0,
                pending_events=build_events,
                stage="parsed",
                progress=30,
                updated_at=utc_now(),
            )
            self.assertIsNotNone(updated)
            self.assertEqual(updated.stage, "parsed")
            self.assertEqual(callback_calls, 1)
            events = event_repo.list_document_job_events(job.id)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].event_type, "stage_succeeded")
            self.assertEqual(events[0].payload["mineru_raw_result_file_id"], "file_raw_1")
            self.assertEqual(tracker.snapshot().failure_count, 0)

    def test_sqlite_savepoint_isolates_job_events_failure_preserves_state_and_sanitizes_log(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, job_repo, event_repo, tracker = self._sqlite_repos(temp_dir)
            job = _make_job("job_sqlite_sp", status="running", stage="parsing")
            job_repo.create_document_job(job)

            # 仅拦截第 2 条事件，验证 SAVEPOINT 回滚同时撤销同批第 1 条事件且保留主记录提交。
            with backend.connect() as conn:
                conn.execute(
                    """
                    CREATE TRIGGER trg_fail_second_job_event
                    BEFORE INSERT ON job_events
                    WHEN (SELECT COUNT(*) FROM job_events WHERE job_id = NEW.job_id) >= 1
                    BEGIN
                        SELECT RAISE(ABORT, 'mysql://admin:super_secret_pwd@db.internal:3306/app');
                    END;
                    """
                )

            with self.assertLogs("system", level="ERROR") as captured:
                updated = job_repo.update_document_job_if_current(
                    job.id,
                    allowed_statuses={"running"},
                    allowed_stages={"parsing"},
                    expected_retry_count=0,
                    pending_events=lambda saved: (
                        build_document_job_event(
                            saved,
                            event_type="file_registered",
                            stage="parsing",
                            message="原始结果已保存。",
                            payload={"file_id": "file_raw_1"},
                            trace_id="trace-sp-1",
                        ),
                        build_document_job_event(
                            saved,
                            event_type="stage_succeeded",
                            stage="parsing",
                            message="解析已完成。",
                            payload={"mineru_raw_result_file_id": "file_raw_1"},
                            trace_id="trace-sp-1",
                        ),
                    ),
                    stage="parsed",
                    progress=30,
                    updated_at=utc_now(),
                )

            self.assertIsNotNone(updated)
            persisted = job_repo.get_document_job(job.id)
            self.assertEqual(persisted.stage, "parsed")
            self.assertEqual(persisted.progress, 30)
            # 保存点回滚保证事件批零半写残留。
            self.assertEqual(event_repo.list_document_job_events(job.id), [])
            snapshot = tracker.snapshot()
            self.assertEqual(snapshot.failure_count, 1)
            self.assertEqual(snapshot.last_error_code, "IntegrityError")
            log_text = "\n".join(captured.output)
            self.assertIn("error_type=IntegrityError", log_text)
            self.assertNotIn("super_secret_pwd", log_text)
            self.assertNotIn("db.internal", log_text)

    def test_sqlite_outer_transaction_failure_rolls_back_primary_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, job_repo, event_repo, tracker = self._sqlite_repos(temp_dir)
            job = _make_job("job_sqlite_outer_rb", status="running", stage="parsing")
            job_repo.create_document_job(job)

            # RAISE(ROLLBACK, ...) 立即中止整条外层事务并使 SAVEPOINT 失效，模拟连接/死锁级崩溃。
            with backend.connect() as conn:
                conn.execute(
                    """
                    CREATE TRIGGER trg_abort_outer_tx
                    BEFORE INSERT ON job_events
                    BEGIN
                        SELECT RAISE(ROLLBACK, 'outer transaction aborted');
                    END;
                    """
                )

            with self.assertRaises(sqlite3.IntegrityError):
                job_repo.update_document_job_if_current(
                    job.id,
                    allowed_statuses={"running"},
                    allowed_stages={"parsing"},
                    expected_retry_count=0,
                    pending_events=lambda saved: (
                        build_document_job_event(
                            saved,
                            event_type="stage_succeeded",
                            stage="parsing",
                            message="解析已完成。",
                            payload={},
                            trace_id="trace-outer-rb",
                        ),
                    ),
                    stage="parsed",
                    updated_at=utc_now(),
                )

            # 外层整笔回滚后，主状态仍停留在原 parsing 阶段且无事件。
            persisted = job_repo.get_document_job(job.id)
            self.assertEqual(persisted.stage, "parsing")
            self.assertEqual(event_repo.list_document_job_events(job.id), [])
            self.assertEqual(tracker.snapshot().failure_count, 0)

    def test_sqlite_mark_failed_and_settle_cancellation_survive_broken_job_events(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, job_repo, event_repo, tracker = self._sqlite_repos(temp_dir)
            running_job = _make_job("job_fail_survives", status="running", stage="rendering")
            canceled_job = _make_job(
                "job_cancel_survives",
                status="canceled",
                stage="canceled",
                cancellation_settlement=DocumentJobCancellationSettlement(
                    state="pending_settlement",
                    requested_at=utc_now(),
                    external_work_may_continue=True,
                    pending_external_sources=["mineru_parse"],
                ),
            )
            job_repo.create_document_job(running_job)
            job_repo.create_document_job(canceled_job)

            with backend.connect() as conn:
                conn.execute(
                    """
                    CREATE TRIGGER trg_block_all_job_events
                    BEFORE INSERT ON job_events
                    BEGIN
                        SELECT RAISE(ABORT, 'job_events table unavailable');
                    END;
                    """
                )

            lifecycle = DocumentJobLifecycle(
                Settings(data_dir=temp_dir),
                job_repo,
                event_repo,
                logging.getLogger("business"),
                event_failure_tracker=tracker,
            )

            failed = lifecycle.mark_failed(
                running_job,
                failed_stage="rendering",
                error_code="render_failed",
                error_message="渲染失败原始错误",
                trace_id="trace-fail-survives",
            )
            self.assertEqual(failed.status, "failed")
            self.assertEqual(failed.error_code, "render_failed")
            self.assertEqual(job_repo.get_document_job(running_job.id).status, "failed")

            settled = lifecycle.settle_cancellation_if_ready(
                canceled_job.id,
                generation=0,
                completed_source="mineru_parse",
                reason="callback_ignored",
                trace_id="trace-cancel-survives",
            )
            self.assertIsNotNone(settled)
            self.assertEqual(settled.cancellation_settlement.state, "settled")
            self.assertEqual(
                job_repo.get_document_job(canceled_job.id).cancellation_settlement.state,
                "settled",
            )
            self.assertEqual(tracker.snapshot().failure_count, 2)

    def test_sqlite_finish_prepared_result_survives_broken_job_events_without_oss_failed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime = fixtures.build_test_runtime(
                Path(temp_dir),
                jobs_repository_backend="database",
                jobs_artifact_storage_backend="local_object",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            execution = runtime.document_job_execution_service
            execution.fake_mineru_client.result_zip_bytes = fixtures.make_english_mineru_zip_bytes()
            with fixtures.TestClient(fixtures.create_app(runtime)) as client:
                headers = fixtures.build_auth_header(client)
                source = fixtures.FastAPIJobsBackendTests._upload_source_pdf(self, client, headers)
                # 暂停在 finish_prepared_result 之前，确保已获得真实 prepared_result 凭据。
                with patch.object(
                    execution.rendering.results,
                    "finish_prepared_result",
                    side_effect=lambda job, **kwargs: job,
                ):
                    created = client.post(
                        "/api/v1/document-jobs",
                        headers=headers,
                        json={"source_file_id": source["id"], "translation_mode": "direct", "document_language": "auto"},
                    )
                    self.assertEqual(created.status_code, 201, created.json())
                    job_id = created.json()["job_id"]

            prepared_job = runtime.document_job_repository.get_document_job(job_id)
            self.assertEqual((prepared_job.status, prepared_job.stage), ("running", "uploading"))
            self.assertIsNotNone(prepared_job.prepared_result)
            events_before = runtime.document_job_event_repository.list_document_job_events(job_id)

            # 注入真实 SQLite job_events 写入失败，验证 finish_prepared_result 经 SAVEPOINT 保住已完成主状态。
            with runtime.document_job_repository.backend.connect() as conn:
                conn.execute(
                    """
                    CREATE TRIGGER trg_block_finish_job_events
                    BEFORE INSERT ON job_events
                    BEGIN
                        SELECT RAISE(ABORT, 'mysql://root:finish_secret@db.example.invalid/prod');
                    END;
                    """
                )

            with self.assertLogs("system", level="ERROR") as captured:
                finished = execution.rendering.render_and_save_word(prepared_job, trace_id="trace-finish-sp")

            self.assertEqual((finished.status, finished.stage), ("succeeded", "completed"))
            self.assertEqual(finished.result_file_id, prepared_job.prepared_result.file.id)
            self.assertIsNone(finished.error_code)
            persisted = runtime.document_job_repository.get_document_job(job_id)
            self.assertEqual((persisted.status, persisted.stage), ("succeeded", "completed"))
            self.assertEqual(len(runtime.document_job_event_repository.list_document_job_events(job_id)), len(events_before))
            snapshot = runtime.job_event_failure_tracker.snapshot()
            self.assertGreaterEqual(snapshot.failure_count, 1)
            self.assertEqual(snapshot.last_error_code, "IntegrityError")
            log_text = "\n".join(captured.output)
            self.assertIn("stage=uploading event_type=file_registered error_type=IntegrityError", log_text)
            self.assertNotIn("finish_secret", log_text)

    def test_fake_mysql_single_connection_savepoint_commit_isolation_and_pool_disposal(self):
        fake_db = _FaultyFakeMysqlDatabase()
        config = MysqlPersistenceConfig(
            host="127.0.0.1",
            port=3306,
            user="root",
            password="",
            database="md2word_test",
            pool_size=2,
            auto_schema_init=True,
        )
        backend = MysqlPersistenceBackend(config, connect_factory=fake_db.connect, initialize=True)
        try:
            job_repo = MysqlDocumentJobRepository(backend)
            event_repo = MysqlDocumentJobEventRepository(backend)
            tracker = JobEventFailureTracker()
            job_repo.bind_event_failure_tracker(tracker)

            job = _make_job("job_mysql_sp", status="running", stage="parsing")
            job_repo.create_document_job(job)

            # 1) 正常单连接同事务提交：同一连接完成 UPDATE + SAVEPOINT + INSERT + RELEASE，且只 commit 一次。
            fake_db.executed_sql.clear()
            before_commits = fake_db.commit_count
            before_rollbacks = fake_db.rollback_count
            updated = job_repo.update_document_job_if_current(
                job.id,
                allowed_statuses={"running"},
                allowed_stages={"parsing"},
                expected_retry_count=0,
                pending_events=lambda saved: (
                    build_document_job_event(
                        saved,
                        event_type="stage_succeeded",
                        stage="parsing",
                        message="解析已完成。",
                        payload={},
                        trace_id="trace-mysql-ok",
                    ),
                ),
                stage="parsed",
                updated_at=utc_now(),
            )
            self.assertIsNotNone(updated)
            self.assertEqual(fake_db.commit_count, before_commits + 1)
            self.assertEqual(fake_db.rollback_count, before_rollbacks)
            update_idx = next(i for i, sql in enumerate(fake_db.executed_sql) if sql.startswith("update document_jobs"))
            sp_idx = fake_db.executed_sql.index("savepoint sp_job_events")
            insert_idx = next(i for i, sql in enumerate(fake_db.executed_sql) if sql.startswith("insert into job_events"))
            release_idx = fake_db.executed_sql.index("release savepoint sp_job_events")
            self.assertTrue(update_idx < sp_idx < insert_idx < release_idx)
            self.assertEqual(len(event_repo.list_document_job_events(job.id)), 1)

            # 2) 单表事件插入异常而连接/事务健康：ROLLBACK TO SAVEPOINT 撤销本批半写事件、保留主记录 commit。
            fake_db.executed_sql.clear()
            fake_db.fail_job_events_insert = RuntimeError("mysql://root:secret_pw@db.example.invalid/db")
            fake_db.fail_on_event_attempt = 2
            fake_db.job_events_insert_attempts = 0
            fake_db.drop_savepoint_on_failure = False
            before_commits = fake_db.commit_count
            before_rollbacks = fake_db.rollback_count
            with self.assertLogs("system", level="ERROR") as mysql_captured:
                updated2 = job_repo.update_document_job_if_current(
                    job.id,
                    allowed_statuses={"running"},
                    allowed_stages={"parsed"},
                    expected_retry_count=0,
                    pending_events=lambda saved: (
                        build_document_job_event(
                            saved,
                            event_type="file_registered",
                            stage="ir_converting",
                            message="事件一",
                            payload={},
                            trace_id="trace-mysql-sp-fail",
                        ),
                        build_document_job_event(
                            saved,
                            event_type="stage_started",
                            stage="ir_converting",
                            message="事件二触发失败",
                            payload={},
                            trace_id="trace-mysql-sp-fail",
                        ),
                    ),
                    stage="ir_converting",
                    updated_at=utc_now(),
                )
            self.assertIsNotNone(updated2)
            self.assertEqual(fake_db.commit_count, before_commits + 1)
            self.assertEqual(fake_db.rollback_count, before_rollbacks)
            rb_sp_idx = fake_db.executed_sql.index("rollback to savepoint sp_job_events")
            rel_sp_idx = fake_db.executed_sql.index("release savepoint sp_job_events")
            self.assertLess(rb_sp_idx, rel_sp_idx)
            # 本批第 1 条也被 savepoint 撤销，仍只保留此前那 1 条事件。
            self.assertEqual(len(event_repo.list_document_job_events(job.id)), 1)
            self.assertEqual(tracker.snapshot().failure_count, 1)
            self.assertEqual(tracker.snapshot().last_error_code, "RuntimeError")
            self.assertNotIn("secret_pw", "\n".join(mysql_captured.output))

            # 3) 模拟 InnoDB 1213 死锁导致整事务与 savepoint 失效：抛出原错、触发 rollback、零 commit 且连接池销毁物理连接。
            fake_db.executed_sql.clear()
            fake_db.fail_job_events_insert = RuntimeError("Deadlock found when trying to get lock (1213)")
            fake_db.fail_on_event_attempt = 1
            fake_db.job_events_insert_attempts = 0
            fake_db.drop_savepoint_on_failure = True
            before_commits = fake_db.commit_count
            before_rollbacks = fake_db.rollback_count
            before_closes = fake_db.close_count
            before_tracker_failures = tracker.snapshot().failure_count
            with self.assertRaisesRegex(RuntimeError, "1213"):
                job_repo.update_document_job_if_current(
                    job.id,
                    allowed_statuses={"running"},
                    allowed_stages={"ir_converting"},
                    expected_retry_count=0,
                    pending_events=lambda saved: (
                        build_document_job_event(
                            saved,
                            event_type="stage_succeeded",
                            stage="ir_converting",
                            message="死锁测试",
                            payload={},
                            trace_id="trace-mysql-1213",
                        ),
                    ),
                    stage="rendering",
                    updated_at=utc_now(),
                )
            self.assertEqual(fake_db.commit_count, before_commits)
            self.assertEqual(fake_db.rollback_count, before_rollbacks + 1)
            self.assertGreaterEqual(fake_db.close_count, before_closes + 1)
            self.assertEqual(tracker.snapshot().failure_count, before_tracker_failures)
        finally:
            backend.close()

    def test_file_and_out_of_band_isolation_recovery_count_and_sanitized_health_alerts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime = fixtures.build_test_runtime(
                Path(temp_dir),
                jobs_artifact_storage_backend="local_object",
                auth_jwt_secret_key="test-jwt-secret",
                auth_internal_users_json=fixtures.build_auth_users_json(),
                document_jobs_worker_backend="eager",
            )
            job = _make_job("job_file_isolated", status="running", stage="parsing")
            runtime.document_job_repository.create_document_job(job)

            secret_error = OSError("mysql://root:top_secret_token@mysql.example.invalid:3306/prod")

            with self.assertLogs("system", level="ERROR") as captured:
                # 1) File 后端 pending_events 写 events.jsonl 失败：主状态落盘，异常被隔离。
                with patch.object(
                    runtime.document_job_repository.backend,
                    "append_json_line",
                    side_effect=secret_error,
                ):
                    updated = runtime.document_job_repository.update_document_job_if_current(
                        job.id,
                        allowed_statuses={"running"},
                        allowed_stages={"parsing"},
                        expected_retry_count=0,
                        pending_events=lambda saved: (
                            build_document_job_event(
                                saved,
                                event_type="stage_succeeded",
                                stage="parsing",
                                message="File 事件测试",
                                payload={},
                                trace_id="trace-file-1",
                            ),
                        ),
                        stage="parsed",
                        updated_at=utc_now(),
                    )
                self.assertIsNotNone(updated)
                self.assertEqual(runtime.document_job_repository.get_document_job(job.id).stage, "parsed")

                # 2) 外围 lifecycle / use_cases.events / recovery 写入失败均隔离且返回 False。
                with patch.object(
                    runtime.document_job_event_repository,
                    "append_document_job_event",
                    side_effect=secret_error,
                ):
                    self.assertFalse(
                        runtime.document_job_execution_service.lifecycle.record_event(
                            updated,
                            event_type="stage_started",
                            stage="ir_converting",
                            message="外围事件失败测试",
                            payload={},
                            trace_id="trace-oob-1",
                        )
                    )
                    self.assertFalse(
                        runtime.document_job_use_cases.events.record_event(
                            updated,
                            event_type="stage_started",
                            stage="ir_converting",
                            level="info",
                            message="用例事件失败测试",
                            payload={},
                            trace_id="trace-oob-2",
                        )
                    )
                    # recovery.execute_replay() 遇事件写失败时不得虚增 recovery_events_written。
                    runtime.document_job_repository.update_document_job(
                        job.id,
                        updated_at=utc_now() - timedelta(minutes=20),
                    )
                    runtime.document_job_recovery_service.task_queue = Mock()
                    runtime.document_job_recovery_service.task_queue.enqueue.return_value = "task-replay-1"
                    replay_result = runtime.document_job_recovery_service.execute_replay(
                        job.id,
                        run_inline=False,
                        trace_id="trace-replay-1",
                    )
                    self.assertTrue(replay_result.executed)
                    self.assertEqual(replay_result.recovery_events_written, 0)

            with fixtures.TestClient(fixtures.create_app(runtime)) as client:
                admin_headers = fixtures.build_auth_header(client, username="admin", password="admin-pass")
                ready_resp = client.get("/api/v1/health/ready")
                self.assertEqual(ready_resp.status_code, 200, ready_resp.text)
                ready_body = ready_resp.json()
                checks = ready_body["dependency_checks"]
                self.assertEqual(checks["document_job_event_write_failures"], 4)
                self.assertEqual(checks["document_job_event_write_last_error_code"], "OSError")
                self.assertIsNotNone(checks["document_job_event_write_last_failed_at"])
                self.assertIn("document_job_event_write_failures", checks["readiness_non_blocking_checks"])
                self.assertIn("document_job_event_write_failures_present", checks["readiness_warnings"])

                alerts_resp = client.get("/api/v1/health/ops-alerts", headers=admin_headers)
                self.assertEqual(alerts_resp.status_code, 200, alerts_resp.text)
                alerts_body = alerts_resp.json()
                event_alerts = [
                    item
                    for item in alerts_body["alerts"]
                    if item["code"] == "document_job_event_write_failures_present"
                ]
                self.assertEqual(len(event_alerts), 1)
                self.assertEqual(event_alerts[0]["severity"], "warning")
                self.assertEqual(event_alerts[0]["source"], "readiness")
                self.assertEqual(event_alerts[0]["count"], 4)

                # 验证日志与健康接口零凭据/内网地址泄露。
                combined_output = "\n".join(captured.output) + json.dumps(ready_body) + json.dumps(alerts_body)
                self.assertNotIn("top_secret_token", combined_output)
                self.assertNotIn("mysql.example.invalid", combined_output)

    def test_build_document_job_event_preserves_whitelist_security_projection(self):
        job = _make_job("job_proj_001", status="running", stage="uploading", retry_count=2)

        # 1) generated_word + render_plan 白名单过滤：剥离未授权敏感正文键。
        word_event = build_document_job_event(
            job,
            event_type="file_registered",
            stage="uploading",
            message="生成 Word 已保存。",
            payload={
                "file_id": "file_word_1",
                "file_type": "generated_word",
                "template_version_id": "tpl_v1",
                "render_plan": {"raw_secret_text": "DO_NOT_LEAK"},
                "unlisted_sensitive_body": "CONFIDENTIAL_DOC_TEXT",
            },
            trace_id="trace-proj-1",
        )
        self.assertEqual(word_event.payload["retry_count"], 2)
        self.assertEqual(word_event.payload["generation"], 2)
        self.assertEqual(word_event.payload["file_id"], "file_word_1")
        self.assertNotIn("unlisted_sensitive_body", word_event.payload)
        self.assertNotIn("DO_NOT_LEAK", json.dumps(word_event.payload))

        # 2) document-ir/v2 白名单过滤：剥离非白名单键并保留身份摘要。
        ir_event = build_document_job_event(
            job,
            event_type="file_registered",
            stage="ir_converting",
            message="DocumentIR 已保存。",
            payload={
                "file_id": "file_ir_1",
                "file_type": "document_ir",
                "schema_version": "document-ir/v2",
                "secret_raw_markdown": "SECRET_MARKDOWN",
            },
            trace_id="trace-proj-2",
        )
        self.assertEqual(ir_event.payload["file_id"], "file_ir_1")
        self.assertNotIn("secret_raw_markdown", ir_event.payload)

        # 3) mineru_validation 与 failure_context 均透传并补齐 retry_count / generation。
        diag_event = build_document_job_event(
            job,
            event_type="stage_failed",
            stage="parsing",
            message="校验失败",
            payload={
                "failure_context": {"operation_kind": "table_render", "reason_code": "table_invalid"},
                "mineru_validation": {"status": "warn", "issue_count": 1},
            },
            trace_id="trace-proj-3",
            level="error",
        )
        self.assertEqual(diag_event.payload["retry_count"], 2)
        self.assertEqual(diag_event.payload["generation"], 2)
        self.assertEqual(diag_event.payload["failure_context"]["reason_code"], "table_invalid")
        self.assertEqual(diag_event.payload["mineru_validation"]["status"], "warn")

    def test_job_event_failure_tracker_thread_safe_counting(self):
        tracker = JobEventFailureTracker()

        def worker(worker_idx: int) -> None:
            for step in range(25):
                tracker.record_failure(f"Error_{worker_idx}_{step}")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))

        snapshot = tracker.snapshot()
        self.assertEqual(snapshot.failure_count, 200)
        self.assertIsNotNone(snapshot.last_failed_at)
        self.assertTrue((snapshot.last_error_code or "").startswith("Error_"))
