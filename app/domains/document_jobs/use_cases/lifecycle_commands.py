from __future__ import annotations

# app/domains/document_jobs/use_cases/lifecycle_commands.py: 用例：归档、取消归档、删除预览与删除、取消任务。

import hashlib
import json
from typing import Any


from app.core.errors import ApplicationError
from app.domains.document_jobs.models import (
    DocumentJobCancellationExternalSource,
    DocumentJobCancellationPropagationAction,
    DocumentJobCancellationSettlement,
    DocumentJobDeletionKeepCategory,
    DocumentJobDeletionPlanItem,
    DocumentJobDeletionPlanRecord,
    DocumentJobRecord,
)
from app.domains.document_jobs.preview_evidence import is_preview_storage_error
from app.domains.document_jobs.repository import DocumentJobRepositoryProtocol
from app.domains.document_jobs.use_cases.access import DocumentJobAccess
from app.domains.document_jobs.use_cases.common import (
    DEFAULT_DOCUMENT_JOB_DELETE_REASON,
    DOCUMENT_JOB_FILE_TYPE_ORDER,
    DocumentJobDeletePlan,
    DocumentJobDeletePlanFile,
    SYSTEM_LOGGER,
)
from app.domains.document_jobs.use_cases.events import DocumentJobEventWriter
from app.domains.document_jobs.use_cases.read_model import DocumentJobReadModel
from app.domains.document_jobs.workflow import (
    ARCHIVABLE_DOCUMENT_JOB_STATUSES,
    CANCELABLE_DOCUMENT_JOB_STATUSES,
)
from app.domains.files.models import DocumentFileRecord
from app.domains.resources.models import utc_now
from app.services.auth.models import AuthenticatedUser


