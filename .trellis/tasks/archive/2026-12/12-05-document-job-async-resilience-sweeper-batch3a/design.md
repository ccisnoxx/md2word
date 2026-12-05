# Design — Batch 3A：异步防卡死、停机软超时闭环、集群低频扫尾与清理并发锁

## 1. 总体架构与零 DDL 原则

本批次全部改动位于应用层、Worker 运行时、编排配置与持久化 payload 兼容字段，**不修改任何 MySQL/SQLite 表结构与 `MYSQL_SCHEMA_VERSION`**。所有集群互斥均复用既有 `file_retention_cleanup_locks` 原子租约表（主键 `lock_name` + `fencing_token` + `expires_at` + `cooldown`），通过独立 `lock_name` 命名空间隔离职责。

```mermaid
flowchart LR
    API["API Lifespan<br/>Periodic Sweeper 线程"] -->|"try_acquire_lock<br/>document_job_periodic_recovery:sweep"| LockDB[("file_retention_cleanup_locks")]
    API -->|"窄查询活跃任务 + 回调 + 翻译批次"| RecSvc["DocumentJobRecoveryService"]
    RecSvc -->|"Sweeper 专用 CAS 刷 updated_at<br/>+ 唯一 task_id 入队"| CeleryQ["Celery Queue"]
    CeleryQ --> MainW["Celery MainProcess<br/>worker_init / worker_shutting_down"]
    MainW -->|"写入 /tmp 停机标记文件"| Flag[("Shutdown Flag File")]
    Flag --> SubW["Prefork Worker 子进程<br/>StageLeaseGuard + 检查点让出"]
    SubW -->|"SoftTimeLimitExceeded -> mark_timed_out(lease_token)"| RenderExec["Render / Preview / Result"]
    SubW -->|"Preview busy (running/next_retry_at) -> countdown retry"| DocTasks["run_document_job"]
    SubW -->|"SoftTimeLimitExceeded -> translation_batch_timeout"| TransRun["TranslationBatchRunner"]
    Admin["Admin API (mark/delete/execute/reconcile)<br/>+ Ops CLI (--execute)"] -->|"try_acquire_lock<br/>独立清理/对账锁"| LockDB
```

---

## 2. 模块级详细设计

### 2.1 R-P0-1：翻译批次 `queued` 永滞修复与软超时闭环

#### 问题定位
- `app/domains/document_jobs/translation_execution/generation.py:389-435`：`TranslationGenerationCoordinator.enqueue_runnable()` 调用 `enqueue_translation_batch(...)` 持久化 `status="queued"` 后调用 `translation_batch_task_queue.enqueue(...)`，无异常回退。
- `app/infrastructure/persistence/{file,sqlite,mysql}/document_jobs.py` 中三端 `enqueue_translation_batch()` 仅更新 `status="queued"` 与租约字段，**未刷新 `updated_at`** 且不支持写入 `dispatched_task_id`。若某批因并发上限 `4` 在 `pending` 排队超 120s 后才入队，按旧 `updated_at` 判定会立即被误回收。
- `app/domains/document_jobs/translation_execution/installation.py:100-104` 外层 `except Exception` 直接调用 `fail_stage_attempt`；`provider_call.py:344` 在成功分支内调用 `finalize() -> enqueue_runnable()`。若 `enqueue_runnable()` 回退后再向上抛异常，会误将整个任务写死为 `failed` 或误伤已成功批次。
- `app/domains/document_jobs/translation_execution/provider_call.py:225` 与 `app/domains/translation/document_ir_translator.py:410,417` 内层 `except Exception` 会把 `SoftTimeLimitExceeded`（继承 `Exception`）吞为 `RuntimeError`；`_support.py:24-31` 未映射 `SoftTimeLimitExceeded`；且 `DocumentJobTranslationBatchRecord`（`models.py:408-446`）无 `next_retry_at` 字段。

