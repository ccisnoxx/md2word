# PRD：第二批 B — 主任务 Stage Lease 执行栅栏、Celery 防饿死续投与关键产物幂等复用（P1）

## 1. 目标与业务价值

按已确认决策（Q1 = 拆分为 2A/2B 顺序交付；Q3 = 方案 P1 零 DDL；决策 2B-1 = 保留并闭合 R3 候选复用门禁、显式演进 CON-102 `point="object"` 合同），本任务解决静态源码审查（基线 `1688d7e5`，当前主干 `6d7841ad`）中 **P0-1（主任务仅具 commit fence、缺少 execution fence 导致重复外部调用与重复产物写入）** 的核心问题：

1. **补齐主任务阶段执行栅栏与完整 Fencing（R1）**：在 `parsing`（上传与下载分阶段）、`ir_converting`、`rendering/quality_checking/uploading` 执行外部调用与重型计算前先原子抢占阶段租约（Stage Lease + Fencing Token），并在**阶段推进、降级写回、结果选定及阶段失败收口**全部校验 `expected_stage_lease_token`，从源头阻断重复外部调用与僵尸 Worker 异常误杀。
2. **杜绝崩溃重投饿死与回调误毒化（R2）**：配套短租约心跳续租、MinerU Callback 活跃租约让出释放（绝不误标终态 `ignored`）、Celery 活跃/刚过期租约延时续投及超时主动收口机制，确保 Worker 异常 `SIGKILL` 后任务在租约过期时自动接管，既不重复执行也不永久卡死。
3. **兼容 CON-102 的关键产物逻辑幂等复用（R3，决策 2B-1）**：严守既有 `file_id` 唯一物理路径不变量，为 `generated_word` 候选引入基于实际物化渲染输入的零 DDL `artifact_identity_key`，在崩溃落于“候选写完对象后、写入 `prepared_result` 凭据前”窗口时，先于 `rendering` 回退执行全套实物/报告/完整性/provenance 核验，全通过后复用候选跳过二次渲染，并顺手消除 `render_result.py:207` 全表扫描。

> **前置顺序说明**：本任务设计独立可验，且与 Batch 2A（`12-05-document-job-event-consistency-batch2a`）在 `update_document_job_if_current` 参数上完全正交；仍按已确认顺序在合入 Batch 2A 后实施，避免同一 `document_jobs` 仓储与执行模块合并冲突。

---

## 2. 源码核验基线（Confirmed Facts）

- **Celery 重投配置**：`app/workers/celery_app.py:37-39` 启用 `task_acks_late=True` 与 `task_reject_on_worker_lost=True`，Worker 丢失时消息会立即重投；`app/workers/document_tasks.py:64-75` 已使用 `raise _task.retry(countdown=...)` 做 MinerU 轮询续投。
- **阶段并发与 Fencing 缺口**：
  - `parsing` 上传：`app/domains/document_jobs/mineru_execution.py:99-140` 无 `mineru_batch_id` 时直接上传 PDF，完成后才 CAS 写回；
  - `parsing` 下载与回调交错：`mineru_execution.py:572-595,647-684,708-825` 可被轮询与回调同时进入并发下载 256MB ZIP；且 `L584-595` 在 `_download_and_register_mineru_result` 未推进 `parsed` 时无条件将 callback 标为不可逆终态 `ignored`，`execution.py:163-186` 在回调让出后还会跌落调用 `run_parse`；
  - `ir_converting`：`app/domains/document_jobs/execution.py:309-664` 无阶段租约，并发触发重复沙箱裁图与资产登记；且翻译分支 `L663` 同步调用 `start_generation` 在 `eager` 或 0 单元计划下会重入 `execute_job -> render_and_save_word`；
  - `rendering/quality_checking/uploading`：`app/domains/document_jobs/render_execution.py:338-648,759-860` 存在多处无租约保护点：`L370-379` 恢复回退与 `L348/L370` 旧入参 `job.stage` 误读、`L759/L845` 降级切 IR 无 token 校验、`L565/L643` 与 `execution.py:200` 异常调用 `mark_failed`/`fail_stage_attempt` 无 token 校验可能误杀已接管的新 Worker；
  - 既有例外：`translating` 翻译批次已通过 `DocumentJobTranslationBatchRepository.claim_translation_batch` 实现严格行锁与预算栅栏，不重复改造。
