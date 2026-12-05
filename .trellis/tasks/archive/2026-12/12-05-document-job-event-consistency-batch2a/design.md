# Design：第二批 A — DocumentJob 事件同事务直写与非事务事件异常隔离（E1）

本文为 [prd.md](./prd.md) 的定稿技术设计（遵循已确认决策 Q2 = E1 零 DDL；决策 2A-1 = MySQL/SQLite 事务内 `SAVEPOINT sp_job_events` 隔离事件插入）。

---

## 1. 架构边界与所有权

| 组件 | 唯一 Owner | 职责 |
|---|---|---|
| 零重依赖失败计数跟踪器 | 新增 `app/domains/document_jobs/event_telemetry.py` | 纯标准库实现 `JobEventFailureSnapshot`、`JobEventFailureTracker` 与脱敏日志辅助，供持久化层（MySQL/SQLite/File）与领域层双向无环引用 |
| 纯事件构造与安全白名单过滤 | `app/domains/document_jobs/execution_support.py::build_document_job_event()` | 统一构造 `DocumentJobEventRecord` 并执行 renderer/IR/`mineru_validation` 安全摘要白名单投影，供同事务与外围写入共享 |
| 同事务 `SAVEPOINT` 原子写回 | `app/infrastructure/persistence/{mysql,sqlite,file}/document_jobs.py` | MySQL/SQLite 在 `update_document_job_if_current` / `update_document_job` 单连接事务内经 `SAVEPOINT sp_job_events` 直写 `job_events`；File 在 `job.lock` 内主文件落盘后异常隔离追加 `events.jsonl` |
| 健康告警与前端展示 | `app/services/health_service.py`、`app/composition/health.py`、`frontend/src/utils/displayText.ts` | 暴露单快照一致的失败计数/脱敏错误码与 `document_job_event_write_failures_present` 告警及中文映射 |

---

## 2. 详细设计

### 2.1 零重依赖失败跟踪器（`app/domains/document_jobs/event_telemetry.py`）

为避免 `infrastructure/persistence -> execution_support`（含 `billiard`/renderer/DocumentIR 等重依赖）造成分层倒置，将失败跟踪器独立到零重依赖纯标准库模块：

```python
@dataclass(frozen=True, slots=True)
class JobEventFailureSnapshot:
    failure_count: int = 0
    last_failed_at: datetime | None = None
    last_error_code: str | None = None

class JobEventFailureTracker:
    def record_failure(self, error_code: str) -> JobEventFailureSnapshot: ...
    def snapshot(self) -> JobEventFailureSnapshot: ...
```

- 线程安全（内部 `threading.Lock`），仅记录脱敏异常类名 `type(exc).__name__`（绝不保存 `str(exc)`、连接串、SQL 参数或 payload）。
- **构造时序与 `PersistenceAdapters` 兼容**：
  - `app/main.py:54-55` 先构造 `frozen=True` 的 `adapters = build_persistence_adapters(resolved_settings, initialize=initialize)`（既有测试按 `app.main.build_persistence_adapters` 打桩，**不得破坏其参数签名**）。
  - 三套 `DocumentJobRepository`（MySQL / SQLite / File）提供轻量实例方法 `bind_event_failure_tracker(tracker: JobEventFailureTracker) -> None`（默认 `_event_failure_tracker: JobEventFailureTracker | None = None`，不改变 `PersistenceAdapters` 冻结字段）。
  - `build_document_pipeline()` 创建单一 `job_event_failure_tracker = JobEventFailureTracker()`，调用 `adapters.document_job_repository.bind_event_failure_tracker(tracker)`（若存在该方法），并向下注入 `DocumentJobLifecycle`、`DocumentJobExecutionService`（含默认兜底 `DocumentJobPreviewService`）、`DocumentJobRecoveryService`、`build_document_job_use_cases`（`DocumentJobEventWriter`），同时经 `DocumentPipeline.job_event_failure_tracker` 传给 `build_observability_services` -> `HealthService`。
  - 未注入时各服务默认自建局部 tracker，不破坏既有单测直接实例化。

