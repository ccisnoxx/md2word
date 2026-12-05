# PRD：第二批 A — DocumentJob 事件同事务直写与非事务事件异常隔离（E1）

## 1. 目标与业务价值

按已确认决策（Q1 = 拆分 2A/2B 顺序交付；Q2 = 方案 E1 零 DDL；决策 2A-1 = MySQL/SQLite 事务内 `SAVEPOINT` 隔离事件插入），本任务解决静态源码审查（基线 `1688d7e5`，当前主干 `6d7841ad`）中 **P0/P1-3（任务状态与事件日志非原子提交）** 的两类高危问题：

1. **彻底消除“事件写失败反杀已提交业务状态”的真实故障**：防止任务主状态推进、成品完成、失败兜底或取消对账后，因 `job_events` 写抖动反向把任务打成 `failed`、阻塞 `mark_failed()` 落库、致回调 HTTP 500 或触发 Celery 异常重投。
2. **补齐关键状态迁移的同事务一致性（零 Outbox / 零 DDL）**：利用 `document_jobs` 与 `job_events` 同库优势，在 MySQL/SQLite 同一短事务内通过 `SAVEPOINT sp_job_events` 直写关键状态迁移事件——正常路径及进程崩溃 / OOM / `SIGKILL` 场景下主状态与关键事件**原子共提交（零崩溃窗口丢事件）**；仅当 `job_events` 单表插入失败而事务/连接仍健康时回滚至保存点保留主状态提交，并记录脱敏日志与可观测告警，避免在本项目单库模块化单体中过度引入 Outbox 表和异步 Relay 守护进程。

---

## 2. 源码核验基线（Confirmed Facts）

- **消费语义边界**：`list_document_job_events()` 全仓仅 `app/domains/document_jobs/use_cases/queries.py:148` 一处消费（任务详情时间线展示），无任何业务状态机、计费或发布门禁以 `job_events` 为真源（安全审计独立存 `audit_events`）。
- **现存事件反杀分支（经交叉审查全量核实，共 8 处）**：
  - `app/domains/document_jobs/execution.py:256-266`（`_mark_parsing_started`）、`L296-L307`（`_mark_ir_converting_started`）、`L544-L605`（`_convert_and_save_document_ir`）；
  - `app/domains/document_jobs/mineru_execution.py:799-824`（`_download_and_register_mineru_result` 推进 `parsed` 后事件）；
  - `app/domains/document_jobs/translation_execution/installation.py:40-62`（`ir_converting -> translating`）；
  - `app/domains/document_jobs/translation_execution/provider_call.py:584-614`（`_mark_translating_started`）；
  - `app/domains/document_jobs/translation_execution/generation.py:190-221`（`translating -> translation_validating`）与 `L244-L256`（`translation_validating -> rendering` 后事件）。
- **现存未隔离的非原子事件写入与级联风险**：
  - `app/domains/document_jobs/render_result.py:104-127`（`uploading -> completed` 位于映射为 `oss_failed` 的 `try` 块内，后续独立 `record_event` 未隔离）；
  - `app/domains/document_jobs/execution_support.py:167-184`（`settle_cancellation_if_ready`）、`L197-231`（`mark_succeeded`）、`L278-340`（`mark_failed`）；
  - `app/domains/document_jobs/render_execution.py:373-392,521-596,759-783,845-860`、`translation_execution/artifacts.py:296-322`、`use_cases/dispatcher.py:43-96`、`use_cases/events.py:27-56`、`recovery.py:385-426,742-765`。
- **既有正确先例**：`app/domains/document_jobs/preview.py:331-335` 已明确采用“状态提交后事件写失败仅记错误日志、不破坏已提交状态”的诊断边界。
- **需同步演进的既有合同与测试**：
  - `tests/test_document_job_execution_stages.py:668-760` 与 `.trellis/spec/backend/error-handling.md:292` 原先规定“post-transition 事件写入失败必须把任务收尾为 `failed`”；本批次将其演进为“同事务直写 + 保存点/外围隔离不反杀”，同时保留 `L719-760` 的跨代防误认领不变量覆盖。
  - `tests/test_document_job_delivery_state_api.py:517-528` 原先断言复核写入后事件存储故障向外抛错（导致 HTTP 500）；本批次按 R2 统一隔离，保证已提交复核状态不再返回 500。

