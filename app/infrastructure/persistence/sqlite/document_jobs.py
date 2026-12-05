from __future__ import annotations

# app/infrastructure/persistence/sqlite/document_jobs.py: sqlite backend 的 document_jobs adapter。

import sqlite3
import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Literal

from app.domains.document_jobs.new_generation import (
    GENERATION_REQUESTS_ENVELOPE, NewGenerationAcceptance, NewGenerationSubmission, NewGenerationLedgerEntry,
    TableValueColumnReplay, new_generation_file_ids, read_table_value_column_replay,
    NewGenerationCommitUnknownError, accept_new_generation, decode_generation_requests,
    ensure_generation_ledger_not_patched, hydrate_job_from_payload, read_generation_request, replay_generation_request,
)
from app.domains.document_jobs.publication import PublicationRecord, PublicationSubmission, commit_publication
from app.domains.document_jobs.review import (
    ReviewEvidenceSnapshot, ReviewRecord, ReviewSubmission, submit_review,
)
from app.domains.document_jobs.list_query import (
    DocumentJobListQuery, DocumentJobListResult, DocumentJobListProjectionUnstable,
    document_job_list_storage_from_raw,
)
from app.infrastructure.persistence.document_job_list_query import (
    query_document_jobs_sql, is_document_job_table_evidence_snapshot_current_sql,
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
from app.domains.document_jobs.delivery_state import (
    backfill_document_job_state_payload, document_job_index_columns, document_job_state_columns,
)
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
from app.infrastructure.persistence.sqlite.backend import SqlitePersistenceBackend
from app.domains.document_jobs.result_state import lifecycle_job, matches_current, patched_job, prepare_result, retry_job
from app.domains.files.models import DocumentFileRecord
from app.domains.files.result_registration import normalize_document_file_object_key
from app.domains.resources.models import utc_now
from app.domains.document_jobs.preview_state import (
    PreviewArtifactObservation, PreviewClaim, PreviewClaimRequest, begin_preview_registration, claim_preview, finish_preview,
)


class SqliteDocumentJobRepository:
    """同一主记录的全部写入共享短锁；对象 I/O 在调用方锁外进行。"""

    def __init__(self, backend: SqlitePersistenceBackend) -> None:
        self.backend = backend
        self._event_failure_tracker: JobEventFailureTracker | None = None

    def bind_event_failure_tracker(self, tracker: JobEventFailureTracker | None) -> None:
        """绑定进程内事件写入失败跟踪器，供同事务 SAVEPOINT 降级上报。"""

        self._event_failure_tracker = tracker

    def _write_pending_events(
        self,
        connection: Any,
        updated: DocumentJobRecord,
        pending_events: PendingJobEvents,
    ) -> None:
        events = resolve_pending_job_events(pending_events, updated)
        if not events:
            return
        current_event = events[0]
        try:
            connection.execute("SAVEPOINT sp_job_events")
            for event in events:
                current_event = event
                connection.execute(
                    """
                    INSERT INTO job_events (job_id, payload, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (updated.id, self.backend.dump_payload(event), event.created_at.isoformat()),
                )
            connection.execute("RELEASE SAVEPOINT sp_job_events")
        except Exception as exc:
            try:
                connection.execute("ROLLBACK TO SAVEPOINT sp_job_events")
                connection.execute("RELEASE SAVEPOINT sp_job_events")
            except Exception:
                # 事务或连接本身已失效时抛出原错，由外层 connect() 整笔回滚。
                raise exc from None
            record_job_event_write_failure(
                self._event_failure_tracker,
                exc,
                job_id=updated.id,
                stage=current_event.stage,
                event_type=current_event.event_type,
                trace_id=current_event.trace_id,
            )

    def create_document_job(self, record: DocumentJobRecord) -> DocumentJobRecord:
        payload = self.backend.dump_payload(record)
        projection = document_job_list_storage_from_raw(payload)
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO document_jobs (job_id, payload, created_at, updated_at, "
                "status, archived, mineru_data_id, mineru_batch_id, source_file_id, cancellation_settlement_state, "
                "quality_status, review_status, delivery_status, quality_summary_json, list_query_json, "
                "list_descriptor_key, list_receipt_key, list_table_snapshot_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (record.id, payload, record.created_at.isoformat(), record.updated_at.isoformat(),
                 *document_job_index_columns(record), *document_job_state_columns(record), *projection),
            )
        return record

    def _write_job(self, connection: Any, record: DocumentJobRecord, *,
        generation_entry: NewGenerationLedgerEntry | None = None,
        raw_payload: dict[str, Any] | None = None,
    ) -> None:
        if raw_payload is None:
            row = connection.execute("SELECT payload FROM document_jobs WHERE job_id = ?", (record.id,)).fetchone()
            base_payload = json.loads(row["payload"])
        else:
            base_payload = raw_payload
        # 整字典合并完整保留 _generation_requests_v1 等私有顶层键，不做白名单裁剪且不原地修改 raw_payload。
        payload = {**base_payload, **record.model_dump(mode="json")}
        if generation_entry is not None:
            payload[GENERATION_REQUESTS_ENVELOPE] = {
                **payload.get(GENERATION_REQUESTS_ENVELOPE, {}),
                generation_entry.acceptance.request_id: generation_entry.model_dump(mode="json"),
            }
        decode_generation_requests(payload)
        serialized = json.dumps(payload, ensure_ascii=False)
        projection = document_job_list_storage_from_raw(serialized)
        connection.execute(
            "UPDATE document_jobs SET payload = ?, created_at = ?, updated_at = ?, "
            "status = ?, archived = ?, mineru_data_id = ?, mineru_batch_id = ?, "
            "source_file_id = ?, cancellation_settlement_state = ?, "
            "quality_status = ?, review_status = ?, delivery_status = ?, quality_summary_json = ?, list_query_json = ?, "
            "list_descriptor_key = ?, list_receipt_key = ?, list_table_snapshot_key = ? WHERE job_id = ?",
            (serialized, record.created_at.isoformat(), record.updated_at.isoformat(),
             *document_job_index_columns(record), *document_job_state_columns(record), *projection, record.id),
        )

    @contextmanager
    def _locked_payload(self, job_id: str) -> Iterator[tuple[Any, Any]]:
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT payload FROM document_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise FileNotFoundError(f"文档任务不存在: {job_id}")
            yield connection, json.loads(row["payload"])

    @contextmanager
    def _locked_job(self, job_id: str) -> Iterator[tuple[Any, DocumentJobRecord]]:
        with self._locked_payload(job_id) as (connection, payload):
            yield connection, hydrate_job_from_payload(payload)

    @contextmanager
    def _locked_job_with_payload(self, job_id: str) -> Iterator[tuple[Any, DocumentJobRecord, dict[str, Any]]]:
        with self._locked_payload(job_id) as (connection, payload):
            yield connection, hydrate_job_from_payload(payload), payload

    def get_document_job(self, job_id: str) -> DocumentJobRecord | None:
        with self.backend.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        return hydrate_job_from_payload(row["payload"])

    def find_document_job_by_mineru_reference(
        self,
        *,
        data_id: str | None = None,
        batch_id: str | None = None,
    ) -> DocumentJobRecord | None:
        """按索引列查找 MinerU 回调目标任务，避免验签前全表扫描。"""

        normalized_data_id = (data_id or "").strip()
        normalized_batch_id = (batch_id or "").strip()
        if not normalized_data_id and not normalized_batch_id:
            return None
        with self.backend.connect() as connection:
            if normalized_data_id:
                candidates = []
                by_data_id = connection.execute(
                    "SELECT payload, created_at, job_id FROM document_jobs "
                    "WHERE mineru_data_id = ? ORDER BY created_at, job_id LIMIT 1",
                    (normalized_data_id,),
                ).fetchone()
                if by_data_id is not None:
                    candidates.append(by_data_id)
                by_job_id = connection.execute(
                    "SELECT payload, created_at, job_id FROM document_jobs WHERE job_id = ?",
                    (normalized_data_id,),
                ).fetchone()
                if by_job_id is not None:
                    candidates.append(by_job_id)
                if candidates:
                    best = min(candidates, key=lambda row: (row["created_at"], row["job_id"]))
                    return hydrate_job_from_payload(best["payload"])
            if normalized_batch_id:
                by_batch_id = connection.execute(
                    "SELECT payload FROM document_jobs "
                    "WHERE mineru_batch_id = ? ORDER BY created_at, job_id LIMIT 1",
                    (normalized_batch_id,),
                ).fetchone()
                if by_batch_id is not None:
                    return hydrate_job_from_payload(by_batch_id["payload"])
        return None

    def count_unarchived_document_jobs_by_status(self) -> dict[str, int]:
        """利用 (archived, status) 索引聚合未归档任务状态数。"""

        with self.backend.connect() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS count FROM document_jobs "
                "WHERE archived = 0 GROUP BY status ORDER BY status"
            ).fetchall()
        return {str(row["status"]): int(row["count"]) for row in rows if row["status"]}

    def list_active_or_unsettled_document_jobs(self) -> list[DocumentJobRecord]:
        """在一致只读事务内拆为两条索引查询，返回未归档活跃任务与待结算 canceled 任务，按 UTC 时间升序。"""

        with self.backend.connect() as connection:
            connection.execute("BEGIN")
            active_rows = connection.execute(
                "SELECT job_id, created_at, payload FROM document_jobs "
                "WHERE archived = 0 AND status IN ('pending', 'queued', 'running')"
            ).fetchall()
            unsettled_rows = connection.execute(
                "SELECT job_id, created_at, payload FROM document_jobs "
                "WHERE status = 'canceled' AND cancellation_settlement_state = 'pending_settlement'"
            ).fetchall()
        rows_by_id: dict[str, Any] = {}
        for row in (*active_rows, *unsettled_rows):
            rows_by_id[str(row["job_id"])] = row["payload"]
        jobs = [hydrate_job_from_payload(raw) for raw in rows_by_id.values()]
        filtered = [
            job
            for job in jobs
            if (job.archived_at is None and job.status in {"pending", "queued", "running"})
            or (
                job.status == "canceled"
                and job.cancellation_settlement is not None
                and job.cancellation_settlement.state == "pending_settlement"
            )
        ]
        return sorted(filtered, key=lambda job: (to_utc(job.created_at), job.id))

    def find_shared_document_file_ids(
        self,
        files: Sequence[DocumentFileRecord],
        *,
        exclude_job_id: str,
    ) -> set[str]:
        """两步法窄查仍被其他未删除任务引用的文件集合：先主键查 file.job_id，再按 source_file_id 索引批查。"""

        if not files:
            return set()
        shared: set[str] = set()
        files_by_other_job: dict[str, list[str]] = {}
        for file in files:
            if file.job_id and file.job_id != exclude_job_id:
                files_by_other_job.setdefault(file.job_id, []).append(file.id)
        with self.backend.connect() as connection:
            for other_job_id, file_ids in files_by_other_job.items():
                row = connection.execute(
                    "SELECT payload FROM document_jobs WHERE job_id = ?",
                    (other_job_id,),
                ).fetchone()
                if row is not None and hydrate_job_from_payload(row["payload"]).effective_deletion_state != "deleted":
                    shared.update(file_ids)
            candidate_ids = tuple(dict.fromkeys(file.id for file in files if file.id not in shared))
            for offset in range(0, len(candidate_ids), 100):
                chunk = candidate_ids[offset : offset + 100]
                chunk_set = set(chunk)
                placeholders = ", ".join(["?"] * len(chunk))
                rows = connection.execute(
                    f"SELECT payload FROM document_jobs "
                    f"WHERE source_file_id IN ({placeholders}) AND job_id != ?",
                    (*chunk, exclude_job_id),
                ).fetchall()
                for row in rows:
                    other_job = hydrate_job_from_payload(row["payload"])
                    if other_job.id == exclude_job_id or other_job.effective_deletion_state == "deleted":
                        continue
                    if other_job.source_file_id in chunk_set:
                        shared.add(other_job.source_file_id)
        return shared

    def list_document_jobs(self) -> list[DocumentJobRecord]:
        with self.backend.connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM document_jobs ORDER BY created_at, job_id"
            ).fetchall()
        return [hydrate_job_from_payload(row["payload"]) for row in rows]

    def query_document_jobs(self, query: DocumentJobListQuery) -> DocumentJobListResult:
        with self.backend.connect() as connection:
            connection.execute("BEGIN")
            return query_document_jobs_sql(connection, query, mysql=False)

    def is_document_job_table_evidence_snapshot_current(self, expected: DocumentJobRecord) -> bool:
        # 每次重核独立读取当前提交状态，不能复用列表的历史快照。
        with self.backend.connect() as connection:
            return is_document_job_table_evidence_snapshot_current_sql(connection, expected, mysql=False)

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
        with self._locked_job_with_payload(job_id) as (connection, existing, raw_payload):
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
            self._write_job(connection, updated, raw_payload=raw_payload)
            self._write_pending_events(connection, updated, pending_events)
            return updated

    def _write_stage_lease_payload(
        self,
        connection: Any,
        job_id: str,
        raw_payload: dict[str, Any],
        updated: DocumentJobRecord,
    ) -> None:
        serialized = json.dumps(merge_stage_lease_payload(raw_payload, updated), ensure_ascii=False)
        connection.execute(
            "UPDATE document_jobs SET payload = ? WHERE job_id = ?",
            (serialized, job_id),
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
        with self._locked_payload(job_id) as (connection, raw_payload):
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
                self._write_stage_lease_payload(connection, job_id, raw_payload, result.job)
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
        with self._locked_payload(job_id) as (connection, raw_payload):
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
                self._write_stage_lease_payload(connection, job_id, raw_payload, updated)
            return updated

    def release_document_job_stage_lease(
        self,
        job_id: str,
        *,
        lease_owner: str,
        lease_token: str,
    ) -> DocumentJobRecord | None:
        with self._locked_payload(job_id) as (connection, raw_payload):
            existing = hydrate_job_from_payload(raw_payload)
            updated = release_stage_lease(
                existing,
                lease_owner=lease_owner,
                lease_token=lease_token,
            )
            if updated is not None:
                self._write_stage_lease_payload(connection, job_id, raw_payload, updated)
            return updated

    def prepare_document_job_result(
        self, job_id: str, *, expected_retry_count: int, expected_document_ir_file_id: str,
        candidate: DocumentFileRecord,
        expected_stage_lease_token: str | None = None,
    ) -> DocumentJobRecord | None:
        with self._locked_job_with_payload(job_id) as (connection, existing, raw_payload):
            updated = prepare_result(existing, expected_retry_count=expected_retry_count,
                                     expected_document_ir_file_id=expected_document_ir_file_id,
                                     candidate=candidate,
                                     expected_stage_lease_token=expected_stage_lease_token)
            if updated is not None:
                self._write_job(connection, updated, raw_payload=raw_payload)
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
                self._write_job(connection, updated, raw_payload=payload)
            return updated

    def claim_document_job_preview(self, job_id: str, *, request: PreviewClaimRequest,
        observation: PreviewArtifactObservation | None = None,
    ) -> PreviewClaim:
        with self._locked_job_with_payload(job_id) as (connection, existing, raw_payload):
            claim = claim_preview(existing, request, observation=observation, now=utc_now())
            if claim.job != existing:
                self._write_job(connection, claim.job, raw_payload=raw_payload)
            return claim

    def finish_document_job_preview(
        self, job_id: str, *, request: PreviewClaimRequest, revision: int, lease_token: str,
        status: str, manifest_file_id: str, error_code: str | None, retryable: bool, evidence: dict,
        page_quality_contribution: dict | None = None,
    ) -> DocumentJobRecord | None:
        with self._locked_job_with_payload(job_id) as (connection, existing, raw_payload):
            updated = finish_preview(existing, request, revision=revision, lease_token=lease_token,
                status=status, manifest_file_id=manifest_file_id, error_code=error_code,
                retryable=retryable, evidence=evidence, page_quality_contribution=page_quality_contribution, now=utc_now())
            if updated is not None:
                self._write_job(connection, updated, raw_payload=raw_payload)
            return updated

    def begin_document_job_preview_registration(
        self, job_id: str, *, request: PreviewClaimRequest, revision: int, lease_token: str, attempt: int,
    ) -> DocumentJobRecord | None:
        with self._locked_job_with_payload(job_id) as (connection, existing, raw_payload):
            updated = begin_preview_registration(existing, request, revision=revision, lease_token=lease_token,
                                                 attempt=attempt, now=utc_now())
            if updated is not None:
                self._write_job(connection, updated, raw_payload=raw_payload)
            return updated

    def update_document_job_review_if_current(
        self, job_id: str, *, submission: ReviewSubmission, evidence_snapshot: ReviewEvidenceSnapshot | None = None,
    ) -> DocumentJobRecord | None:
        with self._locked_job_with_payload(job_id) as (connection, existing, raw_payload):
            prior = self._review_by_id(connection, job_id, submission.record_id)
            updated, record = submit_review(existing, submission, prior)
            if record is not None:
                if evidence_snapshot is not None:
                    current = self._read_file_records(connection, evidence_snapshot.file_ids)
                    evidence_snapshot.require_current(existing, current, now=utc_now())
                self._insert_review(connection, record)
                self._write_job(connection, updated, raw_payload=raw_payload)
            return updated

    def backfill_document_job_state_if_missing(self, job_id: str) -> bool:
        with self._locked_payload(job_id) as (connection, payload):
            updated = backfill_document_job_state_payload(payload)
            serialized = json.dumps(updated, ensure_ascii=False)
            try:
                projection = document_job_list_storage_from_raw(serialized)
            except DocumentJobListProjectionUnstable:
                # 状态回填保留原始缺键；不能把模型生成的 now 冻结成查询事实。
                projection = (None, None, None, None)
            validated = DocumentJobRecord.model_validate(updated)
            connection.execute(
                "UPDATE document_jobs SET payload = ?, status = ?, archived = ?, "
                "mineru_data_id = ?, mineru_batch_id = ?, source_file_id = ?, cancellation_settlement_state = ?, "
                "quality_status = ?, review_status = ?, "
                "delivery_status = ?, quality_summary_json = ?, list_query_json = ?, "
                "list_descriptor_key = ?, list_receipt_key = ?, list_table_snapshot_key = ? WHERE job_id = ?",
                (serialized, *document_job_index_columns(validated),
                 *document_job_state_columns(validated), *projection, job_id),
            )
            return updated != payload

    def update_document_job(
        self,
        job_id: str,
        *,
        pending_events: PendingJobEvents = (),
        **patch: Any,
    ) -> DocumentJobRecord:
        ensure_generation_ledger_not_patched(patch)
        with self._locked_job_with_payload(job_id) as (connection, existing, raw_payload):
            updated = patched_job(existing, patch)
            self._write_job(connection, updated, raw_payload=raw_payload)
            self._write_pending_events(connection, updated, pending_events)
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
        with self._locked_job_with_payload(job_id) as (connection, existing, raw_payload):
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
                self._write_job(connection, updated, raw_payload=raw_payload)
        return updated

    def get_document_job_generation_request(
        self, job_id: str, *, request_id: str, actor_id: str,
    ) -> tuple[NewGenerationAcceptance, DocumentJobRecord] | None:
        # 与接受/普通 writer 共用主库同 job 串行边界；退出读事务成功后才返回不存在。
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
        commit_ready = False
        try:
            with self._locked_payload(job_id) as (connection, payload):
                job = hydrate_job_from_payload(payload)
                prior = replay_generation_request(payload, submission)
                if prior is not None:
                    result = prior.acceptance, job, True
                else:
                    current_files = {}
                    for file_id in new_generation_file_ids(job, submission):
                        row = connection.execute("SELECT payload FROM document_files WHERE file_id = ?", (file_id,)).fetchone()
                        if row is not None:
                            current_files[file_id] = DocumentFileRecord.model_validate_json(row["payload"])
                    updated, entry = accept_new_generation(
                        job,
                        submission,
                        current_files=current_files,
                        max_manual_generations=max_manual_generations,
                        max_total_generations=max_total_generations,
                        generation_payload=payload,
                        now=utc_now(),
                    )
                    self._write_job(connection, updated, generation_entry=entry, raw_payload=payload)
                    audit = entry.audit
                    connection.execute("INSERT INTO audit_events (audit_id, payload, created_at) VALUES (?, ?, ?)",
                        (audit.audit_id, self.backend.dump_payload(audit), audit.created_at.isoformat()))
                    result = entry.acceptance, updated, False
                    # backend 在 context 退出时 COMMIT；rollback 成功也不能证明 ACK 丢失未接受。
                    commit_ready = True
        except Exception as exc:
            if commit_ready:
                raise NewGenerationCommitUnknownError() from exc
            raise
        return result

    def list_document_job_publications(self, job_id: str) -> list[PublicationRecord]:
        with self.backend.connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM document_job_publications WHERE job_id = ? ORDER BY published_at, publication_id",
                (job_id,),
            ).fetchall()
        return [PublicationRecord.model_validate_json(row["payload"]) for row in rows]

    def is_document_file_protected(self, file_id: str) -> bool:
        with self.backend.connect() as connection:
            row = connection.execute(
                "SELECT 1 AS protected FROM document_job_publication_protected_files "
                "WHERE file_id = ? LIMIT 1",
                (file_id,),
            ).fetchone()
        return row is not None

    def _read_file_records(self, connection: sqlite3.Connection, file_ids: Sequence[str]) -> list[DocumentFileRecord]:
        records = []
        for file_id in file_ids:
            row = connection.execute("SELECT payload FROM document_files WHERE file_id = ?", (file_id,)).fetchone()
            if row is not None:
                records.append(DocumentFileRecord.model_validate_json(row["payload"]))
        return records

    def publish_document_job(self, job_id: str, *, submission: PublicationSubmission) -> tuple[PublicationRecord, bool]:
        with self._locked_job_with_payload(job_id) as (connection, job, raw_payload):
            current_files = self._read_file_records(connection, sorted({file.id for file in submission.files}))
            # 拆为两条稳定走唯一索引的等值查询按 publication_id 去重，消除锁内全表扫描。
            prior_by_id: dict[str, str] = {}
            for row in connection.execute(
                "SELECT publication_id, payload FROM document_job_publications WHERE job_id = ?",
                (job_id,),
            ).fetchall():
                prior_by_id[str(row["publication_id"])] = row["payload"]
            for row in connection.execute(
                "SELECT publication_id, payload FROM document_job_publications WHERE result_file_id = ?",
                (submission.record.result_file_id,),
            ).fetchall():
                prior_by_id[str(row["publication_id"])] = row["payload"]
            prior = [PublicationRecord.model_validate_json(payload) for payload in prior_by_id.values()]
            normalized_keys = tuple(
                dict.fromkeys(
                    normalize_document_file_object_key(file.object_key)
                    for file in submission.files
                    if file.object_key
                )
            )
            if normalized_keys:
                placeholders = ", ".join(["?"] * len(normalized_keys))
                all_file_rows = connection.execute(
                    f"SELECT payload FROM document_files "
                    f"WHERE normalized_object_key IN ({placeholders}) OR normalized_object_key IS NULL "
                    "ORDER BY file_id",
                    normalized_keys,
                ).fetchall()
            else:
                all_file_rows = connection.execute(
                    "SELECT payload FROM document_files WHERE normalized_object_key IS NULL ORDER BY file_id"
                ).fetchall()
            all_files = [DocumentFileRecord.model_validate_json(row["payload"]) for row in all_file_rows]
            reviews = [ReviewRecord.model_validate_json(row["payload"]) for row in connection.execute(
                "SELECT payload FROM document_job_review_records WHERE job_id = ? ORDER BY sequence", (job_id,)).fetchall()]
            updated, record, created = commit_publication(job, submission, prior=prior,
                current_files=current_files, all_files=all_files, reviews=reviews, now=utc_now())
            if created:
                self._insert_publication(connection, record)
                self._write_job(connection, updated, raw_payload=raw_payload)
                audit = record.audit
                connection.execute("INSERT INTO audit_events (audit_id, payload, created_at) VALUES (?, ?, ?)",
                    (audit.audit_id, self.backend.dump_payload(audit), audit.created_at.isoformat()))
            return record, created

    def _insert_publication(self, connection: Any, record: PublicationRecord) -> None:
        if not isinstance(record.id, str) or not (0 < len(record.id) <= 128):
            raise ValueError("publication_id 长度非法，无法写入发布保护映射表。")
        protected_pairs: list[tuple[str, str]] = []
        for file_id in dict.fromkeys(record.protected_file_ids):
            if not isinstance(file_id, str) or not (0 < len(file_id) <= 128):
                raise ValueError("protected_file_ids 包含长度非法的 file_id，无法写入发布保护映射表。")
            protected_pairs.append((file_id, record.id))
        connection.execute(
            "INSERT INTO document_job_publications (publication_id, job_id, tenant_id, company_id, generation, "
            "source_file_id, result_file_id, result_sha256, request_id, published_at, protected_file_ids, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (record.id, record.job_id, record.tenant_id, record.company_id, record.generation,
             record.source_file_id, record.result_file_id, record.result_sha256, record.request_id,
             record.published_at.isoformat(), json.dumps(record.protected_file_ids), self.backend.dump_payload(record)),
        )
        if protected_pairs:
            # 使用 ON CONFLICT DO NOTHING 而非 INSERT OR IGNORE，确保 NOT NULL 等非冲突违约立即报错。
            connection.executemany(
                "INSERT INTO document_job_publication_protected_files (file_id, publication_id) "
                "VALUES (?, ?) ON CONFLICT(file_id, publication_id) DO NOTHING",
                protected_pairs,
            )

    def _insert_review(self, connection: Any, record: ReviewRecord) -> None:
        params = (record.id, record.job_id, record.tenant_id, record.company_id, record.sequence,
                  record.binding.result_file_id, record.binding.result_sha256, record.origin, record.import_version,
                  self.backend.dump_payload(record))
        connection.execute('INSERT INTO document_job_review_records (record_id, job_id, tenant_id, company_id, sequence, result_file_id, result_sha256, origin, import_version, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', params)


    def list_document_job_reviews(self, job_id: str, *, after_sequence: int = 0, limit: int = 100) -> list[ReviewRecord]:
        if after_sequence < 0 or not 1 <= limit <= 200:
            raise ValueError("复核历史游标或数量非法。")
        with self.backend.connect() as connection:
            rows = connection.execute('SELECT payload FROM document_job_review_records WHERE job_id = ? AND sequence > ? ORDER BY sequence LIMIT ?', (job_id, after_sequence, limit)).fetchall()
        return [ReviewRecord.model_validate_json(row["payload"]) for row in rows]


    def _review_by_id(self, connection: Any, job_id: str, record_id: str) -> ReviewRecord | None:
        row = connection.execute('SELECT payload FROM document_job_review_records WHERE job_id = ? AND record_id = ?', (job_id, record_id)).fetchone()
        return ReviewRecord.model_validate_json(row["payload"]) if row is not None else None


class SqliteDocumentJobEventRepository:
    """用 sqlite backend 追加和读取 document job 事件。

    当前 sqlite 存储沿用既有 `job_events` 表，保持历史 payload shape 不变。
    """

    def __init__(self, backend: SqlitePersistenceBackend) -> None:
        self.backend = backend

    def append_document_job_event(self, job_id: str, event: DocumentJobEventRecord) -> None:
        with self.backend.connect() as connection:
            connection.execute(
                """
                INSERT INTO job_events (job_id, payload, created_at)
                VALUES (?, ?, ?)
                """,
                (job_id, self.backend.dump_payload(event), event.created_at.isoformat()),
            )

    def list_document_job_events(self, job_id: str) -> list[DocumentJobEventRecord]:
        with self.backend.connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM job_events WHERE job_id = ? ORDER BY id",
                (job_id,),
            ).fetchall()
        return [DocumentJobEventRecord.model_validate_json(row["payload"]) for row in rows]


class SqliteDocumentJobCallbackMessageStore:
    """用 sqlite backend 读写 document_jobs callback message。"""

    def __init__(self, backend: SqlitePersistenceBackend) -> None:
        self.backend = backend

    def put_or_get_callback_message(
        self,
        message: DocumentJobCallbackMessage,
    ) -> tuple[DocumentJobCallbackMessage, bool]:
        with self.backend.connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO document_job_callback_messages
                    (message_id, job_id, status, dedupe_key, payload, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message.id,
                    message.job_id,
                    message.status,
                    message.dedupe_key,
                    self.backend.dump_payload(message),
                    message.created_at.isoformat(),
                    message.updated_at.isoformat(),
                ),
            )
            row = connection.execute(
                "SELECT payload FROM document_job_callback_messages WHERE dedupe_key = ?",
                (message.dedupe_key,),
            ).fetchone()
        if row is None:
            raise FileNotFoundError(f"document job callback message 不存在: {message.id}")
        stored = DocumentJobCallbackMessage.model_validate_json(row["payload"])
        return stored, stored.id == message.id

    def get_callback_message(self, message_id: str) -> DocumentJobCallbackMessage | None:
        with self.backend.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM document_job_callback_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        if row is None:
            return None
        return DocumentJobCallbackMessage.model_validate_json(row["payload"])

    def list_callback_messages(
        self,
        job_id: str | None = None,
        *,
        statuses: set[str] | None = None,
        limit: int | None = None,
    ) -> list[DocumentJobCallbackMessage]:
        query = "SELECT payload FROM document_job_callback_messages WHERE 1 = 1"
        params: list[str | int] = []
        if job_id is not None:
            query += " AND job_id = ?"
            params.append(job_id)
        if statuses is not None:
            ordered_statuses = sorted(statuses)
            placeholders = ", ".join("?" for _ in ordered_statuses)
            query += f" AND status IN ({placeholders})"
            params.extend(ordered_statuses)
        query += " ORDER BY created_at, message_id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        with self.backend.connect() as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        return [DocumentJobCallbackMessage.model_validate_json(row["payload"]) for row in rows]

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
        query = "SELECT status, COUNT(*) AS count FROM document_job_callback_messages"
        params: tuple[str, ...] = ()
        if job_id is not None:
            query += " WHERE job_id = ?"
            params = (job_id,)
        query += " GROUP BY status"
        with self.backend.connect() as connection:
            rows = connection.execute(query, params).fetchall()
        for row in rows:
            counts[row["status"]] = row["count"]
        return counts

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
        """在 SQLite BEGIN IMMEDIATE 写事务内原子读取、核验并条件更新 callback 消息。"""

        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload FROM document_job_callback_messages WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row is None:
                raise FileNotFoundError(f"document job callback message 不存在: {message_id}")
            current = DocumentJobCallbackMessage.model_validate_json(row["payload"])
            updated = transition(current)
            if updated is None:
                return None
            cursor = connection.execute(
                """
                UPDATE document_job_callback_messages
                SET job_id = ?, status = ?, dedupe_key = ?, payload = ?, created_at = ?, updated_at = ?
                WHERE message_id = ? AND status = ?
                """,
                (
                    updated.job_id,
                    updated.status,
                    updated.dedupe_key,
                    self.backend.dump_payload(updated),
                    updated.created_at.isoformat(),
                    updated.updated_at.isoformat(),
                    message_id,
                    current.status,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"document job callback message 原子更新失败: {message_id}")
        return updated


class SqliteDocumentJobTranslationBatchRepository:
    """用 sqlite backend 读写 provider translation batch 记录。"""

    def __init__(self, backend: SqlitePersistenceBackend) -> None:
        self.backend = backend

    def create_translation_batch(self, record: DocumentJobTranslationBatchRecord) -> DocumentJobTranslationBatchRecord:
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job_row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?", (record.job_id,)
            ).fetchone()
            if job_row is None:
                raise FileNotFoundError(f"文档任务不存在: {record.job_id}")
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            if job.retry_count != record.generation:
                raise TranslationBatchTreeInvalidError("批次写入与当前任务代次不一致。")
            row = connection.execute(
                "SELECT payload FROM document_job_translation_batches WHERE batch_id = ?",
                (record.id,),
            ).fetchone()
            if row is not None:
                existing = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
                if existing != record:
                    raise ValueError("翻译批次 ID 已存在，不能覆盖已有记录。")
                return existing
            self._insert_record(connection, record)
        return record

    def get_translation_batch(self, batch_id: str) -> DocumentJobTranslationBatchRecord | None:
        with self.backend.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM document_job_translation_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
        if row is None:
            return None
        return DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])

    def list_translation_batches(
        self,
        job_id: str,
        *,
        generation: int | None = None,
    ) -> list[DocumentJobTranslationBatchRecord]:
        query = "SELECT payload FROM document_job_translation_batches WHERE job_id = ?"
        params: list[str | int] = [job_id]
        if generation is not None:
            query += " AND generation = ?"
            params.append(generation)
        query += " ORDER BY created_at, batch_id"
        with self.backend.connect() as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        return [DocumentJobTranslationBatchRecord.model_validate_json(row["payload"]) for row in rows]

    def update_translation_batch(self, batch_id: str, **patch: Any) -> DocumentJobTranslationBatchRecord:
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload FROM document_job_translation_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            existing = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
            updated = DocumentJobTranslationBatchRecord.model_validate(
                existing.model_copy(update=patch).model_dump(mode="python")
            )
            self._upsert_record(connection, updated)
        return updated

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
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload FROM document_job_translation_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            existing = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
            if expected_job_id is not None and existing.job_id != expected_job_id:
                return None
            job_row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?", (existing.job_id,)
            ).fetchone()
            if job_row is None:
                raise FileNotFoundError(f"文档任务不存在: {existing.job_id}")
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            if job.retry_count != expected_generation:
                return None
            if expected_job_status is not None and job.status not in expected_job_status:
                return None
            if expected_job_stages is not None and job.stage not in expected_job_stages:
                return None
            if (
                existing.generation != expected_generation
                or existing.status not in allowed_statuses
                or (expected_attempt_count is not None and existing.attempt_count != expected_attempt_count)
                or (expected_lease_owner is not None and existing.lease_owner != expected_lease_owner)
                or (
                    expected_dispatched_task_id is not UNSET_EXPECTED_FIELD
                    and existing.dispatched_task_id != expected_dispatched_task_id
                )
                or (
                    require_updated_before is not None
                    and to_utc(existing.updated_at) > to_utc(require_updated_before)
                )
            ):
                return None
            if expected_plans is not None:
                current_batches = self._list_locked(connection, existing.job_id, expected_generation)
                validate_translation_batch_tree_or_raise(
                    job_id=existing.job_id,
                    generation=expected_generation,
                    expected_plans=expected_plans,
                    batches=current_batches,
                )
                summary = reduce_translation_batch_generation(
                    job=job, expected_plans=expected_plans, batches=current_batches,
                    provider_call_budget=None, as_of=utc_now(),
                )
                if reducer_blocks_result_promotion(summary) and not (
                    existing.status == "failed" and patch.get("status") == "failed"
                ):
                    return None
            updated = DocumentJobTranslationBatchRecord.model_validate(
                existing.model_copy(update=patch).model_dump(mode="python")
            )
            self._upsert_record(connection, updated)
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
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job_row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if job_row is None:
                raise FileNotFoundError(f"文档任务不存在: {job_id}")
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            actual = self._list_locked(connection, job_id, generation)
            if job.retry_count != generation or job.status in {"failed", "succeeded", "canceled"}:
                return self._list_locked(connection, job_id, job.retry_count)
            if not actual:
                if not expected_records:
                    return []
                for record in expected_records:
                    if record.job_id != job_id or record.generation != generation:
                        raise TranslationBatchTreeInvalidError("根计划与当前任务代次不一致。")
                    self._insert_record(connection, record)
                return expected_records
            validate_translation_batch_tree_or_raise(
                job_id=job_id, generation=generation,
                expected_plans=expected_plans, batches=actual,
            )
            return actual

    def get_translation_batch_snapshot(
        self,
        job_id: str,
        *,
        generation: int | None = None,
    ) -> tuple[DocumentJobRecord, list[DocumentJobTranslationBatchRecord]]:
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise FileNotFoundError(f"文档任务不存在: {job_id}")
            return DocumentJobRecord.model_validate_json(row["payload"]), self._list_locked(connection, job_id, generation)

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
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._select_batch(connection, batch_id)
            if current is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?", (current.job_id,)
            ).fetchone()
            if row is None:
                raise FileNotFoundError(f"文档任务不存在: {current.job_id}")
            job = DocumentJobRecord.model_validate_json(row["payload"])
            batches = self._list_locked(connection, current.job_id, expected_generation)
            if job.retry_count != expected_generation or job.status != "running" or job.stage != "translating":
                return None
            validate_translation_batch_tree_or_raise(
                job_id=current.job_id, generation=expected_generation,
                expected_plans=expected_plans, batches=batches,
            )
            summary = reduce_translation_batch_generation(
                job=job, expected_plans=expected_plans, batches=batches,
                provider_call_budget=provider_call_budget, as_of=utc_now(),
            )
            if summary.outcome in {"failed", "completed", "canceled"}:
                return None
            if (
                current.status not in {"pending", "failed"}
                or current.attempt_count != expected_attempt_count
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
            self._upsert_record(connection, updated)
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
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT payload FROM document_job_translation_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            current = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
            job_row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?", (current.job_id,)
            ).fetchone()
            if job_row is None:
                raise FileNotFoundError(f"文档任务不存在: {current.job_id}")
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            batches = self._list_locked(connection, current.job_id, expected_generation)
            if job.retry_count != expected_generation or job.status != "running" or job.stage != "translating":
                return None
            validate_translation_batch_tree_or_raise(
                job_id=current.job_id, generation=expected_generation,
                expected_plans=expected_plans, batches=batches,
            )
            summary = reduce_translation_batch_generation(
                job=job, expected_plans=expected_plans, batches=batches,
                provider_call_budget=provider_call_budget, as_of=utc_now(),
            )
            if summary.outcome in {"failed", "completed", "canceled"}:
                return None
            if (
                current.status not in {"pending", "queued", "failed"}
                or current.attempt_count != expected_attempt_count
                or current.attempt_count >= current.max_attempts
                or (current.status == "failed" and not current.retryable)
                or sum(max(0, batch.attempt_count) for batch in batches) >= provider_call_budget
            ):
                return None
            updated = self._updated_record(current, {
                "status": "running", "attempt_count": current.attempt_count + 1,
                "lease_owner": lease_owner, "leased_at": leased_at,
                "lease_expires_at": lease_expires_at, "error_code": None,
                "error_message": None, "retryable": False,
            })
            self._upsert_record(connection, updated)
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
        """在 SQLite 写事务内校验归属并延长翻译批次租约；不递增 attempt_count。"""

        raw_now = now or utc_now()
        checked_now = raw_now if raw_now.tzinfo is not None else raw_now.replace(tzinfo=timezone.utc)
        normalized_expires = (
            lease_expires_at
            if lease_expires_at.tzinfo is not None
            else lease_expires_at.replace(tzinfo=timezone.utc)
        )
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._select_batch(connection, batch_id)
            if current is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            job_row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?", (current.job_id,)
            ).fetchone()
            if job_row is None:
                raise FileNotFoundError(f"文档任务不存在: {current.job_id}")
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            if (
                job.retry_count != expected_generation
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
                current.generation != expected_generation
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
            self._upsert_record(connection, updated)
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
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._select_batch(connection, batch_id)
            if current is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            job_row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?", (current.job_id,)
            ).fetchone()
            if job_row is None:
                raise FileNotFoundError(f"文档任务不存在: {current.job_id}")
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            batches = self._list_locked(connection, current.job_id, expected_generation)
            if (
                job.retry_count != expected_generation
                or job.status != "running"
                or job.stage != "translating"
            ):
                return None
            validate_translation_batch_tree_or_raise(
                job_id=current.job_id,
                generation=expected_generation,
                expected_plans=expected_plans,
                batches=batches,
            )
            reduce_translation_batch_generation(
                job=job, expected_plans=expected_plans, batches=batches,
                provider_call_budget=None, as_of=now,
            )
            expiry = current.lease_expires_at
            now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
            if (
                current.generation != expected_generation or current.status != "running"
                or current.attempt_count != expected_attempt_count
                or current.lease_owner != expected_lease_owner or expiry is None
                or (expiry if expiry.tzinfo is not None else expiry.replace(tzinfo=timezone.utc)) > now_utc
            ):
                return None
            updated = self._updated_record(current, {
                "status": "failed", "lease_owner": None, "leased_at": None,
                "lease_expires_at": None, **patch,
            })
            self._upsert_record(connection, updated)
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
        with self.backend.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            parent = self._select_batch(connection, batch_id)
            if parent is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            job_row = connection.execute(
                "SELECT payload FROM document_jobs WHERE job_id = ?", (parent.job_id,)
            ).fetchone()
            if job_row is None:
                raise FileNotFoundError(f"文档任务不存在: {parent.job_id}")
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            batches = self._list_locked(connection, parent.job_id, expected_generation)
            if (
                job.retry_count != expected_generation
                or job.status != "running"
                or job.stage != "translating"
            ):
                return None
            validate_translation_batch_tree_or_raise(
                job_id=parent.job_id,
                generation=expected_generation,
                expected_plans=expected_plans,
                batches=batches,
            )
            summary = reduce_translation_batch_generation(
                job=job, expected_plans=expected_plans, batches=batches,
                provider_call_budget=None, as_of=utc_now(),
            )
            if parent.status != "split" and reducer_blocks_result_promotion(summary):
                return None
            if parent.status == "split":
                stored = tuple(self._select_batch(connection, child.id) for child in children)
                if all(record is not None for record in stored):
                    return parent, tuple(record for record in stored if record is not None)
                raise TranslationBatchTreeInvalidError("split 父节点缺少已登记子节点。")
            if (
                parent.generation != expected_generation or parent.status != "running"
                or parent.attempt_count != expected_attempt_count
                or parent.lease_owner != expected_lease_owner or len(children) != 2
                or any(not child.item_ids for child in children)
            ):
                return None
            expected_ids = {f"{parent.id}_s{parent.split_level + 1}_01", f"{parent.id}_s{parent.split_level + 1}_02"}
            if {child.id for child in children} != expected_ids:
                raise TranslationBatchTreeInvalidError("split 子节点 ID 不符合确定性身份。")
            for child in children:
                stored = self._select_batch(connection, child.id)
                if (
                    child.job_id != parent.job_id or child.generation != parent.generation
                    or child.job_retry_count != parent.job_retry_count or child.root_batch_id != parent.root_batch_id
                    or child.parent_batch_id != parent.id or child.split_level != parent.split_level + 1
                    or child.item_count != len(child.item_ids)
                ):
                    raise TranslationBatchTreeInvalidError("split 子节点绑定或 item 计数不一致。")
                if stored is not None and stored != child:
                    raise TranslationBatchTreeInvalidError("split 子节点 ID 已绑定其他内容。")
            updated_parent = self._updated_record(parent, {
                "status": "split", "lease_owner": None, "leased_at": None,
                "lease_expires_at": None, "retryable": False,
            })
            self._upsert_record(connection, updated_parent)
            for child in children:
                if self._select_batch(connection, child.id) is None:
                    self._insert_record(connection, child)
            return updated_parent, tuple(children)

    def _select_batch(self, connection: sqlite3.Connection, batch_id: str) -> DocumentJobTranslationBatchRecord | None:
        row = connection.execute(
            "SELECT payload FROM document_job_translation_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        return None if row is None else DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])

    def _list_locked(self, connection: sqlite3.Connection, job_id: str, generation: int | None) -> list[DocumentJobTranslationBatchRecord]:
        query = "SELECT payload FROM document_job_translation_batches WHERE job_id = ?"
        params: list[str | int] = [job_id]
        if generation is not None:
            query += " AND generation = ?"
            params.append(generation)
        query += " ORDER BY created_at, batch_id"
        rows = connection.execute(query, tuple(params)).fetchall()
        return [DocumentJobTranslationBatchRecord.model_validate_json(row["payload"]) for row in rows]

    @staticmethod
    def _updated_record(existing: DocumentJobTranslationBatchRecord, patch: dict[str, Any]) -> DocumentJobTranslationBatchRecord:
        return DocumentJobTranslationBatchRecord.model_validate(existing.model_copy(update=patch).model_dump(mode="python"))

    def _insert_record(self, connection: sqlite3.Connection, record: DocumentJobTranslationBatchRecord) -> None:
        connection.execute(
            """
            INSERT INTO document_job_translation_batches
                (batch_id, job_id, generation, status, payload, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.id,
                record.job_id,
                record.generation,
                record.status,
                self.backend.dump_payload(record),
                record.created_at.isoformat(),
                record.updated_at.isoformat(),
            ),
        )

    def _upsert_record(self, connection: sqlite3.Connection, record: DocumentJobTranslationBatchRecord) -> None:
        connection.execute(
            """
            INSERT INTO document_job_translation_batches
                (batch_id, job_id, generation, status, payload, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(batch_id) DO UPDATE SET
                job_id = excluded.job_id,
                generation = excluded.generation,
                status = excluded.status,
                payload = excluded.payload,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at
            """,
            (
                record.id,
                record.job_id,
                record.generation,
                record.status,
                self.backend.dump_payload(record),
                record.created_at.isoformat(),
                record.updated_at.isoformat(),
            ),
        )
