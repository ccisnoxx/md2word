# Design：第二批 B — 主任务 Stage Lease 执行栅栏、Celery 防饿死续投与关键产物幂等复用（P1）

本文为 [prd.md](./prd.md) 的定稿技术设计（已按已确认决策 Q3 = P1 零 DDL、决策 2B-1 = 闭合 R3 候选复用与 CON-102 `point="object"` 合同演进定型，建议在合入 Batch 2A 后实施）。

---

## 1. 模块边界与变更总览

| 能力 | 唯一 Owner | 涉及文件 |
|---|---|---|
| Stage Lease 纯状态机与心跳管理器 | 新增 `app/domains/document_jobs/stage_lease.py` | `models.py`、`result_state.py`、`repository.py`、`infrastructure/persistence/{mysql,sqlite,file}/document_jobs.py` |
| 阶段执行栅栏、失败 Fencing 与降级协作 | `execution.py`、`execution_support.py`、`mineru_execution.py`、`render_execution.py` | 同左 |
| Callback 让出释放原语 | `app/domains/document_jobs/callback_state.py` + `callback_messages` 三后端仓储 | 同左 + `mineru_execution.py` |
| Celery 防饿死续投与恢复联动 | `app/workers/document_tasks.py`、`recovery.py` | 同左 + `app/core/config.py`、`app/core/startup_guard.py`、`.env.example` |
| CON-102 演进候选幂等复用与 Legacy 收口 | `render_execution.py` + `render_result.py` + `files/service.py` | 同左 |

---

## 2. R1 详细设计：内嵌 Stage Lease、Fencing Token、失败栅栏与保账本心跳

### 2.1 数据模型与不变式（`app/domains/document_jobs/models.py`）

新增不可变/值语义模型并挂入 `DocumentJobRecord`（零 DDL，仅存 JSON payload，`DocumentJobResponse` 默认忽略、绝不进入公开 HTTP 响应）：

```python
DocumentJobStageLeaseSubphase = Literal[
    "mineru_upload",
    "mineru_download",
    "ir_converting",
    "rendering",
]

class DocumentJobStageLease(BaseModel):
    """主任务单阶段执行租约与 fencing token（仅内部持久化，不对外暴露）。"""

    generation: int = Field(ge=0)
    stage: DocumentJobStage
    subphase: DocumentJobStageLeaseSubphase
    lease_owner: str
    lease_token: str
    fencing_token: int = Field(ge=1)
    acquired_at: datetime
    heartbeat_at: datetime
    expires_at: datetime
```

`DocumentJobRecord` 新增内部字段与 `_validate_state` 不变式：
- `stage_lease: DocumentJobStageLease | None = None`
- `stage_lease_sequence: int = Field(default=0, ge=0)`（全局单调序号，保证清租约后下一次抢占 `fencing_token` 严格递增；历史 JSON 缺省为 `0`）
- **状态不变式校验**：若 `self.stage_lease is not None`，强制要求：
  1. `self.status == "running"`；
  2. `self.stage_lease.generation == self.retry_count`；
  3. `self.stage_lease.fencing_token <= self.stage_lease_sequence`。

### 2.2 纯状态机规则（`app/domains/document_jobs/stage_lease.py`）

所有时间比较统一经 `_to_utc()` 归一化（防 naive/aware `TypeError`）。在三套后端既有单任务序列化锁内调用：

```python
@dataclass(frozen=True, slots=True)
class StageLeaseClaimResult:
    acquired: bool
    job: DocumentJobRecord
    lease: DocumentJobStageLease | None = None
    active_holder_expires_at: datetime | None = None
```

1. **`claim_stage_lease(job, *, expected_generation, allowed_stages, subphase, lease_owner, lease_token, ttl_seconds, now) -> StageLeaseClaimResult`**：
   - 若 `job.status != "running"` 或 `job.stage not in allowed_stages` 或 `job.retry_count != expected_generation` 或 `job.is_deleting_or_deleted` 或 `job.archived_at is not None` 或 `(job.timeout_at is not None and _to_utc(job.timeout_at) <= _to_utc(now))` → 返回 `StageLeaseClaimResult(acquired=False, job=job)`。
   - 若 `job.stage_lease is not None` 且 `_to_utc(job.stage_lease.expires_at) > _to_utc(now)` → 返回 `StageLeaseClaimResult(acquired=False, job=job, active_holder_expires_at=job.stage_lease.expires_at)`（活跃未过期租约一律拒绝重复抢占）。
   - 否则计算 `next_fencing = max(job.stage_lease_sequence, job.stage_lease.fencing_token if job.stage_lease else 0) + 1`，构造新 `stage_lease`（`stage=job.stage`）与 `stage_lease_sequence = next_fencing`，返回 `acquired=True`。
