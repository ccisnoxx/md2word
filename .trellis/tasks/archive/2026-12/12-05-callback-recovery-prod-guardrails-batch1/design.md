# Design：第一批高优项 — 并发租约、启动恢复协调与关闭安全、严格生产护栏

本文为 [prd.md](./prd.md) 的定稿技术设计（已按已确认决策定型：D1 = 方案 A 零 DDL 复用并原子化 `file_retention_cleanup_locks`；D2a = 严格护栏强制 `JOBS_MYSQL_AUTO_SCHEMA_INIT=false`；D2b = `STARTUP_RECOVERY_GATE_READY` 保持默认 `False`；D3 = `STARTUP_RECOVERY_COOLDOWN_SECONDS` 默认 `30` 秒）。

---

## 1. 模块边界与变更总览

| 需求 | 唯一规则/协调 Owner | 受影响源码文件 |
|---|---|---|
| **R1 Callback 原子租约** | 新增 `app/domains/document_jobs/callback_state.py` | `app/domains/document_jobs/models.py`、`repository.py`、`mineru_execution.py`、`recovery.py`、`app/infrastructure/persistence/{mysql,sqlite,file}/document_jobs.py` |
| **R2 启动恢复协调与关闭安全** | `app/domains/document_jobs/recovery.py` + `app/domains/files/cleanup_lock.py` 原子锁契约 | `app/domains/files/cleanup_lock.py`、`app/infrastructure/persistence/{mysql,sqlite,file}/cleanup_locks.py`、`app/domains/document_jobs/recovery.py`、`app/composition/document_pipeline.py`、`app/main.py`、`app/workers/document_tasks.py`、`app/core/runtime.py`、`app/core/config.py` |
| **R3 严格生产配置护栏** | `app/core/startup_guard.py` + `app/core/config.py` | `app/core/config.py`、`app/core/startup_guard.py`、`app/services/health_service.py`、`.env.example` |

核心边界约束：
- 全程**零 DDL、零 Schema 版本迁移、零新增第三方依赖、零公开 API / OpenAPI 破坏**；
- 锁与数据库事务内严禁执行 MinerU HTTP、文件对象存储、Celery 入队或外部网络 I/O；
- 所有内部字段（`lease_token`、锁 metadata）仅存 JSON `payload`，绝不透出公开响应或明文日志。

---

## 2. R1 详细设计：Callback 消息原子租约与终态 CAS

### 2.1 模型与实例身份

- **`DocumentJobCallbackMessage`**（`app/domains/document_jobs/models.py:361-380`）：
  - 新增内部可选字段：`lease_token: str | None = None`。
  - 该模型继承标准 `pydantic.BaseModel`（未设置 `extra="forbid"`）：存量 JSON 缺该字段时反序列化为 `None`；回滚至旧镜像读取带 `lease_token` 的 JSON 时自动忽略未知字段。
- **消费者身份生成**（`app/domains/document_jobs/mineru_execution.py`）：
  - 新增辅助 `_callback_lease_owner()`：优先取非空 `os.environ.get("JOBS_WORKER_ID", "").strip()`，否则取 `f"worker:{socket.gethostname()}:{os.getpid()}"`（截断至 ≤128 字符）。
  - 每次消费尝试生成独立随机 `lease_token = f"cbl_{uuid4().hex}"`。

### 2.2 纯状态机规则（`app/domains/document_jobs/callback_state.py`）

三套持久化后端统一在各自序列化锁内调用以下纯函数，确保并发判定逻辑单一真源：

1. **`TERMINAL_CALLBACK_STATUSES = frozenset({"processed", "failed", "ignored"})`**；`_to_utc(dt)` 统一归一化 naive/aware `datetime`，禁止 ISO 字符串字典序比较。
2. **`claim_callback_message_state(...) -> DocumentJobCallbackMessage | None`**：
   - `current.status in TERMINAL_CALLBACK_STATUSES` → 返回 `None`。
   - `current.status == "running"` 且 `current.lease_expires_at is not None` 且 `_to_utc(current.lease_expires_at) > _to_utc(now)` → 返回 `None`（未过期租约严禁任何并发者——含同进程另一线程——抢占）。
   - 允许抢占时：锁内计算 `next_attempts = current.attempts + 1`（若旧低级调用显式传 `explicit_attempts`，取 `max(current.attempts + 1, explicit_attempts)` 保证单调不减），置 `status="running"`、`attempts=next_attempts`、`lease_owner`、`lease_token`、`leased_at`、`lease_expires_at`、`error_code=None`、`error_message=None`、`updated_at`。
