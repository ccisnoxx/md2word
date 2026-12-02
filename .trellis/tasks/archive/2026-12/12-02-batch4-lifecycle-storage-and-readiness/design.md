# 第四批技术设计：任务删除状态机、全历史产物与 S3 物理删除、孤儿对账、取消传播与启动恢复就绪态

## 1. 总体架构与边界红线

```mermaid
flowchart LR
    subgraph D["删除与存储治理（P1-07/08/09 + P2-10）"]
        DP["POST /delete-preview & /delete<br/>可恢复删除状态机 (JSON payload)"] --> ALL["全量文件清单<br/>tenant+company+job_id (+source_file_id)"]
        ALL --> CLS["四类分类<br/>delete / publication_protected / shared / already_deleted"]
        CLS --> PHY["分块物理删除执行器"]
        PHY --> LOC["本地文件删除<br/>+ 悬挂 claim 接管"]
        PHY --> S3D["s3_deletion.py<br/>Head→Delete→Head→Receipt"]
        ORP["orphan_reconciliation.py<br/>6类孤儿扫描与双阶段对账"] --> LOC
        ORP --> S3D
    end
    subgraph C["取消传播与启动就绪（P2-11 + P2-12）"]
        CAN["POST /cancel"] --> QREV["Queue revoke + 取消待跑批次"]
        CAN --> SETT["cancellation_settlement<br/>pending_settlement → settled"]
        CHK["下载/轮询/超长分片<br/>should_cancel 协作中断"] --> SETT
        REC["StartupRecoveryStateTracker<br/>background / blocking / disabled"] --> HR["/health/ready & /health/ops-alerts"]
    end
```

### 必须守住的 5 条核心红线

1. **零 DDL 与完全向后兼容**：所有任务级新状态（`deletion_state`、`deletion_plan`、`cancellation_settlement`）落入 `DocumentJobRecord`（即三后端既有的 JSON `payload` 列），历史无这些字段的记录按确定性规则推导；所有新响应字段均为可选或带安全默认值。
2. **锁/事务内严禁对象或网络 I/O**：遵守 `.trellis/spec/backend/database-guidelines.md`，job 锁与 file 锁内只做纯内存状态校验与元数据 CAS，物理文件删除、S3 `HeadObject`/`DeleteObject`、Celery `revoke` 与外部检查一律在锁外执行。
3. **严格对象定位与发布不可删红线**：物理删除必须使用 `DocumentFileRecord` 记录的精确 `bucket`、`object_key`（及可选 `s3_version_id`），绝不按模板重建路径；任何命中 `is_document_file_protected(file_id)` 的已发布受保护文件与跨任务共享文件绝不允许物理删除。
4. **验证成功才改元数据**：S3 删除必须经“预检 → 删除 → 二次 `HeadObject` 确认缺席”闭环后才允许调用 `finish_document_file_deletion` 将 metadata 置为 `deleted`；二次核验未确认或遇异常时保留 `deletion_claim`、标记 `failed`、`retryable=True`，待续删重试。
5. **诚实外部能力与不误伤活跃流量**：不伪造 MinerU 远端取消（公开文档已确认无此接口）；孤儿对账强制受 `dry_run`、`preview_hash` 与宽限期保护；`/health/live` 恒返 200 不破坏 Compose 探针。

---

## 2. 模块级详细设计

### 2.1 R1 + R2：可恢复删除状态机与全历史产物覆盖（P1-07 / P1-08）

1. **模型扩展（`app/domains/document_jobs/models.py`）**：
   - 新增类型与模型（全部 `extra="forbid"`）：
     - `DocumentJobDeletionState = Literal["active", "delete_requested", "deleting", "delete_failed", "deleted"]`
     - `DocumentJobDeletionItemStatus = Literal["pending", "deleting", "deleted", "already_missing", "kept", "failed"]`
     - `DocumentJobDeletionPlanItem`：`file_id`, `file_type`, `storage_provider`, `object_key`, `expected_checksum`, `version_id`, `action` (`delete`/`keep`), `keep_category` (`already_deleted`/`publication_protected`/`shared_resource`/`unsupported_storage`/`missing_object_key`/`pending_upload`|`None`), `delete_status`, `attempt_count`, `claim_id`, `last_error_code`, `reason`, `s3_receipt`（脱敏字典）。
     - `DocumentJobDeletionPlanRecord`：`plan_id`, `requested_by`, `delete_reason`, `requested_at`, `started_at`, `updated_at`, `completed_at`, `attempt_count`, `last_error_code`, `items: list[DocumentJobDeletionPlanItem]`。
   - `DocumentJobRecord` 新增可选字段：
     - `deletion_state: DocumentJobDeletionState | None = None`
     - `deletion_plan: DocumentJobDeletionPlanRecord | None = None`
   - 统一辅助属性/函数 `effective_deletion_state(job) -> DocumentJobDeletionState`：若 `job.deletion_state` 非空直接返回；否则 `job.deleted_at is not None -> "deleted"`，反之为 `"active"`。
   - 统一隔离判定 `is_job_deleting_or_deleted(job) -> bool`：`effective_deletion_state(job) != "active"`（涵盖 `delete_requested`/`deleting`/`delete_failed`/`deleted`）。