### 2.2 纯事件构造器（`app/domains/document_jobs/execution_support.py`）

- 将现有 `DocumentJobLifecycle.record_event()`（`execution_support.py:75-121`）中的 renderer / DocumentIR / `mineru_validation` 白名单安全过滤与模型构造抽取为模块级纯函数 `build_document_job_event(job, *, event_type, stage, message, payload=None, trace_id=None, level="info", duration_ms=None) -> DocumentJobEventRecord`（`DocumentJobLifecycle.build_event()` 为薄委托）。
- 严格保持 `id=f"event_{uuid4().hex[:12]}"`、`payload={"retry_count": job.retry_count, "generation": job.retry_count, **filtered_payload}` 及白名单字段集合零漂移。

### 2.3 同事务 `SAVEPOINT` 写入契约（R1，决策 2A-1）

**类型定义**（`app/domains/document_jobs/repository.py`）：
```python
PendingJobEvents = (
    Sequence[DocumentJobEventRecord]
    | Callable[[DocumentJobRecord], Sequence[DocumentJobEventRecord]]
)
```

`DocumentJobRepositoryProtocol.update_document_job_if_current` 与 `update_document_job` 均新增 keyword-only 可选参数 `pending_events: PendingJobEvents = ()`（`tests/` 中所有 `patch.object(..., "update_document_job_if_current")` 均用 `*args, **kwargs`，100% 兼容）。

**三套后端实现细节**：

| 后端 | 事务内写入行为 | 失败语义（决策 2A-1） |
|---|---|---|
| **MySQL** (`mysql/document_jobs.py`) | 在 `with self._locked_job(job_id) as (connection, existing):` 内，`_write_job(connection, updated)` 成功后解析 `events = pending_events(updated) if callable(pending_events) else pending_events`；若非空，使用**同一 `connection`** 执行：<br>1. `SAVEPOINT sp_job_events`<br>2. 逐条 `INSERT INTO job_events (job_id, payload, created_at) VALUES (%s, %s, %s)`<br>3. `RELEASE SAVEPOINT sp_job_events` | ① 正常路径与进程崩溃/OOM/`SIGKILL`：主状态与事件在**同一短事务内原子共提交**，零崩溃窗口丢事件；<br>② CAS 失配返回 `None`：绝不调用 `pending_events` 回调、零 SQL；<br>③ 仅事件插入失败（事务/连接仍健康）：`ROLLBACK TO SAVEPOINT sp_job_events` + 尽力 `RELEASE SAVEPOINT sp_job_events`，保留主状态正常 `commit()`，向 `system` 输出脱敏错误日志并调用 `_event_failure_tracker.record_failure(type(exc).__name__)`；<br>④ 整事务/连接异常（断连、死锁 `1213` 致 `ROLLBACK TO SAVEPOINT` 亦失败）：不吞连接异常，交由 `backend.connect()` 整笔 `rollback()` 并标记连接池 `broken=True`。 |
| **SQLite** (`sqlite/document_jobs.py`) | 在同一 `BEGIN IMMEDIATE` 连接内，`_write_job(connection, updated)` 后以相同 `SAVEPOINT sp_job_events` -> `INSERT INTO job_events (?, ?, ?)` -> `RELEASE SAVEPOINT sp_job_events` 流程执行。 | 同 MySQL：正常与崩溃原子共提交；单表事件插入异常回滚保存点保留主状态提交并记日志/计数；连接级故障整笔回滚。 |
| **File** (`file/document_jobs.py`) | 在 `job.lock` 内 `_write_job(updated)` 原子替换 `job.json` 成功后，释放锁前解析 `events` 并逐条调用 `append_json_line(events_jsonl, ...)`（注：直接追加 `events.jsonl`，不经 `FileDocumentJobEventRepository.append_document_job_event`）。 | 单条追加异常捕获、输出脱敏 `system` 日志并更新 `_event_failure_tracker`，**不回滚已落盘 `job.json`**，不抛错反杀调用方。 |