3. **`finish_callback_message_state(...) -> DocumentJobCallbackMessage | None`**：
   - 校验 `target_status in TERMINAL_CALLBACK_STATUSES`。
   - **终态硬不变量**：`current.status in TERMINAL_CALLBACK_STATUSES` → 始终返回 `None`。
   - 依次校验 `allowed_statuses`、`expected_lease_owner`、`expected_lease_token`、`expected_attempts`；任一不匹配返回 `None`。
   - 当 `require_expired_lease_if_running=True` 且 `current.status == "running"` 时，校验 `current.lease_expires_at is None or _to_utc(current.lease_expires_at) <= _to_utc(now or updated_at)`；活跃未过期租约返回 `None`。
   - 终态构造：
     - `processed`：写 `status="processed"`、`lease_token=None`、`updated_at`（保留既有 `lease_owner`/`leased_at` 供诊断兼容）；
     - `failed` / `ignored`：写 `status`、`error_code`、`error_message`、`lease_owner=None`、`lease_token=None`、`leased_at=None`、`lease_expires_at=None`、`updated_at`。

### 2.3 仓储协议与三套后端序列化边界

**`DocumentJobCallbackMessageStoreProtocol`**（`app/domains/document_jobs/repository.py:290-331`）保持既有方法名，扩展条件 CAS 参数并将终态写方法返回值收口为 `DocumentJobCallbackMessage | None`：

```python
def mark_callback_message_running(
    self,
    message_id: str,
    *,
    attempts: int | None = None,
    lease_owner: str | None,
    lease_token: str | None = None,
    leased_at: Any,
    lease_expires_at: Any,
    updated_at: Any,
    now: Any | None = None,
) -> DocumentJobCallbackMessage | None: ...

def mark_callback_message_processed(
    self,
    message_id: str,
    *,
    updated_at: Any,
    expected_lease_owner: str | None = None,
    expected_lease_token: str | None = None,
    expected_attempts: int | None = None,
    allowed_statuses: set[str] | None = None,
) -> DocumentJobCallbackMessage | None: ...

def mark_callback_message_failed(
    self,
    message_id: str,
    *,
    error_code: str,
    error_message: str,
    updated_at: Any,
    expected_lease_owner: str | None = None,
    expected_lease_token: str | None = None,
    expected_attempts: int | None = None,
    allowed_statuses: set[str] | None = None,
) -> DocumentJobCallbackMessage | None: ...

def mark_callback_message_ignored(
    self,
    message_id: str,
    *,
    error_code: str,
    error_message: str,
    updated_at: Any,
    expected_lease_owner: str | None = None,
    expected_lease_token: str | None = None,
    expected_attempts: int | None = None,
    allowed_statuses: set[str] | None = None,
    require_expired_lease_if_running: bool = False,
    now: Any | None = None,
) -> DocumentJobCallbackMessage | None: ...
```

**三套后端序列化实现**：

| 后端 | 序列化原语 | 锁内写回细节 |
|---|---|---|
| **MySQL** (`mysql/document_jobs.py`) | 单连接短事务内 `SELECT payload FROM document_job_callback_messages WHERE message_id = %s FOR UPDATE` | 调用 `callback_state`；返回 `None` 直接结束事务不写；否则同连接执行 `UPDATE document_job_callback_messages SET job_id = %s, status = %s, dedupe_key = %s, payload = %s, created_at = %s, updated_at = %s WHERE message_id = %s AND status = %s`（匹配锁内 `current.status`）并校验 `cursor.rowcount == 1`（非 1 抛 `RuntimeError` 回滚）。 |
| **SQLite** (`sqlite/document_jobs.py`) | 单连接先 `BEGIN IMMEDIATE`，再 `SELECT payload ... WHERE message_id = ?` | 同上纯函数判定；同连接条件 `UPDATE ... WHERE message_id = ? AND status = ?`，校验 `cursor.rowcount == 1`。 |
| **File** (`file/document_jobs.py`) | 稳定旁路锁 `record_lock(dir / f"{message_id}.lock")`；`put_or_get_callback_message` 使用稳定 `record_lock(dir / "_dedupe.lock")` | 锁内读取最新 JSON、调用纯函数、临时文件原子 `replace()` 写回。 |

