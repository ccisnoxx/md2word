# 第四批实施计划：任务删除状态机、全历史产物与 S3 物理删除、孤儿对账、取消传播与启动恢复就绪态（P1-07 / P1-08 / P1-09 / P2-10 / P2-11 / P2-12）

## 1. 变更边界声明（`trellis-before-dev`）

- **最小行为差距**：
  1. `delete_job` 先写死 `deleted_at` 后删文件，且受 50 文件批限约束，失败后任务被锁死不可重试；单文件悬挂 `deletion_claim` 永久卡在 `skipped_deletion_reserved`；
  2. `_build_delete_plan_files` 误复用下载视图 `list_files_for_job`，遗漏 `image_asset`/`quality_report`/`translation_batch_result` 与旧代/落选/降级前历史产物，且预览阶段未前置检查发布保护；
  3. S3 物理删除仅实现 fake 跳过合同，缺乏幂等 `HeadObject → DeleteObject/VersionId → HeadObject` 验证闭环、`S3DeleteReceipt` 与 Multipart Upload 中止；
  4. `register_generated_content` 先写对象后写 DB 失败会留无主物理对象，且全仓缺少 provisional artifact 与孤儿产物扫描/对账服务；
  5. `cancel_job` 不撤回排队任务、不取消待跑翻译批次、不在流式下载与超长分片翻译中协作中断，且不区分“外部工作可能仍在继续”与“取消已对账完成”；
  6. API 启动恢复为无状态 fire-and-forget 后台任务，`/health/ready` 与 `/health/ops-alerts` 无法观测恢复进度、降级或失败。
- **真实所有权位置**：
  - 删除状态机与全历史产物清单：`app/domains/document_jobs/{models,result_state,repository,list_query,router}.py`、`app/infrastructure/persistence/{file,sqlite,mysql}/{document_jobs,files}.py`、`app/domains/document_jobs/use_cases/{lifecycle_commands,read_model,access,queries}.py`、`app/domains/document_jobs/{schemas,views}/jobs.py`、`app/domains/document_jobs/http_responses.py`；
  - S3 物理删除闭环：`app/domains/files/{s3_deletion,service,cleanup_execution,cleanup_history,models}.py`、`app/domains/ops/{s3_delete_contract,integration_control}.py`、`app/core/config.py`；
  - Provisional Artifact 与孤儿对账：`app/domains/files/{orphan_reconciliation,service,router}.py`、`scripts/ops/reconcile_orphan_artifacts.py`；
  - 取消传播与对账：`app/domains/document_jobs/{models,execution,mineru_execution}.py`、`app/domains/document_jobs/use_cases/lifecycle_commands.py`、`app/domains/document_jobs/translation_execution/{provider_call,generation}.py`、`app/clients/mineru_client.py`、`app/domains/translation/document_ir_translator.py`、`app/services/health_service.py`；
  - 启动恢复就绪态：`app/core/config.py`、`app/domains/document_jobs/recovery.py`、`app/main.py`、`app/services/health_service.py`、`app/workers/document_tasks.py`；
  - 前端适配：`frontend/src/api/{types,documentJobs,files,health}.ts`、`frontend/src/features/job-detail/useJobDetailActions.ts`、`frontend/src/pages/{JobDetailPage,FileRetentionPage,SystemStatusPage}.vue`。
- **明确不做**：
  - 不实施第五批（P2-09 语料巡检扩建）；
  - 不新增 `.github/workflows`、GitHub Actions 或分支保护；
  - 不做任何 SQLite / MySQL DDL 迁移；
  - 不伪造 MinerU 远端取消调用。

---

## 2. 有序实施清单

> 按依赖从“S3 删除与文件预留底层能力 → 任务删除状态机与全历史清单 → 孤儿产物扫描对账 → 取消传播与对账 → 启动恢复就绪态 → OpenAPI/前端/文档/Spec”分 Phase A → F 推进；每阶段完成后即运行该阶段定向单测确认绿灯。

### Phase A：S3 幂等物理删除适配器与文件悬挂预留接管（P1-09 + P1-07 底层基础）

