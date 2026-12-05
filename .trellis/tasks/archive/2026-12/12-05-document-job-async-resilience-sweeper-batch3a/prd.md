# PRD — Batch 3A：异步防卡死、停机软超时闭环、集群低频扫尾与清理并发锁

## 1. 背景与目标

在前置批次（Batch 1 回调与生产护栏、Batch 2A 事件一致性与窄查询、Batch 2B 阶段租约与写保护）完成并归档后，系统在长时间运行的生产异步链路与运维并发清理场景中仍存在 5 类已实证确认的高优可靠性缺口：

1. **翻译批次 `queued` 永滞与软超时租约悬挂（R-P0-1）**：
   - `TranslationGenerationCoordinator.enqueue_runnable()` 先通过 `enqueue_translation_batch()` 将批次持久化为 `status="queued"`（`lease_expires_at=None` 且当前三端未刷新 `updated_at`），再调用 `translation_batch_task_queue.enqueue()`，缺少异常回退；且 `reset_expired_leases()` 仅回收 `running` 状态，导致 Broker 抖动或提交后崩溃时批次永久卡死在 `queued`。
   - 翻译批次执行器 `TranslationBatchRunner` 与分片执行 `execute_single_item_chunked` 的内层 `except Exception` 会吞掉 Celery `SoftTimeLimitExceeded` 或漏捕外层软超时，造成 `running` 租约悬挂至 900s TTL 才自然过期。
2. **Word 预览并发 `busy` 脱离 Celery 重试闭环（R-P0-2）**：
   - 渲染收尾 `finish_prepared_result` 在 `StageLeaseGuard` 退出后执行预览；若并发 Worker 遭遇 `PreviewClaim.disposition == "busy"`（包括 `running(registering)` 持锁态及 `pending/failed + next_retry_at > now` 退避等待态），返回 `status="running", stage="uploading", stage_lease=None`，`run_document_job` 因 `stage_lease is None` 直接 ACK 退出，若持锁 Worker 在预览期间崩溃则无人接管。
3. **Worker 停机强杀、渲染/预览软超时误分类与 `task_id` 静态复用（R-P0-3）**：
   - 生产编排 `docker/prod/docker-compose.yml` 的 `worker` 未配置 `stop_grace_period`（默认 10s 即 `SIGKILL`），且 Celery 默认 `prefork` 池下 `worker_shutting_down` 仅在 MainProcess 触发，子进程无法协作停止租约续期与长循环。
   - 渲染、预览与收尾链路未把 `SoftTimeLimitExceeded` 统一转入带租约令牌校验的 `mark_timed_out`，导致软超时被误归类为 `document_job_unexpected_error` / `oss_failed` / `preview_unexpected_error`，或陈旧 Worker 越权覆盖已选结果。
   - `CeleryDocumentJobTaskQueue` 与 `CeleryDocumentTranslationBatchTaskQueue` 使用静态 `task_id`（`document-job-{job_id}` / `document-translation-batch-{batch_id}`），取消时 `revoke` 广播后，同任务后续重试、新代次、MinerU 回调投递或回放可能被 Celery Worker 撤销集合静默丢弃。
4. **运行期无集群级低频周期扫尾（Periodic Sweeper）**：
   - 当前恢复逻辑仅在 API 启动（`app/main.py`）和 Worker 启动（`worker_ready`）时运行一次；运行期间若发生 API 落库后入队前崩溃、Broker 瞬断丢消息或 Worker 进程意外退出，滞留的 `pending`/`queued`/`running`/预览/翻译批次及回调消息在容器重启前无法自愈。
5. **物理清理与孤儿对账缺失分布式并发锁 + Worker 无谓引入 FastAPI（R-P1-2a）**：
   - 现有 `file_retention_cleanup_locks` 仅保护了 `scheduler-dry-run`，而真正执行写/删的 `POST /files/retention/mark-expired`、`POST /files/retention/delete-expired`、`POST /files/retention/cleanup-runs/execute`、`POST /files/orphans/reconcile`（非 dry-run）与 CLI 对账脚本均未持有分布式锁，并发执行存在重复扫描、对象争用与历史记录互相覆盖风险。
   - `app/domains/document_jobs/recovery.py:14` 存在未使用的 `from fastapi import status`，导致 Worker 进程启动时无谓加载 FastAPI。

本批次（Batch 3A）目标是在 **零 DDL、保持现有对外 API 契约与既有 Spec 不变** 的前提下，闭环上述全部 5 类问题，并为后续 Batch 3B（热路径全表扫与锁/内存优化）提供稳定的异步恢复基座。

