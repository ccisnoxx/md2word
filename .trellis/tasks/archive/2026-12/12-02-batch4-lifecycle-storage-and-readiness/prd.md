# 第四批 PRD：任务删除状态机、全历史产物与 S3 物理删除、孤儿对账、取消传播与启动恢复就绪态（P1-07 / P1-08 / P1-09 / P2-10 / P2-11 / P2-12）

## 1. 背景与目标

前三批已解决产品契约/失败边界（第一批）、Word 原生排版质量（第二批）与翻译超长拆分/大文档复核可用性（第三批）。本批聚焦**长期运行、删除合规、对象存储治理与运行态可观测性**六项系统性问题：

| 审计编号 | 问题概述 | 核心目标 |
|---|---|---|
| **P1-07** | 任务删除先写死 `deleted_at` 再删文件，中途失败或超过 50 个文件上限后不可通过原接口重试 | 升级为可恢复删除状态机（`active → delete_requested → deleting → deleted` / `delete_failed → deleting`），持久化逐文件删除计划与尝试状态，支持幂等断点续删与悬挂预留接管 |
| **P1-08** | 任务删除误复用下载列表 `list_files_for_job`，漏删 `image_asset`/`quality_report`/`translation_batch_result` 及旧代/落选/降级前历史产物 | 改为按 `tenant_id + company_id + job_id`（含关联 `source_file_id`）全量枚举 16 类历史产物，按“物理删除 / 发布保护保留 / 跨任务共享保留 / 已删除”四类精确决策 |
| **P1-09** | S3 模式下任务删除与保留清理均硬编码 fake 跳过，无真实物理删除闭环 | 实现统一幂等 S3 物理删除适配器（`HeadObject` 预检 → `DeleteObject`/`VersionId` → 二次 `HeadObject` 核验 → `S3DeleteReceipt` + Multipart 中止），受 `enabled` / `dry_run` / `kill_switch` 三层安全门控 |
| **P2-10** | 先写对象后写元数据失败、CAS 落选候选/IR、中断预览与悬挂 `deletion_claim` 遗留孤儿对象且无对账工具 | 补齐写路径失败即时清理、轻量 `artifact_lifecycle` 语义与 Admin 双阶段孤儿扫描/对账服务（API + CLI，默认 `dry_run` + 1 小时宽限期保护） |
| **P2-11** | 取消任务仅写本地 `canceled`，不撤回队列/中断在途下载与分片翻译，也无外部工作残留感知与对账收敛 | 取消时主动撤回 Celery 排队任务、立即取消未启动翻译批次、在 MinerU 流式下载与超长分片翻译间接入协作取消检查点，并持久化诚实的 `cancellation_settlement`（`pending_settlement` / `settled`、`external_work_may_continue`）及长期未收敛告警 |
| **P2-12** | API 启动恢复为 fire-and-forget 后台任务，与对外服务并行且 `/health/ready` 完全看不到恢复进度或失败状态 | 引入进程内线程安全 `StartupRecoveryStateTracker`（`not_started`/`running`/`succeeded`/`degraded`/`failed`/`skipped`），接入 `/health/ready` 与 `/health/ops-alerts`，支持 `background`/`blocking`/`disabled` 模式及可选就绪门禁 |

---

## 2. 需求拆解（R1–R6）

### R1：可恢复任务删除状态机（P1-07）

1. **零 DDL 状态机**：在 `DocumentJobRecord` JSON `payload` 扩展 `deletion_state`（`active` / `delete_requested` / `deleting` / `delete_failed` / `deleted`）与 `deletion_plan`（持久化 `plan_id`、尝试次数、最近错误码、逐文件 `file_id`/`storage_provider`/`object_key`/`expected_checksum`/`version_id`/`action`/`delete_status`/`claim_id`/`attempt_count`/`last_error_code`/`receipt`）。
2. **全过程隔离**：一旦进入 `delete_requested` / `deleting` / `delete_failed` / `deleted`，任务即从默认活跃列表隐藏，并立即禁用下载、重试、克隆、取消、归档、取消归档、发布与新建代次。
3. **断点可恢复**：
   - `POST /api/v1/document-jobs/{job_id}/delete` 仅在全部 `action="delete"` 项均收敛为 `deleted` / `already_missing` 时进入终态 `deletion_state="deleted"` 并写入 `deleted_at`；
   - 若中途发生部分物理删除失败或存储异常，任务收敛为 `deletion_state="delete_failed"`（保持 `deleted_at=None`），写 `job_delete_failed` 事件并保留逐文件失败原因；
   - Admin 可对 `delete_failed`（或超过租约未完成的悬挂 `deleting`）直接复用 `POST /{job_id}/delete-preview` → `POST /{job_id}/delete` 断点续删剩余项，已删除或合法保留项自动幂等跳过；
   - 解除单任务删除受 `RETENTION_DELETE_BATCH_LIMIT=50` 一刀切拦截的问题：任务级物理删除内部自动分块执行并逐步落盘（保留手工保留期批量清理接口既有 50 条上限不变）；
   - 悬挂 `deletion_claim`（同一 `claim_id` 重试或超过 `file_deletion_claim_lease_seconds` 租约）支持安全接管续删与幂等收尾，不再永久停留在 `skipped_deletion_reserved`。

