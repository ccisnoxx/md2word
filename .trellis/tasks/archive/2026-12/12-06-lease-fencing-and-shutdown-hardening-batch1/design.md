# Design — 第一批：阶段/批次租约执行围栏、恢复锁续租与停机竞态修复（零 DDL）

## 1. 总体架构与零 DDL 边界

本任务全部改动位于应用层、领域协调层、持久化条件更新接口与 FastAPI 进程生命周期管理，**不改动任何 MySQL/SQLite DDL、不新增数据库表或索引、不修改 `MYSQL_SCHEMA_VERSION`、不改变对外 HTTP API 响应模型**。

```mermaid
flowchart TB
    subgraph Core["app/core/coordination/"]
        DL["distributed_lease.py<br/>DistributedLeaseRepositoryProtocol<br/>DistributedLeaseGuard (单调时钟+refresh_lock)"]
    end

    subgraph Files["app/domains/files/"]
        CL["cleanup_lock.py<br/>向后兼容别名导出"]
    end

    subgraph DocJobs["app/domains/document_jobs/"]
        SL["stage_lease.py<br/>StageLeaseGuard<br/>单调时钟红线 + ensure_lease_active(force_renew)"]
        REC["recovery.py<br/>启动恢复(有界上限) + 周期扫尾<br/>循环内按间隔 refresh_lock + 失守即停"]
        TBG["translation_execution/lease.py<br/>TranslationBatchLeaseGuard<br/>心跳 + 分片前后同步续租"]
        TBR["translation_execution/provider_call.py<br/>捕获 TranslationLeaseLostError 静默让出"]
    end

    subgraph Main["app/main.py"]
        LS["lifespan finally<br/>共享总超时并排 join<br/>存活线程非空时跳过 runtime.close()"]
    end

    subgraph Repo["app/infrastructure/persistence/{file,sqlite,mysql}/"]
        R1["document_jobs.py<br/>新增 renew_translation_batch_lease()"]
        R2["cleanup_locks.py<br/>已有 refresh_lock() 零改表复用"]
    end

    Files -.->|"兼容别名"| Core
    REC --> DL
    DL --> R2
    TBG --> R1
    TBR --> TBG
    LS --> REC
```

---

## 2. 模块级详细设计

### 2.1 REQ-1：`StageLeaseGuard` 执行期本地单调时钟围栏与强校验

#### 现有问题定位
- `app/domains/document_jobs/stage_lease.py:347-379`：
  - 心跳线程异常分支中，`_is_non_recoverable_heartbeat_error(exc)` 返回 `True` 时直接 `return`，**未置位 `self.lease_lost`**；
  - 其余异常 `continue` 重试，无本地截止时间判断；当数据库断连超过 90s TTL 或心跳线程阻塞在 `read_timeout=30s` 时，`should_abort()` 始终返回 `False`。
- `app/domains/document_jobs/mineru_execution.py:137-152`：调用不可逆的 `client.upload_files_batch(...)` 前仅检查内存态 `guard.should_abort()`，未执行面向 DB 的强确认。

#### 数据结构与状态模型
在 `StageLeaseGuard` 中新增内部受 `threading.Lock` 保护的本地时钟状态：

```python
self._state_lock = Lock()
self._monotonic = monotonic_fn  # 默认 time.monotonic，支持单测注入虚拟时钟
self._safety_margin_seconds = _compute_lease_safety_margin(self._ttl_seconds)
self._last_renewed_mono: float | None = None
self._local_lease_deadline_mono: float | None = None
self._consecutive_renew_failures: int = 0
```

安全余量函数 `_compute_lease_safety_margin(ttl_seconds: int) -> float`：
- 当 `ttl_seconds <= 2` 时返回 `0.0`（保障短 TTL 确定性单测不误杀）；
- 否则返回 `min(5.0, max(1.0, ttl_seconds * 0.1))`（例如默认 `90s` 时安全余量为 `5.0s`，本地有效截止线为 `85.0s`，确保在服务端 `90s` 过期前提前中止）。

