# Implement：第二批 B — 实施与验证计划

对应定稿 [prd.md](./prd.md) 与 [design.md](./design.md)（已确认决策 Q3 = P1 零 DDL、决策 2B-1 = 闭合 R3 候选复用与 CON-102 `point="object"` 合同演进）。当前任务处于 `planning` 阶段；**须先完成并合入 Batch 2A（`12-05-document-job-event-consistency-batch2a`）**，待用户授权后再执行 `task.py start`。

---

## 1. 有序实施清单（Step 1 ~ Step 5）

### Step 1：Stage Lease 模型、纯状态机、Fencing 规则与保账本三后端持久化
1. `app/domains/document_jobs/models.py`：
   - 新增 `DocumentJobStageLeaseSubphase`、`DocumentJobStageLease`；
   - 在 `DocumentJobRecord` 新增内部字段 `stage_lease: DocumentJobStageLease | None = None`、`stage_lease_sequence: int = Field(default=0, ge=0)` 及 `_validate_state` 不变式校验（`status == "running"`、`generation == retry_count`、`fencing_token <= stage_lease_sequence`）。
2. 新增 `app/domains/document_jobs/stage_lease.py`：
   - 实现 `StageLeaseClaimResult`、`claim_stage_lease()`（含 `timeout_at is not None` 安全判空与 `_to_utc()` 归一化）、`renew_stage_lease()`（按 `job.stage in allowed_stages` 校验）、`release_stage_lease()` 与 `StageLeaseGuard`（支持 `renew_interval_seconds=0`、遇连接池关闭/目录删除等不可恢复异常立即终止循环）。
3. `app/domains/document_jobs/result_state.py`、`new_generation.py`：
   - `matches_current` 与 `prepare_result` 新增可选 `expected_stage_lease_token` 校验；
   - `patched_job` 使用 `next_stage = patch.get("stage", job.stage)` 判定跨阶段（防省略 `stage` 时误清租约），`keep_stage_lease=True` 时同步更新 `stage_lease.stage = next_stage`，进入终态或换代（`retry_job`/`accept_new_generation`）强制清空 `stage_lease = None`。
4. `app/domains/document_jobs/repository.py` 与三套 `app/infrastructure/persistence/{mysql,sqlite,file}/document_jobs.py`：
   - 新增 `claim_document_job_stage_lease`、`renew_document_job_stage_lease`、`release_document_job_stage_lease`——三后端均通过 `_locked_payload(job_id)` 读取原始 `raw_payload`，**仅原地更新 `"stage_lease"` 与 `"stage_lease_sequence"` 两键**写回 `payload`（完整保留 `_generation_requests_v1` 等私有账本，不改 `updated_at`、索引列与 `list_query_json`）；
   - `update_document_job_if_current` 与 `prepare_document_job_result` 透传 `expected_stage_lease_token` 与 `keep_stage_lease`（与 Batch 2A 的 `pending_events` 完全正交）。

### Step 2：Callback 释放原语与四处核心执行阶段接入 Stage Lease + 失败 Fencing
1. `app/core/config.py`、`app/core/startup_guard.py`、`.env.example`：新增并强校验 `DOCUMENT_JOB_STAGE_LEASE_SECONDS`（90）、`DOCUMENT_JOB_STAGE_LEASE_RENEW_INTERVAL_SECONDS`（30）、`DOCUMENT_JOB_STAGE_LEASE_RETRY_MAX_DELAY_SECONDS`（30）。
2. `app/domains/document_jobs/callback_state.py`、`repository.py` 及三套 `callback_messages` 持久化实现：
   - 新增按 `(lease_owner, lease_token, expected_attempt)` CAS 校验的 `release_callback_message_lease(...)` 原语（`running -> pending` 清空回调租约，绝不触碰终态）。
3. `app/domains/document_jobs/execution_support.py`：
   - `mark_failed()` 与 `fail_stage_attempt()` 新增可选 `expected_stage_lease_token: str | None = None` 并透传至 `update_document_job_if_current`（控制面 `mark_timed_out` / `cancel` 不传以保持抢占）。
4. `app/domains/document_jobs/mineru_execution.py` 与 `execution.py`：
   - `run_parse` 无 `mineru_batch_id` 分支接入 `subphase="mineru_upload"` 租约（抢锁失败立刻返回，严禁跌落 `L153`；写回 `batch_id` 校验 token 并清租约；锁内异常带 token 失败收口）；有 `batch_id` 轮询前见活跃未过期 `mineru_download` 租约直接让出；
   - `_download_and_register_mineru_result` 接入 `subphase="mineru_download"` 租约、将 `guard.lease_lost.is_set()` 并入下载流 `should_cancel` 并返回明确 `yielded_for_active_lease` 状态；
   - `_consume_claimed_callback_message` 遇活跃 `stage_lease` 让出时调用 `release_callback_message_lease(...)` 回退 `pending`（绝不误标终态 `ignored`）；`execution.py:163-186` 检测到回调因活跃租约让出时立即返回 `latest`，不跌落调用 `run_parse`；
   - `_convert_and_save_document_ir` 接入 `subphase="ir_converting"` 租约（锁内捕错带 token 失败收口）；翻译分支提交 `source_document_ir_file_id`（显式 `stage_lease=None`）并**退出 `StageLeaseGuard` 后再调用 `start_generation(...)`**。
