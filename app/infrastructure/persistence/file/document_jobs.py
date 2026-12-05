from __future__ import annotations

# app/infrastructure/persistence/file/document_jobs.py: file backend 的 document_jobs adapter。

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, ExitStack, nullcontext
from datetime import datetime, timezone
from typing import Any, Literal

from app.domains.document_jobs.new_generation import (
    GENERATION_REQUESTS_ENVELOPE, NewGenerationAcceptance, NewGenerationSubmission, NewGenerationLedgerEntry,
    TableValueColumnReplay, new_generation_file_ids, read_table_value_column_replay,
    NewGenerationCommitUnknownError, accept_new_generation, decode_generation_requests,
    ensure_generation_ledger_not_patched, hydrate_job_from_payload, read_generation_request, replay_generation_request,
)
from app.domains.document_jobs.publication import (
    PUBLICATION_ENVELOPE, PublicationRecord, PublicationSubmission, commit_publication, decode_file_publications, validate_publication_history,
)
from app.domains.document_jobs.review import (
    REVIEW_ENVELOPE, ReviewEvidenceSnapshot, ReviewRecord, ReviewSubmission, decode_file_history, validate_history, submit_review,
)
from app.domains.document_jobs.callback_state import (
    TerminalCallbackStatus,
    claim_callback_message_state,
    finish_callback_message_state,
    release_callback_message_lease_state,
)
from app.domains.document_jobs.models import (
    DocumentJobCallbackMessage,
    DocumentJobEventRecord,
    DocumentJobRecord,
    DocumentJobStageLeaseSubphase,
    DocumentJobTranslationBatchRecord,
)
from app.domains.document_jobs.stage_lease import (
    StageLeaseClaimResult,
    claim_stage_lease,
    merge_stage_lease_payload,
    release_stage_lease,
    renew_stage_lease,
    to_utc,
)
from app.domains.document_jobs.delivery_state import backfill_document_job_state_payload
from app.domains.document_jobs.list_query import DocumentJobListQuery, DocumentJobListResult, query_document_job_records
from app.domains.document_jobs.table_evidence import table_evidence_snapshot_values
from app.domains.document_jobs.event_telemetry import (
    JobEventFailureTracker,
    record_job_event_write_failure,
)
from app.domains.document_jobs.repository import (
    PendingJobEvents,
    TranslationBatchTreeInvalidError,
    UNSET_EXPECTED_FIELD,
    reduce_translation_batch_generation,
    reducer_blocks_result_promotion,
    resolve_pending_job_events,
    translation_plan_record,
    validate_expected_root_plans_or_raise,
    validate_translation_batch_tree_or_raise,
)
from app.infrastructure.persistence.file.backend import FilePersistenceBackend
from app.infrastructure.persistence.file.files import FileDocumentFileRepository
from app.domains.document_jobs.result_state import lifecycle_job, matches_current, patched_job, prepare_result, retry_job
from app.domains.files.models import DocumentFileRecord
from app.domains.resources.models import utc_now
from app.domains.document_jobs.preview_state import (
    PreviewArtifactObservation, PreviewClaim, PreviewClaimRequest, begin_preview_registration, claim_preview, finish_preview,
)
from app.infrastructure.persistence.file.record_lock import record_lock