## 2. 范围边界（In Scope / Out of Scope）

### In Scope
- **翻译批次防卡死与软超时处理（R-P0-1）**：
  - 三端 `enqueue_translation_batch()` 写入 `status="queued"` 时强制刷新 `updated_at=utc_now()` 并支持可选 `dispatched_task_id`；
  - `enqueue_runnable()` 入队失败原子回退 `queued -> pending`（不递增 `attempt_count`）、记日志并安全 `break/return`（绝不向上抛破坏 `installation.py` / `provider_call.py`）；
  - `reset_expired_leases()` 覆盖滞留超时的 `queued` 批次回收（独立阈值默认 `120s`，不消耗 `attempt_count`，所有时间比较统一 `to_utc()`）；
  - `provider_call.py` 与 `document_ir_translator.py` 放行并捕获 `SoftTimeLimitExceeded`，映射错误码 `translation_batch_timeout` 并复用现有 `failures.handle_failure(...)` 释放租约（独立处理 Worker 停机可重试中止，绝不误标 `canceled`）。
- **预览 `busy` 受控 Celery 重试（R-P0-2）**：
  - `run_document_job` 识别 `running + uploading + prepared_result + word_preview_state` 下处于 `busy` 的两类状态（`running(含 registering)` 与 `pending/failed + next_retry_at > now`），以 `job.timeout_at`（与 `run_deadline_at`）为上限计算有界 `countdown` 安排 Celery 重试（不增加 `job.retry_count`，不设过小固定 `max_retries` 以免与 MinerU 轮询冲突）。
- **Worker 优雅停机、渲染/预览软超时归类与唯一 `task_id`（R-P0-3）**：
  - 生产 `docker-compose.yml` 增加 `stop_grace_period` 配置（默认 `120s`）；
  - 采用“内存 Event + `/tmp` 跨进程停机标记文件”机制适配 Celery 默认 `prefork` 池，联动 `StageLeaseGuard` 停续释锁及下载/渲染/翻译检查点安全让出（与用户取消分支严格隔离）；
  - 扩展 `DocumentJobLifecycle.mark_timed_out(..., expected_stage_lease_token=...)`，并在 `render_execution.py`、`render_result.py`、`preview.py` 全面闭合 `SoftTimeLimitExceeded`；
  - 为主任务与翻译批次引入按次唯一 `task_id` 与持久化 `dispatched_task_id`（JSON payload 可选字段，零 DDL），覆盖全仓 6 处入队点（含 `mineru_callbacks_router.py`）、换代清零、旧测试桩 `inspect.signature` 兼容及历史 `None` 回退撤回。
- **集群锁保护的低频周期扫尾（Periodic Sweeper）**：
  - 复用 `file_retention_cleanup_locks` 独立命名空间 `document_job_periodic_recovery:sweep`（零 DDL）；
  - 向 `DocumentJobRecoveryService` 注入可选 `translation_batch_repository`，通过 Sweeper 专用判定与 CAS 刷新 `updated_at` 的补投路径，覆盖 `<600s` 的翻译批次滞留、预览租约过期、`timeout_at` 超时、`pending`/`queued` 落库未入队及残留回调，同时避免每 60s 补投风暴；
  - API lifespan 受控低频守护线程（默认 60s 间隔、45s 冷却、120s 锁 TTL、单轮上限 100），完整支持停机 `stop_event` 协作退出、开关关闭与 `HealthService` 观测。
- **物理清理与孤儿对账执行互斥锁 + 死导入清理（R-P1-2a）**：
  - `mark-expired`、`delete-expired`、`cleanup-runs/execute` 共享 `file_retention_cleanup:execute` 分布式锁，冲突返回 HTTP 409 且不覆写同 `run_id` 历史；
  - `POST /files/orphans/reconcile`（`dry_run=False`）与 CLI `scripts/ops/reconcile_orphan_artifacts.py --execute` 共享 `file_orphan_reconciliation:execute` 分布式锁；
  - 清理 `recovery.py:14` 未使用导入 `from fastapi import status`。

### Out of Scope（明确不做）
- **任何数据库 DDL 变更**（不新增表、不加列、不改索引、不修改 `MYSQL_SCHEMA_VERSION`）。
- **历史基线失败修复**：`tests/test_document_job_list_query_v2_writers.py::MysqlV2WriterShapeTests::test_schema_adds_missing_keys_without_rewriting_job_or_file_data`（历史 `mysql/schema.py:554` 既有失败）明确留待后续 Schema 专项处理。
- **热路径全表扫描、`FOR UPDATE` 只读降级、上传全局锁拆分、`_write_job` 写放大与 OOM 流式改造**：归入紧邻的 **Batch 3B**（必须严格按先 3A 后 3B 顺序交付）。
- **新增外部基础设施**：不引入 Celery Beat 独立部署服务。

