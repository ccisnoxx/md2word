# Implementation Plan — Batch 3A：异步防卡死、停机软超时闭环、集群低频扫尾与清理并发锁

## 1. 实施前置条件

- 确认当前分支工作区干净，基线提交包含 Batch 2B（`fdf6d2e1`）。
- 启动实施前按项目规范执行 `task.py start` 并经用户确认后进入编码；**严格按先 Batch 3A 后 Batch 3B 串行交付**。
- 严格遵守零 DDL；历史基线失败 `test_schema_adds_missing_keys_without_rewriting_job_or_file_data`（`mysql/schema.py:554`）明确留待 Schema 专项。

## 2. 分阶段实施清单（按文件分组与依赖顺序）

### Phase 1：配置、模型字段与死导入清理
1. `app/core/config.py` & `.env.example`：
   - 新增配置字段及校验：
     - `translation_batch_queued_stale_seconds: int = 120`（`0` 或 `>= 30`）
     - `periodic_recovery_sweep_enabled: bool = True`
     - `periodic_recovery_sweep_interval_seconds: int = 60`（`0` 或 `>= 15`）
     - `periodic_recovery_sweep_lock_ttl_seconds: int = 120`（`>= 30`）
     - `periodic_recovery_sweep_cooldown_seconds: int = 45`（`>= 0`）
     - `periodic_recovery_sweep_queued_grace_seconds: int = 60`（`>= 10`）
     - `periodic_recovery_sweep_max_jobs_per_run: int = 100`（`>= 1`）
   - 在 `.env.example` 补充上述配置与 `MD2WORD_WORKER_STOP_GRACE_PERIOD=120s`。
2. `app/domains/document_jobs/models.py`：
   - 在 `DocumentJobRecord` 与 `DocumentJobTranslationBatchRecord` 增加可选字段 `dispatched_task_id: str | None = None`。
3. `app/domains/document_jobs/recovery.py`：
   - 删除第 14 行未使用的 `from fastapi import status`。

### Phase 2：翻译批次防卡死与软超时闭环（R-P0-1）
4. `app/domains/document_jobs/repository.py` & `app/infrastructure/persistence/{file,sqlite,mysql}/document_jobs.py`：
   - 扩展 `enqueue_translation_batch(...)` 支持可选 `dispatched_task_id: str | None = None`，并在写入 `status="queued"` 时**强制刷新 `updated_at=utc_now()`**。
5. `app/domains/document_jobs/translation_execution/generation.py`：
   - `TranslationGenerationCoordinator.enqueue_runnable()`：生成唯一 `task_id` 传入 `enqueue_translation_batch(..., dispatched_task_id=task_id)`；调用 `enqueue_with_task_id(...)` 捕获异常后以关键字 `**patch` 调用 `update_translation_batch_if_current(allowed_statuses={"queued"}, ...)` 回退 `status="pending", dispatched_task_id=None, updated_at=now`（不递增 `attempt_count`），记 warning、`break` 并**直接 `return`（不上抛）**；
   - `reset_expired_leases()`：统一 `to_utc()` 比较，补齐 `status == "queued"` 超 `translation_batch_queued_stale_seconds` 原子回退至 `pending`（不递增 `attempt_count`）。
6. `app/domains/document_jobs/translation_execution/_support.py`、`provider_call.py`、`app/domains/translation/document_ir_translator.py`：
   - `provider_call.py:225` 与 `document_ir_translator.py:410,417` 显式 `except SoftTimeLimitExceeded: raise`；
   - `_support.py:24-31` 映射 `SoftTimeLimitExceeded -> "translation_batch_timeout"`；
   - `TranslationBatchRunner` 顶层捕获 `SoftTimeLimitExceeded` 按取消/失败审计 + `self.failures.handle_failure(...)` 收口；
   - 独立检查 `is_worker_shutting_down()`，停机时通过独立可重试中止路径将当前批次释放回 `pending`（绝不混入 `_is_batch_job_canceled` 标 `canceled`）。

### Phase 3：跨进程优雅停机、软超时闭环、预览 `busy` 重试与唯一 `task_id`（R-P0-2 & R-P0-3）
7. `app/domains/document_jobs/stage_lease.py`：
   - 实现内存 Event + `/tmp` 跨进程停机标记文件辅助（`prepare_worker_shutdown_flag` / `request_worker_shutdown` / `cleanup_worker_shutdown_flag` / `is_worker_shutting_down` / `reset_worker_shutdown_for_tests`）；
   - `StageLeaseGuard` 心跳感知停机停止续期并暴露 `should_abort()`。
