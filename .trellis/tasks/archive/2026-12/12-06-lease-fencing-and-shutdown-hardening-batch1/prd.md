# PRD — 第一批：阶段/批次租约执行围栏、恢复锁续租与停机竞态修复（零 DDL）

## 1. 目标与业务价值

PR #100（基线提交 `9ad81a23`）已为主任务阶段引入 `StageLeaseGuard`、为恢复流程引入集群锁、并将 API 恢复改为显式线程管理，但在静态复审与源码实证后，仍确认存在 4 类高优先级并发与生命周期缺口：

1. **阶段租约在 DB 抖动或不可恢复异常期间仅做到“提交围栏”，未做到“执行围栏”**：数据库断连超过租约 TTL 或连接池关闭后，旧 Worker 仍会继续触发 MinerU 上传、结果落盘、IR 产物生成或 Word 渲染，直到最终状态 CAS 才被拒绝，造成重复远端任务与存储写放大。
2. **翻译批次租约缺少续租，长分片翻译易越过 900s 租约**：单个超长翻译单元允许拆至 32 个分片（单次 Provider 超时默认 120s），理论执行时长远超固定 900s 租约，导致周期恢复误判过期并引发多 Worker 并发重复调用模型、重复付费与孤儿产物。
3. **启动恢复与周期扫尾集群锁不续租，且跨域依赖 `files.cleanup_lock`**：两类恢复锁默认 TTL 均为 120s，尽管底层仓储已实现 `refresh_lock()`，恢复主循环全程未调用；若单轮恢复超过 120s，新旧实例会并发重复投递任务，且启动恢复无单轮扫描上限。
4. **API Lifespan 关闭超时后强关共享 `runtime` 存在 use-after-close 竞态**：停机时对启动恢复线程与周期扫尾线程串行等待，超时后线程若仍存活仍执行 `app.state.runtime.close()`，可能导致后台线程访问已关闭数据库连接池或 Celery 客户端、锁释放失败或出现“已写 `dispatched_task_id` 未入队”半状态。

**核心目标**：在**严格零数据库 DDL、不改动对外 HTTP/OpenAPI 契约、不新增外部基础设施**的前提下，一次性闭合上述 4 类问题并解耦分布式协调锁协议，将重复外部副作用窗口和停机竞态压至最低。

---

## 2. 范围边界

### 2.1 In Scope（本次修复范围）

#### REQ-1：`StageLeaseGuard` 执行期本地单调时钟围栏与外部副作用前强校验
- **源码锚点**：
  - `app/domains/document_jobs/stage_lease.py:273-379`
  - `app/domains/document_jobs/mineru_execution.py:111-180` 与 `app/domains/document_jobs/mineru_execution.py:866-950`
  - `app/domains/document_jobs/execution.py:368-620`
  - `app/domains/document_jobs/render_execution.py:625-760` 与 `app/domains/document_jobs/render_execution.py:826-1320`
- **需求**：
  1. `StageLeaseGuard` 必须使用进程单调时钟（`time.monotonic`）维护本地租约过期截止线（按 `claim`/`renew` 调用前时刻 + `ttl_seconds` 扣除保守安全余量计算），并跟踪连续续租失败次数。
  2. 心跳续租遇到**不可恢复错误**（如连接池关闭、临时存储目录销毁）或**本地时间越过截止线**时，必须立即置位 `lease_lost` 并停止心跳线程。
  3. `should_abort()` 在心跳线程因慢 I/O 阻塞期间也必须实时校验本地截止线，越线立即置位 `lease_lost` 并返回 `True`。
  4. 提供显式校验接口 `ensure_lease_active(*, force_renew=False)`：
     - 在发起不可逆外部调用（`client.upload_files_batch`）之前必须执行 `force_renew=True` 同步续租确认（fail-closed：DB 不可达或已失租一律中止，不发起远端提交）；
     - 在 MinerU 结果落库、IR 批量中间产物写入、Word 渲染与结果候选写入前执行活跃检查，失守时立即中止并不再继续产生对象写入。