- [x] **A1**：`app/core/config.py` 与 `app/domains/files/s3_deletion.py`
  - 新增 `file_deletion_claim_lease_seconds`、`document_job_deletion_lease_seconds`、`orphan_reconciliation_grace_seconds`、`cancellation_settlement_alert_after_seconds`、`startup_recovery_mode`、`startup_recovery_gate_ready` 等强校验配置；
  - 实现 `S3DeleteReceipt` 与 `S3ObjectDeleter`（三层门控 `kill_switch`/`enabled`/`dry_run`、`HeadObject` 预检与 ETag 检查、`DeleteObject`/`VersionId`、二次 `HeadObject` 缺失核验、脱敏错误分类、以及超宽限期 `list_and_abort_stale_multipart_uploads`）。
- [x] **A2**：文件仓储悬挂预留接管与 `FileUploadService` 统一删除分派（`app/domains/files/{repository,service,cleanup_execution,cleanup_history}.py` + 三后端 `infrastructure/persistence/{file,sqlite,mysql}/files.py`）
  - 三后端实现 `reclaim_document_file_deletion(file_id, *, new_claim_id, now, expected_claim_id=None, lease_seconds=300)`（保持锁内零对象 I/O）；
  - `FileUploadService` 统一接入 `S3ObjectDeleter`（仅二次核验确认缺席后才 `finish_document_file_deletion` 并写脱敏 `s3_delete_receipt`），提供分块任务级物理删除入口（不受手工 retention 50 条批限一刀切拦截）；
  - 同步更新 `ops/s3_delete_contract.py`、`ops/integration_control.py`、`cleanup_history.py` 如实反映真实 S3 删除适配器与 `s3_delete_executed`。
- [x] **A3**：新增定向测试 `tests/test_s3_physical_deletion.py`（覆盖 mock `boto3` 正常删+二次核验、版本化对象、幂等 `already_missing`、二次核验失败不改 `deleted`、ETag 不符拒绝、`dry_run`、`kill_switch`、Multipart 中止、以及默认关闭兼容既有 `test_s3_file_upload` / `test_artifact_retention`）。

### Phase B：任务删除可恢复状态机与全历史产物全覆盖（P1-07 + P1-08）

- [x] **B1**：删除状态机模型与持久化（`models.py`、`result_state.py`、`repository.py` + 三后端 `document_jobs.py`、`list_query.py`、`infrastructure/persistence/document_job_list_query.py`）
  - `DocumentJobRecord` 新增 `deletion_state` 与 `deletion_plan`（零 DDL，存 JSON `payload`）及 `effective_deletion_state` / `is_job_deleting_or_deleted` 辅助；
  - `lifecycle_job` 支持 `delete_start` / `delete_progress` / `delete_fail` / `delete_complete` 条件原子转移（兼容原 `"delete"` 语义）；
  - 活跃列表过滤、`access.ensure_job_not_deleted`、`read_model` 动作可用性全面收敛到 `is_job_deleting_or_deleted`（其中 `delete_failed` 与超租约 `deleting` 保留 Admin 重试删除资格）。
- [x] **B2**：全历史产物收集与分块断点续删（`use_cases/lifecycle_commands.py`、`schemas/jobs.py`、`views/jobs.py`、`http_responses.py`、`router.py`）
  - `_list_all_job_files_for_deletion(job)` 枚举同一 `tenant_id + company_id` 下全量 `job_id == job.id` 及 `source_file_id`（覆盖全部 16 类文件与全代次/落选/降级前产物）；
  - 四类决策前置校验发布保护、跨任务共享、`already_deleted` 与本任务终态内部 `pending_upload` 候选；
  - 分块执行物理删除并逐块落盘 `deletion_plan`，失败收敛 `delete_failed` 写 `job_delete_failed` 事件并返回逐文件失败明细，全部成功后置 `deleted` + `deleted_at` 写 `job_deleted` 事件。
