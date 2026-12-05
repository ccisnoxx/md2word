#!/usr/bin/env python3
"""运维孤儿产物扫描与受控对账脚本（默认 --dry-run，不删除对象或修改元数据）。"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
import socket
import sys
from pathlib import Path
from typing import Sequence
from uuid import uuid4

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.config import Settings
from app.main import build_runtime
from app.domains.files.cleanup_lock import (
    FILE_CLEANUP_EXECUTION_LOCK_TTL_SECONDS,
    FILE_ORPHAN_RECONCILIATION_EXECUTE_LOCK_NAME,
    FileRetentionCleanupLockConflict,
    FileRetentionCleanupLockService,
)
from app.domains.files.orphan_reconciliation import (
    ALL_ORPHAN_CATEGORIES,
    ORPHAN_RECONCILE_CONFIRMATION_PHRASE,
    OrphanCategory,
    OrphanReconciliationService,
)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="扫描并对账 6 类孤儿/非权威产物（默认 dry-run 只读扫描，不会产生任何破坏性副作用）。"
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="执行真实对账清理；未传此参数时默认 dry-run。",
    )
    parser.add_argument(
        "--categories",
        nargs="+",
        choices=ALL_ORPHAN_CATEGORIES,
        default=None,
        help="指定扫描或对账的类别；non_authoritative_obsolete 必须显式指定才会清理。",
    )
    parser.add_argument(
        "--grace-seconds",
        type=int,
        default=None,
        help="宽限期秒数（默认读取 ORPHAN_RECONCILIATION_GRACE_SECONDS=3600）。",
    )
    parser.add_argument(
        "--limit-per-category",
        type=int,
        default=200,
        help="每个类别单次最大扫描条数（1..1000）。",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=50,
        help="单次对账最大处理条数（1..500）。",
    )
    parser.add_argument(
        "--include-s3",
        action="store_true",
        help="是否包含 S3 对象与超期 Multipart Upload 扫描/对账。",
    )
    parser.add_argument(
        "--preview-hash",
        type=str,
        default=None,
        help="双阶段执行确认用的 preview_hash（先不带 --execute 运行获取）。",
    )
    parser.add_argument(
        "--reason",
        type=str,
        default=None,
        help="执行对账时的运维原因说明（--execute 必填）。",
    )
    parser.add_argument(
        "--confirmation",
        type=str,
        default=None,
        help=f"执行对账时的确认短语（需精确匹配：{ORPHAN_RECONCILE_CONFIRMATION_PHRASE}）。",
    )
    parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="可选覆盖 DATA_DIR（主要用于本地排查或测试）。",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以 JSON 格式输出脱敏报告。",
    )
    return parser.parse_args(argv)


def _json_default(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"无法序列化类型: {type(value).__name__}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings_kwargs = {"data_dir": args.data_dir} if args.data_dir else {}
    settings = Settings(**settings_kwargs)
    runtime = build_runtime(settings, initialize=False)
    try:
        service = OrphanReconciliationService(
            settings=runtime.settings,
            file_repository=runtime.document_file_repository,
            job_repository=runtime.document_job_repository,
            file_service=runtime.file_upload_service,
        )
        categories: list[OrphanCategory] | None = args.categories
        if not args.execute:
            report = service.scan(
                categories=categories,
                grace_seconds=args.grace_seconds,
                limit_per_category=args.limit_per_category,
                include_s3=args.include_s3,
            )
            payload = {
                "mode": "dry_run_scan",
                "generated_at": report.generated_at,
                "grace_seconds": report.grace_seconds,
                "include_s3": report.include_s3,
                "categories": report.categories,
                "preview_hash": report.preview_hash,
                "confirmation_phrase": report.confirmation_phrase,
                "counts_by_category": report.counts_by_category,
                "truncated_categories": report.truncated_categories,
                "candidate_count": len(report.candidates),
                "safety": report.safety,
            }
        else:
            lock_service = FileRetentionCleanupLockService(
                runtime.file_retention_cleanup_lock_repository,
                lock_name=FILE_ORPHAN_RECONCILIATION_EXECUTE_LOCK_NAME,
            )
            owner_id = f"cli:orphan_reconcile:{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
            try:
                lock = lock_service.acquire(
                    owner_id=owner_id,
                    ttl_seconds=FILE_CLEANUP_EXECUTION_LOCK_TTL_SECONDS,
                    metadata={"action": "cli_orphan_reconcile_execute"},
                )
            except FileRetentionCleanupLockConflict as exc:
                error_payload = {
                    "mode": "execute_reconcile",
                    "error_code": exc.code,
                    "message": exc.message,
                }
                if args.as_json:
                    print(json.dumps(error_payload, ensure_ascii=False, indent=2), file=sys.stderr)
                else:
                    print(f"[孤儿产物对账] 分布式锁冲突，已放弃执行：{exc.message}", file=sys.stderr)
                return 2
            try:
                report = service.reconcile(
                    dry_run=False,
                    categories=categories,
                    grace_seconds=args.grace_seconds,
                    limit_per_category=args.limit_per_category,
                    max_items=args.max_items,
                    include_s3=args.include_s3,
                    preview_hash=args.preview_hash,
                    reason=args.reason,
                    confirmation=args.confirmation,
                )
            finally:
                try:
                    lock_service.release(
                        owner_id=lock.owner_id,
                        fencing_token=lock.fencing_token,
                        allow_expired=True,
                    )
                except Exception:
                    pass
            payload = {
                "mode": "execute_reconcile",
                **asdict(report),
            }

        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default))
        else:
            print(f"[孤儿产物对账] mode={payload['mode']} preview_hash={payload['preview_hash']}")
            if not args.execute:
                print(f"宽限期={payload['grace_seconds']}s 各类候选={payload['counts_by_category']}")
            else:
                print(f"宽限期={payload['grace_seconds']}s 汇总={payload['totals']}")
        return 0
    finally:
        runtime.close()


if __name__ == "__main__":
    raise SystemExit(main())