#### REQ-2：翻译批次执行租约续租与分片间失守协作中止
- **源码锚点**：
  - `app/domains/document_jobs/translation_execution/provider_call.py:190-355` 与 `app/domains/document_jobs/translation_execution/provider_call.py:608-672`
  - `app/domains/translation/document_ir_translator.py:288-445`
  - `app/domains/document_jobs/repository.py:445-522` 及 `file`/`sqlite`/`mysql` 三端持久化实现
  - `app/core/config.py:175`
- **需求**：
  1. 在 `DocumentJobTranslationBatchRepositoryProtocol` 与三端元数据适配器新增零 DDL 的 `renew_translation_batch_lease(...)` 条件续租接口，严格核验 `job`（`running/translating`、同代、未删除/归档）与 `batch`（`running`、同代、同 `attempt_count`、同 `lease_owner`），成功后仅延长 `lease_expires_at` 与 `updated_at`，不递增 `attempt_count`。
  2. 引入 `TranslationBatchLeaseGuard`（复用单调时钟本地过期红线与不可恢复异常立即失守语义），默认提供后台心跳（可配置间隔，允许设 `0` 供确定性单测）及显式 `ensure_active()` / `renew_now()`。
  3. 在超长单元分片路径 `execute_single_item_chunked()` 中，每片调用 Provider 前校验/续租，每片返回后同步续租并验证租约归属；非分片路径在调用 Provider 前与结果 Artifact 落盘前校验租约仍归属当前 Worker。
  4. 定义独立的 `TranslationLeaseLostError`（与 `TranslationCanceledError`、`TranslationWorkerShutdownError` 严格隔离）：捕获后**绝不调用 `failures.handle_failure()`**、**绝不标为 `failed`/`canceled`**、**绝不释放或覆写已被其他 Worker 接管的新租约**，仅记脱敏 warning 并退出当前执行。

#### REQ-3：恢复集群锁续租、失守即停、启动恢复单轮上限与分布式锁协议解耦
- **源码锚点**：
  - `app/domains/document_jobs/recovery.py:40-43`、`app/domains/document_jobs/recovery.py:705-896`、`app/domains/document_jobs/recovery.py:1152-1309`
  - `app/domains/files/cleanup_lock.py:75-112`
  - `app/core/config.py:276-289`
- **需求**：
  1. 抽取通用分布式租约协议与守卫至 `app/core/coordination/distributed_lease.py`；`app/domains/files/cleanup_lock.py` 保留既有全部对外符号作为兼容别名，解除 `document_jobs -> files.cleanup_lock` 的反向领域依赖。
  2. `run_startup_recovery` 与 `run_periodic_recovery_sweep` 统一通过 `DistributedLeaseGuard` 持有集群锁，在主循环内按刷新间隔（基于单调时钟）调用既有 `refresh_lock()` 续租。
  3. 一旦续租返回 `None`、抛不可恢复异常或本地时间越过锁红线，立即停止后续扫描与 Broker 投递，**不写 `last_succeeded_at` 冷却标记**，也不使用失效 `fencing_token` 干扰新持锁实例；返回显式结果状态：
     - 启动恢复：`skipped_reason="startup_recovery_aborted_lease_lost"`；
     - 周期扫尾：`skipped_reason="periodic_recovery_aborted_lease_lost"`。
  4. 为启动恢复增加可配置单轮处理上限 `startup_recovery_max_jobs_per_run`（默认 `500`，`0` 表示不限制），按确定性顺序处理并记录截断日志，剩余任务由周期扫尾持续收敛。

#### REQ-4：API Lifespan 后台恢复线程关闭竞态消除
- **源码锚点**：
  - `app/main.py:148-240`
  - `app/core/runtime.py:89-107`