- **既有硬红线与授权演进合同**：
  - `.trellis/spec/backend/database-guidelines.md:162-196` 要求新生成件物理 `object_key` 必须绑定本次分配的唯一 `file_id`，禁止固定路径覆写（本批次严格遵守）；
  - `app/infrastructure/persistence/{mysql,sqlite,file}/document_jobs.py` 在原始 JSON `payload` 中存有私有账本 `_generation_requests_v1`（及 File 侧 `_review_records_v1`/`_publications_v1`），任何轻量写回不得覆盖剥离这些私有键；
  - **CON-102 授权演进（决策 2B-1）**：原 `tests/test_document_job_result_persistence.py:508-555`（`point="object"`）要求写完对象但未写 `prepared_result` 时重启必须重新渲染、`L449-506` 依赖两线程并发进入 `execute_job` 各自渲染产出 2 份候选；本批次显式演进为“经完整实物/报告/完整性/provenance 核验后安全复用 `point="object"` 候选（`point="pending"` 与损坏/缺失/过期候选仍强制重渲染新 `file_id`），并发 `execute_job` 由 Stage Lease 阻断重复渲染，同时保留仓储级 CON-102 并发字节隔离回归”；
  - `app/domains/document_jobs/render_result.py:207` 的历史 legacy 扫描仍调用全表 `list_document_files()`，本批次切至 `list_document_files_for_job(job.id, file_types=("generated_word",))`。

---

## 3. 核心约束与已确认决策

1. **零 DDL、零新增第三方依赖（P1）**：`stage_lease` 与单调 `stage_lease_sequence` 内嵌 `DocumentJobRecord` JSON `payload`；`artifact_identity_key` 存入 `DocumentFileRecord.metadata`；复用现有 `document_jobs` 单行序列化锁，不新增表或外置锁服务，零跨表死锁风险。
2. **严守物理文件身份隔离与 CON-102 完整核验**：不改 `file_id` 唯一物理路径与 `materialize_prepared_result()` 协议；任何候选复用必须先全套通过对象流式校验、真实 ETag 提取、模板版本一致、`ensure_renderer_integrity`、`verify_report(...) is not None`、`read_private_provenance(...)` 与 `validate_candidate_binding`，再经标准 `prepare_document_job_result()` 写入 `prepared_result`。
3. **零公开 API / OpenAPI 破坏**：`stage_lease` 与 `stage_lease_sequence` 为内部持久化字段，`DocumentJobResponse` 自动忽略，不透出公开 HTTP 响应，回滚旧版本代码自动忽略未知 JSON 字段。
4. **物理极限诚实边界**：外部 MinerU 上传 API 无客户端 `Idempotency-Key` 语义；若 Worker 在发出上传 HTTP 请求后、写入 `mineru_batch_id` 前瞬时断电，仍存在极窄跨网络两阶段提交窗口，本任务通过上传前租约 + 返回后立即落库最大限度收窄该窗口，不虚称 100% 物理消除。

---

## 4. 需求范围（R1–R3）

