# Design — Schema S1：迁移脚本缺列修复、初始化回填解耦与历史基线清零

## 1. 总体架构决策

Schema S1 严格遵循“**结构变更（DDL）与业务数据回填（DML）分离，共享列定义单一真相源**”原则：
1. **RC-1**：让 `scripts/ops/migrate_document_job_state.py` 与 `SqliteDocumentJobRepository` / `MysqlDocumentJobRepository` 共用完整的 `document_jobs` 派生列清单（状态 4 列 + 列表查询 4 列 + 索引 4 列），杜绝 `backfill_document_job_state_if_missing` 写列多于 `_apply_schema` 建列的结构漂移。
2. **RC-2（方案 A）**：将 `mysql/schema.py::initialize_schema()` 严格收敛为 `GET_LOCK` 保护下的纯结构维护与 `schema_migrations` 登记（不再改写 `document_jobs` / `document_files` 业务行）；新增独立、无全局锁、按主键游标分批提交的 MySQL 索引列回填与只读检测引擎，并集成进 `scripts/ops/migrate_mysql_schema.py`。
3. **RC-3 / RC-4 / RC-5**：精准对齐 3 处已过时的测试夹具，使测试断言忠实反映当前生产安全与运行时契约（4B 索引列、4A CSRF 防护、流式 S3 上传、`StageLeaseGuard` 异常收口）。

---

## 2. 分项详细设计

### 2.1 RC-1：`scripts/ops/migrate_document_job_state.py` 补齐 Batch 4B 索引列

#### 问题精确定位
- `scripts/ops/migrate_document_job_state.py:39-40`：
  - 当前 `SCHEMA_COLUMNS = STATE_COLUMNS + tuple(name for name, _ in DOCUMENT_JOB_LIST_QUERY_COLUMNS)`（8 列）。
  - `_apply_schema()`（L103-118）在 SQLite 分支仅查 `(*DOCUMENT_JOB_STATE_COLUMNS, *DOCUMENT_JOB_LIST_QUERY_COLUMNS)`，MySQL 分支查 `MYSQL_SCHEMA_COLUMN_MAINTENANCE`（已含 4B 列），但传入的 `missing` 列表受限于 `SCHEMA_COLUMNS` 导致 4B 4 列永不添加。
- 实际写入方：
  - `sqlite/document_jobs.py:546-553` 与 `mysql/document_jobs.py:561-568` 在 `backfill_document_job_state_if_missing()` 中均执行 `UPDATE document_jobs SET payload = ..., status = ..., archived = ..., mineru_data_id = ..., mineru_batch_id = ..., quality_status = ..., ...`。

#### 修改方案
1. **列清单扩展与顺序不变量**：
   - 从 `app.infrastructure.persistence.sqlite.schema` 引入 `DOCUMENT_JOB_INDEX_COLUMNS`，定义：
     ```python
     INDEX_COLUMNS = tuple(name for name, _ in DOCUMENT_JOB_INDEX_COLUMNS)
     SCHEMA_COLUMNS = (
         STATE_COLUMNS
         + tuple(name for name, _ in DOCUMENT_JOB_LIST_QUERY_COLUMNS)
         + INDEX_COLUMNS
     )
     ```
   - **顺序约束**：必须把 `INDEX_COLUMNS` 追加在 `SCHEMA_COLUMNS` 末尾，保证 `SCHEMA_COLUMNS[0] == "quality_status"`、`SCHEMA_COLUMNS[1] == "review_status"`，完全兼容 `partial_schema=True`、`SCHEMA_COLUMNS[1:]` 切片与 `fail_column="review_status"` 既有契约。
2. **`_apply_schema()` 扩展**：
   - SQLite 分支字典改为 `dict((*DOCUMENT_JOB_STATE_COLUMNS, *DOCUMENT_JOB_LIST_QUERY_COLUMNS, *DOCUMENT_JOB_INDEX_COLUMNS))`；
   - MySQL 分支继续从 `MYSQL_SCHEMA_COLUMN_MAINTENANCE`（L559-562 已定义 4B 列）提取 `table == "document_jobs"` 的列定义，无需重复硬编码。
