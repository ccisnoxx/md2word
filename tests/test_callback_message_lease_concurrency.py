"""第一批 R1 定向测试：Callback 消息三后端原子租约抢占、终态不可覆盖与 MinerUExecution CAS 语义。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from unittest import TestCase
from unittest.mock import Mock, patch

from app.core.config import Settings
from app.domains.document_jobs.mineru_execution import MinerUExecution
from app.domains.document_jobs.models import DocumentJobCallbackMessage, DocumentJobRecord
from app.domains.resources.models import utc_now
from app.infrastructure.persistence.file.backend import FilePersistenceBackend
from app.infrastructure.persistence.file.document_jobs import FileDocumentJobCallbackMessageStore
from app.infrastructure.persistence.mysql.backend import MysqlPersistenceBackend, MysqlPersistenceConfig
from app.infrastructure.persistence.mysql.cleanup_locks import MysqlRetentionCleanupLockRepository
from app.infrastructure.persistence.mysql.document_jobs import MysqlDocumentJobCallbackMessageStore
from app.infrastructure.persistence.sqlite.backend import SqlitePersistenceBackend
from app.infrastructure.persistence.sqlite.document_jobs import SqliteDocumentJobCallbackMessageStore
from tests.test_database_job_repository import _FakeMysqlDatabase


def _sample_callback(message_id: str = "doccb_race_01", job_id: str = "docjob_race_01") -> DocumentJobCallbackMessage:
    return DocumentJobCallbackMessage(
        id=message_id,
        job_id=job_id,
        job_retry_count=0,
        dedupe_key=f"dedupe_{message_id}",
        payload={"state": "done", "batch_id": "b1", "data_id": job_id, "full_zip_url": "https://mineru.net/a.zip"},
        trace_id="trace_cb_race",
    )


class CallbackMessageLeaseConcurrencyTests(TestCase):
    """覆盖 File / SQLite 真实并发抢占、过期接管、终态不可覆盖与 fake MySQL 锁形状。"""

    def _assert_lease_lifecycle_contract(self, store_factory) -> None:
        store_a = store_factory()
        store_b = store_factory()
        base_now = utc_now()
        msg = _sample_callback()
        stored, created = store_a.put_or_get_callback_message(msg)
        self.assertTrue(created)
        self.assertEqual(stored.status, "pending")

        # 1. 两个独立连接/实例并发抢占同一 pending 消息，严格只有一个成功。
        barrier = threading.Barrier(2)

        def _claim(store, owner: str):
            barrier.wait(timeout=5.0)
            return store.mark_callback_message_running(
                msg.id,
                attempts=None,
                lease_owner=owner,
                lease_token=f"tok_{owner}",
                leased_at=base_now,
                lease_expires_at=base_now + timedelta(seconds=60),
                updated_at=base_now,
                now=base_now,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(_claim, store_a, "worker-A")
            fut_b = pool.submit(_claim, store_b, "worker-B")
            results = [fut_a.result(timeout=5.0), fut_b.result(timeout=5.0)]

        winners = [item for item in results if item is not None]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        self.assertEqual(winner.status, "running")
        self.assertEqual(winner.attempts, 1)
        self.assertTrue(winner.lease_token)

        # 2. 活跃租约未过期时，再次抢占（哪怕同 owner）或非 Worker 忽略均必须返回 None。
        self.assertIsNone(
            store_b.mark_callback_message_running(
                msg.id,
                attempts=None,
                lease_owner=winner.lease_owner,
                lease_token="tok_reenter",
                leased_at=base_now + timedelta(seconds=5),
                lease_expires_at=base_now + timedelta(seconds=65),
                updated_at=base_now + timedelta(seconds=5),
                now=base_now + timedelta(seconds=5),
            )
        )
        self.assertIsNone(
            store_b.mark_callback_message_ignored(
                msg.id,
                error_code="job_terminal_recovery_cleanup",
                error_message="活跃租约期间不可抢写忽略",
                updated_at=base_now + timedelta(seconds=10),
                allowed_statuses={"pending", "running"},
                require_expired_lease_if_running=True,
                now=base_now + timedelta(seconds=10),
            )
        )

        # 3. 租约过期后允许新持有者接管，attempts 严格递增且颁发新 lease_token。
        expired_now = base_now + timedelta(seconds=61)
        reclaimed = store_b.mark_callback_message_running(
            msg.id,
            attempts=None,
            lease_owner="worker-C",
            lease_token="tok_worker-C",
            leased_at=expired_now,
            lease_expires_at=expired_now + timedelta(seconds=60),
            updated_at=expired_now,
            now=expired_now,
        )
        self.assertIsNotNone(reclaimed)
        assert reclaimed is not None
        self.assertEqual(reclaimed.attempts, 2)
        self.assertEqual(reclaimed.lease_owner, "worker-C")
        self.assertEqual(reclaimed.lease_token, "tok_worker-C")

        # 4. 旧持有者使用旧 owner/token/attempts 提交 processed 或 failed 必被拒绝。
        self.assertIsNone(
            store_a.mark_callback_message_processed(
                msg.id,
                updated_at=expired_now + timedelta(seconds=1),
                expected_lease_owner=winner.lease_owner,
                expected_lease_token=winner.lease_token,
                expected_attempts=winner.attempts,
                allowed_statuses={"running"},
            )
        )
        self.assertIsNone(
            store_a.mark_callback_message_failed(
                msg.id,
                error_code="stale_fail",
                error_message="旧持有者失败不得覆写",
                updated_at=expired_now + timedelta(seconds=1),
                expected_lease_owner=winner.lease_owner,
                expected_lease_token=winner.lease_token,
                expected_attempts=winner.attempts,
                allowed_statuses={"running"},
            )
        )

        # 5. 新持有者凭匹配租约成功提交 processed；此后任何终态覆写与重新抢占均被拒绝。
        processed = store_b.mark_callback_message_processed(
            msg.id,
            updated_at=expired_now + timedelta(seconds=2),
            expected_lease_owner=reclaimed.lease_owner,
            expected_lease_token=reclaimed.lease_token,
            expected_attempts=reclaimed.attempts,
            allowed_statuses={"running"},
        )
        self.assertIsNotNone(processed)
        assert processed is not None
        self.assertEqual(processed.status, "processed")
        self.assertIsNone(processed.lease_token)

        self.assertIsNone(
            store_a.mark_callback_message_failed(
                msg.id,
                error_code="overwrite_attempt",
                error_message="终态不可被 failed 覆盖",
                updated_at=expired_now + timedelta(seconds=3),
            )
        )
        self.assertIsNone(
            store_a.mark_callback_message_ignored(
                msg.id,
                error_code="overwrite_attempt",
                error_message="终态不可被 ignored 覆盖",
                updated_at=expired_now + timedelta(seconds=3),
            )
        )
        self.assertIsNone(
            store_a.mark_callback_message_running(
                msg.id,
                attempts=None,
                lease_owner="worker-D",
                lease_token="tok_worker-D",
                leased_at=expired_now + timedelta(seconds=90),
                lease_expires_at=expired_now + timedelta(seconds=150),
                updated_at=expired_now + timedelta(seconds=90),
                now=expired_now + timedelta(seconds=90),
            )
        )
        final_record = store_a.get_callback_message(msg.id)
        self.assertIsNotNone(final_record)
        assert final_record is not None
        self.assertEqual(final_record.status, "processed")
        self.assertEqual(final_record.attempts, 2)

    def test_file_backend_callback_lease_atomic_concurrency_and_terminal_immutability(self) -> None:
        with TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            FilePersistenceBackend(data_dir, initialize=True)
            self._assert_lease_lifecycle_contract(
                lambda: FileDocumentJobCallbackMessageStore(FilePersistenceBackend(data_dir, initialize=False))
            )

    def test_sqlite_backend_callback_lease_atomic_concurrency_and_terminal_immutability(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "metadata.db"
            SqlitePersistenceBackend(db_path, initialize=True)
            self._assert_lease_lifecycle_contract(
                lambda: SqliteDocumentJobCallbackMessageStore(SqlitePersistenceBackend(db_path, initialize=False))
            )

    def test_fake_mysql_callback_and_lock_enforce_for_update_conditional_update_and_duplicate_retry(self) -> None:
        fake_db = _FakeMysqlDatabase()
        recorded_sql: list[str] = []
        original_connect = fake_db.connect

        def _tracing_connect():
            conn = original_connect()
            orig_cursor = conn.cursor

            def _wrapped_cursor():
                cur = orig_cursor()
                orig_exec = cur.execute

                def _exec(sql: str, params=()):
                    recorded_sql.append(" ".join(sql.split()).lower())
                    return orig_exec(sql, params)

                cur.execute = _exec
                return cur

            conn.cursor = _wrapped_cursor
            return conn

        config = MysqlPersistenceConfig(
            host="127.0.0.1",
            port=3306,
            user="md2word",
            password="secret",
            database="md2word",
            pool_size=0,
            auto_schema_init=True,
        )
        backend = MysqlPersistenceBackend(config, connect_factory=_tracing_connect, initialize=True)
        store = MysqlDocumentJobCallbackMessageStore(backend)
        msg = _sample_callback("doccb_mysql_01", "docjob_mysql_01")
        store.put_or_get_callback_message(msg)
        recorded_sql.clear()

        now = utc_now()
        claimed = store.mark_callback_message_running(
            msg.id,
            attempts=None,
            lease_owner="worker-mysql-1",
            lease_token="tok-mysql-1",
            leased_at=now,
            lease_expires_at=now + timedelta(seconds=60),
            updated_at=now,
            now=now,
        )
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertTrue(any("select payload from document_job_callback_messages where message_id = %s for update" in sql for sql in recorded_sql))
        self.assertTrue(any("update document_job_callback_messages set" in sql and "where message_id = %s and status = %s" in sql for sql in recorded_sql))

        # 模拟锁后状态已变更导致条件 UPDATE rowcount==0，应抛错触发回滚。
        fake_db.document_job_callback_messages[msg.id]["status"] = "processed"
        with patch.object(
            store,
            "_transition_message",
            wraps=store._transition_message,
        ):
            # 手工让 payload 仍为 running 而投影列为 processed，验证 WHERE status = %s 护栏拦截。
            with self.assertRaisesRegex(RuntimeError, "原子更新失败"):
                store.mark_callback_message_processed(
                    msg.id,
                    updated_at=now + timedelta(seconds=1),
                    expected_lease_owner="worker-mysql-1",
                    expected_lease_token="tok-mysql-1",
                    expected_attempts=1,
                    allowed_statuses={"running"},
                )

        # 验证 MysqlRetentionCleanupLockRepository 首次并发插入触发主键冲突后自动重试并观察胜方锁。
        lock_repo = MysqlRetentionCleanupLockRepository(backend)
        recorded_sql.clear()
        first_insert_intercepted = {"done": False}
        orig_insert = lock_repo._insert_new_lock

        def _simulate_concurrent_insert(connection, record):
            if not first_insert_intercepted["done"]:
                first_insert_intercepted["done"] = True
                # 另一实例抢先插入并提交同一锁行，当前事务插入撞主键冲突。
                other_winner = record.model_copy(update={"owner_id": "other-api-instance"})
                orig_insert(connection, other_winner)
                raise ValueError("主键冲突。")
            return orig_insert(connection, record)

        with patch.object(lock_repo, "_insert_new_lock", side_effect=_simulate_concurrent_insert):
            attempt = lock_repo.try_acquire_lock(
                "document_job_startup_recovery:full",
                owner_id="this-api-instance",
                ttl_seconds=120,
                now=now,
            )
        self.assertFalse(attempt.acquired)
        self.assertEqual(attempt.reason, "lock_held")
        assert attempt.record is not None
        self.assertEqual(attempt.record.owner_id, "other-api-instance")
        self.assertTrue(any("from file_retention_cleanup_locks where lock_name in" in sql and "for update" in sql for sql in recorded_sql))

        # 验证冷表首次抢锁遇 InnoDB 1213 死锁自动重试并观察胜方锁；1205 锁等待超时不被误吞。
        deadlock_intercepted = {"done": False}

        def _simulate_innodb_deadlock(connection, record):
            if not deadlock_intercepted["done"]:
                deadlock_intercepted["done"] = True
                orig_insert(connection, record.model_copy(update={"owner_id": "deadlock-winner"}))
                raise RuntimeError(1213, "Deadlock found when trying to get lock; try restarting transaction")
            return orig_insert(connection, record)

        with patch.object(lock_repo, "_insert_new_lock", side_effect=_simulate_innodb_deadlock):
            deadlock_attempt = lock_repo.try_acquire_lock(
                "document_job_startup_recovery:worker_polling",
                owner_id="deadlock-loser",
                ttl_seconds=120,
                now=now,
            )
        self.assertFalse(deadlock_attempt.acquired)
        self.assertEqual(deadlock_attempt.reason, "lock_held")
        assert deadlock_attempt.record is not None
        self.assertEqual(deadlock_attempt.record.owner_id, "deadlock-winner")

        with patch.object(
            lock_repo,
            "_insert_new_lock",
            side_effect=RuntimeError(1205, "Lock wait timeout exceeded"),
        ):
            with self.assertRaisesRegex(RuntimeError, "1205"):
                lock_repo.try_acquire_lock(
                    "document_job_startup_recovery:timeout_probe",
                    owner_id="timeout-owner",
                    ttl_seconds=120,
                    now=now,
                )

        # 验证 refresh_lock 在时间戳与 TTL 完全不变时跳过无意义 UPDATE（兼容 PyMySQL 无 CLIENT_FOUND_ROWS）。
        recorded_sql.clear()
        same_refresh = lock_repo.refresh_lock(
            "document_job_startup_recovery:worker_polling",
            owner_id="deadlock-winner",
            fencing_token=1,
            ttl_seconds=120,
            now=now,
        )
        self.assertIsNotNone(same_refresh)
        self.assertFalse(any(sql.startswith("update file_retention_cleanup_locks") for sql in recorded_sql))

    def test_mineru_execution_uses_instance_owner_and_emits_no_duplicate_events_on_lost_lease(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "metadata.db"
            backend = SqlitePersistenceBackend(db_path, initialize=True)
            store = SqliteDocumentJobCallbackMessageStore(backend)
            now = utc_now()
            job = DocumentJobRecord(
                id="docjob_exec_01",
                tenant_id="tenant_default",
                company_id="company_default",
                created_by="user_operator",
                source_file_id="file_src_01",
                template_version_id="default@2",
                status="running",
                stage="parsing",
                mineru_batch_id="b1",
                mineru_data_id="docjob_exec_01",
                created_at=now,
                updated_at=now,
            )
            msg = DocumentJobCallbackMessage(
                id="doccb_exec_01",
                job_id=job.id,
                job_retry_count=0,
                dedupe_key="dedupe_exec_01",
                payload={"state": "running", "batch_id": "b1", "data_id": job.id, "full_zip_url": None},
                trace_id="trace_exec",
            )
            store.put_or_get_callback_message(msg)

            jobs_repo = Mock()
            jobs_repo.get_document_job.return_value = job
            lifecycle = Mock()
            execution = MinerUExecution(
                settings=Settings(_env_file=None, app_env="test", data_dir=tmp),
                job_repository=jobs_repo,
                file_repository=Mock(),
                file_service=Mock(),
                lifecycle=lifecycle,
                callback_message_store=store,
                mineru_config_resolver=Mock(),
                mineru_client_factory=Mock(),
            )

            # 1. 验证实例级 lease_owner 不再写死为 document_jobs_worker，且支持 JOBS_WORKER_ID。
            with patch.dict(os.environ, {"JOBS_WORKER_ID": "celery-worker-node-7"}, clear=False):
                self.assertEqual(execution._callback_lease_owner(), "celery-worker-node-7")
            with patch.dict(os.environ, {"JOBS_WORKER_ID": ""}, clear=False):
                owner = execution._callback_lease_owner()
                self.assertNotEqual(owner, "document_jobs_worker")
                self.assertTrue(owner.startswith("worker:"))

            # 2. 在 Worker 抢占后、提交 processed 前模拟租约过期并被他人处理完毕 -> 原 Worker 不得写重复事件。
            orig_running = store.mark_callback_message_running

            def _claim_then_steal(*args, **kwargs):
                claimed_msg = orig_running(*args, **kwargs)
                assert claimed_msg is not None
                stolen_now = claimed_msg.lease_expires_at + timedelta(seconds=5)
                reclaimed = orig_running(
                    claimed_msg.id,
                    attempts=None,
                    lease_owner="other-worker",
                    lease_token="tok-other",
                    leased_at=stolen_now,
                    lease_expires_at=stolen_now + timedelta(seconds=60),
                    updated_at=stolen_now,
                    now=stolen_now,
                )
                assert reclaimed is not None
                store.mark_callback_message_processed(
                    reclaimed.id,
                    updated_at=stolen_now + timedelta(seconds=1),
                    expected_lease_owner="other-worker",
                    expected_lease_token="tok-other",
                    expected_attempts=reclaimed.attempts,
                    allowed_statuses={"running"},
                )
                return claimed_msg

            with patch.object(store, "mark_callback_message_running", side_effect=_claim_then_steal):
                execution.process_replayable_callback_messages(job, trace_id="trace_exec")

            lifecycle.record_event.assert_not_called()
            final_msg = store.get_callback_message(msg.id)
            assert final_msg is not None
            self.assertEqual(final_msg.status, "processed")
            self.assertEqual(final_msg.lease_owner, "other-worker")

    def test_enqueue_canceled_job_does_not_settle_active_lease_and_worker_exception_marks_callback_failed(self) -> None:
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "metadata.db"
            backend = SqlitePersistenceBackend(db_path, initialize=True)
            store = SqliteDocumentJobCallbackMessageStore(backend)
            now = utc_now()
            canceled_job = DocumentJobRecord(
                id="docjob_cancel_race_01",
                tenant_id="tenant_default",
                company_id="company_default",
                created_by="user_operator",
                source_file_id="file_src_cancel",
                template_version_id="default@2",
                status="canceled",
                stage="canceled",
                mineru_batch_id="b_cancel",
                mineru_data_id="docjob_cancel_race_01",
                created_at=now,
                updated_at=now,
            )
            lifecycle = Mock()
            jobs_repo = Mock()
            jobs_repo.get_document_job.return_value = canceled_job
            execution = MinerUExecution(
                settings=Settings(_env_file=None, app_env="test", data_dir=tmp),
                job_repository=jobs_repo,
                file_repository=Mock(),
                file_service=Mock(),
                lifecycle=lifecycle,
                callback_message_store=store,
                mineru_config_resolver=Mock(),
                mineru_client_factory=Mock(),
            )

            # 1. 先构造处于活跃未过期 running 租约的同一 dedupe_key callback。
            payload = {"state": "done", "batch_id": "b_cancel", "data_id": canceled_job.id, "full_zip_url": "https://mineru.net/c.zip"}
            normalized = execution._build_callback_message_payload(canceled_job, payload)
            dedupe = execution._build_callback_dedupe_key(job_id=canceled_job.id, retry_count=0, payload=normalized)
            active_msg = DocumentJobCallbackMessage(
                id="doccb_cancel_active",
                job_id=canceled_job.id,
                job_retry_count=0,
                dedupe_key=dedupe,
                payload=normalized,
                status="pending",
            )
            store.put_or_get_callback_message(active_msg)
            claimed = store.mark_callback_message_running(
                active_msg.id,
                attempts=None,
                lease_owner="live-worker-1",
                lease_token="tok-live-1",
                leased_at=now,
                lease_expires_at=now + timedelta(seconds=600),
                updated_at=now,
                now=now,
            )
            assert claimed is not None

            # 重复 callback 到达已取消任务时，活跃租约不可被覆盖，且绝不可提前调用 settle_cancellation_if_ready。
            _, returned_msg, created, should_wake = execution.enqueue_mineru_callback_for_job(canceled_job, payload, trace_id="t_cancel")
            self.assertFalse(created)
            self.assertFalse(should_wake)
            self.assertEqual(returned_msg.status, "running")
            lifecycle.settle_cancellation_if_ready.assert_not_called()

            # 2. Worker 持租约下载抛异常时，须按租约 CAS 终结 callback 为 failed（消除 900s 幽灵租约）并继续向上抛错。
            parsing_job = canceled_job.model_copy(update={"id": "docjob_dl_fail_01", "status": "running", "stage": "parsing", "mineru_data_id": "docjob_dl_fail_01"})
            jobs_repo.get_document_job.return_value = parsing_job
            fail_msg = DocumentJobCallbackMessage(
                id="doccb_dl_fail_01",
                job_id=parsing_job.id,
                job_retry_count=0,
                dedupe_key="dedupe_dl_fail_01",
                payload={"state": "done", "batch_id": "b_cancel", "data_id": parsing_job.id, "full_zip_url": "https://mineru.net/fail.zip"},
            )
            store.put_or_get_callback_message(fail_msg)
            with patch.object(
                execution,
                "_download_and_register_mineru_result",
                side_effect=RuntimeError("network down https://secret-token@mineru.net"),
            ):
                with self.assertRaisesRegex(RuntimeError, "network down"):
                    execution.process_replayable_callback_messages(parsing_job, trace_id="t_dl_fail")

            persisted = store.get_callback_message(fail_msg.id)
            assert persisted is not None
            self.assertEqual(persisted.status, "failed")
            self.assertEqual(persisted.error_code, "mineru_callback_execution_failed")
            self.assertIn("RuntimeError", persisted.error_message or "")
            self.assertNotIn("secret-token", persisted.error_message or "")
            self.assertIsNone(persisted.lease_owner)
            self.assertIsNone(persisted.lease_token)
