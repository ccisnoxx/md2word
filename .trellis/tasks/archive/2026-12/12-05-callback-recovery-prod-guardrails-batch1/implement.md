# Implement：第一批高优项 — 实施与验证计划

对应定稿 [prd.md](./prd.md) 与 [design.md](./design.md)。当前任务处于 `planning` 阶段，**待用户评审确认本计划并明确授权后**，再执行 `task.py start` 与编码实施。

---

## 1. 有序实施清单（Step 1 ~ Step 5）

### Step 1（R1：Callback 消息原子租约与终态 CAS）
1. **领域模型与纯规则**：
   - 修改 `app/domains/document_jobs/models.py`：在 `DocumentJobCallbackMessage` 新增可选字段 `lease_token: str | None = None`。
   - 新增 `app/domains/document_jobs/callback_state.py`：实现 UTC 归一化、`TERMINAL_CALLBACK_STATUSES`、`claim_callback_message_state()` 与 `finish_callback_message_state()`。
   - 修改 `app/domains/document_jobs/repository.py`：扩展 `DocumentJobCallbackMessageStoreProtocol` 的 `mark_callback_message_{running,processed,failed,ignored}` 签名与返回类型（`DocumentJobCallbackMessage | None`）。
2. **三套持久化后端同步落地**：
   - 修改 `app/infrastructure/persistence/mysql/document_jobs.py`：`MysqlDocumentJobCallbackMessageStore` 所有写方法改为单连接短事务 `SELECT payload ... FOR UPDATE` → 调用 `callback_state` → 同连接 `UPDATE ... WHERE message_id = %s AND status = %s` 并校验 `cursor.rowcount == 1`。
   - 修改 `app/infrastructure/persistence/sqlite/document_jobs.py`：`SqliteDocumentJobCallbackMessageStore` 改为同连接 `BEGIN IMMEDIATE` + 相同纯规则 + 条件 `UPDATE`。
   - 修改 `app/infrastructure/persistence/file/document_jobs.py`：`FileDocumentJobCallbackMessageStore` 使用 `record_lock(dir / f"{message_id}.lock")` 与 `record_lock(dir / "_dedupe.lock")` 串行化读写与原子替换。
3. **消费端与忽略端改造**：
   - 修改 `app/domains/document_jobs/mineru_execution.py`：新增 `_callback_lease_owner()`（优先 `JOBS_WORKER_ID`，否则 `worker:<hostname>:<pid>`）与单次尝试唯一 `lease_token`；`_process_callback_message` 全部终态提交携带 `expected_lease_owner`/`expected_lease_token`/`expected_attempts` 与 `allowed_statuses={"running"}`，CAS 返 `None` 时记脱敏 warning 并停止写重复事件；`enqueue_mineru_callback` 非解析态忽略传 `require_expired_lease_if_running=True`。
   - 修改 `app/domains/document_jobs/recovery.py`：`execute_replay` 终态清理 callback 传 `require_expired_lease_if_running=True`，返回 `None` 时不累计忽略数且不写事件。

### Step 2（R2：启动恢复窄查询、零 DDL 原子锁与关闭安全）
1. **原子锁原语升级（D1 = 方案 A）**：
   - 修改 `app/domains/files/cleanup_lock.py`：新增 `LockAcquireAttempt`、纯锁判定辅助函数与协议方法 `try_acquire_lock` / `refresh_lock` / `release_lock`，并将 `FileRetentionCleanupLockService.acquire/refresh/release` 委托至原子端口（保持既有异常码不变）。
   - 修改 `app/infrastructure/persistence/{mysql,sqlite,file}/cleanup_locks.py`：分别用 MySQL `FOR UPDATE` + 首次 `INSERT` 主键冲突重试、SQLite `BEGIN IMMEDIATE`、File 稳定 `file_retention_cleanup_locks.lock` 跨进程锁实现原子抢锁/续租/释放。