3. **`_sql_batch()` 与 `_payload_and_differences()` 校验范围**：
   - `_sql_batch()` 同时选出 `STATE_COLUMNS` 与 `INDEX_COLUMNS` 中当前表已存在的列；
   - `_payload_and_differences()` 在校验 `STATE_COLUMNS` 之外，同步比对 `INDEX_COLUMNS` 与 `document_job_index_columns(validated)`；其中 `archived` 必须使用严格类型判断 `isinstance(actual, int) and int(actual) == value`（Python 中 `bool` 是 `int` 子类，兼容 `bool`/`int`，同时防止 `None` 或 `"bad"` 抛 `TypeError`/`ValueError` 误报为 `storage_error`，并杜绝字符串 `"0"` 误判匹配 `0`）。
   - **价值**：若仅执行 `--phase schema` 尚未 `--phase backfill`，`--verify` 会准确检出 `status=''` 等索引列漂移并返回非 0，不会误放行；执行 `--apply` 后 `backfill_document_job_state_if_missing()` 会同时回填状态列与 4B 索引列，`--verify` 必然返回 `0`。
   - **兼容性核查**：`test_verify_detects_column_drift_and_apply_calibrates_even_without_missing_keys`（L266-284）在先跑完完整 `apply` 后仅篡改 `review_status`/`quality_summary_json`，4B 索引列已完全匹配，故 `column_mismatches` 仍精确等于 `["review_status", "quality_summary_json"]`；`test_document_job_list_query_migration.py:194-213` 中移除 `created_at` 的记录经 `DocumentJobRecord.model_validate(updated)` 仍产出合法 4B 索引列，`apply` 后退出码为 `0` 且 `list_*` 投影保持 `None`。
4. **测试桩同步**：
   - `tests/test_document_job_delivery_state_migration.py:115-119` `_MigrationMysqlCursor.execute()` 的 `defaults` 字典补齐：
     `"status": "", "archived": 0, "mineru_data_id": None, "mineru_batch_id": None`。

---

### 2.2 RC-2（方案 A）：解耦 `initialize_schema()` 与显式游标分批回填

#### 架构边界划分

| 层级 / 组件 | 职责 | 锁行为 | 业务数据 DML |
| :--- | :--- | :--- | :--- |
| `mysql/schema.py::initialize_schema()` | 建表、补列、删旧索引、建新索引、`term_rules` 小表维护；由 `register_version` 控制是否同步登记 `schema_migrations` | 持有库级 `GET_LOCK`（短耗时 DDL） | **禁止**对 `document_jobs` / `document_files` 执行任何 `UPDATE`/`INSERT` |
| `mysql/backend.py::MysqlPersistenceBackend.initialize_schema()` | 透传 `register_version: bool = True`，并统一注入按库名隔离的迁移锁名 `mysql_schema_migration_lock_name(database)` | 委托 `schema.initialize_schema()` 持库级锁 | 同上，零业务行 DML |
| `mysql/schema.py::backfill_mysql_index_columns()`（及分表辅助函数） | 对存量 `document_jobs` (`status=''`) 与 `document_files` (`file_type=''`) 执行游标分批回填与只读缺行统计 | **不持 `GET_LOCK`**；每批短事务独立 `commit()` | 仅对哨兵匹配行执行带 CAS 守卫的定向 `UPDATE` |
| `scripts/ops/migrate_mysql_schema.py` | 运维统一入口：默认执行 `DDL (register_version=False) -> 释放锁 -> 分批回填 -> 归零实查后登记版本`；提供 `--schema-only` / `--backfill-only` / `--check-only` / `--verify-backfill` | 仅 DDL 阶段持 `GET_LOCK`；回填与检查阶段无全局锁 | 显式可控、支持 `--batch-size` 与游标续跑 |