### 2.4 调用方改造矩阵

| 调用点 | 传递参数 | 返回 `None` 时的处理 |
|---|---|---|
| `mineru_execution.py::_process_callback_message`（抢占） | `attempts=None`, `lease_owner=self._callback_lease_owner()`, `lease_token=f"cbl_{uuid4().hex}"`, `now=now` | 直接 `return job`（已被其他 Worker 持有或已终态）。 |
| `mineru_execution.py::_process_callback_message`（全部 `processed`/`ignored`/`failed` 提交） | `expected_lease_owner=running_message.lease_owner`, `expected_lease_token=running_message.lease_token`, `expected_attempts=running_message.attempts`, `allowed_statuses={"running"}` | 租约失配：输出脱敏 `business` warning 日志（仅含 `job_id`/`message_id`/`attempts`），直接返回最新 `job`，**不写重复业务事件**。 |
| `mineru_execution.py::enqueue_mineru_callback`（L259） | `allowed_statuses={"pending", "running"}`, `require_expired_lease_if_running=True`, `now=utc_now()` | 返回 `None` 时回读最新消息，不写 `mineru_callback_ignored` 事件。 |
| `recovery.py::execute_replay`（L363） | `allowed_statuses={"pending", "running"}`, `require_expired_lease_if_running=True`, `now=utc_now()` | 返回 `None` 时跳过，不递增 `ignored_callback_messages`，不写 `recovery_callback_ignored` 事件。 |

> **测试桩兼容细节**：`tests/test_online_table_value_worker.py:155` 通过 `mock.Mock()` 返回不带 `lease_token` 的 `running_message`；上述调用直接传递 `running_message.lease_owner` / `running_message.lease_token` / `running_message.attempts`，与现有 `mock.Mock` 断言完全兼容。

---

## 3. R2 详细设计：启动恢复窄查询、集群级防重租约与关闭安全

### 3.1 候选任务窄查询

`DocumentJobRecoveryService._load_startup_recovery_candidates(*, polling_only: bool) -> list[DocumentJobRecord]`：

1. 优先调用 `self.job_repository.list_active_or_unsettled_document_jobs()`（MySQL/SQLite 走 `idx_document_jobs_archived_status` 索引）；仅当轻量测试桩未实现该属性时回退 `list_document_jobs()`（与 `HealthService._build_document_job_observation()` 一致）。
2. **`polling_only=True`**：直接过滤 `[job for job in active_jobs if not job.is_deleting_or_deleted and is_mineru_polling_job(self.settings, job)]`，不查 callback 表。
3. **`polling_only=False`**：
   - 将 `active_jobs` 放入 `candidates_by_id: dict[str, DocumentJobRecord]`。
   - 调用 `self.callback_message_store.list_replayable_callback_messages()`（MySQL/SQLite 走 `idx_document_job_callback_messages_status_created_at` 索引，仅扫描 `pending`/`running` 行）。
   - 提取不在 `candidates_by_id` 中的去重 `job_id`，逐一 `get_document_job(job_id)` 补入（精准覆盖终态任务下残留待清理的 callback）。
   - 过滤 `is_deleting_or_deleted`，按 `(job.created_at, job.id)` 稳定排序返回。

### 3.2 零 DDL 集群级防重租约与冷却（D1 = 方案 A，D3 = 30s）

#### 原子锁契约（`app/domains/files/cleanup_lock.py`）

保留现有 `FileRetentionCleanupLockRecord`、`FileRetentionCleanupLockConflict`、`FileRetentionCleanupLockService` 与 `save_lock`/`get_lock` 公开契约，在 `FileRetentionCleanupLockRepositoryProtocol` 上新增原子操作端口（及结果数据类 `LockAcquireAttempt`）：

```python
@dataclass(frozen=True, slots=True)
class LockAcquireAttempt:
    acquired: bool
    reason: Literal["acquired", "lock_held", "recently_completed"]
    record: FileRetentionCleanupLockRecord | None = None
    blocking_lock_name: str | None = None
```