2. **`renew_stage_lease(job, *, expected_generation, allowed_stages, subphase, lease_owner, lease_token, ttl_seconds, now) -> DocumentJobRecord | None`**：
   - 仅当 `job.status == "running"`、`job.stage in allowed_stages`（支持 `rendering` 租约跨 `rendering -> quality_checking -> uploading`）、`job.retry_count == expected_generation`、`(job.timeout_at is None or _to_utc(job.timeout_at) > _to_utc(now))` 且 `job.stage_lease` 存在并满足 `(generation, subphase, lease_owner, lease_token)` 全匹配时，更新 `stage_lease.stage = job.stage`、`heartbeat_at = now`、`expires_at = now + ttl`；否则返回 `None`。
3. **`release_stage_lease(job, *, lease_owner, lease_token) -> DocumentJobRecord | None`**：
   - 仅当 `job.stage_lease` 存在且 `(lease_owner, lease_token)` 匹配时返回 `stage_lease=None`；否则返回 `None`（不误清他人新租约）。

### 2.3 Fencing 校验、控制面清空与保私有账本原地写回（`result_state.py` & 三后端）

1. **`matches_current(...)`** 与 **`prepare_result(...)`** 新增可选参数 `expected_stage_lease_token: str | None = None`：
   - 传入非 `None` 时，要求 `job.stage_lease is not None and job.stage_lease.lease_token == expected_stage_lease_token`；
   - `prepare_result(...)` 写入 `prepared_result` 时自动设置 `stage_lease=None`。
2. **`patched_job(...)` 自动清租约与跨阶段保锁（修复判空陷阱）**：
   - 新增参数 `keep_stage_lease: bool = False`；
   - 计算 `next_status = patch.get("status", job.status)` 与 `next_stage = patch.get("stage", job.stage)`（**禁止**直接比较 `patch.get("stage") != job.stage`，否则所有不改 `stage` 的 patch 如降级换 IR、`mineru_batch_id` 写回都会误清租约！）；
   - 当 `next_status in {"succeeded", "failed", "canceled"}` → 强制置 `stage_lease = None`；
   - 否则若 `next_stage != job.stage`：
     - 若 `keep_stage_lease=True` 且 `job.stage_lease is not None` → 保留租约并同步更新 `stage_lease = job.stage_lease.model_copy(update={"stage": next_stage})`；
     - 否则自动清空 `stage_lease = None`；
   - 若显式传入 `stage_lease=None`（如 `mineru_upload` 写回 `mineru_batch_id` 或 `ir_converting` 翻译分支写回 `source_document_ir_file_id`），按显式值清空；
   - `retry_job()` 与 `new_generation.py::accept_new_generation()` 换代时均显式置 `stage_lease = None`。
3. **失败收口 Fencing（防止僵尸 Worker 误杀新持有者）**：
   - `DocumentJobLifecycle.mark_failed(...)` 与 `fail_stage_attempt(...)` 新增 keyword-only 可选参数 `expected_stage_lease_token: str | None = None` 并透传至 `update_document_job_if_current`；
   - 控制面（`mark_timed_out`、`cancel_job`）不传 `expected_stage_lease_token`，保留高优先级抢占能力；
   - 所有持锁阶段在 `with StageLeaseGuard(...) as guard:` **内部**捕获执行异常并携带 `expected_stage_lease_token=guard.lease_token` 调用 `mark_failed` / `fail_stage_attempt`（CAS 成功则标记 `guard.mark_released()`；若因失锁/已被接管返回权威快照则静默返回，绝不伤及新 Worker）。
