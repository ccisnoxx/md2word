# Implementation Plan — 第一批：阶段/批次租约执行围栏、恢复锁续租与停机竞态修复（零 DDL）

## 1. 实施前置条件

1. 确认当前分支工作区干净，基线基于 `main`（含 PR #100 `9ad81a23` 与 `cc42a817`）。
2. 待用户评审并明确批准本规划摘要后，方可执行 `python3 ./.trellis/scripts/task.py start 12-06-lease-fencing-and-shutdown-hardening-batch1` 进入编码。
3. 全程严格遵守零 DDL 红线（不修改 `app/infrastructure/persistence/mysql/schema.py` 与 `MYSQL_SCHEMA_VERSION`），不新增 `.github/workflows`，不在本机启动 MySQL。

---

## 2. 分阶段实施清单（按依赖顺序）

### Phase 1：配置扩展与通用分布式租约协议解耦（REQ-3 基础）
1. `app/core/config.py`、`app/core/startup_guard.py`、`.env.example`：
   - 新增配置字段及 Pydantic 校验器：
     - `translation_provider_batch_lease_renew_interval_seconds: int = Field(default=60, ge=0, le=600)`（当 `> 0` 时必须 `< translation_provider_batch_lease_seconds`）；
     - `startup_recovery_max_jobs_per_run: int = Field(default=500, ge=0, le=10000)`；
   - 在 `build_sanitized_startup_config_summary` 与 `.env.example` 同步补充新配置项。
2. 新建 `app/core/coordination/__init__.py`、`app/core/coordination/distributed_lease.py`：
   - 定义通用分布式租约模型、冲突异常、纯判定规则（`evaluate_lock_acquire`/`refresh`/`release`）、`DistributedLeaseRepositoryProtocol` 与 `DistributedLeaseGuard`（支持单调时钟红线、`refresh_lock` 按间隔续租、失守即停且不写 `last_succeeded_at`）。
3. `app/domains/files/cleanup_lock.py`：
   - 从 `app.core.coordination.distributed_lease` 引入底层协议与规则，完整保留 `FileRetentionCleanupLock*`、`LockAcquireAttempt` 等既有导出别名，确保零破坏兼容。

### Phase 2：`StageLeaseGuard` 执行期围栏与关键副作用前强核验（REQ-1）
4. `app/domains/document_jobs/stage_lease.py`：
   - 增加可注入 `monotonic_fn`、`threading.Lock` 锁分离（`_state_lock` 仅保护时钟与失败计数，`_renew_lock` 串行 DB 续租，不阻塞 `should_abort()`）；
   - 按 `claim`/`renew` 调用前单调时钟 + `ttl_seconds` 扣除保守安全余量计算 `_local_lease_deadline_mono`；
   - 修复 `_heartbeat_loop()`：遇到不可恢复错误或超过本地红线时立即 `self.lease_lost.set()` 并退出；
   - `should_abort()` 实时检查本地截止红线；
   - 新增 `ensure_lease_active(*, force_renew: bool = False) -> bool`。
5. 接入 4 处阶段副作用检查点：
   - `app/domains/document_jobs/mineru_execution.py`：`client.upload_files_batch(...)` 前调用 `guard.ensure_lease_active(force_renew=True)`（fail-closed，DB 异常或失租零上传且不误标 `failed`）；下载结果 `register_generated_content` 前调用 `guard.ensure_lease_active()`；
   - `app/domains/document_jobs/execution.py`：IR 图片/参考图/归档/源或目标 DocumentIR 写入前调用 `guard.ensure_lease_active()`；
   - `app/domains/document_jobs/render_execution.py`：渲染及 `register_result_candidate` 写对象前调用 `lease_guard.ensure_lease_active()`。

### Phase 3：翻译批次租约续租与分片间失守隔离（REQ-2）
6. `app/domains/document_jobs/repository.py` 及 `app/infrastructure/persistence/{file,sqlite,mysql}/document_jobs.py`：
   - 新增 `renew_translation_batch_lease(...)` 条件续租接口与三端实现；
   - MySQL 严格遵循 `document_jobs FOR UPDATE` → `document_job_translation_batches FOR UPDATE` 锁序；不递增 `attempt_count`、不改表结构。
7. `app/domains/translation/document_ir_translator.py`：
   - 新增独立异常 `TranslationLeaseLostError(RuntimeError)`（含 `provider_called: bool`）；
   - `execute_single_item_chunked()` 新增可选 `check_lease: Callable[[bool], bool] | None = None`，在每片调用前检查（`False`）与每片返回后强制续租检查（`True`），失守立即抛出 `TranslationLeaseLostError` 且不被内层 `except Exception` 吞掉。