2. **生命周期状态转移（`app/domains/document_jobs/result_state.py` + 三后端 `repository.py`）**：
   - `lifecycle_job` 扩展支持 `action`：
     - `"delete_start"`（兼容原 `"delete"` 调用点语义）：允许 `effective_deletion_state in {"active", "delete_failed"}` 或 `effective_deletion_state == "deleting"` 且超过租约 `deletion_lease_seconds`（默认 300s）；校验终态（`succeeded`/`failed`/`canceled`）且未发布（`delivery_status != "published" and current_publication_id is None`）；将 `deletion_state` 置为 `"deleting"`、`deleted_by=actor_id`、`delete_reason=delete_reason`、`deletion_plan` 更新 `attempt_count + 1` 与 `started_at`，**保持 `deleted_at=None`**；
     - `"delete_progress"`：允许 `deletion_state == "deleting"`，更新持久化 `deletion_plan` 中已完成分块的逐文件状态与 `updated_at`；
     - `"delete_fail"`：允许 `deletion_state == "deleting"`，置 `deletion_state="delete_failed"`、写入失败 `deletion_plan` 与 `last_error_code`，保持 `deleted_at=None`；
     - `"delete_complete"`：允许 `deletion_state == "deleting"`，确认 `deletion_plan` 中无未完成/失败 `action="delete"` 项后，置 `deletion_state="deleted"`、`deleted_at=occurred_at`、`completed_at=occurred_at`。
   - 列表隐藏（`list_query.py` & `infrastructure/persistence/document_job_list_query.py` & `use_cases/queries.py`）：`deleted = is_job_deleting_or_deleted(job)`；`access.ensure_job_not_deleted(job)` 与 `read_model` 所有非删除动作全部使用 `is_job_deleting_or_deleted(job)` 立即禁访。
   - `read_model.delete_disabled_reason(job, user)`：
     - 仅 `admin` 允许；
     - `effective_deletion_state == "deleted"` -> `"文档任务已删除。"`；
     - `effective_deletion_state == "deleting"` 且未超租约 -> `"文档任务正在删除中，请稍后刷新核对进度。"`；
     - `effective_deletion_state == "delete_failed"` 或超租约 `"deleting"` -> 返回 `None`（**允许通过原接口重试**！）；
     - 活跃态或已发布任务沿用既有拒绝原因。