4. **三后端轻量原地写回（保护 `_generation_requests_v1` 私有账本与 `list_query_v2`）**：
   - MySQL / SQLite / File 新增 `claim_document_job_stage_lease`、`renew_document_job_stage_lease`、`release_document_job_stage_lease`。
   - **关键不变量**：三套后端在锁内必须经 `_locked_payload(job_id)` 读取原始 `raw_payload` dict，**仅原地更新 `raw_payload["stage_lease"]` 与 `raw_payload["stage_lease_sequence"]` 两个键**后序列化写回 `payload`（MySQL/SQLite 仅执行 `UPDATE document_jobs SET payload = %s/? WHERE job_id = %s/?`，不改 `updated_at`、索引列、`list_query_json` 与 3 个 key 列；绝不调用 `dump_payload(updated)` 覆盖原始字典，确保 `_generation_requests_v1`、File 侧 `_review_records_v1`/`_publications_v1` 与未知历史字段 100% 完整保留）。

### 2.4 受控心跳上下文（`StageLeaseGuard`）

- 进入时调用 `claim_document_job_stage_lease`；若 `not result.acquired`，`guard.acquired = False`，不启动线程。
- 若获锁且 `renew_interval_seconds > 0`：启动具名 daemon 线程 `md2word-stage-lease-<job_id[:8]>`，周期调用 `renew_document_job_stage_lease(..., allowed_stages=...)`：
  - 返回 `None`（被取消/超时/抢占）→ 置位 `guard.lease_lost` 并立即退出；
  - 遇到**不可恢复关闭异常**（如连接池已关闭 `RuntimeError`、测试临时目录已删除 `FileNotFoundError`）→ 记脱敏 warning 并立即终止循环，避免测试退出或进程关闭时无意义重试；
  - 其余瞬时 DB 抖动记脱敏 warning 等待下周期重试（不超过 TTL 自动失效）。
- 退出 `finally`：`stop_event.set()` → `thread.join(timeout=2.0)` → 若未 `guard.mark_released()`，调用 `release_document_job_stage_lease(...)`（异常记脱敏 warning，不掩盖业务异常）。

### 2.5 四处阶段接入点详细契约

| 阶段 / 子阶段 | 入口函数 | 持锁范围、让出语义与释放点 |
|---|---|---|
| `parsing / mineru_upload` | `mineru_execution.py::run_parse`（仅 `not job.mineru_batch_id`） | 抢锁失败**立即 `return result.job`**（绝不跌落 `L153` 以 `batch_id=None` 调 `query_batch_extract_results`）；获锁后上传 PDF → `update_document_job_if_current(..., expected_stage_lease_token=token, mineru_batch_id=..., stage_lease=None)` 立刻释放；锁内捕错带 token 失败收口。等待远端解析零持锁。 |
| `parsing / mineru_download` | `mineru_execution.py::_download_and_register_mineru_result`（轮询与回调共用） | `run_parse`（`L153`）见活跃未过期 `mineru_download` 租约直接让出省去冗余查询；下载函数返回明确结果 `(job, yielded_for_active_lease)`；下载流 `should_cancel` 并入 `guard.lease_lost.is_set()` 失锁早停；推进 `parsed` 校验 token 并清租约；锁内捕错带 token 失败收口。 |
| `ir_converting / ir_converting` | `execution.py::_convert_and_save_document_ir` | 覆盖 ZIP 导出、`convert_zip()`、图片与 IR 登记（图片循环查 `guard.lease_lost`）；direct 分支推进 `rendering` 并清租约；翻译分支写 `source_document_ir_file_id` 时显式 `stage_lease=None` 并**退出 `StageLeaseGuard` 后再调用 `self.translation_batches.start_generation(...)`**（防同步重入死锁/心跳空转）；锁内捕错带 token 失败收口。 |
| `rendering / rendering` | `render_execution.py::render_and_save_word` | 1) 先 `job = current`；若 `job.prepared_result is not None` 直接走 `finish_prepared_result`；<br>2) 在 `L347` 前统一进入 `with StageLeaseGuard(allowed_stages={"rendering", "quality_checking", "uploading"}, subphase="rendering")`；<br>3) 锁内顺序：legacy 检查（`L353` 传 token + `keep_stage_lease=True`）→ IR/模板资源解析 → **R3 候选幂等复用检查（先于 `recovery_from` 回退）** → 若无复用才执行 `L373` `recovery_from` 回退（传 token + `keep_stage_lease=True`）→ 渲染/降级循环（`L759`/`L845` 降级写回均传 `expected_stage_lease_token`，循环查 `guard.lease_lost`）→ `quality_checking`（token + `keep_stage_lease=True`）→ `uploading`（token + `keep_stage_lease=True`）→ 报告/provenance/候选 → `prepare_document_job_result(..., expected_stage_lease_token=token)`（原子清租约，`guard.mark_released()`）；<br>4) 锁内 `except` 带 `expected_stage_lease_token=guard.lease_token` 调 `mark_failed`；<br>5) 退出 `StageLeaseGuard` 后执行 `finish_prepared_result()`。 |

