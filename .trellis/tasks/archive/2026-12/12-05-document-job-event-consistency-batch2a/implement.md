# Implement：第二批 A — 实施与验证计划

对应定稿 [prd.md](./prd.md) 与 [design.md](./design.md)（已确认决策 Q2 = E1 零 DDL、决策 2A-1 = `SAVEPOINT` 事务隔离）。当前任务处于 `planning` 阶段，待用户授权后执行 `task.py start` 启动实施。

---

## 1. 有序实施清单（Step 1 ~ Step 4）

### Step 1：零重依赖跟踪器、纯事件构造器与三后端 `SAVEPOINT` 同事务 `pending_events`
1. 新增 `app/domains/document_jobs/event_telemetry.py`：
   - 纯标准库实现线程安全 `JobEventFailureSnapshot`、`JobEventFailureTracker` 与统一脱敏错误日志辅助。
2. `app/domains/document_jobs/execution_support.py`：
   - 提取 `build_document_job_event()` 纯函数（保留 renderer / DocumentIR / `mineru_validation` 白名单过滤）；
   - `DocumentJobLifecycle.__init__` 接收可选 `event_failure_tracker`，`record_event(...) -> bool` 改为异常隔离 + 脱敏 `system` 日志 + 失败计数。
3. `app/domains/document_jobs/repository.py`：
   - 定义 `PendingJobEvents` 类型，在 `update_document_job_if_current` 与 `update_document_job` 增加 keyword-only 可选参数 `pending_events: PendingJobEvents = ()`。
4. `app/infrastructure/persistence/{mysql,sqlite,file}/document_jobs.py`：
   - 三套仓储新增 `bind_event_failure_tracker(tracker)`（不改 `build_persistence_adapters` 签名与冻结 `PersistenceAdapters`）；
   - MySQL / SQLite 在 `_locked_job` 同一短事务内 `_write_job` 后通过 `SAVEPOINT sp_job_events` 插入 `job_events`（CAS 返回 `None` 零调用；单表事件插失败回滚保存点保留主状态提交并上报 tracker + 脱敏日志；整连接/死锁失败向上抛出整笔回滚）；
   - File 在 `job.lock` 内 `job.json` 原子落盘后异常隔离追加 `events.jsonl` 并上报 tracker。

### Step 2：全量关键状态跃迁接入 `pending_events` 并移除全部 8 处反杀分支
1. `app/domains/document_jobs/execution_support.py`：`mark_succeeded`、`mark_failed`、`settle_cancellation_if_ready`（仅终态 `settled`）切换为 `pending_events`。
2. `app/domains/document_jobs/execution.py`：`_mark_queued_from_worker`、`_mark_parsing_started`、`_mark_ir_converting_started`、`_convert_and_save_document_ir`（含翻译 source IR 路径）切换为 `pending_events` 并移除 3 处 `except -> fail_stage_attempt`。
3. `app/domains/document_jobs/mineru_execution.py`：`run_parse`（`mineru_batch_id` 提交）与 `_download_and_register_mineru_result`（`L787-824` 推进 `parsed`）切换为 `pending_events` 并移除 `L799-823` 反杀分支。
4. `app/domains/document_jobs/translation_execution/{installation.py,provider_call.py,generation.py,artifacts.py}`：
   - `installation.py:40-62`、`provider_call.py:584-614`、`generation.py:190-221`、`artifacts.py:296-322`（合并 `file_registered` 与 `stage_succeeded`）切换为 `pending_events`，彻底移除 4 处 `except -> fail_stage_attempt`。
5. `app/domains/document_jobs/render_execution.py`、`render_result.py`、`use_cases/dispatcher.py`：
   - `render_execution.py` 恢复回退 `rendering`（`L373-392`）、`quality_checking`、`uploading` 与对象/页级降级换 IR（`L759-783,845-860`）切换为 `pending_events`；
   - `render_result.py:104-127` 将 `uploading -> completed` 提交切换为 `pending_events` 并从宽泛 `oss_failed` `try` 块中解耦；
   - `use_cases/dispatcher.py:43-96` 将 `mark_created_job_queued` 与 `mark_enqueue_failed` 切换为 `pending_events`。
6. `app/domains/document_jobs/recovery.py`、`use_cases/events.py`、`preview.py`：
   - 统一外围事件异常隔离、共享 `JobEventFailureTracker` 并返回 `bool`；
   - `recovery.py::execute_replay()` 仅在 `_record_event()` 返回 `True` 时递增 `recovery_events_written`。

