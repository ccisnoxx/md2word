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
    MYSQL_SCHEMA_MIGRATION_LOCK_NAME,
    MYSQL_SCHEMA_VERSION,
    initialize_schema,
    mysql_schema_migration_lock_name,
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


if __name__ == "__main__":
    unittest.main()
