from __future__ import annotations

# app/infrastructure/persistence/mysql/document_jobs.py: MySQL backend 的 document_jobs adapter。

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
import json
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
from app.infrastructure.persistence.mysql.backend import MysqlPersistenceBackend
from app.domains.document_jobs.result_state import lifecycle_job, matches_current, patched_job, prepare_result, retry_job
from app.domains.files.models import DocumentFileRecord
from app.domains.files.result_registration import (
    json_string_like_patterns,
    normalize_document_file_object_key,
)
from app.domains.resources.models import utc_now
from app.domains.document_jobs.preview_state import (
    PreviewArtifactObservation, PreviewClaim, PreviewClaimRequest, begin_preview_registration, claim_preview, finish_preview,
)


class MysqlDocumentJobRepository:
    """同一主记录的全部写入共享短锁；对象 I/O 在调用方锁外进行。"""

    def __init__(self, backend: MysqlPersistenceBackend) -> None:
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
        with connection.cursor() as cursor:
            try:
                cursor.execute("SAVEPOINT sp_job_events")
                for event in events:
                    current_event = event
                    cursor.execute(
                        """
                        INSERT INTO job_events (job_id, payload, created_at)
                        VALUES (%s, %s, %s)
                        """,
                        (updated.id, self.backend.dump_payload(event), event.created_at.isoformat()),
                    )
                cursor.execute("RELEASE SAVEPOINT sp_job_events")
            except Exception as exc:
                try:
                    cursor.execute("ROLLBACK TO SAVEPOINT sp_job_events")
                    cursor.execute("RELEASE SAVEPOINT sp_job_events")
                except Exception:
                    # 事务或连接本身已失效（如断连或 InnoDB 死锁 1213 整笔回滚）：抛出原错触发整笔回滚。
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
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO document_jobs (job_id, payload, created_at, updated_at, "
                    "status, archived, mineru_data_id, mineru_batch_id, source_file_id, cancellation_settlement_state, "
                    "quality_status, review_status, delivery_status, quality_summary_json, list_query_json, "
                    "list_descriptor_key, list_receipt_key, list_table_snapshot_key) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (record.id, payload, record.created_at.isoformat(), record.updated_at.isoformat(),
                     *document_job_index_columns(record), *document_job_state_columns(record), *projection),
                )
        return record

    def _write_job(self, connection: Any, record: DocumentJobRecord, *,
        generation_entry: NewGenerationLedgerEntry | None = None,
        raw_payload: dict[str, Any] | None = None,
    ) -> None:
        with connection.cursor() as cursor:
            if raw_payload is None:
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s", (record.id,))
                base_payload = json.loads(cursor.fetchone()["payload"])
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
            cursor.execute(
                "UPDATE document_jobs SET payload = %s, created_at = %s, updated_at = %s, "
                "status = %s, archived = %s, mineru_data_id = %s, mineru_batch_id = %s, "
                "source_file_id = %s, cancellation_settlement_state = %s, "
                "quality_status = %s, review_status = %s, delivery_status = %s, quality_summary_json = %s, list_query_json = %s, "
                "list_descriptor_key = %s, list_receipt_key = %s, list_table_snapshot_key = %s WHERE job_id = %s",
                (serialized, record.created_at.isoformat(), record.updated_at.isoformat(),
                 *document_job_index_columns(record), *document_job_state_columns(record), *projection, record.id),
            )

    @contextmanager
    def _locked_payload(self, job_id: str) -> Iterator[tuple[Any, Any]]:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE", (job_id,))
                row = cursor.fetchone()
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
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s", (job_id,))
                row = cursor.fetchone()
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
            with connection.cursor() as cursor:
                if normalized_data_id:
                    candidates: list[dict[str, Any]] = []
                    cursor.execute(
                        "SELECT payload, created_at, job_id FROM document_jobs "
                        "WHERE mineru_data_id = %s ORDER BY created_at, job_id LIMIT 1",
                        (normalized_data_id,),
                    )
                    by_data_id = cursor.fetchone()
                    if by_data_id is not None:
                        candidates.append(by_data_id)
                    cursor.execute(
                        "SELECT payload, created_at, job_id FROM document_jobs WHERE job_id = %s",
                        (normalized_data_id,),
                    )
                    by_job_id = cursor.fetchone()
                    if by_job_id is not None:
                        candidates.append(by_job_id)
                    if candidates:
                        best = min(candidates, key=lambda row: (row["created_at"], row["job_id"]))
                        return hydrate_job_from_payload(best["payload"])
                if normalized_batch_id:
                    cursor.execute(
                        "SELECT payload FROM document_jobs "
                        "WHERE mineru_batch_id = %s ORDER BY created_at, job_id LIMIT 1",
                        (normalized_batch_id,),
                    )
                    by_batch_id = cursor.fetchone()
                    if by_batch_id is not None:
                        return hydrate_job_from_payload(by_batch_id["payload"])
        return None

    def count_unarchived_document_jobs_by_status(self) -> dict[str, int]:
        """利用 (archived, status) 索引按状态聚合未归档任务数，零 payload 反序列化。"""

        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT status, COUNT(*) AS count FROM document_jobs "
                    "WHERE archived = 0 GROUP BY status ORDER BY status"
                )
                rows = cursor.fetchall()
        return {str(row["status"]): int(row["count"]) for row in rows if row.get("status")}

    def _indexed_reads_v2_enabled(self) -> bool:
        return bool(self.backend.config.indexed_reads_v2_enabled)

    def list_active_or_unsettled_document_jobs(self) -> list[DocumentJobRecord]:
        """仅查询未归档活跃（pending/queued/running）与待结算 canceled（含已归档）任务；切流后走一致读快照双查。"""

        if self._indexed_reads_v2_enabled():
            with self.backend.connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
                    cursor.execute(
                        "SELECT job_id, created_at, payload FROM document_jobs "
                        "WHERE archived = 0 AND status IN ('pending', 'queued', 'running')"
                    )
                    active_rows = list(cursor.fetchall() or ())
                    cursor.execute(
                        "SELECT job_id, created_at, payload FROM document_jobs "
                        "WHERE status = 'canceled' AND cancellation_settlement_state = 'pending_settlement'"
                    )
                    unsettled_rows = list(cursor.fetchall() or ())
            rows_by_id: dict[str, Any] = {}
            for row in (*active_rows, *unsettled_rows):
                rows_by_id[str(row["job_id"])] = row["payload"]
            jobs = [hydrate_job_from_payload(raw) for raw in rows_by_id.values()]
        else:
            with self.backend.connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT payload FROM document_jobs "
                        "WHERE (archived = 0 AND status IN ('pending', 'queued', 'running')) "
                        "OR (archived IN (0, 1) AND status = 'canceled' AND payload LIKE '%pending_settlement%') "
                        "ORDER BY created_at, job_id"
                    )
                    rows = cursor.fetchall()
            jobs = [hydrate_job_from_payload(row["payload"]) for row in rows]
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
        """两步法窄查仍被其他未删除任务引用的文件集合；切流后 Step B 命中 idx_document_jobs_source_file_id。"""

        if not files:
            return set()
        shared: set[str] = set()
        files_by_other_job: dict[str, list[str]] = {}
        for file in files:
            if file.job_id and file.job_id != exclude_job_id:
                files_by_other_job.setdefault(file.job_id, []).append(file.id)
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                for other_job_id, file_ids in files_by_other_job.items():
                    cursor.execute(
                        "SELECT payload FROM document_jobs WHERE job_id = %s",
                        (other_job_id,),
                    )
                    row = cursor.fetchone()
                    if row is not None and hydrate_job_from_payload(row["payload"]).effective_deletion_state != "deleted":
                        shared.update(file_ids)
                candidate_ids = tuple(dict.fromkeys(file.id for file in files if file.id not in shared))
                if self._indexed_reads_v2_enabled():
                    for offset in range(0, len(candidate_ids), 100):
                        chunk = candidate_ids[offset : offset + 100]
                        chunk_set = set(chunk)
                        placeholders = ", ".join(["%s"] * len(chunk))
                        cursor.execute(
                            f"SELECT payload FROM document_jobs "
                            f"WHERE source_file_id IN ({placeholders}) AND job_id != %s",
                            (*chunk, exclude_job_id),
                        )
                        for row in cursor.fetchall():
                            other_job = hydrate_job_from_payload(row["payload"])
                            if other_job.id == exclude_job_id or other_job.effective_deletion_state == "deleted":
                                continue
                            if other_job.source_file_id in chunk_set:
                                shared.add(other_job.source_file_id)
                else:
                    for offset in range(0, len(candidate_ids), 50):
                        chunk = candidate_ids[offset : offset + 50]
                        chunk_set = set(chunk)
                        patterns = tuple(dict.fromkeys(p for fid in chunk for p in json_string_like_patterns(fid)))
                        like_clause = " OR ".join("payload LIKE %s ESCAPE '!'" for _ in patterns)
                        cursor.execute(
                            f"SELECT payload FROM document_jobs WHERE job_id != %s AND ({like_clause})",
                            (exclude_job_id, *patterns),
                        )
                        for row in cursor.fetchall():
                            other_job = hydrate_job_from_payload(row["payload"])
                            if other_job.id == exclude_job_id or other_job.effective_deletion_state == "deleted":
                                continue
                            if other_job.source_file_id in chunk_set:
                                shared.add(other_job.source_file_id)
        return shared

    def list_document_jobs(self) -> list[DocumentJobRecord]:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_jobs ORDER BY created_at, job_id")
                rows = cursor.fetchall()
        return [hydrate_job_from_payload(row["payload"]) for row in rows]

    def query_document_jobs(self, query: DocumentJobListQuery) -> DocumentJobListResult:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            return query_document_jobs_sql(connection, query, mysql=True)

    def is_document_job_table_evidence_snapshot_current(self, expected: DocumentJobRecord) -> bool:
        # 每次重核独立读取当前提交状态，不能复用列表的历史快照。
        with self.backend.connect() as connection:
            return is_document_job_table_evidence_snapshot_current_sql(connection, expected, mysql=True)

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
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE document_jobs SET payload = %s WHERE job_id = %s",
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
            current = self._lock_file_records(connection, evidence_snapshot.file_ids) if evidence_snapshot is not None else []
            prior = self._review_by_id(connection, job_id, submission.record_id)
            updated, record = submit_review(existing, submission, prior)
            if record is not None:
                if evidence_snapshot is not None:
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
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE document_jobs SET payload = %s, status = %s, archived = %s, "
                    "mineru_data_id = %s, mineru_batch_id = %s, source_file_id = %s, cancellation_settlement_state = %s, "
                    "quality_status = %s, review_status = %s, "
                    "delivery_status = %s, quality_summary_json = %s, list_query_json = %s, "
                    "list_descriptor_key = %s, list_receipt_key = %s, list_table_snapshot_key = %s WHERE job_id = %s",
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
                    with connection.cursor() as cursor:
                        for file_id in new_generation_file_ids(job, submission):
                            cursor.execute("SELECT payload FROM document_files WHERE file_id = %s FOR UPDATE", (file_id,))
                            row = cursor.fetchone()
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
                    with connection.cursor() as cursor:
                        cursor.execute("INSERT INTO audit_events (audit_id, payload, created_at) VALUES (%s, %s, %s)",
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
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_job_publications WHERE job_id = %s ORDER BY published_at, publication_id", (job_id,))
                rows = cursor.fetchall()
        return [PublicationRecord.model_validate_json(row["payload"]) for row in rows]

    def is_document_file_protected(self, file_id: str) -> bool:
        if self._indexed_reads_v2_enabled():
            with self.backend.connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT 1 AS protected FROM document_job_publication_protected_files "
                        "WHERE file_id = %s LIMIT 1",
                        (file_id,),
                    )
                    return cursor.fetchone() is not None
        patterns = json_string_like_patterns(file_id)
        like_clause = " OR ".join("protected_file_ids LIKE %s ESCAPE '!'" for _ in patterns)
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT protected_file_ids FROM document_job_publications "
                    f"WHERE result_file_id = %s OR source_file_id = %s OR {like_clause}",
                    (file_id, file_id, *patterns),
                )
                rows = cursor.fetchall()
        return any(file_id in json.loads(row["protected_file_ids"]) for row in rows)

    def _lock_file_records(self, connection: Any, file_ids: Sequence[str]) -> list[DocumentFileRecord]:
        records = []
        with connection.cursor() as cursor:
            for file_id in file_ids:
                cursor.execute("SELECT payload FROM document_files WHERE file_id = %s FOR UPDATE", (file_id,))
                row = cursor.fetchone()
                if row is not None:
                    records.append(DocumentFileRecord.model_validate_json(row["payload"]))
        return records

    def publish_document_job(self, job_id: str, *, submission: PublicationSubmission) -> tuple[PublicationRecord, bool]:
        with self._locked_job_with_payload(job_id) as (connection, job, raw_payload):
            current_files = self._lock_file_records(connection, sorted({file.id for file in submission.files}))
            with connection.cursor() as cursor:
                # 首个一致读发生在全部文件锁之后，等待发布者提交后不会沿用旧 RR 快照；
                # 拆为两条稳定走唯一索引的等值查询按 publication_id 去重，消除锁内全表扫描。
                prior_by_id: dict[str, str] = {}
                cursor.execute(
                    "SELECT publication_id, payload FROM document_job_publications WHERE job_id = %s",
                    (job_id,),
                )
                for row in cursor.fetchall():
                    prior_by_id[str(row["publication_id"])] = row["payload"]
                cursor.execute(
                    "SELECT publication_id, payload FROM document_job_publications WHERE result_file_id = %s",
                    (submission.record.result_file_id,),
                )
                for row in cursor.fetchall():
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
                    placeholders = ", ".join(["%s"] * len(normalized_keys))
                    cursor.execute(
                        f"SELECT payload FROM document_files "
                        f"WHERE normalized_object_key IN ({placeholders}) OR normalized_object_key IS NULL "
                        "ORDER BY file_id",
                        normalized_keys,
                    )
                else:
                    cursor.execute(
                        "SELECT payload FROM document_files WHERE normalized_object_key IS NULL ORDER BY file_id"
                    )
                all_files = [DocumentFileRecord.model_validate_json(row["payload"]) for row in cursor.fetchall()]
                cursor.execute("SELECT payload FROM document_job_review_records WHERE job_id = %s ORDER BY sequence", (job_id,))
                reviews = [ReviewRecord.model_validate_json(row["payload"]) for row in cursor.fetchall()]
            updated, record, created = commit_publication(job, submission, prior=prior,
                current_files=current_files, all_files=all_files, reviews=reviews, now=utc_now())
            if created:
                self._insert_publication(connection, record)
                self._write_job(connection, updated, raw_payload=raw_payload)
                audit = record.audit
                with connection.cursor() as cursor:
                    cursor.execute("INSERT INTO audit_events (audit_id, payload, created_at) VALUES (%s, %s, %s)",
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
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO document_job_publications (publication_id, job_id, tenant_id, company_id, generation, "
                "source_file_id, result_file_id, result_sha256, request_id, published_at, protected_file_ids, payload) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (record.id, record.job_id, record.tenant_id, record.company_id, record.generation,
                 record.source_file_id, record.result_file_id, record.result_sha256, record.request_id,
                 record.published_at.isoformat(), json.dumps(record.protected_file_ids), self.backend.dump_payload(record)),
            )
            if protected_pairs:
                # 严禁使用 INSERT IGNORE，避免超长截断等非主键冲突错误被降级为警告导致静默丢保护。
                cursor.executemany(
                    "INSERT INTO document_job_publication_protected_files (file_id, publication_id) "
                    "VALUES (%s, %s) ON DUPLICATE KEY UPDATE file_id = file_id",
                    protected_pairs,
                )

    def _insert_review(self, connection: Any, record: ReviewRecord) -> None:
        params = (record.id, record.job_id, record.tenant_id, record.company_id, record.sequence,
                  record.binding.result_file_id, record.binding.result_sha256, record.origin, record.import_version,
                  self.backend.dump_payload(record))
        with connection.cursor() as cursor:
            cursor.execute('INSERT INTO document_job_review_records (record_id, job_id, tenant_id, company_id, sequence, result_file_id, result_sha256, origin, import_version, payload) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)', params)


    def list_document_job_reviews(self, job_id: str, *, after_sequence: int = 0, limit: int = 100) -> list[ReviewRecord]:
        if after_sequence < 0 or not 1 <= limit <= 200:
            raise ValueError("复核历史游标或数量非法。")
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute('SELECT payload FROM document_job_review_records WHERE job_id = %s AND sequence > %s ORDER BY sequence LIMIT %s', (job_id, after_sequence, limit))
                rows = cursor.fetchall()
        return [ReviewRecord.model_validate_json(row["payload"]) for row in rows]


    def _review_by_id(self, connection: Any, job_id: str, record_id: str) -> ReviewRecord | None:
        with connection.cursor() as cursor:
            cursor.execute('SELECT payload FROM document_job_review_records WHERE job_id = %s AND record_id = %s', (job_id, record_id))
            row = cursor.fetchone()
        return ReviewRecord.model_validate_json(row["payload"]) if row is not None else None


