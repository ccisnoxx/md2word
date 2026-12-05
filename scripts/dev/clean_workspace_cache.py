#!/usr/bin/env python3
"""本地安全清理脚本：一键清理测试临时文件与缓存，不触碰 Git、stash、依赖与源码。"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Sequence


DEFAULT_ROOT = Path(__file__).resolve().parents[2]

# 仅清空目录内非保留项，保留目录本身（与 .gitignore 的 tests/tmp/* + !tests/tmp/.gitkeep 对齐）。
EMPTY_DIR_TARGETS: tuple[tuple[str, frozenset[str]], ...] = (
    ("tests/tmp", frozenset({".gitkeep"})),
)

# 命中后整目录移除的固定测试产物与工具缓存白名单。
REMOVE_DIR_TARGETS: tuple[str, ...] = (
    "frontend/test-results",
    "frontend/playwright-report",
    "frontend/coverage",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
)

# 递归扫描 __pycache__ 时直接跳过的目录名（严格保护 Git、依赖环境与本地数据目录）。
PRUNE_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        ".python_packages",
        "node_modules",
        "mineru_result",
        "var",
        "data",
    }
)

# 已被固定规则接管或明确不进入扫描的相对路径（保护 frontend/dist，且避免与 __pycache__ 扫描重复）。
PRUNE_RELATIVE_PATHS: frozenset[str] = frozenset(
    {path for path, _ in EMPTY_DIR_TARGETS} | set(REMOVE_DIR_TARGETS) | {"frontend/dist"}
)

# 剥离可能重定向仓库或索引的外部 Git 环境变量，强制 git -C 读取目标仓库自身索引。
STRIPPED_GIT_ENV_VARS: frozenset[str] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    }
)


class CleanupGuardError(Exception):
    """仓库根目录或 Git 跟踪清单校验失败时抛出，确保未校验前拒绝删除。"""


@dataclass(frozen=True)
class CleanupCandidate:
    rel_path: str
    path: Path
    category: str
    size_bytes: int
    is_dir: bool


@dataclass(frozen=True)
class SkippedEntry:
    rel_path: str
    reason: str


@dataclass(frozen=True)
class FailedEntry:
    rel_path: str
    error: str


@dataclass
class CleanupReport:
    root: Path
    dry_run: bool
    matched: list[CleanupCandidate] = field(default_factory=list)
    deleted: list[CleanupCandidate] = field(default_factory=list)
    skipped: list[SkippedEntry] = field(default_factory=list)
    failed: list[FailedEntry] = field(default_factory=list)

    @property
    def matched_bytes(self) -> int:
        return sum(item.size_bytes for item in self.matched)

    @property
    def reclaimed_bytes(self) -> int:
        return sum(item.size_bytes for item in self.deleted)


def _format_bytes(size: int) -> str:
    value = float(max(size, 0))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return f"{int(value)} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{size} B"


def _run_git_readonly(root: Path, *args: str) -> bytes:
    """只读执行 Git 查询；剥离外部重定向环境变量，不修改任何 refs、stash、index 或工作树。"""
    sanitized_env = {
        key: value for key, value in os.environ.items() if key not in STRIPPED_GIT_ENV_VARS
    }
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            check=False,
            env=sanitized_env,
        )
    except OSError as exc:
        raise CleanupGuardError(f"无法执行 git 命令：{exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise CleanupGuardError(
            f"目标目录不是有效的 Git 仓库或 Git 读取失败：{detail or f'退出码 {result.returncode}'}"
        )
    return result.stdout


def _verify_repo_root(root: Path) -> Path:
    resolved = root.resolve()
    if not resolved.is_dir():
        raise CleanupGuardError(f"目标路径不存在或不是目录：{resolved}")
    raw_top = _run_git_readonly(resolved, "rev-parse", "--show-toplevel")
    toplevel = Path(os.fsdecode(raw_top).rstrip("\r\n")).resolve()
    if toplevel != resolved:
        raise CleanupGuardError(
            f"只允许在 Git 仓库根目录执行清理（当前：{resolved}，仓库根：{toplevel}）。"
        )
    return resolved


def _load_tracked_paths(root: Path) -> tuple[set[str], set[str]]:
    """加载全部 Git 跟踪文件及其祖先目录集合，防止误删任何受跟踪文件。"""
    raw = _run_git_readonly(root, "ls-files", "-z")
    tracked_files: set[str] = set()
    tracked_dirs: set[str] = set()
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        rel_posix = Path(os.fsdecode(entry)).as_posix()
        tracked_files.add(rel_posix)
        parent = Path(rel_posix).parent
        while parent != Path("."):
            tracked_dirs.add(parent.as_posix())
            parent = parent.parent
    return tracked_files, tracked_dirs


def _is_within_root(root: Path, candidate: Path) -> bool:
    """确认路径位于仓库根目录内，且任意祖先目录均不包含符号链接改写。"""
    try:
        resolved_parent = candidate.parent.resolve()
        resolved_self = candidate.resolve()
    except OSError:
        return False
    return (
        resolved_parent == candidate.parent
        and resolved_self == candidate
        and resolved_parent.is_relative_to(root)
        and resolved_self.is_relative_to(root)
        and resolved_self != root
    )


def _measure_bytes(path: Path) -> int:
    """按 lstat 统计占用字节数，不跟随符号链接。"""
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return path.lstat().st_size
    except OSError:
        return 0

    total = 0
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        base = Path(dirpath)
        for name in filenames:
            file_path = base / name
            try:
                if not file_path.is_symlink():
                    total += file_path.lstat().st_size
            except OSError:
                continue
    return total


def _try_register_candidate(
    *,
    root: Path,
    candidate: Path,
    category: str,
    tracked_files: set[str],
    tracked_dirs: set[str],
    report: CleanupReport,
) -> None:
    rel_posix = candidate.relative_to(root).as_posix()
    if candidate.is_symlink():
        report.skipped.append(SkippedEntry(rel_posix, "跳过符号链接，不跨越链接目标删除"))
        return
    if not _is_within_root(root, candidate):
        report.skipped.append(SkippedEntry(rel_posix, "路径超出仓库根目录边界或经由符号链接祖先目录"))
        return
    if rel_posix in tracked_files or rel_posix in tracked_dirs:
        report.skipped.append(SkippedEntry(rel_posix, "受 Git 跟踪或包含受跟踪文件"))
        return

    is_dir = candidate.is_dir()
    report.matched.append(
        CleanupCandidate(
            rel_path=rel_posix,
            path=candidate,
            category=category,
            size_bytes=_measure_bytes(candidate),
            is_dir=is_dir,
        )
    )


def collect_candidates(root: Path) -> CleanupReport:
    """只读收集符合白名单且通过安全校验的待清理条目。"""
    resolved_root = _verify_repo_root(root)
    tracked_files, tracked_dirs = _load_tracked_paths(resolved_root)
    report = CleanupReport(root=resolved_root, dry_run=True)

    # 1. 仅清空内容的测试临时目录（如 tests/tmp，保留目录与 .gitkeep）
    for rel_dir, keep_names in EMPTY_DIR_TARGETS:
        target_dir = resolved_root / rel_dir
        if not target_dir.exists() and not target_dir.is_symlink():
            continue
        if target_dir.is_symlink():
            report.skipped.append(SkippedEntry(rel_dir, "跳过符号链接目录"))
            continue
        if not _is_within_root(resolved_root, target_dir):
            report.skipped.append(SkippedEntry(rel_dir, "路径超出仓库根目录边界或经由符号链接祖先目录"))
            continue
        if not target_dir.is_dir():
            continue
        for child in sorted(target_dir.iterdir(), key=lambda p: p.name):
            if child.name in keep_names:
                continue
            _try_register_candidate(
                root=resolved_root,
                candidate=child,
                category="测试临时文件",
                tracked_files=tracked_files,
                tracked_dirs=tracked_dirs,
                report=report,
            )

    # 2. 整目录移除的固定测试输出与工具缓存目录
    for rel_dir in REMOVE_DIR_TARGETS:
        target_dir = resolved_root / rel_dir
        if not target_dir.exists() and not target_dir.is_symlink():
            continue
        _try_register_candidate(
            root=resolved_root,
            candidate=target_dir,
            category="测试输出与工具缓存",
            tracked_files=tracked_files,
            tracked_dirs=tracked_dirs,
            report=report,
        )

    # 3. 仓库内 Python __pycache__（显式跳过依赖目录与 Git 目录）
    pycache_paths: list[Path] = []
    for dirpath, dirnames, _filenames in os.walk(resolved_root, topdown=True, followlinks=False):
        current = Path(dirpath)
        rel_current = "" if current == resolved_root else current.relative_to(resolved_root).as_posix()
        kept_dirnames: list[str] = []
        for name in sorted(dirnames):
            child_rel = f"{rel_current}/{name}" if rel_current else name
            if name in PRUNE_DIR_NAMES or child_rel in PRUNE_RELATIVE_PATHS:
                continue
            child_path = current / name
            if child_path.is_symlink():
                if name == "__pycache__":
                    report.skipped.append(SkippedEntry(child_rel, "跳过符号链接，不跨越链接目标删除"))
                continue
            if name == "__pycache__":
                pycache_paths.append(child_path)
                continue
            kept_dirnames.append(name)
        dirnames[:] = kept_dirnames

    for cache_dir in pycache_paths:
        _try_register_candidate(
            root=resolved_root,
            candidate=cache_dir,
            category="Python 字节码缓存",
            tracked_files=tracked_files,
            tracked_dirs=tracked_dirs,
            report=report,
        )

    return report


def clean_workspace(root: Path, *, dry_run: bool = False) -> CleanupReport:
    """执行白名单清理；dry_run=True 时仅统计，不修改任何文件。"""
    report = collect_candidates(root)
    report.dry_run = dry_run
    if dry_run:
        return report

    for item in report.matched:
        try:
            # 删除前二次校验非符号链接，避免扫描与删除间隙出现符号链接替换。
            if item.path.is_symlink():
                report.skipped.append(SkippedEntry(item.rel_path, "删除前检测到符号链接，已跳过"))
                continue
            if item.is_dir:
                shutil.rmtree(item.path)
            else:
                item.path.unlink()
        except OSError as exc:
            report.failed.append(FailedEntry(item.rel_path, str(exc)))
        else:
            report.deleted.append(item)
    return report


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "一键安全清理本地测试临时文件与缓存（tests/tmp 内容、Playwright/Vitest 输出、"
            "工具缓存与仓库内 __pycache__），绝不触碰 .git、stash、.venv、node_modules 与 Git 跟踪源码。"
        )
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="仅预览命中项与预计释放空间，不执行删除。",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_ROOT,
        help="可选指定目标 Git 仓库根目录（默认当前脚本所属仓库根目录）。",
    )
    return parser.parse_args(argv)


def _print_report(report: CleanupReport) -> None:
    if not report.matched and not report.skipped:
        mode = "DRY-RUN 预览" if report.dry_run else "清理"
        print(f"[{mode}] 未发现需要清理的测试临时文件或缓存。")
        return

    if report.dry_run:
        if report.matched:
            print(f"[DRY-RUN 预览] 命中 {len(report.matched)} 项：")
            for item in report.matched:
                print(f"  - [{item.category}] {item.rel_path} ({_format_bytes(item.size_bytes)})")
    elif report.deleted:
        print(f"[已清理] 删除 {len(report.deleted)} 项：")
        for item in report.deleted:
            print(f"  - [{item.category}] {item.rel_path} ({_format_bytes(item.size_bytes)})")

    if report.skipped:
        print(f"已跳过 {len(report.skipped)} 项（受保护）：")
        for item in report.skipped:
            print(f"  - {item.rel_path}：{item.reason}")

    if report.failed:
        print(f"清理失败 {len(report.failed)} 项：", file=sys.stderr)
        for item in report.failed:
            print(f"  - {item.rel_path}：{item.error}", file=sys.stderr)

    if report.dry_run:
        print(
            f"[DRY-RUN 汇总] 共 {len(report.matched)} 项，"
            f"预计可释放 {_format_bytes(report.matched_bytes)}（{report.matched_bytes} 字节）；"
            f"跳过 {len(report.skipped)} 项。未修改 stash、依赖和源码。"
        )
    else:
        print(
            f"[清理完成] 已删除 {len(report.deleted)}/{len(report.matched)} 项，"
            f"释放 {_format_bytes(report.reclaimed_bytes)}（{report.reclaimed_bytes} 字节）；"
            f"跳过 {len(report.skipped)} 项，失败 {len(report.failed)} 项。已保留 stash、依赖和源码。"
        )


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        report = clean_workspace(args.root, dry_run=args.dry_run)
    except CleanupGuardError as exc:
        print(f"安全校验未通过，已中止清理：{exc}", file=sys.stderr)
        return 2
    _print_report(report)
    return 0 if not report.failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