#### 设计方案
1. **三端 `enqueue_translation_batch()` 刷新 `updated_at` 并持久化 `dispatched_task_id`**：
   - 扩展 `app/domains/document_jobs/repository.py:467-475` 及 `file`/`sqlite`/`mysql` 三端 `enqueue_translation_batch(...)`：
     - 新增可选参数 `dispatched_task_id: str | None = None`；
     - 写入 `status="queued"` 时**强制刷新 `updated_at=utc_now()`**，并写入 `dispatched_task_id`、清空 `lease_owner=None, leased_at=None, lease_expires_at=None`。
2. **入队失败原子回退且绝不上抛（`generation.py::enqueue_runnable`）**：
   - 入队前生成唯一 `task_id = build_translation_batch_task_id(candidate.id, attempt_count=candidate.attempt_count)` 并传入 `enqueue_translation_batch(..., dispatched_task_id=task_id)`；
   - 包裹 `enqueue_with_task_id(self.deps.translation_batch_task_queue, queued.id, trace_id=trace_id, task_id=task_id)`；
   - 捕获异常后立即以关键字参数调用 `update_translation_batch_if_current`（注意真实签名为 `**patch: Any`）：
     ```python
     self.deps.translation_batch_repository.update_translation_batch_if_current(
         queued.id,
         allowed_statuses={"queued"},
         expected_generation=job.retry_count,
         expected_attempt_count=queued.attempt_count,
         status="pending",
         dispatched_task_id=None,
         updated_at=utc_now(),
     )
     ```
   - **不递增 `attempt_count`**；记录含 `trace_id`/`job_id`/`batch_id`/`error_type` 的 warning 日志，执行 `break` 中止本轮剩余投递并 **直接 `return`（严禁向上抛）**，交由后续同代 `finalize()` 或周期扫尾补投。
3. **滞留 `queued` 批次超时回收（`generation.py::reset_expired_leases`）**：
   - `Settings` 新增：`translation_batch_queued_stale_seconds: int = 120`（环境变量 `TRANSLATION_BATCH_QUEUED_STALE_SECONDS`，允许 `0` 或 `>= 30`，`0` 禁用 `queued` 回收）。
   - `reset_expired_leases()` 对 `batch.lease_expires_at` 与 `batch.updated_at` 统一使用 `to_utc()` 比较：
     - 既有分支：`batch.status == "running"` 且 `lease_expires_at <= now` 照旧回收；
     - 新增分支：当阈值 `> 0` 且 `batch.status == "queued"` 且 `to_utc(batch.updated_at) <= now - timedelta(seconds=stale_seconds)` 时，通过 `update_translation_batch_if_current(..., allowed_statuses={"queued"}, expected_generation=job.retry_count, expected_attempt_count=batch.attempt_count, status="pending", dispatched_task_id=None, updated_at=now)` 原子回退至 `pending`（不递增 `attempt_count`，CAS 避免与刚进入 `running` 的 Worker 竞态）。
4. **翻译批次软超时穿透与停机独立中止（`provider_call.py`、`document_ir_translator.py`、`_support.py`）**：
   - 在 `provider_call.py:225` 与 `document_ir_translator.py:410,417` 内层 `except Exception:` 前显式增加 `except SoftTimeLimitExceeded: raise`；
   - 在 `app/domains/document_jobs/translation_execution/_support.py:24-31` 将 `SoftTimeLimitExceeded` 映射为 `"translation_batch_timeout"`；
   - 在 `TranslationBatchRunner`（`provider_call.py`）顶层捕获 `SoftTimeLimitExceeded`：
     - 若批次已进入 `succeeded` 后的收尾阶段直接返回；
     - 若任务已取消或换代走 `cancel_batch` + `settle_cancellation_if_ready`；
     - 否则在 `not audit_started` 时补记失败审计，并直接复用 `self.failures.handle_failure(...)` 完成租约释放与失败/可重试落盘（遵循现有模型字段，不引入虚构的 `next_retry_at`）；
   - **停机检查与取消检查严格隔离**：绝不把 `is_worker_shutting_down()` 塞入 `_is_batch_job_canceled`（避免抛 `TranslationCanceledError` 永久标 `canceled`），而是定义独立的 `_WorkerShutdownAbort` 异常，在调用前后/分片边界检测到停机时抛出，顶层捕获后直接以 CAS 将当前 `running` 批次释放回 `pending`（清除 `lease_owner`/`leased_at`/`lease_expires_at`/`dispatched_task_id`，不递增 `attempt_count`），由健康副本即时接管。

