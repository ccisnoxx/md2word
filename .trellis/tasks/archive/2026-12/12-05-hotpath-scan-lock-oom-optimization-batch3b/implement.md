# Implementation Plan — Batch 3B：热路径全表扫与写锁争用治理、写放大优化与大对象流式收敛

## 1. 实施前置条件

- 必须在 **Batch 3A 实施、验证并完成交付** 之后按顺序启动（两批次共享 6 组文件，严禁并行修改）。
- 启动实施前按项目规范执行 `task.py start`，并复核本规划与用户确认结论。
- 严格遵守零 DDL；历史基线失败 `test_schema_adds_missing_keys_without_rewriting_job_or_file_data`（`mysql/schema.py:554`）明确留待 Schema 专项，不在本批次触碰。

## 2. 分阶段实施清单（按文件分组与依赖顺序）

### Phase 1：配额短路与聚合、上传按 `file_id` 细粒度锁（R-P0-4a & R-P0-5b）
1. `app/domains/files/repository.py` + `app/infrastructure/persistence/{mysql,sqlite,file}/files.py`：
   - 三端仓储实现 `sum_active_document_file_bytes() -> int`（严格对齐全局 `status != "deleted"`、含 `expired`/`pending_upload`/`deletion_claim` 口径；MySQL/SQLite 用跨库 `CASE WHEN ... > 0` 与 `COALESCE(status, 'pending_upload') != 'deleted'`）；
   - 为 `list_document_files_by_normalized_object_keys` 增加可选 `include_null_keys: bool = False`。
2. `app/domains/files/quota_policy.py`：
   - **仅在 `evaluate_upload_authorization()` 中**对 `policy.status != "ready" or self.settings.files_quota_policy_kill_switch` 前置短路零查库（不动 `dry_run()` / `ops_summary()`）；
   - `_active_used_size_bytes()` 优先调用 `sum_active_document_file_bytes()`，桩对象回退 `list_document_files()`。
3. `app/domains/files/router.py` & `tests/test_file_upload_async.py`：
   - 以引用计数 `_KeyedLockPool`（`_upload_content_locks`）替换全局 `_upload_content_lock`；
   - 同步适配 `tests/test_file_upload_async.py:140-206`（保持同 `file_id` 串行断言并新增不同 `file_id` 并发不阻塞用例）。

### Phase 2：发布、保护、删除、恢复与孤儿对账去全表扫（R-P0-4b & R-P0-4c）
4. `app/infrastructure/persistence/{mysql,sqlite,file}/files.py` & `app/infrastructure/persistence/{mysql,sqlite,file}/document_jobs.py`：
   - `_is_protected` / `is_document_file_protected`（MySQL & SQLite）统一采用 `json.dumps(file_id)` + 单字符 **`ESCAPE '!'`** 预筛，并对所有命中行始终执行 `json.loads` 精确校验（不可因 `result_file_id` 命中跳过 JSON 解析）；
   - 三端新增批量接口 `list_protected_file_ids(file_ids: Sequence[str]) -> set[str]`；
   - MySQL & SQLite `publish_document_job` 锁内 `prior` 拆为两条索引等值查询（`WHERE job_id = ?` + `WHERE result_file_id = ?`）去重，`all_files` 改为 `WHERE normalized_object_key IN (...) OR normalized_object_key IS NULL ORDER BY file_id`；
   - 三端新增两步法 `find_shared_document_file_ids(files: Sequence[DocumentFileRecord], *, exclude_job_id: str) -> set[str]`（非本任务 `file.job_id` 主键直查 + `json.dumps` + `ESCAPE '!'` 预筛 `source_file_id`）；
   - 三端 `list_active_or_unsettled_document_jobs` 改为保留未归档 `'pending'`/`'queued'`/`'running'` 以及所有 `canceled(pending_settlement)`（含已归档），仅剔除已结算 `canceled`。