3. **全历史产物收集（`app/domains/document_jobs/use_cases/lifecycle_commands.py`）**：
   - 新增 `_list_all_job_files_for_deletion(job)`：调用 `file_repository.list_document_files()` 过滤 `file.tenant_id == job.tenant_id and file.company_id == job.company_id and (file.job_id == job.id or file.id == job.source_file_id)`，按 `(created_at, id)` 确定性排序。
   - `_delete_keep_decision(job, file)` 严格按优先级判定：
     1. `file.status == "deleted"` -> `("already_deleted", "文件 metadata 已是 deleted。")`
     2. `file_upload_service.is_publication_retained(file)` -> `("publication_protected", "文件已被发布记录永久引用，已保留。")`
     3. `_file_is_shared_with_other_job(job, file)`（排查同租户/公司所有 `effective_deletion_state(other) != "deleted"` 的其他任务，比对 `other.source_file_id == file.id or file.job_id == other.id`）-> `("shared_resource", "文件仍被其他任务引用，已保留。")`
     4. `file.status == "pending_upload"`：仅当属于本任务内部 provisional 产物（`file.job_id == job.id` 且 `metadata.get("document_job_result_protocol") == 1 or metadata.get("word_preview_artifact_protocol") == 1` 或非 `source_pdf`）允许进入 `delete`；独立上传中 `source_pdf` 保持 `("pending_upload", ...)`；
     5. `file.storage_provider == "s3"` 且未开启真实 S3 删除（`not s3_real_delete_active`）-> 若开启 `dry_run` 则标 `keep / s3_dry_run`，否则沿用 `("unsupported_storage", ...)` 并附 S3 contract；开启真实 S3 删除且 `bucket`+`object_key` 齐全则进入 `delete`！
     6. `not file.object_key.strip()` -> `("missing_object_key", ...)`。
   - **分块执行与悬挂预留接管**：
     - `delete_job` 将 `delete_file_ids` 按 `DOCUMENT_JOB_DELETE_CHUNK_SIZE = 50` 分块调用 `file_upload_service.execute_document_job_physical_delete_chunk(...)`（支持传入历史 `claim_id` 续删及超租约 `deletion_claim` 接管），每块执行完更新一次 `delete_progress`；
     - 全部块完成后：若存在任意 `outcome == "failed"` 或未收敛项，提交 `delete_fail`、记录 `job_delete_failed` 事件并返回 `deletion_state="delete_failed"`；否则提交 `delete_complete`、记录 `job_deleted` 事件并返回 `deletion_state="deleted"`、`deleted_at` 非空。
   - **文件仓储悬挂预留接管（`files/repository.py` + 三后端 `files.py`）**：
     - 新增 `reclaim_document_file_deletion(file_id, *, new_claim_id, now, expected_claim_id=None, lease_seconds=300)`：当 `deletion_claim` 不存在、或 `deletion_claim.claim_id == expected_claim_id`、或 `(now - deletion_claim.claimed_at).total_seconds() >= lease_seconds` 且文件仍非 `deleted`、未受发布保护时，原子替换 `deletion_claim` 为 `new_claim_id` 并返回最新记录；否则抛冲突阻止并发双删。

### 2.2 R3：统一幂等 S3 物理删除适配器（P1-09）

1. **新增模块 `app/domains/files/s3_deletion.py`**：
   - `S3DeleteReceipt`（frozen dataclass）：`contract_version="s3-delete-v1"`、`adapter_mode` (`"real" | "dry_run" | "fake"`)、`bucket`、`object_key`、`version_id`、`etag`、`delete_marker: bool`、`provider_request_id: str | None`、`verified_absent: bool`、`outcome` (`"deleted" | "already_missing" | "dry_run_verified" | "dry_run_missing" | "skipped_kill_switch" | "skipped_disabled" | "failed"`)、`error_code: str | None`、`retryable: bool`。
   - `S3ObjectDeleter`：接收 `settings` 与 `client_factory: Callable[[], Any]`（复用 `FileUploadService._s3_client` 以便单测与生产共用同一注入边界）：
     - `evaluate_mode() -> Literal["kill_switch", "disabled", "dry_run", "real"]`；
     - `delete_object_idempotent(*, bucket, object_key, version_id=None, expected_etag=None) -> S3DeleteReceipt`：
       1. 参数强校验（非空 `bucket`/`object_key`，拒绝 `..` 或越界 prefix）；
       2. 门控检查：`kill_switch` / `disabled` 零网络调用直接返回受控 receipt；
       3. `head_object(Bucket=bucket, Key=object_key, **({"VersionId": version_id} if version_id else {}))`：捕获 `ClientError`（404 / `NoSuchKey` / `404 Not Found`）-> `dry_run_missing` 或 `already_missing`（`verified_absent=True`）；若 `expected_etag` 非空且不匹配 -> `failed` (`error_code="s3_etag_mismatch", retryable=False`) 防止误删；
       4. 若模式为 `dry_run`：返回 `dry_run_verified`（不调用 `delete_object`）；
       5. 调用 `delete_object(Bucket=bucket, Key=object_key, **({"VersionId": version_id} if version_id else {}))`，提取 `DeleteMarker`、`VersionId`、`ResponseMetadata.RequestId`；
       6. **二次核验**：再次调用 `head_object(...)`：确认 404/`NoSuchKey`（或对非指定版本 delete marker 返回 405/404 `x-amz-delete-marker`）后置 `verified_absent=True, outcome="deleted"`；若对象仍可访问则置 `verified_absent=False, outcome="failed", error_code="s3_delete_verification_failed", retryable=True`；
       7. 捕获 `botocore.exceptions.ClientError` / `BotoCoreError` / `OSError`：分类脱敏 `error_code`（`s3_access_denied` 不可重试、`s3_throttled`/`s3_service_error`/`s3_network_error` 可重试），绝不泄露密钥/完整 URL。
     - `list_and_abort_stale_multipart_uploads(*, bucket, prefix, older_than: datetime, dry_run: bool, limit: int = 100)`：列出超宽限期未完成 multipart upload，按 `dry_run` 与 `kill_switch` 决定只报或调用 `abort_multipart_upload`。