#### `app/infrastructure/persistence/mysql/schema.py` 改动细节
1. **清理 `initialize_schema()` 中的业务表回填并解耦版本登记时机（防未回填库被 `verify_schema_version` 误放行）**：
   - 从 `MYSQL_SCHEMA_POST_COLUMN_MAINTENANCE_STATEMENTS`（L537-556）删除第 3 条 `UPDATE document_jobs ... WHERE status = ''`；
   - 删除 `initialize_schema()` L664 对 `_backfill_mysql_document_files_index_columns(cursor)` 的调用，确保 `initialize_schema()` 严格不对 `document_jobs`/`document_files` 执行任何 `UPDATE`/`INSERT`；
   - 给 `initialize_schema(..., register_version: bool = True)` 增加关键字参数（默认 `True`，100% 兼容 `JOBS_MYSQL_AUTO_SCHEMA_INIT=true` 与 `tests/test_mysql_pool_and_schema_gate.py:534-541` 的 `insert_migration < commit < release_lock` 断言）；当 `register_version=False` 时仅执行锁内 DDL 并提交，不写 `schema_migrations`；同步在 `app/infrastructure/persistence/mysql/backend.py::MysqlPersistenceBackend.initialize_schema(..., register_version: bool = True)` 透传该参数，确保 `migrate_mysql_schema.py` 继续经 `backend.initialize_schema()` 复用按库名隔离的 `mysql_schema_migration_lock_name(self.config.database)`；
   - 新增两个幂等辅助函数：
     - `record_schema_version(connection, *, version: str = MYSQL_SCHEMA_VERSION) -> None`：在回填归零后幂等写入 `schema_migrations` 并提交；
     - `verify_index_columns_exist(connection) -> None`：只读查询 `INFORMATION_SCHEMA.COLUMNS`，验证 `document_jobs` 4 个索引列与 `document_files` 3 个索引列均已存在，缺失时抛出可读中文 `RuntimeError`。
   - 更新 `initialize_schema()` docstring，明确标注 `document_jobs`/`document_files` 索引列历史回填由 `scripts/ops/migrate_mysql_schema.py` 显式游标分批执行。
