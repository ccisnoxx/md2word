"""大文档人工复核的进程内强身份有界 LRU 索引缓存（ReviewManifest）。

设计约束：
- 仅缓存在当前运行时实例内部，跨 runtime/测试零共享；
- 缓存键覆盖任务身份、批次身份与所有关联文件的实时记录身份；
- 每次请求命中前仍必须完成调用方权限校验、文件实时状态/有效期检查与本地底层对象 stat 校验，
  任何文件变更、过期、删除或篡改均立即失效并退回完整读取验证。
"""

from __future__ import annotations

import os
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from typing import Any

from app.domains.resources.models import utc_now


@dataclass(frozen=True, slots=True)
class ReviewManifestKey:
    """强绑定任务、代次、批次快照与主文件身份的不可变缓存键。"""

    job_id: str
    job_identity: str
    batch_identity: str | None
    result_file_id: str | None
    result_sha256: str | None
    source_ir_file_id: str | None
    final_ir_file_id: str | None


@dataclass(frozen=True, slots=True)
class CachedReviewManifest:
    """不可变只读复核索引快照；仅供同身份请求只读共享，不持有任何用户会话状态。"""

    key: ReviewManifestKey
    manifest_sha256: str
    snapshot: Any
    source_ir: Any
    final_ir: Any
    target_content_ir: Any
    degraded_target_source_ir_file_id: str | None
    degraded_target_block_ids: frozenset[str]
    missing_notice_block_ids: frozenset[str]
    render_degradation_by_block: dict[str, str]
    basis: Any
    mapping: Any
    tables: tuple[Any, ...]
    references: tuple[Any, ...]
    terms: tuple[Any, ...]
    batch_evidence: tuple[Any, ...]
    source_units: dict[str, Any]
    target_units: dict[str, Any]
    components: dict[str, Any]
    limited: bool
    mapping_by_id: dict[str, Any]
    pages_by_index: dict[int, Any]
    fragments_by_block: dict[str, tuple[Any, ...]]
    tables_by_block: dict[str, tuple[Any, ...]]
    ordered_blocks: tuple[Any, ...]
    blocks_by_id: dict[str, Any]
    raw_blocks_by_id: dict[str, Any]
    table_to_block_ids: dict[str, tuple[str, ...]]
    available_source_pages: tuple[int, ...]
    problem_counts: dict[str, int]
    observed_records: tuple[tuple[str, Any], ...]
    live_file_ids: tuple[str, ...]
    local_stat_fingerprints: tuple[tuple[str, int, int], ...] = field(default=())


def capture_local_stat_fingerprints(
    file_upload_service: Any,
    records: list[Any],
) -> tuple[tuple[str, int, int], ...]:
    """对本地存储对象记录微秒级 (path, mtime_ns, size) 指纹，确保磁盘原地删除或篡改时缓存立即失效。"""
    storage = getattr(file_upload_service, "storage", None)
    resolve_path = getattr(storage, "resolve_path", None)
    if not callable(resolve_path):
        return ()
    fingerprints: list[tuple[str, int, int]] = []
    seen_paths: set[str] = set()
    for record in records:
        object_key = getattr(record, "object_key", None)
        if not isinstance(object_key, str) or not object_key:
            continue
        try:
            path = resolve_path(object_key)
        except Exception:
            continue
        if not isinstance(path, (str, os.PathLike)):
            continue
        path_str = str(Path(path))
        if path_str in seen_paths:
            continue
        seen_paths.add(path_str)
        try:
            stat = os.stat(path_str)
        except OSError:
            return ()
        fingerprints.append((path_str, stat.st_mtime_ns, stat.st_size))
    return tuple(fingerprints)


def _stat_fingerprints_match(fingerprints: tuple[tuple[str, int, int], ...]) -> bool:
    for path_str, expected_mtime_ns, expected_size in fingerprints:
        try:
            stat = os.stat(path_str)
        except OSError:
            return False
        if stat.st_mtime_ns != expected_mtime_ns or stat.st_size != expected_size:
            return False
    return True


class ReviewManifestCache:
    """线程安全的进程内有界 LRU 复核索引缓存。"""

    def __init__(self, max_entries: int = 16) -> None:
        self._max_entries = max(0, int(max_entries))
        self._lock = RLock()
        self._entries: OrderedDict[ReviewManifestKey, CachedReviewManifest] = OrderedDict()

    @property
    def max_entries(self) -> int:
        return self._max_entries

    def get_verified(
        self,
        key: ReviewManifestKey,
        *,
        file_repository: Any,
    ) -> CachedReviewManifest | None:
        """按强键查找缓存并在返回前实时复核全部已观察文件记录、有效期与本地对象指纹。"""
        if self._max_entries <= 0:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)

        now = utc_now()
        for file_id, cached_record in entry.observed_records:
            current_record = file_repository.get_document_file(file_id)
            if current_record != cached_record:
                self.invalidate(key)
                return None
            if (
                current_record is not None
                and file_id in entry.live_file_ids
                and current_record.expires_at is not None
                and current_record.expires_at <= now
            ):
                self.invalidate(key)
                return None
        if entry.local_stat_fingerprints and not _stat_fingerprints_match(entry.local_stat_fingerprints):
            self.invalidate(key)
            return None
        return entry

    def put(self, entry: CachedReviewManifest) -> None:
        if self._max_entries <= 0:
            return
        with self._lock:
            self._entries[entry.key] = entry
            self._entries.move_to_end(entry.key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def invalidate(self, key: ReviewManifestKey) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
