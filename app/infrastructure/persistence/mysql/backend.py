from __future__ import annotations

# app/infrastructure/persistence/mysql/backend.py: MySQL metadata backend 的连接管理、轻量有界连接池与 payload 辅助能力。

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from functools import partial
import json
import os
import ssl
import threading
import time
from typing import Any
import weakref

from app.infrastructure.persistence.mysql.schema import (
    MYSQL_SCHEMA_MIGRATION_LOCK_TIMEOUT_SECONDS,
    MYSQL_SCHEMA_VERSION,
    initialize_schema,
    mysql_schema_migration_lock_name,
    verify_schema_version,
)

try:  # pragma: no cover - optional runtime dependency is exercised via fake connections in tests.
    import pymysql
except ImportError:  # pragma: no cover
    pymysql = None  # type: ignore[assignment]


@dataclass(frozen=True, slots=True)
class MysqlPersistenceConfig:
    """MySQL 元数据持久化连接、超时、TLS 与连接池配置。"""

    host: str
    port: int
    user: str
    password: str
    database: str
    charset: str = "utf8mb4"
    connect_timeout_seconds: int = 10
    read_timeout_seconds: int = 30
    write_timeout_seconds: int = 30
    # 默认 0 保持既有直接构造单测的逐次直连语义；运行时由 factory 从 Settings.jobs_mysql_pool_size 注入。
    pool_size: int = 0
    pool_max_overflow: int = 8
    pool_recycle_seconds: int = 1800
    pool_timeout_seconds: float = 10.0
    ssl_enabled: bool = False
    ssl_ca_path: str = ""
    ssl_verify_cert: bool = True
    auto_schema_init: bool = True
    indexed_reads_v2_enabled: bool = False

    def __post_init__(self) -> None:
        if self.connect_timeout_seconds <= 0:
            raise ValueError("connect_timeout_seconds 必须大于 0。")
        if self.read_timeout_seconds <= 0:
            raise ValueError("read_timeout_seconds 必须大于 0。")
        if self.write_timeout_seconds <= 0:
            raise ValueError("write_timeout_seconds 必须大于 0。")
        if self.pool_size < 0:
            raise ValueError("pool_size 不能小于 0。")
        if self.pool_max_overflow < 0:
            raise ValueError("pool_max_overflow 不能小于 0。")
        if self.pool_recycle_seconds <= 0:
            raise ValueError("pool_recycle_seconds 必须大于 0。")
        if self.pool_timeout_seconds <= 0:
            raise ValueError("pool_timeout_seconds 必须大于 0。")


ConnectFactory = Callable[[], Any]


def _build_ssl_context(config: MysqlPersistenceConfig) -> ssl.SSLContext | None:
    if not config.ssl_enabled:
        return None
    ca_path = config.ssl_ca_path.strip() or None
    context = ssl.create_default_context(cafile=ca_path)
    if not config.ssl_verify_cert:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _open_pymysql_connection(config: MysqlPersistenceConfig) -> Any:
    """独立于 backend 实例的 PyMySQL 建连工厂，避免 backend <-> pool 强引用环。"""
    if pymysql is None:
        raise RuntimeError("JOBS_REPOSITORY_BACKEND=mysql 需要安装 PyMySQL 依赖。")
    kwargs: dict[str, Any] = {
        "host": config.host,
        "port": config.port,
        "user": config.user,
        "password": config.password,
        "database": config.database,
        "charset": config.charset,
        "connect_timeout": config.connect_timeout_seconds,
        "read_timeout": config.read_timeout_seconds,
        "write_timeout": config.write_timeout_seconds,
        "autocommit": False,
        "cursorclass": pymysql.cursors.DictCursor,
    }
    ssl_context = _build_ssl_context(config)
    if ssl_context is not None:
        kwargs["ssl"] = ssl_context
    return pymysql.connect(**kwargs)


@dataclass(slots=True)
class _PooledConnection:
    connection: Any
    created_at: float


_ACTIVE_POOLS: weakref.WeakSet[_MysqlConnectionPool] = weakref.WeakSet()


def _reset_pools_after_fork() -> None:
    """POSIX fork 后在子进程单线程阶段重置所有活跃连接池，消除多线程首次并发竞态。"""
    for pool in list(_ACTIVE_POOLS):
        pool._reset_if_forked()


if hasattr(os, "register_at_fork"):  # pragma: no branch - POSIX 平台注册一次全局弱引用回调
    os.register_at_fork(after_in_child=_reset_pools_after_fork)