8. 新建 `app/domains/document_jobs/translation_execution/lease.py` 并接入 `app/domains/document_jobs/translation_execution/provider_call.py`：
   - 实现 `TranslationBatchLeaseGuard`（后台心跳 + 单调时钟红线 + 同步 `ensure_active` + 无该方法测试桩降级到 `update_translation_batch_if_current`）；
   - 在 `TranslationBatchRunner.run()` 中包裹已领取批次的执行：非分片调用前与 `register_batch_result` 前核验租约，分片路径绑定 `check_lease`；
   - 顶层捕获 `TranslationLeaseLostError`：记脱敏 warning、补记已有分片审计事件、静默返回最新批次记录，**严禁调用 `failures.handle_failure()` 或覆写新持有者租约**。

### Phase 4：恢复锁续租、启动恢复上限与 API Lifespan 关闭竞态修复（REQ-3 & REQ-4）
9. `app/domains/document_jobs/recovery.py`：
   - 移除对 `app.domains.files.cleanup_lock` 的直接导入，切换为 `app.core.coordination.distributed_lease`；
   - `run_startup_recovery` 与 `run_periodic_recovery_sweep` 接入 `DistributedLeaseGuard`：在循环迭代与投递前执行 `lease.ensure_active()`，失守立即中止并返回 `"startup_recovery_aborted_lease_lost"` / `"periodic_recovery_aborted_lease_lost"`（不写 `last_succeeded_at` 冷却时间）；
   - 在 `run_startup_recovery` 中按 `startup_recovery_max_jobs_per_run` 截断单轮扫描候选并记录日志；
   - 补齐候选加载后及投递前 `stop_event` 检查点。
10. `app/main.py`：
    - Lifespan `finally` 先同时置位全部 `stop_event`，再按单一共享截止时间 `startup_recovery_shutdown_timeout_seconds` 收拢 `join`；
    - 仍有存活线程时记录脱敏告警并跳过调用 `app.state.runtime.close()`，避免共享连接池 use-after-close；全部线程已退出时正常关闭 `runtime`。

### Phase 5：测试补齐、Spec 审查与触及范围中文文档审校
11. 补充定向单元测试并执行最小充分回归矩阵（见第 3 节）。
12. 复核 `git diff` 与中文注释/docstring/日志脱敏边界；确认无 DDL 变更、无敏感信息泄露、无无关改动。
13. 若 `translation-batch-lifecycle.md` 或 `logging-guidelines.md` / `directory-structure.md` 需要记录新契约（`renew_translation_batch_lease`、`app/core/coordination/`、`TranslationLeaseLostError`），在 Phase 3 收尾时同步更新 Spec。

---

## 3. 测试计划与定向验证矩阵

### 3.1 新增/扩展定向测试用例规划

优先复用既有专题测试文件并新建聚焦集成单测，确保用例全部基于确定性虚拟时钟/内存/SQLite/fake MySQL（**严禁本机启动真实 MySQL 或 Redis/Celery**）：