---

## 3. 核心约束与已确认决策

1. **零 DDL、零 Schema 升级（E1）**：不改 `job_events` 表结构，不引入 `job_event_outbox` 表，不新增异步 Relay 进程、跨进程 Redis/DB 计数或第三方依赖。
2. **真源与 `SAVEPOINT` 原子隔离语义（决策 2A-1）**：`document_jobs` 为任务状态唯一真源，`job_events` 为诊断与时间线观测投影。MySQL/SQLite 在同一短事务内写主记录并通过 `SAVEPOINT sp_job_events` 插入事件：正常路径与进程崩溃/OOM/`SIGKILL` 零窗口共提交；单表事件插入异常时仅回滚至保存点保留主状态提交，并记录脱敏日志与失败计数（仅断连、死锁 `1213` 等整事务失效才整体回滚）。
3. **多进程可观测诚实边界**：`JobEventFailureTracker` 为进程内线程安全计数器。在单进程/`eager` 模式下 `/api/v1/health/ready` 与 `/api/v1/health/ops-alerts` 覆盖全链路；在生产分离部署（`DOCUMENT_JOBS_WORKER_BACKEND=celery`）下，API 侧健康接口仅反映 **当前 API 进程内** 的事件写失败（API 用例、HTTP 回调入队、API 启动/运维恢复），独立 Celery Worker 子进程侧的事件写失败通过脱敏 `system` 结构化日志采集告警。
4. **零公开 API / OpenAPI 破坏**：不改变 `GET /api/v1/document-jobs/{job_id}/events` 与 `/api/v1/health/*` Pydantic Schema（`docs/api/openapi.json` 零变化），保留既有 `event_type`/`payload` 白名单脱敏规则。
5. **交付顺序**：本任务（Batch 2A）作为 Batch 2B（主任务 Stage Lease）的前置依赖先行落地，不夹带 Stage Lease 或产物幂等改动。

---

## 4. 需求范围（R1–R3）

### R1：关键状态迁移支持 MySQL/SQLite 同事务 `SAVEPOINT` 直写 `job_events`
- **缺陷锚点**：`repository.py:230-242`、`mysql/document_jobs.py:217-237`、`sqlite/document_jobs.py`、`file/document_jobs.py`、`execution_support.py:75-121,167-340`。
- **需求定义**：
  1. 在 `DocumentJobLifecycle` 抽取纯构造器 `build_document_job_event(job, ...)`（保留现有 renderer / DocumentIR / `mineru_validation` 安全摘要白名单投影），供同事务提交与外围记录共用。
  2. 为 `DocumentJobRepositoryProtocol.update_document_job_if_current(...)` 与 `update_document_job(...)` 新增可选参数 `pending_events`（支持事件序列或接收 `updated: DocumentJobRecord` 返回事件序列的纯内存回调），三套后端行为约定：
     - **MySQL / SQLite**：在 `matches_current` 通过且 `_write_job(connection, updated)` 之后的**同一数据库连接短事务内**，使用 `SAVEPOINT sp_job_events` 执行 `INSERT INTO job_events (job_id, payload, created_at) VALUES (...)` 并 `RELEASE SAVEPOINT sp_job_events`；CAS 失配返回 `None` 时绝不调用 `pending_events` 回调且零事件写入；当事件插入抛错而事务/连接仍健康时，执行 `ROLLBACK TO SAVEPOINT sp_job_events`（并尽量 `RELEASE SAVEPOINT`）保留主状态正常提交，同时输出脱敏 `system` 错误日志并上报 `JobEventFailureTracker`；当整条事务/连接失效（如断连、死锁 `1213` 致 `ROLLBACK TO SAVEPOINT` 亦失败）时正常向上抛出并整笔回滚。
     - **File**：在 `job.lock` 内 `_write_job(updated)` 原子替换 `job.json` 成功后，于释放锁前以异常隔离方式逐条追加至 `events.jsonl`（单条追加失败记脱敏错误日志并递增 `JobEventFailureTracker`，不回滚已落盘主状态）。
  3. 以下关键状态跃迁全量切至 `pending_events` 同事务提交：
     - `execution_support.py`：`mark_succeeded()`、`mark_failed()`、`settle_cancellation_if_ready()`（终态 `settled` 结算）；
     - `execution.py`：`_mark_queued_from_worker()`、`_mark_parsing_started()`、`_mark_ir_converting_started()`、`_convert_and_save_document_ir()`（direct 推进 `rendering` 与翻译登记 `source_document_ir_file_id`）；
     - `mineru_execution.py`：`run_parse` 提交 `mineru_batch_id`、`_download_and_register_mineru_result` 推进 `parsed`；
     - `translation_execution/`：`installation.py:40-62`（`ir_converting -> translating`）、`provider_call.py:584-614`（`_mark_translating_started`）、`generation.py:190-221`（`translating -> translation_validating`）、`artifacts.py:296-322`（`translation_validating -> rendering` 同步落 `file_registered` 与 `stage_succeeded`）；
     - `render_execution.py`：恢复回退 `rendering`（`L373-392`）、`rendering -> quality_checking`、`quality_checking -> uploading`、对象/页级降级切换权威 `document_ir_file_id`（`L759-783,845-860`）；
     - `render_result.py`：`finish_prepared_result()` 最终 `uploading -> completed`（`status="succeeded"`）；
     - `use_cases/dispatcher.py`：`mark_created_job_queued()`（`pending -> queued`）与 `mark_enqueue_failed()`（`worker_enqueue_failed`）。