class _MysqlConnectionPool:
    """基于标准库实现的线程安全有界 MySQL 连接池（支持回收周期、pre-ping、异常销毁与 fork 隔离）。"""

    def __init__(
        self,
        connect_factory: ConnectFactory,
        *,
        pool_size: int,
        max_overflow: int,
        recycle_seconds: int,
        timeout_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._connect_factory = connect_factory
        self._pool_size = pool_size
        self._max_total = pool_size + max_overflow
        self._recycle_seconds = recycle_seconds
        self._timeout_seconds = timeout_seconds
        self._clock = clock
        self._pid = os.getpid()
        self._cond = threading.Condition()
        self._idle: deque[_PooledConnection] = deque()
        self._checked_out = 0
        self._creating = 0
        self._closed = False
        _ACTIVE_POOLS.add(self)

    def _reset_if_forked(self) -> bool:
        """检测进程 fork 后立即丢弃父进程继承的 socket 引用与锁状态，避免子进程误用或关闭父进程连接。"""
        current_pid = os.getpid()
        if current_pid == self._pid:
            return False
        self._pid = current_pid
        self._cond = threading.Condition()
        self._idle = deque()
        self._checked_out = 0
        self._creating = 0
        self._closed = False
        return True

    def acquire(self) -> _PooledConnection:
        """借出一条存活连接；超并发上限时按 pool_timeout_seconds 等待，超时抛出 TimeoutError。"""
        self._reset_if_forked()
        deadline = self._clock() + self._timeout_seconds
        while True:
            expired_connections: list[Any] = []
            candidate: _PooledConnection | None = None
            need_create = False
            with self._cond:
                if self._closed:
                    raise RuntimeError("MySQL 连接池已关闭，不能获取连接。")
                now = self._clock()
                while self._idle:
                    entry = self._idle.pop()
                    if now - entry.created_at >= self._recycle_seconds:
                        expired_connections.append(entry.connection)
                        continue
                    self._checked_out += 1
                    candidate = entry
                    break
                if candidate is None and not expired_connections:
                    if self._checked_out + self._creating < self._max_total:
                        self._creating += 1
                        need_create = True
                    else:
                        remaining = deadline - self._clock()
                        if remaining <= 0:
                            raise TimeoutError("MySQL 连接池已满，获取连接超时。")
                        self._cond.wait(timeout=remaining)
                        # wait 返回后回到锁内首部重检 _closed / _idle / 容量，避免 deadline 边界丢失唤醒。
                        continue

            for stale in expired_connections:
                self._safe_close(stale)

            if candidate is not None:
                try:
                    alive = self._is_connection_alive(candidate.connection)
                except BaseException:
                    self._safe_close(candidate.connection)
                    with self._cond:
                        self._checked_out -= 1
                        self._cond.notify()
                    raise
                if alive:
                    return candidate
                self._safe_close(candidate.connection)
                with self._cond:
                    self._checked_out -= 1
                    self._cond.notify()
                continue

            if need_create:
                try:
                    connection = self._connect_factory()
                except BaseException:
                    with self._cond:
                        self._creating -= 1
                        self._cond.notify()
                    raise
                with self._cond:
                    self._creating -= 1
                    if self._closed:
                        self._cond.notify_all()
                    else:
                        self._checked_out += 1
                        return _PooledConnection(connection=connection, created_at=self._clock())
                self._safe_close(connection)
                raise RuntimeError("MySQL 连接池已关闭，不能获取连接。")

    def release(self, entry: _PooledConnection, *, broken: bool) -> None:
        """归还连接到空闲池；遇到异常、过龄、溢出连接或池关闭时直接销毁物理连接。"""
        if self._reset_if_forked():
            return
        close_now = False
        with self._cond:
            self._checked_out -= 1
            if (
                broken
                or self._closed
                or len(self._idle) >= self._pool_size
                or (self._clock() - entry.created_at) >= self._recycle_seconds
            ):
                close_now = True
            else:
                self._idle.append(entry)
            self._cond.notify()
        if close_now:
            self._safe_close(entry.connection)

    def close(self) -> None:
        """关闭连接池并释放全部空闲物理连接；fork 子进程仅标记关闭而不关闭父进程 socket。"""
        if self._reset_if_forked():
            self._closed = True
            return
        with self._cond:
            self._closed = True
            idle_connections = [entry.connection for entry in self._idle]
            self._idle.clear()
            self._cond.notify_all()
        for connection in idle_connections:
            self._safe_close(connection)

    @staticmethod
    def _is_connection_alive(connection: Any) -> bool:
        """通过无自动重连 ping 探测空闲连接是否存活，避免返回服务端已断开的僵尸连接。"""
        ping = getattr(connection, "ping", None)
        if not callable(ping):
            return True
        try:
            ping(reconnect=False)
            return True
        except TypeError:
            try:
                ping()
                return True
            except Exception:
                return False
        except Exception:
            return False

    @staticmethod
    def _safe_close(connection: Any) -> None:
        close = getattr(connection, "close", None)
        if not callable(close):
            return
        try:
            close()
        except Exception:
            pass


class MysqlPersistenceBackend:
    """保存 MySQL 连接配置并提供当前 adapter 的连接池、commit/rollback 与 schema 门禁语义。"""

    def __init__(
        self,
        config: MysqlPersistenceConfig,
        *,
        connect_factory: ConnectFactory | None = None,
        initialize: bool = True,
        verify_indexed_reads_gate: bool = False,
        pool_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._connect_factory: ConnectFactory = connect_factory or partial(_open_pymysql_connection, config)
        self._pool: _MysqlConnectionPool | None = (
            _MysqlConnectionPool(
                self._connect_factory,
                pool_size=config.pool_size,
                max_overflow=config.pool_max_overflow,
                recycle_seconds=config.pool_recycle_seconds,
                timeout_seconds=config.pool_timeout_seconds,
                clock=pool_clock,
            )
            if config.pool_size > 0
            else None
        )
        if initialize:
            try:
                if config.auto_schema_init:
                    self.initialize_schema()
                else:
                    self.verify_schema_version(
                        require_backfill_verified=config.indexed_reads_v2_enabled,
                    )
            except BaseException:
                self.close()
                raise
        elif verify_indexed_reads_gate and not config.auto_schema_init and config.indexed_reads_v2_enabled:
            # 封堵 Celery Worker（build_runtime(initialize=False)）绕过回填校验里程碑门禁的风险，
            # 同时避免离线单测与迁移脚本直接构造 initialize=False 时触发自锁。
            try:
                self.verify_schema_version(require_backfill_verified=True)
            except BaseException:
                self.close()
                raise

    def _build_pymysql_connection(self) -> Any:
        return _open_pymysql_connection(self.config)

    @contextmanager
    def _transaction(self, connection: Any) -> Iterator[Any]:
        """普通连接和读取会话共用原有的逐操作提交、回滚规则。"""
        try:
            yield connection
            connection.commit()
        except Exception:
            if hasattr(connection, "rollback"):
                connection.rollback()
            raise

    @contextmanager
    def connect(self) -> Iterator[Any]:
        if self._pool is None:
            connection = self._connect_factory()
            try:
                with self._transaction(connection):
                    yield connection
            finally:
                connection.close()
            return

        entry = self._pool.acquire()
        broken = False
        try:
            with self._transaction(entry.connection):
                yield entry.connection
        except BaseException:
            broken = True
            raise
        finally:
            self._pool.release(entry, broken=broken)

    @contextmanager
    def read_session(self) -> Iterator[Callable[[], AbstractContextManager[Any]]]:
        """只复用当前会话的物理连接；每次读取仍独立结束事务。"""
        entry: _PooledConnection | None = None
        connection: Any = None
        broken = False

        @contextmanager
        def read_connect() -> Iterator[Any]:
            nonlocal entry, connection, broken
            if broken:
                raise RuntimeError("当前读取会话的物理连接已异常，不能继续复用。")
            if connection is None:
                if self._pool is not None:
                    entry = self._pool.acquire()
                    connection = entry.connection
                else:
                    connection = self._connect_factory()
            try:
                with self._transaction(connection):
                    yield connection
            except BaseException:
                broken = True
                raise

        try:
            yield read_connect
        finally:
            if entry is not None and self._pool is not None:
                self._pool.release(entry, broken=broken)
            elif connection is not None:
                connection.close()

    def initialize_schema(
        self,
        *,
        use_lock: bool = True,
        lock_timeout_seconds: int = MYSQL_SCHEMA_MIGRATION_LOCK_TIMEOUT_SECONDS,
        register_version: bool = True,
    ) -> None:
        with self.connect() as connection:
            initialize_schema(
                connection,
                use_lock=use_lock,
                lock_timeout_seconds=lock_timeout_seconds,
                lock_name=mysql_schema_migration_lock_name(self.config.database),
                register_version=register_version,
            )

    def verify_schema_version(
        self,
        *,
        expected_version: str = MYSQL_SCHEMA_VERSION,
        require_backfill_verified: bool = False,
    ) -> None:
        with self.connect() as connection:
            verify_schema_version(
                connection,
                expected_version=expected_version,
                require_backfill_verified=require_backfill_verified,
            )

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()

    def dump_payload(self, model: Any) -> str:
        return json.dumps(model.model_dump(mode="json"), ensure_ascii=False)