### R1：主任务内嵌 Stage Lease、Fencing Token、完整失败栅栏与保账本心跳
- **缺陷锚点**：`models.py:230-340`、`result_state.py:24-176`、`repository.py:230-257`、`mysql/sqlite/file document_jobs.py`、`execution.py`、`execution_support.py`、`mineru_execution.py`、`render_execution.py`。
- **需求定义**：
  1. 在 `DocumentJobRecord` 增加可选内部字段 `stage_lease: DocumentJobStageLease | None = None`（含 `generation`、`stage`、`subphase`、`lease_owner`、`lease_token`、`fencing_token`、`acquired_at`、`heartbeat_at`、`expires_at`）与单调递增 `stage_lease_sequence: int = Field(default=0, ge=0)`，并在 `_validate_state` 增加不变式校验：`stage_lease is not None` 时必满足 `status == "running"`、`stage_lease.generation == retry_count` 且 `stage_lease.fencing_token <= stage_lease_sequence`；历史缺字段默认 `None`/`0`。
  2. 新增唯一纯规则模块 `app/domains/document_jobs/stage_lease.py`，在三套持久化后端的既有单任务锁内实现（所有时间比较统一经 `_to_utc()` 归一化，且写回均从 `_locked_payload()` 原地仅修改 `"stage_lease"` 与 `"stage_lease_sequence"` 两键，**完整保留 `_generation_requests_v1` 等私有账本，不改 `job.updated_at` 也不重算列表投影**）：
     - **`claim_document_job_stage_lease(...)`**：校验任务处于预期活跃 `status`/`stage`/`generation`、未删除未归档、未超时（`job.timeout_at is None or _to_utc(job.timeout_at) > _to_utc(now)`）且无未过期活跃租约；原子递增单调 `fencing_token` 并颁发唯一 `lease_token`；已被活跃持有时返回未获锁结果及既有租约过期时间。
     - **`renew_document_job_stage_lease(...)`**：校验 `status == "running"`、`job.stage in allowed_stages`（支持 `rendering -> quality_checking -> uploading` 跨阶段持锁）、`generation`/`subphase`/`lease_owner`/`lease_token` 全匹配且未超时，原地更新 `stage_lease.heartbeat_at` 与 `expires_at`；失配返回 `None`。
     - **`release_document_job_stage_lease(...)`**：校验 `lease_owner`/`lease_token` 匹配后原地清空 `stage_lease = None`（即使租约已过期但无新持有者接管也允许安全清理）。
  3. **四处阶段划分、Fencing 推进与失败收口**：
     - `parsing / mineru_upload`：仅无 `mineru_batch_id` 分支抢锁；抢锁失败**立即返回**（严禁跌落以 `batch_id=None` 调 `query_batch_extract_results`）；拿到 `mineru_batch_id` 落库时校验 `expected_stage_lease_token` 并原子清租约（异步等待解析期零持锁）。
     - `parsing / mineru_download`：轮询与回调共用；`run_parse` 轮询前见活跃未过期 `mineru_download` 租约直接让出；下载循环 `should_cancel` 并入 `guard.lease_lost.is_set()` 支持失锁早停；推进 `parsed` 校验 `expected_stage_lease_token` 并原子清租约。
     - `ir_converting / ir_converting`：转换、沙箱裁图与资产登记持锁；提交 `rendering` 或写 `source_document_ir_file_id`（显式 `stage_lease=None`）并**退出 `StageLeaseGuard` 停止心跳后**，再调用 `translation_batches.start_generation(...)`，彻底避免同步重入死锁或心跳空转。
     - `rendering / rendering`：`render_and_save_word` 先以刷新的 `current` 替换旧 `job` 入参；若 `prepared_result` 已存在直接走幂等 `finish_prepared_result`；否则在 legacy 扫描、R3 候选复用与 `recovery_from` 回退之前统一抢占 `allowed_stages={"rendering", "quality_checking", "uploading"}` 租约；回退 `rendering`、对象/页级降级写回、推进 `quality_checking`/`uploading`（均传 `expected_stage_lease_token` 与 `keep_stage_lease=True`，锁内同步更新 `stage_lease.stage`）及 `prepare_document_job_result`（校验 token 并原子清租约）全链受 Fencing 保护，退出租约后再执行 `finish_prepared_result()`。
     - **僵尸 Worker 失败收口 Fencing**：`DocumentJobLifecycle.mark_failed()` 与 `fail_stage_attempt()` 新增可选 `expected_stage_lease_token: str | None = None`（控制面 `mark_timed_out` / `cancel` 不传以保持高优抢占）；各持锁阶段在 `with StageLeaseGuard` **内部**捕获执行异常并携带 `expected_stage_lease_token=guard.lease_token` 结算失败，失配或 `guard.lease_lost` 时静默返回最新权威快照，绝不误杀已接管的新 Worker。
  4. **控制面高优先级抢占**：`cancel`、`mark_timed_out`、`retry_job`、`accept_new_generation` 均不受 `stage_lease` 阻塞，且在状态变更时原子清空 `stage_lease = None`；`patched_job()` 仅当 `patch.get("stage", job.stage) != job.stage` 且未传 `keep_stage_lease=True` 时跨阶段自动清租约（省略 `"stage"` 的同阶段 patch 不误清租约）。
  5. **受控短租约心跳**：`StageLeaseGuard`（默认 TTL `90s`、每 `30s` 续期，配置为 `0` 时关闭后台线程），遇不可恢复关闭异常（如 MySQL 连接池已关闭 / 目录已删除）立即终止循环，退出 `finally` 必停止线程并按需释放租约。