2. **接入 `FileUploadService`、`cleanup_execution.py`、`cleanup_history.py` 与 `ops/`**：
   - `FileUploadService._delete_retention_object(record, now=now)` 统一分派本地与 S3；S3 仅在 `receipt.outcome in {"deleted", "already_missing"} and receipt.verified_absent` 时才调用 `finish_document_file_deletion` 并写入脱敏 `metadata["s3_delete_receipt"]`！
   - `FileRetentionCleanupRunService`、`lifecycle_commands` 与 `cleanup_history` 如实统计 `s3_delete_executed = any(item.storage_provider == "s3" and item.deleted for item in items)`。
   - `ops/s3_delete_contract.py` 与 `ops/integration_control.py` 移除过时的硬编码 `"real_s3_delete_adapter_not_implemented"`，如实根据配置反映 `adapter_implemented=True`、`adapter_mode` 与剩余运维门控（如 `enabled`/`dry_run`/`kill_switch`/`bucket`）。

### 2.3 R4：Provisional Artifact 与孤儿对账（P2-10）

1. **写路径源头止血（`app/domains/files/service.py`）**：
   - `register_generated_content`：在 `self._write_object(record, content)` 成功而 `self.repository.create_document_file(record)` 失败时，捕获异常，在 `except` 内 best-effort 删除本次刚写的 `record.object_key`（本地 `unlink(missing_ok=True)`；S3 若 `enabled` 则调 `delete_object` 或记录无主对象告警日志），随后原样 `raise` DB 异常。
   - 为 `register_result_candidate` 与预览文件写入轻量 `metadata["artifact_lifecycle"] = "staging"`；普通入库为 `"registered"`；`finish_document_file_deletion` 置为 `"deleted"`。
2. **新增对账服务 `app/domains/files/orphan_reconciliation.py`**：
   - `OrphanReconciliationService(settings, file_repository, job_repository, file_upload_service, publication_store)`；
   - `scan(*, grace_seconds: int | None = None, limit_per_category: int = 200, include_s3_multipart: bool = False) -> OrphanScanReport`：
     - 只读枚举 `file_repository.list_document_files()`、全部任务当前权威指针与发布受保护文件 ID 集合（一次性 O(N) 构造引用集），加上存储根路径/S3 prefix 列表扫描（有界 `max_scan_objects` 防海量扫描超时）；
     - 严格跳过距 `updated_at`/`mtime` 未满 `grace_seconds`（默认 `3600`）的活跃对象；
     - 输出 6 类结构化结果与确定性 `preview_hash`（SHA-256）。
   - `reconcile(*, preview_hash: str, categories: list[OrphanCategory], dry_run: bool = True, max_items: int = 100, actor_id: str, trace_id: str | None) -> OrphanReconcileReport`：
     - 重新扫描并核对 `preview_hash`（不匹配返回 `409 conflict`）；
     - `dry_run=True` 时只返回计划执行项不改任何状态；
     - `dry_run=False` 时仅处理用户显式传入的 `categories`（每次上限 `max_items`）：
       - `stale_pending_upload`：对无物理对象或超宽限期的 `pending_upload`，若存在物理对象先走安全物理删再标 `deleted`，否则标 `expired`；
       - `stale_deletion_claim`：通过 `reclaim_document_file_deletion` 接管超租约预留并完成物理删+收尾；
       - `storage_object_without_metadata`：仅删除归属本应用存储根/prefix 下且二次复查仍无 `DocumentFileRecord` 的无主物理对象（S3 同样遵守三层门控）；
       - `non_authoritative_obsolete`：仅当所属任务已终态、非发布保护、非共享资源且超宽限期时走标准物理删除；
       - `metadata_without_storage_object`：对已确认物理对象缺失且所属任务已终态/非发布保护的记录标 `expired` 或报告（不伪造下载）；
       - `stale_multipart_uploads`：调用 `S3ObjectDeleter.list_and_abort_stale_multipart_uploads(..., dry_run=False)`。
     - 写入 `file_orphan.reconcile` 审计事件（脱敏计数与分类，不写完整本地路径或密钥）。