2. **窄查询、集群锁与协作式停止**：
   - 修改 `app/core/config.py`：新增 `startup_recovery_lock_ttl_seconds`（默认 `120`）、`startup_recovery_cooldown_seconds`（默认 `30`，D3）、`startup_recovery_shutdown_timeout_seconds`（默认 `10.0`），并纳入 `startup_guard.py::build_sanitized_startup_config_summary`。
   - 修改 `app/domains/document_jobs/recovery.py`：
     - 新增 `_load_startup_recovery_candidates(*, polling_only)`（`list_active_or_unsettled_document_jobs()` ∪ `list_replayable_callback_messages()` 涉及 `job_id`，移除全表 `list_document_jobs()`）；
     - 新增可选 `coordination_lock_repository` 注入，接入 `document_job_startup_recovery:full` / `:worker_polling` 作用域锁与非对称成功冷却；
     - `run_startup_recovery()` 新增可选 `stop_event: threading.Event | None = None`，在各检查点协作式中止并安全释放锁（不写冷却）。
   - 修改 `app/composition/document_pipeline.py`：向 `DocumentJobRecoveryService` 注入 `adapters.file_retention_cleanup_lock_repository`。
3. **API 停机收口与连接池关闭日志**：
   - 修改 `app/main.py`：`lifespan` 后台恢复改用具名 `threading.Thread` + `stop_event`，`finally` 中先 `stop_event.set()` 再有界 `await asyncio.to_thread(thread.join, shutdown_timeout)`，超时记脱敏告警后再执行 `app.state.runtime.close()`。
   - 修改 `app/core/runtime.py`：`AppRuntime.close()` 关闭异常向 `system` logger 输出脱敏告警（资源名 + 异常类名），不静默 `pass` 且继续释放后续资源。

### Step 3（R3：严格生产护栏默认启用、MySQL DDL 禁令与逃生告警）
1. 修改 `app/core/config.py`：`production_strict_config_guard` 默认改为 `True`（`startup_recovery_gate_ready` 保持 `False`，D2b）。
2. 修改 `app/core/startup_guard.py`：
   - 近生产显式关闭严格护栏时向 `system` logger 输出脱敏 `WARNING`（`production_strict_config_guard_disabled`）；
   - 严格分支新增 D2a 校验：`jobs_repository_backend == "mysql" and jobs_mysql_auto_schema_init` 拦截启动。
3. 修改 `app/services/health_service.py`：近生产关闭严格护栏时，将 `production_strict_config_guard_disabled` 写入 `readiness_warnings` 并在 `build_ops_alerts_response()` 输出独立 `HealthOpsAlertItem`（`severity="warning"`）。
4. 修改 `.env.example`：`JOBS_MYSQL_AUTO_SCHEMA_INIT=false`，补充 R2 三个启动恢复环境变量样例。

### Step 4（新增专项测试与既有夹具适配）
1. **新增专项测试**：
   - 新增 `tests/test_callback_message_lease_concurrency.py`：覆盖 File 跨进程/多线程与 SQLite 双连接并发抢占、过期接管、旧令牌提交拒写、终态不可覆盖、非 Worker 忽略不覆写活跃租约、fake MySQL `FOR UPDATE` + 条件 `UPDATE` + 回滚、以及 `MinerUExecution` 竞争失败零重复事件。
2. **既有测试适配与扩展**：
   - `tests/test_database_job_repository.py`：扩展 fake MySQL cursor 支持 `document_job_callback_messages` 的 `FOR UPDATE` / 条件 `UPDATE` (`rowcount`) 与 `file_retention_cleanup_locks` 的 `IN (...) FOR UPDATE` / `INSERT` 冲突校验，保留并验证 `test_cleanup_lock_service_enforces_fencing_and_expiry` 与 callback 合同测试。
   - `tests/test_startup_recovery_readiness.py`：将 L114/122/193/204 对旧 `list_document_jobs` 的 patch 适配为 `list_active_or_unsettled_document_jobs`；新增窄查询零全表扫、终态残留 callback 清理、双实例并发锁跳过、冷却窗口跳过（含 `full` 抑制 `worker_polling`）、失败不写冷却，以及停机 `stop_event` 协作退出早于 `runtime.close()` 的回归测试。
   - `tests/test_mysql_pool_and_schema_gate.py` / `tests/test_worker_template_bootstrap.py`：补充 `AppRuntime.close()` 异常记告警且继续释放后续资源、Worker 轮询恢复复用锁仓储测试。
   - `tests/test_startup_config_guard.py`：更新 `_valid_strict_prod_settings` 补齐 `jobs_mysql_auto_schema_init=False`；新增“近生产默认开启严格护栏”、“拦截 MySQL `jobs_mysql_auto_schema_init=True`”、“显式关闭严格护栏触发启动日志 + `/health/ready` + `/health/ops-alerts` 告警”用例。
   - 适配既有严格护栏夹具（因 D2a 生效，以下三处补 `jobs_mysql_auto_schema_init=False`）：
     - `tests/test_cookie_auth_and_csrf.py:76-99`
     - `tests/test_edge_auth_and_http_security_batch4a.py:129-160`
     - `tests/test_pdf_sandbox.py:130-156`

