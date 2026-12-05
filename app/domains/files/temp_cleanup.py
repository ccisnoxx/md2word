"""持久化临时目录陈旧文件与目录的安全白名单清理器。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import stat


UPLOAD_SPOOL_DIR_NAME = "upload_spools"
UPLOAD_SPOOL_FILE_PREFIX = "upload_spool_"

# 仅允许清理本系统 Worker 与上传校验在持久化临时目录内创建的受管前缀，绝不泛扫 template_*.docx 等业务文件。
MANAGED_TEMP_DIR_PREFIXES: tuple[str, ...] = (
    "document_job_mineru_",
    "document_job_ir_",
    "document_ir_mineru_",
    "document_ir_pdf_value_",
    "table_value_review_source_",
    "table_crop_",
    "page_raster_",
    "pdfinfo_env_",
    "poppler_obs_env_",
    "pdf_upload_validate_",
    "word-preview-",
    "word-page-observe-",
    "md2word-img-archive-",
)

_MAX_REPORTED_CANDIDATES = 200


@dataclass(frozen=True, slots=True)
class StaleTempCleanupReport:
    """持久化临时目录清理的脱敏统计结果（不含宿主机绝对路径）。"""

    dry_run: bool
    generated_at: str
    grace_seconds: int
    scanned_entries: int
    matched_files: int
    matched_directories: int
    deleted_files: int
    deleted_directories: int
    reclaimed_bytes: int
    skipped_recent: int
    skipped_unmanaged: int
    skipped_symlinks: int
    failed_entries: int
    candidate_names: tuple[str, ...] = ()


class StaleTempFileCleaner:
    """按受管前缀白名单与宽限期安全回收持久化卷上的陈旧临时文件与目录。"""

    def __init__(
        self,
        tmp_dir: Path,
        *,
        grace_seconds: int = 3600,
        managed_dir_prefixes: tuple[str, ...] = MANAGED_TEMP_DIR_PREFIXES,
    ) -> None:
        if grace_seconds < 0:
            raise ValueError("grace_seconds 不能小于 0。")
        self.tmp_dir = Path(tmp_dir)
        self.grace_seconds = grace_seconds
        self.managed_dir_prefixes = managed_dir_prefixes

    def cleanup(
        self,
        *,
        dry_run: bool = True,
        grace_seconds: int | None = None,
        now: datetime | None = None,
    ) -> StaleTempCleanupReport:
        """扫描并按需清理超宽限期的受管临时条目，跳过符号链接与非受管文件。"""
        effective_grace = self.grace_seconds if grace_seconds is None else grace_seconds
        if effective_grace < 0:
            raise ValueError("grace_seconds 不能小于 0。")
        effective_now = self._normalize_now(now)
        cutoff_ts = (effective_now - timedelta(seconds=effective_grace)).timestamp()

        scanned_entries = 0
        matched_files = 0
        matched_directories = 0
        deleted_files = 0
        deleted_directories = 0
        reclaimed_bytes = 0
        skipped_recent = 0
        skipped_unmanaged = 0
        skipped_symlinks = 0
        failed_entries = 0
        candidates: list[str] = []

        # 先判定符号链接再检查 exists()，避免悬空符号链接被误判为不存在而漏计 skipped_symlinks。
        if self.tmp_dir.is_symlink():
            return StaleTempCleanupReport(
                dry_run=dry_run,
                generated_at=effective_now.isoformat(),
                grace_seconds=effective_grace,
                scanned_entries=0,
                matched_files=0,
                matched_directories=0,
                deleted_files=0,
                deleted_directories=0,
                reclaimed_bytes=0,
                skipped_recent=0,
                skipped_unmanaged=0,
                skipped_symlinks=1,
                failed_entries=0,
            )

        if not self.tmp_dir.exists() or not self.tmp_dir.is_dir():
            return StaleTempCleanupReport(
                dry_run=dry_run,
                generated_at=effective_now.isoformat(),
                grace_seconds=effective_grace,
                scanned_entries=0,
                matched_files=0,
                matched_directories=0,
                deleted_files=0,
                deleted_directories=0,
                reclaimed_bytes=0,
                skipped_recent=0,
                skipped_unmanaged=0,
                skipped_symlinks=0,
                failed_entries=0,
            )

        # 1. 扫描 upload_spools 子目录中的受管上传 spool 常规文件。
        spool_dir = self.tmp_dir / UPLOAD_SPOOL_DIR_NAME
        if spool_dir.is_symlink():
            skipped_symlinks += 1
        elif spool_dir.is_dir():
            try:
                with os.scandir(spool_dir) as it:
                    spool_entries = list(it)
            except FileNotFoundError:
                spool_entries = []
            except OSError:
                failed_entries += 1
                spool_entries = []
            for entry in spool_entries:
                scanned_entries += 1
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    failed_entries += 1
                    continue
                if stat.S_ISLNK(st.st_mode):
                    skipped_symlinks += 1
                    continue
                if not stat.S_ISREG(st.st_mode) or not entry.name.startswith(UPLOAD_SPOOL_FILE_PREFIX):
                    skipped_unmanaged += 1
                    continue
                if st.st_mtime > cutoff_ts:
                    skipped_recent += 1
                    continue
                matched_files += 1
                if len(candidates) < _MAX_REPORTED_CANDIDATES:
                    candidates.append(f"{UPLOAD_SPOOL_DIR_NAME}/{entry.name}")
                if dry_run:
                    reclaimed_bytes += st.st_size
                else:
                    try:
                        Path(entry.path).unlink()
                        deleted_files += 1
                        reclaimed_bytes += st.st_size
                    except FileNotFoundError:
                        continue
                    except OSError:
                        failed_entries += 1

        # 2. 扫描 tmp_dir 根目录下的受管 Worker/Poppler 临时目录。
        try:
            with os.scandir(self.tmp_dir) as it:
                root_entries = list(it)
        except FileNotFoundError:
            root_entries = []
        except OSError:
            failed_entries += 1
            root_entries = []
        for entry in root_entries:
            if entry.name == UPLOAD_SPOOL_DIR_NAME:
                continue
            scanned_entries += 1
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                failed_entries += 1
                continue
            if stat.S_ISLNK(st.st_mode):
                skipped_symlinks += 1
                continue
            if not stat.S_ISDIR(st.st_mode) or not entry.name.startswith(self.managed_dir_prefixes):
                skipped_unmanaged += 1
                continue
            try:
                latest_mtime, dir_bytes, has_symlink = self._inspect_directory_tree(
                    Path(entry.path), root_mtime=st.st_mtime,
                )
            except FileNotFoundError:
                continue
            except OSError:
                failed_entries += 1
                continue
            if has_symlink:
                skipped_symlinks += 1
                continue
            if latest_mtime > cutoff_ts:
                skipped_recent += 1
                continue
            entry_path = Path(entry.path)
            if not dry_run and entry_path.is_symlink():
                # 防止扫描后到删除前被并发替换为符号链接，跳过且不重复计入 matched_directories。
                skipped_symlinks += 1
                continue
            matched_directories += 1
            if len(candidates) < _MAX_REPORTED_CANDIDATES:
                candidates.append(entry.name)
            if dry_run:
                reclaimed_bytes += dir_bytes
            else:
                try:
                    shutil.rmtree(entry_path)
                    deleted_directories += 1
                    reclaimed_bytes += dir_bytes
                except FileNotFoundError:
                    continue
                except OSError:
                    failed_entries += 1

        return StaleTempCleanupReport(
            dry_run=dry_run,
            generated_at=effective_now.isoformat(),
            grace_seconds=effective_grace,
            scanned_entries=scanned_entries,
            matched_files=matched_files,
            matched_directories=matched_directories,
            deleted_files=deleted_files,
            deleted_directories=deleted_directories,
            reclaimed_bytes=reclaimed_bytes,
            skipped_recent=skipped_recent,
            skipped_unmanaged=skipped_unmanaged,
            skipped_symlinks=skipped_symlinks,
            failed_entries=failed_entries,
            candidate_names=tuple(sorted(candidates)),
        )

    @staticmethod
    def _inspect_directory_tree(root: Path, *, root_mtime: float) -> tuple[float, int, bool]:
        """遍历受管临时目录计算最新修改时间与总字节数，遇到任何符号链接立即中止并标记。"""
        latest_mtime = root_mtime
        total_bytes = 0
        stack: list[Path] = [root]
        while stack:
            current = stack.pop()
            with os.scandir(current) as entries:
                for entry in entries:
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode):
                        return latest_mtime, total_bytes, True
                    if st.st_mtime > latest_mtime:
                        latest_mtime = st.st_mtime
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(st.st_mode):
                        total_bytes += st.st_size
        return latest_mtime, total_bytes, False

    @staticmethod
    def _normalize_now(value: datetime | None) -> datetime:
        if value is None:
            return datetime.now(timezone.utc)
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
