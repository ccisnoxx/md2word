"""用户集合 MySQL SQL 形状与显式隔离 InnoDB 并发专项。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib.metadata import version
import json
import os
import re
from queue import Queue
from threading import Event
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import pymysql

from app.core.config import Settings
from app.core.errors import ApplicationError, http_status_for
from app.domains.users.service import InternalUserManagementService
from app.infrastructure.persistence.mysql.backend import MysqlPersistenceBackend, MysqlPersistenceConfig
from app.infrastructure.persistence.mysql.internal_users import MysqlInternalUserRepository
from app.infrastructure.persistence.mysql.schema import MYSQL_SCHEMA_STATEMENTS
from app.services.auth.service import AuthService, verify_password
from tests.test_database_job_repository import _FakeMysqlDatabase, _mysql_config
from tests.test_document_job_list_query_v2_mysql import _connection_options
from tests.test_internal_user_write_session import PASSWORD, update_user, user_record


LOCK_SQL = "select user_id, payload from internal_users force index (primary) order by user_id for update"


class InternalUserWriteSessionMysqlShapeTests(TestCase):
    def test_bound_operations_use_one_connection_and_first_query_is_current_read(self):
        database = _FakeMysqlDatabase()
        connections = []

        def connect():
            connection = database.connect()
            connections.append(connection)
            return connection

        repository = MysqlInternalUserRepository(MysqlPersistenceBackend(_mysql_config(),
            connect_factory=connect, initialize=False))
        with repository.write_session() as writer:
            self.assertEqual(writer.count_internal_users(), 0)
            writer.save_internal_user(user_record("a"))
            record = writer.get_internal_user_by_username("A")
            record.display_name = "新名称"
            writer.save_internal_user(record)
            self.assertEqual(len(writer.list_internal_users(role="admin", status="active")), 1)
        self.assertEqual(len(connections), 1)
        self.assertEqual(database.executed_sql[0], LOCK_SQL)
        self.assertEqual((database.commit_count, database.rollback_count, database.close_count), (1, 0, 1))
        repository.save_internal_user(user_record("b"))
        self.assertEqual(len(connections), 2)
        self.assertEqual((database.commit_count, database.close_count), (2, 2))

    def test_business_and_lock_query_failures_roll_back_and_close(self):
        database = _FakeMysqlDatabase()
        repository = MysqlInternalUserRepository(MysqlPersistenceBackend(_mysql_config(),
            connect_factory=database.connect, initialize=False))
        with self.assertRaisesRegex(RuntimeError, "领域失败"), repository.write_session():
            raise RuntimeError("领域失败")
        self.assertEqual((database.commit_count, database.rollback_count, database.close_count), (0, 1, 1))
        with patch("tests.test_database_job_repository._FakeMysqlCursor.execute", side_effect=OSError("锁失败")):
            with self.assertRaisesRegex(OSError, "锁失败"), repository.write_session():
                self.fail("锁失败不能交出writer")
        self.assertEqual((database.commit_count, database.rollback_count, database.close_count), (0, 2, 2))


@contextmanager
def _temporary_user_schema(environ):
    """只创建本次随机库；CREATE未成功时绝不DROP。"""
    options = _connection_options(environ)
    connection = pymysql.connect(**options, autocommit=True)
    schema = "md2word_users_test_" + uuid4().hex
    created = False
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT VERSION() AS version, @@version_comment AS version_comment")
            facts = cursor.fetchone()
            if not re.match(r"^8\.4\.\d+(?:[-.]|$)", facts["version"]) or "MariaDB" in facts["version"]:
                raise RuntimeError("用户专项要求真实MySQL 8.4，版本不匹配，未创建schema")
            cursor.execute(f"CREATE DATABASE `{schema}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            created = True
            cursor.execute(f"USE `{schema}`")
            statements = [sql for sql in MYSQL_SCHEMA_STATEMENTS
                if sql.strip().startswith("CREATE TABLE IF NOT EXISTS internal_users (")]
            if len(statements) != 1:
                raise AssertionError("维护源必须有唯一的internal_users建表语句")
            cursor.execute(statements[0])
        yield options, schema
    finally:
        try:
            if created:
                with connection.cursor() as cursor:
                    cursor.execute(f"DROP DATABASE `{schema}`")
        finally:
            connection.close()


class InternalUserWriteSessionMysqlTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.options, cls.schema = cls.enterClassContext(_temporary_user_schema(os.environ))
        config = MysqlPersistenceConfig(host=cls.options["host"], port=cls.options["port"],
            user=cls.options["user"], password=cls.options["password"], database=cls.schema)
        cls.backend = MysqlPersistenceBackend(config, connect_factory=cls.connect, initialize=False)
        with cls.backend.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SELECT VERSION() AS version, @@session.transaction_isolation AS isolation, "
                "@@session.autocommit AS autocommit")
            facts = cursor.fetchone()
            cursor.execute("SELECT ENGINE AS engine FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME='internal_users'", (cls.schema,))
            engine = cursor.fetchone()["engine"]
        if facts["isolation"] != "REPEATABLE-READ" or facts["autocommit"] != 0 or engine != "InnoDB":
            raise AssertionError("真实专项必须使用InnoDB、RR和显式事务")
        print("用户集合锁验收环境 " + json.dumps({"driver": version("PyMySQL"),
            "engine": engine, **facts}, ensure_ascii=False), flush=True)

    @classmethod
    def connect(cls):
        connection = pymysql.connect(**cls.options, database=cls.schema, autocommit=False)
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        return connection

    def setUp(self):
        with self.backend.connect() as connection, connection.cursor() as cursor:
            cursor.execute("DELETE FROM internal_users")
        self.repository = MysqlInternalUserRepository(self.backend)
        self.service = InternalUserManagementService(self.repository)
        self.repository.save_internal_user(user_record("a"))
        self.repository.save_internal_user(user_record("b"))

    def _observe_wait(self, holder):
        """等待图确认独立连接确实等待用户表PRIMARY记录锁。"""
        started = monotonic()
        with self.backend.connect() as connection, connection.cursor() as cursor:
            while monotonic() - started < 5:
                cursor.execute(
                    "SELECT requested.INDEX_NAME AS index_name, requested.LOCK_TYPE AS lock_type, "
                    "requester.PROCESSLIST_ID AS requester FROM performance_schema.data_lock_waits AS wait "
                    "JOIN performance_schema.data_locks AS requested "
                    "ON requested.ENGINE_LOCK_ID=wait.REQUESTING_ENGINE_LOCK_ID "
                    "JOIN performance_schema.threads AS blocker ON blocker.THREAD_ID=wait.BLOCKING_THREAD_ID "
                    "JOIN performance_schema.threads AS requester ON requester.THREAD_ID=wait.REQUESTING_THREAD_ID "
                    "WHERE blocker.PROCESSLIST_ID=%s AND requested.OBJECT_SCHEMA=%s "
                    "AND requested.OBJECT_NAME='internal_users'", (holder, self.schema))
                row = cursor.fetchone()
                if row is not None:
                    self.assertNotEqual(row["requester"], holder)
                    self.assertEqual((row["index_name"], row["lock_type"]), ("PRIMARY", "RECORD"))
                    print("已观察 internal_users.PRIMARY RECORD，独立连接等待", flush=True)
                    return
                sleep(0.02)
        self.fail("未观察到真实InnoDB用户集合等待")

    @contextmanager
    def _pause_first_commit(self):
        original = self.repository.write_session
        acquired, release = Queue(maxsize=1), Event()
        first_call = True

        @contextmanager
        def controlled():
            nonlocal first_call
            hold = first_call
            first_call = False
            with original() as writer:
                yield writer
                if hold:
                    acquired.put(writer.connection.thread_id(), timeout=8)
                    if not release.wait(8):
                        raise RuntimeError("真实用户集合提交等待超时")

        with patch.object(self.repository, "write_session", side_effect=controlled):
            try:
                yield acquired, release
            finally:
                release.set()

    def test_two_authenticated_admins_serialize_to_success_and_business_409(self):
        for first, second in [({"role": "operator"}, {"role": "operator"}),
                ({"status": "disabled"}, {"status": "disabled"}),
                ({"role": "operator"}, {"status": "disabled"})]:
            with self.subTest(first=first, second=second):
                self.setUp()
                auth = AuthService(Settings(_env_file=None, auth_jwt_secret_key="test-secret"), self.repository)
                # 两个Bearer校验都发生在第一笔写入之前，不能靠401替代集合保护。
                for user_id in ("a", "b"):
                    actor = auth.authenticate(user_id, PASSWORD)
                    auth.authenticate_bearer_token(auth.issue_access_token(actor).access_token)
                before = self.repository.get_internal_user("b")
                with ThreadPoolExecutor(max_workers=2) as pool, self._pause_first_commit() as (acquired, release):
                    winner = pool.submit(update_user, self.service, "a", **first)
                    holder = acquired.get(timeout=8)
                    loser = pool.submit(update_user, self.service, "b", **second)
                    self._observe_wait(holder)
                    release.set()
                    self.assertEqual(winner.result(timeout=8).user.id, "a")
                    with self.assertRaises(ApplicationError) as raised:
                        loser.result(timeout=8)
                    self.assertEqual((raised.exception.code, http_status_for(raised.exception)), ("last_admin_conflict", 409))
                self.assertEqual(len(self.repository.list_internal_users(role="admin", status="active")), 1)
                self.assertEqual(self.repository.get_internal_user("b"), before)

    def test_password_and_profile_waiters_observe_the_latest_promoted_admin(self):
        for operation in ("reset", "change", "display", "department"):
            with self.subTest(operation=operation):
                self.setUp()
                operator = self.repository.get_internal_user("b")
                operator.role = "operator"
                self.repository.save_internal_user(operator)

                def mutate():
                    if operation == "reset":
                        return self.service.reset_password("b", new_password="ResetPass123!", actor_id="actor")
                    if operation == "change":
                        return self.service.change_password("b", current_password=PASSWORD, new_password="ChangedPass123!")
                    return update_user(self.service, "b", **({"display_name": "新名称"} if operation == "display" else {"department_id": "new_dept"}))

                with ThreadPoolExecutor(max_workers=2) as pool, self._pause_first_commit() as (acquired, release):
                    promote = pool.submit(update_user, self.service, "b", role="admin")
                    holder = acquired.get(timeout=8)
                    mutation = pool.submit(mutate)
                    self._observe_wait(holder)
                    release.set()
                    promote.result(timeout=8)
                    mutation.result(timeout=8)
                update_user(self.service, "a", role="operator")
                final = self.repository.get_internal_user("b")
                self.assertEqual((final.role, final.status), ("admin", "active"))
                self.assertEqual(final.token_version, 2 + (operation in {"reset", "change", "department"}))
                if operation in {"reset", "change"}:
                    self.assertTrue(verify_password("ResetPass123!" if operation == "reset" else "ChangedPass123!", final.password_hash))

    def test_disconnect_rolls_back_uncommitted_fields_and_releases_waiter(self):
        before = self.repository.get_internal_user("a")
        # 关闭持锁物理连接，真实服务器必须回滚并放行另一条连接。
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaises(pymysql.Error):
                with self.repository.write_session() as writer:
                    record = writer.get_internal_user("a")
                    record.role = "operator"
                    writer.save_internal_user(record)
                    waiter = pool.submit(update_user, self.service, "b", display_name="断连后可写")
                    self._observe_wait(writer.connection.thread_id())
                    writer.connection.close()
            waiter.result(timeout=8)
        self.assertEqual(self.repository.get_internal_user("a"), before)
        self.assertEqual(self.repository.get_internal_user("b").display_name, "断连后可写")

    def test_unique_storage_error_rolls_back_batch_and_releases_lock(self):
        before = self.repository.get_internal_user("a")
        with self.assertRaises(pymysql.IntegrityError), self.repository.write_session() as writer:
            record = writer.get_internal_user("a")
            record.display_name = "不可提交"
            writer.save_internal_user(record)
            duplicate = user_record("duplicate")
            duplicate.normalized_username = "b"
            writer.save_internal_user(duplicate)
        self.assertEqual(self.repository.get_internal_user("a"), before)
        update_user(self.service, "a", display_name="存储失败后可写")

    def test_rollback_and_closed_connection_release_locks_and_bootstrap_is_one_batch(self):
        before = self.repository.get_internal_user("a")
        with self.assertRaisesRegex(RuntimeError, "提交前失败"), self.repository.write_session() as writer:
            record = writer.get_internal_user("a")
            record.role = "operator"
            writer.save_internal_user(record)
            raise RuntimeError("提交前失败")
        self.assertEqual(self.repository.get_internal_user("a"), before)
        update_user(self.service, "a", display_name="回滚后可写")
        with self.backend.connect() as connection, connection.cursor() as cursor:
            cursor.execute("DELETE FROM internal_users")
        auth = AuthService(Settings(_env_file=None, auth_internal_users_json=json.dumps([
            user_record("a").model_dump(mode="json"), user_record("b").model_dump(mode="json")])), self.repository)
        original = self.repository.write_session

        @contextmanager
        def failing():
            with original() as writer:
                save = writer.save_internal_user

                def second_fails(user):
                    if user.id == "b":
                        raise RuntimeError("第二项保存失败")
                    return save(user)

                with patch.object(writer, "save_internal_user", side_effect=second_fails):
                    yield writer

        with patch.object(self.repository, "write_session", side_effect=failing), self.assertRaisesRegex(RuntimeError, "第二项"):
            auth.bootstrap_repository_from_config_if_empty()
        self.assertEqual(self.repository.count_internal_users(), 0)
        auth.bootstrap_repository_from_config_if_empty()
        self.assertEqual(self.repository.count_internal_users(), 2)