> **关键不变量**：
> - `pending_events` 回调**仅做纯内存事件构造**，严禁在锁内执行外部 I/O、文件读写或数据库查询；
> - `SAVEPOINT sp_job_events` 保证 `finish_prepared_result`（`render_result.py:104`）、`mark_succeeded`、`mark_failed`、`settle_cancellation_if_ready` 在 `job_events` 故障时**绝不回滚已提交主状态、绝不反杀成品为 `oss_failed`、绝不阻塞 `mark_failed()` 落库、绝不使回调变 HTTP 500**；同时建议将 `render_result.py:104-109` 的 `completed = update_document_job_if_current(...)` 移出宽泛映射为 `oss_failed` 的 `try:` 块（或仅包裹准备/物化/校验步骤），进一步避免连接抖动误把已完成产物标 `oss_failed`。

### 2.4 执行路径全量改造清单（R1 + R2）

1. **接入 `pending_events` 同事务直写的全部关键状态跃迁**：
   - `execution_support.py`：`mark_succeeded`（`stage_succeeded`）、`mark_failed`（`stage_failed`）、`settle_cancellation_if_ready`（仅当真正转入 `state="settled"` 时同事务写 `job_cancellation_settled`）。
   - `execution.py`：`_mark_queued_from_worker`、`_mark_parsing_started`、`_mark_ir_converting_started`、`_convert_and_save_document_ir`（direct 推进 `rendering` 含 `file_registered` × N + `stage_succeeded`，以及翻译分支登记 `source_document_ir_file_id` 含 source IR / image events）；移除 3 处 `except -> fail_stage_attempt`。
   - `mineru_execution.py`：`run_parse` 写 `mineru_batch_id` + `stage_succeeded`；`_download_and_register_mineru_result`（`L787-824`）推进 `parsed` + `file_registered` + `stage_succeeded` 并移除 `L799-823` 的 `except -> fail_stage_attempt`。注：`mineru_execution.py:168-188` 轮询等待仅刷新 `progress=20`（无阶段跃迁），其伴随诊断 `record_event` 已按 R2 统一异常隔离。
   - `translation_execution/`：
     - `installation.py:40-62`：`ir_converting -> translating` + `stage_started`，移除 `L52-62` 反杀块；
     - `provider_call.py:584-614`（`_mark_translating_started`）：`ir_converting -> translating` + `stage_succeeded(ir_converting)` + `stage_started(translating)`，移除 `L595-613` 反杀块；
     - `generation.py:190-221`：`translating -> translation_validating` + `stage_succeeded(translating)` + `stage_started(translation_validating)`，移除 `L201-220` 反杀块；
     - `artifacts.py:296-322` + `generation.py:242-256`：`register_translated_document_ir` 推进 `translation_validating -> rendering` 时同事务写入 `file_registered` 与 `stage_succeeded(translation_validating)`（可传入可选 `started_at` 计算 `duration_ms`），并移除 `generation.py:244-256` 重复后置事件与 `except -> fail_stage_attempt`。
   - `render_execution.py`：
     - 恢复回退 `rendering`（`L373-392`，`stage_started`）；
     - `rendering -> quality_checking`（`L521-548`）与 `quality_checking -> uploading`（`L574-596`）；
     - 对象/页级降级切换权威 `document_ir_file_id`（`L759-783`、`_degrade_render_failure_page` `L845-860` 的 `file_registered`）。
   - `render_result.py:104-127`：`finish_prepared_result` 推进 `uploading -> completed` 同事务写 `file_registered` + `stage_succeeded`。
   - `use_cases/dispatcher.py:43-96`：`mark_created_job_queued`（`pending -> queued` + `stage_started`）与 `mark_enqueue_failed`（`-> failed` + `stage_failed`）。