---

### 2.2 R-P0-2：Word 预览 `busy` 脱离 Celery 重试闭环

#### 问题定位
- `app/domains/document_jobs/preview_state.py:269-281`：`claim_preview` 返回 `busy` 包含两类状态：
  1. `run.status == "running"` 且 `lease_expires_at > now`（含 `artifact_stage == "registering"`，`next_retry_at` 此时为 `None`）；
  2. `run.status in {"pending", "failed"}` 且 `run.next_retry_at is not None and run.next_retry_at > now`。
- `app/workers/document_tasks.py:69-129`：`stage_lease_retry_countdown` 位于 `document_tasks.py`（无 `STAGE_LEASE_RETRY_MAX_ATTEMPTS` 常量），且 `run_document_job` 配置 `max_retries=None`，MinerU 轮询、阶段租约重试与预览 `busy` 重试**共用 `_task.request.retries`**。若给预览 `busy` 设置小固定 `max_retries=10`，经历 10+ 次 MinerU 轮询后首次遇预览 `busy` 将直接拒重试失败。

#### 设计方案
1. 在 `app/workers/document_tasks.py`（紧邻 `stage_lease_retry_countdown`）新增纯判定函数 `preview_busy_retry_countdown(job, *, now=None, min_countdown=2, max_countdown=30) -> int | None`：
   - 前置公共条件（全部满足才考虑续投）：
     1. `job.status == "running"` 且 `job.stage == "uploading"`；
     2. `not job.is_deleting_or_deleted` 且 `job.archived_at is None`；
     3. `job.prepared_result is not None` 且 `job.word_preview_state is not None`；
     4. `job.timeout_at is None or to_utc(job.timeout_at) > checked_now`；
   - 两类 `busy` 状态全覆盖（`run = job.word_preview_state.current_run`）：
     - **类型 A（`run.status == "running"`，含 `artifact_stage == "registering"`）**：
       - 若 `run.lease_expires_at is not None and to_utc(run.lease_expires_at) > checked_now` 且 `to_utc(run.run_deadline_at) > checked_now`：取 `target = min(to_utc(run.lease_expires_at), to_utc(run.run_deadline_at))`，计算 `ceil((target - checked_now).total_seconds()) + 1` 并钳位到 `[min_countdown, max_countdown]`；
       - 若 `lease_expires_at` 或 `run_deadline_at` 恰好在返回前后已过期（`<= checked_now`）：返回 `min_countdown`，立即再投一次以触发 `claim_preview` 接管或超时收尾，防止在边界瞬间脱手；
     - **类型 B（`run.status in {"pending", "failed"}` 且 `run.next_retry_at is not None`）**：
       - 当 `to_utc(run.next_retry_at) > checked_now` 且 `to_utc(run.run_deadline_at) > checked_now`：按 `to_utc(run.next_retry_at)` 计算 `countdown` 并钳位到 `[min_countdown, max_countdown]`；若已到重试点且未超 deadline 返回 `min_countdown`。
2. 在 `app/workers/document_tasks.py::run_document_job`：
   - 当 `stage_lease_retry_countdown(job)` 返回 `None` 后，调用 `preview_busy_retry_countdown(job)`；
   - 若返回有效 `countdown`，**沿用 `stage_lease_retry_countdown` 的总超时上界策略**（不设硬编码 `max_retries=10`！以 `job.timeout_at` 作为自然绝对边界；仅在 `job.timeout_at is None` 时按与总超时成比例的动态安全上限兜底），调用 `raise _task.retry(countdown=countdown)`；
   - 不递增 `job.retry_count`，不改写主任务状态。

---

### 2.3 R-P0-3：Celery `prefork` 跨进程优雅停机、软超时闭环与唯一 `task_id`