### R2：外围/非事务事件统一异常隔离，彻底移除全部 8 处“反杀任务”路径
- **缺陷锚点**：`execution.py:256-266,296-307,544-605`、`mineru_execution.py:799-824`、`translation_execution/{installation.py:52-62,provider_call.py:595-614,generation.py:201-221,244-256}`、`execution_support.py:75-121`、`recovery.py:385-426,742-765`、`use_cases/events.py:27-56`。
- **需求定义**：
  1. 彻底移除上述全部 8 处状态 CAS 成功后因 `record_event()` 抛错而调用 `fail_stage_attempt()` 的反杀分支。
  2. 统一非事务/外围诊断事件（`DocumentJobLifecycle.record_event`、`DocumentJobRecoveryService._record_event`、`DocumentJobEventWriter.record_event` 及 `preview._event`）的失败策略：写入 `event_repository.append_document_job_event()` 抛出异常时，捕获异常、向 `system` logger 输出脱敏错误日志（仅含 `trace_id`/`job_id`/`stage`/`event_type`/`error_type`，绝不打印连接串、密码或 payload 正文）、递增 `JobEventFailureTracker` 并返回 `False`（成功返回 `True`），绝不中断已提交业务流程或向 Celery / HTTP 返回伪失败。
  3. `DocumentJobRecoveryService.execute_replay()` 仅在 `_record_event()` 返回 `True` 时递增 `recovery_events_written`，避免写入失败时向运维接口虚报 `metadata_mutated=True`。
  4. 仅在低级仓储方法 `append_document_job_event` 本身保留真实异常传播，不吞仓储层自身错误。

### R3：零重依赖失败跟踪器、健康告警与前端文案补齐
- **缺陷锚点**：`app/domains/document_jobs/event_telemetry.py`（新增）、`app/services/health_service.py`、`app/composition/health.py`、`frontend/src/utils/displayText.ts:93-144`。
- **需求定义**：
  1. 在零重依赖纯标准库模块 `app/domains/document_jobs/event_telemetry.py` 中实现线程安全 `JobEventFailureTracker`（记录累计失败次数 `failure_count`、最近失败时间 `last_failed_at` 与脱敏 `last_error_code` 即异常类名），供持久化层（MySQL/SQLite/File）与领域层共同引用，不引入反向架构依赖。
  2. `HealthService` 将 `"document_job_event_write_failures"` 加入 `READINESS_NON_BLOCKING_CHECKS`，在 `/api/v1/health/ready` 的 `dependency_checks` 中透出 `document_job_event_write_failures`（默认 `0`）、`document_job_event_write_last_error_code` 与 `document_job_event_write_last_failed_at`（基于单次快照读取保持一致）；当 `failure_count > 0` 时，在 `readiness_warnings` 追加 `"document_job_event_write_failures_present"` 并在 `/api/v1/health/ops-alerts` 输出对应 `warning` 级别告警项（不阻断 `/health/live` 或 `/health/ready`，说明其覆盖当前 API 进程，Worker 侧见结构化日志）。
  3. 在 `frontend/src/utils/displayText.ts` 的 `readinessCodeText()` 中补充 `"document_job_event_write_failures_present"` 中文映射，避免系统状态页降级展示“未识别的就绪检查项”。

