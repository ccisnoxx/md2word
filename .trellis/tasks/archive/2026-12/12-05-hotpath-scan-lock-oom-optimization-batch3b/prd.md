# PRD — Batch 3B：热路径全表扫与写锁争用治理、写放大优化与大对象流式收敛

## 1. 背景与目标

在 Batch 3A 完成异步防卡死与低频扫尾治理后，随着生产任务量与文件量增长，当前代码库中仍存在 4 类随数据规模线性甚至二次方恶化（`O(F×J)` / `O(F×P)` / 锁争用 / 内存尖峰）的系统级可扩展性瓶颈：

1. **热路径与事务写锁内全表扫描（R-P0-4）**：
   - `POST /files/upload-url` 调用 `quota_policy.py::evaluate_upload_authorization` 时，即便配额处于禁用、dry-run、未配置或 kill switch 状态，也会先执行 `list_document_files()` 全表拉取并反序列化所有 `DocumentFileRecord`；
   - `publish_document_job` 在已持有 `document_jobs FOR UPDATE` 与多行 `document_files FOR UPDATE` 排他锁的事务内，全表扫描 `document_job_publications` 与 `document_files`；S3 生产主路径的 `ensure_publication_physical_exclusive` 同样全表拉取 `list_document_files()`；
   - `is_document_file_protected` 每次调用都全表读取 `document_job_publications.protected_file_ids` 并逐行 `json.loads`，在保留期标记与任务删除循环中放大为 `O(F×P)`；
   - 任务删除 `lifecycle_commands.py` 枚举任务文件全表扫 `list_document_files()`，且 `_file_is_shared_with_other_job` 对每个文件全表扫一次 `list_document_jobs()`（`O(F×J)`）；
   - `list_active_or_unsettled_document_jobs` 将所有历史已结算 `canceled` 任务一并拉回，长期导致启动恢复、Batch 3A 周期扫尾与健康监控退化；孤儿对账单条确认与 MinerU 原始文件查找也残留全表 `list_document_files()` 调用。
2. **只读接口滥用 `FOR UPDATE` 与上传进程级全局锁串行化（R-P0-5）**：
   - `MysqlDocumentJobTranslationBatchRepository.get_translation_batch_snapshot` 作为纯只读快照接口，对 `document_jobs` 与 `document_job_translation_batches` 加 `FOR UPDATE` 排他锁，导致轮询翻译进度与 Worker 推进互相阻塞；`_locate_batch_job_id` 为读取 `job_id` 拉取整条 `LONGTEXT payload` 并做完整 Pydantic 校验。
   - `app/domains/files/router.py` 使用单一进程级全局锁 `_upload_content_lock` 包裹整个上传内容与沙箱 PDF 校验流程（已核实 `upload_authorized_content` 不含配额校验），导致不同 `file_id` 的并发 PDF 上传在单进程内完全串行。
3. **`_write_job()` 事务内二次 SELECT 写放大（R-P1-3）**：
   - `MysqlDocumentJobRepository._locked_payload` 已在 `FOR UPDATE` 事务内读出并解析 `raw_payload`，而 `_write_job()` 每次写回又再次 `SELECT payload` 并重复 `json.loads`，造成高频状态推进下的双倍读负载与反序列化开销。
4. **剩余大对象内存尖峰与 S3 客户端/连接泄漏热点（R-P1-1）**：
   - `_register_image_assets_archive` 使用 `io.BytesIO()` + `buffer.getvalue()` 在内存中整包构建图片 ZIP，多图大文档存在 Worker OOM 风险；
   - `preview.py` 刚校验并上传完预览 PDF/PNG 后，在 `output` 尚未释放的情况下连续调用 `artifact_evidence(..., verify_page_images=True)`（`L258`）与 `observe_current_preview(..., verify_page_images=True)`（`L281`），将全部 PDF + 全页 PNG 两次完整回读进内存（峰值 ~3×）；
   - `FileUploadService._s3_client()` 每次对象存储请求新建 `boto3.client` 无法复用连接池，且 `read_file_content()` 读取 `StreamingBody` 未用 `try/finally: body.close()` 保证连接归还。

本批次（Batch 3B）目标是在 **零 DDL、严格保持 MySQL / SQLite / File 三端持久化契约等价与零安全降级** 的前提下，彻底消除上述扫描、锁争用、写放大与内存/连接热点。**本批次必须严格在 Batch 3A 交付后实施。**