3. **API 与 CLI 入口**：
   - `app/domains/files/router.py` 新增 Admin-only `POST /api/v1/files/orphans/scan` 与 `POST /api/v1/files/orphans/reconcile`；
   - 新增 `scripts/ops/reconcile_orphan_artifacts.py`（支持 `--dry-run` 默认 / `--execute` / `--categories` / `--grace-seconds` / `--json`）。

### 2.4 R5：取消任务主动传播与取消对账（P2-11）

1. **模型扩展（`app/domains/document_jobs/models.py`）**：
   - `DocumentJobCancellationPropagationAction`：`target` (`"celery_job"`/`"celery_translation_batch"`/`"mineru"`/`"translation_provider"`), `action` (`"revoke"`/`"mark_batch_canceled"`/`"unsupported_by_provider"`), `outcome` (`"requested"`/`"completed"`/`"unsupported"`/`"failed"`), `detail_code: str | None`, `count: int = 1`。
   - `DocumentJobCancellationSettlement`：`state: Literal["pending_settlement", "settled"]`, `external_work_may_continue: bool`, `active_external_providers: list[str]`, `propagation_actions: list[DocumentJobCancellationPropagationAction]`, `requested_at: datetime`, `settled_at: datetime | None = None`, `settlement_reason: str | None = None`。
   - `DocumentJobRecord` 新增 `cancellation_settlement: DocumentJobCancellationSettlement | None = None`（零 DDL）。
2. **主动传播与协作中断**：
   - `DocumentJobTaskQueueProtocol` 与 `DocumentTranslationBatchTaskQueueProtocol` 新增可选 `revoke(task_id: str) -> bool`（`CeleryDocumentJobTaskQueue` / `CeleryDocumentTranslationBatchTaskQueue` 调用 `celery_app.control.revoke(task_id, terminate=False)`，不发危险 `SIGKILL`；`Eager` 队列安全 no-op 返回 `False`）；
   - `lifecycle_commands.cancel_job` 在 CAS 置 `status="canceled"` 后：
     1. 最佳努力撤回 `document-job-{job.id}`；
     2. 查询当前代翻译批次：对未运行的 `pending`/`queued` 批次直接置 `canceled` 并撤回对应队列任务；统计仍在 `running` 的批次数量；
     3. 判断是否有在途外部工作：
        - `job.stage == "parsing" and bool(job.mineru_batch_id)` -> 记录 `mineru` 为 `unsupported_by_provider`（沿用公开文档核查事实）且 `external_work_may_continue=True`；
        - 存在 `running` 翻译批次 -> 记录 `translation_provider` 为 `unsupported_by_provider` 且 `external_work_may_continue=True`；
     4. 写回 `cancellation_settlement`（无在途外部工作时直接 `state="settled"`；存在时 `state="pending_settlement"` 并追加 `job_cancel_external_work_may_continue` 警告事件）。
   - **三处真实协作取消检查点**：
     - `app/clients/mineru_client.py::download_result_zip(..., should_cancel=None)`：每读取一块 chunk 检查 `should_cancel()`，返回 `True` 时关闭响应、删除半成品临时文件并抛受控 `MinerUDownloadCanceledError`；
     - `app/domains/document_jobs/mineru_execution.py`：下载传 `should_cancel=lambda: self._is_job_canceled(job.id)`，轮询循环每次 poll 前后检查取消；捕获 `MinerUDownloadCanceledError` 或检测到取消时收敛 `settle_cancellation(job.id, reason="mineru_polling_or_download_aborted")`；回调忽略路径（`_process_callback_message`）亦推进 `settle_cancellation(job.id, reason="mineru_callback_ignored")`；
     - `app/domains/translation/document_ir_translator.py::execute_single_item_chunked(..., should_cancel=None)` 与 `translation_execution/provider_call.py`：在超长单元各分片之间检查任务是否已取消，已取消即刻抛受控 `TranslationCanceledError` 停止后续分片调用；并在该代再无活跃 `running` 批次时自动调用 `settle_cancellation(job.id, reason="translation_batches_settled")`！
   - **告警**：`health_service.build_ops_alerts()` 扫描 `status == "canceled"` 且 `cancellation_settlement.state == "pending_settlement"` 超过 `cancellation_settlement_alert_after_seconds`（默认 `600s`）的任务，发出受控 `warning` 告警 `canceled_job_external_work_unsettled`。

### 2.5 R6：启动恢复状态机与明确恢复就绪态（P2-12）