class DocumentJobLifecycleCommands:
    """用例：归档、取消归档、删除预览与删除、取消任务。"""

    def __init__(
        self,
        *,
        job_repository: DocumentJobRepositoryProtocol,
        file_upload_service: Any | None,
        events: DocumentJobEventWriter,
        access: DocumentJobAccess,
        read_model: DocumentJobReadModel,
        task_queue: Any | None = None,
        translation_batch_repository: Any | None = None,
        translation_batch_task_queue: Any | None = None,
    ) -> None:
        self.job_repository = job_repository
        self.file_upload_service = file_upload_service
        self.events = events
        self.access = access
        self.read_model = read_model
        self.task_queue = task_queue
        self.translation_batch_repository = translation_batch_repository
        self.translation_batch_task_queue = translation_batch_task_queue

    def archive_job(
        self,
        job_id: str,
        *,
        user: AuthenticatedUser,
        trace_id: str | None,
    ) -> DocumentJobRecord:
        """归档终态 document_job，仅隐藏列表记录，不删除文件或事件。"""

        job = self.access.get_authorized_job(job_id, user=user)
        self.access.ensure_job_not_deleted(job)
        if job.archived_at is not None:
            return self.access.effective_job(job)
        if job.status not in ARCHIVABLE_DOCUMENT_JOB_STATUSES:
            raise ApplicationError("conflict", "只有 succeeded、failed、canceled 终态任务允许归档。")
        now = utc_now()
        archived = self.job_repository.update_document_job_lifecycle_if_current(job.id,
            expected_retry_count=job.retry_count, action="archive", actor_id=user.id, occurred_at=now)
        if archived is None:
            raise ApplicationError("conflict", "任务代次或终态已变化，不能归档旧来源。")
        self.events.record_event(
            archived,
            event_type="job_archived",
            stage=archived.stage,
            level="info",
            message="文档任务已归档并从默认列表隐藏。",
            payload={"archived_by": user.id, "status": archived.status},
            trace_id=trace_id,
        )
        return self.access.effective_job(archived)

    def unarchive_job(
        self,
        job_id: str,
        *,
        user: AuthenticatedUser,
        trace_id: str | None,
    ) -> DocumentJobRecord:
        """恢复误归档 document_job；只更新归档元数据，不触碰文件或状态。"""

        job = self.access.get_authorized_job(job_id, user=user)
        self.access.ensure_job_not_deleted(job)
        if job.archived_at is None:
            return self.access.effective_job(job)
        now = utc_now()
        restored = self.job_repository.update_document_job(
            job.id,
            archived_at=None,
            archived_by=None,
            updated_at=now,
        )
        self.events.record_event(
            restored,
            event_type="job_unarchived",
            stage=restored.stage,
            level="info",
            message="文档任务已取消归档并恢复到默认列表。",
            payload={"restored_by": user.id, "status": restored.status},
            trace_id=trace_id,
        )
        return self.access.effective_job(restored)

    def preview_delete_job(
        self,
        job_id: str,
        *,
        user: AuthenticatedUser,
    ) -> DocumentJobDeletePlan:
        """构建 Admin-only 任务删除计划；不修改任务、文件、事件或审计。"""

        job = self.access.get_authorized_job(job_id, user=user)
        self._ensure_delete_allowed(job, user=user)
        return self._build_delete_plan(job, action_mode="delete_preview")

    def delete_job(
        self,
        job_id: str,
        *,
        user: AuthenticatedUser,
        reason: str | None,
        confirmation: str | None,
        preview_hash: str,
        trace_id: str | None,
    ) -> DocumentJobDeletePlan:
        """按可恢复状态机执行 Admin-only 任务删除：支持全历史产物分块清理与失败后断点续删。"""

        job = self.access.get_authorized_job(job_id, user=user)
        self._ensure_delete_allowed(job, user=user)
        normalized_reason = self.access.normalize_optional_text(reason) or job.delete_reason or DEFAULT_DOCUMENT_JOB_DELETE_REASON
        if confirmation is not None:
            expected_confirmation = self._delete_confirmation_phrase(job)
            if confirmation != expected_confirmation:
                raise ApplicationError(
                    "invalid_request",
                    f"confirmation 必须为 {expected_confirmation}。",
                )
        preview = self._build_delete_plan(job, action_mode="delete_preview")
        if preview.preview_hash != preview_hash:
            raise ApplicationError("conflict", "删除预览已过期，请重新预览后再执行。")

        delete_file_ids = [item.file_id for item in preview.files if item.action == "delete"]
        if delete_file_ids and self.file_upload_service is None:
            raise ApplicationError("service_unavailable", "文件清理服务不可用，无法删除任务文件。")

        now = utc_now()
        all_files_by_id = {file.id: file for file in self._list_all_job_files_for_deletion(job)}
        prior_plan = job.deletion_plan
        prior_items_by_id = {item.file_id: item for item in prior_plan.items} if prior_plan is not None else {}
        plan_items: list[DocumentJobDeletionPlanItem] = []
        claim_ids_by_file_id: dict[str, str] = {}
        allow_pending_upload_file_ids: set[str] = set()
        for plan_file in preview.files:
            record = all_files_by_id.get(plan_file.file_id)
            prior_item = prior_items_by_id.get(plan_file.file_id)
            if prior_item is not None and prior_item.claim_id:
                claim_ids_by_file_id[plan_file.file_id] = prior_item.claim_id
            if record is not None and record.status == "pending_upload" and plan_file.action == "delete":
                allow_pending_upload_file_ids.add(plan_file.file_id)
            raw_version = record.metadata.get("s3_version_id") if record is not None else None
            version_id = raw_version.strip() if isinstance(raw_version, str) and raw_version.strip() else None
            plan_items.append(
                DocumentJobDeletionPlanItem(
                    file_id=plan_file.file_id,
                    file_type=plan_file.file_type,
                    storage_provider=plan_file.storage_provider,
                    object_key=record.object_key if record is not None else None,
                    expected_checksum=record.checksum_sha256 if record is not None else None,
                    version_id=version_id,
                    action=plan_file.action,
                    keep_category=plan_file.keep_category,
                    delete_status="pending" if plan_file.action == "delete" else "kept",
                    attempt_count=prior_item.attempt_count if prior_item is not None else 0,
                    claim_id=prior_item.claim_id if prior_item is not None else (record.deletion_claim if record is not None else None),
                    last_error_code=prior_item.last_error_code if prior_item is not None else None,
                    reason=plan_file.reason,
                    s3_receipt=prior_item.s3_receipt if prior_item is not None else None,
                )
            )

        plan_record = DocumentJobDeletionPlanRecord(
            plan_id=prior_plan.plan_id if prior_plan is not None else f"delplan_{preview.preview_hash[:16]}",
            requested_by=prior_plan.requested_by if prior_plan is not None else user.id,
            delete_reason=normalized_reason,
            requested_at=prior_plan.requested_at if prior_plan is not None else now,
            started_at=now,
            updated_at=now,
            completed_at=None,
            attempt_count=(prior_plan.attempt_count if prior_plan is not None else 0) + 1,
            last_error_code=None,
            items=plan_items,
        )

        # 第一阶段：原子进入 deleting 状态（保持 deleted_at=None，由 is_deleting_or_deleted 立即隔离全部非删除动作）。
        lease_seconds = self.read_model.settings.document_job_deletion_lease_seconds
        try:
            deleting_job = self.job_repository.update_document_job_lifecycle_if_current(
                job.id,
                expected_retry_count=job.retry_count,
                action="delete_start",
                actor_id=user.id,
                occurred_at=now,
                delete_reason=normalized_reason,
                deletion_plan=plan_record,
                deletion_lease_seconds=lease_seconds,
            )
        except Exception as error:
            if not is_preview_storage_error(error):
                raise
            raise ApplicationError(
                "service_unavailable",
                "任务删除状态预留暂不可确认，请先核对原任务状态。",
                reason_code="document_job_deletion_unknown",
            ) from None
        if deleting_job is None:
            raise ApplicationError("conflict", "任务代次、发布或删除状态已变化，未执行文件删除。")

        # 第二阶段：锁外按 50 文件分块执行物理删除并逐块持久化删除进度，突破单批 50 上限。
        executed_by_id: dict[str, DocumentJobDeletePlanFile] = {item.file_id: item for item in preview.files}
        plan_items_by_id: dict[str, DocumentJobDeletionPlanItem] = {item.file_id: item for item in plan_record.items}
        chunk_size = 50
        s3_delete_executed = False
        try:
            for start in range(0, len(delete_file_ids), chunk_size):
                chunk_ids = delete_file_ids[start : start + chunk_size]
                physical_delete = self.file_upload_service.execute_document_job_physical_delete(
                    chunk_ids,
                    claim_ids_by_file_id=claim_ids_by_file_id,
                    allow_pending_upload_file_ids=allow_pending_upload_file_ids,
                    allow_reclaim=True,
                    enforce_batch_limit=False,
                )
                for phys in physical_delete.items:
                    if phys.storage_provider == "s3" and phys.deleted:
                        s3_delete_executed = True
                    executed_by_id[phys.file_id] = self._delete_plan_file_from_physical_item(phys, action="delete")
                    existing_plan_item = plan_items_by_id.get(phys.file_id)
                    if existing_plan_item is not None:
                        plan_items_by_id[phys.file_id] = existing_plan_item.model_copy(
                            update={
                                "delete_status": self._plan_item_status_from_outcome(phys.outcome),
                                "attempt_count": existing_plan_item.attempt_count + 1,
                                "claim_id": phys.claim_id or existing_plan_item.claim_id,
                                "last_error_code": phys.error_code if phys.outcome == "failed" else None,
                                "reason": phys.reason,
                                "s3_receipt": phys.s3_receipt.to_dict() if phys.s3_receipt is not None else existing_plan_item.s3_receipt,
                            }
                        )
                progress_now = utc_now()
                plan_record = plan_record.model_copy(
                    update={
                        "updated_at": progress_now,
                        "items": [plan_items_by_id[item.file_id] for item in plan_record.items],
                    }
                )
                self.job_repository.update_document_job_lifecycle_if_current(
                    deleting_job.id,
                    expected_retry_count=deleting_job.retry_count,
                    action="delete_progress",
                    actor_id=user.id,
                    occurred_at=progress_now,
                    delete_reason=normalized_reason,
                    deletion_plan=plan_record,
                    deletion_lease_seconds=lease_seconds,
                )
        except Exception as error:
            fail_now = utc_now()
            error_code = type(error).__name__
            plan_record = plan_record.model_copy(
                update={
                    "updated_at": fail_now,
                    "last_error_code": error_code,
                    "items": [plan_items_by_id[item.file_id] for item in plan_record.items],
                }
            )
            SYSTEM_LOGGER.error(
                "任务删除执行异常，已收敛为 delete_failed 等待续删 job_id=%s generation=%s trace_id=%s exception_type=%s",
                deleting_job.id,
                deleting_job.retry_count,
                trace_id,
                error_code,
            )
            try:
                failed_job = self.job_repository.update_document_job_lifecycle_if_current(
                    deleting_job.id,
                    expected_retry_count=deleting_job.retry_count,
                    action="delete_fail",
                    actor_id=user.id,
                    occurred_at=fail_now,
                    delete_reason=normalized_reason,
                    deletion_plan=plan_record,
                    deletion_lease_seconds=lease_seconds,
                )
                if failed_job is not None:
                    self.events.record_event(
                        failed_job,
                        event_type="job_delete_failed",
                        stage=failed_job.stage,
                        level="error",
                        message="文档任务物理删除中途异常，已收敛为 delete_failed，管理员可经原删除接口重试。",
                        payload={
                            "deleted_by": user.id,
                            "attempt_count": plan_record.attempt_count,
                            "error_code": error_code,
                        },
                        trace_id=trace_id,
                    )
            except Exception:
                pass
            raise

        executed_files = [executed_by_id[item.file_id] for item in preview.files]
        unresolved_items = [
            item
            for item in executed_files
            if item.action == "delete"
            and item.outcome not in {"deleted", "already_missing", "skipped_already_deleted"}
        ]
        finish_now = utc_now()
        if unresolved_items:
            first_error = next((item.error_code or item.outcome for item in unresolved_items), "physical_delete_incomplete")
            plan_record = plan_record.model_copy(
                update={
                    "updated_at": finish_now,
                    "last_error_code": first_error,
                    "items": [plan_items_by_id[item.file_id] for item in plan_record.items],
                }
            )
            failed_job = self.job_repository.update_document_job_lifecycle_if_current(
                deleting_job.id,
                expected_retry_count=deleting_job.retry_count,
                action="delete_fail",
                actor_id=user.id,
                occurred_at=finish_now,
                delete_reason=normalized_reason,
                deletion_plan=plan_record,
                deletion_lease_seconds=lease_seconds,
            ) or deleting_job
            self.events.record_event(
                failed_job,
                event_type="job_delete_failed",
                stage=failed_job.stage,
                level="warning",
                message="文档任务部分文件物理删除失败，已进入 delete_failed 状态，可通过原删除接口重试剩余文件。",
                payload={
                    "deleted_by": user.id,
                    "attempt_count": plan_record.attempt_count,
                    "unresolved_count": len(unresolved_items),
                    "last_error_code": first_error,
                    "files": self._delete_plan_totals(executed_files),
                },
                trace_id=trace_id,
            )
            return self._build_delete_plan(
                self.access.effective_job(failed_job),
                action_mode="delete_execute",
                files=executed_files,
                physical_delete_executed=bool(delete_file_ids),
                metadata_mutated=True,
                audit_events_written=True,
                s3_delete_executed=s3_delete_executed,
                preview_hash=preview.preview_hash,
            )

        plan_record = plan_record.model_copy(
            update={
                "updated_at": finish_now,
                "completed_at": finish_now,
                "last_error_code": None,
                "items": [plan_items_by_id[item.file_id] for item in plan_record.items],
            }
        )
        completed_job = self.job_repository.update_document_job_lifecycle_if_current(
            deleting_job.id,
            expected_retry_count=deleting_job.retry_count,
            action="delete_complete",
            actor_id=user.id,
            occurred_at=finish_now,
            delete_reason=normalized_reason,
            deletion_plan=plan_record,
            deletion_lease_seconds=lease_seconds,
        ) or deleting_job
        self.events.record_event(
            completed_job,
            event_type="job_deleted",
            stage=completed_job.stage,
            level="info",
            message="文档任务已删除，任务 metadata、事件和审计证据已保留。",
            payload={
                "deleted_by": user.id,
                "delete_reason_length": len(normalized_reason),
                "attempt_count": plan_record.attempt_count,
                "s3_delete_executed": s3_delete_executed,
                "files": self._delete_plan_totals(executed_files),
            },
            trace_id=trace_id,
        )
        return self._build_delete_plan(
            self.access.effective_job(completed_job),
            action_mode="delete_execute",
            files=executed_files,
            physical_delete_executed=bool(delete_file_ids),
            metadata_mutated=True,
            audit_events_written=True,
            s3_delete_executed=s3_delete_executed,
            preview_hash=preview.preview_hash,
        )

    def cancel_job(
        self,
        job_id: str,
        *,
        user: AuthenticatedUser,
        trace_id: str | None,
    ) -> DocumentJobRecord:
        """把未终态 document_job 标记为 canceled，保留所有文件和事件。"""

        job = self.access.get_authorized_job(job_id, user=user)
        self.access.ensure_job_not_deleted(job)
        if job.archived_at is not None:
            raise ApplicationError("conflict", "已归档文档任务不允许取消。")
        if job.status not in CANCELABLE_DOCUMENT_JOB_STATUSES:
            raise ApplicationError("conflict", "只有 pending、queued、running 任务允许取消。")
        now = utc_now()
        canceled = self.job_repository.update_document_job_if_current(
            job.id,
            allowed_statuses=CANCELABLE_DOCUMENT_JOB_STATUSES,
            allowed_stages={
                "uploaded", "parsing", "parsed", "ir_converting", "translating",
                "translation_validating", "rendering", "quality_checking", "uploading",
            },
            expected_retry_count=job.retry_count,
            status="canceled",
            stage="canceled",
            canceled_at=now,
            updated_at=now,
        )
        if canceled is None:
            latest = self.job_repository.get_document_job(job.id) or job
            raise ApplicationError(
                "conflict",
                f"任务状态已变化，无法取消: status={latest.status} stage={latest.stage}",
            )
        settlement = self._propagate_cancellation(job=job, canceled=canceled, now=now)
        canceled = self.job_repository.update_document_job(
            canceled.id,
            cancellation_settlement=settlement,
            updated_at=utc_now(),
        )
        self.events.record_event(
            canceled,
            event_type="job_canceled",
            stage="canceled",
            level="info",
            message="文档任务已取消，文件和事件记录已保留。",
            payload={
                "canceled_by": user.id,
                "previous_status": job.status,
                "previous_stage": job.stage,
                "cancellation_settlement_state": settlement.state,
                "external_work_may_continue": settlement.external_work_may_continue,
                "pending_external_sources": list(settlement.pending_external_sources),
            },
            trace_id=trace_id,
        )
        if settlement.external_work_may_continue:
            self.events.record_event(
                canceled,
                event_type="job_cancel_external_work_may_continue",
                stage="canceled",
                level="warning",
                message="任务已标记为取消，但上游外部解析或在途翻译请求可能仍在继续，系统将在下一次检查点或回调到达时自动忽略并完成对账。",
                payload={
                    "pending_external_sources": list(settlement.pending_external_sources),
                    "propagation_action_count": len(settlement.propagation_actions),
                },
                trace_id=trace_id,
            )
        else:
            self.events.record_event(
                canceled,
                event_type="job_cancellation_settled",
                stage="canceled",
                level="info",
                message="任务取消对账已完成，当前无在途外部解析或翻译工作。",
                payload={
                    "settlement_reason": settlement.settlement_reason or "no_in_flight_external_work",
                    "propagation_action_count": len(settlement.propagation_actions),
                },
                trace_id=trace_id,
            )
        return canceled

    def _propagate_cancellation(
        self,
        *,
        job: DocumentJobRecord,
        canceled: DocumentJobRecord,
        now,
    ) -> DocumentJobCancellationSettlement:
        """向排队任务、未启动翻译批次传播取消，并诚实登记仍在途的外部工作对账需求。"""

        actions: list[DocumentJobCancellationPropagationAction] = []
        pending_sources: list[DocumentJobCancellationExternalSource] = []

        # 1. 尝试软撤回尚未消费的队列任务（不粗暴 terminate Worker 进程）；历史记录无 dispatched_task_id 时回退旧静态 ID。
        revoke_fn = getattr(self.task_queue, "revoke", None)
        if callable(revoke_fn):
            queue_task_id = canceled.dispatched_task_id or job.dispatched_task_id or f"document-job-{job.id}"
            revoked = bool(revoke_fn(queue_task_id))
            actions.append(
                DocumentJobCancellationPropagationAction(
                    target_type="job_queue",
                    target_id=queue_task_id,
                    outcome="revoked" if revoked else "not_applicable",
                    detail="已发送队列软撤回指令。" if revoked else "当前队列实现无待撤回的异步排队任务。",
                )
            )

        # 2. 取消本代全部 pending/queued 翻译批次并撤回其队列任务；识别在途 running 批次。
        if self.translation_batch_repository is not None:
            batch_revoke_fn = getattr(self.translation_batch_task_queue, "revoke", None)
            batches = [
                batch
                for batch in self.translation_batch_repository.list_translation_batches(job.id)
                if batch.generation == job.retry_count
            ]
            has_running_batch = False
            for batch in batches:
                if batch.status in {"pending", "queued"}:
                    updated_batch = self.translation_batch_repository.update_translation_batch_if_current(
                        batch.id,
                        allowed_statuses={"pending", "queued"},
                        expected_generation=batch.generation,
                        expected_attempt_count=batch.attempt_count,
                        expected_lease_owner=batch.lease_owner,
                        expected_job_id=batch.job_id,
                        status="canceled",
                        lease_owner=None,
                        leased_at=None,
                        lease_expires_at=None,
                        updated_at=now,
                    )
                    if callable(batch_revoke_fn):
                        batch_task_id = batch.dispatched_task_id or f"document-translation-batch-{batch.id}"
                        batch_revoke_fn(batch_task_id)
                    actions.append(
                        DocumentJobCancellationPropagationAction(
                            target_type="translation_batch",
                            target_id=batch.id,
                            outcome="canceled" if updated_batch is not None else "cooperative_abort_scheduled",
                            detail="已取消尚未启动的翻译批次。" if updated_batch is not None else "批次可能刚刚启动，将在执行检查点收敛。",
                        )
                    )
                    if updated_batch is None:
                        has_running_batch = True
                elif batch.status == "running":
                    has_running_batch = True
                    actions.append(
                        DocumentJobCancellationPropagationAction(
                            target_type="translation_batch",
                            target_id=batch.id,
                            outcome="cooperative_abort_scheduled",
                            detail="翻译批次已在途调用模型，将在下一次分片检查点或请求返回后丢弃结果并完成对账。",
                        )
                    )
            if has_running_batch:
                pending_sources.append("translation_batch")

        # 3. 诚实处理 MinerU 在途解析：按公开文档不支持远端取消，不伪造上游 cancel 调用。
        if job.status == "running" and job.stage == "parsing" and job.mineru_batch_id and not job.mineru_raw_result_file_id:
            pending_sources.append("mineru_parse")
            actions.append(
                DocumentJobCancellationPropagationAction(
                    target_type="mineru_provider",
                    target_id=job.mineru_batch_id,
                    outcome="unsupported_by_provider",
                    detail="MinerU 公开接口不支持远端取消；后续轮询、流式下载或回调到达时将协作中止/忽略并完成对账。",
                )
            )

        if pending_sources:
            return DocumentJobCancellationSettlement(
                state="pending_settlement",
                external_work_may_continue=True,
                requested_at=now,
                settled_at=None,
                settlement_reason=None,
                pending_external_sources=pending_sources,
                propagation_actions=actions,
            )
        return DocumentJobCancellationSettlement(
            state="settled",
            external_work_may_continue=False,
            requested_at=now,
            settled_at=now,
            settlement_reason="no_in_flight_external_work",
            pending_external_sources=[],
            propagation_actions=actions,
        )

    def _ensure_delete_allowed(self, job: DocumentJobRecord, *, user: AuthenticatedUser) -> None:
        reason = self.read_model.delete_disabled_reason(job, user=user)
        if reason is not None:
            if user.role != "admin":
                raise ApplicationError("forbidden", reason)
            raise ApplicationError("conflict", reason)

    def _build_delete_plan(
        self,
        job: DocumentJobRecord,
        *,
        action_mode: str,
        files: list[DocumentJobDeletePlanFile] | None = None,
        physical_delete_executed: bool = False,
        metadata_mutated: bool = False,
        audit_events_written: bool = False,
        s3_delete_executed: bool = False,
        preview_hash: str | None = None,
    ) -> DocumentJobDeletePlan:
        plan_files = files if files is not None else self._build_delete_plan_files(job)
        return DocumentJobDeletePlan(
            job=job,
            action_mode=action_mode,
            confirmation_phrase=self._delete_confirmation_phrase(job),
            preview_hash=preview_hash or self._delete_preview_hash(job, plan_files),
            totals=self._delete_plan_totals(plan_files),
            files=plan_files,
            safety={
                "physical_delete_executed": physical_delete_executed,
                "metadata_mutated": metadata_mutated,
                "audit_events_written": audit_events_written,
                "s3_delete_executed": s3_delete_executed,
                "deleted_job_metadata_retained": True,
            },
        )

    def _list_all_job_files_for_deletion(self, job: DocumentJobRecord) -> list[DocumentFileRecord]:
        """按 tenant_id + company_id + job_id（含关联 source_file_id）精准枚举历史产物，绝不复用下载视图。"""

        job_files_loader = getattr(self.access.file_repository, "list_document_files_for_job", None)
        if callable(job_files_loader):
            include_file_ids = (job.source_file_id,) if job.source_file_id else ()
            raw_files = job_files_loader(job.id, include_file_ids=include_file_ids)
        else:
            raw_files = self.access.file_repository.list_document_files()
        matched = [
            file
            for file in raw_files
            if file.tenant_id == job.tenant_id
            and file.company_id == job.company_id
            and (file.job_id == job.id or file.id == job.source_file_id)
        ]
        return sorted(
            matched,
            key=lambda file: (
                DOCUMENT_JOB_FILE_TYPE_ORDER.get(file.file_type, 100),
                file.created_at,
                file.id,
            ),
        )

    def _build_delete_plan_files(self, job: DocumentJobRecord) -> list[DocumentJobDeletePlanFile]:
        files = self._list_all_job_files_for_deletion(job)
        non_deleted = [file for file in files if file.status != "deleted"]
        protected_ids = self._batch_publication_protected_ids(non_deleted)
        shared_ids = self._batch_shared_file_ids(job, non_deleted, protected_ids=protected_ids)
        return [
            self._build_delete_plan_file(job, file, protected_ids=protected_ids, shared_ids=shared_ids)
            for file in files
        ]

    def _batch_publication_protected_ids(self, files: list[DocumentFileRecord]) -> set[str] | None:
        if not files:
            return set()
        from app.domains.files.result_registration import use_batch_lookup, use_batch_protected_lookup

        if self.file_upload_service is not None:
            if use_batch_lookup(
                self.file_upload_service,
                single_method="is_publication_retained",
                batch_method="list_publication_retained_file_ids",
            ):
                return set(self.file_upload_service.list_publication_retained_file_ids(files))
            return None
        if use_batch_protected_lookup(self.access.file_repository):
            return set(self.access.file_repository.list_protected_file_ids([file.id for file in files]))
        return None

    def _batch_shared_file_ids(
        self,
        job: DocumentJobRecord,
        files: list[DocumentFileRecord],
        *,
        protected_ids: set[str] | None,
    ) -> set[str] | None:
        shared_loader = getattr(self.job_repository, "find_shared_document_file_ids", None)
        if not callable(shared_loader):
            return None
        candidates = [
            file
            for file in files
            if protected_ids is None or file.id not in protected_ids
        ]
        if not candidates:
            return set()
        return set(shared_loader(candidates, exclude_job_id=job.id))

    def _build_delete_plan_file(
        self,
        job: DocumentJobRecord,
        file: DocumentFileRecord,
        *,
        protected_ids: set[str] | None = None,
        shared_ids: set[str] | None = None,
    ) -> DocumentJobDeletePlanFile:
        keep_decision = self._delete_keep_decision(job, file, protected_ids=protected_ids, shared_ids=shared_ids)
        if keep_decision is not None:
            keep_category, keep_reason = keep_decision
            return DocumentJobDeletePlanFile(
                file_id=file.id,
                file_type=file.file_type,
                storage_provider=file.storage_provider,
                status_before=file.status,
                status_after=file.status,
                size_bytes=file.size_bytes,
                action="keep",
                outcome="kept",
                reason=keep_reason,
                s3_delete_contract=self._delete_s3_contract_summary(file),
                keep_category=keep_category,
            )
        return DocumentJobDeletePlanFile(
            file_id=file.id,
            file_type=file.file_type,
            storage_provider=file.storage_provider,
            status_before=file.status,
            status_after=file.status,
            size_bytes=file.size_bytes,
            action="delete",
            outcome="deletable",
            reason="任务删除将清理该文件。",
            s3_delete_contract=self._delete_s3_contract_summary(file),
        )

    def _delete_keep_decision(
        self,
        job: DocumentJobRecord,
        file: DocumentFileRecord,
        *,
        protected_ids: set[str] | None = None,
        shared_ids: set[str] | None = None,
    ) -> tuple[DocumentJobDeletionKeepCategory, str] | None:
        if file.status == "deleted":
            return "already_deleted", "文件 metadata 已是 deleted。"
        is_protected = (
            file.id in protected_ids
            if protected_ids is not None
            else self._is_publication_protected(file)
        )
        if is_protected:
            return "publication_protected", "文件已被发布记录永久引用，已保留。"
        is_shared = (
            file.id in shared_ids
            if shared_ids is not None
            else self._file_is_shared_with_other_job(job, file)
        )
        if is_shared:
            return "shared_resource", "文件仍被其他任务引用，已保留。"
        if file.status == "pending_upload":
            # 终态任务专属的内部 provisional 候选（DOCX 候选、预览候选等）允许随任务一并清理，
            # 独立上传中的 source_pdf 保持保留以免误伤未完成上传。
            if not (file.job_id == job.id and file.file_type != "source_pdf"):
                return "pending_upload", "文件仍处于 pending_upload，未执行物理删除。"
        if file.storage_provider in {"local_file", "local_object"}:
            if not file.object_key.strip():
                return "missing_object_key", "文件缺少 object_key，不能物理删除。"
            return None
        if file.storage_provider == "s3":
            s3_mode = self.file_upload_service.s3_deletion_mode() if self.file_upload_service is not None else "disabled"
            if s3_mode == "kill_switch":
                return "s3_kill_switch", "S3 删除熔断开关已启用，已保留该对象。"
            if s3_mode == "disabled":
                return "unsupported_storage", "暂不支持物理删除 storage_provider=s3。"
            if s3_mode == "dry_run":
                return "s3_dry_run", "S3 删除处于 dry-run 演练模式，未执行物理删除。"
            if not file.bucket.strip() or not file.object_key.strip():
                return "missing_object_key", "S3 文件缺少 bucket 或 object_key，不能物理删除。"
            return None
        return "unsupported_storage", f"暂不支持物理删除 storage_provider={file.storage_provider}。"

    def _is_publication_protected(self, file: DocumentFileRecord) -> bool:
        if self.file_upload_service is not None and hasattr(self.file_upload_service, "is_publication_retained"):
            return bool(self.file_upload_service.is_publication_retained(file))
        return bool(self.access.file_repository.is_document_file_protected(file.id))

    def _file_is_shared_with_other_job(self, job: DocumentJobRecord, file: DocumentFileRecord) -> bool:
        shared_loader = getattr(self.job_repository, "find_shared_document_file_ids", None)
        if callable(shared_loader):
            return file.id in shared_loader([file], exclude_job_id=job.id)
        for other_job in self.job_repository.list_document_jobs():
            if other_job.id == job.id or other_job.effective_deletion_state == "deleted":
                continue
            if self.access.file_belongs_to_job(other_job, file):
                return True
        return False

    @staticmethod
    def _plan_item_status_from_outcome(outcome: str) -> str:
        if outcome == "deleted":
            return "deleted"
        if outcome in {"already_missing", "skipped_already_deleted"}:
            return "already_missing"
        if outcome == "failed" or outcome == "skipped_deletion_reserved":
            return "failed"
        if outcome.startswith("skipped_") or outcome == "kept":
            return "kept"
        return "pending"

    def _delete_plan_file_from_physical_item(
        self,
        item: Any,
        *,
        action: str,
    ) -> DocumentJobDeletePlanFile:
        s3_contract = item.s3_delete_contract.to_dict() if item.s3_delete_contract is not None else None
        return DocumentJobDeletePlanFile(
            file_id=item.file_id,
            file_type=item.file_type,
            storage_provider=item.storage_provider,
            status_before=item.status_before,
            status_after=item.status_after,
            size_bytes=item.size_bytes,
            action=action,
            outcome=item.outcome,
            reason=item.reason,
            deleted=item.deleted,
            metadata_updated=item.metadata_updated,
            s3_delete_contract=s3_contract,
            error_code=getattr(item, "error_code", None),
        )

    def _delete_s3_contract_summary(self, file: DocumentFileRecord) -> dict[str, Any] | None:
        if file.storage_provider != "s3":
            return None
        if self.file_upload_service is not None and hasattr(self.file_upload_service, "_build_s3_delete_contract"):
            contract = self.file_upload_service._build_s3_delete_contract(file)
            if contract is not None:
                return contract.to_dict()
        return {
            "contract_version": "s3-delete-fake-v1",
            "adapter_mode": "fake",
            "target_exact": bool(file.bucket.strip() and file.object_key.strip()),
            "expected_outcome": "fake_skipped",
            "safety": {
                "real_s3_delete_executed": False,
                "fake_s3_delete_executed": True,
                "metadata_mutated": False,
                "audit_events_written": False,
                "requires_future_real_adapter": False,
            },
        }

    def _delete_plan_totals(self, files: list[DocumentJobDeletePlanFile]) -> dict[str, int]:
        return {
            "files": len(files),
            "delete": sum(1 for item in files if item.action == "delete"),
            "keep": sum(1 for item in files if item.action == "keep"),
            "deleted": sum(1 for item in files if item.deleted),
            "skipped": sum(1 for item in files if item.outcome.startswith("skipped_") or item.outcome == "kept"),
            "failed": sum(1 for item in files if item.outcome == "failed"),
            "metadata_updated": sum(1 for item in files if item.metadata_updated),
        }

    def _delete_preview_hash(self, job: DocumentJobRecord, files: list[DocumentJobDeletePlanFile]) -> str:
        payload = {
            "job_id": job.id,
            "updated_at": job.updated_at.isoformat(),
            "confirmation_phrase": self._delete_confirmation_phrase(job),
            "files": [item.to_response_dict() for item in files],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()

    def _delete_confirmation_phrase(self, job: DocumentJobRecord) -> str:
        return f"DELETE {job.id}"