2. **新增游标分批回填、PAD SPACE 严检与专用脱敏异常**：
   - 新增专用脱敏异常 `MysqlIndexBackfillError(RuntimeError)`，固定携带结构化字段 `table`、`failed_id`、`reason`、`last_job_id`、`last_file_id`、`committed_batches`、`updated_rows`（错误消息绝不回显原始 `payload` 或数据库凭据），供 `migrate_mysql_schema.py` 在文本与 `--json` 错误输出中完整呈现断点游标；
   - 为 `document_jobs` 与 `document_files` 提取纯投影计算与边界校验辅助函数（复用 `normalize_document_file_object_key`、`MAX_INDEXED_OBJECT_KEY_LENGTH` 及领域枚举定义）：
     - `_extract_document_job_index_values(job_id: str, raw_payload: Any) -> tuple[str, int, str | None, str | None]`：
       - 解析 JSON 并校验为 `dict`；损坏 JSON 或非 `dict` 立即 fail-fast（**绝不静默跳过**）；
       - `status`：`None` 或 `""` 按历史默认映射为 `"pending"`；否则须为非空、无首尾空白（`raw == raw.strip()`，防 MySQL `utf8mb4_unicode_ci` PAD SPACE 下 `'   ' = ''` 引发哨兵死循环）、长度 `<= 32` 且属于合法 `DocumentJobStatus` 的 `str`；
       - `archived_at`：`None` → `0`，非空 `str` → `1`；若为 `""` 或非 `str` 显式 fail-fast；
       - `mineru_data_id`、`mineru_batch_id`：须为 `None` 或长度 `<= 128` 的 `str`。
     - `_extract_document_file_index_values(file_id: str, raw_payload: Any) -> tuple[str | None, str, str]`：
       - 解析 JSON 并校验为 `dict`；
       - `file_type`：须为非空、无首尾空白（防 PAD SPACE 哨兵自激）、长度 `<= 64` 且属于合法 `DocumentFileType` 的 `str`；
       - `job_id`：须为 `None` 或长度 `<= 128` 的 `str`；
       - `object_key`：须为 `None` 或 `str`，经 `normalize_document_file_object_key` 后长度不得超过 `MAX_INDEXED_OBJECT_KEY_LENGTH` (768)。
   - **索引感知游标分页、探针判空与 CAS 守卫**：
     - **主键游标与排序规则约束**：当初始游标 `after == ""` 时，SQL **省略** `AND job_id > %s` / `AND file_id > %s`（避免漏掉空/空白主键）；续跑时原样透传上一轮 MySQL 返回的游标值。**严禁对主键列包一层 `CAST(job_id AS BINARY)`**（否则令 `PRIMARY` 索引失效并退化为全表 `filesort`；主键在自身 collation 下天然全序）。
     - `document_jobs` 单批查询（强制带前导列 `archived IN (0, 1)` 命中 `idx_document_jobs_archived_status (archived, status)`）：
       ```sql
       SELECT job_id, payload
       FROM document_jobs
       WHERE archived IN (0, 1) AND status = '' [AND job_id > %s]
       ORDER BY job_id
       LIMIT %s
       ```
       每行更新采用 CAS 守卫防止覆盖并发新写：
       ```sql
       UPDATE document_jobs
       SET status = %s, archived = %s, mineru_data_id = %s, mineru_batch_id = %s
       WHERE job_id = %s AND status = ''
       ```
     - `document_files` 覆盖窄索引探针与单批查询：由于 v1 `document_files` 尚无以 `file_type` 为前导列的索引，回填开始前先发窄索引覆盖探针 `SELECT file_id FROM document_files WHERE file_type = '' LIMIT 1`（仅扫二级索引 `idx_document_files_job_id` 而绝不回表触碰 `LONGTEXT payload`；无结果时直接返回 0 行；并在运维文档诚实记录该窄索引扫描特性）；存在待回填行时再按主键游标分页读取：
       ```sql
       SELECT file_id, payload
       FROM document_files
       WHERE file_type = '' [AND file_id > %s]
       ORDER BY file_id
       LIMIT %s
       ```
       每行更新采用 CAS 守卫：
       ```sql
       UPDATE document_files
       SET job_id = %s, file_type = %s, normalized_object_key = %s
       WHERE file_id = %s AND file_type = ''
       ```
     - **事务边界与断点续跑**：
       - 每批在独立短事务内提交（`commit()`），**全程不持 `GET_LOCK`**；
       - 异常时立即 `rollback()` 当前批并抛出 `MysqlIndexBackfillError`，携带失败 ID 与**最后已提交游标**（`last_job_id` / `last_file_id`），绝不越过失败行推进游标；
       - 每批按 `LIMIT batch_size + 1` 精确判定 `has_more`；若因 `--max-batches` 达到批次上限提前结束，返回 `has_more=True` 与最后已提交游标。
     - **并发安全分析**：
       - 若回填期间线上写路径并发更新了某条旧记录，写路径已写入非空真实 `status`/`file_type`，CAS 条件 `AND status = ''` / `AND file_type = ''` 匹配 0 行，绝不覆盖新状态；`StageLeaseGuard` 仅更新 `payload` 列，与回填更新索引列正交互不覆盖。
   - **只读校验函数 `count_unbackfilled_mysql_index_rows(connection) -> dict[str, int]`**：
     - 执行轻量只读计数（`document_jobs` 命中 `idx_document_jobs_archived_status`，`document_files` 走二级覆盖索引计数而不回表读 `payload`）：
       - `SELECT COUNT(*) AS pending_count FROM document_jobs WHERE archived IN (0, 1) AND status = ''`
       - `SELECT COUNT(*) AS pending_count FROM document_files WHERE file_type = ''`
     - 返回 `{"document_jobs": int, "document_files": int}`，供 `--check-only --verify-backfill` 与 `--verify-backfill` 使用。
   - **向后兼容 `_backfill_mysql_document_files_index_columns(cursor)`**：
     - 保留该内部辅助函数名与 4 元组更新参数顺序 `(job_id, file_type, normalized_key, file_id)`（内部复用 `_extract_document_file_index_values`），确保 `tests/test_db_queue_oom_ssrf_batch4b.py:467-496` 零破坏。