### R2：Callback 活跃租约无损让出、Celery 防饿死续投与恢复联动
- **缺陷锚点**：`app/domains/document_jobs/mineru_execution.py:572-595`、`callback_state.py`、`execution.py:163-186`、`app/workers/document_tasks.py:64-75`、`app/domains/document_jobs/recovery.py:736-740`、`app/core/config.py`。
- **需求定义**：
  1. **MinerU Callback 让出防毒化**：
     - `_download_and_register_mineru_result` 明确区分“因活跃 `stage_lease` 让出”与“任务已被推进/终结”；
     - 当 `_consume_claimed_callback_message` 遇活跃 `stage_lease`（`mineru_upload` 或 `mineru_download`）让出时，**绝不**将 callback 标为永久终态 `ignored`，而是经 `callback_state.py` 新增的按 `(lease_owner, lease_token, attempts)` CAS 校验原语 `release_callback_message_lease()` 将消息回退为可重放 `pending`（清空回调租约），待阶段租约释放或过期后由后续投递/恢复安全消费；
     - `execution.py:163-186` 检测到回调处理因活跃 `stage_lease` 让出时立即返回 `latest`，不跌落执行 `self.mineru.run_parse(latest)`。
  2. **Celery 防饿死续投 + 超时主动收口**：
     - `execute_job()` 保持既有签名 `-> DocumentJobRecord | None` 向后兼容；
     - `app/workers/document_tasks.py::run_document_job` 在 `execute_job()` 返回后：
       1. 若 `job.status == "running"` 且 `job.timeout_at is not None` 且 `_to_utc(job.timeout_at) <= now` → **主动调用 `mark_job_timed_out(job.id, trace_id=trace_id)` 收口为 `document_job_timeout` 终态**后再返回（堵住超时临界饿死）；
       2. 若 `is_mineru_polling_job(runtime.settings, job)` → 按既有 `mineru_poll_interval_seconds` 续投；
       3. 若 `job.status == "running"` 且 `job.stage_lease is not None`：若租约未过期按 `min(remaining + 2, max_delay)`（不越过 `timeout_at`）续投；**若租约刚过期（`expires_at <= now`）仍返回短延时（`1` 秒）触发立即接管**（堵住让出瞬间过期饿死）；当 `job.timeout_at is None` 时按 `_task.request.retries` 施加有界上限防无限重试；所有续投**不递增业务 `retry_count`**。
  3. **启动恢复陈旧判定联动**：`recovery.py::_is_stale_active_job()` 统一经 `_to_utc()` 比较：活跃未过期 `stage_lease` 返回 `False`（不误判 stale），已过期 `stage_lease` 返回 `True`（立即可恢复，不等 `600s`）。
  4. 新增运行配置（强校验并补入 `.env.example` 与脱敏启动摘要）：
     - `DOCUMENT_JOB_STAGE_LEASE_SECONDS`（默认 `90`，范围 `15..900`）
     - `DOCUMENT_JOB_STAGE_LEASE_RENEW_INTERVAL_SECONDS`（默认 `30`，范围 `0..300`，非 `0` 时强制 `< lease_seconds`）
     - `DOCUMENT_JOB_STAGE_LEASE_RETRY_MAX_DELAY_SECONDS`（默认 `30`，范围 `5..300`）

