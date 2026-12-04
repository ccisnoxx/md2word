#!/usr/bin/env python3
"""独立 MySQL schema 迁移与只读版本检查脚本（配合 JOBS_MYSQL_AUTO_SCHEMA_INIT=false 使用）。"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
from pathlib import Path
from typing import Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.config import Settings
from app.infrastructure.persistence.mysql.backend import (
    MysqlPersistenceBackend,
    MysqlPersistenceConfig,
)
from app.infrastructure.persistence.mysql.schema import (
    MYSQL_SCHEMA_MIGRATION_LOCK_TIMEOUT_SECONDS,
    MYSQL_SCHEMA_VERSION,
)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="显式执行 MySQL 元数据 schema 迁移，或在 --check-only 模式下只读校验版本。"
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="只读校验 schema_migrations 是否已包含目标版本，不执行任何 DDL。",
    )
    parser.add_argument(
        "--lock-timeout",
        type=int,
        default=MYSQL_SCHEMA_MIGRATION_LOCK_TIMEOUT_SECONDS,
        help=f"GET_LOCK 迁移锁等待秒数（默认 {MYSQL_SCHEMA_MIGRATION_LOCK_TIMEOUT_SECONDS}）。",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出脱敏结果。",
    )
    return parser.parse_args(argv)


def _build_mysql_config(settings: Settings) -> MysqlPersistenceConfig:
    # 一次性运维脚本禁用连接池，执行结束后立即关闭物理连接。
    return MysqlPersistenceConfig(
        host=settings.jobs_mysql_host,
        port=settings.jobs_mysql_port,
        user=settings.jobs_mysql_user,
        password=settings.jobs_mysql_password,
        database=settings.jobs_mysql_database,
        charset=settings.jobs_mysql_charset,
        connect_timeout_seconds=settings.jobs_mysql_connect_timeout_seconds,
        read_timeout_seconds=settings.jobs_mysql_read_timeout_seconds,
        write_timeout_seconds=settings.jobs_mysql_write_timeout_seconds,
        pool_size=0,
        ssl_enabled=settings.jobs_mysql_ssl_enabled,
        ssl_ca_path=(
            str(settings.jobs_mysql_ssl_ca_file_path)
            if settings.jobs_mysql_ssl_ca_file_path is not None
            else ""
        ),
        ssl_verify_cert=settings.jobs_mysql_ssl_verify_cert,
        auto_schema_init=False,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    connect_factory=None,
) -> int:
    args = _parse_args(argv)
    if args.lock_timeout < 0:
        print("错误：--lock-timeout 不能小于 0。", file=sys.stderr)
        return 2
    resolved = settings or Settings()
    if resolved.jobs_repository_backend != "mysql":
        print(
            f"错误：当前 JOBS_REPOSITORY_BACKEND={resolved.jobs_repository_backend}，仅支持 mysql 后端。",
            file=sys.stderr,
        )
        return 2

    config = _build_mysql_config(resolved)
    backend = MysqlPersistenceBackend(config, connect_factory=connect_factory, initialize=False)
    try:
        if args.check_only:
            backend.verify_schema_version()
            mode = "check_only"
        else:
            backend.initialize_schema(lock_timeout_seconds=args.lock_timeout)
            mode = "migrated"
    except RuntimeError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    except (OSError, ssl.SSLError) as exc:
        print(f"失败（连接或 TLS 初始化异常：{type(exc).__name__}）。", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"失败（MySQL 迁移执行异常：{type(exc).__name__}，请检查数据库状态与配置）。", file=sys.stderr)
        return 1
    finally:
        backend.close()

    payload = {
        "status": "ok",
        "mode": mode,
        "schema_version": MYSQL_SCHEMA_VERSION,
        "host": config.host,
        "port": config.port,
        "database": config.database,
        "ssl_enabled": config.ssl_enabled,
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"[{mode}] MySQL schema 版本已就绪：{MYSQL_SCHEMA_VERSION}"
            f"（target={config.host}:{config.port}/{config.database}, ssl={config.ssl_enabled}）。"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