## 2. 范围边界（In Scope / Out of Scope）

### In Scope
- **热路径与锁内全表扫描治理（零 DDL）**：
  - `quota_policy.py`：**仅在 `evaluate_upload_authorization()` 中**对 `policy.status != "ready" or kill_switch` 前置短路零查库（保持 `dry_run()` / `ops_summary()` 真实运维用量返回不变）；仓储新增 `sum_active_document_file_bytes() -> int`（严格等价全局 `status != "deleted"` 口径，含 `expired`/`pending_upload`/`deletion_claim`，无租户切分）；
  - `FileUploadService.ensure_publication_physical_exclusive`：当全部目标文件为 S3 时改用 `list_document_files_by_normalized_object_keys(..., include_null_keys=True)`，含本地文件时保留真实路径 `.resolve()` 防 symlink/双根别名安全防线；同步给 `publication_evidence.py:254` 补传 `include_null_keys=True`；
  - `publish_document_job`（MySQL & SQLite）：将事务内 `prior` 拆为两条索引等值查询（`WHERE job_id = ?` 与 `WHERE result_file_id = ?`）去重，将 `all_files` 改为 `WHERE normalized_object_key IN (...) OR normalized_object_key IS NULL`；
  - `is_document_file_protected`（MySQL & SQLite）：统一采用跨库安全单字符 **`ESCAPE '!'`** + `json.dumps(file_id)` 预筛，且对命中行始终执行 `json.loads` 精确校验（保留损坏 JSON 必抛 `JSONDecodeError` 回滚契约）；三端新增批量 `list_protected_file_ids(file_ids)` 供保留期/删除循环复用；
  - `lifecycle_commands.py`：`_list_all_job_files_for_deletion` 改用 `list_document_files_for_job(job.id, include_file_ids=(job.source_file_id,))` 并保留 `tenant_id`/`company_id` 精确过滤；跨任务共享检测改用两步窄查询 `find_shared_document_file_ids`；
  - `list_active_or_unsettled_document_jobs`：保留 `'pending'` 与已归档/未归档 `canceled(pending_settlement)`，仅剔除历史已结算 `canceled` 任务，同时对齐 `recovery.py`（含 3A 周期扫尾）与 `app/services/health_service.py`；
  - `orphan_reconciliation.py:795` 改用 `list_document_files_by_normalized_object_keys(..., include_null_keys=True)`，`execution.py:921` 改用 `list_document_files_for_job`。