#### 2.3.1 适配 Celery `prefork` 的跨进程停机协作与容器宽限期
- **根因约束（已实证 `celery==5.6.3`）**：`docker/prod/docker-compose.yml:72` -> `scripts/dev/run_document_worker.py:51-56` 运行默认 `prefork` 池；`worker_shutting_down` 仅在 `MainProcess` 触发，子进程内存隔离，且 `worker_process_shutdown` 在当前任务结束后才触发。
- **跨进程方案（零外部依赖，兼容 `read_only: true` 容器）**：
  1. **`docker/prod/docker-compose.yml` & `.env.example`**：`worker` 服务新增 `stop_grace_period: ${MD2WORD_WORKER_STOP_GRACE_PERIOD:-120s}`。
  2. **`app/domains/document_jobs/stage_lease.py`**：提供进程协作停机辅助：
     - `_WORKER_SHUTDOWN_EVENT = Event()` 与环境变量名 `WORKER_SHUTDOWN_FLAG_ENV = "MD2WORD_WORKER_SHUTDOWN_FLAG_PATH"`；
     - `prepare_worker_shutdown_flag() -> Path`：在可写临时目录（优先 `TMPDIR` / `tempfile.gettempdir()`，位于容器可写 `/tmp` tmpfs）生成本次 Worker 主进程专属路径 `md2word-worker-shutdown-{pid}-{nonce}.flag`，先清理残留并写入 `os.environ[WORKER_SHUTDOWN_FLAG_ENV]`；
     - `request_worker_shutdown()`：置位 `_WORKER_SHUTDOWN_EVENT`，若环境变量指向路径非空则原子创建该标记文件；
     - `cleanup_worker_shutdown_flag()`：移除标记文件并清理环境变量；
     - `is_worker_shutting_down() -> bool`：`_WORKER_SHUTDOWN_EVENT.is_set()` 或环境变量指定路径存在（`os.path.exists` 开销微秒级，100% 穿透 `prefork` 子进程内存隔离，且单测/solo/threads 模式可直接用 `request_worker_shutdown()` / `reset_worker_shutdown_for_tests()`）。
  3. **`app/workers/document_tasks.py` 信号接入**：
     - `@worker_init.connect`（MainProcess、fork 前）：调用 `prepare_worker_shutdown_flag()`，所有 fork 子进程自动继承环境变量；
     - `@worker_shutting_down.connect`：调用 `request_worker_shutdown()` 并记结构化 info 日志；
     - `@worker_shutdown.connect`：调用 `cleanup_worker_shutdown_flag()`；
     - `@worker_process_shutdown.connect`：兜底置位子进程 `_WORKER_SHUTDOWN_EVENT`。
  4. **检查点联动与取消分支隔离**：
     - `StageLeaseGuard` 心跳线程在每次循环与续期前检查 `is_worker_shutting_down()`，停机即停止续期，并暴露 `should_abort() -> bool`（`self.lease_lost.is_set() or is_worker_shutting_down()`）；
     - `mineru_execution.py:902` 改为 `if (guard.lease_lost.is_set() or guard.should_abort()) and not self._is_parse_attempt_canceled(latest):`，直接返回当前 `running` 快照并退出 `StageLeaseGuard` 释放租约，**绝不误入 `settle_cancellation_if_ready`**；
     - 渲染前/中关键检查点检查 `lease_guard.should_abort()` 及时退出释锁。

#### 2.3.2 全链路 `SoftTimeLimitExceeded` 分类修复与租约防误杀
1. **`app/domains/document_jobs/execution_support.py:354-362,379`**：
   - 扩展 `DocumentJobLifecycle.mark_timed_out(self, job, *, trace_id=None, expected_stage_lease_token: str | None = None)`，将 `expected_stage_lease_token` 透传给 `self.mark_failed(...)`（保持 `allow_prepared_result=True` 不变）；同步修复 `L379` 透传 lease token，彻底杜绝失租陈旧 Worker 软超时越权误杀已接管或已选定 `prepared_result` 的任务。