- [x] **B3**：新增定向测试 `tests/test_document_job_deletion_state_machine.py`（覆盖多代全 16 类产物全删、发布保护与 clone 共享保留、单任务 >60 文件分块删除、本地/S3 部分失败进入 `delete_failed` 与再次调用原接口断点续删收敛 `deleted`、悬挂 `deletion_claim` 接管恢复、三持久化后端一致性）。

### Phase C：Provisional Artifact 止血与孤儿产物对账（P2-10）

- [x] **C1**：写路径止血与生命周期标注（`app/domains/files/service.py`）
  - `register_generated_content` 在写对象成功而元数据入库失败时立即 best-effort 清理本次新写对象并记脱敏告警日志；
  - 为 `staging`/`registered`/`deleted` 补齐轻量 `metadata["artifact_lifecycle"]` 标注。
- [x] **C2**：孤儿扫描对账服务、API 与 CLI（新增 `app/domains/files/orphan_reconciliation.py`、`scripts/ops/reconcile_orphan_artifacts.py`，更新 `app/domains/files/{router,schemas}.py`）
  - 实现 6 类孤儿扫描（含 `grace_seconds` 宽限期保护、确定性 `preview_hash`）与双阶段显式白名单对账（默认 `dry_run=True`、写 `file_orphan.reconcile` 审计）；
  - 暴露 Admin-only `POST /api/v1/files/orphans/scan` 与 `POST /api/v1/files/orphans/reconcile` 及 CLI 工具。
- [x] **C3**：新增定向测试 `tests/test_orphan_artifact_reconciliation.py`（覆盖写对象后 DB 失败即时回滚、6 类孤儿精准识别、宽限期保护防误删、`preview_hash` 防过期、`dry_run` 零副作用、`execute` 按类别清理与发布/共享保护红线、CLI 冒烟）。

### Phase D：取消任务主动传播、协作中断与取消对账（P2-11）

- [x] **D1**：取消对账模型与队列撤回（`models.py`、`execution.py`、`use_cases/lifecycle_commands.py`、`translation_execution/generation.py`、`views/jobs.py`、`schemas/jobs.py`）
  - `DocumentJobRecord` 新增向后兼容 `cancellation_settlement`；
  - `DocumentJobTaskQueueProtocol` / `DocumentTranslationBatchTaskQueueProtocol` 增加可选 `revoke(task_id)`；
  - `cancel_job` 在 CAS 置 `canceled` 后主动撤回排队任务、取消本代待启动翻译批次，诚实记录 `external_work_may_continue` 与 `propagation_actions`。
- [x] **D2**：三处真实协作取消检查点与对账收敛（`app/clients/mineru_client.py`、`app/domains/document_jobs/mineru_execution.py`、`app/domains/translation/document_ir_translator.py`、`app/domains/document_jobs/translation_execution/provider_call.py`、`app/services/health_service.py`）
  - 流式下载、MinerU 轮询、超长单单元分片循环接入 `should_cancel` 检查点，中途取消即刻中止并清临时文件；
  - 回调忽略、轮询/下载中止与在途翻译批次全部结束时自动推进 `cancellation_settlement.state = "settled"` 并写 `job_cancellation_settled` 事件；
  - `/health/ops-alerts` 新增超期未收敛取消任务告警 `canceled_job_external_work_unsettled`。
- [x] **D3**：新增定向测试 `tests/test_document_job_cancellation_settlement.py`（覆盖无外部任务即时 `settled`、排队队列撤回+批次取消、MinerU 流式下载中途协作中止并清理临时文件、超长分片翻译片间中止停止调用 Provider、回调忽略自动收敛 `settled`、超期未收敛触发 `ops-alerts`）。

### Phase E：启动恢复状态机与明确恢复就绪态（P2-12）

- [x] **E1**：`StartupRecoveryStateTracker` 与 API/Worker 接入（`app/domains/document_jobs/recovery.py`、`app/main.py`、`app/workers/document_tasks.py`、`app/services/health_service.py`、`app/api/v1/routers/health.py`）
  - 实现线程安全 `StartupRecoveryStateTracker`，彻底消除 `app/main.py` fire-and-forget 丢结果与吞异常；
  - 支持 `startup_recovery_mode`（`background`/`blocking`/`disabled`）与 `startup_recovery_gate_ready`；
  - `/health/ready` 透出 `startup_recovery_status`/`startup_recovery_ready`/`startup_recovery` 摘要，`/health/ops-alerts` 透出 `degraded`/`failed` 告警，`/health/live` 恒 200；Worker 轮询恢复复用 tracker 记录结构化日志。