### R2：全历史产物覆盖的删除清单（P1-08）

1. 任务删除清单不再调用下载视图 `access.list_files_for_job`，改为独立枚举同一 `tenant_id + company_id` 下全部 `file.job_id == job.id` 以及 `file.id == job.source_file_id` 的文件记录，完整覆盖 `DocumentFileType` 全部 16 类文件与所有代次（旧代 `mineru_raw_result`、旧/降级前/CAS 落选 `document_ir`、`source_document_ir`、旧与落选 `generated_word` 候选、旧预览 `word_preview_*`、全量 `image_asset` 含参考图/占位图、`quality_report`、`translation_batch_result`、`ai_call_log`、`ai_debug_archive`、`image_assets_archive`）。
2. 逐文件决策明确分为四类角色（`keep_category` 可选投影）：
   - `already_deleted`：元数据已 `deleted`；
   - `publication_protected`：被任一发布记录 `protected_file_ids` 永久引用（前置在 preview 与 execute 双处校验，严禁删除）；
   - `shared_resource`：仍被同租户/公司其他未终态删除任务引用（如 clone 共享的 `source_pdf`）；
   - 可物理删除项：涵盖本任务专属的 `uploaded`、`expired` 以及已终态任务专属内部 `pending_upload` 候选（`document_job_result_protocol=1` 或 `word_preview_artifact_protocol=1`）。

### R3：幂等 S3 物理删除闭环（P1-09）

1. 在 `app/domains/files/s3_deletion.py` 建立唯一 S3 物理删除适配器，统一被任务删除、保留期清理与孤儿对账复用。
2. 严格遵守三层安全门控配置（零新增风险）：
   - `integration_s3_deletion_kill_switch=True`：立即熔断跳过（`skipped_s3_kill_switch`）；
   - `integration_s3_deletion_enabled=False`（默认）：维持原有安全跳过与 fake contract，零破坏既有行为；
   - `integration_s3_deletion_enabled=True, integration_s3_deletion_dry_run=True`（默认 dry-run）：执行只读 `HeadObject` 存在性/版本核对并产出 `dry_run` 回执，不调用 `DeleteObject`、不改 metadata；
   - `enabled=True, dry_run=False, kill_switch=False`：执行 `HeadObject` 预检（404 走幂等 `already_missing`，可选 ETag 核对）→ `DeleteObject(Bucket, Key, VersionId=...)` → 二次 `HeadObject` 确认已不可达 → 签发脱敏 `S3DeleteReceipt`；若二次核验对象仍存在，返回 `outcome="failed", retryable=True` 且**绝不更新 metadata 为 `deleted`**。
3. 支持按 `jobs_artifact_s3_prefix` 与宽限期扫描/中止遗留 S3 Multipart Upload（同样受 dry-run 与 kill-switch 约束）。
4. 同步更新 `ops/s3_delete_contract.py`、`ops/integration_control.py` 及 `cleanup_history.py` 的 `s3_delete_executed` 真实事实反映，不再硬编码 `False`。

### R4：Provisional Artifact 与孤儿产物对账（P2-10）

