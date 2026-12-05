# Design — Batch 3B：热路径全表扫与写锁争用治理、写放大优化与大对象流式收敛

## 1. 总体架构、零 DDL 约束与跨批次顺序

Batch 3B **必须严格在 Batch 3A 交付后实施**（两批次共触及 6 组共享文件，且 3A 周期扫尾直接依赖 3B 的 `list_active_or_unsettled_document_jobs` 保留 `'pending'` 语义）。所有优化均基于现有表结构和已有索引完成（**零 DDL、不改 `MYSQL_SCHEMA_VERSION`**），并在 `file` / `sqlite` / `mysql` 三端仓储保持完全一致的契约语义与桩对象兼容回退。

已有核心索引盘点（已核对 `app/infrastructure/persistence/mysql/schema.py`）：
- `document_files`：`PRIMARY KEY (file_id)`、`idx_document_files_job_id (job_id, file_type, file_id)`、`idx_document_files_norm_object_key (normalized_object_key)`；
- `document_jobs`：`PRIMARY KEY (job_id)`、`idx_document_jobs_archived_status (archived, status)`；
- `document_job_publications`：`PRIMARY KEY (publication_id)`、`uniq_publication_result (result_file_id)`、`uniq_publication_job_generation (job_id, generation)`、`uniq_publication_job_request (job_id, request_id)`；
- `document_job_translation_batches`：`PRIMARY KEY (batch_id)`、`idx_document_job_translation_batches_job_generation (job_id, generation, status, created_at, batch_id)`。

---

## 2. 模块级详细设计

### 2.1 R-P0-4：热路径与锁内全表扫描全面消除

#### 2.1.1 上传配额短路与仓储聚合（`quota_policy.py` + 三端 `DocumentFileRepository`）
- **源码核实结论**：
  - `app/domains/files/quota_policy.py` 实际 3 个公开入口为：`evaluate_upload_authorization`（`L268-345`，热路径 `POST /files/upload-url`）、`dry_run`（`L191-227`，Admin 评估）、`ops_summary`（`L229-266`，Admin 汇总，内部调 `dry_run`）。
  - 真实活跃字节口径（`quota_policy.py:388-395` 及 `storage_usage.py:142,189-194`）为全局汇总：`sum(max(0, record.size_bytes) for record in list_document_files() if record.status != "deleted")`，**无租户/公司切分**，且 **`expired`、`pending_upload`、`deletion_claim is not None` 全部计入**；`status` 与 `size_bytes` 仅在 `payload` JSON 中（模型默认 `status = "pending_upload"`）。
- **设计方案**：
  1. **仅在 `evaluate_upload_authorization()` 中前置短路（严禁短路 `dry_run()` / `ops_summary()`）**：
     - 先构建 `policy = self._build_policy()`；
     - 当 `policy.status != "ready" or self.settings.files_quota_policy_kill_switch`（覆盖 `disabled` / `dry_run` / `not_configured` / `invalid` / kill switch）时，`files/router.py:133-156` 既不阻断也不写审计，直接跳过 `_active_used_size_bytes()` 零查库返回允许决策（保留纯内存参数判断逻辑不变）。
  2. **三端仓储聚合方法 `sum_active_document_file_bytes() -> int`**：
     - **MySQL**：
       ```sql
       SELECT COALESCE(SUM(
           CASE
               WHEN CAST(JSON_EXTRACT(payload, '$.size_bytes') AS SIGNED) > 0
               THEN CAST(JSON_EXTRACT(payload, '$.size_bytes') AS SIGNED)
               ELSE 0
           END
       ), 0) AS total_bytes
       FROM document_files
       WHERE COALESCE(JSON_UNQUOTE(JSON_EXTRACT(payload, '$.status')), 'pending_upload') != 'deleted'
       ```
     - **SQLite**：
       ```sql
       SELECT COALESCE(SUM(
           CASE
               WHEN CAST(json_extract(payload, '$.size_bytes') AS INTEGER) > 0
               THEN CAST(json_extract(payload, '$.size_bytes') AS INTEGER)
               ELSE 0
           END
       ), 0) AS total_bytes
       FROM document_files
       WHERE COALESCE(json_extract(payload, '$.status'), 'pending_upload') != 'deleted'
       ```
     - **File adapter**：遍历内存/文件记录按同一公式求和；
     - `quota_policy.py::_active_used_size_bytes()` 优先调用 `sum_active_document_file_bytes()`，测试桩未实现时自动回退 `list_document_files()`。