#### 核心时序契约
1. **记录调用前单调时间（保守下界）**：
   - `__enter__()` 在调用 `claim_document_job_stage_lease()` **前**采样 `started_mono = self._monotonic()`；获取成功后设 `_local_lease_deadline_mono = started_mono + self._ttl_seconds - self._safety_margin_seconds`。
   - 任何一次续租（心跳或同步）均在调用 `renew_document_job_stage_lease()` **前**采样 `renew_started_mono = self._monotonic()`；成功返回非 `None` 时更新 `_local_lease_deadline_mono = renew_started_mono + self._ttl_seconds - self._safety_margin_seconds`、`_last_renewed_mono = renew_started_mono`、`_consecutive_renew_failures = 0`。
2. **集中式续租方法 `_attempt_renew(*, fail_closed_on_error: bool) -> bool`**：
   - 由 `_state_lock` 串行化心跳线程与主线程的续租调用（但**不在锁内执行 DB I/O**，或使用独立的 `self._renew_lock` 串行 DB 续租，`_state_lock` 仅保护内存字段，避免 `should_abort()` 被慢 DB 调用卡住！）。
   - **锁分离关键点**：
     - `_state_lock`：极短临界区，仅读写 `_local_lease_deadline_mono` / `_consecutive_renew_failures` / `_last_renewed_mono`；
     - `_renew_lock`：保护同步 `renew_document_job_stage_lease()` 调用，避免心跳线程与主线程重复同时打 DB，且绝不阻塞 `should_abort()`！
   - 异常处理规则：
     - `renewed is None` -> 立即 `self.lease_lost.set()`，返回 `False`；
     - 捕获 `Exception as exc`：
       - `_consecutive_renew_failures += 1`，记录脱敏 `system` warning（字段：`trace_id`、`job_id`、`subphase`、`error_type`、`consecutive_failures`、`remaining_seconds`）；
       - 若 `_is_non_recoverable_heartbeat_error(exc)` 或 `self._is_locally_expired()` -> 立即 `self.lease_lost.set()`，返回 `False`；
       - 若 `fail_closed_on_error=True`（不可逆远端调用前）-> 返回 `False`（不强置 `lease_lost` 或置 `lease_lost`？注意：若本次 `upload_files_batch` 前 DB 不通，当前尝试应直接让出并由 `close()` 尽量释租/等 TTL，为避免同一函数后续分支继续跑，直接 `self.lease_lost.set()` 返回 `False` 最清晰安全！）；
       - 否则返回 `True`（允许心跳循环在本地截止线内下轮重试）。
3. **`should_abort() -> bool`**：
   - 先无阻塞读 `_state_lock` 检查 `_is_locally_expired()`；若已越过 `_local_lease_deadline_mono`，立即 `self.lease_lost.set()`；
   - 返回 `self.lease_lost.is_set() or is_worker_shutting_down()`。
4. **`ensure_lease_active(*, force_renew: bool = False) -> bool`**：
   - 若 `not self.acquired or self._released or self.should_abort()` -> 返回 `False`；
   - 判断是否需要立即同步续租：`need_renew = force_renew or self._consecutive_renew_failures > 0 or self._should_sync_renew()`（当距离上次成功续租已超过 `renew_interval` 或剩余时间不足 `ttl / 3` 时触发）；
   - 若无需续租 -> 返回 `True`；
   - 否则调用 `_attempt_renew(fail_closed_on_error=force_renew)`，再返回 `not self.should_abort()`。

#### 关键业务调用点接入
1. **`app/domains/document_jobs/mineru_execution.py:137-152`**：在 `client.upload_files_batch(...)` 前，将 `if guard.should_abort():` 升级为 `if not guard.ensure_lease_active(force_renew=True): return self.job_repository.get_document_job(leased_job.id) or leased_job`（注意：DB 异常导致 `ensure_lease_active` 返回 `False` 时，`get_document_job` 也可能失败，需包一层安全回退直接返回 `leased_job`，绝不因此触发误标 `failed`！）。
2. **`app/domains/document_jobs/mineru_execution.py:916-944`**：MinerU 结果 ZIP 写入 `register_generated_content` 前检查 `if not guard.ensure_lease_active():`。
3. **`app/domains/document_jobs/execution.py:509-615`**：图片/参考图/归档/源或目标 IR 写入前检查 `if not guard.ensure_lease_active():`。
4. **`app/domains/document_jobs/render_execution.py:885-1310`**：渲染主调用及 `register_result_candidate` 写对象前检查 `if not lease_guard.ensure_lease_active():`。

---

### 2.2 REQ-2：翻译批次租约续租与分片间失守协作中止