8. `app/domains/document_jobs/execution.py`、`new_generation.py`、`result_state.py`、`use_cases/{dispatcher,submission,lifecycle_commands,publication}.py`、`app/domains/jobs/mineru_callbacks_router.py`：
   - 新增 `build_document_job_task_id`、`build_translation_batch_task_id` 与基于 `inspect.signature` 的 `enqueue_with_task_id` 兼容辅助；
   - 覆盖全仓 6 处入队点（创建/克隆、重试、新代次 `not replayed`、MinerU 回调续投、恢复补投、翻译批次）持久化唯一 `dispatched_task_id`；
   - 在 `new_generation.py:455` 与 `result_state.py:290` 换代/重试重置 `dispatched_task_id=None`；
   - `lifecycle_commands.py` 取消撤回优先使用 `dispatched_task_id`，为 `None` 时回退历史静态 ID。
9. `app/domains/document_jobs/execution_support.py`、`_failure_policy.py`、`render_execution.py`、`render_result.py`、`preview.py`、`mineru_execution.py`：
   - `DocumentJobLifecycle.mark_timed_out` 增加可选 `expected_stage_lease_token: str | None = None` 并透传 `mark_failed`，同步修复 `execution_support.py:379`；
   - `render_execution.py:822` 与 `preview.py:198` 显式放行 `SoftTimeLimitExceeded`；`render_execution.py:705,1301` 与 `render_result.py:104` 捕获 `SoftTimeLimitExceeded` 转调 `mark_timed_out`（保留同代 `prepared_result` 保护）；
   - `_failure_policy.py` 兜底映射 `SoftTimeLimitExceeded -> document_job_timeout`；
   - `mineru_execution.py:902` 接入 `guard.should_abort()` 与用户取消分支隔离；渲染关键检查点接入 `lease_guard.should_abort()`。
10. `app/workers/document_tasks.py` & `docker/prod/docker-compose.yml`：
    - 注册 `@worker_init`、`@worker_shutting_down`、`@worker_shutdown`、`@worker_process_shutdown` 信号闭环；
    - 新增 `preview_busy_retry_countdown(...)` 覆盖 `running(含 registering)` 与 `pending/failed + next_retry_at > now` 两类 `busy` 状态，在 `run_document_job` 触发有界 Celery `countdown` 重试（以 `job.timeout_at` 为上限，不设小固定 `max_retries=10`，不增 `job.retry_count`）；
    - `docker/prod/docker-compose.yml` 为 `worker` 增加 `stop_grace_period: ${MD2WORD_WORKER_STOP_GRACE_PERIOD:-120s}`。

### Phase 4：集群锁保护的低频周期扫尾（Periodic Sweeper）
11. `app/domains/document_jobs/recovery.py` & `app/composition/document_pipeline.py`：
    - `DocumentJobRecoveryService` 注入可选 `translation_batch_repository`（并在 `composition/document_pipeline.py:206` 装配）；
    - 新增 `PERIODIC_RECOVERY_SWEEP_LOCK_NAME = "document_job_periodic_recovery:sweep"`、`DocumentJobPeriodicRecoveryResult` 与 `PeriodicRecoverySweepStateTracker`；
    - 实现 `run_periodic_recovery_sweep(*, trace_id=None, stop_event=None)`：集群锁互斥 + 冷却 + 专用 Sweeper 判定（覆盖 `<600s` 翻译滞留、过期预览、`timeout_at` 超时、超宽限 `pending`/`queued` 与残留回调）+ CAS 刷新 `updated_at` 与 `dispatched_task_id` 防风暴 + `stop_event` 协作中断。
12. `app/main.py`、`app/services/health_service.py`、`app/composition/health.py`：
    - `app/main.py` lifespan 受控启停低频扫尾守护线程（关闭时 `join(timeout=settings.startup_recovery_shutdown_timeout_seconds)`）；
    - `health_service.py` / `composition/health.py` 在 `dependency_checks` 暴露周期扫尾只读状态摘要。

### Phase 5：物理清理与孤儿对账分布式锁（R-P1-2a）
13. `app/domains/files/cleanup_lock.py`：
    - 新增锁名常量 `FILE_RETENTION_CLEANUP_EXECUTE_LOCK_NAME = "file_retention_cleanup:execute"` 与 `FILE_ORPHAN_RECONCILIATION_EXECUTE_LOCK_NAME = "file_orphan_reconciliation:execute"`（直接复用 `FileRetentionCleanupLockService(repo, lock_name=...)` 既有构造参数）。