#### 2.1.2 发布预检与 `publish_document_job` 锁内窄查询
- **安全边界核实**：
  - `app/domains/files/service.py:1523-1541` (`ensure_publication_physical_exclusive`) 对本地文件调用 `resolve_file_object_path(file)`（含 `.resolve()` 解析真实根目录与 symlink），是 `publication.py:94-95` 明确分工的“真实根与 symlink 锁外防线”。若对本地文件盲目按 `normalized_object_key` 窄查，不同 `object_key` 经 symlink 指向同一物理文件将被漏检；而 S3（`("s3", bucket, object_key)`）不存在 symlink，走窄查完全安全。
  - `publish_document_job`（`mysql/document_jobs.py:628-649`、`sqlite/document_jobs.py:609-626`）原实现仅对 `current_files` 加 `FOR UPDATE`，`prior` 与 `all_files` 原本即为不加锁一致读（防二级索引间隙锁死锁），窄化后并发锁边界完全不变。
- **改造方案**：
  1. **`mysql/files.py` & `sqlite/files.py` & `file/files.py`（`list_document_files_by_normalized_object_keys`）**：
     - 增加可选参数 `include_null_keys: bool = False`（默认 `False` 不改既有单测 SQL）；传 `True` 时 SQL 附加 `OR normalized_object_key IS NULL` 兜底历史未回填行。
  2. **`app/domains/files/service.py:1523-1541`（`ensure_publication_physical_exclusive`）**：
     - 当 `all(record.storage_provider == "s3" for record in records)`（生产主路径）时，优先调用 `list_document_files_by_normalized_object_keys([r.object_key for r in records if r.object_key], include_null_keys=True)`；
     - 当包含任意本地存储（`local_file` / `local_object`）记录时，保留全量真实 `.resolve()` 路径比对，确保 symlink 与双根物理同址防线 100% 不降级。
  3. **`app/domains/document_jobs/publication_evidence.py:254`**：
     - 补传 `include_null_keys=True`（通过签名兼容检测支持轻量桩对象）。
  4. **`mysql/document_jobs.py:628-649` & `sqlite/document_jobs.py:609-626`（`publish_document_job`）**：
     - 锁内 `prior` 拆为**两条稳定走唯一索引的独立等值查询**并按 `publication_id` 去重（避免 `OR` 跨索引统计偏移退化为全表扫）：
       1. `SELECT publication_id, payload FROM document_job_publications WHERE job_id = %s`
       2. `SELECT publication_id, payload FROM document_job_publications WHERE result_file_id = %s`
     - 锁内 `all_files` 改为按 `submission.files` 去重规范化 key 查询：
       ```sql
       SELECT payload FROM document_files
       WHERE normalized_object_key IN (%s, ...) OR normalized_object_key IS NULL
       ORDER BY file_id
       ```
       （无有效 key 时仅查 `WHERE normalized_object_key IS NULL`）。