#### 现有问题定位
- `app/domains/document_jobs/translation_execution/provider_call.py:611-620` 领取后一次性设置 `lease_expires_at = now + 900s`，全程无续租；
- `app/domains/translation/document_ir_translator.py:352-435` 最多 32 个分片串行调用 Provider，总耗时可能显著超过 900s；
- 一旦租约过期，`reset_expired_leases` 会释放并允许新 Worker 领取同一批次，造成双份 LLM 调用与审计/结果写放大。

#### 持久化接口设计（零 DDL）
在 `app/domains/document_jobs/repository.py` 的 `DocumentJobTranslationBatchRepositoryProtocol` 新增：

```python
def renew_translation_batch_lease(
    self,
    batch_id: str,
    *,
    expected_generation: int,
    expected_attempt_count: int,
    expected_lease_owner: str,
    lease_expires_at: datetime,
    now: datetime | None = None,
) -> DocumentJobTranslationBatchRecord | None: ...
```

三端实现一致契约：
- **锁边界**：
  - `file/document_jobs.py`：先定位 `job_id`，复用既有 `self._job_lock(job_id)`；
  - `sqlite/document_jobs.py`：同连接 `BEGIN IMMEDIATE` 读取 `document_jobs` 与 `document_job_translation_batches`；
  - `mysql/document_jobs.py`：同连接固定先 `SELECT payload FROM document_jobs WHERE job_id = %s FOR UPDATE`，再 `SELECT payload FROM document_job_translation_batches WHERE batch_id = %s FOR UPDATE`（严格遵循 `translation-batch-lifecycle.md` 的 `job -> batch` 锁序，杜绝死锁）。
- **条件校验**：
  - `job.status == "running"`、`job.stage == "translating"`、`job.retry_count == expected_generation`、`not job.is_deleting_or_deleted`、`job.archived_at is None`；
  - `batch.generation == expected_generation`、`batch.status == "running"`、`batch.attempt_count == expected_attempt_count`、`batch.lease_owner == expected_lease_owner`。
- **更新字段**：仅更新 `lease_expires_at` 与 `updated_at = checked_now`，写入既有 JSON payload，**不改动 `attempt_count`、`leased_at`、`status`、`error_*`**，零 DDL。
- **单测兼容**：若注入的自定义测试桩未定义 `renew_translation_batch_lease`，守卫自动降级调用既有的 `update_translation_batch_if_current(allowed_statuses={"running"}, expected_generation=..., expected_attempt_count=..., expected_lease_owner=..., expected_job_id=..., expected_job_status={"running"}, expected_job_stages={"translating"}, lease_expires_at=..., updated_at=...)`。

#### 守卫与分片集成设计
1. **新建模块 `app/domains/document_jobs/translation_execution/lease.py`**：
   - `TranslationBatchLeaseGuard`：
     - 参数：`translation_batch_repository`、`batch: DocumentJobTranslationBatchRecord`、`ttl_seconds`、`renew_interval_seconds`（来自新配置 `Settings.translation_provider_batch_lease_renew_interval_seconds`，默认 `60`，允许 `0` 关闭后台线程）、`trace_id`、`monotonic_fn=time.monotonic`；
     - 采用与 `StageLeaseGuard` 完全一致的**锁分离（`_state_lock` + `_renew_lock`）+ 本地单调时钟截止线 + 不可恢复异常即置 `lease_lost`** 机制；
     - 公开方法：
       - `lease_lost: Event`；
       - `is_lost() -> bool`（含实时单调时钟校验）；
       - `ensure_active(*, force_renew: bool = False) -> bool`；
       - `mark_finished() -> None`（批次成功/失败/取消提交后立即停心跳）；
       - `__enter__` / `__exit__`（退出必 `stop_event.set()` 并 `join(timeout=2.0)`，**不主动清除 DB 租约**——翻译批次的成功/失败/取消/停机释租仍由既有 `TranslationBatchRunner` 与 `TranslationFailureHandler` 的原子提交逻辑唯一负责，避免职责重叠）。
2. **异常类型隔离（`app/domains/translation/document_ir_translator.py`）**：
   - 新增 `class TranslationLeaseLostError(RuntimeError):`（带 `provider_called: bool = False` 属性），与 `TranslationCanceledError`、`TranslationWorkerShutdownError` 并列且互不继承。