---

## 3. R2 详细设计：Callback 无损让出、Celery 防饿死续投与恢复联动

### 3.1 MinerU Callback 让出防毒化（`callback_state.py` & `mineru_execution.py` & `execution.py`）

1. **新增回调租约释放原语**：
   - 在 `app/domains/document_jobs/callback_state.py` 新增 `release_callback_message_lease_record(message, *, expected_lease_owner, expected_lease_token, expected_attempt, now)`：仅当 `message.status == "running"` 且三项凭据匹配时，将消息安全回退为 `status="pending"`、`lease_owner=None`、`lease_token=None`、`leased_at=None`、`lease_expires_at=None`、`updated_at=now`（保留 `attempts` 历史计数，绝不触碰终态）。
   - 在 MySQL / SQLite / File 回调消息仓储及 `DocumentJobCallbackMessageStoreProtocol` 新增 `release_callback_message_lease(...)` 实现同锁内 CAS 释放。
2. **消费路径处理**：
   - 在 `_consume_claimed_callback_message` 中：若目标任务已有未过期活跃 `stage_lease`（含 `mineru_upload` 尚未写回 `batch_id` 或 `mineru_download` 正在下载），优先避免 `_sync_callback_ids` 竞争或在 `_download_and_register_mineru_result` 返回 `yielded_for_active_lease=True` 时，调用 `release_callback_message_lease(...)` 将回调释放回 `pending` 并返回最新 `job` 快照，**绝不**调用 `_finish_running_callback_ignored`！
   - 仅当 `yielded_for_active_lease=False` 且任务确实已离开 `parsing` / 进入终态 / 已无须消费时，才按原逻辑调用 `_finish_running_callback_ignored`。
3. **`execute_job` 止跌返回**：
   - `execution.py:163-186` 中，若 `process_replayable_callback_messages` 返回的 `job` 处于 `status == "running"`、`stage == "parsing"` 且携带未过期活跃 `stage_lease`（说明本轮回调消费因活跃租约让出），立即 `return job`，不再跌落执行 `self.mineru.run_parse(latest)` 触发额外外部轮询。

### 3.2 Celery 延时续投 + 超时主动收口（`app/workers/document_tasks.py`）

新增纯辅助 `stage_lease_retry_countdown(settings, job, *, now=None, current_retries=0) -> int | None`：
- 当 `job.status == "running"` 且 `job.stage_lease is not None`：
  - 若 `job.timeout_at is not None` 且 `_to_utc(job.timeout_at) <= _to_utc(now)` → 返回 `None`（由 `run_document_job` 主动调用 `mark_job_timed_out` 收口）；
  - 若 `job.timeout_at is None` 且 `current_retries >= max_retries_without_timeout`（有界保护上限，如 `max(20, ceil(settings.p0_document_job_timeout_seconds / max(1, settings.document_job_stage_lease_retry_max_delay_seconds)) + 5)`）→ 返回 `None` 防无限重试；
  - 若 `_to_utc(job.stage_lease.expires_at) <= _to_utc(now)`（租约在让出返回瞬间刚好过期）→ 返回 **`1`** 秒短延时立即接管（彻底堵住刚过期饿死窗口）；
  - 否则计算 `remaining = max(1, math.ceil((_to_utc(job.stage_lease.expires_at) - _to_utc(now)).total_seconds()))`，`delay = min(remaining + 2, settings.document_job_stage_lease_retry_max_delay_seconds)`，若 `job.timeout_at is not None` 则截断不超过 `max(1, int((_to_utc(job.timeout_at) - _to_utc(now)).total_seconds()))`，返回 `delay`。