- **只读锁降级与并发细化**：
  - MySQL `get_translation_batch_snapshot` 仿照 `query_document_jobs` 先发 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ` 再发 `START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY`，彻底移除 `FOR UPDATE`；
  - MySQL `_locate_batch_job_id` 改为 `SELECT job_id` 列直查；
  - `files/router.py` 将全局 `_upload_content_lock` 替换为按 `file_id` 粒度的引用计数锁池，并同步更新 `tests/test_file_upload_async.py`。
- **`_write_job` 写放大收敛**：
  - MySQL & SQLite `_locked_job` / `_locked_payload` 透传同事务锁内 `raw_payload` 给 `_write_job()`，采用整字典合并 `{**raw_payload, **record.model_dump(mode="json")}`（不做白名单裁剪），消除重复 `SELECT payload` 与重复 JSON 解析。
- **剩余 OOM 与连接复用热点收敛**：
  - `execution.py::_register_image_assets_archive` 改用磁盘临时 ZIP（优先 `settings.tmp_dir`）+ `register_generated_content(source_path=...)`；
  - `preview.py` 在 manifest 登记前释放 `output`，并严格仅在 `L258` 与 `L281` 切换至 `verify_page_images=False, verify_artifact_digests=True`（不触碰 `L98/142/157`）；
  - `files/service.py` 在 `FileUploadService` 实例上按 `(os.getpid(), 真实 4 字段指纹)` 加锁缓存 `_s3_client()`，并在 `read_file_content()` 中用 `try/finally: body.close()` 归还连接。

### Out of Scope（明确不做）
- **任何数据库 DDL 变更**（不新增表、不加列、不加索引、不修改 `MYSQL_SCHEMA_VERSION`）。注：若未来千万级发布记录场景需要纯索引化的 `document_job_publication_protected_files` 映射表，归入后续独立 Schema 专项。
- **历史基线失败修复**：`tests/test_document_job_list_query_v2_writers.py::MysqlV2WriterShapeTests::test_schema_adds_missing_keys_without_rewriting_job_or_file_data`（历史 `mysql/schema.py:554` 既有失败）明确留待 Schema 专项，不在本批次修改或顺带处理。
- **保留写路径关键序列化锁**：`get_document_job_generation_request` 与 `get_document_job_table_value_column_replay` 因存在与 `accept`/writer 的既有强序列化注释契约，本批次不移除其 `FOR UPDATE`。
- **异步恢复、周期扫尾、Worker 停机与清理执行锁**：归入前置 **Batch 3A**。

## 3. 验收标准（Acceptance Criteria）

1. **AC-1 配额热路径短路、精确聚合与上传并发不互锁**：
   - `evaluate_upload_authorization` 在配额禁用/dry-run/未配置/kill switch 状态下调用 `list_document_files()` 次数为 `0`；`dry_run()` 与 `ops_summary()` 仍返回真实 `current_used_size_bytes`；
   - `sum_active_document_file_bytes()` 返回值在 MySQL/SQLite/File 三端与 `sum(max(0, f.size_bytes) for f in files if f.status != "deleted")` 100% 等价；
   - 不同 `file_id` 的并发上传内容请求并行执行互不阻塞，同一 `file_id` 严格串行且锁池无内存泄漏，`tests/test_file_upload_async.py` 适配全绿。
2. **AC-2 发布预检与事务锁内零全表扫且安全防线零降级**：
   - S3 路径 `ensure_publication_physical_exclusive` 与 MySQL/SQLite `publish_document_job` 均不再全表扫描 `document_job_publications` 或 `document_files`；本地存储发布预检仍完整拦截 symlink / 双根物理同址别名；
   - `publish_document_job` 两条 `prior` 索引查询与含 `normalized_object_key IS NULL` 的 `all_files` 查询对全部冲突场景（重复 `request_id`/`(job_id, generation)`/`result_file_id`/同 `object_key` 别名）100% 等价拦截。
3. **AC-3 发布保护、任务删除、恢复列表与孤儿对账零 `O(F×P)` / `O(F×J)` 且跨库安全**：
   - `is_document_file_protected` 与 `list_protected_file_ids` 在 MySQL/SQLite/File 三端使用 `ESCAPE '!'` + `json.dumps`，对含 `!`/`%`/`_`/`\`/`"`/非 ASCII 的 `file_id` 零假阳/零假阴，且对损坏 `protected_file_ids` JSON 仍抛 `JSONDecodeError` 触发回滚；
   - 任务删除不调用 `list_document_files()` 且不在循环内重复调 `list_document_jobs()`，候选集与共享保护判定与原逻辑 100% 等价；
   - `list_active_or_unsettled_document_jobs` 保留未归档 `'pending'`/`'queued'`/`'running'` 以及所有 `canceled(pending_settlement)`（含已归档），仅剔除已结算 `canceled`，`recovery.py` 与 `HealthService` 零遗漏；
   - `orphan_reconciliation.py:795` 与 `execution.py:921` 不再触发全表 `list_document_files()`。
4. **AC-4 只读快照去写锁与 `_write_job` 单次读**：
   - MySQL `get_translation_batch_snapshot` 显式执行 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ` + `START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY` 且不含 `FOR UPDATE`；
   - MySQL `_locate_batch_job_id` 仅查 `job_id` 列；
   - MySQL/SQLite 锁内更新单次写入零二次 `SELECT payload`，且完整保留 `_generation_requests_v1` 等全部未知/私有顶层键；`_FakeMysqlCursor` 全部适配通过。
5. **AC-5 内存流式与 S3 连接复用**：
   - `_register_image_assets_archive` 通过磁盘临时文件（优先 `settings.tmp_dir`）流式注册并自动清理；
   - `preview.py` 仅在 `L258` 与 `L281` 采用 `verify_page_images=False, verify_artifact_digests=True` 并在确认前释放 `output`，`test_word_preview_historical_replay.py` 零回归；
   - `FileUploadService` 实例级 `_s3_client()` 同进程同配置复用、跨 PID 自动重建且不串扰其他实例/单测，`read_file_content()` 在正常与异常路径均调用 `body.close()`。
6. **AC-6 零回归与代码卫生**：
   - V1/V2/V3 真实回归矩阵与 OpenAPI/仓库卫生脚本全绿；历史基线失败单独记录不混同。
