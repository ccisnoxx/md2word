"""内部用户集合写会话的真实 file/SQLite 竞争与恢复回归。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import multiprocessing
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.errors import ApplicationError, http_status_for
from app.domains.users.models import InternalUserRecord
from app.domains.users.service import InternalUserManagementService
from app.infrastructure.persistence.file.backend import FilePersistenceBackend
from app.infrastructure.persistence.file.internal_users import FileInternalUserRepository
from app.infrastructure.persistence.sqlite.backend import SqlitePersistenceBackend
from app.infrastructure.persistence.sqlite.internal_users import SqliteInternalUserRepository
from app.main import create_app
from app.services.auth.service import AuthService, hash_password, verify_password
from tests.test_fastapi_jobs_backend import build_auth_header, build_test_runtime


PASSWORD = "AccountPass123!"


def user_record(user_id, *, role="admin"):
    return InternalUserRecord(id=user_id, username=user_id, role=role, display_name="原名称",
        password_hash=hash_password(PASSWORD, salt="test-salt", iterations=1000))


def repository_for(kind, root, *, initialize=False):
    root = Path(root)
    if kind == "file":
        return FileInternalUserRepository(FilePersistenceBackend(root, initialize=initialize))
    return SqliteInternalUserRepository(SqlitePersistenceBackend(root / "users.sqlite", initialize=initialize))


def update_user(service, user_id, **values):
    return service.update_user(user_id, display_name=values.get("display_name"),
        display_name_provided="display_name" in values, department_id=values.get("department_id"),
        department_id_provided="department_id" in values, role=values.get("role"),
        status_value=values.get("status"), actor_id="actor")


def _process_writer(kind, root, user_id, values, start, attempted, entered, acquired, release, results):
    """每个进程独立鉴权、独立连接；第一写者在提交前暂停。"""
    repository = repository_for(kind, root)
    auth = AuthService(Settings(_env_file=None, auth_jwt_secret_key="test-secret"), repository)
    try:
        actor = auth.authenticate(user_id, PASSWORD)
        token = auth.issue_access_token(actor).access_token
        auth.authenticate_bearer_token(token)
        results.put(("authenticated", user_id), timeout=8)
        if not start.wait(8):
            raise RuntimeError("等待测试开始超时")
        original = repository.write_session

        @contextmanager
        def controlled():
            attempted.set()
            with original() as writer:
                entered.set()
                yield writer
                if acquired is not None:
                    acquired.set()
                    if not release.wait(8):
                        raise RuntimeError("等待测试提交超时")

        repository.write_session = controlled
        service = InternalUserManagementService(repository)
        if values.get("create"):
            record = service.create_user(username=values["create"], display_name=None,
                department_id="dept", role="operator", status="active", initial_password=PASSWORD,
                actor_id=user_id)
            results.put(("success", record.id), timeout=8)
        else:
            result = update_user(service, user_id, **values)
            results.put(("success", result.user.id), timeout=8)
    except ApplicationError as exc:
        results.put(("business", exc.code, http_status_for(exc)), timeout=8)
    except BaseException as exc:
        results.put(("failure", type(exc).__name__, str(exc)), timeout=8)


def _exit_with_session(kind, root, acquired):
    repository = repository_for(kind, root)
    with repository.write_session() as writer:
        record = writer.get_internal_user("a")
        record.display_name = "未提交"
        writer.save_internal_user(record)
        acquired.set()
        os._exit(0)


class InternalUserWriteSessionTests(TestCase):
    def _seed(self, kind, root):
        repository = repository_for(kind, root, initialize=True)
        repository.save_internal_user(user_record("a"))
        repository.save_internal_user(user_record("b"))
        return repository

    def _process_pair(self, kind, root, first_values, second_values):
        context = multiprocessing.get_context("spawn")
        first_start, second_start, release = context.Event(), context.Event(), context.Event()
        first_attempt, second_attempt = context.Event(), context.Event()
        first_entered, second_entered, acquired = context.Event(), context.Event(), context.Event()
        results = context.Queue()
        processes = [
            context.Process(target=_process_writer, args=(kind, str(root), "a", first_values,
                first_start, first_attempt, first_entered, acquired, release, results)),
            context.Process(target=_process_writer, args=(kind, str(root), "b", second_values,
                second_start, second_attempt, second_entered, None, release, results)),
        ]
        try:
            for process in processes:
                process.start()
            authenticated = [results.get(timeout=15) for _ in processes]
            self.assertEqual(sorted(authenticated), [("authenticated", "a"), ("authenticated", "b")])
            first_start.set()
            self.assertTrue(acquired.wait(8), "第一写者未到达提交前暂停点")
            second_start.set()
            self.assertTrue(second_attempt.wait(8), "第二写者未进入写路径")
            self.assertFalse(second_entered.wait(0.15), "第一写者提交前第二写者已进入集合")
            release.set()
            outcomes = [results.get(timeout=15) for _ in processes]
            for process in processes:
                process.join(8)
                self.assertFalse(process.is_alive())
                self.assertEqual(process.exitcode, 0)
            return outcomes
        finally:
            release.set()
            first_start.set()
            second_start.set()
            for process in processes:
                if process.pid is not None:
                    process.join(1)
                    if process.is_alive():
                        process.terminate()
                        process.join(5)
            results.close()
            results.join_thread()

    def test_two_authenticated_processes_cannot_remove_both_admins(self):
        for kind in ("file", "sqlite"):
            for first, second in [({"role": "operator"}, {"role": "operator"}),
                    ({"status": "disabled"}, {"status": "disabled"}),
                    ({"role": "operator"}, {"status": "disabled"})]:
                with self.subTest(kind=kind, first=first, second=second), TemporaryDirectory() as root:
                    repository = self._seed(kind, root)
                    before = repository.get_internal_user("b")
                    outcomes = self._process_pair(kind, root, first, second)
                    self.assertCountEqual(outcomes, [("success", "a"), ("business", "last_admin_conflict", 409)])
                    self.assertEqual(len(repository.list_internal_users(role="admin", status="active")), 1)
                    self.assertEqual(repository.get_internal_user("b"), before)

    def test_concurrent_different_id_creates_do_not_drop_users(self):
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), TemporaryDirectory() as root:
                repository = self._seed(kind, root)
                outcomes = self._process_pair(kind, root, {"create": "new_a"}, {"create": "new_b"})
                self.assertTrue(all(outcome[0] == "success" for outcome in outcomes), outcomes)
                self.assertEqual({user.username for user in repository.list_internal_users()}, {"a", "b", "new_a", "new_b"})

    def test_http_competition_is_409_after_both_auth_dependencies_succeeded(self):
        with TemporaryDirectory() as root:
            runtime = build_test_runtime(Path(root), auth_jwt_secret_key="test-secret",
                auth_internal_users_json=json.dumps([user_record("a").model_dump(mode="json"),
                    user_record("b").model_dump(mode="json")]))
            gate = Barrier(2, timeout=8)
            service = runtime.internal_user_management_service
            original = service.update_user

            def after_auth(*args, **kwargs):
                gate.wait()
                return original(*args, **kwargs)

            with TestClient(create_app(runtime)) as client:
                headers = {user_id: build_auth_header(client, username=user_id, password=PASSWORD) for user_id in ("a", "b")}
                with patch.object(service, "update_user", side_effect=after_auth), ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(client.patch, f"/api/v1/users/{user_id}",
                        headers=headers[user_id], json={"status": "disabled"}) for user_id in ("a", "b")]
                    responses = [future.result(timeout=12) for future in futures]
            self.assertEqual(sorted(response.status_code for response in responses), [200, 409])
            rejected_index = next(index for index, response in enumerate(responses) if response.status_code == 409)
            self.assertEqual(responses[rejected_index].json()["error_code"], "last_admin_conflict")
            rejected = runtime.internal_user_repository.get_internal_user(("a", "b")[rejected_index])
            self.assertEqual((rejected.status, rejected.token_version), ("active", 1))
            events = [event for event in runtime.audit_event_repository.list_audit_events() if event.action.startswith("users.")]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].action, "users.disable")
            self.assertNotEqual(events[0].target_id, rejected.id)

    def test_password_and_profile_writers_preserve_the_promoted_admin_in_both_orders(self):
        for kind in ("file", "sqlite"):
            for operation in ("reset", "change", "display", "department"):
                for mutation_first in (True, False):
                    with self.subTest(kind=kind, operation=operation, mutation_first=mutation_first), TemporaryDirectory() as root:
                        repository = self._seed(kind, root)
                        operator = repository.get_internal_user("b")
                        operator.role = "operator"
                        repository.save_internal_user(operator)
                        service = InternalUserManagementService(repository)
                        acquired, release, attempted = Event(), Event(), Event()
                        original = repository.write_session
                        first_call = True

                        @contextmanager
                        def controlled():
                            nonlocal first_call
                            hold = first_call
                            first_call = False
                            if not hold:
                                attempted.set()
                            with original() as writer:
                                if hold:
                                    acquired.set()
                                    if not release.wait(8):
                                        raise RuntimeError("旧快照竞争等待超时")
                                yield writer

                        def mutation():
                            if operation == "reset":
                                return service.reset_password("b", new_password="ResetPass123!", actor_id="actor")
                            if operation == "change":
                                return service.change_password("b", current_password=PASSWORD, new_password="ChangedPass123!")
                            return update_user(service, "b", **({"display_name": "新名称"} if operation == "display" else {"department_id": "new_dept"}))

                        def handoff():
                            update_user(service, "b", role="admin")
                            update_user(service, "a", role="operator")

                        with patch.object(repository, "write_session", side_effect=controlled), ThreadPoolExecutor(max_workers=2) as pool:
                            try:
                                first = pool.submit(mutation if mutation_first else handoff)
                                self.assertTrue(acquired.wait(8))
                                second = pool.submit(handoff if mutation_first else mutation)
                                self.assertTrue(attempted.wait(8))
                            finally:
                                release.set()
                            first.result(timeout=12)
                            second.result(timeout=12)
                        final = repository.get_internal_user("b")
                        self.assertEqual((final.role, final.status), ("admin", "active"))
                        self.assertEqual(final.token_version, 2 + (operation in {"reset", "change", "department"}))
                        if operation in {"reset", "change"}:
                            self.assertTrue(verify_password("ResetPass123!" if operation == "reset" else "ChangedPass123!", final.password_hash))
                        elif operation == "display":
                            self.assertEqual(final.display_name, "新名称")
                        else:
                            self.assertEqual(final.department_id, "new_dept")

    def test_business_exception_save_failure_and_process_exit_release_the_boundary(self):
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), TemporaryDirectory() as root:
                repository = self._seed(kind, root)
                before = repository.get_internal_user("a")
                for failure_after_save in (False, True):
                    with self.assertRaisesRegex(RuntimeError, "测试失败"), repository.write_session() as writer:
                        record = writer.get_internal_user("a")
                        record.display_name = "不应提交"
                        if failure_after_save:
                            writer.save_internal_user(record)
                        raise RuntimeError("测试失败")
                    self.assertEqual(repository.get_internal_user("a"), before)
                context = multiprocessing.get_context("spawn")
                acquired = context.Event()
                process = context.Process(target=_exit_with_session, args=(kind, root, acquired))
                try:
                    process.start()
                    self.assertTrue(acquired.wait(8))
                    process.join(8)
                    self.assertEqual(process.exitcode, 0)
                    self.assertEqual(repository.get_internal_user("a"), before)
                    update_user(InternalUserManagementService(repository), "a", display_name="退出后可写")
                finally:
                    if process.is_alive():
                        process.terminate()
                        process.join(5)
                if kind == "file":
                    with patch.object(repository.backend, "write_json", side_effect=OSError("replace前失败")):
                        with self.assertRaises(OSError):
                            update_user(InternalUserManagementService(repository), "a", display_name="失败")
                    self.assertEqual(repository.get_internal_user("a").display_name, "退出后可写")
                    update_user(InternalUserManagementService(repository), "a", display_name="失败后可写")

    def test_sqlite_storage_error_rolls_back_prior_writes_and_releases_lock(self):
        with TemporaryDirectory() as root:
            repository = self._seed("sqlite", root)
            before = repository.get_internal_user("a")
            with self.assertRaises(sqlite3.IntegrityError), repository.write_session() as writer:
                record = writer.get_internal_user("a")
                record.display_name = "不可提交"
                writer.save_internal_user(record)
                duplicate = user_record("duplicate")
                duplicate.normalized_username = "b"
                writer.save_internal_user(duplicate)
            self.assertEqual(repository.get_internal_user("a"), before)
            update_user(InternalUserManagementService(repository), "a", display_name="存储失败后可写")

    def test_bootstrap_rechecks_empty_and_rolls_back_the_complete_batch(self):
        for kind in ("file", "sqlite"):
            for late_existing in (False, True):
                with self.subTest(kind=kind, late_existing=late_existing), TemporaryDirectory() as root:
                    repository = repository_for(kind, root, initialize=True)
                    auth = AuthService(Settings(_env_file=None, auth_internal_users_json=json.dumps([
                        user_record("a").model_dump(mode="json"), user_record("b").model_dump(mode="json")])), repository)
                    if late_existing:
                        original = auth._load_configured_users

                        def arrive(*args):
                            users = original(*args)
                            repository.save_internal_user(user_record("existing"))
                            return users

                        with patch.object(auth, "_load_configured_users", side_effect=arrive):
                            auth.bootstrap_repository_from_config_if_empty()
                        self.assertEqual([user.id for user in repository.list_internal_users()], ["existing"])
                    else:
                        original = repository.write_session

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

                        with patch.object(repository, "write_session", side_effect=failing), self.assertRaisesRegex(RuntimeError, "第二项"):
                            auth.bootstrap_repository_from_config_if_empty()
                        self.assertEqual(repository.count_internal_users(), 0)
                        auth.bootstrap_repository_from_config_if_empty()
                        self.assertEqual(repository.count_internal_users(), 2)

    def test_provided_fields_versions_noop_and_error_order_remain_compatible(self):
        for kind in ("file", "sqlite"):
            with self.subTest(kind=kind), TemporaryDirectory() as root:
                repository = self._seed(kind, root)
                service = InternalUserManagementService(repository)
                initial = repository.get_internal_user("b")
                noop = update_user(service, "b")
                self.assertEqual(noop.user, initial)
                self.assertEqual(noop.changed_fields, {})
                result = update_user(service, "b", department_id="dept2", role="operator", status="disabled", display_name=None)
                self.assertEqual(result.user.token_version, initial.token_version + 3)
                self.assertIsNone(result.user.display_name)
                self.assertEqual(set(result.changed_fields), {"department_id", "role", "status", "display_name"})
                self.assertEqual(result.status_changed_to, "disabled")
                for user_id, fields, code in [("missing", {"department_id": None}, "not_found"),
                        ("a", {"role": "operator", "department_id": None}, "last_admin_conflict"),
                        ("b", {"department_id": None}, "invalid_request")]:
                    with self.assertRaises(ApplicationError) as raised:
                        update_user(service, user_id, **fields)
                    self.assertEqual(raised.exception.code, code)
                with self.assertRaises(ApplicationError) as raised:
                    service.change_password("b", current_password=PASSWORD, new_password="NewPass123!")
                self.assertEqual(raised.exception.code, "invalid_request")
                # 低级save仍接受完整记录，不新增领域检查或会话前置条件。
                raw = user_record("raw", role="operator")
                self.assertEqual(repository.save_internal_user(raw), raw)
                self.assertEqual(repository.get_internal_user("raw"), raw)
