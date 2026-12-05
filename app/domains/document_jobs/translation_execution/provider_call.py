"""翻译批次执行：领取与租约、Provider 调用、调用审计与成功提交。"""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import timedelta
from uuid import uuid4

from billiard.exceptions import SoftTimeLimitExceeded

from app.domains.document_jobs import _failure_policy as failure_policy
from app.domains.document_jobs.models import DocumentJobRecord, DocumentJobTranslationBatchRecord
from app.domains.document_jobs.publication_provenance import batch_publication_provenance
from app.domains.document_jobs.repository import TranslationBatchTreeInvalidError
from app.domains.document_jobs.stage_lease import is_worker_shutting_down
from app.domains.document_jobs.translation_execution._support import (
    TranslationBatchStorageError,
    is_metadata_storage_error,
    recorder_call_log_file_ids,
    recorder_debug_archive_file_ids,
    translation_batch_error_code,
)
from app.domains.document_jobs.translation_execution.artifacts import TranslationArtifactStore
from app.domains.document_jobs.translation_execution.deps import TranslationExecutionDeps
from app.domains.document_jobs.translation_execution.failure import TranslationFailureHandler
from app.domains.document_jobs.translation_execution.generation import TranslationGenerationCoordinator
from app.domains.document_jobs.translation_execution.integrity_binding import TranslationIntegrityBinder
from app.domains.document_jobs.translation_execution.lease import TranslationBatchLeaseGuard
from app.domains.document_jobs.translation_execution.planning import TranslationPlanner
from app.domains.resources.models import utc_now
from app.domains.translation.audit import TranslationCallAuditRecorder
from app.domains.translation.document_ir_translator import (
    DocumentIRTranslationError,
    TranslationCanceledError,
    TranslationLeaseLostError,
    TranslationWorkerShutdownError,
)
from app.domains.translation.integrity import TranslationIntegrityError
from app.domains.translation.models import TranslationProviderResult
from app.domains.translation.protected_tokens import encode as encode_protected_tokens
from app.domains.translation.provider import TranslationProviderCallError