14. `app/domains/files/router.py` & `scripts/ops/reconcile_orphan_artifacts.py`：
    - `POST /files/retention/mark-expired`（`L199`）、`POST /files/retention/delete-expired`（`L513`）、`POST /files/retention/cleanup-runs/execute`（`L563`）三者共享 `file_retention_cleanup:execute` 分布式锁，冲突返回 HTTP 409；**`cleanup-runs/execute` 抢锁 409 严禁调用 `record_failed_execute`**；
    - 强化 `_release_cleanup_lock_quietly`（`L962`）捕获 `Exception` 记 warning 并支持 `allow_expired=True`；
    - `POST /files/orphans/reconcile`（`dry_run=False`）与 `scripts/ops/reconcile_orphan_artifacts.py --execute`（通过现有 `build_runtime()`）共享 `file_orphan_reconciliation:execute` 分布式锁，CLI 冲突返回非零退出码并在 `try/finally` 释放锁与关闭 runtime。

### Phase 6：测试补齐、Spec 同步与触及范围中文文档审校
15. 新建 `tests/test_document_job_async_resilience_batch3a.py`，重点覆盖 7 类核心边界：
    1. `enqueue_runnable` 入队失败回退 `pending` 后 `DocumentJob` 仍保持 `running/translating`（不被 `installation.py` 标 `failed`）；
    2. 排队 >120s 后才入队的批次因 `enqueue_translation_batch` 刷新了 `updated_at` 不被 `reset_expired_leases` 误回收，而真正滞留 `queued` 批次可安全回退且 `attempt_count` 不变；
    3. `SoftTimeLimitExceeded` 穿透非分片/分片翻译、渲染、预览/收尾四条路径均准确收口，且失租陈旧 Worker 软超时不误杀已获 `prepared_result` 的任务；
    4. 预览 `busy` 的 `running(registering)` 与 `pending/failed + next_retry_at > now` 两类态，及 `current_retries=20`（MinerU 多次轮询后）仍能正常续投；
    5. 跨进程停机标记文件触发 `StageLeaseGuard` 停续、`should_abort()` 中止下载/渲染/翻译并释租（且不进 `settle_cancellation_if_ready`、不把翻译批次标 `canceled`）；
    6. Periodic Sweeper 对 `<600s` 滞留 `translating`、过期预览、`timeout_at` 过期、`queued` 超宽限任务自愈，多副本抢锁互斥，连续两轮不触发补投风暴；
    7. 唯一 `task_id` 取消后重试/新代次不被旧 revoke 影响 + 历史 `dispatched_task_id=None` 回退撤回；`mark-expired`/`delete-expired`/`cleanup-runs/execute` 互斥 409 且不篡改并发 `run_id` 历史；CLI `--execute` 与 API `orphans/reconcile` 互斥、`dry_run=True` 不阻塞。
    - 保留 `tests/test_document_job_cancellation_settlement.py:129,200` 历史回退断言不变。
16. 同步更新受影响的 `.trellis/spec/backend/` 规约文档，并对所有触及 Python 文件执行中文注释/docstring 审校。

---

## 3. 验证矩阵（Verification Matrix，已核实全部测试路径真实存在）

### V1：本批次核心定向单测
```bash
.venv/bin/python -m unittest \
  tests/test_document_job_async_resilience_batch3a.py \
  tests/test_document_job_cancellation_settlement.py \
  tests/test_document_job_stage_lease.py \
  tests/test_startup_recovery_readiness.py \
  tests/test_translation_integrity_execution.py \
  tests/test_translation_batch_failure_semantics.py \
  tests/test_translation_batch_repository.py \
  tests/test_translation_batch_workflow.py \
  tests/test_worker_failure_policy.py \
  tests/test_document_worker_entrypoint.py
```

### V2：受影响领域回归（预览、阶段执行、清理锁、保留期、孤儿对账、队列）
```bash
.venv/bin/python -m unittest \
  tests/test_word_preview_compatibility.py \
  tests/test_word_preview_historical_replay.py \
  tests/test_b1_preview_rollback.py \
  tests/test_document_job_execution_stages.py \
  tests/test_callback_message_lease_concurrency.py \
  tests/test_database_job_repository.py \
  tests/test_artifact_retention.py \
  tests/test_orphan_artifact_reconciliation.py \
  tests/test_db_queue_oom_ssrf_batch4b.py
```

### V3：接口契约、导入隔离与仓库卫生
```bash
.venv/bin/python -m unittest tests/test_openapi_export.py
.venv/bin/python -c "import sys, app.domains.document_jobs.recovery; assert 'fastapi' not in sys.modules"
.venv/bin/python scripts/ops/check_repository_hygiene.py
```

### 显式排除项
- `tests/test_document_job_list_query_v2_writers.py::MysqlV2WriterShapeTests::test_schema_adds_missing_keys_without_rewriting_job_or_file_data`（历史 `mysql/schema.py:554` 既有失败，留待 Schema 专项，不在 Batch 3A 验证或修复范围内）。