---

## 5. 非范围（Out of Scope）

- 不修改 `job_events` 表 DDL，不新增 `dedupe_key` 列或 `job_event_outbox` 表，不引入异步 Relay 进程或跨进程 Redis/DB 聚合计数。
- 不改动主任务 Stage Lease、Celery 租约让出续投或 `generated_word` 产物幂等（均归属 Batch 2B）。
- 不改动 `audit_events` 安全审计表语义与既有公开 HTTP/OpenAPI Schema。
- API 专用写路径（`downloads.py`、`publication.py`、`review_writer.py`、归档/删除）维持现有专用仓储方法，经 `DocumentJobEventWriter` 统一异常隔离即可，不额外扩张全部专用写方法签名。

---

## 6. 验收标准（Acceptance Criteria）

- [ ] **AC-1（同事务提交与 `SAVEPOINT` 隔离边界）**：
  - 在 SQLite 真实连接下：① 正常调用 `update_document_job_if_current(..., pending_events=...)` 时任务状态与 `job_events` 在同一事务原子提交；② CAS 失配返回 `None` 时 `pending_events` 回调零调用且零事件写入；③ 仅 `INSERT INTO job_events` 失败时通过 `SAVEPOINT sp_job_events` 回滚保存点，主状态正常提交不反杀（含 `finish_prepared_result`、`mark_failed`、`settle_cancellation_if_ready`），事件表无残留半写，`JobEventFailureTracker` 准确计数且日志脱敏；④ 模拟整事务/连接层失败时整笔回滚且主状态不变。
  - 在 fake MySQL 下：验证同一连接依次执行 `UPDATE document_jobs`、`SAVEPOINT sp_job_events`、`INSERT INTO job_events`、`RELEASE SAVEPOINT`（或隔离失败时 `ROLLBACK TO SAVEPOINT` + 正常 `commit()`），整连接崩溃时触发 `rollback()`、零 `commit()` 且连接池标记 `broken=True`。
- [ ] **AC-2（全量关键跃迁接入与白名单零漂移）**：`execution_support`、`execution`、`mineru_execution`、`translation_execution/{installation,provider_call,generation,artifacts}`、`render_execution`、`render_result`、`use_cases/dispatcher` 全部按清单通过 `pending_events` 同事务写入；`build_document_job_event()` 白名单安全投影回归 100% 等价（覆盖 `render_plan` / `document-ir/v2` / `mineru_validation` / `failure_context`）。
- [ ] **AC-3（零事件反杀与准确计数）**：全部 8 处 `except -> fail_stage_attempt` 反杀分支已移除；向 `event_repository.append_document_job_event` 与 File `events.jsonl` 注入含 DSN/密码的异常时，已提交任务/复核/取消对账/兜底失败均不被打坏、无 HTTP 500、`system` 日志与健康接口零凭据泄露；`recovery.execute_replay()` 遇事件写失败时 `recovery_events_written == 0` 且不虚报 `metadata_mutated=True`。
- [ ] **AC-4（可观测告警与前端映射）**：发生进程内事件写失败后，多线程并发计数安全，`/api/v1/health/ready` 透出 `document_job_event_write_failures > 0`、`document_job_event_write_last_error_code` 与 `readiness_warnings` 项，`/api/v1/health/ops-alerts` 上报 `code="document_job_event_write_failures_present"` 的 `warning` 告警；`frontend/src/utils/displayText.ts` 正确映射中文文案；`docs/api/openapi.json` 无破坏性漂移。
- [ ] **AC-5（契约更新、回归与真实引擎边界）**：同步更新 `tests/test_document_job_execution_stages.py`（保留 `L719` 跨代防误认领覆盖）、`tests/test_document_job_delivery_state_api.py` 与 `.trellis/spec/backend/{database-guidelines,logging-guidelines,error-handling}.md`；定向单测与 `scripts/ops/check_repository_hygiene.py` 全过；真实 MySQL 8.4 InnoDB `SAVEPOINT` 行为在验证记录中明确标注本地 fake 与真实引擎边界。
