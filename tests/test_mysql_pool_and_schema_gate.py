"""第二批 R2：MySQL 轻量有界连接池、超时、TLS 与 Schema 迁移门禁回归测试。"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import ssl
import threading
import time
import unittest
from unittest.mock import Mock, patch
import weakref

from app.core.config import REPO_ROOT, Settings
from app.infrastructure.persistence.factory import build_persistence_adapters
from app.infrastructure.persistence.mysql.backend import (
    MysqlPersistenceBackend,
    MysqlPersistenceConfig,
)
from app.infrastructure.persistence.mysql.schema import (
    MYSQL_SCHEMA_BACKFILL_VERSION,
    MYSQL_SCHEMA_MIGRATION_LOCK_NAME,
    MYSQL_SCHEMA_VERSION,
    MysqlIndexBackfillError,
    backfill_mysql_index_columns,
    initialize_schema,
    mysql_schema_migration_lock_name,
    verify_mysql_backfill_zero_drift,
    verify_schema_version,
)
from app.main import build_runtime
from app.workers import document_tasks
from scripts.ops import migrate_mysql_schema
from tests.test_database_job_repository import _FakeMysqlDatabase


class _PoolTestConnection:
    """可追踪 ping/commit/rollback/close 与按需注入断连故障的测试连接。"""

    def __init__(self, conn_id: int, *, fail_ping: bool = False) -> None:
        self.conn_id = conn_id
        self.fail_ping = fail_ping
        self.ping_calls = 0
        self.commit_calls = 0
        self.rollback_calls = 0
        self.close_calls = 0
        self.closed = False

    def ping(self, reconnect: bool = False) -> None:
        self.ping_calls += 1
        if self.fail_ping or self.closed:
            raise ConnectionError(f"conn-{self.conn_id} disconnected")

    def commit(self) -> None:
        self.commit_calls += 1

    def rollback(self) -> None:
        self.rollback_calls += 1

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True


class _LockControllingCursor:
    """记录 SQL 并精确控制 GET_LOCK/RELEASE_LOCK 返回值与 schema_migrations 行的轻量游标。"""

    def __init__(
        self,
        lock_result: object,
        *,
        release_result: object = None,
        fail_release: bool = False,
        versions: set[str] | None = None,
        table_exists: bool = True,
        events: list[str] | None = None,
    ) -> None:
        self.lock_result = lock_result
        self.release_result = {"lock_released": 1} if release_result is None else release_result
        self.fail_release = fail_release
        self.versions = set(versions or ())
        self.table_exists = table_exists
        self.events = events if events is not None else []
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        self._last_row: object = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, sql: str, params: tuple[object, ...] = ()) -> None:
        self.executed.append((sql, params))
        normalized = " ".join(sql.lower().split())
        if normalized.startswith("select get_lock("):
            self.events.append("get_lock")
            self._last_row = self.lock_result
        elif normalized.startswith("select release_lock("):
            self.events.append("release_lock")
            if self.fail_release:
                raise RuntimeError("模拟释放迁移锁异常")
            self._last_row = self.release_result
        elif normalized.startswith("select count(*)"):
            self._last_row = {"column_count": 1, "index_count": 1}
        elif normalized.startswith("insert into schema_migrations"):
            self.events.append("insert_migration")
            self.table_exists = True
            self.versions.add(str(params[0]))
            self._last_row = None
        elif normalized.startswith("select version from schema_migrations"):
            if not self.table_exists:
                raise RuntimeError("Table 'schema_migrations' doesn't exist")
            version = str(params[0])
            self._last_row = {"version": version} if version in self.versions else None
        else:
            self._last_row = None

    def fetchone(self):
        return self._last_row

    def fetchall(self):
        return []


class _LockControllingConnection:
    def __init__(self, cursor: _LockControllingCursor) -> None:
        self._cursor = cursor
        self.commits = 0
        self.rollbacks = 0
        self.closes = 0
        self.closed = False

    def cursor(self):
        return self._cursor

    def commit(self) -> None:
        self.commits += 1
        self._cursor.events.append("commit")

    def rollback(self) -> None:
        self.rollbacks += 1
        self._cursor.events.append("rollback")

    def close(self) -> None:
        self.closes += 1
        self.closed = True


class MysqlConnectionPoolTests(unittest.TestCase):
    """验证标准库有界连接池的复用、过期回收、pre-ping、异常销毁、溢出与并发超时。"""

    def _base_config(self, **overrides) -> MysqlPersistenceConfig:
        kwargs = {
            "host": "127.0.0.1",
            "port": 3306,
            "user": "md2word",
            "password": "synthetic-db-password",
            "database": "md2word",
            "pool_size": 1,
            "pool_max_overflow": 1,
            "pool_recycle_seconds": 60,
            "pool_timeout_seconds": 0.2,
        }
        kwargs.update(overrides)
        return MysqlPersistenceConfig(**kwargs)

    def test_pool_reuses_idle_connection_drops_overflow_and_closes_on_shutdown(self) -> None:
        created: list[_PoolTestConnection] = []

        def factory() -> _PoolTestConnection:
            conn = _PoolTestConnection(len(created) + 1)
            created.append(conn)
            return conn

        backend = MysqlPersistenceBackend(self._base_config(pool_size=1, pool_max_overflow=1), connect_factory=factory, initialize=False)

        # 顺序两次借出应复用同一物理连接并触发 pre-ping。
        with backend.connect() as first:
            first_id = first.conn_id
        with backend.connect() as second:
            self.assertEqual(second.conn_id, first_id)
            self.assertEqual(second.ping_calls, 1)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].close_calls, 0)

        # read_session 零读取不得借用连接；多次读取复用同一物理连接并独立提交。
        with backend.read_session():
            pass
        self.assertEqual(len(created), 1)
        with backend.read_session() as read_connect:
            with read_connect() as c1:
                self.assertEqual(c1.conn_id, 1)
            with read_connect() as c2:
                self.assertEqual(c2.conn_id, 1)
        self.assertEqual(created[0].commit_calls, 4)

        # 并发占用 2 条（1 base + 1 overflow）：overflow 归还时直接关闭，base 留在池中。
        with backend.connect() as c_base:
            with backend.connect() as c_overflow:
                self.assertNotEqual(c_base.conn_id, c_overflow.conn_id)
            self.assertEqual(c_overflow.close_calls, 0)  # 此时空闲槽空着，先入池
        # 第二条归还时空闲池已满（pool_size=1），因此被直接关闭。
        self.assertEqual(c_base.close_calls + c_overflow.close_calls, 1)

        # 关闭后端必须释放所有空闲连接并拒绝后续借用。
        backend.close()
        self.assertTrue(all(conn.closed for conn in created))
        with self.assertRaisesRegex(RuntimeError, "连接池已关闭"):
            with backend.connect():
                pass

    def test_pool_recycles_expired_replaces_dead_ping_and_destroys_dirty_connection(self) -> None:
        now = [100.0]
        created: list[_PoolTestConnection] = []

        def factory() -> _PoolTestConnection:
            conn = _PoolTestConnection(len(created) + 1)
            created.append(conn)
            return conn

        backend = MysqlPersistenceBackend(
            self._base_config(pool_size=2, pool_max_overflow=0, pool_recycle_seconds=30),
            connect_factory=factory,
            initialize=False,
            pool_clock=lambda: now[0],
        )

        # 1. 超过 pool_recycle_seconds 后必须关闭旧连并新建
        with backend.connect() as conn1:
            self.assertEqual(conn1.conn_id, 1)
        now[0] += 35.0
        with backend.connect() as conn2:
            self.assertEqual(conn2.conn_id, 2)
        self.assertTrue(created[0].closed)

        # 2. pre-ping 失败的僵尸连接必须被关闭并替换为新连
        created[1].fail_ping = True
        with backend.connect() as conn3:
            self.assertEqual(conn3.conn_id, 3)
        self.assertTrue(created[1].closed)

        # 3. 事务块内抛出异常必须回滚并立即销毁物理连接，绝不放回池中
        with self.assertRaisesRegex(ValueError, "模拟事务异常"):
            with backend.connect() as dirty:
                self.assertEqual(dirty.conn_id, 3)
                raise ValueError("模拟事务异常")
        self.assertEqual(created[2].rollback_calls, 1)
        self.assertTrue(created[2].closed)

        with backend.connect() as fresh:
            self.assertEqual(fresh.conn_id, 4)

    def test_pool_blocks_and_times_out_when_capacity_exhausted(self) -> None:
        created: list[_PoolTestConnection] = []

        def factory() -> _PoolTestConnection:
            conn = _PoolTestConnection(len(created) + 1)
            created.append(conn)
            return conn

        backend = MysqlPersistenceBackend(
            self._base_config(pool_size=1, pool_max_overflow=0, pool_timeout_seconds=0.08),
            connect_factory=factory,
            initialize=False,
        )

        entered = threading.Event()
        release = threading.Event()

        def holder() -> None:
            with backend.connect():
                entered.set()
                release.wait(timeout=2.0)

        t = threading.Thread(target=holder)
        t.start()
        self.assertTrue(entered.wait(timeout=2.0))
        try:
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                with backend.connect():
                    pass
            self.assertGreaterEqual(time.monotonic() - start, 0.05)
        finally:
            release.set()
            t.join(timeout=2.0)

        # 归还后即可正常复用。
        with backend.connect() as conn:
            self.assertEqual(conn.conn_id, 1)

    def test_pool_no_lost_wakeup_at_deadline_and_handles_factory_failure_and_close_while_waiting(self) -> None:
        # 1. 建连异常必须释放 _creating 占位，不得导致后续请求误超时。
        attempts = [0]

        def flaky_factory() -> _PoolTestConnection:
            attempts[0] += 1
            if attempts[0] == 1:
                raise ConnectionError("首次建连失败")
            return _PoolTestConnection(attempts[0])

        backend_flaky = MysqlPersistenceBackend(
            self._base_config(pool_size=1, pool_max_overflow=0, pool_timeout_seconds=0.1),
            connect_factory=flaky_factory,
            initialize=False,
        )
        with self.assertRaisesRegex(ConnectionError, "首次建连失败"):
            with backend_flaky.connect():
                pass
        with backend_flaky.connect() as conn:
            self.assertEqual(conn.conn_id, 2)

        # 2. 等待者在 deadline 边界被 release() 唤醒时，必须直接取走空闲连接而非误报 TimeoutError 丢唤醒。
        clock_now = [0.0]
        created: list[_PoolTestConnection] = []

        def factory() -> _PoolTestConnection:
            conn = _PoolTestConnection(len(created) + 1)
            created.append(conn)
            return conn

        backend = MysqlPersistenceBackend(
            self._base_config(pool_size=1, pool_max_overflow=0, pool_timeout_seconds=0.5),
            connect_factory=factory,
            initialize=False,
            pool_clock=lambda: clock_now[0],
        )
        waiter_result: list[object] = []

        def waiter() -> None:
            try:
                with backend.connect() as conn:
                    waiter_result.append(conn.conn_id)
            except BaseException as exc:
                waiter_result.append(exc)

        with backend.connect():
            t_wait = threading.Thread(target=waiter)
            t_wait.start()
            # 等到 waiter 进入 Condition.wait，随后把时钟推进到已超过 deadline 再归还连接。
            time.sleep(0.05)
            clock_now[0] = 10.0
        t_wait.join(timeout=2.0)
        self.assertEqual(waiter_result, [1])

        # 2b. 空闲连接 pre-ping 抛出 BaseException 时必须关闭物理连接并归还 _checked_out 槽位。
        ping_interrupt_backend = MysqlPersistenceBackend(
            self._base_config(pool_size=1, pool_max_overflow=0, pool_timeout_seconds=0.1),
            connect_factory=factory,
            initialize=False,
        )
        with ping_interrupt_backend.connect() as c_before:
            c_before_id = c_before.conn_id
        c_before.ping = Mock(side_effect=KeyboardInterrupt("模拟 ping 中断"))
        with self.assertRaises(KeyboardInterrupt):
            with ping_interrupt_backend.connect():
                pass
        self.assertTrue(c_before.closed)
        with ping_interrupt_backend.connect() as c_after:
            self.assertNotEqual(c_after.conn_id, c_before_id)

        # 3. 等待期间连接池被 close()：等待者必须收到连接池已关闭 RuntimeError 而非 TimeoutError。
        close_waiter_result: list[object] = []
        clock_now[0] = 0.0

        def close_waiter() -> None:
            try:
                with backend.connect():
                    close_waiter_result.append("unexpected")
            except BaseException as exc:
                close_waiter_result.append(exc)

        with backend.connect():
            t_close = threading.Thread(target=close_waiter)
            t_close.start()
            time.sleep(0.05)
            clock_now[0] = 10.0
            backend.close()
        t_close.join(timeout=2.0)
        self.assertEqual(len(close_waiter_result), 1)
        self.assertIsInstance(close_waiter_result[0], RuntimeError)

    def test_pool_no_reference_cycle_fork_isolation_and_read_session_post_commit_error(self) -> None:
        created: list[_PoolTestConnection] = []

        def factory() -> _PoolTestConnection:
            conn = _PoolTestConnection(len(created) + 1)
            created.append(conn)
            return conn

        # 1. 无 backend <-> pool 引用环：删除引用后弱引用立即失效，无需依赖循环 GC。
        ephemeral = MysqlPersistenceBackend(self._base_config(pool_size=1), initialize=False)
        ref = weakref.ref(ephemeral)
        del ephemeral
        self.assertIsNone(ref())

        # 2. 模拟 prefork 子进程 PID 变化：子进程绝不关闭父进程连接，而是新建自身连接。
        backend = MysqlPersistenceBackend(self._base_config(pool_size=1), connect_factory=factory, initialize=False)
        with backend.connect() as parent_conn:
            self.assertEqual(parent_conn.conn_id, 1)
        self.assertFalse(parent_conn.closed)
        with patch("app.infrastructure.persistence.mysql.backend.os.getpid", return_value=999999):
            with backend.connect() as child_conn:
                self.assertEqual(child_conn.conn_id, 2)
            backend.close()
        # 父进程连接未被子进程 close() 误关。
        self.assertFalse(parent_conn.closed)

        # 3. read_session 在正常 commit 后的业务异常不得销毁健康池连接；但 DB 异常后禁止同会话继续复用脏连。
        backend_rs = MysqlPersistenceBackend(self._base_config(pool_size=1), connect_factory=factory, initialize=False)
        with self.assertRaisesRegex(ValueError, "提交后业务异常"):
            with backend_rs.read_session() as read_connect:
                with read_connect() as conn_ok:
                    ok_id = conn_ok.conn_id
                raise ValueError("提交后业务异常")
        with backend_rs.connect() as reused:
            self.assertEqual(reused.conn_id, ok_id)

        with backend_rs.read_session() as read_connect:
            with self.assertRaisesRegex(RuntimeError, "SQL 失败"):
                with read_connect():
                    raise RuntimeError("SQL 失败")
            with self.assertRaisesRegex(RuntimeError, "不能继续复用"):
                with read_connect():
                    pass

    def test_worker_ready_and_build_runtime_failure_always_close_persistence_adapters(self) -> None:
        # 1. Celery worker_ready 恢复后（含异常路径）必须释放持久化连接池。
        fake_runtime = Mock()
        fake_runtime.document_job_recovery_service.run_startup_recovery.side_effect = RuntimeError("恢复异常")
        with patch.object(document_tasks, "Settings", return_value=Settings(_env_file=None, mineru_callback_url="")), patch.object(
            document_tasks, "build_runtime", return_value=fake_runtime
        ):
            with self.assertRaisesRegex(RuntimeError, "恢复异常"):
                document_tasks.recover_mineru_polling_jobs()
        fake_runtime.persistence_adapters.close.assert_called_once()

        # 2. worker_process_shutdown 在缓存为空时不触发 build_runtime。
        document_tasks._ACTIVE_TASK_RUNTIMES.clear()
        document_tasks._task_runtime.cache_clear()
        with patch.object(document_tasks, "build_runtime", side_effect=AssertionError("空闲退出不应装配 Runtime")):
            document_tasks._close_task_runtime()

        # 3. build_runtime 装配后续服务失败时必须立即关闭已创建的 adapters 与队列（含队列 close 抛错）。
        fake_adapters = Mock()
        with patch("app.main.build_persistence_adapters", return_value=fake_adapters), patch(
            "app.main.build_platform_services", side_effect=RuntimeError("平台装配失败")
        ):
            with self.assertRaisesRegex(RuntimeError, "平台装配失败"):
                build_runtime(Settings(_env_file=None, app_env="test"), initialize=False)
        fake_adapters.close.assert_called_once()

        fake_adapters_2 = Mock()
        fake_pipeline = Mock()
        fake_pipeline.document_job_task_queue.close.side_effect = RuntimeError("queue close failed")
        fake_pipeline.translation_batch_task_queue.close.return_value = None
        with patch("app.main.build_persistence_adapters", return_value=fake_adapters_2), patch(
            "app.main.build_platform_services", return_value=Mock()
        ), patch(
            "app.main.build_document_pipeline", return_value=fake_pipeline
        ), patch(
            "app.main.build_terminology_services", side_effect=RuntimeError("术语装配失败")
        ):
            with self.assertRaisesRegex(RuntimeError, "术语装配失败"):
                build_runtime(Settings(_env_file=None, app_env="test"), initialize=False)
        fake_pipeline.document_job_task_queue.close.assert_called_once()
        fake_pipeline.translation_batch_task_queue.close.assert_called_once()
        fake_adapters_2.close.assert_called_once()

    def test_pymysql_connection_passes_read_write_timeouts_and_tls_context(self) -> None:
        captured: list[dict[str, object]] = []

        class _FakePyMySQL:
            class cursors:
                DictCursor = object()

            @staticmethod
            def connect(**kwargs):
                captured.append(kwargs)
                return _PoolTestConnection(1)

        config = self._base_config(
            connect_timeout_seconds=12,
            read_timeout_seconds=45,
            write_timeout_seconds=50,
            ssl_enabled=True,
            ssl_verify_cert=True,
            pool_size=0,
        )
        backend = MysqlPersistenceBackend(config, initialize=False)
        with patch("app.infrastructure.persistence.mysql.backend.pymysql", _FakePyMySQL):
            with backend.connect():
                pass

        self.assertEqual(len(captured), 1)
        params = captured[0]
        self.assertEqual(params["connect_timeout"], 12)
        self.assertEqual(params["read_timeout"], 45)
        self.assertEqual(params["write_timeout"], 50)
        ssl_ctx = params["ssl"]
        self.assertIsInstance(ssl_ctx, ssl.SSLContext)
        self.assertTrue(ssl_ctx.check_hostname)
        self.assertEqual(ssl_ctx.verify_mode, ssl.CERT_REQUIRED)

        # 关闭证书校验时应显式设置 CERT_NONE
        config_noverify = self._base_config(ssl_enabled=True, ssl_verify_cert=False, pool_size=0)
        backend_noverify = MysqlPersistenceBackend(config_noverify, initialize=False)
        with patch("app.infrastructure.persistence.mysql.backend.pymysql", _FakePyMySQL):
            with backend_noverify.connect():
                pass
        ssl_ctx_no = captured[1]["ssl"]
        self.assertIsInstance(ssl_ctx_no, ssl.SSLContext)
        self.assertFalse(ssl_ctx_no.check_hostname)
        self.assertEqual(ssl_ctx_no.verify_mode, ssl.CERT_NONE)


class MysqlSchemaGateTests(unittest.TestCase):
    """验证 schema_migrations、GET_LOCK 迁移锁、auto_schema_init=False 零 DDL 门禁与独立迁移 CLI。"""

    def test_initialize_schema_requires_get_lock_and_releases_it(self) -> None:
        # 1. GET_LOCK 返回 0（争锁超时）时绝不执行任何 DDL
        blocked_cursor = _LockControllingCursor({"lock_acquired": 0})
        blocked_conn = _LockControllingConnection(blocked_cursor)
        with self.assertRaisesRegex(RuntimeError, "迁移锁超时或失败"):
            initialize_schema(blocked_conn)
        self.assertEqual(len(blocked_cursor.executed), 1)
        self.assertIn("GET_LOCK", blocked_cursor.executed[0][0])
        self.assertEqual(blocked_cursor.executed[0][1][0], MYSQL_SCHEMA_MIGRATION_LOCK_NAME)

        # 2. GET_LOCK 返回 None 时同样失败关闭
        null_cursor = _LockControllingCursor({"lock_acquired": None})
        with self.assertRaisesRegex(RuntimeError, "迁移锁超时或失败"):
            initialize_schema(_LockControllingConnection(null_cursor))
        self.assertEqual(len(null_cursor.executed), 1)

        # 3. GET_LOCK 返回 1 时必须先提交 schema_migrations DML 再释放锁（commit < release_lock）。
        ok_cursor = _LockControllingCursor({"lock_acquired": 1})
        ok_conn = _LockControllingConnection(ok_cursor)
        initialize_schema(ok_conn)
        self.assertIn(MYSQL_SCHEMA_VERSION, ok_cursor.versions)
        self.assertIn("RELEASE_LOCK", ok_cursor.executed[-1][0])
        self.assertLess(ok_cursor.events.index("insert_migration"), ok_cursor.events.index("commit"))
        self.assertLess(ok_cursor.events.index("commit"), ok_cursor.events.index("release_lock"))

        # 4. 池化模式下 RELEASE_LOCK 返回非 1 或抛错时不得吞错，且必须销毁物理连接以免锁滞留池中。
        bad_release_cursor = _LockControllingCursor({"lock_acquired": 1}, release_result={"lock_released": 0})
        bad_release_conn = _LockControllingConnection(bad_release_cursor)
        pooled_backend = MysqlPersistenceBackend(
            MysqlPersistenceConfig("127.0.0.1", 3306, "md2word", "pw", "db_alpha", pool_size=1),
            connect_factory=lambda: bad_release_conn,
            initialize=False,
        )
        with self.assertRaisesRegex(RuntimeError, "释放 MySQL schema 迁移锁失败"):
            pooled_backend.initialize_schema()
        self.assertTrue(bad_release_conn.closed)

        # 5. 按库名隔离的迁移锁名称不同且满足 MySQL 64 字符长度上限；相对 CA 路径按 REPO_ROOT 解析。
        lock_a = mysql_schema_migration_lock_name("md2word_prod")
        lock_b = mysql_schema_migration_lock_name("md2word_staging")
        self.assertNotEqual(lock_a, lock_b)
        self.assertLessEqual(len(lock_a), 64)
        ca_settings = Settings(_env_file=None, jobs_mysql_ssl_ca_path="deploy/certs/ca.pem")
        self.assertEqual(ca_settings.jobs_mysql_ssl_ca_file_path, (REPO_ROOT / "deploy/certs/ca.pem").resolve())

    def test_auto_schema_init_false_executes_zero_ddl_and_enforces_version(self) -> None:
        fake_db = _FakeMysqlDatabase()
        settings = Settings(
            _env_file=None,
            app_env="test",
            jobs_repository_backend="mysql",
            jobs_mysql_auto_schema_init=False,
            jobs_mysql_pool_size=4,
        )

        # 1. 空库启动且 auto_schema_init=False：零 DDL 且失败关闭
        with self.assertRaisesRegex(RuntimeError, "migrate_mysql_schema.py"):
            build_persistence_adapters(settings, mysql_connect_factory=fake_db.connect, initialize=True)
        self.assertFalse(any(sql.startswith(("create table", "alter table")) for sql in fake_db.executed_sql))

        # 2. 先经 migrate_mysql_schema CLI 显式迁移
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = migrate_mysql_schema.main(
                ["--json"],
                settings=settings,
                connect_factory=fake_db.connect,
            )
        self.assertEqual(rc, 0)
        migrated_payload = json.loads(buf.getvalue())
        self.assertEqual(migrated_payload["mode"], "migrated")
        self.assertEqual(migrated_payload["schema_version"], MYSQL_SCHEMA_VERSION)
        self.assertNotIn("password", migrated_payload)

        # 3. --check-only 只读校验通过且不发 DDL
        before_count = len(fake_db.executed_sql)
        buf_check = io.StringIO()
        with redirect_stdout(buf_check):
            rc_check = migrate_mysql_schema.main(
                ["--check-only", "--json"],
                settings=settings,
                connect_factory=fake_db.connect,
            )
        self.assertEqual(rc_check, 0)
        self.assertEqual(json.loads(buf_check.getvalue())["mode"], "check_only")
        new_sql = fake_db.executed_sql[before_count:]
        self.assertFalse(any(sql.startswith(("create table", "alter table", "insert ")) for sql in new_sql))

        # 4. 此时 auto_schema_init=False 启动 API 零 DDL 通过，且注入了 Settings 连接池参数
        before_boot = len(fake_db.executed_sql)
        adapters = build_persistence_adapters(settings, mysql_connect_factory=fake_db.connect, initialize=True)
        boot_sql = fake_db.executed_sql[before_boot:]
        self.assertFalse(any(sql.startswith(("create table", "alter table")) for sql in boot_sql))
        adapters.close()

    def test_verify_schema_version_rejects_mismatched_version_and_cli_rejects_non_mysql(self) -> None:
        mismatch_cursor = _LockControllingCursor({"lock_acquired": 1}, versions={"old-v0"}, table_exists=True)
        with self.assertRaisesRegex(RuntimeError, "schema 版本未就绪"):
            verify_schema_version(_LockControllingConnection(mismatch_cursor))

        non_mysql_settings = Settings(_env_file=None, app_env="test", jobs_repository_backend="file")
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc = migrate_mysql_schema.main(["--check-only"], settings=non_mysql_settings)
        self.assertEqual(rc, 2)

        # 底层驱动/网络异常时应返回退出码 1 并输出脱敏中文错误，不打原始 traceback。
        mysql_settings = Settings(_env_file=None, app_env="test", jobs_repository_backend="mysql")
        err_buf_os = io.StringIO()
        with redirect_stderr(err_buf_os):
            rc_os = migrate_mysql_schema.main(
                ["--check-only"],
                settings=mysql_settings,
                connect_factory=lambda: (_ for _ in ()).throw(OSError("connection refused")),
            )
        self.assertEqual(rc_os, 1)
        self.assertIn("连接或 TLS 初始化异常", err_buf_os.getvalue())

    def test_schema_only_and_batched_backfill_cursor_resume_and_verify_gate(self) -> None:
        fake_db = _FakeMysqlDatabase()
        fake_db.schema_migrations["2026.12.05-v1"] = "2026-12-05T00:00:00+00:00"
        settings = Settings(
            _env_file=None,
            app_env="test",
            jobs_repository_backend="mysql",
            jobs_mysql_auto_schema_init=False,
            jobs_mysql_password="top-secret-db-password",
        )

        # 1. S2 --schema-only：仅执行 DDL 并登记结构版本 v2（保留旧 v1 行，绝不写 backfill_verified），对业务表零 DML。
        out_schema = io.StringIO()
        with redirect_stdout(out_schema):
            rc_schema = migrate_mysql_schema.main(
                ["--schema-only", "--ddl-timeout", "900", "--json"],
                settings=settings,
                connect_factory=fake_db.connect,
            )
        self.assertEqual(rc_schema, 0)
        schema_payload = json.loads(out_schema.getvalue())
        self.assertEqual(schema_payload["mode"], "schema_only")
        self.assertTrue(schema_payload["version_registered"])
        self.assertFalse(schema_payload["backfill_verified_registered"])
        self.assertEqual(schema_payload["ddl_timeout_seconds"], 900)
        self.assertIn("2026.12.05-v1", fake_db.schema_migrations)
        self.assertIn(MYSQL_SCHEMA_VERSION, fake_db.schema_migrations)
        self.assertNotIn(MYSQL_SCHEMA_BACKFILL_VERSION, fake_db.schema_migrations)
        self.assertFalse(
            any(
                sql.startswith(("update document_jobs ", "insert into document_jobs ", "update document_files ", "insert into document_files "))
                for sql in fake_db.executed_sql
            )
        )
        # 结构版本已就绪时 --check-only 通过（支持 Dual-Write 阶段），但 --verify-backfill 与 --check-only --verify-backfill 均必须拒绝放行。
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                migrate_mysql_schema.main(["--check-only"], settings=settings, connect_factory=fake_db.connect),
                0,
            )
        for verify_argv in (["--verify-backfill"], ["--check-only", "--verify-backfill"]):
            with self.subTest(argv=verify_argv), redirect_stderr(io.StringIO()):
                self.assertEqual(
                    migrate_mysql_schema.main(verify_argv, settings=settings, connect_factory=fake_db.connect),
                    1,
                )

        # 2. 注入存量未回填行（含空主键 ""、已归档任务、含 // 路径的文件与发布保护记录）。
        fake_db.document_jobs[""] = {
            "job_id": "",
            "status": "",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps({"id": "", "status": "queued", "source_file_id": "src-0"}),
        }
        fake_db.document_jobs["job-01"] = {
            "job_id": "job-01",
            "status": "",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps(
                {"id": "job-01", "status": "succeeded", "mineru_data_id": "md-1", "source_file_id": "src-1"}
            ),
        }
        fake_db.document_jobs["job-02"] = {
            "job_id": "job-02",
            "status": "",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps({
                "id": "job-02",
                "status": "",
                "archived_at": "2026-12-01T00:00:00Z",
                "mineru_batch_id": "mb-2",
                "source_file_id": "src-2",
            }),
        }
        fake_db.document_files["file-01"] = {
            "file_id": "file-01",
            "job_id": None,
            "file_type": "",
            "normalized_object_key": None,
            "status": "",
            "size_bytes": 0,
            "expires_at_utc_us": None,
            "has_deletion_claim": 0,
            "payload": json.dumps({
                "id": "file-01",
                "job_id": "job-01",
                "file_type": "generated_word",
                "object_key": "document-jobs/t1/job-01/generated_word//file-01/out.docx",
                "status": "uploaded",
                "size_bytes": 2048,
                "expires_at": "2026-12-10T00:00:00Z",
            }),
        }
        fake_db.document_job_publications["pub-01"] = {
            "publication_id": "pub-01",
            "protected_file_ids": json.dumps(["file-01", "src-1"]),
        }

        # 3. --backfill-only --batch-size 2 --max-batches 1：先消费 "" 与 "job-01"，无 GET_LOCK 且短路不扫 document_files。
        sql_before_backfill = len(fake_db.executed_sql)
        out_partial = io.StringIO()
        with redirect_stdout(out_partial):
            rc_partial = migrate_mysql_schema.main(
                ["--backfill-only", "--batch-size", "2", "--max-batches", "1", "--json"],
                settings=settings,
                connect_factory=fake_db.connect,
            )
        self.assertEqual(rc_partial, 1)
        partial_payload = json.loads(out_partial.getvalue())
        self.assertEqual(partial_payload["status"], "partial")
        self.assertEqual(partial_payload["mode"], "partial")
        self.assertFalse(partial_payload["backfill_verified_registered"])
        self.assertTrue(partial_payload["backfill"]["has_more"])
        self.assertEqual(partial_payload["backfill"]["last_job_id"], "job-01")
        self.assertNotIn(MYSQL_SCHEMA_BACKFILL_VERSION, fake_db.schema_migrations)
        self.assertEqual(fake_db.document_jobs[""]["status"], "queued")
        self.assertEqual(fake_db.document_jobs[""]["source_file_id"], "src-0")
        self.assertEqual(fake_db.document_jobs["job-01"]["status"], "succeeded")
        self.assertEqual(fake_db.document_jobs["job-01"]["mineru_data_id"], "md-1")
        self.assertEqual(fake_db.document_jobs["job-01"]["source_file_id"], "src-1")
        self.assertEqual(fake_db.document_jobs["job-02"]["status"], "")
        backfill_sql = fake_db.executed_sql[sql_before_backfill:]
        self.assertFalse(any(sql.startswith("select get_lock(") for sql in backfill_sql))
        self.assertFalse(any("from document_files" in sql for sql in backfill_sql))

        # 4. 误传 --after-job-id 跳过前序未回填行（job-02）时，拒绝登记 backfill_verified 且回填后续两表。
        out_skipped = io.StringIO()
        with redirect_stdout(out_skipped):
            rc_skipped = migrate_mysql_schema.main(
                ["--backfill-only", "--after-job-id", "job-99", "--batch-size", "10", "--json"],
                settings=settings,
                connect_factory=fake_db.connect,
            )
        self.assertEqual(rc_skipped, 1)
        skipped_payload = json.loads(out_skipped.getvalue())
        self.assertEqual(skipped_payload["status"], "error")
        self.assertFalse(skipped_payload["backfill_verified_registered"])
        self.assertEqual(skipped_payload["error"]["reason"], "cursor_offset_requires_full_pass")
        self.assertGreater(skipped_payload["pending_backfill"]["document_jobs"], 0)
        self.assertEqual(skipped_payload["pending_backfill"]["document_files"], 0)
        self.assertNotIn(MYSQL_SCHEMA_BACKFILL_VERSION, fake_db.schema_migrations)
        # file-01 与 pub-01 已被正确回填。
        self.assertEqual(
            fake_db.document_files["file-01"]["normalized_object_key"],
            "document-jobs/t1/job-01/generated_word/file-01/out.docx",
        )
        self.assertEqual(fake_db.document_files["file-01"]["status"], "uploaded")
        self.assertEqual(fake_db.document_files["file-01"]["size_bytes"], 2048)
        self.assertIn(("file-01", "pub-01"), fake_db.document_job_publication_protected_files)
        self.assertIn(("src-1", "pub-01"), fake_db.document_job_publication_protected_files)

        # 5. 从上一成功游标 job-01 续跑完成剩余回填：虽已清零，但因带 --after-job-id 偏移按门禁拒绝直接写里程碑。
        out_resume = io.StringIO()
        with redirect_stdout(out_resume):
            rc_resume = migrate_mysql_schema.main(
                ["--backfill-only", "--after-job-id", "job-01", "--batch-size", "1", "--json"],
                settings=settings,
                connect_factory=fake_db.connect,
            )
        self.assertEqual(rc_resume, 1)
        resume_payload = json.loads(out_resume.getvalue())
        self.assertEqual(resume_payload["error"]["reason"], "cursor_offset_requires_full_pass")
        self.assertNotIn(MYSQL_SCHEMA_BACKFILL_VERSION, fake_db.schema_migrations)
        self.assertEqual(fake_db.document_jobs["job-02"]["status"], "pending")
        self.assertEqual(fake_db.document_jobs["job-02"]["archived"], 1)
        self.assertEqual(fake_db.document_jobs["job-02"]["mineru_batch_id"], "mb-2")
        self.assertEqual(fake_db.document_jobs["job-02"]["source_file_id"], "src-2")

        # 5b. 不带 --after-* 再执行一次全表 --backfill-only：零漂移校验通过后登记 v2 + v2:backfill_verified。
        out_done = io.StringIO()
        with redirect_stdout(out_done):
            rc_done = migrate_mysql_schema.main(
                ["--backfill-only", "--batch-size", "2", "--json"],
                settings=settings,
                connect_factory=fake_db.connect,
            )
        self.assertEqual(rc_done, 0)
        done_payload = json.loads(out_done.getvalue())
        self.assertEqual(done_payload["status"], "ok")
        self.assertEqual(done_payload["mode"], "backfilled")
        self.assertTrue(done_payload["version_registered"])
        self.assertTrue(done_payload["backfill_verified_registered"])
        self.assertEqual(done_payload["pending_backfill"]["document_jobs"], 0)
        self.assertEqual(done_payload["pending_backfill"]["document_files"], 0)
        self.assertTrue(done_payload["verification"]["ok"])
        self.assertIn(MYSQL_SCHEMA_BACKFILL_VERSION, fake_db.schema_migrations)

        # 6. --verify-backfill 与 --check-only --verify-backfill 严格只读且通过；若再出现残留行则返回 1。
        sql_before_verify = len(fake_db.executed_sql)
        out_verify = io.StringIO()
        with redirect_stdout(out_verify):
            rc_verify = migrate_mysql_schema.main(
                ["--verify-backfill", "--json"],
                settings=settings,
                connect_factory=fake_db.connect,
            )
        self.assertEqual(rc_verify, 0)
        verify_payload = json.loads(out_verify.getvalue())
        self.assertEqual(verify_payload["mode"], "verify_backfill")
        self.assertEqual(verify_payload["pending_backfill"]["document_jobs"], 0)
        self.assertEqual(verify_payload["pending_backfill"]["document_files"], 0)
        self.assertFalse(
            any(sql.startswith(("create ", "alter ", "insert ", "update ")) for sql in fake_db.executed_sql[sql_before_verify:])
        )

        fake_db.document_jobs["job-03"] = {
            "job_id": "job-03",
            "status": "",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps({"id": "job-03", "status": "running", "source_file_id": "src-3"}),
        }
        out_verify_fail = io.StringIO()
        with redirect_stdout(out_verify_fail):
            rc_verify_fail = migrate_mysql_schema.main(
                ["--check-only", "--verify-backfill", "--json"],
                settings=settings,
                connect_factory=fake_db.connect,
            )
        self.assertEqual(rc_verify_fail, 1)
        fail_payload = json.loads(out_verify_fail.getvalue())
        self.assertEqual(fail_payload["status"], "error")
        self.assertGreater(fail_payload["pending_backfill"]["document_jobs"], 0)
        self.assertNotIn("top-secret-db-password", out_verify_fail.getvalue())

    def test_backfill_cas_guard_bad_rows_and_cli_argument_validation(self) -> None:
        settings = Settings(
            _env_file=None,
            app_env="test",
            jobs_repository_backend="mysql",
            jobs_mysql_auto_schema_init=False,
        )

        # 1. CAS 守卫：并发写者在 SELECT 后抢先更新状态与 source_file_id，回填 UPDATE 命中 0 行绝不覆盖新状态。
        cas_db = _FakeMysqlDatabase()
        cas_db.document_jobs["job-cas"] = {
            "job_id": "job-cas",
            "status": "",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps({"id": "job-cas", "status": "pending", "source_file_id": "src-cas"}),
        }

        class _ConcurrentWriteConnection:
            def __init__(self, inner) -> None:
                self._inner = inner

            def cursor(self):
                inner_cursor = self._inner.cursor()

                class _ConcurrentCursor:
                    def __enter__(self_c):
                        return self_c

                    def __exit__(self_c, *exc):
                        return None

                    def execute(self_c, sql, params=()):
                        inner_cursor.execute(sql, params)
                        self_c.rowcount = inner_cursor.rowcount

                    def fetchall(self_c):
                        rows = inner_cursor.fetchall()
                        if rows and rows[0].get("job_id") == "job-cas" and "payload" in rows[0]:
                            # 模拟并发写者在回填扫描后、更新前写入了最新终态与 source_file_id。
                            cas_db.document_jobs["job-cas"]["status"] = "succeeded"
                            cas_db.document_jobs["job-cas"]["source_file_id"] = "src-cas"
                        return rows

                    def fetchone(self_c):
                        return inner_cursor.fetchone()

                return _ConcurrentCursor()

            def commit(self) -> None:
                self._inner.commit()

            def rollback(self) -> None:
                self._inner.rollback()

            def close(self) -> None:
                self._inner.close()

        cas_backend = MysqlPersistenceBackend(
            MysqlPersistenceConfig("127.0.0.1", 3306, "md2word", "pw", "db_cas", pool_size=0),
            connect_factory=lambda: _ConcurrentWriteConnection(cas_db.connect()),
            initialize=False,
        )
        summary = backfill_mysql_index_columns(cas_backend.connect, batch_size=10)
        self.assertEqual(summary["updated_rows"], 0)
        self.assertEqual(summary["skipped_concurrent_rows"], 1)
        self.assertEqual(cas_db.document_jobs["job-cas"]["status"], "succeeded")

        # 2. PAD SPACE 空白哨兵 / 缺 source_file_id / 损坏 JSON / 显式空 file status / 损坏 publication JSON 必须 fail-fast 并输出脱敏游标。
        bad_cases = [
            ("document_jobs", "job-b", '{"secret":"不能外泄的业务内容",', "invalid_json"),
            ("document_jobs", "job-b", json.dumps({"id": "job-b", "status": "   ", "source_file_id": "src-b"}), "invalid_status"),
            ("document_jobs", "job-b", json.dumps({"id": "job-b", "status": "pending", "archived_at": "", "source_file_id": "src-b"}), "invalid_archived_at"),
            ("document_jobs", "job-b", json.dumps({"id": "job-b", "status": "pending"}), "invalid_source_file_id"),
            ("document_files", "file-b", json.dumps({"id": "file-b", "file_type": "   ", "object_key": "a/b.pdf"}), "invalid_file_type"),
            ("document_files", "file-b", json.dumps({"id": "file-b", "file_type": "source_pdf", "object_key": "a/b.pdf", "status": "   "}), "invalid_status"),
            ("document_files", "file-b", json.dumps({"id": "file-b", "file_type": "source_pdf", "object_key": "a/" * 400 + "x.pdf"}), "object_key_too_long"),
            ("document_job_publications", "pub-b", "{broken", "invalid_protected_file_ids_json"),
        ]
        for table, bad_id, bad_payload, expected_reason in bad_cases:
            with self.subTest(table=table, reason=expected_reason):
                err_db = _FakeMysqlDatabase()
                with redirect_stdout(io.StringIO()):
                    migrate_mysql_schema.main(["--schema-only"], settings=settings, connect_factory=err_db.connect)
                err_db.document_jobs["job-a"] = {
                    "job_id": "job-a",
                    "status": "",
                    "archived": 0,
                    "mineru_data_id": None,
                    "mineru_batch_id": None,
                    "source_file_id": None,
                    "cancellation_settlement_state": None,
                    "payload": json.dumps({"id": "job-a", "status": "running", "source_file_id": "src-a"}),
                }
                if table == "document_jobs":
                    err_db.document_jobs[bad_id] = {
                        "job_id": bad_id,
                        "status": "",
                        "archived": 0,
                        "mineru_data_id": None,
                        "mineru_batch_id": None,
                        "source_file_id": None,
                        "cancellation_settlement_state": None,
                        "payload": bad_payload,
                    }
                elif table == "document_files":
                    err_db.document_files[bad_id] = {
                        "file_id": bad_id,
                        "job_id": None,
                        "file_type": "",
                        "normalized_object_key": None,
                        "status": "",
                        "size_bytes": 0,
                        "expires_at_utc_us": None,
                        "has_deletion_claim": 0,
                        "payload": bad_payload,
                    }
                else:
                    err_db.document_job_publications[bad_id] = {
                        "publication_id": bad_id,
                        "protected_file_ids": bad_payload,
                    }
                out_err = io.StringIO()
                with redirect_stdout(out_err):
                    rc = migrate_mysql_schema.main(
                        ["--backfill-only", "--batch-size", "1", "--json"],
                        settings=settings,
                        connect_factory=err_db.connect,
                    )
                self.assertEqual(rc, 1)
                err_json = json.loads(out_err.getvalue())
                self.assertEqual(err_json["status"], "error")
                self.assertFalse(err_json["backfill_verified_registered"])
                self.assertEqual(err_json["error"]["table"], table)
                self.assertEqual(err_json["error"]["failed_id"], bad_id)
                self.assertEqual(err_json["error"]["reason"], expected_reason)
                self.assertEqual(err_json["error"]["last_job_id"], "job-a")
                self.assertNotIn("不能外泄的业务内容", out_err.getvalue())
                self.assertNotIn(MYSQL_SCHEMA_BACKFILL_VERSION, err_db.schema_migrations)
                # 直接调用分批回填引擎同样必须抛出结构化脱敏异常 MysqlIndexBackfillError。
                direct_backend = MysqlPersistenceBackend(
                    MysqlPersistenceConfig("127.0.0.1", 3306, "md2word", "pw", "db_err", pool_size=0),
                    connect_factory=err_db.connect,
                    initialize=False,
                )
                with self.assertRaises(MysqlIndexBackfillError) as caught:
                    backfill_mysql_index_columns(direct_backend.connect, batch_size=1)
                self.assertEqual(caught.exception.reason, expected_reason)
                self.assertEqual(caught.exception.failed_id, bad_id)

        # 3. 缺表或缺索引列时直接 --backfill-only 必须报错拦截。
        missing_col_db = _FakeMysqlDatabase()
        missing_col_db.table_columns["document_jobs"] = {"job_id", "payload", "created_at", "updated_at"}
        missing_col_db.table_columns["document_files"] = {"file_id", "payload", "created_at", "updated_at"}
        err_missing = io.StringIO()
        with redirect_stderr(err_missing):
            rc_missing = migrate_mysql_schema.main(
                ["--backfill-only"],
                settings=settings,
                connect_factory=missing_col_db.connect,
            )
        self.assertEqual(rc_missing, 1)
        self.assertIn("索引表结构尚未就绪", err_missing.getvalue())
        self.assertIn("document_job_publication_protected_files", err_missing.getvalue())

        # 4. 参数互斥与越界统一返回退出码 2。
        invalid_argvs = (
            ["--check-only", "--schema-only"],
            ["--schema-only", "--backfill-only"],
            ["--schema-only", "--verify-backfill"],
            ["--backfill-only", "--verify-backfill"],
            ["--check-only", "--after-job-id", "job-1"],
            ["--verify-backfill", "--after-file-id", "file-1"],
            ["--check-only", "--after-publication-id", "pub-1"],
            ["--schema-only", "--max-batches", "1"],
            ["--batch-size", "0"],
            ["--batch-size", "2001"],
            ["--max-batches", "0"],
            ["--lock-timeout", "-1"],
            ["--ddl-timeout", "0"],
        )
        for bad_argv in invalid_argvs:
            with self.subTest(argv=bad_argv):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(migrate_mysql_schema.main(bad_argv, settings=settings), 2)

        # 5. Python API 严格拒绝 bool 与 float 参数；批内第 2 行失败触发回滚且不推进游标；文本模式错误写 stderr；跨表探针故障保留已提交游标。
        for bad_batch_size, bad_max_batches in ((True, None), (1.5, None), (10, True), (10, 1.5)):
            with self.subTest(batch_size=bad_batch_size, max_batches=bad_max_batches):
                with self.assertRaises(ValueError):
                    backfill_mysql_index_columns(
                        cas_backend.connect,
                        batch_size=bad_batch_size,  # type: ignore[arg-type]
                        max_batches=bad_max_batches,  # type: ignore[arg-type]
                    )

        batch_rollback_db = _FakeMysqlDatabase()
        with redirect_stdout(io.StringIO()):
            migrate_mysql_schema.main(["--schema-only"], settings=settings, connect_factory=batch_rollback_db.connect)
        batch_rollback_db.document_jobs["job-1"] = {
            "job_id": "job-1",
            "status": "",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps({"id": "job-1", "status": "running", "source_file_id": "src-1"}),
        }
        batch_rollback_db.document_jobs["job-2"] = {
            "job_id": "job-2",
            "status": "",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps({"id": "job-2", "status": "   ", "source_file_id": "src-2"}),
        }
        rollbacks_before = batch_rollback_db.rollback_count
        err_text_buf = io.StringIO()
        out_text_buf = io.StringIO()
        with redirect_stdout(out_text_buf), redirect_stderr(err_text_buf):
            rc_text = migrate_mysql_schema.main(
                ["--backfill-only", "--batch-size", "2"],
                settings=settings,
                connect_factory=batch_rollback_db.connect,
            )
        self.assertEqual(rc_text, 1)
        self.assertEqual(out_text_buf.getvalue(), "")
        self.assertGreater(batch_rollback_db.rollback_count, rollbacks_before)
        stderr_text = err_text_buf.getvalue()
        for token in (
            "table=document_jobs",
            "failed_id=job-2",
            "reason=invalid_status",
            "last_job_id=''",
            "last_file_id=''",
            "last_publication_id=''",
            "committed_batches=0",
            "updated_rows=0",
        ):
            self.assertIn(token, stderr_text)

        # 跨表探针故障必须封装为 MysqlIndexBackfillError 并保留 document_jobs 已提交游标。
        probe_fail_db = _FakeMysqlDatabase()
        probe_fail_db.document_jobs["job-ok"] = {
            "job_id": "job-ok",
            "status": "",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps({"id": "job-ok", "status": "succeeded", "source_file_id": "src-ok"}),
        }

        class _ProbeFailConnection:
            def __init__(self, inner) -> None:
                self._inner = inner

            def cursor(self):
                inner_cursor = self._inner.cursor()

                class _ProbeFailCursor:
                    def __enter__(self_c):
                        return self_c

                    def __exit__(self_c, *exc):
                        return None

                    def execute(self_c, sql, params=()):
                        if "from document_files where file_type = ''" in sql.lower():
                            raise ConnectionError("模拟探针网络中断")
                        inner_cursor.execute(sql, params)
                        self_c.rowcount = inner_cursor.rowcount

                    def fetchall(self_c):
                        return inner_cursor.fetchall()

                    def fetchone(self_c):
                        return inner_cursor.fetchone()

                return _ProbeFailCursor()

            def commit(self) -> None:
                self._inner.commit()

            def rollback(self) -> None:
                self._inner.rollback()

            def close(self) -> None:
                self._inner.close()

        probe_fail_backend = MysqlPersistenceBackend(
            MysqlPersistenceConfig("127.0.0.1", 3306, "md2word", "pw", "db_probe", pool_size=0),
            connect_factory=lambda: _ProbeFailConnection(probe_fail_db.connect()),
            initialize=False,
        )
        with self.assertRaises(MysqlIndexBackfillError) as probe_caught:
            backfill_mysql_index_columns(probe_fail_backend.connect, batch_size=1, max_batches=1)
        self.assertEqual(probe_caught.exception.table, "document_files")
        self.assertIsNone(probe_caught.exception.failed_id)
        self.assertEqual(probe_caught.exception.reason, "storage_error")
        self.assertEqual(probe_caught.exception.last_job_id, "job-ok")
        self.assertEqual(probe_caught.exception.committed_batches, 1)
        self.assertEqual(probe_caught.exception.updated_rows, 1)

    def test_s2_segment_switch_cursor_reset_missing_file_status_and_zero_drift_verify(self) -> None:
        fake_db = _FakeMysqlDatabase()
        backend = MysqlPersistenceBackend(
            MysqlPersistenceConfig("127.0.0.1", 3306, "md2word", "pw", "db_s2", pool_size=0),
            connect_factory=fake_db.connect,
            initialize=False,
        )
        backend.initialize_schema()

        # 1. 段 A -> 段 B 切换游标重置：段 A 行 job-z 消费完且耗尽 max_batches=1 后，返回 last_job_id="" / next_segment="segment_b"，
        # 确保段 B 中主键更小的 job-a 绝不被跳过。
        fake_db.document_jobs["job-a"] = {
            "job_id": "job-a",
            "status": "canceled",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps({
                "id": "job-a",
                "status": "canceled",
                "source_file_id": "src-a",
                "cancellation_settlement": {"state": "pending_settlement"},
            }),
        }
        fake_db.document_jobs["job-z"] = {
            "job_id": "job-z",
            "status": "",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": None,
            "cancellation_settlement_state": None,
            "payload": json.dumps({"id": "job-z", "status": "running", "source_file_id": "src-z"}),
        }
        # 2. document_files 同理验证段 A（缺 "status" 键归一化为 "pending_upload"）-> 段 B（file-a < file-z）游标重置。
        fake_db.document_files["file-a"] = {
            "file_id": "file-a",
            "job_id": None,
            "file_type": "",
            "normalized_object_key": None,
            "status": "uploaded",
            "size_bytes": 100,
            "expires_at_utc_us": None,
            "has_deletion_claim": 0,
            "payload": json.dumps({
                "id": "file-a",
                "job_id": "job-a",
                "file_type": "source_pdf",
                "object_key": "a/file-a.pdf",
                "status": "uploaded",
                "size_bytes": 100,
            }),
        }
        fake_db.document_files["file-z"] = {
            "file_id": "file-z",
            "job_id": "job-z",
            "file_type": "source_pdf",
            "normalized_object_key": "a/file-z.pdf",
            "status": "",
            "size_bytes": 0,
            "expires_at_utc_us": None,
            "has_deletion_claim": 0,
            "payload": json.dumps({
                "id": "file-z",
                "job_id": "job-z",
                "file_type": "source_pdf",
                "object_key": "a/file-z.pdf",
                "size_bytes": 512,
                "deletion_claim": "claim-z",
            }),
        }
        fake_db.document_job_publications["pub-1"] = {
            "publication_id": "pub-1",
            "protected_file_ids": json.dumps(["file-a", "file-z"]),
        }

        step1 = backfill_mysql_index_columns(backend.connect, batch_size=1, max_batches=1)
        self.assertTrue(step1["has_more"])
        self.assertEqual(step1["document_jobs"]["next_segment"], "segment_b")
        self.assertEqual(step1["last_job_id"], "")
        self.assertEqual(fake_db.document_jobs["job-z"]["status"], "running")
        self.assertIsNone(fake_db.document_jobs["job-a"]["source_file_id"])

        step2 = backfill_mysql_index_columns(backend.connect, batch_size=1, after_job_id=step1["last_job_id"], max_batches=2)
        self.assertTrue(step2["has_more"])
        self.assertEqual(fake_db.document_jobs["job-a"]["source_file_id"], "src-a")
        self.assertEqual(fake_db.document_jobs["job-a"]["cancellation_settlement_state"], "pending_settlement")
        self.assertEqual(step2["document_files"]["next_segment"], "segment_b")
        self.assertEqual(step2["last_file_id"], "")
        self.assertEqual(fake_db.document_files["file-z"]["status"], "pending_upload")
        self.assertEqual(fake_db.document_files["file-z"]["size_bytes"], 512)
        self.assertEqual(fake_db.document_files["file-z"]["has_deletion_claim"], 1)

        step3 = backfill_mysql_index_columns(
            backend.connect,
            batch_size=10,
            after_file_id=step2["last_file_id"],
            after_publication_id=step2["last_publication_id"],
        )
        self.assertFalse(step3["has_more"])
        self.assertEqual(fake_db.document_files["file-a"]["file_type"], "source_pdf")
        self.assertEqual(fake_db.document_job_publication_protected_files, {("file-a", "pub-1"), ("file-z", "pub-1")})

        # 3. 零漂移校验：正常通过，且能逐项检出 canceled 结算状态漂移、损坏发布 JSON、映射缺漏/多余与孤儿发布。
        clean = verify_mysql_backfill_zero_drift(backend.connect, batch_size=2)
        self.assertTrue(clean["ok"])
        self.assertEqual(clean["canceled_jobs_checked"], 1)
        self.assertEqual(clean["publications_checked"], 1)

        fake_db.document_jobs["job-a"]["cancellation_settlement_state"] = "settled"
        drifted_cancel = verify_mysql_backfill_zero_drift(backend.connect, batch_size=2)
        self.assertFalse(drifted_cancel["ok"])
        self.assertEqual(drifted_cancel["canceled_settlement_drift"], 1)
        fake_db.document_jobs["job-a"]["cancellation_settlement_state"] = "pending_settlement"

        fake_db.document_job_publication_protected_files.remove(("file-z", "pub-1"))
        drifted_pub = verify_mysql_backfill_zero_drift(backend.connect, batch_size=2)
        self.assertFalse(drifted_pub["ok"])
        self.assertEqual(drifted_pub["publication_mapping_drift"], 1)
        fake_db.document_job_publication_protected_files.add(("file-z", "pub-1"))

        fake_db.document_job_publication_protected_files.add(("file-x", "pub-orphan"))
        drifted_orphan = verify_mysql_backfill_zero_drift(backend.connect, batch_size=2)
        self.assertFalse(drifted_orphan["ok"])
        self.assertEqual(drifted_orphan["orphan_publications"], 1)
        fake_db.document_job_publication_protected_files.remove(("file-x", "pub-orphan"))

        fake_db.document_job_publications["pub-corrupt"] = {
            "publication_id": "pub-corrupt",
            "protected_file_ids": "{broken",
        }
        drifted_corrupt = verify_mysql_backfill_zero_drift(backend.connect, batch_size=2)
        self.assertFalse(drifted_corrupt["ok"])
        self.assertEqual(drifted_corrupt["publication_corrupt_json"], 1)

        # 4. 空字符串主键 "" 在 batch_size=1 下执行只读零漂移校验绝不得陷入死循环。
        fake_db.document_jobs[""] = {
            "job_id": "",
            "status": "canceled",
            "archived": 0,
            "mineru_data_id": None,
            "mineru_batch_id": None,
            "source_file_id": "src-empty",
            "cancellation_settlement_state": "settled",
            "payload": json.dumps({
                "id": "",
                "status": "canceled",
                "source_file_id": "src-empty",
                "cancellation_settlement": {"state": "settled"},
            }),
        }
        fake_db.document_job_publications[""] = {
            "publication_id": "",
            "protected_file_ids": "[]",
        }
        empty_key_check = verify_mysql_backfill_zero_drift(backend.connect, batch_size=1)
        self.assertEqual(empty_key_check["canceled_jobs_checked"], 2)
        self.assertEqual(empty_key_check["canceled_settlement_drift"], 0)
        self.assertEqual(empty_key_check["publications_checked"], 3)
        self.assertEqual(empty_key_check["publication_corrupt_json"], 2)

    def test_s2_indexed_reads_gate_for_api_worker_and_cli_no_self_deadlock(self) -> None:
        fake_db = _FakeMysqlDatabase()
        base_kwargs = {
            "_env_file": None,
            "app_env": "test",
            "jobs_repository_backend": "mysql",
            "jobs_mysql_auto_schema_init": False,
        }
        settings_v2_off = Settings(**base_kwargs, jobs_mysql_indexed_reads_v2_enabled=False)
        settings_v2_on = Settings(**base_kwargs, jobs_mysql_indexed_reads_v2_enabled=True)

        # 1. --schema-only 后仅存在 v2 结构版本，无 v2:backfill_verified。
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                migrate_mysql_schema.main(["--schema-only"], settings=settings_v2_on, connect_factory=fake_db.connect),
                0,
            )

        # 2. Dual-Write 阶段（开关关闭）：API 与 Worker 均放行。
        adapters_off = build_persistence_adapters(settings_v2_off, mysql_connect_factory=fake_db.connect, initialize=True)
        adapters_off.close()
        worker_off = build_persistence_adapters(settings_v2_off, mysql_connect_factory=fake_db.connect, initialize=False)
        worker_off.close()

        # 3. 开关开启但缺 backfill_verified：API（initialize=True）与 Celery Worker（initialize=False）均阻断。
        with self.assertRaisesRegex(RuntimeError, "回填校验里程碑未就绪"):
            build_persistence_adapters(settings_v2_on, mysql_connect_factory=fake_db.connect, initialize=True)
        with self.assertRaisesRegex(RuntimeError, "回填校验里程碑未就绪"):
            build_persistence_adapters(settings_v2_on, mysql_connect_factory=fake_db.connect, initialize=False)

        # 4. 直接单测构造 MysqlPersistenceBackend(initialize=False) 不传 verify_indexed_reads_gate 时不触发 DB 查询。
        sql_before_direct = len(fake_db.executed_sql)
        direct = MysqlPersistenceBackend(
            MysqlPersistenceConfig(
                "127.0.0.1", 3306, "md2word", "pw", "db_s2",
                auto_schema_init=False,
                indexed_reads_v2_enabled=True,
            ),
            connect_factory=fake_db.connect,
            initialize=False,
        )
        direct.close()
        self.assertEqual(len(fake_db.executed_sql), sql_before_direct)

        # 5. 即使容器环境中 JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true，migrate_mysql_schema.py 也不会自锁，可顺利完成回填并解锁。
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                migrate_mysql_schema.main(["--backfill-only"], settings=settings_v2_on, connect_factory=fake_db.connect),
                0,
            )
        adapters_on = build_persistence_adapters(settings_v2_on, mysql_connect_factory=fake_db.connect, initialize=True)
        adapters_on.close()
        worker_on = build_persistence_adapters(settings_v2_on, mysql_connect_factory=fake_db.connect, initialize=False)
        worker_on.close()


if __name__ == "__main__":
    unittest.main()