2. **`app/domains/document_jobs/render_execution.py:705,822,1301`**：
   - `L822`（`_load_render_inputs`）显式 `except SoftTimeLimitExceeded: raise` 避免被内层转换吞掉；
   - `L705` 与 `L1301` 在 `except Exception as exc:` 前优先 `except SoftTimeLimitExceeded:`，调用 `self.lifecycle.mark_timed_out(attempt, trace_id=trace_id, expected_stage_lease_token=lease_token)`；若返回终态 `failed` 则 `lease_guard.mark_released()`，若 CAS 返回 `running` 且同代已存在 `prepared_result` 则转交 `finish_prepared_after_lease` 保护已生成成果。
3. **`app/domains/document_jobs/preview.py:198` & `render_result.py:104`**：
   - `preview.py:198` 显式 `except SoftTimeLimitExceeded: raise`（避免被误记为 `preview_unexpected_error`）；
   - `render_result.py:104` 在 `except Exception` 前优先 `except SoftTimeLimitExceeded:` 调用 `self.lifecycle.mark_timed_out(job, trace_id=trace_id)`。
4. **`app/domains/document_jobs/_failure_policy.py`**：兜底将 `SoftTimeLimitExceeded` 映射为 `document_job_timeout`。

#### 2.3.3 `task_id` 按次唯一化、全仓 6 处入队覆盖与向后兼容
- **零 DDL 模型扩展**：`DocumentJobRecord` 与 `DocumentJobTranslationBatchRecord`（`app/domains/document_jobs/models.py`）新增可选字段 `dispatched_task_id: str | None = None`（已核实两模型均无 `extra="forbid"`，`DocumentJobResponse` 自动忽略未知字段，不改变 OpenAPI 与 `publication.py` 摘要语义）。
- **生成函数与兼容投递辅助（`app/domains/document_jobs/execution.py`）**：
  - `build_document_job_task_id(job_id: str, *, generation: int) -> str` -> `f"document-job-{job_id}-g{generation}-{uuid4().hex[:8]}"`；
  - `build_translation_batch_task_id(batch_id: str, *, attempt_count: int) -> str` -> `f"document-translation-batch-{batch_id}-a{attempt_count}-{uuid4().hex[:8]}"`；
  - `enqueue_with_task_id(queue, entity_id, *, trace_id=None, run_inline=False, task_id=None)`：通过 `inspect.signature(queue.enqueue)` 检测是否支持 `task_id` / `run_inline`，完全兼容 `tests/test_startup_recovery_readiness.py:37`（`_DummyQueue`）与 `tests/test_document_job_cancellation_settlement.py:41`（`_RecordingQueue`）等无 `task_id` 参数的既有测试桩。
- **全仓 6 处入队点与换代清理全覆盖**：
  1. `use_cases/submission.py` / `use_cases/dispatcher.py`（`create_job`、`clone_job`）：落盘前或入队前写入唯一 `dispatched_task_id` 并带 `task_id` 入队；
  2. `use_cases/lifecycle_commands.py`（`retry_job`）+ `result_state.py:290`：换代重置时必清 `dispatched_task_id=None`，入队前落盘新代次唯一 `dispatched_task_id`；
  3. `use_cases/publication.py:198-221`（`request_new_generation`）+ `new_generation.py:455`：`accept_new_generation` 显式清 `dispatched_task_id=None`（不污染 `extra="forbid"` 的 `NewGenerationSubmission` 摘要）；仅在 `not replayed` 时生成新 `dispatched_task_id` 并带 `task_id` 入队；
  4. `app/domains/jobs/mineru_callbacks_router.py:55`：回调触发续投时生成新唯一 `task_id`（更新/透传）防撞上历史已撤销 ID；
  5. `app/domains/document_jobs/recovery.py`（`execute_replay` 及周期扫尾补投）：生成新唯一 `task_id` 并通过 CAS 更新 `dispatched_task_id` 后投递；
  6. `app/domains/document_jobs/translation_execution/generation.py`（`enqueue_runnable`）：同事务写入 `queued` + `dispatched_task_id` 后投递。