class TranslationBatchRunner:
    """执行单个 provider batch task；重复投递依赖批次状态与租约幂等收敛。"""

    def __init__(
        self,
        deps: TranslationExecutionDeps,
        *,
        planner: TranslationPlanner,
        binder: TranslationIntegrityBinder,
        artifacts: TranslationArtifactStore,
        generation: TranslationGenerationCoordinator,
        failures: TranslationFailureHandler,
    ) -> None:
        self.deps = deps
        self.planner = planner
        self.binder = binder
        self.artifacts = artifacts
        self.generation = generation
        self.failures = failures

    def run(self, batch_id: str, *, trace_id: str | None = None) -> DocumentJobTranslationBatchRecord | None:
        """执行单个 provider batch task；重复投递依赖 batch 状态幂等收敛。"""

        batch = self.deps.translation_batch_repository.get_translation_batch(batch_id)
        if batch is None:
            return None
        job = self.deps.job_repository.get_document_job(batch.job_id)
        if job is None:
            return batch
        if job.status == "canceled":
            return self.generation.cancel_batch(batch, trace_id=trace_id)
        if job.status in {"succeeded", "failed"} or job.retry_count != batch.job_retry_count or job.retry_count != batch.generation:
            return batch
        if job.status == "running" and job.stage == "ir_converting" and job.source_document_ir_file_id:
            job = self._mark_translating_started(job, trace_id=trace_id)
        if (
            job.status != "running" or job.stage != "translating"
            or job.retry_count != batch.job_retry_count or job.retry_count != batch.generation
        ):
            return batch
        if batch.status == "failed" and not batch.retryable:
            self.generation.finalize(
                job.id, generation=batch.generation, trace_id=trace_id,
            )
            return self.deps.translation_batch_repository.get_translation_batch(batch.id) or batch
        if is_worker_shutting_down():
            # Worker 已进入优雅停机时不领取新批次；若当前为 queued 则原子回退 pending，避免 Celery ACK 吞掉消息后滞留。
            if batch.status == "queued":
                reverted = self.deps.translation_batch_repository.update_translation_batch_if_current(
                    batch.id,
                    allowed_statuses={"queued"},
                    expected_generation=batch.generation,
                    expected_attempt_count=batch.attempt_count,
                    expected_dispatched_task_id=batch.dispatched_task_id,
                    expected_job_id=batch.job_id,
                    expected_job_status={"running"},
                    expected_job_stages={"translating"},
                    status="pending",
                    dispatched_task_id=None,
                    updated_at=utc_now(),
                )
                return reverted or batch
            return batch
        prior_truncation = batch.truncation_retry or batch.error_code == "translation_provider_truncated"
        claimed = self.claim(batch, trace_id=trace_id)
        if claimed is None:
            reconciled = self.generation.reconcile_atomic_rejection(
                batch, generation=batch.generation, trace_id=trace_id,
            )
            # _claim 已完成预算失败的条件写与任务收口；保留 execute 既有失败批次返回合同，
            # 但绝不把该记录当作已获 lease 的批次继续执行。
            if (
                reconciled.status == "failed"
                and reconciled.error_code == "translation_request_budget_exceeded"
            ):
                return reconciled
            return None

        started_at = time.perf_counter()
        with TranslationBatchLeaseGuard(
            self.deps.translation_batch_repository,
            claimed,
            ttl_seconds=self.deps.settings.translation_provider_batch_lease_seconds,
            renew_interval_seconds=self.deps.settings.translation_provider_batch_lease_renew_interval_seconds,
            trace_id=trace_id,
        ) as batch_lease:
            return self._execute_claimed_batch(
                job=job,
                claimed=claimed,
                batch_lease=batch_lease,
                prior_truncation=prior_truncation,
                trace_id=trace_id,
                started_at=started_at,
            )

    def _execute_claimed_batch(
        self,
        *,
        job: DocumentJobRecord,
        claimed: DocumentJobTranslationBatchRecord,
        batch_lease: TranslationBatchLeaseGuard,
        prior_truncation: bool,
        trace_id: str | None,
        started_at: float,
    ) -> DocumentJobTranslationBatchRecord | None:
        prepared = None
        request = None
        binding = None
        provider_called = False
        chunk_path_used = False
        audit_started = False
        audit_completed = False
        preserved_source_item_ids: tuple[str, ...] = ()
        chunk_count: int | None = None
        table_context_summary: dict | None = None
        result: TranslationProviderResult | None = None
        recorder: TranslationCallAuditRecorder | None = None
        batch_committed_succeeded: DocumentJobTranslationBatchRecord | None = None
        try:
            source_file, source_document_ir = self.planner.read_source(job, claimed.source_document_ir_file_id)
            _targets, items = self.deps.document_ir_translation_service.extract_translation_items(source_document_ir)
            items_by_id = {item.id: item for item in items}
            batch_items = [items_by_id[item_id] for item_id in claimed.item_ids]
            term_version = self.planner.resolve_term_version(job)
            translation_profile = self.planner.profile_for_job(
                job,
                language_pair=claimed.language_pair,
            )
            recorder = (
                self.deps.translation_audit_service.build_recorder(
                    job=job,
                    term_version=term_version,
                    trace_id=trace_id,
                    save_full_text=job.debug_full_text_enabled,
                )
                if self.deps.translation_audit_service is not None
                else None
            )
            profile_max_chars = self.planner.profile_batch_limits(translation_profile)[1]
            force_chunk_limit: int | None = None
            if (
                len(batch_items) == 1
                and claimed.attempt_count >= 2
                and (claimed.truncation_retry or prior_truncation)
            ):
                # 单条逻辑单元在上一轮触发疑似输出截断时，按当前尝试次数递减缩小内部分片预算重试。
                encoded_len = len(encode_protected_tokens((batch_items[0],)).items[0].text)
                if encoded_len > 1:
                    divisor = 2 ** (claimed.attempt_count - 1)
                    target_limit = min(profile_max_chars, encoded_len) // divisor
                    force_chunk_limit = max(16, min(encoded_len - 1, target_limit))
            use_chunked_path = len(batch_items) == 1 and (
                force_chunk_limit is not None
                or self.deps.document_ir_translation_service.needs_single_item_split(
                    source_document_ir,
                    batch_items[0],
                    max_chars=profile_max_chars,
                )
            )
            def _is_batch_job_canceled() -> bool:
                latest_job = self.deps.job_repository.get_document_job(job.id)
                return (
                    latest_job is None
                    or latest_job.status == "canceled"
                    or latest_job.is_deleting_or_deleted
                    or latest_job.retry_count != claimed.generation
                )

            if is_worker_shutting_down():
                raise TranslationWorkerShutdownError(
                    "Worker 进入优雅停机，已于 Provider 调用前协作释放租约。",
                    provider_called=False,
                )
            if use_chunked_path:
                binding = self.binder.binding(job, claimed, source_file, translation_profile, term_version)
                chunk_path_used = True
                outcome = self.deps.document_ir_translation_service.execute_single_item_chunked(
                    source_document_ir,
                    batch_items[0],
                    term_version=term_version,
                    language_pair=claimed.language_pair,
                    prompt=(
                        translation_profile.prompt
                        if translation_profile is not None
                        else None
                    ),
                    batch_id=claimed.id,
                    attempt=claimed.attempt_count,
                    split_level=claimed.split_level,
                    parent_batch_id=claimed.parent_batch_id,
                    page_start=claimed.page_start,
                    page_end=claimed.page_end,
                    max_chars_per_request=profile_max_chars,
                    force_chunk_limit=force_chunk_limit,
                    call_recorder=recorder,
                    binding=binding,
                    normalize_provider_error=True,
                    should_cancel=_is_batch_job_canceled,
                    should_abort=is_worker_shutting_down,
                    check_lease=lambda force_renew: batch_lease.ensure_active(force_renew=force_renew),
                )
                provider_called = True
                result = outcome.result
                validated = outcome.validated
                integrity = validated.evidence.bind(binding)
                preserved_source_item_ids = outcome.preserved_source_item_ids
                chunk_count = outcome.chunk_count if outcome.chunk_count > 1 else None
                table_context_summary = outcome.table_context_summary
                duration_ms = int((time.perf_counter() - started_at) * 1000)
                if recorder is not None and recorder_call_log_file_ids(recorder):
                    audit_started = True
                    self._record_audit_events(job, recorder, trace_id=trace_id)
                    audit_completed = True
            else:
                prepared = self.deps.document_ir_translation_service.build_provider_request(
                    source_document_ir,
                    batch_items,
                    term_version=term_version,
                    language_pair=claimed.language_pair,
                    prompt=(
                        translation_profile.prompt
                        if translation_profile is not None
                        else None
                    ),
                    batch_id=claimed.id,
                    attempt=claimed.attempt_count,
                    split_level=claimed.split_level,
                    parent_batch_id=claimed.parent_batch_id,
                    page_start=claimed.page_start,
                    page_end=claimed.page_end,
                    max_chars_per_request=profile_max_chars,
                )
                request = prepared.request
                table_context_summary = prepared.table_context_summary
                binding = self.binder.binding(job, claimed, source_file, translation_profile, term_version)
                if not batch_lease.ensure_active(force_renew=False):
                    raise TranslationLeaseLostError(
                        "翻译批次租约已失守，已于 Provider 调用前协作中止。",
                        provider_called=False,
                    )
                provider_called = True
                try:
                    result = self.deps.document_ir_translation_service.provider.translate(request)
                except (TranslationProviderCallError, SoftTimeLimitExceeded):
                    raise
                except Exception:
                    # 外部异常可夹带正文；在调用边界转成固定安全描述，保留既有失败路径。
                    raise RuntimeError("翻译 Provider 调用失败。") from None
                validated = self.deps.document_ir_translation_service.validator.validate(
                    prepared.source_items, prepared.encoded_batch, result,
                )
                integrity = validated.evidence.bind(binding)
                duration_ms = int((time.perf_counter() - started_at) * 1000)
                if recorder is not None:
                    audit_started = True
                    record_kwargs = {"duration_ms": duration_ms, "integrity": integrity}
                    if table_context_summary is not None:
                        record_kwargs["table_context_summary"] = table_context_summary
                    recorder.record_success(request, result, **record_kwargs)
                    self._record_audit_events(job, recorder, trace_id=trace_id)
                    audit_completed = True
            current = self.deps.job_repository.get_document_job(job.id)
            if current is None or current.retry_count != claimed.generation or current.status != "running" or current.stage != "translating":
                if current is not None and current.status == "canceled" and current.retry_count == claimed.generation:
                    canceled_batch = self.generation.cancel_batch(claimed, trace_id=trace_id)
                    self.deps.lifecycle.settle_cancellation_if_ready(
                        current.id,
                        generation=claimed.generation,
                        completed_source="translation_batch",
                        reason="translation_in_flight_batch_finished_after_cancel",
                        trace_id=trace_id,
                        translation_batch_repository=self.deps.translation_batch_repository,
                    )
                    return canceled_batch
                return self.deps.translation_batch_repository.get_translation_batch(claimed.id)
            current_summary = self.generation.summarize(current)
            if current_summary is not None and current_summary.outcome in {
                "failed", "completed", "canceled", "validating",
            }:
                # Provider 调用已经真实发生，但终态闸门先于结果登记；该响应只能保留审计。
                self.generation.finalize(
                    current.id, generation=claimed.generation, trace_id=trace_id,
                )
                return self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed
            _source_file, current_source_ir = self.planner.read_source(
                current, claimed.source_document_ir_file_id,
            )
            expected_plans = self.planner.build_expected_plans(current, current_source_ir)
            # 写结果 Artifact 前强制同步确认租约归属，避免失守后落盘无主结果对象。
            if not batch_lease.ensure_active(force_renew=True):
                raise TranslationLeaseLostError(
                    "翻译批次租约已失守，已放弃写入结果 Artifact 并静默让出。",
                    provider_called=True,
                )
            try:
                result_file = self.artifacts.register_batch_result(
                    job,
                    batch=claimed,
                    result=result,
                    validated=validated,
                    integrity=integrity,
                    recorder=recorder,
                    publication_provenance=batch_publication_provenance(result=result, integrity=integrity,
                        batch=claimed, profile=translation_profile, term_version=term_version),
                    preserved_source_item_ids=preserved_source_item_ids,
                    chunk_count=chunk_count,
                    table_context_summary=table_context_summary,
                )
            except (RuntimeError, ValueError, FileNotFoundError, OSError) as exc:
                # Provider 已成功且审计已落盘；结果 Artifact 的 I/O 失败不能再次调用 Provider。
                raise TranslationBatchStorageError("翻译批次结果 Artifact 写入失败。") from exc
            try:
                succeeded = self.deps.translation_batch_repository.update_translation_batch_if_current(
                    claimed.id,
                    allowed_statuses={"running"},
                    expected_generation=claimed.generation,
                    expected_attempt_count=claimed.attempt_count,
                    expected_lease_owner=claimed.lease_owner,
                    expected_job_id=claimed.job_id,
                    expected_job_status={"running"},
                    expected_job_stages={"translating"},
                    expected_plans=expected_plans,
                    status="succeeded",
                    result_file_id=result_file.id,
                    ai_call_log_file_ids=recorder_call_log_file_ids(recorder),
                    debug_archive_file_ids=recorder_debug_archive_file_ids(recorder),
                    finish_reason=result.finish_reason,
                    usage=result.usage,
                    response_id=result.response_id,
                    error_code=None,
                    error_message=None,
                    retryable=False,
                    lease_owner=None,
                    leased_at=None,
                    lease_expires_at=None,
                    updated_at=utc_now(),
                )
            except TranslationBatchTreeInvalidError:
                raise
            except (RuntimeError, ValueError, FileNotFoundError, OSError, sqlite3.Error) as exc:
                raise TranslationBatchStorageError("翻译批次状态提交失败。") from exc
            except Exception as exc:
                if not is_metadata_storage_error(exc):
                    raise
                raise TranslationBatchStorageError("翻译批次状态提交失败。") from exc
            if succeeded is None:
                return self.generation.reconcile_atomic_rejection(
                    claimed, generation=claimed.generation, trace_id=trace_id,
                )
            batch_committed_succeeded = succeeded
            batch_lease.mark_finished()
            event_payload = {
                "batch_id": succeeded.id,
                "generation": succeeded.generation,
                "attempt_count": succeeded.attempt_count,
                "item_count": succeeded.item_count,
                "result_file_id": result_file.id,
                "finish_reason": succeeded.finish_reason,
            }
            if table_context_summary is not None:
                event_payload["table_context"] = dict(table_context_summary)
            self.deps.lifecycle.record_event(
                job,
                event_type="translation_batch_succeeded",
                stage="translating",
                message="翻译批次已完成。",
                payload=event_payload,
                trace_id=trace_id,
                duration_ms=duration_ms,
            )
            self.generation.finalize(job.id, generation=succeeded.generation, trace_id=trace_id)
            return succeeded
        except TranslationLeaseLostError:
            if batch_committed_succeeded is not None:
                return batch_committed_succeeded
            logging.getLogger("system").warning(
                "[trace_id=%s job_id=%s batch_id=%s generation=%s attempt_count=%s] "
                "翻译批次租约已失守，已中止后续调用并静默让出执行权。",
                trace_id,
                claimed.job_id,
                claimed.id,
                claimed.generation,
                claimed.attempt_count,
            )
            if recorder is not None and chunk_path_used and not audit_started and recorder_call_log_file_ids(recorder):
                self._record_audit_events(job, recorder, trace_id=trace_id)
            try:
                return self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed
            except Exception:
                return claimed
        except TranslationWorkerShutdownError as exc:
            if batch_committed_succeeded is not None:
                return batch_committed_succeeded
            # 先检查任务是否已被并发取消，避免停机路径跳过取消对账令任务永久停留在 pending_settlement。
            current = self.deps.job_repository.get_document_job(claimed.job_id)
            if current is None or current.retry_count != claimed.generation:
                return self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed
            if current.status == "canceled":
                canceled_batch = self.generation.cancel_batch(claimed, trace_id=trace_id)
                self.deps.lifecycle.settle_cancellation_if_ready(
                    current.id,
                    generation=claimed.generation,
                    completed_source="translation_batch",
                    reason="translation_chunk_aborted",
                    trace_id=trace_id,
                    translation_batch_repository=self.deps.translation_batch_repository,
                )
                return canceled_batch
            # 停机中止独立于用户取消：绝不标为 canceled，未调用 Provider 时无损回退 attempt_count 并释租。
            effective_provider_called = provider_called or exc.provider_called
            if not effective_provider_called:
                released = self.deps.translation_batch_repository.update_translation_batch_if_current(
                    claimed.id,
                    allowed_statuses={"running"},
                    expected_generation=claimed.generation,
                    expected_attempt_count=claimed.attempt_count,
                    expected_lease_owner=claimed.lease_owner,
                    expected_job_id=claimed.job_id,
                    expected_job_status={"running"},
                    expected_job_stages={"translating"},
                    status="pending",
                    attempt_count=max(0, claimed.attempt_count - 1),
                    lease_owner=None,
                    leased_at=None,
                    lease_expires_at=None,
                    dispatched_task_id=None,
                    updated_at=utc_now(),
                )
                return released or self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed
            duration_ms = int((time.perf_counter() - started_at) * 1000)
            if recorder is not None and chunk_path_used and not audit_started and recorder_call_log_file_ids(recorder):
                self._record_audit_events(job, recorder, trace_id=trace_id)
            return self.failures.handle_failure(
                claimed,
                job,
                error=exc,
                recorder=recorder,
                trace_id=trace_id,
                duration_ms=duration_ms,
            )
        except TranslationCanceledError:
            canceled_batch = self.generation.cancel_batch(claimed, trace_id=trace_id)
            self.deps.lifecycle.settle_cancellation_if_ready(
                job.id,
                generation=claimed.generation,
                completed_source="translation_batch",
                reason="translation_chunk_aborted",
                trace_id=trace_id,
                translation_batch_repository=self.deps.translation_batch_repository,
            )
            return canceled_batch
        except TranslationBatchTreeInvalidError:
            # 权威 source/config 与持久化批次树不一致时，不能把它伪装成 Provider 失败。
            current = self.deps.job_repository.get_document_job(claimed.job_id)
            if current is None or current.retry_count != claimed.generation:
                return self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed
            self.deps.lifecycle.mark_failed(
                job,
                failed_stage="translating",
                error_code="translation_batch_tree_invalid",
                error_message="翻译批次计划与当前 source/config 不一致。",
                trace_id=trace_id,
            )
            return self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed
        except TranslationBatchStorageError as exc:
            return self.failures.fail_storage(
                claimed,
                job,
                expected_plans=expected_plans,
                error_message=failure_policy.worker_failure_message(exc),
                trace_id=trace_id,
            )
        except (SoftTimeLimitExceeded, KeyError, ValueError, RuntimeError, FileNotFoundError, OSError) as exc:
            if batch_committed_succeeded is not None:
                return batch_committed_succeeded
            if batch_lease.is_lost() and not isinstance(exc, SoftTimeLimitExceeded):
                logging.getLogger("system").warning(
                    "[trace_id=%s job_id=%s batch_id=%s generation=%s attempt_count=%s error_type=%s] "
                    "翻译批次异常时检测到租约已失守，静默让出以避免覆写新持有者。",
                    trace_id,
                    claimed.job_id,
                    claimed.id,
                    claimed.generation,
                    claimed.attempt_count,
                    type(exc).__name__,
                )
                try:
                    return self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed
                except Exception:
                    return claimed
            if isinstance(exc, SoftTimeLimitExceeded):
                current = self.deps.job_repository.get_document_job(claimed.job_id)
                if current is None or current.retry_count != claimed.generation:
                    return self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed
                if current.status == "canceled":
                    canceled_batch = self.generation.cancel_batch(claimed, trace_id=trace_id)
                    self.deps.lifecycle.settle_cancellation_if_ready(
                        current.id,
                        generation=claimed.generation,
                        completed_source="translation_batch",
                        reason="translation_in_flight_batch_finished_after_cancel",
                        trace_id=trace_id,
                        translation_batch_repository=self.deps.translation_batch_repository,
                    )
                    return canceled_batch
            # 审计自身失败须可见，但 SoftTimeLimitExceeded 仍必须进入 handle_failure 立即释放 900s 租约。
            if audit_started and not audit_completed and not isinstance(exc, SoftTimeLimitExceeded):
                raise
            duration_ms = int((time.perf_counter() - started_at) * 1000)
            if recorder is not None and (provider_called or chunk_path_used) and not audit_started:
                if chunk_path_used:
                    if recorder_call_log_file_ids(recorder):
                        self._record_audit_events(job, recorder, trace_id=trace_id)
                else:
                    integrity = exc.evidence if isinstance(exc, TranslationIntegrityError) else self.deps.document_ir_translation_service.validator.call_failure_evidence(
                        prepared.source_items, prepared.encoded_batch, error_code=translation_batch_error_code(exc),
                    )
                    failure_kwargs = {
                        "error": exc,
                        "duration_ms": duration_ms,
                        "integrity": integrity.bind(binding),
                    }
                    if table_context_summary is not None:
                        failure_kwargs["table_context_summary"] = table_context_summary
                    recorder.record_failure(request, result, **failure_kwargs)
                    self._record_audit_events(job, recorder, trace_id=trace_id)
            try:
                return self.failures.handle_failure(
                    claimed,
                    job,
                    error=exc,
                    recorder=recorder,
                    trace_id=trace_id,
                    duration_ms=duration_ms,
                )
            except TranslationBatchTreeInvalidError:
                current = self.deps.job_repository.get_document_job(claimed.job_id)
                if current is None or current.retry_count != claimed.generation:
                    return self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed
                self.deps.lifecycle.mark_failed(
                    job,
                    failed_stage="translating",
                    error_code="translation_batch_tree_invalid",
                    error_message="翻译批次计划与当前 source/config 不一致。",
                    trace_id=trace_id,
                )
                return self.deps.translation_batch_repository.get_translation_batch(claimed.id) or claimed

    def claim(
        self,
        batch: DocumentJobTranslationBatchRecord,
        *,
        trace_id: str | None,
    ) -> DocumentJobTranslationBatchRecord | None:
        current_job = self.deps.job_repository.get_document_job(batch.job_id)
        if (
            current_job is None
            or current_job.status != "running"
            or current_job.stage != "translating"
            or current_job.retry_count != batch.generation
        ):
            return None
        try:
            summary = self.generation.summarize(current_job)
        except TranslationBatchTreeInvalidError:
            self.deps.lifecycle.mark_failed(
                current_job,
                failed_stage="translating",
                error_code="translation_batch_tree_invalid",
                error_message="翻译批次计划与当前 source/config 不一致。",
                trace_id=trace_id,
            )
            return None
        except (DocumentIRTranslationError, TranslationIntegrityError, FileNotFoundError, OSError, sqlite3.Error, ValueError) as exc:
            self.deps.lifecycle.mark_failed(
                current_job,
                failed_stage="translating",
                error_code="oss_failed" if is_metadata_storage_error(exc) else "translation_failed",
                error_message="翻译批次计划校验失败。",
                trace_id=trace_id,
                formula_protection=exc.formula_protection if isinstance(exc, DocumentIRTranslationError) else None,
                failure_evidence=failure_policy.worker_failure_evidence(exc),
            )
            return None
        if summary is not None and summary.outcome in {"failed", "completed", "canceled", "validating"}:
            self.generation.finalize(
                current_job.id, generation=batch.generation, trace_id=trace_id,
            )
            return None
        try:
            _source_file, source_document_ir = self.planner.read_source(
                current_job, current_job.source_document_ir_file_id,
            )
            expected_plans = self.planner.build_expected_plans(current_job, source_document_ir)
        except TranslationBatchTreeInvalidError:
            self.generation.finalize(
                current_job.id, generation=batch.generation, trace_id=trace_id,
            )
            return None
        except (DocumentIRTranslationError, TranslationIntegrityError, FileNotFoundError, OSError, sqlite3.Error, ValueError) as exc:
            if isinstance(exc, TranslationIntegrityError) and exc.code == "translation_request_budget_exceeded":
                _snapshot_job, installed_batches = self.generation.snapshot(
                    current_job.id, generation=batch.generation,
                )
                failed = self.deps.translation_batch_repository.update_translation_batch_if_current(
                    batch.id,
                    allowed_statuses={"pending", "queued"},
                    expected_generation=batch.generation,
                    expected_attempt_count=batch.attempt_count,
                    expected_lease_owner=batch.lease_owner,
                    expected_job_id=batch.job_id,
                    expected_job_status={"running"},
                    expected_job_stages={"translating"},
                    expected_plans=installed_batches,
                    status="failed",
                    error_code=exc.code,
                    error_message=failure_policy.worker_failure_message(exc),
                    retryable=False,
                    updated_at=utc_now(),
                )
                self.deps.lifecycle.mark_failed(
                    current_job,
                    failed_stage="translating",
                    error_code="translation_failed",
                    error_message=failure_policy.worker_failure_message(exc),
                    trace_id=trace_id,
                )
                return None
            self.deps.lifecycle.mark_failed(
                current_job,
                failed_stage="translating",
                error_code="oss_failed" if is_metadata_storage_error(exc) else "translation_failed",
                error_message="翻译批次计划校验失败。",
                trace_id=trace_id,
                formula_protection=exc.formula_protection if isinstance(exc, DocumentIRTranslationError) else None,
            )
            return None
        now = utc_now()
        lease_owner = f"translation_batch_worker:{uuid4().hex}"
        try:
            claimed = self.deps.translation_batch_repository.claim_translation_batch(
                batch.id,
                expected_generation=batch.generation,
                expected_attempt_count=batch.attempt_count,
                lease_owner=lease_owner,
                leased_at=now,
                lease_expires_at=now + timedelta(seconds=self.deps.settings.translation_provider_batch_lease_seconds),
                provider_call_budget=batch.provider_call_budget,
                expected_plans=expected_plans,
            )
        except TranslationBatchTreeInvalidError:
            self.deps.lifecycle.mark_failed(
                current_job,
                failed_stage="translating",
                error_code="translation_batch_tree_invalid",
                error_message="翻译批次计划与当前 source/config 不一致。",
                trace_id=trace_id,
            )
            return None
        except (FileNotFoundError, OSError, sqlite3.Error) as exc:
            self.deps.lifecycle.mark_failed(
                current_job,
                failed_stage="translating",
                error_code="oss_failed" if is_metadata_storage_error(exc) else "translation_failed",
                error_message="翻译批次计划读取失败。",
                trace_id=trace_id,
            )
            return None
        except Exception as exc:
            if not is_metadata_storage_error(exc):
                raise
            self.deps.lifecycle.mark_failed(
                current_job,
                failed_stage="translating",
                error_code="oss_failed",
                error_message="翻译批次计划读取失败。",
                trace_id=trace_id,
            )
            return None
        if claimed is None:
            self.generation.reconcile_atomic_rejection(
                batch, generation=batch.generation, trace_id=trace_id,
            )
            return None
        job = self.deps.job_repository.get_document_job(batch.job_id)
        if job is not None:
            self.deps.lifecycle.record_event(
                job,
                event_type="translation_batch_running",
                stage="translating",
                message="翻译批次已开始执行。",
                payload={
                    "batch_id": claimed.id,
                    "generation": claimed.generation,
                    "attempt_count": claimed.attempt_count,
                    "page_start": claimed.page_start,
                    "page_end": claimed.page_end,
                    "item_count": claimed.item_count,
                },
                trace_id=trace_id,
            )
        return claimed

    def _mark_translating_started(
        self, job: DocumentJobRecord, *, trace_id: str | None,
    ) -> DocumentJobRecord:
        """源 IR 已落盘后同事务提交翻译阶段与伴随事件。"""

        if job.stage != "ir_converting":
            return job
        translating = self.deps.job_repository.update_document_job_if_current(
            job.id,
            allowed_statuses={"running"},
            allowed_stages={"ir_converting"},
            expected_retry_count=job.retry_count,
            pending_events=lambda updated_job: (
                self.deps.lifecycle.build_event(
                    updated_job,
                    event_type="stage_succeeded",
                    stage="ir_converting",
                    message="源 DocumentIR 转换已完成。",
                    payload={"source_document_ir_file_id": updated_job.source_document_ir_file_id},
                    trace_id=trace_id,
                ),
                self.deps.lifecycle.build_event(
                    updated_job,
                    event_type="stage_started",
                    stage="translating",
                    message="DocumentIR 翻译已开始。",
                    payload={"source_document_ir_file_id": updated_job.source_document_ir_file_id},
                    trace_id=trace_id,
                ),
            ),
            stage="translating",
            progress=max(job.progress, 45),
            updated_at=utc_now(),
        )
        if translating is None:
            return self.deps.job_repository.get_document_job(job.id) or job
        return translating

    def _record_audit_events(
        self,
        job: DocumentJobRecord,
        recorder: TranslationCallAuditRecorder | None,
        *,
        trace_id: str | None,
    ) -> None:
        if recorder is None:
            return
        debug_archive_file_ids = recorder_debug_archive_file_ids(recorder)
        for index, call_log_file_id in enumerate(recorder_call_log_file_ids(recorder)):
            debug_archive_file_id = debug_archive_file_ids[index] if index < len(debug_archive_file_ids) else None
            self.deps.lifecycle.record_event(
                job,
                event_type="ai_call_logged",
                stage="translating",
                message="AI 翻译调用审计记录已保存。",
                payload={
                    "file_id": call_log_file_id,
                    "file_type": "ai_call_log",
                    "debug_archive_file_id": debug_archive_file_id,
                },
                trace_id=trace_id,
            )
        for debug_archive_file_id in debug_archive_file_ids:
            self.deps.lifecycle.record_event(
                job,
                event_type="debug_archive_saved",
                stage="translating",
                message="AI 翻译全文调试归档已保存。",
                payload={
                    "file_id": debug_archive_file_id,
                    "file_type": "ai_debug_archive",
                    "retention_days": max(1, self.deps.settings.translation_debug_archive_retention_days),
                },
                trace_id=trace_id,
            )