5. 领域层调用点切换：
   - `app/domains/files/service.py`：`ensure_publication_physical_exclusive` 全 S3 时改用 `list_document_files_by_normalized_object_keys(..., include_null_keys=True)`，含本地文件时保留真实 `.resolve()` 全量路径比对；
   - `app/domains/document_jobs/publication_evidence.py:254`：补传 `include_null_keys=True`（兼容旧桩签名）；
   - `app/domains/files/retention.py`：`build_plan` / `mark_expired` 改用批量 `list_protected_file_ids`（桩对象回退）；
   - `app/domains/document_jobs/use_cases/lifecycle_commands.py`：`_list_all_job_files_for_deletion` 改用 `list_document_files_for_job(job.id, include_file_ids=(job.source_file_id,) if job.source_file_id else ())` 并保留 `tenant_id`/`company_id` 精确过滤；删除共享检测改用 `find_shared_document_file_ids` 与批量 `list_protected_file_ids`；
   - `app/domains/files/orphan_reconciliation.py:795`：改用 `list_document_files_by_normalized_object_keys([object_key], include_null_keys=True)`；
   - `app/domains/document_jobs/execution.py:921`：`_get_mineru_raw_result_file` 改用 `list_document_files_for_job(job.id, file_types=("mineru_raw_result",))`。

### Phase 3：只读快照去 `FOR UPDATE` 与 `_write_job` 单次读（R-P0-5a & R-P1-3）
6. `app/infrastructure/persistence/mysql/document_jobs.py`：
   - `get_translation_batch_snapshot` 先发 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ`，再发 `START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY`，并使用 `_list_unlocked` 读取（彻底移除 `FOR UPDATE`）；
   - `_locate_batch_job_id` 改为 `SELECT job_id FROM document_job_translation_batches WHERE batch_id = %s`；
   - `_locked_payload` / 锁内更新方法透传 `raw_payload` 给 `_write_job(..., raw_payload=...)`，采用整字典合并 `{**raw_payload, **record.model_dump(mode="json")}`（完整保留 `GENERATION_REQUESTS_ENVELOPE` 等全部顶层私有键），消除二次 `SELECT payload`；
   - 保留 `get_document_job_generation_request` 与 `get_document_job_table_value_column_replay` 原 `FOR UPDATE` 契约不动。
7. `app/infrastructure/persistence/sqlite/document_jobs.py`：
   - 对称完成 `_write_job(..., raw_payload=...)` 整字典合并单次读透传。

### Phase 4：剩余 OOM 流式改造与 S3 连接复用（R-P1-1）
8. `app/domains/document_jobs/execution.py`：
   - `_register_image_assets_archive` 优先基于 `self.settings.tmp_dir` 创建 `tempfile.TemporaryDirectory`，磁盘构建 ZIP 后调用 `register_generated_content(source_path=...)`，移除 `io.BytesIO()` + `buffer.getvalue()`。
9. `app/domains/document_jobs/preview.py`：
   - `L230` 后提取所需标量并及时 `output = None`；
   - **严格仅在 `L258` 与 `L281`** 传入 `verify_page_images=False, verify_artifact_digests=True`（严禁改动 `L98/142/157`）。
10. `app/domains/files/service.py`：
    - `_s3_client()` 在 `FileUploadService` 实例上按 `(os.getpid(), endpoint_url, region_name, aws_access_key_id, sha256(aws_secret_access_key))` 加锁缓存；
    - `read_file_content()` 中 S3 `body.read()` 包裹 `try/finally: body.close()`。

### Phase 5：测试补齐、假游标适配、Spec 同步与中文文档审校
11. 新增/更新测试：
    - 适配 `tests/test_database_job_repository.py::_FakeMysqlCursor` 支持新增全部 SQL（只读事务两句、`SELECT job_id`、拆分的 `prior`、`normalized_object_key IS NULL`、`ESCAPE '!'`、`sum_active_document_file_bytes`、`find_shared_document_file_ids`）；
    - 新建 `tests/test_hotpath_scan_lock_oom_batch3b.py`，重点覆盖：
      - `evaluate_upload_authorization` 禁用/dry-run/kill-switch 零查库 + `dry_run`/`ops_summary` 真实用量不变 + `sum_active_document_file_bytes` 三端与全表公式等价；
      - 不同 `file_id` 并发上传不互锁、同 `file_id` 串行且锁池清理无泄漏；
      - S3 窄查与本地 symlink/双根物理别名拦截、`publish_document_job` 两条索引 `prior` 与 `normalized_object_key IS NULL` 兜底；
      - `is_document_file_protected` 含 `!`/`%`/`_`/`\`/`"`/非 ASCII 零误判、坏 JSON 必抛 `JSONDecodeError` 回滚、`list_protected_file_ids` 批量等价；
      - 任务删除不触发全表扫且跨任务共享保护等价；
      - `list_active_or_unsettled_document_jobs` 保留 `'pending'` 与已归档/未归档 `canceled(pending_settlement)`、排除已结算 `canceled`（双测 `recovery.py` 与 `HealthService`）；
      - MySQL `get_translation_batch_snapshot` 两句只读事务无 `FOR UPDATE`、`_locate_batch_job_id` 仅查 `job_id`、`_write_job` 单次 `SELECT` 且完整保留 `GENERATION_REQUESTS_ENVELOPE`；
      - `_register_image_assets_archive` 临时文件流式注册与自动清理、`preview.py` `L258/L281` 流式校验且 `L98/142/157` 签名不动、S3 实例级缓存同 PID 复用/跨 PID 重建/实例间隔离与 `body.close()` 必执行。