5. `app/domains/document_jobs/render_execution.py`：
   - `render_and_save_word` 先以刷新的 `current` 替换旧 `job`；若 `prepared_result is None`，在 `L347` 之前统一进入 `StageLeaseGuard(allowed_stages={"rendering", "quality_checking", "uploading"}, subphase="rendering")`；
   - legacy 推进（`L353`）、`recovery_from` 回退（`L373`）、对象/页级降级切 IR（`L759`/`L845`）、`quality_checking`（`L521`）、`uploading`（`L574`）全量校验 `expected_stage_lease_token` 并按需传 `keep_stage_lease=True`；`prepare_document_job_result` 校验 token 并原子清租约；
   - `except` 全部在 `StageLeaseGuard` 内部带 `expected_stage_lease_token=guard.lease_token` 结算失败（失配则静默返回最新快照）；退出 `StageLeaseGuard` 后调用 `finish_prepared_result()`。

### Step 3：Celery 防饿死续投（含刚过期接管与超时主动收口）与恢复联动
1. `app/workers/document_tasks.py`：
   - 新增 `stage_lease_retry_countdown(settings, job, *, now=None, current_retries=0)`（覆盖活跃未过期有界延时、`expires_at <= now` 刚过期返回 `1s` 立即接管、`timeout_at is None` 有界重试上限）；
   - `run_document_job` 发现 `running` 且 `timeout_at <= now` 时主动调用 `mark_job_timed_out()` 收口终态再返回；非轮询态命中 `lease_delay` 时调用 `raise _task.retry(countdown=lease_delay)`（不增业务 `retry_count`）。
2. `app/domains/document_jobs/recovery.py`：更新 `_is_stale_active_job()`（统一 `_to_utc()` 联动 `stage_lease`）。

### Step 4：CON-102 演进 `generated_word` 逻辑幂等复用（2B-1）与 Legacy 扫描收口
1. `app/domains/files/service.py`：新增 `verify_result_candidate_object(record) -> str | None`（拒绝已过期/预留删除；流式校验字节与 `checksum_sha256`；S3 优先同次 `get_object` 响应提取 `ETag`，缺时试 `head_object`，异常/桩缺失返回 `None`）。
2. `app/domains/document_jobs/render_execution.py`：
   - 新增基于实际物化渲染输入的 `build_result_artifact_identity_key()`（覆盖 `template_docx`/`layout_config`/`symbol_rules`/`logo` 内容哈希、`image_budget`、`resources_publishable`、`legacy_internal_only` 与 `renderer_implementation_sha256`），写入 `register_result_candidate` 的 `metadata`；
   - 在 `StageLeaseGuard` 内、资源解析后与 `recovery_from` 回退前查询 `list_document_files_for_job(job.id, file_types=("generated_word",))`，执行完整 6 步核验（实物 ETag、`template_version_id`、`ensure_renderer_integrity`、`verify_report(...) is not None`、`read_private_provenance(...)`、`validate_candidate_binding`），全通过则零重渲染复用并推进 `uploading -> prepare_document_job_result`（不写虚假回退事件），任一失败回退正常渲染新 `file_id`。
3. `app/domains/document_jobs/render_result.py:207`：legacy 扫描由 `list_document_files()` 切换为 `list_document_files_for_job(job.id, file_types=("generated_word",))`。