### R3：严守物理隔离的 `generated_word` 逻辑幂等复用（决策 2B-1）与 Legacy 全表扫收口
- **缺陷锚点**：`app/domains/files/service.py:395-448,744-769`、`app/domains/document_jobs/render_execution.py:348-435,597-636`、`app/domains/document_jobs/render_result.py:206-226`。
- **需求定义**：
  1. 在 `render_execution.py` 基于**实际物化渲染输入字节与身份**计算 `artifact_identity_key`（`artid_v1:<sha256>`）：涵盖 `job_id`、`generation`、`document_ir_file_id`、`ir_sha256`、`file_type="generated_word"`、`template_version_id`、`template_docx_sha256`、`layout_config_sha256`（由 `render_resources.layout_config_content` 或实际路径字节实算，不依赖版本化模式下恒为 `None` 的 `request_snapshot["template_layout_config_sha256"]`）、`symbol_rules_sha256`、`logo_sha256`、`image_budget`、`layout_strategy`、`wide_table_landscape_enabled`、`resources_publishable`、`legacy_internal_only` 与 `renderer_implementation_identity()["implementation_sha256"]`；随 `register_result_candidate()` 写入 `metadata["artifact_identity_key"]`（物理 `object_key` 仍唯一绑定 `file_id`）。
  2. **复用检查前移至 `recovery_from` 回退之前**：在 `StageLeaseGuard` 内完成 IR 与渲染资源解析后、`L370` 回退 `rendering` 之前，通过 `list_document_files_for_job(job.id, file_types=("generated_word",))` 查找同 `artifact_identity_key`、未过期、未预留删除的 `pending_upload` 协议候选：
     - **完整 6 步核验门禁**（缺一不可，任一失败即降级正常重渲染并生成新 `file_id`）：
       1. `verify_result_candidate_object(candidate)` 通过流式 `measure_file_content()` 核验字节数与 `checksum_sha256` 并提取真实 `etag`（S3 优先同次 `get_object` 响应 `ETag`，缺时再试 `head_object`，无方法/异常返回 `None`）；
       2. `candidate.metadata.get("template_version_id") == template_selection.template_version_id`；
       3. `ensure_renderer_integrity(candidate.metadata)` 通过；
       4. `verify_report(job, candidate_with_etag, ...)` 返回**非 `None`**（拒绝缺少 `has_evidence` 绕过内容认证的残缺候选）；
       5. `read_private_provenance(...)` 通过（核验 provenance 物理哈希、任务归属、`result_sha256`、`document_ir_file_id`、`document_ir_sha256`）；
       6. `validate_candidate_binding(job, candidate_with_etag)` 通过。
     - 全部通过时直接保持/推进 `stage="uploading"`（保留 `progress=max(..., 85)`、`template_version_id`、`expected_stage_lease_token`、`keep_stage_lease=True`，不发虚假“内存已丢失”回退事件），随即调用 `prepare_document_job_result(..., candidate=candidate_with_etag, expected_stage_lease_token=token)` 并退出租约执行 `finish_prepared_result()`。
  3. 降级重渲染产出新 `ir_file.id` 时自动生成不同 `artifact_identity_key`，绝不误命中降级前候选。
  4. 将 `render_result.py:207` 的历史 legacy 结果扫描从 `list_document_files()` 切换为 `list_document_files_for_job(job.id, file_types=("generated_word",))`。

