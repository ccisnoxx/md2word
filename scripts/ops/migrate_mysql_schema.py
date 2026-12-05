#!/usr/bin/env python3
"""独立 MySQL schema 迁移、显式游标分批回填与只读版本校验脚本（配合 JOBS_MYSQL_AUTO_SCHEMA_INIT=false 使用）。"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.config import Settings
from app.infrastructure.persistence.mysql.backend import (
    MysqlPersistenceBackend,
    MysqlPersistenceConfig,
)
from app.infrastructure.persistence.mysql.schema import (
    MYSQL_INDEX_BACKFILL_DEFAULT_BATCH_SIZE,
    MYSQL_INDEX_BACKFILL_MAX_BATCH_SIZE,
    MYSQL_SCHEMA_MIGRATION_LOCK_TIMEOUT_SECONDS,
    MYSQL_SCHEMA_VERSION,
    MysqlIndexBackfillError,
    backfill_mysql_index_columns,
    count_unbackfilled_mysql_index_rows,
    record_schema_version,
    verify_index_columns_exist,
)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "显式执行 MySQL 元数据 schema DDL、无锁游标分批回填或只读版本/回填校验。"
            "默认顺序执行 DDL（不提前登记版本）-> 释放迁移锁 -> 游标分批回填 -> 归零实查后登记版本。"
        )
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="只读校验 schema_migrations 是否已包含目标版本，不执行任何 DDL 或回填。",
    )
    parser.add_argument(
        "--schema-only",
        action="store_true",
        help="仅在迁移锁内执行纯 DDL 结构维护（不提前登记目标版本，需继续执行 --backfill-only 解锁版本）。",
    )
    parser.add_argument(
        "--backfill-only",
        action="store_true",
        help="跳过 DDL 与迁移锁，前置检查索引列存在后执行游标分批回填，两表归零实查通过后登记版本。",
    )
    parser.add_argument(
        "--verify-backfill",
        action="store_true",
        help="只读校验版本并统计未回填行数（可单独使用或与 --check-only 组合；残留非零返回退出码 1）。",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=MYSQL_INDEX_BACKFILL_DEFAULT_BATCH_SIZE,
        help=(
            f"游标分批回填单批行数（默认 {MYSQL_INDEX_BACKFILL_DEFAULT_BATCH_SIZE}，"
            f"有效范围 1..{MYSQL_INDEX_BACKFILL_MAX_BATCH_SIZE}）。"
        ),
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=None,
        help="单次运行最多提交的回填批次数（限流窗口用；截断时不登记版本并返回退出码 1）。",
    )
    parser.add_argument(
        "--after-job-id",
        default="",
        help="document_jobs 断点续跑游标（原样透传上一轮返回的 last_job_id）。",
    )
    parser.add_argument(
        "--after-file-id",
        default="",
        help="document_files 断点续跑游标（原样透传上一轮返回的 last_file_id）。",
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
        help="以脱敏 JSON 格式输出到 stdout（含 ok/partial/error 状态）。",
    )
    return parser.parse_args(argv)


def _validate_args(args: argparse.Namespace) -> str | None:
    if args.lock_timeout < 0:
        return "错误：--lock-timeout 不能小于 0。"
    if not (1 <= args.batch_size <= MYSQL_INDEX_BACKFILL_MAX_BATCH_SIZE):
        return f"错误：--batch-size 必须在 1..{MYSQL_INDEX_BACKFILL_MAX_BATCH_SIZE} 之间。"
    if args.max_batches is not None and args.max_batches < 1:
        return "错误：--max-batches 必须大于等于 1。"

    exclusive_flags = [
        flag
        for flag, enabled in (
            ("--check-only", args.check_only),
            ("--schema-only", args.schema_only),
            ("--backfill-only", args.backfill_only),
        )
        if enabled
    ]
    if len(exclusive_flags) > 1:
        return f"错误：{' 与 '.join(exclusive_flags)} 互相排斥，不能同时指定。"
    if args.verify_backfill and (args.schema_only or args.backfill_only):
        return "错误：--verify-backfill 不能与 --schema-only 或 --backfill-only 同时指定。"

    runs_backfill = not (args.check_only or args.schema_only or args.verify_backfill)
    if not runs_backfill and (args.after_job_id or args.after_file_id or args.max_batches is not None):
        return "错误：--after-job-id、--after-file-id 与 --max-batches 仅可用于默认模式或 --backfill-only。"
    return None


def _resolve_requested_mode(args: argparse.Namespace) -> str:
    if args.check_only:
        return "check_only"
    if args.verify_backfill:
        return "verify_backfill"
    if args.schema_only:
        return "schema_only"
    if args.backfill_only:
        return "backfilled"
    return "migrated"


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


def _base_payload(config: MysqlPersistenceConfig, *, status: str, mode: str) -> dict[str, Any]:
    return {
        "status": status,
        "mode": mode,
        "schema_version": MYSQL_SCHEMA_VERSION,
        "host": config.host,
        "port": config.port,
        "database": config.database,
        "ssl_enabled": config.ssl_enabled,
    }


def _emit_output(
    *,
    as_json: bool,
    payload: dict[str, Any],
    text: str,
    is_error: bool = False,
) -> None:
    if as_json:
        # --json 模式下所有状态（ok/partial/error）统一输出脱敏 JSON 到 stdout，便于自动化脚本解析。
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    stream = sys.stderr if is_error else sys.stdout
    print(text, file=stream)


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    connect_factory=None,
) -> int:
    args = _parse_args(argv)
    arg_error = _validate_args(args)
    if arg_error is not None:
        print(arg_error, file=sys.stderr)
        return 2
    resolved = settings or Settings()
    if resolved.jobs_repository_backend != "mysql":
        print(
            f"错误：当前 JOBS_REPOSITORY_BACKEND={resolved.jobs_repository_backend}，仅支持 mysql 后端。",
            file=sys.stderr,
        )
        return 2

    config = _build_mysql_config(resolved)
    requested_mode = _resolve_requested_mode(args)
    backend = MysqlPersistenceBackend(config, connect_factory=connect_factory, initialize=False)
    try:
        if args.check_only or args.verify_backfill:
            backend.verify_schema_version()
            payload = _base_payload(config, status="ok", mode=requested_mode)
            if args.verify_backfill:
                with backend.connect() as connection:
                    pending = count_unbackfilled_mysql_index_rows(connection)
                payload["pending_backfill"] = pending
                if pending["document_jobs"] > 0 or pending["document_files"] > 0:
                    payload["status"] = "error"
                    payload["error"] = {
                        "reason": "unbackfilled_rows_remaining",
                        "message": "存在尚未完成索引列回填的历史行，请执行 --backfill-only。",
                    }
                    _emit_output(
                        as_json=args.as_json,
                        payload=payload,
                        text=(
                            "失败：检测到未完成索引列回填的历史行"
                            f"（document_jobs={pending['document_jobs']}, document_files={pending['document_files']}）；"
                            "请先执行 scripts/ops/migrate_mysql_schema.py --backfill-only。"
                        ),
                        is_error=True,
                    )
                    return 1
            _emit_output(
                as_json=args.as_json,
                payload=payload,
                text=(
                    f"[{requested_mode}] MySQL schema 版本已就绪：{MYSQL_SCHEMA_VERSION}"
                    f"（target={config.host}:{config.port}/{config.database}, ssl={config.ssl_enabled}）。"
                ),
            )
            return 0

        if args.schema_only:
            backend.initialize_schema(lock_timeout_seconds=args.lock_timeout, register_version=False)
            payload = _base_payload(config, status="ok", mode="schema_only")
            payload["version_registered"] = False
            _emit_output(
                as_json=args.as_json,
                payload=payload,
                text=(
                    f"[schema_only] MySQL 表结构已更新（尚未登记版本 {MYSQL_SCHEMA_VERSION}）；"
                    "请继续执行 scripts/ops/migrate_mysql_schema.py --backfill-only 完成存量回填并解锁版本。"
                ),
            )
            return 0

        if args.backfill_only:
            with backend.connect() as connection:
                verify_index_columns_exist(connection)
        else:
            backend.initialize_schema(lock_timeout_seconds=args.lock_timeout, register_version=False)

        backfill_summary = backfill_mysql_index_columns(
            backend.connect,
            batch_size=args.batch_size,
            after_job_id=args.after_job_id,
            after_file_id=args.after_file_id,
            max_batches=args.max_batches,
        )
        if backfill_summary["has_more"]:
            payload = _base_payload(config, status="partial", mode="partial")
            payload["version_registered"] = False
            payload["backfill"] = backfill_summary
            _emit_output(
                as_json=args.as_json,
                payload=payload,
                text=(
                    f"[partial] 回填已达 --max-batches 上限，尚未登记版本 {MYSQL_SCHEMA_VERSION}"
                    f"（last_job_id={backfill_summary['last_job_id']!r}, "
                    f"last_file_id={backfill_summary['last_file_id']!r}, "
                    f"updated_rows={backfill_summary['updated_rows']}）；请继续使用 --backfill-only 续跑。"
                ),
                is_error=True,
            )
            return 1

        # 游标跑完后必须实查两表未回填计数归零，防止误传 --after-* 跳过前序未回填行提前解锁版本。
        with backend.connect() as connection:
            pending = count_unbackfilled_mysql_index_rows(connection)
            if pending["document_jobs"] > 0 or pending["document_files"] > 0:
                payload = _base_payload(config, status="error", mode=requested_mode)
                payload["version_registered"] = False
                payload["backfill"] = backfill_summary
                payload["pending_backfill"] = pending
                payload["error"] = {
                    "reason": "unbackfilled_rows_remaining",
                    "message": "游标之后已无待处理行，但前序仍存在未回填历史行，暂不登记版本。",
                }
                _emit_output(
                    as_json=args.as_json,
                    payload=payload,
                    text=(
                        "失败：当前游标之后已无待回填行，但前序仍存在未回填历史行"
                        f"（document_jobs={pending['document_jobs']}, document_files={pending['document_files']}），"
                        "已拒绝登记版本；请不带 --after-* 起点重新执行 --backfill-only。"
                    ),
                    is_error=True,
                )
                return 1
            record_schema_version(connection, version=MYSQL_SCHEMA_VERSION)

        payload = _base_payload(config, status="ok", mode=requested_mode)
        payload["version_registered"] = True
        payload["backfill"] = backfill_summary
        payload["pending_backfill"] = pending
        _emit_output(
            as_json=args.as_json,
            payload=payload,
            text=(
                f"[{requested_mode}] MySQL schema 版本已就绪：{MYSQL_SCHEMA_VERSION}"
                f"（target={config.host}:{config.port}/{config.database}, ssl={config.ssl_enabled}, "
                f"updated_rows={backfill_summary['updated_rows']}）。"
            ),
        )
        return 0
    except MysqlIndexBackfillError as exc:
        payload = _base_payload(config, status="error", mode=requested_mode)
        payload["version_registered"] = False
        payload["error"] = exc.to_dict()
        _emit_output(
            as_json=args.as_json,
            payload=payload,
            text=(
                f"失败（索引列分批回填中断：table={exc.table}, failed_id={exc.failed_id}, "
                f"reason={exc.reason}, last_job_id={exc.last_job_id!r}, last_file_id={exc.last_file_id!r}, "
                f"committed_batches={exc.committed_batches}, updated_rows={exc.updated_rows}）。"
            ),
            is_error=True,
        )
        return 1
    except RuntimeError as exc:
        payload = _base_payload(config, status="error", mode=requested_mode)
        payload["error"] = {"reason": "runtime_error", "message": str(exc)}
        _emit_output(
            as_json=args.as_json,
            payload=payload,
            text=f"失败：{exc}",
            is_error=True,
        )
        return 1
    except (OSError, ssl.SSLError) as exc:
        payload = _base_payload(config, status="error", mode=requested_mode)
        payload["error"] = {"reason": "connection_or_tls_error", "error_type": type(exc).__name__}
        _emit_output(
            as_json=args.as_json,
            payload=payload,
            text=f"失败（连接或 TLS 初始化异常：{type(exc).__name__}）。",
            is_error=True,
        )
        return 1
    except Exception as exc:
        payload = _base_payload(config, status="error", mode=requested_mode)
        payload["error"] = {"reason": "unexpected_error", "error_type": type(exc).__name__}
        _emit_output(
            as_json=args.as_json,
            payload=payload,
            text=f"失败（MySQL 迁移执行异常：{type(exc).__name__}，请检查数据库状态与配置）。",
            is_error=True,
        )
        return 1
    finally:
        backend.close()


if __name__ == "__main__":
    raise SystemExit(main())