3. **分片循环接入（`execute_single_item_chunked`）**：
   - 新增可选回调参数 `check_lease: Callable[[bool], bool] | None = None`（参数 `force_renew: bool`，返回 `True` 表示租约仍有效，`False` 表示已失守）：
     - 每片调用 `self.provider.translate(chunk_request)` **之前**：若 `check_lease is not None and not check_lease(False): raise TranslationLeaseLostError(..., provider_called=any_provider_called)`；
     - 每片调用完成且校验通过 **之后**（写完单分片审计前/后）：若 `check_lease is not None and not check_lease(True): raise TranslationLeaseLostError(..., provider_called=True)`（每片完成后强制续租一次，保证长分片持续推进时租约始终远大于单次 120s 超时）；
   - 注意：内层 `except Exception`（`app/domains/translation/document_ir_translator.py:427-435`）只包裹 `provider.translate` 和 `validator.validate`，不会吞掉 `TranslationLeaseLostError`。
4. **Runner 接入与顶层安全收口（`provider_call.py`）**：
   - `claimed = self.claim(...)` 成功后进入 `with TranslationBatchLeaseGuard(...) as batch_lease:`；
   - 分片路径传入 `check_lease=lambda force: batch_lease.ensure_active(force_renew=force)`；
   - 非分片路径在调用 `provider.translate(request)` 之前检查 `if not batch_lease.ensure_active(force_renew=False): raise TranslationLeaseLostError(...)`；
   - Provider 返回后、调用 `self.artifacts.register_batch_result(...)` **之前**检查 `if not batch_lease.ensure_active(force_renew=True): raise TranslationLeaseLostError(..., provider_called=True)`，避免失守后仍写入无主结果对象；
   - 顶层 `except TranslationLeaseLostError:` 分支：
     - 若 `batch_committed_succeeded is not None`：直接返回 `batch_committed_succeeded`；
     - 否则记一条脱敏 `warning` 日志（含 `trace_id`/`job_id`/`batch_id`/`generation`/`attempt_count`），如有未记录的分片审计事件补记审计事件，然后**直接返回数据库最新记录**（`get_translation_batch(claimed.id) or claimed`），**绝不调用 `failures.handle_failure()`，绝不改写批次状态或清空新持有者租约**。

---

### 2.3 REQ-3：恢复集群锁续租、失守即停与分布式锁协议解耦

#### 协议抽离方案
新建 `app/core/coordination/__init__.py` 与 `app/core/coordination/distributed_lease.py`：
- 迁移/承载底层零业务依赖的分布式租约抽象：
  - `DistributedLeaseConflict`、`DistributedLeaseRecord`、`DistributedLeaseAcquireAttempt`、`DistributedLeaseRepositoryProtocol`、`DistributedLeaseStatusReport`（以及 `evaluate_lock_acquire`、`evaluate_lock_refresh`、`evaluate_lock_release` 纯规则函数，避免跨层循环导入）；
- `app/domains/files/cleanup_lock.py` 从 `app.core.coordination.distributed_lease` 导入并保留原名别名（`FileRetentionCleanupLockConflict = DistributedLeaseConflict`、`FileRetentionCleanupLockRecord = DistributedLeaseRecord`、`LockAcquireAttempt = DistributedLeaseAcquireAttempt`、`FileRetentionCleanupLockRepositoryProtocol = DistributedLeaseRepositoryProtocol` 等），**所有 `files` 领域代码、持久化适配器及测试零破坏**；
- `app/domains/document_jobs/recovery.py` 改为仅依赖 `app.core.coordination.distributed_lease`，彻底消除 `document_jobs -> files.cleanup_lock` 依赖。

#### `DistributedLeaseGuard` 设计（主循环同步按间隔续租，零额外子线程）
设计权衡：启动恢复与周期扫尾本身已运行在独立后台守护线程（或 blocking 启动线程）中，每条任务处理主要是 DB 查询 + Celery `apply_async`（`socket_timeout=10s`），远小于默认 `120s` 锁 TTL。因此采用**主循环内按间隔同步调用 `refresh_lock()` + 本地单调时钟截止线**，而非再嵌套一层后台心跳线程，彻底消除线程嵌套清理竞态并让单测 100% 确定性可控。

