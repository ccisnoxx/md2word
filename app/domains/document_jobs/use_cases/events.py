from __future__ import annotations

# app/domains/document_jobs/use_cases/events.py: document_job 事件写入。

from uuid import uuid4

from app.domains.document_jobs.event_telemetry import (
    JobEventFailureTracker,
    record_job_event_write_failure,
)
from app.domains.document_jobs.models import (
    DocumentJobEventLevel,
    DocumentJobEventRecord,
    DocumentJobEventType,
    DocumentJobRecord,
    DocumentJobStage,
)
from app.domains.document_jobs.repository import DocumentJobEventRepositoryProtocol


class DocumentJobEventWriter:
    """document_job 用例层事件构造与异常隔离写入器。"""

    def __init__(
        self,
        *,
        event_repository: DocumentJobEventRepositoryProtocol,
        event_failure_tracker: JobEventFailureTracker | None = None,
    ) -> None:
        self.event_repository = event_repository
        self.event_failure_tracker = event_failure_tracker or JobEventFailureTracker()

    def build_event(
        self,
        job: DocumentJobRecord,
        *,
        event_type: DocumentJobEventType,
        stage: DocumentJobStage,
        level: DocumentJobEventLevel,
        message: str,
        payload: dict,
        trace_id: str | None,
        duration_ms: int | None = None,
    ) -> DocumentJobEventRecord:
        """构造用例层事件记录；调用方负责保证 payload 不包含敏感全文。"""

        return DocumentJobEventRecord(
            id=f"event_{uuid4().hex[:12]}",
            tenant_id=job.tenant_id,
            company_id=job.company_id,
            job_id=job.id,
            created_by=job.created_by,
            stage=stage,
            level=level,
            event_type=event_type,
            message=message,
            payload=payload,
            duration_ms=duration_ms,
            trace_id=trace_id,
        )

    def record_event(
        self,
        job: DocumentJobRecord,
        *,
        event_type: DocumentJobEventType,
        stage: DocumentJobStage,
        level: DocumentJobEventLevel,
        message: str,
        payload: dict,
        trace_id: str | None,
        duration_ms: int | None = None,
    ) -> bool:
        """写入 document_job 事件；写入失败被隔离为脱敏日志与失败计数，不中断已提交主业务。"""

        event = self.build_event(
            job,
            event_type=event_type,
            stage=stage,
            level=level,
            message=message,
            payload=payload,
            trace_id=trace_id,
            duration_ms=duration_ms,
        )
        try:
            self.event_repository.append_document_job_event(job.id, event)
        except Exception as exc:
            record_job_event_write_failure(
                self.event_failure_tracker,
                exc,
                job_id=job.id,
                stage=stage,
                event_type=event_type,
                trace_id=trace_id,
            )
            return False
        return True