- `run_document_job` 执行顺序：
  1. `job = runtime.document_job_execution_service.execute_job(job_id, trace_id=trace_id)`
  2. 若 `job is None` → 返回 `None`；
  3. 若 `job.status == "running"` 且 `job.timeout_at is not None` 且 `_to_utc(job.timeout_at) <= utc_now()` → 调用 `timed_out = runtime.document_job_execution_service.mark_job_timed_out(job.id, trace_id=trace_id) or job` 并返回 `timed_out.model_dump(mode="json")`；
  4. 若 `is_mineru_polling_job(runtime.settings, job)` → `raise _task.retry(countdown=runtime.settings.mineru_poll_interval_seconds)`；
  5. 若 `(lease_delay := stage_lease_retry_countdown(runtime.settings, job, current_retries=_task.request.retries)) is not None` → `raise _task.retry(countdown=lease_delay)`；
  6. 返回 `job.model_dump(mode="json")`。

### 3.3 启动恢复陈旧判定联动（`app/domains/document_jobs/recovery.py`）

更新 `_is_stale_active_job(self, job)`（统一 `_to_utc()` 比较）：
- 若 `job.stage_lease is not None`：
  - `_to_utc(job.stage_lease.expires_at) > _to_utc(now)` → 返回 `False`（活跃持锁中，不误判 stale）；
  - `_to_utc(job.stage_lease.expires_at) <= _to_utc(now)` → 返回 `True`（租约过期未续租，立即可恢复接管）。
- 若 `job.stage_lease is None`：沿用原 `age_seconds >= DOCUMENT_JOB_RECOVERY_STALE_SECONDS`（600s）逻辑。

### 3.4 新增配置项（`app/core/config.py` & `startup_guard.py` & `.env.example`）

- `document_job_stage_lease_seconds: int = Field(default=90, ge=15, le=900)`
- `document_job_stage_lease_renew_interval_seconds: int = Field(default=30, ge=0, le=300)`（校验非 `0` 时 `< document_job_stage_lease_seconds`）
- `document_job_stage_lease_retry_max_delay_seconds: int = Field(default=30, ge=5, le=300)`
- 全部纳入 `build_sanitized_startup_config_summary` 与 `.env.example`（零未知环境变量告警）。

---

## 4. R3 详细设计：严守物理隔离的 `generated_word` 候选逻辑幂等复用（决策 2B-1）

1. **完备的确定性逻辑身份键（`render_execution.py::build_result_artifact_identity_key`）**：
   - 基于**实际物化渲染输入**规范化 JSON 后 SHA-256（前缀 `artid_v1:`）：
     - `job_id`、`generation=job.retry_count`、`document_ir_file_id=ir_file.id`、`ir_sha256=ir_file.checksum_sha256`、`file_type="generated_word"`；
     - `template_version_id=template_selection.template_version_id`、`template_docx_sha256`（由 `render_resources.template_content` 或模板文件实际字节计算）；
     - `layout_config_sha256`（由 `render_resources.layout_config_content` 或布局配置路径实际字节计算，解决版本化模式下 `request_snapshot.get("template_layout_config_sha256")` 恒为 `None` 的盲区）；
     - `symbol_rules_sha256`（由实际解析的符号/下标规则字节或 `term_rule_set` + `term_rule_department_id` / `subscript_config_path` 计算）；
     - `logo_sha256`（若存在外部 logo 内容）、`image_budget`、`layout_strategy`、`wide_table_landscape_enabled`、`resources_publishable`、`legacy_internal_only`、`renderer_implementation_sha256=renderer_implementation_identity()["implementation_sha256"]`。
   - 随 `register_result_candidate(..., metadata={..., "artifact_identity_key": key})` 写入；物理 `object_key` 仍唯一绑定 `file_id`。