12. 同步更新受影响的 `.trellis/spec/backend/` 文档，并对所有触及的 Python 文件执行中文注释/docstring 审校。

---

## 3. 验证矩阵（Verification Matrix，已核实全部测试路径真实存在）

### V1：本批次核心定向单测与高危适配回归
```bash
.venv/bin/python -m unittest \
  tests/test_hotpath_scan_lock_oom_batch3b.py \
  tests/test_database_job_repository.py \
  tests/test_file_upload_async.py \
  tests/test_document_file_read_session.py \
  tests/test_document_file_read_session_mysql.py \
  tests/test_document_job_deletion_state_machine.py \
  tests/test_translation_batch_repository.py \
  tests/test_db_queue_oom_ssrf_batch4b.py
```

### V2：受影响领域回归（发布、预览、恢复、孤儿对账、保留期、流式/S3、V2 Writer 兼容）
```bash
.venv/bin/python -m unittest \
  tests/test_document_job_list_publish_light_check.py \
  tests/test_document_job_delivery_state.py \
  tests/test_document_job_delivery_state_api.py \
  tests/test_word_preview_compatibility.py \
  tests/test_word_preview_historical_replay.py \
  tests/test_startup_recovery_readiness.py \
  tests/test_orphan_artifact_reconciliation.py \
  tests/test_artifact_retention.py \
  tests/test_large_file_streaming_batch3c.py \
  tests/test_s3_file_upload.py \
  tests/test_worker_streaming_and_temp_cleanup.py
```
并补充运行 `tests/test_fastapi_jobs_backend.py` 中的配额与清理相关测试类，以及 `tests/test_document_job_list_query_v2_writers.py` 中除历史排除项外的 writer 兼容用例。

### V3：接口契约与仓库卫生
```bash
.venv/bin/python -m unittest tests/test_openapi_export.py
.venv/bin/python scripts/ops/check_repository_hygiene.py
```

### 显式排除项
- `tests/test_document_job_list_query_v2_writers.py::MysqlV2WriterShapeTests::test_schema_adds_missing_keys_without_rewriting_job_or_file_data`（历史 `mysql/schema.py:554` 既有失败，明确留待 Schema 专项，不在 Batch 3B 验证或修复范围内）。
