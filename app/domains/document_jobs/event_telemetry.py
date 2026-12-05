from __future__ import annotations

# app/domains/document_jobs/event_telemetry.py: 零重依赖的文档任务事件写入失败观测跟踪与脱敏日志辅助。

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from threading import Lock


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class JobEventFailureSnapshot:
    """进程内文档任务事件写入失败观测快照（仅含脱敏异常类名，不含原始异常正文）。"""

    failure_count: int = 0
    last_failed_at: datetime | None = None
    last_error_code: str | None = None


class JobEventFailureTracker:
    """线程安全记录当前进程内文档任务事件写入失败次数与最近脱敏错误码。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._failure_count = 0
        self._last_failed_at: datetime | None = None
        self._last_error_code: str | None = None

    def record_failure(self, error_code: str) -> JobEventFailureSnapshot:
        """累计一次脱敏事件写入失败并返回最新快照。"""

        normalized = (error_code or "Exception").strip() or "Exception"
        now = _utc_now()
        with self._lock:
            self._failure_count += 1
            self._last_failed_at = now
            self._last_error_code = normalized
            return JobEventFailureSnapshot(
                failure_count=self._failure_count,
                last_failed_at=self._last_failed_at,
                last_error_code=self._last_error_code,
            )

    def snapshot(self) -> JobEventFailureSnapshot:
        """读取当前进程内事件写入失败的只读快照。"""

        with self._lock:
            return JobEventFailureSnapshot(
                failure_count=self._failure_count,
                last_failed_at=self._last_failed_at,
                last_error_code=self._last_error_code,
            )


def record_job_event_write_failure(
    tracker: JobEventFailureTracker | None,
    exc: BaseException,
    *,
    job_id: str,
    stage: str,
    event_type: str,
    trace_id: str | None,
) -> JobEventFailureSnapshot | None:
    """统一记录脱敏 system 错误日志并递增失败计数，绝不输出异常正文、连接串或 payload。"""

    error_code = type(exc).__name__
    logging.getLogger("system").error(
        "[trace_id=%s job_id=%s stage=%s event_type=%s error_type=%s] 文档任务事件写入失败，已提交主状态保持有效。",
        trace_id,
        job_id,
        stage,
        event_type,
        error_code,
    )
    if tracker is None:
        return None
    return tracker.record_failure(error_code)