1. 写路径止血：`register_generated_content` 写入物理对象后若元数据入库失败，立即 best-effort 删除本次刚写入的无主唯一对象并记录脱敏日志（不吞原异常）。
2. 在不改 DB Schema 的前提下，通过 `DocumentFileRecord.metadata` 与动态任务/发布引用计算，清晰表达 `staging → registered → authoritative → obsolete → deleted` 生命周期状态。
3. 新增 `app/domains/files/orphan_reconciliation.py`、Admin-only API（`POST /api/v1/files/orphans/scan` 与 `POST /api/v1/files/orphans/reconcile`，沿用 `preview_hash` 双阶段确认 + 默认 `dry_run=True` + 1 小时默认宽限期 `orphan_reconciliation_grace_seconds=3600`）与运维 CLI `scripts/ops/reconcile_orphan_artifacts.py`（默认 `--dry-run`），覆盖 6 类孤儿：
   - `storage_object_without_metadata`（有物理对象无元数据）
   - `metadata_without_storage_object`（有元数据无物理对象）
   - `stale_pending_upload`（超宽限期未完成 `source_pdf`、落选 DOCX 候选与中断预览）
   - `stale_deletion_claim`（超租约悬挂删除预留）
   - `non_authoritative_obsolete`（已终态任务失权旧代/CAS 落选文件，默认仅报告，需显式选择才清理）
   - `stale_multipart_uploads`（超宽限期 S3 未完成分片上传）

### R5：取消任务主动传播与取消对账（P2-11）

1. 诚实承认外部能力边界：保持 MinerU 公开文档无取消接口的既定结论（不伪造虚假取消调用），把能真实止损的链路全部打通：
   - 取消 CAS 成功后，主动调用任务队列最佳努力 `revoke` 待执行的任务与未启动翻译批次，并把本代 `pending`/`queued` 翻译批次直接置为 `canceled`；
   - 在 `MinerUClient.download_result_zip` 流式分块下载循环、`mineru_execution` 轮询循环以及 `document_ir_translator.execute_single_item_chunked` 超长分片循环中接入协作 `should_cancel` 检查点，发现任务已取消立即中止并清理临时半成品。
2. 在 `DocumentJobRecord` JSON `payload` 新增向后兼容 `cancellation_settlement`（`state: "pending_settlement" | "settled"`、`external_work_may_continue`、`active_external_providers`、`propagation_actions`、`settled_at`、`settlement_reason`）：
   - 取消时若存在在途外部解析（已有 `mineru_batch_id` 且处于 `parsing`）或在途 `running` 翻译批次，标为 `pending_settlement` + `external_work_may_continue=True`，写 `job_cancel_external_work_may_continue` 事件；
   - 否则立即收敛为 `settled` + `external_work_may_continue=False`；
   - 当后续回调被忽略、轮询/下载协作中止或在途翻译批次全部退出时，自动将 `cancellation_settlement` 推进至 `settled` 并写 `job_cancellation_settled` 事件；
   - `/health/ops-alerts` 对超过 `cancellation_settlement_alert_after_seconds`（默认 600s）仍处 `pending_settlement` 的任务发出费用/资源滞留告警。

### R6：启动恢复与对外服务解耦及明确恢复就绪态（P2-12）

1. 新增进程内线程安全 `StartupRecoveryStateTracker`，完整追踪 `status`（`not_started` / `running` / `succeeded` / `degraded` / `failed` / `skipped`）、起止时间、耗时、扫描/重投/忽略回调/失败计数与脱敏 `error_code`（绝不吞掉后台任务未处理异常）。
2. 新增配置：`startup_recovery_mode: Literal["background", "blocking", "disabled"] = "background"` 与 `startup_recovery_gate_ready: bool = False`。
3. `health_service.build_dependency_checks()` 与 `/health/ready` 始终透出 `startup_recovery_status`、`startup_recovery_ready` 与结构化 `startup_recovery` 摘要；`degraded`/`failed` 自动进入 `/health/ops-alerts`；当 `startup_recovery_gate_ready=True` 且未就绪时，将 `startup_recovery_not_ready` 计入 `readiness_blockers`（在 `p0_document_jobs_required=True` 下同步拦截新建任务）。`/health/live` 保持恒 200，不破坏 Compose 存活探针与 Worker 依赖顺序。
4. Worker `worker_ready` 轮询恢复同样经 tracker 记录结构化起止与结果，坚守“Worker 零 schema/seed 初始化写”边界。

---

## 3. 验收标准（AC1–AC7）