- [x] **E2**：新增定向测试 `tests/test_startup_recovery_readiness.py`（覆盖 `background`/`blocking`/`disabled`、`succeeded`/`degraded`/`failed`/`skipped`、`/health/ready` 字段与 `gate_ready=True` 阻断 `POST /document-jobs`、`/health/live` 恒 200、`/health/ops-alerts` 与 Worker 零初始化写边界）。

### Phase F：OpenAPI、前端适配、文档与 Trellis Spec 同步

- [x] **F1**：刷新 `docs/api/openapi.json` 并通过 `export_openapi.py --check` 与 `tests.test_openapi_export`。
- [x] **F2**：前端适配与定向单测：
  - `frontend/src/api/{types,documentJobs,files,health}.ts` 补齐 `deletion_state`/`deletion_plan`/`cancellation_settlement`、`files/orphans/{scan,reconcile}` 与 `startup_recovery` 字段；
  - `useJobDetailActions.ts` / `JobDetailPage.vue`：支持 `delete_failed` 状态提示与一键“重试删除”、展示逐类文件汇总、展示取消对账状态标签（“外部工作可能仍在继续（待对账）” vs “取消已对账完成”）；
  - `FileRetentionPage.vue`：如实显示 S3 真实适配器与门控状态，提供只读孤儿扫描/对账入口；
  - `SystemStatusPage.vue`：展示启动恢复状态卡片（状态、扫描/重投/失败计数、耗时）；
  - 补充对应前端 Vitest 单测并运行 `npm --prefix frontend run build`。
- [x] **F3**：更新 `docs/api/document-jobs.md` 与 `.trellis/spec/backend/{database-guidelines,runtime-configuration,error-handling,document-job-mode-contract}.md`，完成触碰范围中文规范核查与 `git diff` 审计。

---

## 3. 定向最小验证命令清单

```bash
# 1. Python 语法与导入冒烟
.venv/bin/python -m compileall -q app scripts/dev scripts/ops

# 2. Phase A & B：S3 物理删除、删除状态机、全历史产物与现有删除/保留回归
.venv/bin/python -m unittest \
  tests.test_s3_physical_deletion \
  tests.test_document_job_deletion_state_machine \
  tests.test_s3_file_upload \
  tests.test_artifact_retention \
  tests.test_generated_artifact_identity \
  tests.test_document_job_delivery_state_api

# 3. Phase C：Provisional Artifact 与孤儿产物对账
.venv/bin/python -m unittest \
  tests.test_orphan_artifact_reconciliation \
  tests.test_document_job_result_persistence

# 4. Phase D & E：取消传播对账与启动恢复就绪态
.venv/bin/python -m unittest \
  tests.test_document_job_cancellation_settlement \
  tests.test_startup_recovery_readiness \
  tests.test_worker_template_bootstrap \
  tests.test_document_worker_entrypoint

# 5. 关键集成与 OpenAPI 契约核对
.venv/bin/python scripts/ops/export_openapi.py --check
.venv/bin/python -m unittest tests.test_openapi_export

# 6. 前端定向单测与生产构建
npm --prefix frontend run test:unit -- \
  src/api/documentJobs.test.ts \
  src/features/file-retention/useRetentionCleanup.test.ts \
  src/features/job-detail/jobDetailLifecycle.test.ts \
  src/utils/format.test.ts
npm --prefix frontend run build
```

---

## 4. 进入 Phase 2（`task.py start`）前的确认门禁

- [x] 用户审阅并明确批准本任务 `prd.md`、`design.md`、`implement.md` 及四项策略确认点；
- [x] `python3 ./.trellis/scripts/task.py validate 12-02-batch4-lifecycle-storage-and-readiness` 通过。