#### `scripts/ops/migrate_mysql_schema.py` CLI 契约与完整状态机
1. **显式 CLI 模式状态机（100% 向后兼容既有 `--check-only` / `--lock-timeout` / `--json`）**：

   | 命令行组合 | 运行模式 `mode` | 写操作 | 版本门禁与登记行为 | 退出码约定 |
   | :--- | :--- | :--- | :--- | :--- |
   | 无模式标志（默认） | `migrated`（截断时 `partial`） | 锁内 DDL + 无锁分批回填 + 归零后登记版本 | DDL 传 `register_version=False`；游标结束（`has_more=False`）后**必须实查 `count_unbackfilled_mysql_index_rows()`**，仅当两表均为 `0` 才调 `record_schema_version()`，否则不登记版本并返回 `1` | 全部归零 `0`；`--max-batches` 截断、残留非零或异常 `1` |
   | `--schema-only` | `schema_only` | 仅锁内 DDL（`register_version=False`） | 在 S1（v1 无读开关）下不提前登记 `MYSQL_SCHEMA_VERSION`，提示运维继续执行 `--backfill-only` 解锁版本（**S1→S2 演进说明**：进入 S2 启用读开关与 `v2:backfill_verified` 双里程碑后，由 S2 将 `--schema-only` 显式切换为 `register_version=True` 仅登记 `v2` 并同步更新 S1 对应单测） | 成功 `0`；失败 `1` |
   | `--backfill-only` | `backfilled`（截断时 `partial`） | 无锁分批回填 + 归零后登记版本 | 前置调用 `verify_index_columns_exist()`（不依赖 `schema_migrations` 已有 v1），支持默认模式中断后直接断点续跑；游标结束（`has_more=False`）后同样**必须实查 `count_unbackfilled_mysql_index_rows()`**，仅当两表均为 `0` 才幂等调用 `record_schema_version()`（防止误传 `--after-*` 跳过前序未回填行提前解锁版本），否则不登记版本并返回 `1` | 全部归零 `0`；截断、前序残留非零或异常 `1` |
   | `--check-only` | `check_only` | 严格只读（零 DDL/DML） | 调用 `verify_schema_version()` | 就绪 `0`；未就绪 `1` |
   | `--verify-backfill` 或 `--check-only --verify-backfill` | `verify_backfill` / `check_only` | 严格只读（零 DDL/DML） | 先 `verify_schema_version()`，再 `count_unbackfilled_mysql_index_rows()`；任一表计数 > 0 返回 `1` | 均归零 `0`；有残留或未就绪 `1` |