- **AC1（可恢复删除状态机）**：注入物理删除部分失败（如第 2 个本地或 S3 对象删除报错），验证任务落入 `deletion_state="delete_failed"`、`deleted_at is None`、默认列表隐藏、下载/发布/重试被拒，且 Admin 通过原 `delete-preview` + `delete` 重试后成功清理剩余文件并收敛至 `deletion_state="deleted"` + `deleted_at != None`；验证单任务 >60 个文件（超越 50 批次上限）可完整删除；验证悬挂 `deletion_claim` 超租约或同 `claim_id` 可被续清。
- **AC2（全历史产物覆盖）**：构造经历多代重试、对象降级、翻译批次、参考图/占位图、旧预览、落选 DOCX 候选与 `quality_report` 的任务，删除后验证其专属全部 16 类历史产物均进入删除计划并被清理，同时已发布受保护文件与被 clone 任务共享的 `source_pdf` 100% 保留。
- **AC3（S3 物理删除闭环）**：以 fake/mock `boto3` S3 客户端覆盖真实删除路径（`HeadObject` → `DeleteObject`/`VersionId` → 二次 `HeadObject` 确认缺席 → `S3DeleteReceipt`）、幂等 `already_missing`、二次核验仍存在时失败重试且不改 `deleted`、版本化对象、`dry_run` 只读校验、`kill_switch` 熔断及 Multipart Upload 中止；同时验证默认关闭配置下既有 fake S3 测试 100% 绿灯。
- **AC4（孤儿产物对账）**：覆盖 `register_generated_content` DB 异常即时回滚无主对象、以及 6 类孤儿扫描与双阶段对账（`dry_run` 不改写、宽限期内活跃对象不被误删、过期 `pending_upload`/悬挂 `deletion_claim`/无主对象/失权旧产物按勾选类别安全清理并写审计）。
- **AC5（取消传播与对账）**：覆盖取消时 Celery 队列撤回 + 未启动翻译批次取消、MinerU 流式下载中途取消即时中止并清半成品、超长分片翻译片间取消立即停调 Provider、在途外部任务标记 `external_work_may_continue=True` 并在回调忽略/批次结束后自动收敛 `settled`、超期未收敛触发 `ops-alerts`。
- **AC6（启动恢复就绪态）**：覆盖 `background`/`blocking`/`disabled` 三种模式、`succeeded`/`degraded`/`failed`/`skipped` 状态转换与异常捕获、`/health/ready` 摘要输出、`startup_recovery_gate_ready=True` 阻断门禁与 `/health/ops-alerts` 告警、`/health/live` 恒 200 及 Worker 零初始化写边界。
- **AC7（前后端契约与文档同步）**：OpenAPI 快照 `export_openapi.py --check` 通过；前端任务详情删除重试/取消对账展示、文件清理页 S3 状态与孤儿扫描入口、系统状态页启动恢复状态均正常构建并通过定向单测。

---

## 4. 明确不在本批范围内

- 不实施第五批（P2-09 语料巡检扩建与回归矩阵扩展）；
- 不新增 `.github/workflows`、GitHub Actions、分支保护或自动 CI 门禁（遵守项目 `AGENTS.md` 边界）；
- 不做任何 SQLite / MySQL DDL 迁移（所有任务新状态落入既有 JSON `payload`，文件新元数据落入 `metadata`）；
- 不声称 mock/fake S3 单测等价于真实 AWS/LocalStack/MySQL 多进程压测结论。

---

## 5. 待用户确认的策略决策点

1. **S3 物理删除默认门控（P1-09）**：推荐保持 `INTEGRATION_S3_DELETION_ENABLED=false`、`INTEGRATION_S3_DELETION_DRY_RUN=true`、`INTEGRATION_S3_DELETION_KILL_SWITCH=false` 默认安全关闭，仅当显式开启且关闭 dry-run 时执行真实 S3 删除。
2. **孤儿对账默认边界（P2-10）**：推荐默认 `dry_run=true` + `ORPHAN_RECONCILIATION_GRACE_SECONDS=3600`（1 小时宽限期），且 `non_authoritative_obsolete` 默认仅报告、需显式勾选类别才清理。
3. **启动恢复就绪门禁默认值（P2-12）**：推荐默认 `STARTUP_RECOVERY_MODE="background"`、`STARTUP_RECOVERY_GATE_READY=false`（`/health/ready` 始终透出状态、`failed`/`degraded` 自动上告警；生产按需开 `STARTUP_RECOVERY_GATE_READY=true` 或 `blocking` 模式），保持 `/health/live` 恒 200。
4. **删除部分失败的 HTTP 语义（P1-07）**：推荐部分文件删除失败时将任务置为 `deletion_state="delete_failed"`（`deleted_at=None`）并返回 HTTP `200` 及逐文件失败明细，Admin 可直接经原 `delete-preview` → `delete` 断点续删。
