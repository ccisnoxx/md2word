# PRD：第一批高优项 — Callback 并发租约、启动恢复协调与关闭安全、严格生产护栏收敛

## 1. 目标与业务价值

面向多 API 实例、多 Celery Worker 与频繁滚动发布的生产场景，本批次以最小改动收敛静态源码审查（基线提交 `1688d7e5556f6fbb92e809cf26311eccbd3ff64e`）中确认度最高、投入产出比最高的三类高优并发与可靠性缺口：

1. **消除 Callback 消息并发竞争（R1）**：杜绝多 Worker 同时消费同一条 MinerU callback 消息以及迟到写者覆盖终态（`processed` / `failed` / `ignored`）的 lost-update 缺陷。
2. **消除启动恢复放大效应与停机竞态（R2）**：取消启动恢复全表扫描，阻止多 API / Worker 实例并发或滚动启动时的重复恢复投递，并修复 API 停机时后台恢复线程与连接池关闭之间的 use-after-close 竞态。
3. **生产安全配置默认 fail-closed（R3）**：将严格生产配置护栏转为 `production_like` 下默认启用并强制关闭启动期 MySQL 自动 DDL，避免绕过标准 Compose 或漏配变量时以不安全拓扑启动。

---

## 2. 源码核验基线（Confirmed Facts）

以下事实均基于 `main` 提交 `1688d7e5` 逐文件核实：

- **Callback TOCTOU 覆盖三套后端**：
  - `app/infrastructure/persistence/mysql/document_jobs.py:624-740` 与 `app/infrastructure/persistence/sqlite/document_jobs.py:589-690` 中，`_update_if_replayable()` 先独立读取再在 `_update_message()` 里无 `FOR UPDATE` / 无 `BEGIN IMMEDIATE` 普通读写，最终 `UPDATE ... WHERE message_id = ?` 无状态或租约条件；终态更新无条件覆盖。
  - `app/infrastructure/persistence/file/document_jobs.py:495-580` 未对 callback 文件使用跨进程锁（`record_lock`）。
  - `app/domains/document_jobs/mineru_execution.py:314-321` 在锁外计算 `attempts=message.attempts + 1` 且硬编码 `lease_owner="document_jobs_worker"`，缺少实例级 owner、租约令牌与未过期租约互斥校验；公开响应模型 `DocumentJobCallbackProblemSummaryResponse` / `DocumentJobCallbackMessageSummaryResponse`（`app/domains/document_jobs/schemas/translation.py:76-95`）不暴露租约令牌字段。
- **启动恢复扫描、协调与关闭现状**：
  - `app/domains/document_jobs/recovery.py:456` 调用 `list_document_jobs()` 全表扫描；不能直接替换为 `list_active_or_unsettled_document_jobs()`（`mysql/document_jobs.py:180-191`），因 `recovery.py:316-320,361-368` 还需清理终态（`succeeded`/`failed`）任务残留的 `pending`/`running` callback，而后者不包含 `succeeded`/`failed`。
  - API lifespan（`app/main.py:146-178`）与非 callback 模式 Celery `worker_ready`（`app/workers/document_tasks.py:89-115`）均触发启动恢复且无集群级锁；既有 `file_retention_cleanup_locks` 表（`mysql/schema.py:411-420`、`sqlite/schema.py:111-123`）的三套仓储目前仅为非原子 `get_lock` + `save_lock`。
  - API 关闭时（`app/main.py:173-178`）取消 `asyncio.to_thread(recovery_service.run_startup_recovery)` 协程后立即调用 `runtime.close()`，无法中断同步线程，存在连接池 use-after-close 风险；`AppRuntime.close()`（`app/core/runtime.py:87-100`）静默 `pass` 吞掉关闭异常。
- **严格生产护栏现状**：
  - `app/core/config.py:241` 中 `production_strict_config_guard` 默认 `False`（`.env.example:193` 为 `true`，`docker/prod/docker-compose.yml:30-31` 未硬注入）；`app/core/config.py:73` 与 `.env.example:67` 中 `jobs_mysql_auto_schema_init` 仍默认 `True`（现网已落地 `JOBS_MYSQL_AUTO_SCHEMA_INIT=false` + `scripts/ops/migrate_mysql_schema.py`）。
  - `tests/test_fastapi_jobs_backend.py` 中 `build_test_runtime(..., app_env="prod")` 不调用 `validate_runtime_guardrails()`，默认值切换不会大面积波及健康检查单测。

---

## 3. 核心约束与已确认决策（D1–D3）