新增协议方法：
- `try_acquire_lock(lock_name: str, *, owner_id: str, ttl_seconds: int, now: datetime, cooldown_seconds: int = 0, suppress_if_active_or_recent_lock_names: Sequence[str] = (), metadata: dict[str, str] | None = None) -> LockAcquireAttempt`
- `refresh_lock(lock_name: str, *, owner_id: str, fencing_token: int, ttl_seconds: int, now: datetime) -> FileRetentionCleanupLockRecord | None`
- `release_lock(lock_name: str, *, owner_id: str, fencing_token: int, now: datetime, metadata_patch: dict[str, str] | None = None) -> FileRetentionCleanupLockRecord | None`

纯判定辅助收口在 `cleanup_lock.py`，由三套后端在各自原子锁内调用：
- 检查 `suppress_if_active_or_recent_lock_names`（按字典序连同 `lock_name` 一并锁定读取）：
  - 若任一抑制锁处于活跃未过期态（`is_active_at(now)`）→ 返回 `LockAcquireAttempt(acquired=False, reason="lock_held", ...)`；
  - 若 `cooldown_seconds > 0` 且任一抑制锁的 `metadata["last_succeeded_at"]` 在 `now - cooldown_seconds` 之内 → 返回 `LockAcquireAttempt(acquired=False, reason="recently_completed", ...)`。
- 检查目标 `lock_name` 自身：
  - 若 `current.is_active_at(now)` → 返回 `LockAcquireAttempt(acquired=False, reason="lock_held", ...)`；
  - 若 `cooldown_seconds > 0` 且 `current.metadata.get("last_succeeded_at")` 在 `now - cooldown_seconds` 之内 → 返回 `LockAcquireAttempt(acquired=False, reason="recently_completed", ...)`；
  - 否则生成 `next_token = (current.fencing_token if current else 0) + 1`，保留既有非冲突 metadata 并合入本次 `metadata`，置 `status="active"` 写回。
- 同步将 `FileRetentionCleanupLockService.acquire/refresh/release` 委托至原子端口（保持原有异常码 `cleanup_lock_already_held`、`cleanup_lock_fencing_token_mismatch`、`cleanup_lock_expired`、`cleanup_lock_owner_mismatch` 等 100% 不变）。

**三套后端原子实现**（直接复用既有 `file_retention_cleanup_locks` 表与文件，零 DDL）：

| 后端 | 原子实现 |
|---|---|
| **MySQL** (`mysql/cleanup_locks.py`) | 单连接事务内按固定字典序对涉及的 `lock_name` 执行 `SELECT lock_name, payload FROM file_retention_cleanup_locks WHERE lock_name IN (...) ORDER BY lock_name FOR UPDATE`；目标行已存在时执行条件 `UPDATE ... WHERE lock_name = %s AND fencing_token = %s`；目标行首次创建时执行 `INSERT INTO file_retention_cleanup_locks (...) VALUES (...)`（不带 `ON DUPLICATE KEY UPDATE`），若并发首次插入触发主键唯一冲突（`IntegrityError` / `1062`），显式回滚后在有界重试（最多 1 次）重新走 `FOR UPDATE` 判定，彻底消除空表首次并发插入竞争。 |
| **SQLite** (`sqlite/cleanup_locks.py`) | 单连接先 `BEGIN IMMEDIATE`，再读取涉及的 `lock_name` 行，判定并执行 `INSERT` / `UPDATE`。 |
| **File** (`file/cleanup_locks.py`) | 使用稳定旁路锁 `record_lock(self.backend.data_dir / "config" / "file_retention_cleanup_locks.lock")` 包裹整套读-判-写，原子 `write_json()` 落盘。 |

#### 作用域、非对称冷却与状态映射

| 调用入口 | `lock_name` | `suppress_if_active_or_recent_lock_names` | 行为 |
|---|---|---|---|
| API 启动恢复 (`polling_only=False`) | `document_job_startup_recovery:full` | `()` | 获锁覆盖全量活跃任务与终态残留 callback；不因 `worker_polling` 跳过 |
| Worker 轮询恢复 (`polling_only=True`) | `document_job_startup_recovery:worker_polling` | `("document_job_startup_recovery:full",)` | `full` 正在运行或刚成功完成冷却期内时自动跳过，避免重复续投轮询任务 |

- 锁释放语义：
  - `failed_jobs == 0` 且未中止 → `release_lock(..., metadata_patch={"last_succeeded_at": now.isoformat()})`；
  - `failed_jobs > 0`（`degraded`）、顶层异常（`failed`）或停机中止（`aborted`）→ `release_lock(..., metadata_patch=None)`（不更新 `last_succeeded_at`，允许其他实例立即接管）。