---

## 5. 非范围（Out of Scope）

- 不改数据库表结构（不新增 `stage_leases` 表，不在 `document_files` 新增 `artifact_identity_key` 唯一索引列）。
- 不改造已具备强并发租约的 `translating` 翻译批次子系统。
- 不改动 `job_events` 事务边界（由 Batch 2A 负责）。
- 不拆解 `AppRuntime`、不迁出 `router.py`、不流式化 DOCX 渲染内存（归属第三批）。

---

## 6. 验收标准（Acceptance Criteria）

- [ ] **AC-1（Stage Lease 并发互斥 — MinerU / IR / 渲染 & Callback 无损让出）**：在 File（真实 `.lock`）与 SQLite（双独立连接）并发测试中，双 Worker 同时进入 `parsing(upload)`、`parsing(download)`（轮询 vs 回调）、`ir_converting` 或 `rendering` 时，**最多只有一个 Worker 获得租约并执行外部操作**；Callback 遇活跃 `stage_lease` 让出时经 CAS 释放回 `pending`（绝不误标终态 `ignored`），`execute_job` 不跌落 `run_parse`，待前序 Worker 崩溃租约过期后回调可被重放成功完成。
- [ ] **AC-2（完整 Fencing Token、失败防误杀与控制面抢占）**：租约过期被 Worker B 接管并递增 `fencing_token` 后，迟到 Worker A 携带旧 `lease_token` 调用续租、阶段推进、降级写回、`prepare_document_job_result` 或异常 `mark_failed`/`fail_stage_attempt` 全部被拒（返回 `None` / 权威快照，绝不误杀 Worker B）；`cancel`/`timeout`/`retry`/`accept_new_generation` 不受活跃租约阻塞并原子清租约，在途心跳立即感知 `lease_lost` 并中止下载/转换/渲染。
- [ ] **AC-3（零持锁等待、私有账本零擦除与 `list_query_v2` 零漂移）**：`mineru_upload` 写入 `mineru_batch_id` 时原子清租约；`ir_converting` 翻译分支在退出 `StageLeaseGuard` 后才调用 `start_generation`；三后端 `claim`/`renew`/`release` 不改 `job.updated_at`、不改 `list_query_json` 与 3 个 key 列，且完整保留 `_generation_requests_v1` 私有账本。
- [ ] **AC-4（Celery 延时续投防饿死与超时收口）**：Worker A 持锁崩溃、Worker B 让出时，`run_document_job` 触发有界 `countdown` retry（不增业务 `retry_count`）；覆盖 `expires_at <= now` 刚过期立即短延时接管、`timeout_at <= now` 主动调用 `mark_job_timed_out` 收口终态、`timeout_at is None` 有界重试上限；`recovery._is_stale_active_job` 正确区分活跃与过期租约。
- [ ] **AC-5（CON-102 演进复用、输入因子完备性与 Legacy 收口）**：`point="object"` 崩溃后重启在 6 步全套核验通过时零重渲染复用且不写虚假回退事件（`point="pending"`、损坏/缺失/过期/缺 evidence/provenance 失配/模板或规则变更均回退重新渲染新 `file_id`）；降级换新 IR 不误命中旧候选；`render_result.get_existing_result_file` 零全表 `list_document_files()` 调用；保留仓储级 CON-102 并发字节隔离回归。
- [ ] **AC-6（三后端合同、卫生与真实引擎边界）**：扩展 fake MySQL 合同测试验证 `FOR UPDATE`、纯 `payload` 心跳 UPDATE、保私有账本与异常回滚；全部新增与受影响定向回归及 `check_repository_hygiene.py` 通过；真实 MySQL 8.4 InnoDB 行锁并发及真实 Redis + Celery 多 Worker `SIGKILL` 压测在验证记录中明确标注为隔离/上线前验收门禁。