2. **参数互斥与非法组合校验（统一返回退出码 `2`）**：
   - `--schema-only`、`--backfill-only`、`--check-only` 互相排斥；
   - `--verify-backfill` 仅允许单独使用或与 `--check-only` 组合；与 `--schema-only` 或 `--backfill-only` 同时传入时返回退出码 `2`；
   - 只读模式（`--check-only` / `--verify-backfill`）或 `--schema-only` 禁止传入 `--after-job-id`、`--after-file-id`、`--max-batches`（返回退出码 `2`）；
   - 校验 `1 <= batch_size <= 2000`、`lock_timeout >= 0`、`max_batches >= 1`（若指定），越界返回退出码 `2`；
   - 捕获 `MysqlIndexBackfillError` 时完整呈现 `table`、`failed_id`、`reason`、`last_job_id`、`last_file_id`、`committed_batches`、`updated_rows`（绝不输出 `password` 或原始 `payload`）；
   - **输出流与 `--json` 结构契约**：`--json` 模式下无论 `status` 为 `"ok"`、`"partial"`（`--max-batches` 截断）还是 `"error"`（含 `--verify-backfill` 残留 > 0、`MysqlIndexBackfillError` 或校验失败），均统一向 **`stdout`** 输出完整结构化 JSON（包含 `status`/`mode`/`schema_version`/`host`/`port`/`database`/`ssl_enabled` 以及脱敏 `backfill`/`pending_backfill`/`error` 字段）；非 `--json` 模式下错误保持输出到 `stderr`（兼容 `tests/test_mysql_pool_and_schema_gate.py:626-634`）。
3. **`_FakeMysqlCursor` 兼容性核查**：
   - 必须移除/替换 `tests/test_database_job_repository.py:388-414` 中会劫持单行 CAS `UPDATE` 的旧全表 `update document_jobs set status =` 与无 CAS 校验 `document_files` 分支，改为按主键 + 哨兵（`status == ""` / `file_type == ""`）精确单行更新并维护 `self.rowcount = 1/0`；
   - 补充 `_FakeMysqlCursor` 对带/不带游标的 `SELECT ... LIMIT %s`、覆盖探针 `SELECT file_id ... LIMIT 1`、`SELECT COUNT(*) AS pending_count` 以及 `INFORMATION_SCHEMA.COLUMNS` 查询的模拟。
4. **运维边界说明（`JOBS_MYSQL_AUTO_SCHEMA_INIT=true`）**：
   - 新建空库下 `auto_schema_init=true` 零历史行，默认 `register_version=True` 正常建表并登记版本；
   - 存量生产库规范始终要求 `JOBS_MYSQL_AUTO_SCHEMA_INIT=false` 并通过 `migrate_mysql_schema.py` 升级；将此约束同步写入 `.trellis/spec/backend/database-guidelines.md`。

---

### 2.3 RC-3 / RC-4 / RC-5 历史测试夹具精准对齐

1. **RC-3（`tests/test_document_job_delivery_state.py:397-420`）**：
   - `test_sqlite_bootstrap_adds_only_missing_columns_to_real_legacy_table` 的期望列集合补入 `status`, `archived`, `mineru_data_id`, `mineru_batch_id`（可从 `DOCUMENT_JOB_INDEX_COLUMNS` 组合或显式列举）；
   - 增加断言验证 SQLite 旧表自动补列后 `row["status"] == "pending"`（与无参 `_job()` 默认值一致）、`row["archived"] == 0`、`row["mineru_data_id"] is None`、`row["mineru_batch_id"] is None`，且 `row["payload"]`、`created_at`、`updated_at` 原值未被改写。
2. **RC-4（`tests/test_s3_file_upload.py`）**：
   - **未认证 `401` 与 CSRF `403` 断言（L68-70）**：
     - 保留 `self.client`（已登录并携带 HttpOnly Access + CSRF Cookie；`build_test_runtime` 默认 `app_env="dev"` 非 `Secure` Cookie）用于认证操作；
     - 在 `setUp` 准备独立无 Cookie 的 `TestClient`（或在不重入 `self.app` lifespan 的前提下构造无 Cookie 客户端）向 `payload["upload_url"]` 发起无 `Authorization` 的 `PUT`，断言返回 `401`；
     - **必须在 L70 `other_headers = build_auth_header(self.client, username="operator2", ...)` 覆写 `self.client.cookies` 之前**，新增显式安全断言：在已登录 `self.client` 上仅凭登录 Cookie 且不带 `Authorization` 与 CSRF Header 发起 HTTPS `PUT`，断言返回 `403`（`error_code == "csrf_failed"`），证实 Batch 4A CSRF 防线零削弱。
   - **流式 `Body` 断言（L93-99, L142-155）**：
     - 提取小型流式捕获 callable 作为 `self.s3.put_object.side_effect`（支持按需返回 ETag 或在读完流后抛出 `ClientError(412)`），在回调内同步断言 `hasattr(Body, "read") and not isinstance(Body, (bytes, bytearray))` 并立即执行 `Body.read()` 记录字节（防止句柄在 `with source_path.open("rb")` 退出后关闭）；
     - 同时覆盖正常上传（L93-99）与 `PreconditionFailed` 412 分支（L142-155，每轮 `subTest` 清空捕获列表），精确校验 `Bucket`/`Key`/`ContentType`/`IfNoneMatch` 与完整上传字节。