- 跟踪器与结果映射：
  - 未获锁（`reason="lock_held"`）→ `skipped_reason="startup_recovery_lock_held"`，`status="skipped"`（`ready=True`）；
  - 冷却跳过（`reason="recently_completed"`）→ `skipped_reason="startup_recovery_recently_completed"`，`status="skipped"`（`ready=True`）；
  - 锁仓储抛 DB/IO 异常 → 进入顶层 `except Exception`，标 `status="failed"` 与脱敏 `error_code`（绝不伪装为 `skipped`）。
- 依赖接线：`build_document_pipeline()`（`app/composition/document_pipeline.py:198-204`）将 `adapters.file_retention_cleanup_lock_repository` 注入 `DocumentJobRecoveryService(..., coordination_lock_repository=...)`；该参数默认 `None`，不破坏未注入锁仓储的轻量单测构造。
- 新增运行配置（`app/core/config.py`，同步补入 `.env.example` 与 `build_sanitized_startup_config_summary`）：
  - `startup_recovery_lock_ttl_seconds: int = Field(default=120, ge=10, le=3600)`
  - `startup_recovery_cooldown_seconds: int = Field(default=30, ge=0, le=600)`
  - `startup_recovery_shutdown_timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)`

### 3.3 API 停机协作式取消与消除 `to_thread` 竞态

1. **`DocumentJobRecoveryService.run_startup_recovery(..., stop_event: threading.Event | None = None)`**：
   - 在抢锁前、获锁后/加载候选后、循环每条 `job` 执行 `preview_replay` 与 `execute_replay` 前检查 `stop_event is not None and stop_event.is_set()`。
   - 触发中止时：在 `finally` 中安全释放已持有的恢复锁（不写 `last_succeeded_at`），调用 `startup_recovery_tracker.mark_skipped("startup_recovery_aborted_on_shutdown", mode=resolved_mode)`，记录脱敏 `INFO` 日志并返回 `DocumentJobStartupRecoveryResult(..., skipped_reason="startup_recovery_aborted_on_shutdown")`。
2. **`app/main.py::lifespan`（L145-179）**：
   - `background` 模式改为创建 `recovery_stop_event = threading.Event()` 与具名线程 `threading.Thread(target=_run_background_recovery, name="md2word-startup-recovery", daemon=True)`，挂载 `app.state.startup_recovery_stop_event` 与 `app.state.startup_recovery_thread`（移除 `asyncio.to_thread` 的脱离式 cancel）。
   - `finally` 停机顺序严格为：
     1. `recovery_stop_event.set()`；
     2. 若 `recovery_thread.is_alive()`，执行 `await asyncio.to_thread(recovery_thread.join, shutdown_timeout)`；
     3. 若超时后仍存活，向 `system` logger 记录脱敏 `WARNING`；
     4. 若 `owns_runtime`，调用 `app.state.runtime.close()`。
   - `blocking` 模式仍于 `yield` 前同步完成，传入 `stop_event=None`。
3. **`AppRuntime.close()`（`app/core/runtime.py:87-100`）**：
   - 逐一关闭 `document_job_task_queue`、`translation_batch_task_queue`、`persistence_adapters`；单资源关闭抛错时向 `logging.getLogger("system")` 记录 `warning("[runtime_close resource=%s error_type=%s] 运行时资源关闭异常。", resource_name, type(exc).__name__)` 并继续关闭剩余资源。

---

## 4. R3 详细设计：严格生产配置护栏默认启用与可审计逃生

### 4.1 默认策略与 MySQL 启动 DDL 禁令（D2a = 开启，D2b = False）

- **`app/core/config.py`**：
  - `production_strict_config_guard: bool = True`（原为 `False`）；
  - `startup_recovery_gate_ready: bool = False`（保持默认 `False` 不变）。