核心行为：
- `__init__(repository, lock_name, *, owner_id, ttl_seconds, renew_interval_seconds=None, cooldown_seconds=0, suppress_if_active_or_recent_lock_names=(), metadata=None, trace_id=None, monotonic_fn=time.monotonic)`：
  - 默认 `renew_interval_seconds = max(1.0, min(30.0, ttl_seconds / 3.0))`；
  - 安全余量与 `StageLeaseGuard` 同逻辑（`ttl_seconds <= 2` 时为 `0.0`，否则 `min(5.0, max(1.0, ttl_seconds * 0.1))`）。
- `__enter__()`：
  - 若 `repository is None`（兼容无锁单测）：视为无需锁保护，`acquired=True` 且 `ensure_active()` 恒为 `True`；
  - 否则先记 `acquire_started = monotonic()`，调 `repository.try_acquire_lock(...)`；
  - 获锁成功记录 `record`、`fencing_token`、`_last_renewed_mono = acquire_started`、`_local_deadline_mono = acquire_started + ttl_seconds - safety_margin`。
- `ensure_active(*, force_renew: bool = False) -> bool`：
  - 若未获锁或已 `lease_lost` -> 返回 `False`；
  - 若 `monotonic() >= _local_deadline_mono` -> 置 `lease_lost = True`，返回 `False`；
  - 若未到刷新间隔（`not force_renew and monotonic() - _last_renewed_mono < renew_interval_seconds`）-> 返回 `True`；
  - 调用 `refresh_lock(lock_name, owner_id=owner_id, fencing_token=fencing_token, ttl_seconds=ttl_seconds, now=utc_now())`：
    - 返回非 `None` -> 刷新 `_last_renewed_mono` 与 `_local_deadline_mono`，返回 `True`；
    - 返回 `None` -> 置 `lease_lost = True`，记脱敏 warning，返回 `False`；
    - 抛异常 -> 记脱敏 warning；若不可恢复或越过 `_local_deadline_mono` 或 `force_renew=True` -> 置 `lease_lost = True`，返回 `False`；否则返回 `True`（下轮迭代立即再次重试刷新）。
- `mark_succeeded()` / `__exit__()`：
  - 仅在 `acquired and record is not None and not released` 且 **`not lease_lost`** 时调用 `release_lock(..., fencing_token=record.fencing_token, metadata_patch={"last_succeeded_at": ...} if succeeded else None, allow_expired=True)`；
  - **已失守（`lease_lost=True`）时直接跳过 `release_lock`**，既不会误写 `last_succeeded_at` 阻塞新实例，也避免无效 DB 写入。

#### 恢复循环接入细节（`app/domains/document_jobs/recovery.py`）
1. **`run_startup_recovery`**：
   - 新增配置 `Settings.startup_recovery_max_jobs_per_run: int = Field(default=500, ge=0, le=10000)`；
   - `_load_startup_recovery_candidates(...)` 返回已按 `(created_at, id)` 排序的候选列表；当 `max_jobs > 0 and len(jobs) > max_jobs` 时截断为前 `max_jobs` 条并记录 `info` 日志（含 `total_candidates`、`max_jobs_per_run`），剩余交由周期扫尾持续接管；
   - 每次循环迭代在 `preview_replay(job.id)` 前与 `execute_replay(job.id, ...)` 前调用 `lease.ensure_active()`：
     - 失守时立即中断并返回 `DocumentJobStartupRecoveryResult(..., skipped_reason="startup_recovery_aborted_lease_lost")`；
     - `startup_recovery_tracker.mark_finished(result, mode=resolved_mode)` 照常收敛为 `status="skipped"`（不死锁 `/health/ready`），同时暴露明确的 `skipped_reason`。
2. **`run_periodic_recovery_sweep`**：
   - 保持既有 `periodic_recovery_sweep_max_jobs_per_run`（默认 `100`）；
   - 每次循环迭代在评估前与 `_dispatch_periodic_sweep_job` 前调用 `lease.ensure_active()`：
     - 失守时立即中断并返回 `DocumentJobPeriodicRecoveryResult(..., skipped_reason="periodic_recovery_aborted_lease_lost")`；
     - 不写 `last_succeeded_at` 冷却标记。

---

### 2.4 REQ-4：API Lifespan 后台恢复线程关闭竞态消除