- **需求**：
  1. Lifespan `finally` 先同时置位全部后台线程的 `stop_event`，再基于共享总停机截止时间 `startup_recovery_shutdown_timeout_seconds` 并行收拢等待（避免两线程串行等待翻倍）。
  2. 在 `run_startup_recovery` 与 `run_periodic_recovery_sweep` 的候选加载后、锁续租与任务投递前均补齐 `stop_event` 检查点，缩短停机响应时间。
  3. 若在总宽限期结束后仍有后台恢复线程存活，记录脱敏告警日志并**跳过执行 `app.state.runtime.close()`**（保留共享连接池直至进程退出由 OS 回收，避免并发 use-after-close 崩溃或半提交）；若所有后台线程均已正常退出，照旧执行 `app.state.runtime.close()`。

---

### 2.2 Out of Scope（明确不做）

1. **任何数据库 DDL / Schema 变更**：不新增表（如 `document_job_stage_leases`、`document_job_dispatch_outbox`、`external_operation`）、不加列（如 `document_files.artifact_identity_key`）、不改索引、不修改 `MYSQL_SCHEMA_VERSION`。
2. **外部 Provider 虚构幂等键**：不为 MinerU（`/file-urls/batch` 仅支持关联用 `data_id`）或通用 OpenAI-compatible LLM 接口虚构服务端不支持的请求级幂等去重头。
3. **事件/投递 Outbox 与 Relay 架构**：`job_events` 当前仅服务于任务详情诊断和进度时间线（合规审计由独立 `audit_event_repository` 落盘，且 `JobEventFailureTracker` 已接入 `/health/ready` 与 `/health/ops-alerts`），不引入 Outbox 表与常驻 Relay。
4. **全量中间产物身份化、大规模架构目录重构与 `AppRuntime` 拆分**：留待后续独立演进。
5. **GitHub Actions / 分支保护 / 自动 CI 门禁**：依据仓库 `AGENTS.md` 显式禁止新增 `.github/workflows` 或自动合并门禁。
6. **历史基线单测维护与远端 MySQL 8.4 S2 V4 硬门**：继续按 `docs/runbooks/schema-s2-mysql-v4-gate-checklist.md` 单独推进；本机严禁拉起 MySQL 实例。

---

## 3. 验收标准（Acceptance Criteria）

### AC-1：`StageLeaseGuard` 本地单调时钟失守与强核验
1. 后台心跳遇到不可恢复错误（`FileNotFoundError` 或含 `"closed"`/`"连接池已关闭"` 的 `RuntimeError`）时，立即置位 `lease_lost` 且心跳线程退出，`should_abort()` 返回 `True`。
2. 后台心跳遇到持续可恢复数据库异常（模拟断网/超时），一旦单调时钟越过本地租约红线，即使心跳线程未返回 `None` 或正被阻塞，`should_abort()` 与 `ensure_lease_active()` 均立即判定失守（`lease_lost.is_set() == True`）。
3. `mineru_execution.py` 在 `client.upload_files_batch(...)` 之前执行 `guard.ensure_lease_active(force_renew=True)`：当续租返回 `None` 或抛出 DB 异常时，**零次调用** `client.upload_files_batch`。
4. `mineru_execution.py`（结果落盘）、`execution.py`（IR 产物写入）、`render_execution.py`（渲染/候选写对象）在租约已失守时及时中止，不再继续写对象或推进状态。
5. 脱敏日志仅输出 `trace_id`、`job_id`、`subphase`、`error_type`、连续失败次数与剩余时长，不泄露异常正文或连接串。