### Step 5：定向测试、既有 CON-102 用例更新、Spec 同步与独立只读审查
1. 新增 `tests/test_document_job_stage_lease.py`：
   - **纯状态机与模型不变式单测**：claim/renew（含跨 `rendering -> quality_checking -> uploading`）/release、单调 `fencing_token`、控制面 `cancel`/`timeout`/`retry`/`accept_new_generation` 清租约、`patched_job` 省略 `stage` 不误清租约、`_validate_state` 拒绝非法 `stage_lease` 组合、心跳线程遇关闭异常立即退出；
   - **File（真实 `.lock`）+ SQLite（双独立连接）并发与 Callback 防毒化测试**：`parsing(upload)` / `parsing(download)` / `ir_converting` / `rendering` 最多 1 个 Worker 执行；轮询持 `mineru_download` 时 Callback 让出回退 `pending`（绝非 `ignored`）且 `execute_job` 不跌落 `run_parse`，轮询崩溃过期后回调重放成功；`ir_converting` 翻译分支同步重入无死锁；
   - **僵尸 Worker 失败防误杀测试**：Worker A 租约过期由 Worker B 接管后，迟到 Worker A 在推进、降级写回、`prepare_document_job_result` 及抛异常调用 `mark_failed`/`fail_stage_attempt` 均被拒且绝不误杀 Worker B；
   - **Celery 崩溃防饿死与恢复联动测试**：活跃租约有界 `countdown` retry（不增 `retry_count`）、`expires_at <= now` 刚过期 `1s` 接管、`timeout_at <= now` 主动收口 `document_job_timeout`、`timeout_at is None` 重试上限保护、`recovery._is_stale_active_job` 活跃/过期判定；
   - **R3 候选复用测试**：崩溃于候选写完与 `prepare_document_job_result` 之间时零重渲染复用且无虚假回退事件；覆盖 6 步核验任一失败（对象缺失/篡改、过期、缺 evidence、provenance 失配、模板/布局配置/下标规则/渲染器版本变化、S3 缺 ETag）均安全回退重渲染新 `file_id`；降级换新 IR 不误命中旧候选；`render_result` 零全表扫；
   - **fake MySQL 与账本保真测试**：扩展 `tests/test_database_job_repository.py:551-567` 的 `_FakeMysqlCursor` 支持纯 `UPDATE document_jobs SET payload = %s WHERE job_id = %s`，验证单行 `FOR UPDATE`、回滚、`_generation_requests_v1` 完整保留与 `list_query_json` / 3 个 key 列零漂移。
2. 适配既有回归与新增投影校验：
   - 更新 `tests/test_document_job_result_persistence.py`：`L508-555` 的 `point="object"` 演进为验证安全复用（`point="pending"` 保持重建）；`L449-506` 拆分为“Stage Lease 阻断并发重复渲染”与“仓储级 CON-102 并发字节隔离”；
   - 在 `tests/test_document_job_list_query_v2_writers.py` 补充 `claim`/`renew`/`release` 后 `list_query_json`、3 key 列零漂移及 `_generation_requests_v1` 完整保留断言。
3. 同步更新 `.trellis/spec/backend/database-guidelines.md`、`document-job-mode-contract.md`、`runtime-configuration.md`，完成中文注释审校与独立只读风险审查。

---

## 2. 定向验证命令

- **V1（Stage Lease、三后端持久化、列表投影与结果持久化合同）**：
  ```bash
  .venv/bin/python -m unittest tests.test_document_job_stage_lease tests.test_database_job_repository tests.test_document_job_list_query_v2_writers tests.test_document_job_result_persistence tests.test_callback_message_lease_concurrency
  ```
- **V2（执行、渲染、模板/产物身份、恢复与故障注入回归）**：
  ```bash
  .venv/bin/python -m unittest tests.test_document_job_execution_stages tests.test_generated_artifact_identity tests.test_worker_template_bootstrap tests.test_startup_recovery_readiness tests.test_fault_injection_regression_matrix tests.test_translation_integrity_execution tests.test_document_job_delivery_state_api tests.test_startup_config_guard
  ```
- **V3（仓库卫生与 OpenAPI 零漂移检查）**：
  ```bash
  .venv/bin/python -m unittest tests.test_openapi_export
  .venv/bin/python scripts/ops/check_repository_hygiene.py --files <本次新增与修改文件>
  ```

---

## 3. 高风险文件、回滚与上线门禁

- **高风险文件**：
  1. `result_state.py`（CON-102 `prepared_result`、`keep_stage_lease`、`patched_job` 跨阶段判空与 `expected_stage_lease_token` 交互）；
  2. `mineru_execution.py` + `callback_state.py`（等待远端解析期零持锁 + Callback 让出绝不可误标终态 `ignored`）；
  3. `render_execution.py` + `execution_support.py`（回退/降级/异常收口全链 Fencing 防僵尸误杀 + R3 6 步核验严禁绕过 CON-102）；
  4. `document_tasks.py`（Celery retry 覆盖刚过期接管、超时主动收口与无超时上限，严禁无限循环或递增业务 `retry_count`）；
  5. `mysql/sqlite/file/document_jobs.py`（心跳原地改 `payload` 必须完整保留 `_generation_requests_v1` 私有账本）。
- **回滚策略**：全量零 DDL，可直接回退镜像；旧代码自动忽略 `stage_lease`、`stage_lease_sequence` 与 `metadata.artifact_identity_key`。
- **上线前门禁（非本地 fake 可替代）**：真实 MySQL 8.4 InnoDB 行锁并发及真实 Redis + Celery 多 Worker `SIGKILL` 故障注入压测需在隔离/上线前环境补充核验。
