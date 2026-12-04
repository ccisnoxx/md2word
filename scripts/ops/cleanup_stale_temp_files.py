#!/usr/bin/env python3
"""运维持久化临时目录陈旧文件与目录清理脚本（默认 --dry-run，不执行删除）。"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import sys
from pathlib import Path
from typing import Sequence

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.config import Settings
from app.domains.files.temp_cleanup import StaleTempFileCleaner


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="按受管前缀白名单清理持久化临时目录中的陈旧上传 spool 与 Worker 临时目录（默认 dry-run）。"
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="执行实际删除；未传此参数时默认 dry-run 仅统计。",
    )
    parser.add_argument(
        "--grace-seconds",
        type=int,
        default=None,
        help="宽限期秒数（默认读取 ORPHAN_RECONCILIATION_GRACE_SECONDS=3600）。",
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
        help="以 JSON 格式输出脱敏统计报告。",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    settings_kwargs = {"data_dir": args.data_dir} if args.data_dir else {}
    settings = Settings(**settings_kwargs)
    grace_seconds = (
        settings.orphan_reconciliation_grace_seconds
        if args.grace_seconds is None
        else args.grace_seconds
    )
    if grace_seconds < 0:
        print("错误：--grace-seconds 不能小于 0。", file=sys.stderr)
        return 2
    cleaner = StaleTempFileCleaner(settings.tmp_dir, grace_seconds=grace_seconds)
    report = cleaner.cleanup(dry_run=not args.execute)
    if args.as_json:
        print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    else:
        mode = "EXECUTE" if args.execute else "DRY-RUN"
        print(
            f"[{mode}] 扫描 {report.scanned_entries} 项：命中文件 {report.matched_files}（已删 {report.deleted_files}），"
            f"命中目录 {report.matched_directories}（已删 {report.deleted_directories}），"
            f"可释放/已释放 {report.reclaimed_bytes} 字节；"
            f"跳过近期 {report.skipped_recent}、非受管 {report.skipped_unmanaged}、符号链接 {report.skipped_symlinks}、"
            f"失败 {report.failed_entries}。"
        )
    return 0 if report.failed_entries == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