- **取消撤回与历史测试契约兼容（`use_cases/lifecycle_commands.py`）**：
  - 撤回主任务：优先撤回 `job.dispatched_task_id`，若为 `None` 回退撤回 `f"document-job-{job.id}"`；
  - 撤回翻译批次：优先撤回 `batch.dispatched_task_id`，若为 `None` 回退撤回 `f"document-translation-batch-{batch.id}"`；
  - **测试核对**：`tests/test_document_job_cancellation_settlement.py:129`（配置 `worker_backend="disabled"`，`dispatched_task_id=None`）与 `L200` 均自然走回退路径保持原样通过，额外在 Batch 3A 新单测覆盖真实入队后的唯一 `dispatched_task_id` 撤回与取消后重试/新代次不被旧 revoke 影响。

---

### 2.4 集群锁保护的低频周期扫尾（Periodic Sweeper）

#### 配置项（`app/core/config.py` + `.env.example`）
| 配置字段 | 环境变量 | 默认值 | 说明与护栏 |
| :--- | :--- | :--- | :--- |
| `periodic_recovery_sweep_enabled` | `PERIODIC_RECOVERY_SWEEP_ENABLED` | `True` | 总开关；仅在 `document_jobs_worker_backend == "celery"` 且 `startup_recovery_mode != "disabled"` 且 `interval > 0` 时启动后台线程 |
| `periodic_recovery_sweep_interval_seconds` | `PERIODIC_RECOVERY_SWEEP_INTERVAL_SECONDS` | `60` | 扫尾周期秒数；`0` 等价关闭，正值下限 `15` |
| `periodic_recovery_sweep_lock_ttl_seconds` | `PERIODIC_RECOVERY_SWEEP_LOCK_TTL_SECONDS` | `120` | 集群锁 TTL（复用 `file_retention_cleanup_locks`，下限 `30`） |
| `periodic_recovery_sweep_cooldown_seconds` | `PERIODIC_RECOVERY_SWEEP_COOLDOWN_SECONDS` | `45` | 集群成功冷却窗（下限 `0`）；注：`suppress_if_active_or_recent_lock_names` 复用本次传入的 `cooldown_seconds`（当为 `0` 时仅抑制 `active` 锁） |
| `periodic_recovery_sweep_queued_grace_seconds` | `PERIODIC_RECOVERY_SWEEP_QUEUED_GRACE_SECONDS` | `60` | `pending`/`queued` 宽限期（下限 `10`），仅超宽限未被领取才补投 |
| `periodic_recovery_sweep_max_jobs_per_run` | `PERIODIC_RECOVERY_SWEEP_MAX_JOBS_PER_RUN` | `100` | 单轮最大扫描/处理数（下限 `1`） |

#### 依赖装配与 Sweeper 专用判定（解决 600s 门禁与补投风暴）
1. **依赖装配**：
   - `DocumentJobRecoveryService.__init__`（`recovery.py:275`）新增可选参数 `translation_batch_repository: DocumentJobTranslationBatchRepositoryProtocol | None = None`，并在 `app/composition/document_pipeline.py:206` 注入真实仓储。