#### 2.1.3 发布保护 `is_document_file_protected` 跨库 `ESCAPE '!'` 与批量接口
- **致命坑规避（审查实证）**：
  - `ESCAPE '\\'` 在 SQLite 直接报 `OperationalError: ESCAPE expression must be a single character`，在 MySQL 受 `NO_BACKSLASH_ESCAPES` 模式影响；
  - `protected_file_ids` 以 `json.dumps(record.protected_file_ids)`（默认 `ensure_ascii=True`）落库，必须用 `json.dumps(file_id)` 生成匹配字面量才能精确覆盖 `"`、`\` 与非 ASCII 字符；
  - `tests/test_document_file_read_session.py:83-88` 与 `tests/test_document_file_read_session_mysql.py:110-119` 强制断言 `result_file_id` 命中但 `protected_file_ids` 为坏 JSON 时必须抛 `json.JSONDecodeError` 并回滚，因此**绝不可因 `result_file_id` 命中而短路跳过 `json.loads`**。
- **设计方案（零 DDL）**：
  1. 公共转义辅助函数（置于持久化公共模块或 `result_registration.py`）：
     ```python
     def _json_array_member_like_pattern(value: str) -> str:
         literal = json.dumps(value)
         escaped = literal.replace("!", "!!").replace("%", "!%").replace("_", "!_")
         return f"%{escaped}%"
     ```
  2. MySQL & SQLite 单条 `_is_protected(connection, file_id)`：
     ```sql
     SELECT protected_file_ids FROM document_job_publications
     WHERE result_file_id = %s
        OR source_file_id = %s
        OR protected_file_ids LIKE %s ESCAPE '!'
     ```
     对返回的所有行统一执行 `any(file_id in json.loads(row["protected_file_ids"]) for row in rows)`（保持坏 JSON 必抛 `JSONDecodeError` 契约，且 100% 零假阳/零假阴）。
  3. 三端新增批量接口 `list_protected_file_ids(file_ids: Sequence[str]) -> set[str]`：
     - 分批（如每批 100~200 个，避免超长 SQL）按 `result_file_id IN (...) OR source_file_id IN (...) OR protected_file_ids LIKE ... ESCAPE '!'` 窄查并精确解析 `json.loads` 求交集；
     - 在 `app/domains/files/retention.py`（`build_plan` / `mark_expired`）与 `app/domains/document_jobs/use_cases/lifecycle_commands.py` 优先使用批量接口（桩对象回退逐条 `is_document_file_protected`）。
  4. **架构演进留痕**：千万级发布表纯索引映射表（`document_job_publication_protected_files`）留待后续 Schema 专项，接口签名平滑兼容。

#### 2.1.4 任务删除、恢复列表、孤儿对账与 MinerU 文件查询去全表扫
1. **`app/domains/document_jobs/use_cases/lifecycle_commands.py:660-757`**：
   - `_list_all_job_files_for_deletion(job)`：对齐 `access.py:117-130` 仅调用 `file_repository.list_document_files_for_job(job.id, include_file_ids=(job.source_file_id,) if job.source_file_id else ())`（不额外引入 `result_file_id` 等指针），并**严格保留** `file.tenant_id == job.tenant_id and file.company_id == job.company_id and (file.job_id == job.id or file.id == job.source_file_id)` 过滤（桩对象回退 `list_document_files()`）。
   - 三端 `DocumentJobRepository` 新增 `find_shared_document_file_ids(files: Sequence[DocumentFileRecord], *, exclude_job_id: str) -> set[str]`（采用两步法，兼顾正确性与扫描效率）：
     - **Step A**：对任意 `file.job_id not in (None, exclude_job_id)` 的文件，直接按主键 `get_document_job(file.job_id)` 检查是否存在且 `effective_deletion_state != "deleted"`（零全表扫且不漏掉 `other_job.payload` 不含 `file.id` 的等价路径）；
     - **Step B**：对候选 `file_ids`（批量分片，如每批 50 个，且 `source_file` 优先）按 `WHERE job_id != ? AND (payload LIKE ? ESCAPE '!' OR ...)` 使用 `_json_array_member_like_pattern(fid)` 预筛（兼容紧凑/带空格 JSON），对命中的极少数其他任务精确核验 `other_job.effective_deletion_state != "deleted" and other_job.source_file_id in candidate_id_set`。
2. **`list_active_or_unsettled_document_jobs`（MySQL / SQLite / File，对齐 `recovery.py` 与 `HealthService`）**：
   - **源码核实**：三端现状均为 `(archived = 0 AND status IN ('pending', 'queued', 'running')) OR status = 'canceled'`；`recovery.py:742` 明确依赖 `'pending'`，且 `app/services/health_service.py:462-484` 统计所有未结算取消任务（含已归档 `canceled`）。
   - **MySQL & SQLite 改造 SQL**：
     ```sql
     SELECT payload FROM document_jobs
     WHERE (archived = 0 AND status IN ('pending', 'queued', 'running'))
        OR (status = 'canceled' AND payload LIKE '%pending_settlement%')
     ORDER BY created_at, job_id
     ```
   - **Python 二次精确过滤 & File adapter**：
     `(job.archived_at is None and job.status in {"pending", "queued", "running"}) or (job.status == "canceled" and job.cancellation_settlement is not None and job.cancellation_settlement.state == "pending_settlement")`
   - 终态已结算任务若残留 callback，仍由 `recovery.py:459` 的 `list_replayable_callback_messages()` 单独索引兜底加载。
3. **`app/domains/files/orphan_reconciliation.py:795`**：
   - `_reconcile_storage_object_without_metadata` 改用 `list_document_files_by_normalized_object_keys([object_key], include_null_keys=True)`（桩对象回退 `list_document_files()`）。
4. **`app/domains/document_jobs/execution.py:921`**：
   - `_get_mineru_raw_result_file` 改用 `list_document_files_for_job(job.id, file_types=("mineru_raw_result",))`（桩对象回退 `list_document_files()`）。

---

### 2.2 R-P0-5：只读 `FOR UPDATE` 降级与上传按 `file_id` 细粒度并发锁

#### 2.2.1 `get_translation_batch_snapshot` 一致性只读快照与 `_locate_batch_job_id` 列直查
- **源码核实结论**：
  - 全仓全部调用点（`use_cases/queries.py:176,188,203`、`review_content.py:227,1079`、`translation_execution/generation.py:48`、`tests/test_translation_batch_repository.py:236`）均为纯只读快照视图；
  - `app/infrastructure/persistence/mysql/backend.py:100,339-370`：`MysqlPersistenceBackend.connect()` 默认 `autocommit=False`，进入时未发 SQL、退出时 `commit()`，首句开启只读事务无 `1568` 冲突；
  - 遵循仓内 `query_document_jobs`（`mysql/document_jobs.py:265-270`）标准范式，必须显式设置隔离级别，防止 MySQL 服务器默认 `READ COMMITTED` 下 `WITH CONSISTENT SNAPSHOT` 被忽略导致跨表快照不一致。
- **改造方案（`app/infrastructure/persistence/mysql/document_jobs.py:1127-1140,1398-1410`）**：
  1. `get_translation_batch_snapshot` 事务首两句执行：
     ```python
     cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
     cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
     ```
     随后以普通 `SELECT payload FROM document_jobs WHERE job_id = %s` 与 `_list_unlocked(connection, job_id, generation)` 读取一致快照，**零 `FOR UPDATE` 行锁/间隙锁**；
  2. `_locate_batch_job_id` 改为 `SELECT job_id FROM document_job_translation_batches WHERE batch_id = %s`，直接返回 `str(row["job_id"])`；
  3. 同步在 `tests/test_database_job_repository.py::_FakeMysqlCursor` 补齐全部新增 SQL 形状支持；
  4. **保留写序列化契约**：`get_document_job_generation_request`（`L542`）与 `get_document_job_table_value_column_replay` 保持原 `FOR UPDATE` 不动。

#### 2.2.2 上传内容按 `file_id` 细粒度锁池（`app/domains/files/router.py:114,762-778`）
- 已核实 `app/domains/files/service.py:283-367` (`upload_authorized_content`) **不含配额校验**，改按 `file_id` 锁不存在并发配额突破竞态。
- 以引用计数 `_KeyedLockPool`（`_upload_content_locks`）替换全局 `_upload_content_lock`：不同 `file_id` 并发执行、同 `file_id` 严格串行、引用计数归零即 `pop` 零内存泄漏。
- 同步适配 `tests/test_file_upload_async.py:140-206`（原测试直接 patch `_upload_content_lock`），保留同 `file_id` 串行验证并新增不同 `file_id` 并发不互锁验证。

---

### 2.3 R-P1-3：`_write_job()` 锁内二次 SELECT 消除

- **源码核实结论**：`mysql/document_jobs.py:141-162`、`sqlite/document_jobs.py:141-161` 原逻辑为整字典合并 `{**json.loads(existing), **record.model_dump(mode="json")}`，真实私有账本键为 `GENERATION_REQUESTS_ENVELOPE = "_generation_requests_v1"`（`new_generation.py:20`）；全部 11 处锁内调用均为单次写入无同事务二次 `_write_job`；`tests/test_document_job_list_query_v2_writers.py:461` 的测试包装器使用 `**kwargs` 天然兼容新关键字参数。
- **改造方案**：
  - `_write_job(self, connection, record, ..., raw_payload: dict[str, Any] | None = None)`：当调用方传入同事务锁内 `raw_payload` 时，直接执行 `merged = {**raw_payload, **record.model_dump(mode="json")}`（整字典合并、不原地修改 `raw_payload`、绝不做白名单裁剪），零二次 `SELECT payload` 与零重复 `json.loads`；未传时回退原查询兼容其他调用点。
  - MySQL 与 SQLite 双端对称实现。

---

### 2.4 R-P1-1：剩余大对象 OOM 与 S3 连接复用热点收敛

1. **`_register_image_assets_archive` 落盘临时 ZIP 流式注册（`app/domains/document_jobs/execution.py:864-915`）**：
   - 已核实 `app/domains/files/service.py:662-748` 的 `register_generated_content` 已完整支持 `source_path: Path | None = None` 流式哈希与上传；
   - 优先基于 `self.settings.tmp_dir`（配置且存在时，回退系统临时目录）创建 `tempfile.TemporaryDirectory(prefix="md2word-img-archive-")`，逐图写入磁盘 `image_assets.zip` 并调用 `register_generated_content(..., source_path=archive_path)`，消除 `BytesIO` + `buffer.getvalue()` 约 2× 内存尖峰，`with` 退出自动清理。
2. **`preview.py` 流式摘要确认与 `output` 及时释放（`app/domains/document_jobs/preview.py:214-284`）**：
   - 在 `L230` 后提取所需标量（如 `page_count = output.page_count`）并立即 `output = None` 释放整份 PDF + 全页 PNG 内存；
   - **严格限定**仅在 `preview.py:258`（`artifact_evidence`）与 `preview.py:281`（`observe_current_preview`）显式传入 `verify_page_images=False, verify_artifact_digests=True`（已核实返回的 `(verified_records, verified_body)` 结构完全一致，可直接供 `L263` `read_page_quality` 使用）；
   - **严禁触碰 `preview.py:98,142,157`**，避免与 `tests/test_word_preview_historical_replay.py:147,197` 注入的固定签名 stub 冲突。
3. **S3 Client 实例级 fork-safe 缓存 + `StreamingBody.close()`（`app/domains/files/service.py:378-387,1641-1656`）**：
   - 在 `FileUploadService` **实例上**维护带 `threading.Lock` 保护的缓存（不放模块级全局字典，杜绝不同单测用例间跨实例污染），缓存键为 `(os.getpid(), endpoint_url, region_name, aws_access_key_id, sha256(aws_secret_access_key))`（对应 `service.py:1641-1656` 真实使用的 4 个配置字段，含 `pid` 保证 Celery `prefork` 后子进程自动重建）；
   - `read_file_content()` 中 S3 `response["Body"]` 读取用 `try: return body.read() finally: close()` 确保底层连接立即归还连接池。

---

## 3. 风险矩阵与缓解措施

| 风险 | 触发条件 | 缓解措施 |
| :--- | :--- | :--- |
| `is_document_file_protected` LIKE 跨库语法/转义失败或破坏坏 JSON 契约 | 使用 `ESCAPE '\\'`、未用 `json.dumps`、或命中 `result_file_id` 短路跳过 `json.loads` | 统一单字符 `ESCAPE '!'` + `json.dumps(file_id)`；对所有命中行始终执行 `json.loads` 精确校验 |
| `list_active_or_unsettled_document_jobs` 漏扫 `'pending'` 或已归档未结算 `canceled` | SQL 误删 `'pending'` 或对 `canceled` 错加 `archived = 0` | 严格保留 `(archived = 0 AND status IN ('pending', 'queued', 'running')) OR (status = 'canceled' AND payload LIKE '%pending_settlement%')` 并双测 `recovery.py` 与 `HealthService` |
| 本地存储发布预检被 symlink/双根别名绕过 | 对本地存储也改走 `normalized_object_key` 窄查 | 仅全 S3 走窄查，本地存储保留真实 `.resolve()` 全量路径比对 |
| MySQL `READ COMMITTED` 下只读快照跨表不一致 | 遗漏 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ` | 严格复刻 `query_document_jobs` 的两句前置 SQL 并适配 `_FakeMysqlCursor` |
| 替换 `_upload_content_lock` 破坏 `tests/test_file_upload_async.py` | 旧测试直接 patch `_upload_content_lock` | 同步改造该测试适配锁池并新增不同 `file_id` 并发用例纳入 V1 |
| `preview.py` 改错位置撞坏历史回放 stub 签名 | 修改 `L98/142/157` 传入额外关键字参数 | 严格仅改 `L258` 与 `L281`，`L98/142/157` 保持原签名不动 |

## 4. 回滚与降级策略

- 本批次 **零 DDL、零外部协议变更、零持久化格式变更**，所有优化均局限于查询构造、内存流式、锁粒度与实例级客户端缓存。
- 任一单项若出现预期外表现均可按模块独立回退，无需数据迁移或停机维护。