#### 现有问题定位
`app/main.py:216-240` 中：
1. 串行执行 `await asyncio.to_thread(recovery_thread.join, shutdown_timeout)` 与 `await asyncio.to_thread(periodic_thread.join, shutdown_timeout)`，最坏等待 `2 × shutdown_timeout`；
2. 超时后即便 `thread.is_alive()` 为真，仍无条件调用 `app.state.runtime.close()`。

#### 修复设计
在 `app/main.py` 的 `lifespan` `finally` 块中：
1. 先同时通知退出：`if recovery_stop_event: recovery_stop_event.set()`、`if periodic_stop_event: periodic_stop_event.set()`；
2. 按共享截止时间并行收拢：
   ```python
   deadline = time.monotonic() + shutdown_timeout
   lingering_threads: list[str] = []
   for label, thread in (
       ("startup_recovery", recovery_thread),
       ("periodic_recovery_sweep", periodic_thread),
   ):
       if thread is None or not thread.is_alive():
           continue
       remaining = max(0.0, deadline - time.monotonic())
       if remaining > 0.0:
           await asyncio.to_thread(thread.join, remaining)
       if thread.is_alive():
           lingering_threads.append(label)
   ```
3. 资源关闭保护：
   - 若 `lingering_threads` 非空：
     - 记录脱敏 `warning` 日志（列出 `lingering_threads` 与 `shutdown_timeout`），明确说明**跳过强制关闭共享 runtime 资源以避免存活后台线程触发连接池 use-after-close，交由进程退出回收**；
     - 不调用 `app.state.runtime.close()`。
   - 若 `lingering_threads` 为空且 `owns_runtime` 为真：
     - 照旧调用 `app.state.runtime.close()`。
4. 配合 `app/domains/document_jobs/recovery.py` 细粒度 `stop_event` 检查点：
   - `run_startup_recovery` 与 `run_periodic_recovery_sweep` 在获锁后、候选加载后、以及每条任务处理前与入队前均检查 `stop_event.is_set()`，确保正常场景在毫秒级响应停机并完整释放锁与连接池。

---

## 3. 关键权衡与兼容性考量

| 设计决策 | 采用方案 | 备选方案及弃用原因 |
| :--- | :--- | :--- |
| 恢复集群锁续租机制 | 主循环内按间隔同步调用 `refresh_lock()` + 单调时钟红线 | 再派生嵌套心跳子线程：增加后台线程数量和停机清理竞态，单测时序脆弱 |
| Lifespan 关闭超时后处理 | 共享截止时间等待；仍有存活线程时跳过销毁共享 `runtime` 交由进程退出回收 | 给恢复线程新建独立短生命周期 runtime：引入第二套 MySQL/Redis 连接池管理成本与连接数放大 |
| 翻译批次续租仓储校验 | `renew_translation_batch_lease` 锁 `job -> batch` 核对状态/代次/attempt/owner，不重跑全树校验 | 每次心跳重算 `expected_plans`：需读源 IR 文件做 I/O，违反“锁内不做对象存储 I/O”与低开销原则；最终提交仍执行完整树校验 |
| 分布式锁协议解耦 | 抽离到 `app/core/coordination/distributed_lease.py`，`cleanup_lock.py` 保留全量别名导出 | 一次性全局改写所有 `files` 领域与测试 import：改动面过大且无实际行为收益 |
| 配置校验与文档同步 | 在 `app/core/config.py`、`.env.example` 与 `app/core/startup_guard.py` 脱敏配置摘要同步新增配置 | 仅硬编码常量：丧失生产按负载微调与确定性单测能力 |

---

## 4. 回滚与风险控制

- **高风险触碰点**：
  1. `app/domains/document_jobs/stage_lease.py`：影响全部主任务阶段（MinerU 上传/下载、IR 转换、Word 渲染）；必须验证正常路径下不会因安全余量过激而误杀短 TTL 任务。
  2. `app/domains/document_jobs/translation_execution/provider_call.py`：影响所有翻译批次执行；必须验证 `TranslationLeaseLostError` 严格独立于 `TranslationCanceledError`、`TranslationWorkerShutdownError` 与 `SoftTimeLimitExceeded`。
  3. `app/infrastructure/persistence/mysql/document_jobs.py`：必须严格维持 `document_jobs -> document_job_translation_batches` 固定加锁顺序。
- **回滚方式**：零 DDL、零数据结构破坏性变更，若出现非预期回归可直接 `git revert` 对应提交，无需任何数据回滚脚本。