### Step 3：全链路装配接线、健康告警与前端文案补齐
1. `app/composition/document_pipeline.py`、`app/domains/document_jobs/use_cases/__init__.py`、`app/domains/document_jobs/execution.py`（`__init__` 透传至 `DocumentJobLifecycle` 与默认 `DocumentJobPreviewService`）、`app/composition/health.py`、`app/core/runtime.py`、`app/main.py`：创建并共享 `JobEventFailureTracker`，经 `bind_event_failure_tracker` 绑定仓储并透传至各执行/用例/恢复/健康服务。
2. `app/services/health_service.py`：加入 `READINESS_NON_BLOCKING_CHECKS`，在 `build_dependency_checks()` 单快照透出 `document_job_event_write_failures`、`document_job_event_write_last_error_code`、`document_job_event_write_last_failed_at` 与 `document_job_event_write_failures_present` warning，并在 `build_ops_alerts_response()` 输出对应 `warning` 告警项（说明 API 进程作用域）。
3. `frontend/src/utils/displayText.ts`：在 `readinessCodeText()` 补齐 `document_job_event_write_failures_present` 中文映射。

### Step 4：定向测试、既有契约适配、Spec 同步与独立只读审查
1. 新增 `tests/test_document_job_event_consistency.py`：
   - **SQLite 真实事务测试**：原子提交、CAS 失配零回调零事件、`SAVEPOINT sp_job_events` 单表插入失败保留主状态提交（含 `finish_prepared_result`、`mark_failed`、`settle_cancellation_if_ready`）且递增 tracker、整连接故障整笔回滚；
   - **fake MySQL 合同测试**：扩展 `_FakeMysqlCursor` 识别 `SAVEPOINT`/`ROLLBACK TO SAVEPOINT`/`RELEASE SAVEPOINT`，验证同连接 SQL 序列、保存点隔离后正常 `commit()`，以及整连接故障触发 `rollback()`、零 `commit()` 与 `pool_size > 0` 下连接池 `broken=True`；
   - **File 与外围隔离测试**：注入含 DSN/密码的异常验证全部主干阶段与 `recovery.execute_replay()`（`recovery_events_written == 0`、`metadata_mutated=False`）不被反杀，`system` 日志、`/health/ready` 与 `/health/ops-alerts` 零凭据泄露；
   - **白名单与并发单测**：`build_document_job_event()` 白名单安全投影等价回归（覆盖 `render_plan`/`document-ir/v2`/`mineru_validation`/`failure_context`）；`JobEventFailureTracker` 多线程并发计数安全测试。
2. 适配既有强断言测试：
   - `tests/test_document_job_execution_stages.py:668-718`：更新为验证阶段跃迁成功不被事件故障反杀 + tracker 告警；
   - `tests/test_document_job_execution_stages.py:719-760`：**保留跨代防误认领不变量**，将换代交错故障点迁移至有效锁外/非事件边界；
   - `tests/test_document_job_delivery_state_api.py:517-528`：更新为验证复核写后事件异常隔离不返 500 + tracker 计数；
   - 核对 `tests/test_database_job_repository.py`（扩展 `_FakeMysqlCursor`）。
3. 同步更新 `.trellis/spec/backend/database-guidelines.md`、`logging-guidelines.md`、`error-handling.md`（更新 `L292` post-transition 事件合同），完成中文注释审校与独立只读审查。

---

## 2. 定向验证命令

- **V1（事件一致性与三后端持久化合同）**：
  ```bash
  .venv/bin/python -m unittest tests.test_document_job_event_consistency tests.test_database_job_repository tests.test_callback_message_lease_concurrency
  ```
- **V2（直接受影响的执行、翻译、交付、取消、结果与故障注入回归）**：
  ```bash
  .venv/bin/python -m unittest tests.test_document_job_execution_stages tests.test_document_job_delivery_state_api tests.test_document_job_cancellation_settlement tests.test_document_job_result_persistence tests.test_document_job_failure_diagnostic tests.test_fault_injection_regression_matrix tests.test_startup_recovery_readiness tests.test_translation_integrity_execution
  ```
- **V3（仓库卫生与 OpenAPI 零漂移核对）**：
  ```bash
  .venv/bin/python -m unittest tests.test_openapi_export
  .venv/bin/python scripts/ops/check_repository_hygiene.py --files <本次新增与修改文件>
  ```

---

## 3. 高风险点、边界与回滚

- **高风险点**：
  1. `update_document_job_if_current` 在 MySQL/SQLite 锁内调用 `pending_events(updated)` 必须严格纯内存计算，严禁锁内 I/O；
  2. `SAVEPOINT` 捕获分支仅在 `ROLLBACK TO SAVEPOINT` 成功（事务仍健康）时才继续 `commit()`，若连接已断或死锁 `1213` 必须向上抛出并整笔 `rollback()`；
  3. 多进程生产环境下明确 API `/health/*` 与 Worker 结构化日志的观测边界，不虚称跨进程全局计数。
- **回滚策略**：零 DDL，可直接回退镜像；不涉及数据迁移或兼容回填。
- **前置顺序**：先完成并合入本任务（Batch 2A），再启动 Batch 2B。