### AC-2：翻译批次续租与分片间失守隔离
1. `file`、`sqlite`、`mysql`（fake MySQL 锁序验证）三端 `renew_translation_batch_lease` 均严格验证 job 与 batch 归属条件：匹配时延长 `lease_expires_at` 且 `attempt_count` 保持不变；`lease_owner`/`attempt_count`/`generation`/`job.status` 任一失配均返回 `None` 且不改原记录。
2. 长分片翻译执行期间（模拟分片总耗时超过初始租约 TTL），每个分片前后成功续租，不会被 `reset_expired_leases()` 误判过期，整批顺利完成且只调用一次完整分片序列。
3. 当翻译批次在分片执行中途失去租约（如续租返回 `None` 或持续续租异常超过本地 TTL 红线）：
   - 立即中止剩余分片（不发起后续 Provider 调用、不写结果 Artifact）；
   - 抛出并由顶层吸收 `TranslationLeaseLostError`；
   - **不调用 `failures.handle_failure()`**、**不把批次标为 `failed`/`canceled`**、**不覆盖已接管的新 `lease_owner` 记录**。
4. 现有单测中未实现 `renew_translation_batch_lease` 的自定义 fake repository 仍可通过兼容回退或无感路径通过，零破坏回归。

### AC-3：恢复集群锁续租、失守即停与协议解耦
1. `app/domains/document_jobs/recovery.py` 不再导入 `app/domains/files/cleanup_lock.py`；`app/domains/files/cleanup_lock.py` 原有导出类名与行为 100% 向后兼容。
2. `run_startup_recovery` 与 `run_periodic_recovery_sweep` 处理长任务列表超过刷新间隔时，均会使用原始 `owner_id + fencing_token` 调用 `refresh_lock()` 延长锁租期，不会在锁正常执行期间被第二实例抢占。
3. 当 `refresh_lock()` 返回 `None` 或持续异常越过本地锁红线时，恢复循环**立即中止后续扫描与投递**：
   - 剩余任务零投递；
   - 返回结果 `skipped_reason` 分别为 `"startup_recovery_aborted_lease_lost"` / `"periodic_recovery_aborted_lease_lost"`；
   - **不向锁记录写入 `last_succeeded_at`**（避免污染冷却期阻塞下一实例接管）；
   - 不释放其他实例的新锁。
4. `startup_recovery_max_jobs_per_run` 生效（默认 500，配置为小值如 2 时仅处理按 `(created_at, id)` 排序的前 2 条；配置为 `0` 时保持无上限）。

### AC-4：API Lifespan 关闭无共享资源竞态
1. 当启动恢复线程与周期扫尾线程在宽限期内正常退出时：两线程并发等待总耗时受单次 `startup_recovery_shutdown_timeout_seconds` 约束（不翻倍），退出后正常调用 `app.state.runtime.close()`（当 `owns_runtime=True`）。
2. 当任一后台线程在 `startup_recovery_shutdown_timeout_seconds` 内阻塞未退出时：Lifespan 记录脱敏告警日志并**不调用 `app.state.runtime.close()`**，防止后台线程对共享连接池发生 use-after-close 崩溃。
3. 外部传入 `runtime`（`owns_runtime=False`）行为保持与既有契约完全一致。

### AC-5：零 DDL、零契约破坏与质量门禁
1. `git diff` 确认零表结构变更、`MYSQL_SCHEMA_VERSION` 未变更、`docs/api/openapi.json` 无破坏性变更。
2. 新增及受影响的定向 `unittest` 全部通过（见 `implement.md` 测试矩阵），不触发本机 MySQL 启动，遵守 `AGENTS.md` 验证边界。
3. 所有新增/修改代码的注释、docstring、日志与异常提示遵循项目中文规范且符合脱敏要求。

---

## 4. 非功能约束与兼容性声明

- **配置向后兼容**：新增配置项均提供安全默认值且通过 `Settings` 校验器保护合法性：
  - `translation_provider_batch_lease_renew_interval_seconds: int = 60`（`0` 或 `< translation_provider_batch_lease_seconds`）；
  - `startup_recovery_max_jobs_per_run: int = 500`（`>= 0`）。
- **日志脱敏**：沿用 `system` / `business` 标准 logger，绝不记录异常原文、连接串、Token、对象绝对路径或客户业务正文。
- **回滚安全**：因零 DDL 且保持既有持久化 payload 字段形态不变，代码回滚无需任何数据迁移或脚本回退。