class FileDocumentJobRepository:
    """同一主记录的全部写入共享短锁；对象 I/O 在调用方锁外进行。"""

    def __init__(self, backend: FilePersistenceBackend) -> None:
        self.backend = backend
        self._event_failure_tracker: JobEventFailureTracker | None = None

    def bind_event_failure_tracker(self, tracker: JobEventFailureTracker | None) -> None:
        """绑定进程内事件写入失败跟踪器，供双文件顺序追加降级上报。"""

        self._event_failure_tracker = tracker

    def _append_resolved_events(
        self,
        job_id: str,
        events: tuple[DocumentJobEventRecord, ...],
    ) -> None:
        if not events:
            return
        events_path = self.backend.document_jobs_dir / job_id / "events.jsonl"
        for event in events:
            try:
                self.backend.append_json_line(events_path, event.model_dump_json())
            except Exception as exc:
                record_job_event_write_failure(
                    self._event_failure_tracker,
                    exc,
                    job_id=job_id,
                    stage=event.stage,
                    event_type=event.event_type,
                    trace_id=event.trace_id,
                )

    def create_document_job(self, record: DocumentJobRecord) -> DocumentJobRecord:
        with record_lock(self.backend.document_jobs_dir / record.id / "job.lock"):
            existing = self.get_document_job(record.id)
            if existing is not None:
                if existing != record:
                    raise ValueError("任务 ID 已存在，不能覆盖主记录。")
                return existing
            self._write_job(None, record)
            return record

    def _write_job(self, connection: Any, record: DocumentJobRecord, *,
        generation_entry: NewGenerationLedgerEntry | None = None,
    ) -> None:
        payload = {**(connection or {}), **record.model_dump(mode="json")}
        if generation_entry is not None:
            payload[GENERATION_REQUESTS_ENVELOPE] = {
                **payload.get(GENERATION_REQUESTS_ENVELOPE, {}),
                generation_entry.acceptance.request_id: generation_entry.model_dump(mode="json"),
            }
        decode_generation_requests(payload)
        validate_history(record, decode_file_history(payload))
        validate_publication_history(record, decode_file_publications(payload))
        path = self.backend.document_jobs_dir / record.id / "job.json"
        if generation_entry is None:
            self.backend.write_json(path, payload)
        else:
            # temp 写入失败发生在提交前；只有 replace 已开始后才报告接受结果未知。
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(path.suffix + ".tmp")
            temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                temporary.replace(path)
            except Exception as exc:
                raise NewGenerationCommitUnknownError() from exc

    @contextmanager
    def _locked_payload(self, job_id: str) -> Iterator[tuple[Any, Any]]:
        with record_lock(self.backend.document_jobs_dir / job_id / "job.lock"):
            path = self.backend.document_jobs_dir / job_id / "job.json"
            if not path.exists():
                raise FileNotFoundError(f"文档任务不存在: {job_id}")
            payload = self.backend.read_json(path, {})
            job = DocumentJobRecord.model_validate(payload)
            if job.id != job_id:
                raise ValueError("任务寻址与 payload 的 id 不一致。")
            validate_history(job, decode_file_history(payload))
            validate_publication_history(job, decode_file_publications(payload))
            yield payload, payload

    @contextmanager
    def _locked_job(self, job_id: str) -> Iterator[tuple[Any, DocumentJobRecord]]:
        with self._locked_payload(job_id) as (connection, payload):
            yield connection, hydrate_job_from_payload(payload)

    def get_document_job(self, job_id: str) -> DocumentJobRecord | None:
        path = self.backend.document_jobs_dir / job_id / "job.json"
        if not path.exists():
            return None
        payload = self.backend.read_json(path, {})
        job = hydrate_job_from_payload(payload)
        validate_history(job, decode_file_history(payload))
        validate_publication_history(job, decode_file_publications(payload))
        return job

    def find_document_job_by_mineru_reference(
        self,
        *,
        data_id: str | None = None,
        batch_id: str | None = None,
    ) -> DocumentJobRecord | None:
        """按 MinerU data_id/job_id 或 batch_id 查找目标任务。"""

        normalized_data_id = (data_id or "").strip()
        normalized_batch_id = (batch_id or "").strip()
        if not normalized_data_id and not normalized_batch_id:
            return None
        jobs = self.list_document_jobs()
        if normalized_data_id:
            for job in jobs:
                if job.mineru_data_id == normalized_data_id or job.id == normalized_data_id:
                    return job
        if normalized_batch_id:
            for job in jobs:
                if job.mineru_batch_id == normalized_batch_id:
                    return job
        return None

    def count_unarchived_document_jobs_by_status(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for job in self.list_document_jobs():
            if job.archived_at is None:
                counts[job.status] = counts.get(job.status, 0) + 1
        return dict(sorted(counts.items()))

    def list_active_or_unsettled_document_jobs(self) -> list[DocumentJobRecord]:
        """仅返回未归档活跃任务与待结算 canceled 任务，剔除历史已结算 canceled。"""

        return [
            job
            for job in self.list_document_jobs()
            if (job.archived_at is None and job.status in {"pending", "queued", "running"})
            or (
                job.status == "canceled"
                and job.cancellation_settlement is not None
                and job.cancellation_settlement.state == "pending_settlement"
            )
        ]

    def find_shared_document_file_ids(
        self,
        files: Sequence[DocumentFileRecord],
        *,
        exclude_job_id: str,
    ) -> set[str]:
        """两步法检测仍被其他未删除任务引用的文件集合，消除任务删除中的 O(F×J) 重复扫描。"""

        if not files:
            return set()
        shared: set[str] = set()
        files_by_other_job: dict[str, list[str]] = {}
        for file in files:
            if file.job_id and file.job_id != exclude_job_id:
                files_by_other_job.setdefault(file.job_id, []).append(file.id)
        for other_job_id, file_ids in files_by_other_job.items():
            other_job = self.get_document_job(other_job_id)
            if other_job is not None and other_job.effective_deletion_state != "deleted":
                shared.update(file_ids)
        remaining = {file.id for file in files if file.id not in shared}
        if not remaining:
            return shared
        for other_job in self.list_document_jobs():
            if other_job.id == exclude_job_id or other_job.effective_deletion_state == "deleted":
                continue
            if other_job.source_file_id in remaining:
                shared.add(other_job.source_file_id)
                remaining.discard(other_job.source_file_id)
                if not remaining:
                    break
        return shared

    def list_document_jobs(self) -> list[DocumentJobRecord]:
        records: list[DocumentJobRecord] = []
        for path in sorted(self.backend.document_jobs_dir.glob("*/job.json")):
            payload = self.backend.read_json(path, {})
            job = hydrate_job_from_payload(payload)
            validate_history(job, decode_file_history(payload))
            validate_publication_history(job, decode_file_publications(payload))
            records.append(job)
        return sorted(records, key=lambda record: (record.created_at, record.id))

    def query_document_jobs(self, query: DocumentJobListQuery) -> DocumentJobListResult:
        """在单次可见任务/文件观察上筛选汇总；文件后端不提供跨全表原子快照。"""
        return query_document_job_records(self.list_document_jobs(), query,
            file_repository=FileDocumentFileRepository(self.backend))

    def is_document_job_table_evidence_snapshot_current(self, expected: DocumentJobRecord) -> bool:
        """每次沿原读取入口校验历史与当前字段，不缓存上次的重核结论。"""
        current = self.get_document_job(expected.id)
        return (current is not None and not current.is_deleting_or_deleted
            and table_evidence_snapshot_values(current) == table_evidence_snapshot_values(expected))

    def update_document_job_if_current(
        self, job_id: str, *, allowed_statuses: set[str], allowed_stages: set[str],
        expected_retry_count: int | None = None, expected_document_ir_file_id: str | None = None,
        require_no_prepared_result: bool = False, expected_prepared_result_file_id: str | None = None,
        preview_contribution: dict | None = None,
        pending_events: PendingJobEvents = (),
        expected_stage_lease_token: str | None = None,
        keep_stage_lease: bool = False,
        **patch: Any,
    ) -> DocumentJobRecord | None:
        ensure_generation_ledger_not_patched(patch)
        with self._locked_job(job_id) as (connection, existing):
            if not matches_current(existing, allowed_statuses=allowed_statuses, allowed_stages=allowed_stages,
                                   expected_retry_count=expected_retry_count,
                                   expected_document_ir_file_id=expected_document_ir_file_id,
                                   require_no_prepared_result=require_no_prepared_result,
                                   expected_prepared_result_file_id=expected_prepared_result_file_id,
                                   expected_stage_lease_token=expected_stage_lease_token):
                return None
            if patch.get("status") == "succeeded" and existing.timeout_at is not None and existing.timeout_at <= utc_now():
                return None
            updated = patched_job(
                existing,
                patch,
                preview_contribution=preview_contribution,
                keep_stage_lease=keep_stage_lease,
            )
            # 先在内存中构造完事件再写 job.json，避免回调异常留下主记录已更新但未完成事件解析的不一致。
            events = resolve_pending_job_events(pending_events, updated)
            self._write_job(connection, updated)
            self._append_resolved_events(updated.id, events)
            return updated

    def _write_stage_lease_payload(
        self,
        job_id: str,
        raw_payload: dict[str, Any],
        updated: DocumentJobRecord,
    ) -> None:
        self.backend.write_json(
            self.backend.document_jobs_dir / job_id / "job.json",
            merge_stage_lease_payload(raw_payload, updated),
        )

    def claim_document_job_stage_lease(
        self,
        job_id: str,
        *,
        expected_generation: int,
        allowed_stages: set[str],
        subphase: DocumentJobStageLeaseSubphase,
        lease_owner: str,
        lease_token: str | None = None,
        ttl_seconds: int,
        now: datetime | None = None,
    ) -> StageLeaseClaimResult:
        with self._locked_payload(job_id) as (_connection, raw_payload):
            existing = hydrate_job_from_payload(raw_payload)
            result = claim_stage_lease(
                existing,
                expected_generation=expected_generation,
                allowed_stages=allowed_stages,
                subphase=subphase,
                lease_owner=lease_owner,
                lease_token=lease_token,
                ttl_seconds=ttl_seconds,
                now=now,
            )
            if result.acquired:
                self._write_stage_lease_payload(job_id, raw_payload, result.job)
            return result

    def renew_document_job_stage_lease(
        self,
        job_id: str,
        *,
        expected_generation: int,
        allowed_stages: set[str],
        subphase: DocumentJobStageLeaseSubphase,
        lease_owner: str,
        lease_token: str,
        ttl_seconds: int,
        now: datetime | None = None,
    ) -> DocumentJobRecord | None:
        with self._locked_payload(job_id) as (_connection, raw_payload):
            existing = hydrate_job_from_payload(raw_payload)
            updated = renew_stage_lease(
                existing,
                expected_generation=expected_generation,
                allowed_stages=allowed_stages,
                subphase=subphase,
                lease_owner=lease_owner,
                lease_token=lease_token,
                ttl_seconds=ttl_seconds,
                now=now,
            )
            if updated is not None:
                self._write_stage_lease_payload(job_id, raw_payload, updated)
            return updated

    def release_document_job_stage_lease(
        self,
        job_id: str,
        *,
        lease_owner: str,
        lease_token: str,
    ) -> DocumentJobRecord | None:
        with self._locked_payload(job_id) as (_connection, raw_payload):
            existing = hydrate_job_from_payload(raw_payload)
            updated = release_stage_lease(
                existing,
                lease_owner=lease_owner,
                lease_token=lease_token,
            )
            if updated is not None:
                self._write_stage_lease_payload(job_id, raw_payload, updated)
            return updated

    def prepare_document_job_result(
        self, job_id: str, *, expected_retry_count: int, expected_document_ir_file_id: str,
        candidate: DocumentFileRecord,
        expected_stage_lease_token: str | None = None,
    ) -> DocumentJobRecord | None:
        with self._locked_job(job_id) as (connection, existing):
            updated = prepare_result(existing, expected_retry_count=expected_retry_count,
                                     expected_document_ir_file_id=expected_document_ir_file_id,
                                     candidate=candidate,
                                     expected_stage_lease_token=expected_stage_lease_token)
            if updated is not None:
                self._write_job(connection, updated)
            return updated

    def retry_document_job(
        self,
        job_id: str,
        *,
        expected_retry_count: int,
        max_retries: int,
        max_total_generations: int | None = None,
        **patch: Any,
    ) -> DocumentJobRecord | None:
        ensure_generation_ledger_not_patched(patch)
        with self._locked_payload(job_id) as (connection, payload):
            updated = retry_job(
                hydrate_job_from_payload(payload),
                expected_retry_count=expected_retry_count,
                max_retries=max_retries,
                max_total_generations=max_total_generations,
                generation_payload=payload,
                **patch,
            )
            if updated is not None:
                self._write_job(connection, updated)
            return updated

    def claim_document_job_preview(self, job_id: str, *, request: PreviewClaimRequest,
        observation: PreviewArtifactObservation | None = None,
    ) -> PreviewClaim:
        with self._locked_job(job_id) as (connection, existing):
            claim = claim_preview(existing, request, observation=observation, now=utc_now())
            if claim.job != existing:
                self._write_job(connection, claim.job)
            return claim

    def finish_document_job_preview(
        self, job_id: str, *, request: PreviewClaimRequest, revision: int, lease_token: str,
        status: str, manifest_file_id: str, error_code: str | None, retryable: bool, evidence: dict,
        page_quality_contribution: dict | None = None,
    ) -> DocumentJobRecord | None:
        with self._locked_job(job_id) as (connection, existing):
            updated = finish_preview(existing, request, revision=revision, lease_token=lease_token,
                status=status, manifest_file_id=manifest_file_id, error_code=error_code,
                retryable=retryable, evidence=evidence, page_quality_contribution=page_quality_contribution, now=utc_now())
            if updated is not None:
                self._write_job(connection, updated)
            return updated

    def begin_document_job_preview_registration(
        self, job_id: str, *, request: PreviewClaimRequest, revision: int, lease_token: str, attempt: int,
    ) -> DocumentJobRecord | None:
        with self._locked_job(job_id) as (connection, existing):
            updated = begin_preview_registration(existing, request, revision=revision, lease_token=lease_token,
                                                 attempt=attempt, now=utc_now())
            if updated is not None:
                self._write_job(connection, updated)
            return updated

    def update_document_job_review_if_current(
        self, job_id: str, *, submission: ReviewSubmission, evidence_snapshot: ReviewEvidenceSnapshot | None = None,
    ) -> DocumentJobRecord | None:
        lifecycle_lock = self.backend.publication_lifecycle_lock() if evidence_snapshot is not None else nullcontext()
        with lifecycle_lock, self._locked_payload(job_id) as (payload, _), ExitStack() as locks:
            existing = DocumentJobRecord.model_validate(payload)
            records = decode_file_history(payload)
            validate_history(existing, records)
            prior = next((r for r in records if r.id == submission.record_id), None)
            updated, record = submit_review(existing, submission, prior)
            if record is not None:
                if evidence_snapshot is not None:
                    current = self._lock_file_records(locks, evidence_snapshot.file_ids)
                    evidence_snapshot.require_current(existing, current, now=utc_now())
                self._insert_review(payload, record)
                self._write_job(payload, updated)
            return updated

    def backfill_document_job_state_if_missing(self, job_id: str) -> bool:
        with self._locked_payload(job_id) as (_, payload):
            updated = backfill_document_job_state_payload(payload)
            changed = updated != payload
            if changed:
                self.backend.write_json(self.backend.document_jobs_dir / job_id / "job.json", updated)
            return changed

    def update_document_job(
        self,
        job_id: str,
        *,
        pending_events: PendingJobEvents = (),
        **patch: Any,
    ) -> DocumentJobRecord:
        ensure_generation_ledger_not_patched(patch)
        with self._locked_job(job_id) as (connection, existing):
            updated = patched_job(existing, patch)
            events = resolve_pending_job_events(pending_events, updated)
            self._write_job(connection, updated)
            self._append_resolved_events(updated.id, events)
            return updated


    def update_document_job_lifecycle_if_current(
        self,
        job_id: str,
        *,
        expected_retry_count: int,
        action: Literal["archive", "delete", "delete_start", "delete_progress", "delete_fail", "delete_complete"],
        actor_id: str,
        occurred_at: datetime,
        delete_reason: str | None = None,
        deletion_plan: Any | None = None,
        deletion_lease_seconds: int = 300,
    ) -> DocumentJobRecord | None:
        with self._locked_job(job_id) as (connection, existing):
            updated = lifecycle_job(
                existing,
                expected_retry_count=expected_retry_count,
                action=action,
                actor_id=actor_id,
                occurred_at=occurred_at,
                delete_reason=delete_reason,
                deletion_plan=deletion_plan,
                deletion_lease_seconds=deletion_lease_seconds,
            )
            if updated is not None and updated != existing:
                self._write_job(connection, updated)
        return updated

    def get_document_job_generation_request(
        self, job_id: str, *, request_id: str, actor_id: str,
    ) -> tuple[NewGenerationAcceptance, DocumentJobRecord] | None:
        with self._locked_payload(job_id) as (_, payload):
            entry = read_generation_request(payload, request_id=request_id, actor_id=actor_id)
            result = (entry.acceptance, hydrate_job_from_payload(payload)) if entry is not None else None
        return result

    def get_document_job_table_value_column_replay(
        self, job_id: str, generation: int,
    ) -> TableValueColumnReplay | None:
        with self._locked_payload(job_id) as (_, payload):
            return read_table_value_column_replay(payload, job=hydrate_job_from_payload(payload),
                                                  generation=generation)

    def accept_document_job_new_generation(
        self,
        job_id: str,
        *,
        submission: NewGenerationSubmission,
        max_manual_generations: int,
        max_total_generations: int | None = None,
    ) -> tuple[NewGenerationAcceptance, DocumentJobRecord, bool]:
        from app.infrastructure.persistence.file.files import FileDocumentFileRepository

        files = FileDocumentFileRepository(self.backend)
        with self.backend.publication_lifecycle_lock(), self._locked_payload(job_id) as (payload, _):
            job = hydrate_job_from_payload(payload)
            prior = replay_generation_request(payload, submission)
            if prior is not None:
                return prior.acceptance, job, True
            with ExitStack() as locks:
                current_files = {}
                for file_id in new_generation_file_ids(job, submission):
                    locks.enter_context(record_lock(self.backend.document_files_dir / f"{file_id}.lock"))
                    file = files.get_document_file(file_id)
                    if file is not None:
                        current_files[file_id] = file
                updated, entry = accept_new_generation(
                    job,
                    submission,
                    current_files=current_files,
                    max_manual_generations=max_manual_generations,
                    max_total_generations=max_total_generations,
                    generation_payload=payload,
                    now=utc_now(),
                )
                self._write_job(payload, updated, generation_entry=entry)
            return entry.acceptance, updated, False

    def list_document_job_publications(self, job_id: str) -> list[PublicationRecord]:
        path = self.backend.document_jobs_dir / job_id / "job.json"
        if not path.exists():
            raise FileNotFoundError("文档任务不存在。")
        return decode_file_publications(self.backend.read_json(path, {}))

    def is_document_file_protected(self, file_id: str) -> bool:
        return any(file_id in record.protected_file_ids for record in self.backend.list_publication_records())

    def _lock_file_records(self, locks: ExitStack, file_ids: Sequence[str]) -> list[DocumentFileRecord]:
        current_files = []
        files = FileDocumentFileRepository(self.backend)
        for file_id in file_ids:
            locks.enter_context(record_lock(self.backend.document_files_dir / f"{file_id}.lock"))
            current = files.get_document_file(file_id)
            if current is not None:
                current_files.append(current)
        return current_files

    def publish_document_job(self, job_id: str, *, submission: PublicationSubmission) -> tuple[PublicationRecord, bool]:
        files = FileDocumentFileRepository(self.backend)
        with self.backend.publication_lifecycle_lock(), self._locked_payload(job_id) as (payload, _), ExitStack() as locks:
            current_files = self._lock_file_records(locks, sorted({file.id for file in submission.files}))
            updated, record, created = commit_publication(DocumentJobRecord.model_validate(payload), submission,
                prior=self.backend.list_publication_records(), current_files=current_files,
                all_files=files.list_document_files(), reviews=decode_file_history(payload), now=utc_now())
            if created:
                payload[PUBLICATION_ENVELOPE] = [
                    *[item.model_dump(mode="json") for item in decode_file_publications(payload)],
                    record.model_dump(mode="json"),
                ]
                self._write_job(payload, updated)
            return record, created

    def _insert_review(self, payload: dict, record: ReviewRecord) -> None:
        records = decode_file_history(payload)
        payload[REVIEW_ENVELOPE] = [r.model_dump(mode="json") for r in [*records, record]]


    def list_document_job_reviews(self, job_id: str, *, after_sequence: int = 0, limit: int = 100) -> list[ReviewRecord]:
        if after_sequence < 0 or not 1 <= limit <= 200:
            raise ValueError("复核历史游标或数量非法。")
        path = self.backend.document_jobs_dir / job_id / "job.json"
        if not path.exists():
            raise FileNotFoundError("文档任务不存在。")
        payload = self.backend.read_json(path, {})
        records = decode_file_history(payload)
        validate_history(DocumentJobRecord.model_validate(payload), records)
        return [r for r in records if r.sequence > after_sequence][:limit]


class FileDocumentJobEventRepository:
    """用 file backend 追加和读取 document job 事件 JSONL。"""

    def __init__(self, backend: FilePersistenceBackend) -> None:
        self.backend = backend

    def append_document_job_event(self, job_id: str, event: DocumentJobEventRecord) -> None:
        self.backend.append_json_line(
            self.backend.document_jobs_dir / job_id / "events.jsonl",
            event.model_dump_json(),
        )

    def list_document_job_events(self, job_id: str) -> list[DocumentJobEventRecord]:
        path = self.backend.document_jobs_dir / job_id / "events.jsonl"
        return [
            DocumentJobEventRecord.model_validate_json(line)
            for line in self.backend.read_json_lines(path)
        ]


class FileDocumentJobCallbackMessageStore:
    """用 file backend 读写 document_jobs callback message。"""

    def __init__(self, backend: FilePersistenceBackend) -> None:
        self.backend = backend

    def put_or_get_callback_message(
        self,
        message: DocumentJobCallbackMessage,
    ) -> tuple[DocumentJobCallbackMessage, bool]:
        with record_lock(self.backend.document_job_callback_messages_dir / "_dedupe.lock"):
            existing = self._get_by_dedupe_key(message.dedupe_key)
            if existing is not None:
                return existing, False
            self._write_message(message)
            return message, True

    def get_callback_message(self, message_id: str) -> DocumentJobCallbackMessage | None:
        path = self.backend.document_job_callback_messages_dir / f"{message_id}.json"
        if not path.exists():
            return None
        return DocumentJobCallbackMessage.model_validate(self.backend.read_json(path, {}))

    def list_callback_messages(
        self,
        job_id: str | None = None,
        *,
        statuses: set[str] | None = None,
        limit: int | None = None,
    ) -> list[DocumentJobCallbackMessage]:
        messages = [
            self._read_message(path)
            for path in sorted(self.backend.document_job_callback_messages_dir.glob("*.json"))
        ]
        filtered = [
            message
            for message in sorted(messages, key=lambda item: (item.created_at, item.id))
            if (job_id is None or message.job_id == job_id)
            and (statuses is None or message.status in statuses)
        ]
        if limit is not None:
            return filtered[:limit]
        return filtered

    def list_replayable_callback_messages(self, job_id: str | None = None) -> list[DocumentJobCallbackMessage]:
        return self.list_callback_messages(job_id, statuses={"pending", "running"})

    def mark_callback_message_running(
        self,
        message_id: str,
        *,
        attempts: int | None = None,
        lease_owner: str | None,
        lease_token: str | None = None,
        leased_at: Any,
        lease_expires_at: Any,
        updated_at: Any,
        now: Any | None = None,
    ) -> DocumentJobCallbackMessage | None:
        return self._transition_message(
            message_id,
            lambda current: claim_callback_message_state(
                current,
                lease_owner=lease_owner,
                lease_token=lease_token,
                leased_at=leased_at,
                lease_expires_at=lease_expires_at,
                updated_at=updated_at,
                now=now,
                explicit_attempts=attempts,
            ),
        )

    def release_callback_message_lease(
        self,
        message_id: str,
        *,
        updated_at: Any,
        expected_lease_owner: str | None = None,
        expected_lease_token: str | None = None,
        expected_attempts: int | None = None,
    ) -> DocumentJobCallbackMessage | None:
        return self._transition_message(
            message_id,
            lambda current: release_callback_message_lease_state(
                current,
                updated_at=updated_at,
                expected_lease_owner=expected_lease_owner,
                expected_lease_token=expected_lease_token,
                expected_attempts=expected_attempts,
            ),
        )

    def mark_callback_message_processed(
        self,
        message_id: str,
        *,
        updated_at: Any,
        expected_lease_owner: str | None = None,
        expected_lease_token: str | None = None,
        expected_attempts: int | None = None,
        allowed_statuses: set[str] | None = None,
    ) -> DocumentJobCallbackMessage | None:
        return self._finish_message(
            message_id,
            target_status="processed",
            updated_at=updated_at,
            expected_lease_owner=expected_lease_owner,
            expected_lease_token=expected_lease_token,
            expected_attempts=expected_attempts,
            allowed_statuses=allowed_statuses,
        )

    def mark_callback_message_failed(
        self,
        message_id: str,
        *,
        error_code: str,
        error_message: str,
        updated_at: Any,
        expected_lease_owner: str | None = None,
        expected_lease_token: str | None = None,
        expected_attempts: int | None = None,
        allowed_statuses: set[str] | None = None,
    ) -> DocumentJobCallbackMessage | None:
        return self._finish_message(
            message_id,
            target_status="failed",
            error_code=error_code,
            error_message=error_message,
            updated_at=updated_at,
            expected_lease_owner=expected_lease_owner,
            expected_lease_token=expected_lease_token,
            expected_attempts=expected_attempts,
            allowed_statuses=allowed_statuses,
        )

    def mark_callback_message_ignored(
        self,
        message_id: str,
        *,
        error_code: str,
        error_message: str,
        updated_at: Any,
        expected_lease_owner: str | None = None,
        expected_lease_token: str | None = None,
        expected_attempts: int | None = None,
        allowed_statuses: set[str] | None = None,
        require_expired_lease_if_running: bool = False,
        now: Any | None = None,
    ) -> DocumentJobCallbackMessage | None:
        return self._finish_message(
            message_id,
            target_status="ignored",
            error_code=error_code,
            error_message=error_message,
            updated_at=updated_at,
            expected_lease_owner=expected_lease_owner,
            expected_lease_token=expected_lease_token,
            expected_attempts=expected_attempts,
            allowed_statuses=allowed_statuses,
            require_expired_lease_if_running=require_expired_lease_if_running,
            now=now,
        )

    def count_callback_messages_by_status(self, job_id: str | None = None) -> dict[str, int]:
        counts = {"pending": 0, "running": 0, "processed": 0, "failed": 0, "ignored": 0}
        for message in self.list_callback_messages(job_id):
            counts[message.status] = counts.get(message.status, 0) + 1
        return counts

    def _get_by_dedupe_key(self, dedupe_key: str) -> DocumentJobCallbackMessage | None:
        for path in sorted(self.backend.document_job_callback_messages_dir.glob("*.json")):
            message = self._read_message(path)
            if message.dedupe_key == dedupe_key:
                return message
        return None

    def _finish_message(
        self,
        message_id: str,
        *,
        target_status: TerminalCallbackStatus,
        updated_at: Any,
        error_code: str | None = None,
        error_message: str | None = None,
        expected_lease_owner: str | None = None,
        expected_lease_token: str | None = None,
        expected_attempts: int | None = None,
        allowed_statuses: set[str] | None = None,
        require_expired_lease_if_running: bool = False,
        now: Any | None = None,
    ) -> DocumentJobCallbackMessage | None:
        return self._transition_message(
            message_id,
            lambda current: finish_callback_message_state(
                current,
                target_status=target_status,
                updated_at=updated_at,
                error_code=error_code,
                error_message=error_message,
                expected_lease_owner=expected_lease_owner,
                expected_lease_token=expected_lease_token,
                expected_attempts=expected_attempts,
                allowed_statuses=allowed_statuses,
                require_expired_lease_if_running=require_expired_lease_if_running,
                now=now,
            ),
        )

    def _transition_message(
        self,
        message_id: str,
        transition: Any,
    ) -> DocumentJobCallbackMessage | None:
        """在独立稳定旁路锁内原子读取、核验并替换 callback JSON 文件。"""

        lock_path = self.backend.document_job_callback_messages_dir / f"{message_id}.lock"
        with record_lock(lock_path):
            current = self.get_callback_message(message_id)
            if current is None:
                raise FileNotFoundError(f"document job callback message 不存在: {message_id}")
            updated = transition(current)
            if updated is None:
                return None
            self._write_message(updated)
            return updated

    def _write_message(self, message: DocumentJobCallbackMessage) -> None:
        self.backend.write_json(
            self.backend.document_job_callback_messages_dir / f"{message.id}.json",
            message.model_dump(mode="json"),
        )

    def _read_message(self, path) -> DocumentJobCallbackMessage:
        return DocumentJobCallbackMessage.model_validate(self.backend.read_json(path, {}))


class FileDocumentJobTranslationBatchRepository:
    """用 file backend 读写 provider translation batch 记录。"""

    def __init__(self, backend: FilePersistenceBackend) -> None:
        self.backend = backend

    def create_translation_batch(self, record: DocumentJobTranslationBatchRecord) -> DocumentJobTranslationBatchRecord:
        with record_lock(self.backend.document_jobs_dir / record.job_id / "job.lock"):
            job = self._read_job_unlocked(record.job_id)
            if job is None:
                raise FileNotFoundError(f"文档任务不存在: {record.job_id}")
            if job.retry_count != record.generation:
                raise TranslationBatchTreeInvalidError("批次写入与当前任务代次不一致。")
            existing = self._read_record_by_id(record.id)
            if existing is not None:
                if existing != record:
                    raise ValueError("翻译批次 ID 已存在，不能覆盖已有记录。")
                return existing
            self._write_record(record)
            return record

    def get_translation_batch(self, batch_id: str) -> DocumentJobTranslationBatchRecord | None:
        path = self.backend.document_job_translation_batches_dir / f"{batch_id}.json"
        if not path.exists():
            return None
        return DocumentJobTranslationBatchRecord.model_validate(self.backend.read_json(path, {}))

    def list_translation_batches(
        self,
        job_id: str,
        *,
        generation: int | None = None,
    ) -> list[DocumentJobTranslationBatchRecord]:
        records = [
            self._read_record(path)
            for path in sorted(self.backend.document_job_translation_batches_dir.glob("*.json"))
        ]
        filtered = [
            record
            for record in records
            if record.job_id == job_id and (generation is None or record.generation == generation)
        ]
        return sorted(filtered, key=lambda item: (item.created_at, item.id))

    def update_translation_batch(self, batch_id: str, **patch: Any) -> DocumentJobTranslationBatchRecord:
        existing = self.get_translation_batch(batch_id)
        if existing is None:
            raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
        with record_lock(self.backend.document_jobs_dir / existing.job_id / "job.lock"):
            current = self._read_record_by_id(batch_id)
            if current is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            updated = self._updated_record(current, patch)
            self._write_record(updated)
            return updated

    def ensure_translation_batch_roots(
        self,
        job_id: str,
        *,
        generation: int,
        expected_plans: Sequence[Any],
    ) -> list[DocumentJobTranslationBatchRecord]:
        validate_expected_root_plans_or_raise(
            job_id=job_id, generation=generation, expected_plans=expected_plans,
        )
        expected_records = [translation_plan_record(plan) for plan in expected_plans]
        with record_lock(self.backend.document_jobs_dir / job_id / "job.lock"):
            job = self._read_job_unlocked(job_id)
            if job is None:
                raise FileNotFoundError(f"文档任务不存在: {job_id}")
            actual = self._list_records_unlocked(job_id, generation=generation)
            if job.retry_count != generation or job.status in {"failed", "succeeded", "canceled"}:
                return self._list_records_unlocked(job_id, generation=job.retry_count)
            if not actual:
                if not expected_records:
                    return []
                for record in expected_records:
                    if record.job_id != job_id or record.generation != generation:
                        raise TranslationBatchTreeInvalidError("根计划与当前任务代次不一致。")
                    self._write_record(record)
                return expected_records
            validate_translation_batch_tree_or_raise(
                job_id=job_id,
                generation=generation,
                expected_plans=expected_plans,
                batches=actual,
            )
            return actual

    def get_translation_batch_snapshot(
        self,
        job_id: str,
        *,
        generation: int | None = None,
    ) -> tuple[DocumentJobRecord, list[DocumentJobTranslationBatchRecord]]:
        with record_lock(self.backend.document_jobs_dir / job_id / "job.lock"):
            job = self._read_job_unlocked(job_id)
            if job is None:
                raise FileNotFoundError(f"文档任务不存在: {job_id}")
            return job, self._list_records_unlocked(job_id, generation=generation)

    def enqueue_translation_batch(
        self,
        batch_id: str,
        *,
        expected_generation: int,
        expected_attempt_count: int,
        provider_call_budget: int,
        expected_plans: Sequence[Any],
        dispatched_task_id: str | None = None,
    ) -> DocumentJobTranslationBatchRecord | None:
        existing = self.get_translation_batch(batch_id)
        if existing is None:
            raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
        with record_lock(self.backend.document_jobs_dir / existing.job_id / "job.lock"):
            job = self._read_job_unlocked(existing.job_id)
            if job is None:
                raise FileNotFoundError(f"文档任务不存在: {existing.job_id}")
            batches = self._list_records_unlocked(existing.job_id, generation=expected_generation)
            if job.retry_count != expected_generation or job.status != "running" or job.stage != "translating":
                return None
            validate_translation_batch_tree_or_raise(
                job_id=existing.job_id, generation=expected_generation,
                expected_plans=expected_plans, batches=batches,
            )
            summary = reduce_translation_batch_generation(
                job=job, expected_plans=expected_plans, batches=batches,
                provider_call_budget=provider_call_budget, as_of=utc_now(),
            )
            if summary.outcome in {"failed", "completed", "canceled"}:
                return None
            current = self._read_record_by_id(batch_id)
            if current is None or current.status not in {"pending", "failed"}:
                return None
            if (
                current.attempt_count != expected_attempt_count
                or current.attempt_count >= current.max_attempts
                or (current.status == "failed" and not current.retryable)
                or sum(max(0, item.attempt_count) for item in batches) >= provider_call_budget
            ):
                return None
            now = utc_now()
            updated = self._updated_record(current, {
                "status": "queued", "lease_owner": None, "leased_at": None,
                "lease_expires_at": None, "dispatched_task_id": dispatched_task_id,
                "updated_at": now,
            })
            self._write_record(updated)
            return updated

    def claim_translation_batch(
        self,
        batch_id: str,
        *,
        expected_generation: int,
        expected_attempt_count: int,
        lease_owner: str,
        leased_at: datetime,
        lease_expires_at: datetime,
        provider_call_budget: int,
        expected_plans: Sequence[Any],
    ) -> DocumentJobTranslationBatchRecord | None:
        existing = self.get_translation_batch(batch_id)
        if existing is None:
            raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
        with record_lock(self.backend.document_jobs_dir / existing.job_id / "job.lock"):
            job = self._read_job_unlocked(existing.job_id)
            if job is None:
                raise FileNotFoundError(f"文档任务不存在: {existing.job_id}")
            batches = self._list_records_unlocked(existing.job_id, generation=expected_generation)
            if job.retry_count != expected_generation or job.status != "running" or job.stage != "translating":
                return None
            validate_translation_batch_tree_or_raise(
                job_id=existing.job_id,
                generation=expected_generation,
                expected_plans=expected_plans,
                batches=batches,
            )
            summary = reduce_translation_batch_generation(
                job=job, expected_plans=expected_plans, batches=batches,
                provider_call_budget=provider_call_budget, as_of=utc_now(),
            )
            if summary.outcome in {"failed", "completed", "canceled"}:
                return None
            current = self._read_record_by_id(batch_id)
            if current is None or current.generation != expected_generation:
                return None
            if current.status not in {"pending", "queued", "failed"}:
                return None
            if current.attempt_count != expected_attempt_count or current.attempt_count >= current.max_attempts:
                return None
            if current.status == "failed" and not current.retryable:
                return None
            used = sum(max(0, batch.attempt_count) for batch in batches)
            if used >= provider_call_budget:
                return None
            updated = self._updated_record(
                current,
                {
                    "status": "running",
                    "attempt_count": current.attempt_count + 1,
                    "lease_owner": lease_owner,
                    "leased_at": leased_at,
                    "lease_expires_at": lease_expires_at,
                    "error_code": None,
                    "error_message": None,
                    "retryable": False,
                },
            )
            self._write_record(updated)
            return updated

    def renew_translation_batch_lease(
        self,
        batch_id: str,
        *,
        expected_generation: int,
        expected_attempt_count: int,
        expected_lease_owner: str,
        lease_expires_at: datetime,
        now: datetime | None = None,
    ) -> DocumentJobTranslationBatchRecord | None:
        """校验任务与当前批次租约归属后延长 lease_expires_at；不递增 attempt_count。"""

        existing = self.get_translation_batch(batch_id)
        if existing is None:
            raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
        raw_now = now or utc_now()
        checked_now = raw_now if raw_now.tzinfo is not None else raw_now.replace(tzinfo=timezone.utc)
        normalized_expires = (
            lease_expires_at
            if lease_expires_at.tzinfo is not None
            else lease_expires_at.replace(tzinfo=timezone.utc)
        )
        with record_lock(self.backend.document_jobs_dir / existing.job_id / "job.lock"):
            job = self._read_job_unlocked(existing.job_id)
            current = self._read_record_by_id(batch_id)
            if (
                job is None
                or job.retry_count != expected_generation
                or job.status != "running"
                or job.stage != "translating"
                or job.is_deleting_or_deleted
                or job.archived_at is not None
                or (
                    job.timeout_at is not None
                    and (
                        job.timeout_at
                        if job.timeout_at.tzinfo is not None
                        else job.timeout_at.replace(tzinfo=timezone.utc)
                    )
                    <= checked_now
                )
            ):
                return None
            if (
                current is None
                or current.generation != expected_generation
                or current.status != "running"
                or current.attempt_count != expected_attempt_count
                or current.lease_owner != expected_lease_owner
            ):
                return None
            updated = self._updated_record(
                current,
                {
                    "lease_expires_at": normalized_expires,
                    "updated_at": checked_now,
                },
            )
            self._write_record(updated)
            return updated

    def release_translation_batch_lease(
        self,
        batch_id: str,
        *,
        expected_generation: int,
        expected_attempt_count: int,
        expected_lease_owner: str,
        now: datetime,
        expected_plans: Sequence[Any],
        **patch: Any,
    ) -> DocumentJobTranslationBatchRecord | None:
        existing = self.get_translation_batch(batch_id)
        if existing is None:
            raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
        with record_lock(self.backend.document_jobs_dir / existing.job_id / "job.lock"):
            job = self._read_job_unlocked(existing.job_id)
            current = self._read_record_by_id(batch_id)
            batches = self._list_records_unlocked(existing.job_id, generation=expected_generation)
            if (
                job is None
                or job.retry_count != expected_generation
                or job.status != "running"
                or job.stage != "translating"
            ):
                return None
            validate_translation_batch_tree_or_raise(
                job_id=existing.job_id,
                generation=expected_generation,
                expected_plans=expected_plans,
                batches=batches,
            )
            # 过期租约的自身回收是恢复动作，即使 reducer 将整代归约为失败也必须允许。
            reduce_translation_batch_generation(
                job=job, expected_plans=expected_plans, batches=batches,
                provider_call_budget=None, as_of=now,
            )
            if current is None or current.generation != expected_generation:
                return None
            expires = current.lease_expires_at
            now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
            if (
                current.status != "running"
                or current.attempt_count != expected_attempt_count
                or current.lease_owner != expected_lease_owner
                or expires is None
                or (expires if expires.tzinfo is not None else expires.replace(tzinfo=timezone.utc)) > now_utc
            ):
                return None
            updated = self._updated_record(
                current,
                {
                    "status": "failed",
                    "lease_owner": None,
                    "leased_at": None,
                    "lease_expires_at": None,
                    **patch,
                },
            )
            self._write_record(updated)
            return updated

    def split_translation_batch(
        self,
        batch_id: str,
        *,
        expected_generation: int,
        expected_attempt_count: int,
        expected_lease_owner: str,
        expected_plans: Sequence[Any],
        children: Sequence[DocumentJobTranslationBatchRecord],
    ) -> tuple[DocumentJobTranslationBatchRecord, tuple[DocumentJobTranslationBatchRecord, ...]] | None:
        existing = self.get_translation_batch(batch_id)
        if existing is None:
            raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
        with record_lock(self.backend.document_jobs_dir / existing.job_id / "job.lock"):
            job = self._read_job_unlocked(existing.job_id)
            batches = self._list_records_unlocked(existing.job_id, generation=expected_generation)
            if (
                job is None
                or job.retry_count != expected_generation
                or job.status != "running"
                or job.stage != "translating"
            ):
                return None
            validate_translation_batch_tree_or_raise(
                job_id=existing.job_id,
                generation=expected_generation,
                expected_plans=expected_plans,
                batches=batches,
            )
            summary = reduce_translation_batch_generation(
                job=job, expected_plans=expected_plans, batches=batches,
                provider_call_budget=None, as_of=utc_now(),
            )
            parent = self._read_record_by_id(batch_id)
            if parent is None or parent.generation != expected_generation:
                return None
            if parent.status != "split" and reducer_blocks_result_promotion(summary):
                return None
            if parent.status == "split":
                stored = tuple(self._read_record_by_id(child.id) for child in children)
                if all(record is not None for record in stored):
                    return parent, tuple(record for record in stored if record is not None)
                raise TranslationBatchTreeInvalidError("split 父节点缺少已登记子节点。")
            if (
                parent.status != "running"
                or parent.attempt_count != expected_attempt_count
                or parent.lease_owner != expected_lease_owner
                or len(children) != 2
                or any(not child.item_ids for child in children)
            ):
                return None
            expected_ids = {
                f"{parent.id}_s{parent.split_level + 1}_01",
                f"{parent.id}_s{parent.split_level + 1}_02",
            }
            if {child.id for child in children} != expected_ids:
                raise TranslationBatchTreeInvalidError("split 子节点 ID 不符合确定性身份。")
            stored_children: list[DocumentJobTranslationBatchRecord] = []
            for child in children:
                if (
                    child.job_id != parent.job_id
                    or child.generation != parent.generation
                    or child.job_retry_count != parent.job_retry_count
                    or child.root_batch_id != parent.root_batch_id
                    or child.parent_batch_id != parent.id
                    or child.split_level != parent.split_level + 1
                    or child.item_count != len(child.item_ids)
                ):
                    raise TranslationBatchTreeInvalidError("split 子节点绑定或 item 计数不一致。")
                stored = self._read_record_by_id(child.id)
                if stored is not None and stored != child:
                    raise TranslationBatchTreeInvalidError("split 子节点 ID 已绑定其他内容。")
                stored_children.append(stored or child)
            updated_parent = self._updated_record(
                parent,
                {
                    "status": "split",
                    "lease_owner": None,
                    "leased_at": None,
                    "lease_expires_at": None,
                    "retryable": False,
                },
            )
            self._write_record(updated_parent)
            for child, stored in zip(children, stored_children):
                if self._read_record_by_id(child.id) is None:
                    self._write_record(child)
            return updated_parent, tuple(stored_children)

    def update_translation_batch_if_current(
        self,
        batch_id: str,
        *,
        allowed_statuses: set[str],
        expected_generation: int,
        expected_attempt_count: int | None = None,
        expected_lease_owner: str | None = None,
        expected_dispatched_task_id: Any = UNSET_EXPECTED_FIELD,
        require_updated_before: datetime | None = None,
        expected_job_id: str | None = None,
        expected_job_status: set[str] | None = None,
        expected_job_stages: set[str] | None = None,
        expected_plans: Sequence[Any] | None = None,
        **patch: Any,
    ) -> DocumentJobTranslationBatchRecord | None:
        existing = self.get_translation_batch(batch_id)
        if existing is None:
            raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
        if expected_job_id is not None and existing.job_id != expected_job_id:
            return None
        with record_lock(self.backend.document_jobs_dir / existing.job_id / "job.lock"):
            current = self._read_record_by_id(batch_id)
            if current is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            job = self._read_job_unlocked(current.job_id)
            if job is not None:
                if job.retry_count != expected_generation:
                    return None
                if expected_job_status is not None and job.status not in expected_job_status:
                    return None
                if expected_job_stages is not None and job.stage not in expected_job_stages:
                    return None
            if (
                current.generation != expected_generation
                or current.status not in allowed_statuses
                or (expected_attempt_count is not None and current.attempt_count != expected_attempt_count)
                or (expected_lease_owner is not None and current.lease_owner != expected_lease_owner)
                or (
                    expected_dispatched_task_id is not UNSET_EXPECTED_FIELD
                    and current.dispatched_task_id != expected_dispatched_task_id
                )
                or (
                    require_updated_before is not None
                    and to_utc(current.updated_at) > to_utc(require_updated_before)
                )
            ):
                return None
            if expected_plans is not None:
                current_batches = self._list_records_unlocked(current.job_id, generation=expected_generation)
                validate_translation_batch_tree_or_raise(
                    job_id=current.job_id,
                    generation=expected_generation,
                    expected_plans=expected_plans,
                    batches=current_batches,
                )
                summary = reduce_translation_batch_generation(
                    job=job, expected_plans=expected_plans, batches=current_batches,
                    provider_call_budget=None, as_of=utc_now(),
                )
                if reducer_blocks_result_promotion(summary) and not (
                    current.status == "failed" and patch.get("status") == "failed"
                ):
                    return None
            updated = self._updated_record(current, patch)
            self._write_record(updated)
            return updated

    def _updated_record(
        self,
        existing: DocumentJobTranslationBatchRecord,
        patch: dict[str, Any],
    ) -> DocumentJobTranslationBatchRecord:
        return DocumentJobTranslationBatchRecord.model_validate(
            existing.model_copy(update=patch).model_dump(mode="python")
        )

    def _read_job_unlocked(self, job_id: str) -> DocumentJobRecord | None:
        path = self.backend.document_jobs_dir / job_id / "job.json"
        if not path.exists():
            return None
        return DocumentJobRecord.model_validate(self.backend.read_json(path, {}))

    def _read_record_by_id(self, batch_id: str) -> DocumentJobTranslationBatchRecord | None:
        path = self.backend.document_job_translation_batches_dir / f"{batch_id}.json"
        if not path.exists():
            return None
        return DocumentJobTranslationBatchRecord.model_validate(self.backend.read_json(path, {}))

    def _list_records_unlocked(
        self,
        job_id: str,
        *,
        generation: int | None = None,
    ) -> list[DocumentJobTranslationBatchRecord]:
        records = [
            self._read_record(path)
            for path in sorted(self.backend.document_job_translation_batches_dir.glob("*.json"))
        ]
        return sorted(
            [
                record for record in records
                if record.job_id == job_id and (generation is None or record.generation == generation)
            ],
            key=lambda item: (item.created_at, item.id),
        )

    def _write_record(self, record: DocumentJobTranslationBatchRecord) -> None:
        self.backend.write_json(
            self.backend.document_job_translation_batches_dir / f"{record.id}.json",
            record.model_dump(mode="json"),
        )

    def _read_record(self, path) -> DocumentJobTranslationBatchRecord:
        return DocumentJobTranslationBatchRecord.model_validate(self.backend.read_json(path, {}))