| 测试模块 | 覆盖需求 | 核心用例设计 |
| :--- | :--- | :--- |
| `tests/test_document_job_stage_lease.py`（扩展） | **AC-1** | 1. 不可恢复心跳异常（`RuntimeError("连接池已关闭")` / `FileNotFoundError`）立即置 `lease_lost=True` 且心跳线程退出；<br>2. 可恢复心跳异常持续超过虚拟单调时钟本地红线，即使心跳阻塞未返回，`should_abort()` 与 `ensure_lease_active()` 立即返回失守；<br>3. `mineru_execution` 上传前 `ensure_lease_active(force_renew=True)` 遇 DB 异常或失租返回 `False` 时，**零次调用** `client.upload_files_batch` 且不误标 `failed`；<br>4. IR 转换与渲染写入对象前租约失守立即中止，不产生冗余对象写入。 |
| `tests/test_translation_batch_repository.py`（扩展） | **AC-2.1** | `file`、`sqlite` 与 fake `mysql` 三端验证 `renew_translation_batch_lease`：匹配时仅延长 `lease_expires_at` 且 `attempt_count` 不变；`lease_owner`/`attempt_count`/`generation`/`job.status` 失配返回 `None`；fake MySQL 断言先锁 `document_jobs FOR UPDATE` 再锁 `document_job_translation_batches FOR UPDATE`。 |
| `tests/test_translation_batch_failure_semantics.py`（扩展）或新建 `tests/test_translation_batch_lease_renewal.py` | **AC-2.2–2.4** | 1. 模拟超长分片执行（多片总耗时推进虚拟时钟超过初始租约 TTL），验证每片前后触发续租、不被 `reset_expired_leases` 误回收并完整成功；<br>2. 模拟第 2 片前/后租约续租返回 `None`（被另一 Worker 接管），验证立即停止后续分片调用、不写结果 Artifact、不调 `failures.handle_failure()`、不覆写新 `lease_owner`；<br>3. 模拟非分片路径 Provider 返回后、写结果前续租失守，验证不写无主结果文件；<br>4. 兼容未实现 `renew_translation_batch_lease` 的自定义 fake repo 降级路径。 |
| `tests/test_document_job_async_resilience_batch3a.py` & `tests/test_startup_recovery_readiness.py`（扩展）或新建 `tests/test_recovery_distributed_lease_and_shutdown.py` | **AC-3 & AC-4** | 1. 启动恢复与周期扫尾长循环推进虚拟时钟超过刷新间隔，断言带原始 `fencing_token` 调用 `refresh_lock()`；<br>2. 模拟 `refresh_lock()` 返回 `None` 或持续异常越线，断言剩余任务零投递、返回 `startup_recovery_aborted_lease_lost` / `periodic_recovery_aborted_lease_lost`、且不写 `last_succeeded_at`；<br>3. 验证 `startup_recovery_max_jobs_per_run=2` 确定性截断前 2 条、`=0` 无上限；<br>4. 验证 `app/domains/document_jobs/recovery.py` 不导入 `app.domains.files.cleanup_lock`，且 `files/cleanup_lock.py` 旧符号别名 100% 可用；<br>5. Lifespan 关闭测试（正常退出：共享截止时间并行收拢 + 调用 `runtime.close()`；阻塞超时：跳过 `runtime.close()` 且记录脱敏 warning，不触发 use-after-close）。 |

### 3.2 定向验证执行命令（实施阶段按序执行）

```bash
# 1) 阶段租约与执行围栏回归
.venv/bin/python -m unittest -v tests/test_document_job_stage_lease.py

# 2) 翻译批次仓储、生命周期与租约续租回归
.venv/bin/python -m unittest -v \
  tests/test_translation_batch_repository.py \
  tests/test_translation_batch_workflow.py \
  tests/test_translation_batch_failure_semantics.py

# 3) 恢复集群锁、周期扫尾、启动就绪与关闭竞态回归
.venv/bin/python -m unittest -v \
  tests/test_startup_recovery_readiness.py \
  tests/test_document_job_async_resilience_batch3a.py \
  tests/test_callback_message_lease_concurrency.py

# 4) 新增专项测试（如拆分独立测试文件时一并运行）
# .venv/bin/python -m unittest -v tests/test_translation_batch_lease_renewal.py tests/test_recovery_distributed_lease_and_shutdown.py

# 5) 仓库卫生检查（针对变更文件）
python3 scripts/ops/check_repository_hygiene.py --tracked
```

### 3.3 明确不纳入本地执行范围（未验证边界声明）
- **真实 MySQL 8.4 并发与断网故障注入**：严禁在本机拉起 MySQL；留待远端 Linux 隔离环境随准生产冒烟验收（见 `docs/runbooks/schema-s2-mysql-v4-gate-checklist.md` `TODO-01` / `TODO-06`）。
- **真实 Redis / Celery prefork Worker `SIGKILL` 演练与真实 MinerU / LLM 外调**：在本地仅用确定性替身与故障注入单测验证状态机和边界行为，真实外部链路留待准生产环境验证。
- **历史既有单测失败**：如 `tests/test_fastapi_jobs_backend.py` 既有 5 项无关基线失败（`TODO-07`），不混入本任务修复范围。

---

## 4. 启动前检查清单（`task.py start` 门禁）

- [x] `prd.md` 已完成收敛检查：目标、源码锚点、In/Out of Scope、AC-1~AC-5 完整且无重复或阻塞性未决问题。
- [x] `design.md` 已覆盖 4 项需求的模块边界、锁序、单调时钟语义、异常隔离、兼容性与回滚路径。
- [x] `implement.md` 已给出分阶段实施顺序、测试计划与定向验证命令。
- [x] `implement.jsonl` 与 `check.jsonl` 已配置真实关联 Spec 条目。
- [ ] 待用户审阅并明确批准规划摘要后再执行 `task.py start` 并修改业务源码。