1. **零新增第三方依赖**：仅复用标准库（`threading`、`socket`、`os`、`uuid`、`fcntl`）与既有 MySQL / SQLite / File 持久化架构。
2. **全程零 DDL、零 Schema 版本升级（已确认 D1 = 方案 A）**：R1 仅扩展 JSON `payload` 可选字段；R2 直接在现有 `file_retention_cleanup_locks` 表及三套锁仓储上补齐真正的原子抢锁/释放原语，并以独立命名空间 `lock_name` 承载启动恢复集群租约（同步消除 `cleanup_locks` 原有非原子写入竞态）。
3. **三套持久化后端契约一致**：MySQL、SQLite、File 共享同一套纯领域状态转换规则，不得遗漏任一后端。
4. **零公开 API / OpenAPI 破坏**：不改变既有 HTTP 路径与响应字段结构；新增内部字段（`lease_token`）仅落持久化 payload，绝不泄露至响应或日志。
5. **生产护栏边界已定型（已确认 D2a = 开启，D2b = 保持 False，D3 = 30s 冷却）**：
   - 严格生产护栏默认开启并强制 MySQL 后端使用 `JOBS_MYSQL_AUTO_SCHEMA_INIT=false`（同步将 `.env.example` 改为 `false`）；
   - `STARTUP_RECOVERY_GATE_READY` 保持默认 `False`（按部署显式开启）；
   - 启动恢复引入成功短冷却窗口 `STARTUP_RECOVERY_COOLDOWN_SECONDS`（默认 `30` 秒，范围 `0..600`，`0` 关闭）。
6. **仓库工程约束**：严格遵守 `AGENTS.md` 与 `.trellis/spec/backend/` 规范，不新增 `.github/workflows` 或自动 CI 门禁；验证采用最小有效定向测试集，并诚实区分本地 fake MySQL 与真实 MySQL 并发证据边界。

---

## 4. 需求范围（R1–R3）

### R1：Callback 消息原子租约抢占与终态不可覆盖 CAS

- **缺陷锚点**：`mysql/document_jobs.py:624-740`、`sqlite/document_jobs.py:589-690`、`file/document_jobs.py:495-580`、`mineru_execution.py:257-448`、`recovery.py:361-384`。
- **需求定义**：
  1. 为 `DocumentJobCallbackMessage` 新增内部可选字段 `lease_token: str | None = None`（存量缺字段默认 `None`，回滚兼容 Pydantic 忽略未知字段）。
  2. 抽取唯一纯领域规则模块负责 callback 租约抢占与终态提交校验：
     - **原子抢占（`running`）**：仅当消息处于 `pending`，或处于 `running` 且既有租约已过期（`lease_expires_at is None` 或 `lease_expires_at <= now`）时允许抢占；锁内原子递增 `attempts = current.attempts + 1`，写入调用方实例级 `lease_owner`、本次尝试唯一 `lease_token` 与新的 `leased_at` / `lease_expires_at`。消息已终态或持有未过期租约时返回 `None` 且零写入。
     - **终态不可覆盖（`processed` / `failed` / `ignored`）**：任何已落终态的消息永远不可被再次修改或相互覆盖（返回 `None`）。
     - **Worker 持租约提交**：`mineru_execution.py::_process_callback_message` 提交终态时必须校验 `allowed_statuses={"running"}`、`expected_lease_owner`、`expected_lease_token` 与 `expected_attempts`；CAS 返回 `None` 时立即停止，不写入重复或误导性业务事件。
     - **非 Worker 直接忽略路径**：`enqueue_mineru_callback` 与 `recovery.py::execute_replay` 忽略消息时仅允许处理 `pending` 或租约已过期的 `running` 消息，不得覆写活跃未过期租约的 `running` 消息；返回 `None` 时不累计忽略计数或写事件。
  3. `mineru_execution.py` 改为生成实例级 `lease_owner`（优先 `JOBS_WORKER_ID`，否则 `worker:<hostname>:<pid>`）与单次尝试唯一 `lease_token`。
  4. 三套后端均在各自序列化边界内原子完成读-判-写（MySQL：`SELECT ... FOR UPDATE` + 同事务带 `status` 条件 `UPDATE` 且校验 `rowcount == 1`；SQLite：`BEGIN IMMEDIATE` 同连接读写；File：稳定 `.lock` 文件跨进程 `record_lock`）。

### R2：启动恢复窄查询、集群级防重租约与 API 关闭协作式取消