## 3. 验收标准（Acceptance Criteria）

1. **AC-1 翻译批次 `queued` 永滞消除且不误伤正常任务**：
   - `enqueue_runnable()` 遇 Broker 入队异常时原子回退 `queued -> pending`（不递增 `attempt_count`）、中止本轮投递且**不向上抛**，确保 `DocumentJob` 保持 `running/translating` 不被误标 `failed`；
   - 三端 `enqueue_translation_batch()` 落盘 `queued` 时强制刷新 `updated_at`，排队等待 >120s 后刚入队的正常批次不会被 `reset_expired_leases()` 误回收；
   - 真正滞留超 `translation_batch_queued_stale_seconds` 的 `queued` 批次被安全回退至 `pending`（不递增 `attempt_count`）并允许重新投递。
2. **AC-2 翻译、渲染与预览 `SoftTimeLimitExceeded` 准确收口**：
   - `SoftTimeLimitExceeded` 穿透非分片 `provider.translate`、分片 `execute_single_item_chunked` 时不被内层吞为 `RuntimeError`，统一映射 `translation_batch_timeout` 并通过 `failures.handle_failure` 释放租约；
   - 渲染（`render_execution.py`）与预览/收尾（`preview.py` / `render_result.py`）收到 `SoftTimeLimitExceeded` 时调用带 `expected_stage_lease_token` 的 `mark_timed_out`（`error_code="document_job_timeout"`），且陈旧失租 Worker 软超时不会误杀已选定 `prepared_result` 或已换代任务。
3. **AC-3 预览 `busy` 全状态自动接管闭环**：
   - `run_document_job` 对 `running(含 registering)` 与 `pending/failed + next_retry_at > now` 两类 `busy` 状态均触发带 `countdown` 的 Celery 重试，不递增 `job.retry_count`；
   - 在经历 20+ 次 MinerU 轮询后首次遇预览 `busy` 仍可正常重试，超过 `job.timeout_at` 或离开 `running/uploading` 后立即停止。
4. **AC-4 `prefork` 跨进程优雅停机与唯一 `task_id`**：
   - `docker/prod/docker-compose.yml` 为 `worker` 配置默认 `120s` 的 `stop_grace_period`；
   - MainProcess 收到 `worker_shutting_down` 创建停机标记文件后，prefork 子进程内 `StageLeaseGuard` 立即停止续期、检查点安全中止并释放租约，且不会误触发用户取消结算（`settle_cancellation_if_ready`）或把翻译批次标成 `canceled`；
   - 全仓 6 处入队点均支持唯一 `task_id` 与落盘 `dispatched_task_id`，换代/重试正确重置，取消后重试/新代次不被旧 revoke 吞掉；`dispatched_task_id=None` 的历史记录取消时仍兼容回退撤回旧静态 `task_id`。
5. **AC-5 集群锁保护的低频周期扫尾**：
   - 多实例并发仅 1 实例获取 `document_job_periodic_recovery:sweep` 锁，其余跳过；
   - 能在 `<600s` 内自愈滞留翻译批次、过期预览租约、`timeout_at` 过期任务、超宽限 `pending`/`queued` 任务及残留回调，同时绝不干扰持有活跃 `stage_lease` 或活跃预览租约的正常任务，且通过 CAS 刷新 `updated_at` 杜绝每 60s 重复补投风暴；
   - 应用关闭时在 `startup_recovery_shutdown_timeout_seconds` 内干净退出，不泄漏线程或挂锁；支持通过配置关闭。
6. **AC-6 清理/孤儿对账并发锁与死导入清理**：
   - `mark-expired`、`delete-expired`、`cleanup-runs/execute` 共享 `file_retention_cleanup:execute` 互斥锁，并发返回 HTTP 409 且 `cleanup-runs/execute` 抢锁 409 不覆写同 `run_id` 历史；
   - `POST /files/orphans/reconcile`（`dry_run=False`）与 CLI `scripts/ops/reconcile_orphan_artifacts.py --execute` 共享 `file_orphan_reconciliation:execute` 互斥锁，CLI 冲突返回非零退出码并确保 `runtime.close()`；`dry_run=True` 只读不阻塞；
   - `app/domains/document_jobs/recovery.py` 不再导入 `fastapi`。
7. **AC-7 零回归与代码卫生**：
   - 全部新增/变更定向测试通过，V1/V2/V3 真实回归矩阵通过；历史基线失败单独记录不混同。