3. **RC-5（`tests/test_worker_streaming_and_temp_cleanup.py:276-301`）**：
   - 对齐 `execution.py:719-728` → `_failure_policy.py:71-90` 安全脱敏策略（任意非 `SAFE_MESSAGE_ERRORS` 异常原文绝不写入任务记录），将 L298-299 从 `with self.assertRaisesRegex(RuntimeError, ...)` 更新为检查 `_convert_and_save_document_ir` 返回的 `DocumentJobRecord`：
     - `failed_job.status == "failed"`、`failed_job.stage == "failed"`、`failed_job.failed_stage == "ir_converting"`；
     - `failed_job.error_code == "document_ir_failed"`；
     - `failed_job.error_message == "Worker 执行失败（RuntimeError），详见事件 trace_id。"`，且 `"止步于 convert_zip" not in (failed_job.error_message or "")`；
     - 持久化层中任务已落盘为 `failed` 且 `stage_lease is None`；
     - 继续严格断言 `observed_zip_bytes == [raw_zip_bytes]`、`ir_export_spy.assert_called_once()` 以及 `read_file_content` 未被调用。

---

## 3. 风险矩阵与回滚设计

| 风险项 | 触发条件 | 影响 | 缓解与兜底 |
| :--- | :--- | :--- | :--- |
| 存量库跑默认模式回填中断或仅跑 `--schema-only` 后启动应用 | 未回填完却提前登记了 `MYSQL_SCHEMA_VERSION` | `verify_schema_version()` 误放行导致漏任务/漏文件 | `migrate_mysql_schema.py` 在 S1 默认模式与 `--schema-only` 均传 `register_version=False`，仅当两表归零且 `has_more=False` 后才调 `record_schema_version()`；`--backfill-only` 前置校验列存在支持断点续跑解锁版本 |
| 历史脏数据 `payload` 含纯空白串（PAD SPACE）、空 `file_type`、超长字段或损坏 JSON | MySQL `utf8mb4_unicode_ci` 下 `'   ' = ''` 为真或坏行 | 哨兵死循环、模糊 DB 截断错或静默跳过坏数据 | 解析器严格校验非空/无首尾空白/合法枚举/列长上限并抛 `MysqlIndexBackfillError`，CLI 完整输出失败 ID 与最后已提交游标（零 payload 泄露） |
| 分批回填并发覆盖线上新写入 | 回填扫描后、更新前业务写入了该行 | 状态/索引列回退到旧值 | 更新语句强制带 CAS 条件 `AND status = ''` / `AND file_type = ''`，命中并发新写时 0 行受影响 |
| `migrate_document_job_state.py` 列序变动破坏既有切片断言 | 4B 列插入到 `SCHEMA_COLUMNS` 前部 | `partial_schema=True` / `SCHEMA_COLUMNS[1:]` 语义偏移 | 严格追加在 `SCHEMA_COLUMNS` 末尾，并保持 `quality_status`、`review_status` 顺序不变 |
| 回滚需求 | S1 上线后需回退代码 | 需保证数据库无破坏性变更 | S1 **零新表、零新列、零删列、零版本号变更**；代码回退完全前向/后向兼容，已回填的 4B 索引列值本身就是合法目标值 |