2. **专用资格判定 `_evaluate_periodic_sweep_action(job, *, now)`（不破坏手动 `/replay` 的 `preview_replay` 600s 契约）**：
   - **跳过活跃执行**：
     - `has_active_stage_lease(job, now=now)` 为 `True` -> 跳过；
     - `job.status == "running" and job.stage == "uploading" and job.word_preview_state is not None` 且 `current_run.status == "running"` 且 `lease_expires_at is not None and to_utc(lease_expires_at) > now` -> 跳过；
   - **触发恢复（按优先级）**：
     - **A（残留回调 / 终态回调清理）**：存在 `list_replayable_callback_messages(job_id=job.id)` -> 复用既有回调回放/忽略路径；
     - **B（`pending` / `queued` 超宽限滞留）**：`job.status in {"pending", "queued"}` 且 `now - to_utc(job.updated_at) >= queued_grace_seconds` -> Sweeper 补投；
     - **C（`running` 已过 `timeout_at` 或预览租约已过期/到期）**：`job.status == "running"` 且无活跃 `stage_lease`，满足 `(job.timeout_at is not None and to_utc(job.timeout_at) <= now)` 或 `(job.stage == "uploading" and job.word_preview_state is not None and current_run.status in {"running", "pending", "failed"} and 租约/重试点已到期)` 或 `is_mineru_polling_job(settings, job)` 或 `now - to_utc(job.updated_at) >= DOCUMENT_JOB_RECOVERY_STALE_SECONDS` -> Sweeper 补投；
     - **D（`translating` / `translation_validating` 滞留自愈）**：`job.status == "running" and job.stage in {"translating", "translation_validating"}` 且无活跃 `stage_lease`：
       - 若为 `translation_validating` 且 `now - to_utc(job.updated_at) >= queued_grace_seconds` -> 补投；
       - 若为 `translating` 且已注入 `translation_batch_repository`：检查当前代次批次是否存在以下任一异常：
         1. `status == "running"` 且 `lease_expires_at <= now`；
         2. `status == "queued"` 且 `queued_stale_seconds > 0` 且 `now - to_utc(batch.updated_at) >= queued_stale_seconds`；
         3. 不存在活跃未过期 `running`/`queued` 批次，但仍有未完成的 `pending`/可重试 `failed` 批次，或全部根批次已完成却未进入下一阶段且 `now - to_utc(job.updated_at) >= queued_grace_seconds`；
       - 满足时补投主任务（Worker 侧 `start_generation` 自动执行 `reset_expired_leases` + `enqueue_runnable` 或推进 fan-in，零翻译 Provider 依赖耦合进 API 进程）。
3. **防 60s 重复补投风暴（CAS 刷 `updated_at` + 新 `dispatched_task_id`）**：
   - Sweeper 补投 `pending`/`queued`/无活跃租约 `running` 任务前，先生成全新 `task_id = build_document_job_task_id(job.id, generation=job.retry_count)`，并以条件 CAS 更新 `dispatched_task_id=task_id` 与 `updated_at=now`（仅当 `status`/`stage`/`retry_count` 仍与快照一致且无活跃 `stage_lease` 才生效；若期间已被 Worker 抢占则放弃本次补投），随后调用 `enqueue_with_task_id(...)` 并记录恢复事件。如此单任务在下个 `queued_grace_seconds` 窗口内不会被重复补投。
4. **Lifespan 与健康观测（`app/main.py`、`app/services/health_service.py`、`app/composition/health.py`）**：
   - `app/main.py` lifespan 使用独立 `periodic_recovery_stop_event`，循环内**先 `stop_event.wait(interval)` 再执行**（避免与启动恢复重叠），关闭时 `set()` 后 `join(timeout=settings.startup_recovery_shutdown_timeout_seconds)`（复用现有配置字段名）。
   - 新增 `PeriodicRecoverySweepStateTracker`（镜像 `StartupRecoveryStateTracker`，`recovery.py:186`）挂接至 `AppRuntime` 并在 `app/services/health_service.py` / `app/composition/health.py` 的 `dependency_checks` 中透出只读运行摘要（不破坏 `HealthReadyResponse` OpenAPI 契约）。

---

### 2.5 R-P1-2a：物理清理与孤儿对账分布式互斥锁 + 死导入清理

#### 锁命名空间规划（复用 `file_retention_cleanup_locks`，零 DDL）
| 入口 | 锁名 (`lock_name`) | 互斥策略 | 竞争失败处理 |
| :--- | :--- | :--- | :--- |
| `POST /files/retention/mark-expired` (`router.py:199`) | `file_retention_cleanup:execute` | 与 `delete-expired`、`cleanup-runs/execute` 三者共享同一互斥锁 | HTTP `409 Conflict`（错误码 `conflict`） |
| `POST /files/retention/delete-expired` (`router.py:513`) | `file_retention_cleanup:execute` | 同上 | HTTP `409 Conflict` |
| `POST /files/retention/cleanup-runs/execute` (`router.py:563`) | `file_retention_cleanup:execute` | 同上；TTL 默认 `300s` | HTTP `409 Conflict`；**严禁调用 `record_failed_execute`** 覆写可能正在执行/已成功的同 `run_id` 历史 |
| `POST /files/orphans/reconcile` (`dry_run=False`, `router.py:1427`) & CLI `scripts/ops/reconcile_orphan_artifacts.py --execute` | `file_orphan_reconciliation:execute` | API 与 CLI 共享同一锁名；`dry_run=True` 只读不加锁 | API 返回 HTTP `409 Conflict`；CLI 输出冲突原因并以非零退出码退出，确保 `try/finally: runtime.close()` |