1. **新增 `StartupRecoveryStateTracker`（`app/domains/document_jobs/recovery.py`）**：
   - `StartupRecoveryStatus = Literal["not_started", "running", "succeeded", "degraded", "failed", "skipped"]`
   - `StartupRecoverySnapshot`（frozen dataclass）：`status`, `mode`, `ready: bool`, `started_at`, `completed_at`, `duration_ms`, `scanned_jobs`, `eligible_jobs`, `queued_jobs`, `ignored_callback_messages`, `failed_jobs`, `skipped_reason`, `error_code`。
   - `ready` 判定：`status in {"succeeded", "skipped", "degraded"}` 为 `True`；`not_started`、`running`、`failed` 为 `False`。
   - `run_startup_recovery(...)` 内部由 tracker 统一包裹 `mark_running()` → 执行扫描与重投 → `mark_finished(result)` 或在顶层异常时捕获记录脱敏 `error_code=type(exc).__name__` 并 `mark_failed(...)`（绝不成为未捕获后台 Task 异常）。
2. **API 生命周期与配置（`app/core/config.py`、`app/main.py`）**：
   - 新增配置：
     - `startup_recovery_mode: Literal["background", "blocking", "disabled"] = "background"`
     - `startup_recovery_gate_ready: bool = False`
     - `cancellation_settlement_alert_after_seconds: int = Field(default=600, ge=30, le=86400)`
     - `file_deletion_claim_lease_seconds: int = Field(default=300, ge=10, le=86400)`
     - `document_job_deletion_lease_seconds: int = Field(default=300, ge=10, le=86400)`
     - `orphan_reconciliation_grace_seconds: int = Field(default=3600, ge=0, le=2592000)`
   - `app/main.py` `lifespan`：
     - `mode == "disabled"`：tracker 标记 `skipped(skipped_reason="startup_recovery_disabled")`；
     - `mode == "blocking"`：`await asyncio.to_thread(recovery_service.run_startup_recovery, trace_id="startup")`（完成后才进入 `yield` 对外接流量）；
     - `mode == "background"`（默认）：在后台 Task 中运行并持有任务引用 + 捕获取消/异常更新 tracker。
3. **健康检查与告警（`app/services/health_service.py`）**：
   - `build_dependency_checks()` 新增：
     - `startup_recovery_status`: `snapshot.status`
     - `startup_recovery_ready`: `snapshot.ready`
     - `startup_recovery`: `snapshot.to_dict()`
   - 当 `snapshot.status == "degraded"`：写入 `readiness_warnings.append("startup_recovery_degraded")` 并产出 `ops-alerts` warning；
   - 当 `snapshot.status == "failed"`：写入 `readiness_warnings.append("startup_recovery_failed")` 并产出 `ops-alerts` critical/error；若 `startup_recovery_gate_ready=True`，同时加入 `readiness_blockers.append("startup_recovery_failed")`；
   - 当 `startup_recovery_gate_ready=True` 且 `snapshot.status in {"not_started", "running"}`：加入 `readiness_blockers.append("startup_recovery_not_ready")`（在 `p0_document_jobs_required=True` 下同步拦截新建任务返回 503）；
   - `/health/live` 保持恒 200；Worker `recover_mineru_polling_jobs` 复用 `StartupRecoveryStateTracker(mode="worker_polling")` 输出结构化摘要日志。

---

## 3. 版本兼容与紧急回滚开关

| 能力 | 默认行为 | 紧急回滚 / 保护开关（零 DDL） |
|---|---|---|
| 任务删除状态机（P1-07/08） | 全历史文件覆盖 + 失败可断点续删 | 老记录缺 `deletion_state` 按 `deleted_at` 无缝推导 |
| S3 物理删除（P1-09） | 默认关闭（`ENABLED=false`, `DRY_RUN=true`） | `INTEGRATION_S3_DELETION_KILL_SWITCH=true` 秒级熔断 |
| 孤儿对账（P2-10） | 默认 `dry_run=true` + `3600s` 宽限期 | 仅 Admin 手动双阶段触发，无后台自动删 |
| 取消传播与对账（P2-11） | 队列撤回 + 协作中断 + 诚实 `cancellation_settlement` | 老记录 `cancellation_settlement=None` 无缝兼容 |
| 启动恢复就绪态（P2-12） | `background` 模式 + `gate_ready=false` | `STARTUP_RECOVERY_MODE=disabled` 或 `STARTUP_RECOVERY_GATE_READY=false` |