- **缺陷锚点**：`recovery.py:413-522`、`main.py:146-178`、`workers/document_tasks.py:89-115`、`core/runtime.py:87-100`、`infrastructure/persistence/{mysql,sqlite,file}/cleanup_locks.py`。
- **需求定义**：
  1. **窄查询替代全表扫描**：
     - `polling_only=True` 仅经 `list_active_or_unsettled_document_jobs()` 过滤 `is_mineru_polling_job()`，不调 `list_document_jobs()`，不查 callback 表。
     - `polling_only=False` 合并 `list_active_or_unsettled_document_jobs()` 与 `callback_message_store.list_replayable_callback_messages()` 涉及的去重 `job_id`（后者的终态任务按 ID 精准 `get_document_job()` 补齐），兼顾零全表扫描与终态残留 callback 清理。
  2. **零 DDL 集群级防重租约与成功冷却（D1=A, D3）**：
     - 升级 `file_retention_cleanup_locks` 三套仓储为原子 `try_acquire_lock` / `release_lock`（同步消除原 `FileRetentionCleanupLockService` 非原子写入竞态），由启动恢复以独立命名空间复用：
       - 全量恢复（API）：`document_job_startup_recovery:full`
       - 轮询恢复（Worker）：`document_job_startup_recovery:worker_polling`
     - 多实例同时启动时仅获锁实例执行扫描与入队；未获锁实例记录 `status="skipped"`、`skipped_reason="startup_recovery_lock_held"`。
     - 获锁实例 `succeeded`（`failed_jobs == 0` 且未中止）释放锁时写入 `last_succeeded_at`，在 `STARTUP_RECOVERY_COOLDOWN_SECONDS`（默认 `30` 秒，`0` 关闭）冷却窗口内，后续同作用域实例跳过重复投递（`skipped_reason="startup_recovery_recently_completed"`）；`full` 的活跃持有或成功冷却同时抑制 `worker_polling`，反过来 `worker_polling` 不抑制 `full`。
     - 恢复失败（`failed`）、降级（`degraded`）或停机中止时立即释放锁且**不写**成功冷却，确保其他实例或重启进程即刻接管；实例崩溃未释放时，超时 `STARTUP_RECOVERY_LOCK_TTL_SECONDS`（默认 `120` 秒）后自动可接管。
     - 锁存储底层异常继续沿顶层异常标为 `failed` 与脱敏 `error_code`，不得伪装为 `skipped`；管理员手工 `execute_replay(job_id)` 不受启动恢复锁限制。
  3. **API 关闭协作式取消与线程收口**：
     - `run_startup_recovery()` 新增可选参数 `stop_event: threading.Event | None = None`，在抢锁前、拉取候选后及逐任务恢复前检查停止信号；命中时释放锁（不写冷却）、将 tracker 标为 `skipped`（`skipped_reason="startup_recovery_aborted_on_shutdown"`）并退出。
     - `app/main.py::lifespan` 后台恢复改用受控具名后台线程 + `stop_event`；停机 `finally` 阶段先 `stop_event.set()`，在 `STARTUP_RECOVERY_SHUTDOWN_TIMEOUT_SECONDS`（默认 `10.0` 秒）有界超时内 `join` 等待恢复线程退出后再调用 `app.state.runtime.close()`（超时记脱敏告警）。
     - `AppRuntime.close()` 关闭异常向 `system` logger 输出脱敏告警（资源名 + 异常类名，零连接串/凭据），同时继续释放其余资源。

### R3：严格生产配置护栏默认启用与可审计逃生开关

- **缺陷锚点**：`core/config.py:73,241`、`core/startup_guard.py:97-200`、`services/health_service.py:275-305,625-665`、`.env.example:67,193`。
- **需求定义**：
  1. `Settings.production_strict_config_guard` 代码默认改为 `True`：`settings.production_like` 为真时默认启用全套严格生产护栏，`dev` / `local` / `test` 不受影响；`STARTUP_RECOVERY_GATE_READY` 保持默认 `False`（D2b）。
  2. 严格护栏新增 MySQL 启动 DDL 禁令（D2a）：`jobs_repository_backend == "mysql"` 且 `jobs_mysql_auto_schema_init=True` 时拦截启动并提示先执行 `scripts/ops/migrate_mysql_schema.py`；同步将 `.env.example` 中 `JOBS_MYSQL_AUTO_SCHEMA_INIT` 改为 `false`。
  3. 保留 `PRODUCTION_STRICT_CONFIG_GUARD=false` 作为显式紧急逃生开关（仍无条件拦截 `JOBS_ACCESS_MODE=open` 与 `change-me*` 占位符凭据），并在 `production_like` 下显式关闭时形成完整可观测链路：
     - 启动时向 `system` logger 输出脱敏结构化高危告警日志（`production_strict_config_guard_disabled`）；
     - `HealthService` 将 `production_strict_config_guard_disabled` 写入 `/health/ready` 的 `readiness_warnings` 并在 `/health/ops-alerts` 上报独立 `warning` 告警项。

---

## 5. 非范围（Out of Scope）