- **实现复用点（最小改动）**：
  - `FileRetentionCleanupLockService.__init__`（`app/domains/files/cleanup_lock.py:255-262`）**已原生支持 `lock_name` 参数**（默认 `FILE_RETENTION_CLEANUP_LOCK_NAME`），只需在 `cleanup_lock.py` 新增两个锁名常量 `FILE_RETENTION_CLEANUP_EXECUTE_LOCK_NAME = "file_retention_cleanup:execute"` 与 `FILE_ORPHAN_RECONCILIATION_EXECUTE_LOCK_NAME = "file_orphan_reconciliation:execute"`；
  - 强化 `app/domains/files/router.py:962-971` `_release_cleanup_lock_quietly`：支持 `allow_expired=True` 并捕获广义 `Exception` 记录 warning，防止释放瞬间 DB 抖动掩盖主结果或泄漏异常；
  - CLI `scripts/ops/reconcile_orphan_artifacts.py` 复用现有 `build_runtime()` 获取 `runtime.file_retention_cleanup_lock_repository`，在 `try/finally` 中释锁并关闭 runtime。
- **死导入清理**：
  - 删除 `app/domains/document_jobs/recovery.py:14` 的 `from fastapi import status`。

---

## 3. 风险矩阵与缓解措施

| 风险 | 触发条件 | 缓解措施 |
| :--- | :--- | :--- |
| `enqueue_runnable` 入队异常误杀整个任务或已成功批次 | Broker 瞬断触发 `installation.py:100` 或 `provider_call.py:344` 外层捕获 | 回退 `queued -> pending` 后记录 warning、`break` 并直接 `return`，绝不上抛 |
| 排队超 120s 后才入队的正常翻译批次被误回收 | `enqueue_translation_batch` 原先未更新 `updated_at` | 三端 `enqueue_translation_batch` 写入 `queued` 时强制刷新 `updated_at=utc_now()` |
| `prefork` 子进程感知不到 MainProcess 停机信号 | Docker `SIGTERM` 仅通知 PID 1，`threading.Event` 跨进程隔离 | `@worker_init` 预设 `/tmp` 停机标记文件路径环境变量，`@worker_shutting_down` 写文件，子进程 `is_worker_shutting_down()` 双检 |
| 周期扫尾对 `<600s` 异常任务持续 409 或每 60s 重复补投风暴 | 复用手动 `preview_replay` 的 600s 门禁且不刷新 `updated_at` | 专用 Sweeper 判定逻辑 + CAS 同步刷新 `updated_at` 与新 `dispatched_task_id` |
| 并发 `cleanup-runs/execute` 抢锁失败污染同 `run_id` 历史 | 409 冲突时调用 `record_failed_execute(run_id=...)` | 锁冲突路径只返回 HTTP 409，零副作用不写历史 |
| 停机中止下载或翻译被误判为用户取消 | `mineru_execution.py:902` 或 `_is_batch_job_canceled` 混用停机信号 | 停机走独立分支：下载走让出分支不进 `settle_cancellation_if_ready`，翻译走独立可重试释租不标 `canceled` |

## 4. 回滚与降级策略

- **周期扫尾**：可通过环境变量 `PERIODIC_RECOVERY_SWEEP_ENABLED=false`（或 `PERIODIC_RECOVERY_SWEEP_INTERVAL_SECONDS=0`）零代码即时关闭。
- **翻译批次 `queued` 滞留回收**：可通过 `TRANSLATION_BATCH_QUEUED_STALE_SECONDS=0` 即时关闭滞留回收分支，仅保留入队异常即时回退。
- **整体代码回滚**：零 DDL、JSON 新增字段均为可选默认 `None`，可直接安全回退至 Batch 2B 基线 `fdf6d2e1`。