- **`app/core/startup_guard.py::validate_runtime_guardrails(settings)`**：
  - `if not settings.production_like: return`（`dev`/`local`/`test` 不受影响）。
  - 基础必选护栏保持无条件执行：`JOBS_ACCESS_MODE=open` 与 `change-me*` 占位符拦截。
  - 若 `not settings.production_strict_config_guard`：
    - 向 `logging.getLogger("system")` 输出结构化高危告警：
      `[startup_guard=production_strict_config_guard_disabled app_env=%s public_deployment_mode=%s] 近生产环境已显式关闭严格配置护栏，存在降级安全风险，请尽快恢复 PRODUCTION_STRICT_CONFIG_GUARD=true。`
    - 随后返回。
  - 严格分支新增 D2a 校验：
    ```python
    if settings.jobs_repository_backend == "mysql" and settings.jobs_mysql_auto_schema_init:
        violations.append(
            "严格生产模式下使用 MySQL 时 JOBS_MYSQL_AUTO_SCHEMA_INIT 必须为 false（请先执行 scripts/ops/migrate_mysql_schema.py）"
        )
    ```
- **`.env.example`**：
  - L67 调整为 `JOBS_MYSQL_AUTO_SCHEMA_INIT=false`（注释提示首次部署或升级先运行 `scripts/ops/migrate_mysql_schema.py`）；
  - 补充 `STARTUP_RECOVERY_LOCK_TTL_SECONDS=120`、`STARTUP_RECOVERY_COOLDOWN_SECONDS=30`、`STARTUP_RECOVERY_SHUTDOWN_TIMEOUT_SECONDS=10.0`。

### 4.2 健康检查与运维告警联动（`app/services/health_service.py`）

- 在 `build_dependency_checks()`（L293 附近）：
  - 若 `self.settings.production_like and not self.settings.production_strict_config_guard`，向 `warnings` 追加 `"production_strict_config_guard_disabled"`。
- 在 `build_ops_alerts_response()`（L652 附近）：
  - 若 `"production_strict_config_guard_disabled"` 位于 `warnings` 中，追加独立 `HealthOpsAlertItem`：
    - `code="production_strict_config_guard_disabled"`、`severity="warning"`、`source="readiness"`、`title="严格生产配置护栏已关闭"`、`count=1`、`suggested_route="/system-status"`、`suggested_action="核对生产拓扑与密钥配置后恢复 PRODUCTION_STRICT_CONFIG_GUARD=true 并重启服务。"`。
- `build_sanitized_startup_config_summary()` 同步补充 `startup_recovery_lock_ttl_seconds`、`startup_recovery_cooldown_seconds`、`startup_recovery_shutdown_timeout_seconds`（无任何敏感信息）。

---

## 5. 兼容性、部署顺序与回滚策略

1. **零 DDL 升级**：本批次全量不改 MySQL / SQLite 表结构，无需执行 `migrate_mysql_schema.py`；现网生产 `.env` 已配置 `JOBS_MYSQL_AUTO_SCHEMA_INIT=false` 与 `PRODUCTION_STRICT_CONFIG_GUARD=true`（见 `docs/deploy/hostdzire-dmit-md2word.md:283`），直接滚动升级镜像即可生效。
2. **旧 Worker 排空窗口**：R1 并发互斥要求所有活跃 Worker 均运行带 `callback_state` 锁校验的新镜像；部署时按正常流程完成全部 Worker 副本切换，避免长期混跑旧无锁写者。
3. **回滚路径**：
   - R1 / R2：零 DDL，直接回退镜像即可；`DocumentJobCallbackMessage` 继承标准 `BaseModel`，旧版本自动忽略 JSON 中的 `lease_token`；锁表新增的 `document_job_startup_recovery:*` 行与既有 `file_retention_cleanup` 行按 `lock_name` 隔离，互不影响。
   - R3：如特殊自定义环境暂无法满足某项严格护栏，可通过 `PRODUCTION_STRICT_CONFIG_GUARD=false` 零代码紧急放行，同时保留日志与 `/health/ops-alerts` 持续审计告警。

---

## 6. 验证边界声明

- 本地使用 **File 真实跨进程/多线程 + `.lock`** 与 **SQLite 双独立连接**验证真实锁互斥、过期接管、终态不可覆盖与并发启动恢复；
- `tests/test_database_job_repository.py` 中的 `fake MySQL` 仅验证 SQL 形状（`SELECT ... FOR UPDATE`、条件 `UPDATE`、`rowcount`、主键冲突重试与回滚调用），**不冒充真实 MySQL 8.4 InnoDB 行锁等待与断连释放证据**；真实 MySQL 并发证据需在隔离 MySQL 或上线前验收环境另行补齐。