class MysqlDocumentJobEventRepository:
    """用 MySQL backend 追加和读取 document job 事件。

    当前 MySQL 存储沿用既有 `job_events` 表，保持历史 payload shape 不变。
    """

    def __init__(self, backend: MysqlPersistenceBackend) -> None:
        self.backend = backend

    def append_document_job_event(self, job_id: str, event: DocumentJobEventRecord) -> None:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO job_events (job_id, payload, created_at)
                    VALUES (%s, %s, %s)
                    """,
                    (job_id, self.backend.dump_payload(event), event.created_at.isoformat()),
                )

    def list_document_job_events(self, job_id: str) -> list[DocumentJobEventRecord]:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT payload FROM job_events WHERE job_id = %s ORDER BY id",
                    (job_id,),
                )
                rows = cursor.fetchall()
        return [DocumentJobEventRecord.model_validate_json(row["payload"]) for row in rows]


class MysqlDocumentJobCallbackMessageStore:
    """用 MySQL backend 读写 document_jobs callback message。"""

    def __init__(self, backend: MysqlPersistenceBackend) -> None:
        self.backend = backend

    def put_or_get_callback_message(
        self,
        message: DocumentJobCallbackMessage,
    ) -> tuple[DocumentJobCallbackMessage, bool]:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT IGNORE INTO document_job_callback_messages
                        (message_id, job_id, status, dedupe_key, payload, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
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
                created = cursor.rowcount == 1
                cursor.execute(
                    "SELECT payload FROM document_job_callback_messages WHERE dedupe_key = %s",
                    (message.dedupe_key,),
                )
                row = cursor.fetchone()
        if row is None:
            raise FileNotFoundError(f"document job callback message 不存在: {message.id}")
        return DocumentJobCallbackMessage.model_validate_json(row["payload"]), created

    def get_callback_message(self, message_id: str) -> DocumentJobCallbackMessage | None:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT payload FROM document_job_callback_messages WHERE message_id = %s",
                    (message_id,),
                )
                row = cursor.fetchone()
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
            query += " AND job_id = %s"
            params.append(job_id)
        if statuses is not None:
            ordered_statuses = sorted(statuses)
            placeholders = ", ".join("%s" for _ in ordered_statuses)
            query += f" AND status IN ({placeholders})"
            params.extend(ordered_statuses)
        query += " ORDER BY created_at, message_id"
        if limit is not None:
            query += " LIMIT %s"
            params.append(limit)
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(query, tuple(params))
                rows = cursor.fetchall()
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
            query += " WHERE job_id = %s"
            params = (job_id,)
        query += " GROUP BY status"
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(query, params)
                rows = cursor.fetchall()
        for row in rows:
            counts[row["status"]] = int(row["count"])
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
        """在同一 MySQL 短事务内以 FOR UPDATE 锁行、核验状态并执行条件更新。"""

        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT payload FROM document_job_callback_messages WHERE message_id = %s FOR UPDATE",
                    (message_id,),
                )
                row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"document job callback message 不存在: {message_id}")
            current = DocumentJobCallbackMessage.model_validate_json(row["payload"])
            updated = transition(current)
            if updated is None:
                return None
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE document_job_callback_messages
                    SET job_id = %s, status = %s, dedupe_key = %s, payload = %s, created_at = %s, updated_at = %s
                    WHERE message_id = %s AND status = %s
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


class MysqlDocumentJobTranslationBatchRepository:
    """用 MySQL backend 读写 provider translation batch 记录。"""

    def __init__(self, backend: MysqlPersistenceBackend) -> None:
        self.backend = backend

    def create_translation_batch(self, record: DocumentJobTranslationBatchRecord) -> DocumentJobTranslationBatchRecord:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE",
                    (record.job_id,),
                )
                job_row = cursor.fetchone()
                if job_row is None:
                    raise FileNotFoundError(f"文档任务不存在: {record.job_id}")
                job = DocumentJobRecord.model_validate_json(job_row["payload"])
                if job.retry_count != record.generation:
                    raise TranslationBatchTreeInvalidError("批次写入与当前任务代次不一致。")
                cursor.execute(
                    "SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE",
                    (record.id,),
                )
                row = cursor.fetchone()
            if row is not None:
                existing = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
                if existing != record:
                    raise ValueError("翻译批次 ID 已存在，不能覆盖已有记录。")
                return existing
            self._insert_record(connection, record)
        return record

    def get_translation_batch(self, batch_id: str) -> DocumentJobTranslationBatchRecord | None:
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT payload FROM document_job_translation_batches WHERE batch_id = %s",
                    (batch_id,),
                )
                row = cursor.fetchone()
        if row is None:
            return None
        return DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])

    def list_translation_batches(
        self,
        job_id: str,
        *,
        generation: int | None = None,
    ) -> list[DocumentJobTranslationBatchRecord]:
        query = "SELECT payload FROM document_job_translation_batches WHERE job_id = %s"
        params: list[str | int] = [job_id]
        if generation is not None:
            query += " AND generation = %s"
            params.append(generation)
        query += " ORDER BY created_at, batch_id"
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(query, tuple(params))
                rows = cursor.fetchall()
        return [DocumentJobTranslationBatchRecord.model_validate_json(row["payload"]) for row in rows]

    def update_translation_batch(self, batch_id: str, **patch: Any) -> DocumentJobTranslationBatchRecord:
        job_id = self._locate_batch_job_id(batch_id)
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE",
                    (job_id,),
                )
                if cursor.fetchone() is None:
                    raise FileNotFoundError(f"文档任务不存在: {job_id}")
                cursor.execute(
                    "SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE",
                    (batch_id,),
                )
                row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            existing = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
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
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE", (job_id,))
                row = cursor.fetchone()
                if row is None:
                    raise FileNotFoundError(f"文档任务不存在: {job_id}")
                job = DocumentJobRecord.model_validate_json(row["payload"])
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
        """在 REPEATABLE READ 只读一致性快照内读取任务与批次列表，避免只读轮询持 FOR UPDATE 阻塞 Worker。"""

        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s", (job_id,))
                row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"文档任务不存在: {job_id}")
            return DocumentJobRecord.model_validate_json(row["payload"]), self._list_unlocked(connection, job_id, generation)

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
        job_id = self._locate_batch_job_id(batch_id)
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE", (job_id,))
                job_row = cursor.fetchone()
                if job_row is None:
                    raise FileNotFoundError(f"文档任务不存在: {job_id}")
                cursor.execute("SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE", (batch_id,))
                row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            current = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            batches = self._list_locked(connection, job_id, expected_generation)
            if job.retry_count != expected_generation or job.status != "running" or job.stage != "translating":
                return None
            validate_translation_batch_tree_or_raise(
                job_id=job_id, generation=expected_generation,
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
        job_id = self._locate_batch_job_id(batch_id)
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE", (job_id,))
                job_row = cursor.fetchone()
                if job_row is None:
                    raise FileNotFoundError(f"文档任务不存在: {job_id}")
                cursor.execute("SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE", (batch_id,))
                row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            current = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            batches = self._list_locked(connection, job_id, expected_generation)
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
        """按固定 job->batch 锁序校验翻译批次租约归属并延长租期；不递增 attempt_count。"""

        job_id = self._locate_batch_job_id(batch_id)
        raw_now = now or utc_now()
        checked_now = raw_now if raw_now.tzinfo is not None else raw_now.replace(tzinfo=timezone.utc)
        normalized_expires = (
            lease_expires_at
            if lease_expires_at.tzinfo is not None
            else lease_expires_at.replace(tzinfo=timezone.utc)
        )
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE", (job_id,))
                job_row = cursor.fetchone()
                if job_row is None:
                    raise FileNotFoundError(f"文档任务不存在: {job_id}")
                cursor.execute(
                    "SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE",
                    (batch_id,),
                )
                row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            current = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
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
        job_id = self._locate_batch_job_id(batch_id)
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE", (job_id,))
                job_row = cursor.fetchone()
                if job_row is None:
                    raise FileNotFoundError(f"文档任务不存在: {job_id}")
                cursor.execute("SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE", (batch_id,))
                row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            current = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            batches = self._list_locked(connection, job_id, expected_generation)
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
            # 过期租约的自身回收是恢复动作，即使 reducer 将整代归约为失败也必须允许。
            reduce_translation_batch_generation(
                job=job, expected_plans=expected_plans, batches=batches,
                provider_call_budget=None, as_of=now,
            )
            expiry = current.lease_expires_at
            now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
            if (
                current.generation != expected_generation or current.status != "running"
                or current.attempt_count != expected_attempt_count or current.lease_owner != expected_lease_owner
                or expiry is None or (expiry if expiry.tzinfo is not None else expiry.replace(tzinfo=timezone.utc)) > now_utc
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
        job_id = self._locate_batch_job_id(batch_id)
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE", (job_id,))
                job_row = cursor.fetchone()
                if job_row is None:
                    raise FileNotFoundError(f"文档任务不存在: {job_id}")
                cursor.execute("SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE", (batch_id,))
                row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            parent = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
            job = DocumentJobRecord.model_validate_json(job_row["payload"])
            batches = self._list_locked(connection, job_id, expected_generation)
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
                or parent.attempt_count != expected_attempt_count or parent.lease_owner != expected_lease_owner
                or len(children) != 2 or any(not child.item_ids for child in children)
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

    def _select_batch(self, connection: Any, batch_id: str) -> DocumentJobTranslationBatchRecord | None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE", (batch_id,))
            row = cursor.fetchone()
        return None if row is None else DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])

    def _list_locked(self, connection: Any, job_id: str, generation: int | None) -> list[DocumentJobTranslationBatchRecord]:
        query = "SELECT payload FROM document_job_translation_batches WHERE job_id = %s"
        params: list[str | int] = [job_id]
        if generation is not None:
            query += " AND generation = %s"
            params.append(generation)
        query += " ORDER BY created_at, batch_id FOR UPDATE"
        with connection.cursor() as cursor:
            cursor.execute(query, tuple(params))
            rows = cursor.fetchall()
        return [DocumentJobTranslationBatchRecord.model_validate_json(row["payload"]) for row in rows]

    def _list_unlocked(
        self,
        connection: Any,
        job_id: str,
        generation: int | None,
    ) -> list[DocumentJobTranslationBatchRecord]:
        """在只读一致快照内查询批次列表，不加行锁或间隙锁。"""

        query = "SELECT payload FROM document_job_translation_batches WHERE job_id = %s"
        params: list[Any] = [job_id]
        if generation is not None:
            query += " AND generation = %s"
            params.append(generation)
        query += " ORDER BY created_at, batch_id"
        with connection.cursor() as cursor:
            cursor.execute(query, tuple(params))
            rows = cursor.fetchall()
        return [DocumentJobTranslationBatchRecord.model_validate_json(row["payload"]) for row in rows]

    def _locate_batch_job_id(self, batch_id: str) -> str:
        """在事务外仅查 job_id 索引列，避免拉取整条 LONGTEXT payload 并反序列化。"""

        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT job_id FROM document_job_translation_batches WHERE batch_id = %s",
                    (batch_id,),
                )
                row = cursor.fetchone()
        if row is None:
            raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
        return str(row["job_id"])

    @staticmethod
    def _updated_record(existing: DocumentJobTranslationBatchRecord, patch: dict[str, Any]) -> DocumentJobTranslationBatchRecord:
        return DocumentJobTranslationBatchRecord.model_validate(existing.model_copy(update=patch).model_dump(mode="python"))

    def _insert_record(self, connection: Any, record: DocumentJobTranslationBatchRecord) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO document_job_translation_batches
                    (batch_id, job_id, generation, status, payload, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (record.id, record.job_id, record.generation, record.status,
                 self.backend.dump_payload(record), record.created_at.isoformat(), record.updated_at.isoformat()),
            )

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
        job_id = self._locate_batch_job_id(batch_id)
        with self.backend.connect() as connection:
            with connection.cursor() as cursor:
                if expected_job_id is not None and job_id != expected_job_id:
                    return None
                cursor.execute(
                    "SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE",
                    (job_id,),
                )
                job_row = cursor.fetchone()
                if job_row is None:
                    raise FileNotFoundError(f"文档任务不存在: {job_id}")
                cursor.execute(
                    "SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE",
                    (batch_id,),
                )
                row = cursor.fetchone()
            if row is None:
                raise FileNotFoundError(f"translation batch 不存在: {batch_id}")
            existing = DocumentJobTranslationBatchRecord.model_validate_json(row["payload"])
            if existing.job_id != job_id:
                return None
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
                current_batches = self._list_locked(connection, job_id, expected_generation)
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

    def _upsert_record(self, connection: Any, record: DocumentJobTranslationBatchRecord) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO document_job_translation_batches
                    (batch_id, job_id, generation, status, payload, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    job_id = VALUES(job_id),
                    generation = VALUES(generation),
                    status = VALUES(status),
                    payload = VALUES(payload),
                    created_at = VALUES(created_at),
                    updated_at = VALUES(updated_at)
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