### Step 5（Spec 同步、触及范围文档审校与质量门禁）
1. 同步更新 `.trellis/spec/backend/database-guidelines.md`（正式回调消息原子租约合同与 `file_retention_cleanup_locks` 原子抢锁/启动恢复命名空间合同）与 `.trellis/spec/backend/runtime-configuration.md`（严格生产护栏默认开启、MySQL 自动 DDL 禁令、启动恢复锁/冷却/停机超时配置及停机收口合同）。
2. 执行触及范围中文注释/docstring 审校（遵循 `AGENTS.md` Language 规则）。
3. 运行下方定向验证命令，完成 `git diff` 自审与独立只读风险审查（重点核查锁序、死锁/唯一冲突、停机竞态与护栏兼容性）。

---

## 2. 定向验证命令（最小有效集合）

- **V1（R1 Callback 并发与三后端持久化合同）**：
  ```bash
  .venv/bin/python -m unittest tests.test_callback_message_lease_concurrency tests.test_database_job_repository tests.test_online_table_value_worker tests.test_jwt_and_callback_hardening
  ```
- **V2（R2 启动恢复窄查询、集群锁与关闭安全）**：
  ```bash
  .venv/bin/python -m unittest tests.test_startup_recovery_readiness tests.test_worker_template_bootstrap tests.test_mysql_pool_and_schema_gate
  ```
- **V3（R3 严格生产护栏、健康告警与既有护栏夹具回归）**：
  ```bash
  .venv/bin/python -m unittest tests.test_startup_config_guard tests.test_db_queue_oom_ssrf_batch4b tests.test_cookie_auth_and_csrf tests.test_edge_auth_and_http_security_batch4a tests.test_pdf_sandbox
  ```
- **V4（仓库卫生检查 — 仅检查本次触及文件）**：
  ```bash
  .venv/bin/python scripts/ops/check_repository_hygiene.py --files <本次新增与修改文件>
  ```

> 说明：遵循 `AGENTS.md` Validation 规则，不机械跑全仓测试，不新增任何 CI 配置；上述 V1–V3 已覆盖全部改动与直接受影响契约。

---

## 3. 高风险文件、回滚点与上线门禁

- **高风险文件**：
  - `app/infrastructure/persistence/mysql/document_jobs.py` & `mysql/cleanup_locks.py`（行锁顺序、首次 `INSERT` 唯一冲突重试与事务提交/回滚）；
  - `app/domains/document_jobs/mineru_execution.py`（回调消费与 CAS 失配分支不能阻断或误标正常任务）；
  - `app/main.py`（`lifespan` 后台线程停机超时不能导致 uvicorn 无限挂起）；
  - `app/core/startup_guard.py`（默认启用严格护栏不能误伤 `dev`/`local`/`test` 开发测试环境）。
- **独立回滚点**：
  - Step 1（R1）、Step 2（R2）、Step 3（R3）彼此解耦且均零 DDL，可按模块或整批直接回退镜像；
  - R3 在生产环境支持通过 `PRODUCTION_STRICT_CONFIG_GUARD=false` 零代码应急回退。
- **上线前门禁（非本地 fake 可替代）**：
  - 真实 MySQL 8.4 环境下验证 InnoDB `SELECT ... FOR UPDATE` 跨连接互斥、锁超时/断连释放；
  - 生产滚动发布时确保全部 Worker 副本切换至新镜像，避免长期混跑旧无锁回调写者。

---

## 4. `task.py start` 前置确认门

- [x] `prd.md` 已完成无损收敛（无未决阻塞问题，D1–D3 已全部合入需求与验收标准）
- [x] `design.md` 已定稿（无歧义实现蓝图与兼容性/回滚策略齐全）
- [x] `implement.md` 已完成（有序步骤、夹具清单、定向验证命令与风险门禁齐全）
- [ ] 等待用户确认规划产物并授权开始实施（收到确认后再执行 `python3 ./.trellis/scripts/task.py start 12-05-callback-recovery-prod-guardrails-batch1`）