2. **单次读取 S3 ETag 的实物核验辅助（`app/domains/files/service.py::verify_result_candidate_object`）**：
   - 拒绝 `record.deletion_claim is not None` 或已过期记录；
   - `local_file` / `local_object`：流式校验字节数与 `checksum_sha256` 严格匹配，返回与 `_write_object()` 一致的 `f"sha256:{digest}"`；
   - `s3`：在单次 `get_object` 流式读取计算字节数与 SHA-256 时**直接从同一 `get_object` 响应读取 `"ETag"`**（消除额外 `head_object` RPC 与 TOCTOU 窗口）；若响应缺 `"ETag"` 再尝试 `head_object`；任何异常、缺失或测试桩未实现时返回 `None` 安全回退重新渲染，绝不伪造 `etag`。
3. **复用前移与 6 步闭环门禁（`render_execution.py`）**：
   - 在 `StageLeaseGuard` 内完成 IR 与渲染资源解析后、**`recovery_from` 回退 `rendering` 之前**，调用 `self.file_repository.list_document_files_for_job(job.id, file_types=("generated_word",))`（传 `Sequence[str]` 元组而非 `set`），筛选 `status == "pending_upload"`、`is_result_candidate(file)`、`metadata.get("artifact_identity_key") == expected_key`、`deletion_claim is None`、`expires_at > now`，按 `created_at` 倒序逐一核验：
     1. `etag := self.file_service.verify_result_candidate_object(candidate)` 非 `None`；
     2. `candidate.metadata.get("template_version_id") == template_selection.template_version_id`；
     3. `ensure_renderer_integrity(candidate.metadata)` 通过；
     4. `verify_report(job, candidate_with_etag, ...)` 返回**非 `None`**（确保 `has_evidence` 为真且 `validate_persisted_renderer_content` 真实执行）；
     5. `read_private_provenance(...)` 通过（校验物理 provenance 文件哈希、任务归属、`result_sha256`、`document_ir_file_id`、`document_ir_sha256`）；
     6. `validate_candidate_binding(job, candidate_with_etag)` 通过。
   - 全部通过：推进/保持 `stage="uploading"`（保留 `progress=max(job.progress, 85)`、`template_version_id=template_selection.template_version_id`、`expected_stage_lease_token=guard.lease_token`、`keep_stage_lease=True`），随后调用 `prepare_document_job_result(..., candidate=candidate_with_etag, expected_stage_lease_token=guard.lease_token)`（原子清租约、`guard.mark_released()`），退出租约后走 `finish_prepared_result()`；**无虚假回退事件**。
   - 任一核验失败：记脱敏 `INFO` 日志，回退至 `recovery_from`（若需）并正常重新渲染注册新 `file_id`。
4. **消除 Legacy 全表扫描（`render_result.py:207`）**：
   - 切换为 `list_document_files_for_job(job.id, file_types=("generated_word",))`（对无此方法的极简测试桩保留 fallback）。

---

## 5. 兼容性、CON-102 合同演进与验证边界

- **零 DDL & 平滑回滚**：`stage_lease`、`stage_lease_sequence` 与 `metadata["artifact_identity_key"]` 均为可选 JSON 字段，回滚旧版本代码自动忽略；与 Batch 2A 的 `pending_events` 参数完全正交。
- **既有测试与 Spec 合同同步**：
  - `tests/test_document_job_result_persistence.py:508-555`：`point="object"` 更新为验证 6 步全通过后安全零重渲染复用（`len(files) == 1`, `render.call_count == 0`, `result_file_id == before_files[0].id`），`point="pending"` 保持强制新建；
  - `tests/test_document_job_result_persistence.py:449-506`：拆分为两项验证——① 双线程并发 `execute_job` 被 Stage Lease 互斥阻断重复渲染；② 直接仓储/候选提交竞争仍完整守护 CON-102 字节隔离与落选候选拒绝下载合同；
  - 同步更新 `.trellis/spec/backend/{database-guidelines,document-job-mode-contract,runtime-configuration}.md`。
- **验证边界**：本地使用 File 跨进程 `.lock` + SQLite 双独立连接模拟并发/崩溃接管、mock Celery task 验证延时续投/刚过期接管/超时主动收口与扩展后的 fake MySQL 验证纯 `payload` 更新、私有账本保留与回滚；真实 MySQL 8.4 InnoDB 行锁并发与真实 Redis + Celery 多 Worker `SIGKILL` 压测作为隔离/上线前门禁。