2. **外围/非事务事件统一异常隔离（返回 `bool`）**：
   - `DocumentJobLifecycle.record_event(...) -> bool`：包裹 `self.event_repository.append_document_job_event(job.id, event)` 于 `try ... except Exception as exc:`，成功返回 `True`；失败时向 `logging.getLogger("system")` 输出脱敏 `error`（`[trace_id=%s job_id=%s stage=%s event_type=%s error_type=%s] 文档任务事件追加失败，已提交状态保持有效。`），调用 `self.event_failure_tracker.record_failure(type(exc).__name__)` 并返回 `False`。
   - `DocumentJobRecoveryService._record_event(...) -> bool`、`DocumentJobEventWriter.record_event(...) -> bool`、`DocumentJobPreviewService._event(...) -> bool` 统一接入同一 `JobEventFailureTracker` 与脱敏日志格式。
   - `DocumentJobRecoveryService.execute_replay()`（`recovery.py:385-426`）改为仅在 `self._record_event(...)` 返回 `True` 时 `recovery_events_written += 1`，防止写入失败时在 `ops/router.py:163` 误报 `metadata_mutated=True`。

### 2.5 健康检查、运维告警与前端映射（R3）

- `app/services/health_service.py`：
  - 将 `"document_job_event_write_failures"` 加入 `READINESS_NON_BLOCKING_CHECKS`。
  - `__init__` 新增可选参数 `job_event_failure_tracker: JobEventFailureTracker | None = None`（由 `app/composition/health.py` 注入同一实例）。
  - `build_dependency_checks()` 读取一次 `failure_snapshot = tracker.snapshot()` 并写入：
    - `"document_job_event_write_failures": failure_snapshot.failure_count`
    - `"document_job_event_write_last_error_code": failure_snapshot.last_error_code`
    - `"document_job_event_write_last_failed_at": failure_snapshot.last_failed_at.isoformat() if failure_snapshot.last_failed_at else None`
    - 若 `failure_snapshot.failure_count > 0`，向 `readiness_warnings` 追加 `"document_job_event_write_failures_present"`。
  - `build_ops_alerts_response()` 直接消费同一 `dependency_checks` 快照，当 `count > 0` 时输出独立告警项：`code="document_job_event_write_failures_present"`、`severity="warning"`、`source="readiness"`、`count`、`description` 仅含脱敏次数、最近异常类名，并说明该计数覆盖当前 API 进程（Worker 侧见结构化日志）。
- `frontend/src/utils/displayText.ts`（`readinessCodeText`）：
  - 新增 `document_job_event_write_failures_present: "文档任务事件写入存在降级失败（已隔离保护主状态，请排查数据库/日志）"`。

---

## 3. 兼容性、回滚与验证边界

- **零 DDL & OpenAPI 零变化**：无表结构变更，`docs/api/openapi.json` 无需变更；`pending_events` 默认空元组 `()`，完全向后兼容所有既有调用方；回滚直接回退镜像即可。
- **既有测试与 Spec 契约同步**：
  - `tests/test_document_job_execution_stages.py:668-718`：更新为验证阶段推进不被事件故障反杀、事件失败计数与脱敏日志生效；
  - `tests/test_document_job_execution_stages.py:719-760`：**保留跨代防误认领不变量**，将故障交错注入边界从 `append_document_job_event` 迁移到 `update_document_job_if_current` 返回后/锁外非事件故障点；
  - `tests/test_document_job_delivery_state_api.py:517-528`：更新为验证复核状态落库后 `DocumentJobEventWriter.record_event` 隔离异常不抛错、递增 `JobEventFailureTracker`；
  - `.trellis/spec/backend/error-handling.md:292`、`database-guidelines.md`、`logging-guidelines.md` 同步更新为新合同。
- **验证边界**：
  - **本地 SQLite**：验证真实同事务提交、`SAVEPOINT sp_job_events` 隔离回滚（主状态保留、事件缺失、tracker 递增）及整连接失败真回滚；
  - **本地 fake MySQL**：因 `_FakeMysqlDatabase` 不回滚内存字典，用于验证单连接 SQL 序列（`UPDATE` + `SAVEPOINT` + `INSERT` + `RELEASE`/`ROLLBACK TO SAVEPOINT`）、整连接异常触发 `rollback()`、零 `commit()` 及连接池 `pool_size > 0` 下 `broken=True` 销毁连接；
  - **真实 MySQL 8.4 InnoDB**：真实 InnoDB `SAVEPOINT` 与断连/死锁 `1213` 事务行为留作隔离/上线前门禁说明。