- **第二批范围**：主任务 Stage Lease（MinerU 首次提交 / IR 转换 / Word 渲染执行栅栏）、确定性产物幂等键（`artifact_identity_key` / `put_if_absent`）、`job_events` 语义定型与 Transactional Outbox。
- **第三批范围**：`AppRuntime` 容器拆分、`set_translation_batch_task_queue` 循环依赖消除、领域层与 FastAPI Router 拆解、`MinerUToDocumentIRService` 模块拆解、DOCX 渲染流式化、Alembic 多版本迁移与依赖锁单入口收敛。
- **仓库明令禁止项**：不新增 `.github/workflows`、不配置 GitHub Actions 或托管自动 CI 门禁。

---

## 6. 验收标准（Acceptance Criteria）

### R1（Callback 并发租约）
- [ ] **AC-1**：File（真实跨进程/多线程 + `.lock`）与 SQLite（双独立连接）并发抢占同一 `pending` callback 消息时，有且仅有一个返回 `running`（`attempts == 1` 且带非空 `lease_token`），另一个返回 `None`；未过期 `running` 消息再次抢占必返回 `None`。
- [ ] **AC-2**：`running` 租约过期（`lease_expires_at <= now`）后允许新消费者接管，`attempts` 锁内单调递增并颁发新 `lease_token`；旧持有者用旧 `lease_owner`/`lease_token`/`attempts` 提交终态被拒绝（返回 `None`），不覆写新持有者或终态。
- [ ] **AC-3**：终态消息（`processed`/`failed`/`ignored`）不可被任何后续调用覆写或重新抢占；非 Worker 忽略路径（`enqueue_mineru_callback`、`recovery.execute_replay`）不会覆写未过期 `running` 消息。
- [ ] **AC-4**：fake MySQL 合同测试验证 `MysqlDocumentJobCallbackMessageStore` 写操作在同一连接事务内先执行 `SELECT ... FOR UPDATE` 再执行带 `status` 条件 `UPDATE` 且异常回滚；`MinerUExecution` 使用实例级 `lease_owner`，CAS 竞争落败不产生重复终态事件。

### R2（启动恢复协调与关闭安全）
- [ ] **AC-5**：`run_startup_recovery()` 在 `polling_only=False` 与 `polling_only=True` 路径下均零调用 `list_document_jobs()`；同时已终态（`succeeded`/`failed`）任务残留的 `pending` callback 仍被 API 启动恢复清理为 `ignored`。
- [ ] **AC-6**：基于原子化 `file_retention_cleanup_locks` 仓储（零 DDL），双实例并发启动恢复仅获锁者执行投递，另一实例返回 `skipped`（`startup_recovery_lock_held`）且零重复入队；`succeeded` 后在 `STARTUP_RECOVERY_COOLDOWN_SECONDS` 内后续同作用域及 `worker_polling` 实例返回 `skipped`（`startup_recovery_recently_completed`）；前序失败/降级/停机中止时立即释放锁且不写冷却；`FileRetentionCleanupLockService` 既有 fencing 合同测试继续通过。
- [ ] **AC-7**：API 后台恢复运行中触发停机时，经 `stop_event` 协作式中止并在有界超时内等待恢复线程退出后再调用 `runtime.close()`；验证恢复线程早于连接池关闭退出、锁已释放且无 use-after-close 异常；`AppRuntime.close()` 异常记脱敏告警日志且继续关闭其余资源。

### R3（严格生产配置护栏）
- [ ] **AC-8**：未显式传 `production_strict_config_guard` 时，`app_env="prod"` 或 `single_tenant_public` 下 `build_runtime()` 默认启用严格护栏，拦截不合规拓扑及 MySQL 下的 `JOBS_MYSQL_AUTO_SCHEMA_INIT=true`；`dev/local/test` 不受影响，`startup_recovery_gate_ready` 保持默认 `False`。
- [ ] **AC-9**：显式设 `PRODUCTION_STRICT_CONFIG_GUARD=false` 时，近生产仍拦截 `JOBS_ACCESS_MODE=open` 与 `change-me*` 占位符，并在启动日志、`/health/ready`（`readiness_warnings`）与 `/health/ops-alerts` 中输出 `production_strict_config_guard_disabled` 告警；`.env.example` 同步更新并通过零未知键校验。

### 通用质量门禁
- [ ] **AC-10**：定向单测（R1/R2/R3 新增与受影响回归测试）及 `scripts/ops/check_repository_hygiene.py` 全部通过；文档与 Spec 同步更新；真实 MySQL 8.4 InnoDB 行锁并发在验证记录中明确标注为隔离/上线前门禁，不以 fake MySQL 冒充。
