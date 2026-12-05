# Design — Schema S2：高频热路径纯索引化 DDL 升级与四阶段平滑迁移

## 1. 总体架构与四阶段在线演进策略

Schema S2 面向**生产不停机、可多实例滚动发布、可随时安全回滚**的在线 DDL 升级。为避免单步直接切读引发“新列刚建好但存量未回填完毕”或“滚动发布期间旧实例未双写”的漏读事故，S2 采用严格的四阶段状态机与双里程碑机制：

```mermaid
flowchart LR
    P1["Phase 1: Expand\n仅加表/加列/加索引\n(MYSQL_SCHEMA_VERSION=v2)"] --> P2["Phase 2: Dual-Write\n新代码上线原子双写\n读开关关闭(兼容旧读)"]
    P2 --> P3["Phase 3: Backfill & Verify\nmigrate_mysql_schema --backfill-only\n+ --check-only --verify-backfill\n写入 v2:backfill_verified"]
    P3 --> P4["Phase 4: Switch & Gate\n开启切读开关\n真实 MySQL 8.4 EXPLAIN 与并发门禁"]
```

### 1.1 版本、里程碑与防绕过门禁契约
- `MYSQL_SCHEMA_VERSION`：由 `"2026.12.05-v1"` 升级为 S2 目标结构版本（例如 `"2026.12.06-v2"`，以实施日为准）。**严禁删除 `schema_migrations` 中已有的旧 `v1` 版本记录**，确保滚动升级窗口与紧急回滚后的 v1 实例仍能通过 `verify_schema_version()`。
- `MYSQL_SCHEMA_BACKFILL_VERSION`：`f"{MYSQL_SCHEMA_VERSION}:backfill_verified"`（登记在同一 `schema_migrations` 表中，无需新增元数据表）。
- **切读控制开关（Fail-Safe 默认）**：`Settings.jobs_mysql_indexed_reads_v2_enabled: bool = False`（环境变量 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED`），并在 `app/core/startup_guard.py::build_sanitized_startup_config_summary` 暴露该脱敏状态位：
  - Phase 1（Expand）：存量库 Runbook **强制执行 `migrate_mysql_schema.py --schema-only`**（仅建表/加列/建索引并登记 `v2` 结构版本，**绝不在旧 v1 实例仍在线时跑默认模式或写 `v2:backfill_verified`**；相较 S1 下 `--schema-only` 传 `register_version=False`，S2 因已引入读开关与 `v2:backfill_verified` 双里程碑而将其演进为 `register_version=True` 仅登记 `v2`）；
  - Phase 2（Dual-Write）：全量 API 与 Celery Worker 升级至双写版本，保持 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=false`（默认即安全，漏配环境变量也不会误切读）；
  - Phase 3（Backfill & Verify）：确认全部旧 v1 实例下线后执行 `--backfill-only`；**`v2:backfill_verified` 仅允许在无 `--after-*` 起点偏移、无 `--max-batches` 截断、且紧接着完成全表只读零漂移校验后才写入**；
  - Phase 4（Switch）：显式设置 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true` 切读；
  - **封堵 Celery Worker (`initialize=False`) 门禁绕过（同时避免迁移脚本与离线单测自爆）**：
    - `MysqlPersistenceConfig.indexed_reads_v2_enabled: bool = False`（与 `Settings` 一致）；
    - `MysqlPersistenceBackend.__init__` 新增显式参数 `verify_indexed_reads_gate: bool = False`：仅当 `initialize=True`（沿用既有启动门禁）**或** `verify_indexed_reads_gate=True and not config.auto_schema_init and config.indexed_reads_v2_enabled` 时执行只读 `verify_schema_version(..., require_backfill_verified=True)`；
    - 仅在 `app/infrastructure/persistence/factory.py::build_persistence_adapters()`（API 与 Celery Worker 共同唯一运行时装配入口）中向 `MysqlPersistenceBackend` 传入 `verify_indexed_reads_gate=True`——API（`initialize=True`）与 Celery Worker（`build_runtime(initialize=False)`）双双强制受门禁保护，而直接构造 `initialize=False` 的单元测试不受误伤；
    - `scripts/ops/migrate_mysql_schema.py::_build_mysql_config()` 显式固定 `auto_schema_init=False, indexed_reads_v2_enabled=False`，且将 `MysqlPersistenceBackend(...)` 构造移入 `try:` 块内，彻底杜绝运维容器已设 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true` 时迁移脚本自我阻塞；
    - 本地开发若对存量库同时开启 `auto_schema_init=True` 与 `indexed_reads_v2_enabled=True`，文档明确提示须先执行 `migrate_mysql_schema.py --backfill-only`。
- **SQLite 与 File 后端**：SQLite 为单机本地存储，在 `sqlite/schema.py::initialize_schema()` 中一次性完成建表/加列/小表幂等回填（保留对既有空 `{}` legacy payload 测试夹具宽容）/建索引，直接启用新索引查询；File 后端保持接口签名与返回值 100% 契约等价。

---

## 2. 三组 DDL 详细设计

### 2.1 DDL-1：发布保护文件关系表 `document_job_publication_protected_files`

#### 表结构（MySQL & SQLite 对称）
- **MySQL**（追加至 `MYSQL_SCHEMA_STATEMENTS`）：
  ```sql
  CREATE TABLE IF NOT EXISTS document_job_publication_protected_files (
      file_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
      publication_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
      PRIMARY KEY (file_id, publication_id),
      KEY idx_pub_protected_files_publication_id (publication_id)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
  ```
- **SQLite**（追加至 `SQLITE_SCHEMA_STATEMENTS`）：
  ```sql
  CREATE TABLE IF NOT EXISTS document_job_publication_protected_files (
      file_id TEXT NOT NULL,
      publication_id TEXT NOT NULL,
      PRIMARY KEY (file_id, publication_id)
  )
  ```
  ```sql
  CREATE INDEX IF NOT EXISTS idx_pub_protected_files_publication_id
  ON document_job_publication_protected_files (publication_id)
  ```
- **主键与 Collation 约束**：
  - 复合主键 `(file_id, publication_id)` 令 `WHERE file_id = %s LIMIT 1` 与 `WHERE file_id IN (...)` 直接走 InnoDB 聚簇主键索引（零回表、纯 B-Tree 前缀范围查）；
  - 两列显式指定 `CHARACTER SET utf8mb4 COLLATE utf8mb4_bin`，与 SQLite/File 大小写敏感精确匹配语义 100% 一致，杜绝 `_ci` collation 引发的大小写假阳性与主键碰撞丢行；
  - **跨表 Collation 铁律**：严禁将 `document_job_publication_protected_files` 与默认 `_ci` 表直接 `JOIN` / `NOT EXISTS`（避免 MySQL `1267 Illegal mix of collations` 或索引失效）；所有跨表核验与计数均通过分批 `IN (...)` 独立查询完成；
  - 二级索引 `idx_pub_protected_files_publication_id (publication_id)` 支撑回填校验与按 `publication_id` 反查审计；
  - `document_job_publications.protected_file_ids`（`LONGTEXT`）全程保留不删，继续作为不可变发布记录的 JSON 审计副本与回滚数据源。

#### 写路径（Dual-Write，严禁 `INSERT IGNORE`）
- `MysqlDocumentJobRepository._insert_publication()`（`mysql/document_jobs.py:758`）与 `SqliteDocumentJobRepository._insert_publication()`（`sqlite/document_jobs.py:732`）：
  - 在同一事务内插入 `document_job_publications` 后，遍历 `dict.fromkeys(record.protected_file_ids)`，**写入前显式校验 `0 < len(file_id) <= 128` 与 `0 < len(record.id) <= 128`**（越界立即抛 `ValueError` 回滚），随后批量执行幂等写入（**严禁使用 `INSERT IGNORE` / `INSERT OR IGNORE`**，避免将超长截断 `1406` 或 `NOT NULL` 违约静默降级为 Warning 导致丢保护）：
    - MySQL: `INSERT INTO document_job_publication_protected_files (file_id, publication_id) VALUES (%s, %s) ON DUPLICATE KEY UPDATE file_id = file_id`（`executemany`，兼容 MySQL 8.4 无弃用告警）
    - SQLite: `INSERT INTO document_job_publication_protected_files (file_id, publication_id) VALUES (?, ?) ON CONFLICT(file_id, publication_id) DO NOTHING`（`executemany`）
  - 与发布主表、任务状态更新、审计日志共享同一数据库事务，异常自动整事务回滚，不存在半写入。

#### 读路径（Switch 后）
- 涉及 4 处实现对称更新：
  - `MysqlDocumentFileRepository._is_protected` / `list_protected_file_ids`（`mysql/files.py:80-119`）
  - `MysqlDocumentJobRepository.is_document_file_protected`（`mysql/document_jobs.py:682-693`）
  - `SqliteDocumentFileRepository._is_protected` / `list_protected_file_ids`（`sqlite/files.py:74-110`）
  - `SqliteDocumentJobRepository.is_document_file_protected`（`sqlite/document_jobs.py:664-675`）
- **单条查询**：
  ```sql
  SELECT 1 AS protected
  FROM document_job_publication_protected_files
  WHERE file_id = %s
  LIMIT 1
  ```
- **批量查询**（每批上限维持 **`100`** 个去重 `file_id`，严格小于 MySQL 8.4 默认 `eq_range_index_dive_limit = 200`，确保优化器始终走精确 Index Dive）：
  ```sql
  SELECT DISTINCT file_id
  FROM document_job_publication_protected_files
  WHERE file_id IN (%s, ...)
  ```
- **关于损坏 `protected_file_ids = "{broken"` 契约演进与 3 处高影响测试夹具同步清单**：
  - 原测试向 `document_job_publications.protected_file_ids` 写入 `"{broken"` 并断言 `is_document_file_protected()` 抛 `JSONDecodeError` 且触发连接回滚；
  - **架构取舍**：切读到关系表后，读路径不再反序列化 `protected_file_ids` JSON（这正是消除 `O(P)` 解析的根本目的）。因此：
    1. **双写未切读阶段（`indexed_reads_v2=False`）**：读路径仍走旧逻辑，原 `JSONDecodeError` 契约保持不变；
    2. **切读后（`indexed_reads_v2=True`）**：`protected_file_ids` JSON 合法性防线前移至 **写入口（`PublicationRecord` 模型校验 + 事务内原子双写）** 与 **`migrate_mysql_schema.py` 回填/校验门禁**（遇 `"{broken"` 必抛 `JSONDecodeError` 阻断回填并拒绝写入 `backfill_verified`）；
    3. **3 处必改测试夹具清单（缺一即在切读后大面积失败）**：
       - `tests/test_hotpath_scan_lock_oom_batch3b.py:140-197, 485-586`：`_insert_raw_publication_sqlite` / `_insert_raw_publication_fake_mysql` 同步写入 `document_job_publication_protected_files`，并将保护测试拆分为 `indexed_reads_v2=False`（验证旧读 `"{broken"` 抛 `JSONDecodeError`）与 `indexed_reads_v2=True`（验证纯索引读 + 迁移校验阻断 `"{broken"`）双态覆盖；
       - `tests/test_document_file_read_session_mysql.py:46-58, 82-119`：`setUpClass` 补建 `document_job_publication_protected_files` 表、`setUp` 同步清理该表；外部提交可见性测试同时写入发布主表与映射表；异常回滚测试演进为验证保护查询阶段 SQL/响应异常触发 `rollback` 并关闭连接；
       - `tests/test_document_file_read_session.py:22-36, 57-89, 194-214`：`ReadConnection` 按 SQL 区分 `document_files` 与 `document_job_publication_protected_files` 返回值（避免切读 `SELECT 1` 后 `fetchone`/`fetchall` 恒返非空导致 L57/L194 误判 `True` 失败），同步保留逐操作提交、并发隔离与异常回滚断言。

---

### 2.2 DDL-2：`document_files` 索引列（`status`、`size_bytes`、`expires_at_utc_us`、`has_deletion_claim`）

#### 列与索引结构（MySQL & SQLite 对称）
- **新增列（4 列）**：
  - MySQL（`MYSQL_SCHEMA_STATEMENTS` + `MYSQL_SCHEMA_COLUMN_MAINTENANCE`）：
    - `status VARCHAR(32) NOT NULL DEFAULT ''`（未回填哨兵 `''`，合法枚举为 `pending_upload` / `uploaded` / `expired` / `deleted`）
    - `size_bytes BIGINT NOT NULL DEFAULT 0`
    - `expires_at_utc_us BIGINT NULL`
    - `has_deletion_claim TINYINT(1) NOT NULL DEFAULT 0`（1 字节布尔列，`int(record.deletion_claim is not None)`，用于让 `retention.py::build_plan()` 在 0 `payload` 读取下精确统计 `files_with_expires_at`）
  - SQLite（`SQLITE_SCHEMA_STATEMENTS` + `DOCUMENT_FILE_INDEX_COLUMNS`）：
    - `status TEXT NOT NULL DEFAULT ''`
    - `size_bytes INTEGER NOT NULL DEFAULT 0`
    - `expires_at_utc_us INTEGER NULL`
    - `has_deletion_claim INTEGER NOT NULL DEFAULT 0`
- **新增索引**（`MYSQL_SCHEMA_INDEX_MAINTENANCE` & `SQLITE_POST_COLUMN_INDEX_STATEMENTS`）：
  - `idx_document_files_status_size` ON `document_files (status, size_bytes)`
  - `idx_document_files_status_expires` ON `document_files (status, has_deletion_claim, expires_at_utc_us, file_id)`
- **MySQL 8.4 在线 DDL 与超时评估**：
  - 4 个新增列均有静态默认值或 `NULL`，在 InnoDB MySQL 8.4 上 `ALTER TABLE ... ADD COLUMN` 支持 `ALGORITHM=INSTANT`（毫秒级元数据变更）；
  - 2 个二级索引支持 `ALGORITHM=INPLACE, LOCK=NONE`（不阻塞线上 DML 读写）；但百万级大表构建二级索引可能超过 `migrate_mysql_schema.py` 默认 30s 读超时，须新增 `--ddl-timeout`（默认 `600` 秒）覆盖 DDL 阶段连接 `read_timeout_seconds`/`write_timeout_seconds`。

#### 时区安全投影规范（`expires_at_utc_us`）与 SQL 列序约束
- 在 `app/domains/files/result_registration.py` 中新增共享纯函数：
  ```python
  _UTC_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

  def normalize_expires_at_utc_us(value: datetime | str | None) -> int | None:
      """将到期时间无精度损失地规范化为 UTC epoch 微秒整数；naive 视作 UTC。"""
      if value is None:
          return None
      if isinstance(value, str):
          raw = value.strip()
          if raw.endswith(("Z", "z")):
              raw = f"{raw[:-1]}+00:00"
          dt = datetime.fromisoformat(raw)
      else:
          dt = value
      if dt.tzinfo is None:
          dt = dt.replace(tzinfo=timezone.utc)
      else:
          dt = dt.astimezone(timezone.utc)
      return (dt - _UTC_EPOCH) // timedelta(microseconds=1)
  ```
- **为什么用整数微秒而非 ISO 字符串**：
  1. 严格使用 `timedelta` 整数整除，零浮点舍入误差；
  2. 彻底消除 `Z`/`z` vs `+00:00` vs `+08:00`、带微秒 vs 不带微秒的字典序错乱风险；
  3. 与 `retention.py::_normalize_datetime()` 及 `result_registration.py::review_source_descriptor()` 的 naive-as-UTC 语义 100% 对齐；
  4. **输出显示保真**：`expires_at_utc_us` 仅用于数据库索引过滤，构造 `DocumentFileRetentionCandidate.expires_at` 与 `reason` 时仍由 `self._normalize_datetime(record.expires_at)` 格式化，完整保留原时区偏移显示。
- 扩展 `document_file_index_columns(record)` 返回 **7 元组**：
  `(record.job_id, record.file_type, normalized_key, record.status, int(record.size_bytes), normalize_expires_at_utc_us(record.expires_at), int(record.deletion_claim is not None))`。
- **SQL 列序铁律**：MySQL/SQLite `_write_file()` 的 `INSERT`/`UPDATE` 语句中，新增 4 列必须紧跟原索引列（`normalized_object_key` 之后），**排在 `review_query_json` / `review_descriptor_key` / `review_receipt_key` 之前**，确保不破坏 `tests/test_document_job_list_query_v2_writers.py:319-329` 的尾部负切片断言。

#### 读路径切换（Switch 后）
1. **`sum_active_document_file_bytes()`**：
   - 使用覆盖索引 `idx_document_files_status_size (status, size_bytes)`：
     ```sql
     SELECT COALESCE(SUM(CASE WHEN size_bytes > 0 THEN size_bytes ELSE 0 END), 0) AS total_bytes
     FROM document_files
     WHERE status IN ('pending_upload', 'uploaded', 'expired')
     ```
   - **枚举闭合防线**：已核实 `DocumentFileRecord.status`（`models.py:34`）为严格闭合的 4 值 `Literal`，在 `app/domains/files/models.py` 导出共享常量 `ACTIVE_DOCUMENT_FILE_STATUSES = ("pending_upload", "uploaded", "expired")` 并加单元测试锁死 `set(ACTIVE_DOCUMENT_FILE_STATUSES) | {"deleted"} == set(get_args(DocumentFileStatus))`。采用 `IN (...)` 让 MySQL 在大量历史 `deleted` 记录存在时稳定走 `range` 覆盖索引扫描跳过已删行。
2. **`retention.py::build_plan()` / `mark_expired()`（0 未到期回表 + 严格保序）**：
   - 现状分析：`service.py:237,732,826` 默认给几乎全部源 PDF 与生成件设置 90 天 `expires_at`；`retention.py:93-107` 统计的 `files_with_expires_at` 口径为“非 `deleted`、未受保护、`deletion_claim is None` 且 `expires_at is not None`”，且 `candidates` 原序按 `(record.created_at, record.id)` 升序；
   - 为 `DocumentFileRepositoryProtocol` 增加两个轻量索引端口（MySQL/SQLite/File 三端对称实现；服务层仅在 `use_batch_protected_lookup(self.repository)` 且端口可用时启用，对自定义测试桩保留原全量回退）：
     - `summarize_document_file_retention_counts() -> dict[str, int]`（**全部三步包裹在同一只读一致快照内**：MySQL 显式 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ` + `START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY`；SQLite 在 `BEGIN` 事务内，消除并发发布/删除引发的计数撕裂）：
       1. `SELECT status, COUNT(*) AS cnt FROM document_files GROUP BY status` 走覆盖索引 `idx_document_files_status_size` 算 `files_seen` 与 `already_deleted_files`；
       2. `SELECT COUNT(*) AS cnt FROM document_files WHERE status IN ('pending_upload', 'uploaded', 'expired') AND has_deletion_claim = 0 AND expires_at_utc_us IS NOT NULL` 走覆盖索引 `idx_document_files_status_expires` 得到总可到期数；
       3. 按 `file_id` 游标分批（每批 `500`，降低大保护集合 RTT）读取映射表 `SELECT DISTINCT file_id FROM document_job_publication_protected_files`，在 `document_files` 上仅查询主键列 `SELECT file_id FROM document_files WHERE file_id IN (...) AND status IN ('pending_upload', 'uploaded', 'expired') AND has_deletion_claim = 0 AND expires_at_utc_us IS NOT NULL`（0 `payload` 读取，无跨 `_bin`/`_ci` collation `JOIN`），并在 Python 侧精确大小写比对 `sum(1 for row in rows if row["file_id"] in batch_set)` 累加扣除数（彻底消除 `_bin`→`_ci` 大小写重复扣除或与 `list_protected_file_ids` 自相矛盾），两者相减精确得出 `files_with_expires_at`。诚实记录该步骤复杂度为 `O(N_protected)`（零 `payload` 读与反序列化；若未来受保护集合升至百万级，可演进为独立物化标记列）。
     - `list_expired_document_file_candidates(*, now_utc_us: int) -> list[DocumentFileRecord]`：
       - 仅回表加载已到期候选行：
         ```sql
         SELECT payload
         FROM document_files
         WHERE status IN ('pending_upload', 'uploaded', 'expired')
           AND has_deletion_claim = 0
           AND expires_at_utc_us IS NOT NULL
           AND expires_at_utc_us <= %s
         ```
         （SQL **不写 `ORDER BY created_at`**，防止优化器放弃 `idx_document_files_status_expires` 转走 `idx_document_files_created_at` 全表扫）；
       - 在 `build_plan()` 中对这极少数已到期候选调用一次 `list_protected_file_ids`（兼保 `test_hotpath_scan_lock_oom_batch3b.py:613-618` 断言），并在 **Python 侧按 `(record.created_at, record.id)` 升序排序**，输出与原逻辑 100% 数值及顺序等价的 `totals` 与 `candidates`（且 `expires_at`/`reason` 继续取 `self._normalize_datetime(record.expires_at)` 保持原时区显示）。

---

### 2.3 DDL-3：`document_jobs` 索引列（`source_file_id`、`cancellation_settlement_state`）

#### 列与索引结构（MySQL & SQLite 对称）
- **新增列**：
  - MySQL（`MYSQL_SCHEMA_STATEMENTS` + `MYSQL_SCHEMA_COLUMN_MAINTENANCE`）：
    - `source_file_id VARCHAR(128) NULL`
    - `cancellation_settlement_state VARCHAR(32) NULL`
  - SQLite（`SQLITE_SCHEMA_STATEMENTS` + `DOCUMENT_JOB_INDEX_COLUMNS`）：
    - `source_file_id TEXT NULL`
    - `cancellation_settlement_state TEXT NULL`
- **新增索引**（`MYSQL_SCHEMA_INDEX_MAINTENANCE` & `SQLITE_POST_COLUMN_INDEX_STATEMENTS`）：
  - `idx_document_jobs_source_file_id` ON `document_jobs (source_file_id, job_id)`
  - `idx_document_jobs_cancel_settlement` ON `document_jobs (status, cancellation_settlement_state, created_at, job_id)`
- **共享投影 owner 扩展**：
  - `app/domains/document_jobs/delivery_state.py::document_job_index_columns(job)` 扩展为 6 元组：
    ```python
    (
        job.status,
        int(job.archived_at is not None),
        job.mineru_data_id,
        job.mineru_batch_id,
        job.source_file_id,
        job.cancellation_settlement.state if job.cancellation_settlement is not None else None,
    )
    ```
- **所有写路径与迁移工具同步清单（防 RC-1 重演）与列序约束**：
  - `app/infrastructure/persistence/mysql/document_jobs.py`：`create_document_job`、`_write_job`、`backfill_document_job_state_if_missing`（新增 2 列紧跟原 4 个索引列、**排在 `quality_status` 与 `list_query_json` 之前**，不破坏 `test_document_job_list_query_v2_writers.py:307-346` 负切片断言）
  - `app/infrastructure/persistence/sqlite/document_jobs.py`：同上 3 处对称
  - **`scripts/ops/migrate_document_job_state.py`**：通过共享 `DOCUMENT_JOB_INDEX_COLUMNS` 自动继承新列，确保 Migration A 在 S2 后继续全列自洽！

#### 读路径切换（Switch 后）
1. **`find_shared_document_file_ids(files, *, exclude_job_id)` Step B**：
   - 替换 `payload LIKE %s ESCAPE '!'` 为分批（每批 `100` 个去重 `file_id`）索引查询：
     ```sql
     SELECT payload
     FROM document_jobs
     WHERE source_file_id IN (%s, ...) AND job_id != %s
     ```
   - 稳定命中 `idx_document_jobs_source_file_id (source_file_id, job_id)`，应用侧继续过滤 `other_job.effective_deletion_state != "deleted"`，行为与原契约 100% 等价。
2. **`list_active_or_unsettled_document_jobs()`（显式一致读快照双查 + UTC 统一排序）**：
   - **拆分为两条确定性命中各自复合索引的独立 `SELECT`**（避免跨不同索引的 `OR` 触发 MySQL 优化器退化为 `ALL` 或不稳定的 `index_merge`）：
     - **强制一致读事务快照**：MySQL 端复用 `mysql/document_jobs.py:339-340` 范式，显式执行 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ` + `START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY`（防止运行在 `READ COMMITTED` 的实例两查询跨时刻撕裂）；SQLite 端在显式 `BEGIN` 只读事务内顺序执行两条查询；
     - 查询 A（命中 `idx_document_jobs_archived_status (archived, status)`）：
       ```sql
       SELECT job_id, created_at, payload
       FROM document_jobs
       WHERE archived = 0 AND status IN ('pending', 'queued', 'running')
       ```
     - 查询 B（命中 `idx_document_jobs_cancel_settlement (status, cancellation_settlement_state, created_at, job_id)`）：
       ```sql
       SELECT job_id, created_at, payload
       FROM document_jobs
       WHERE status = 'canceled' AND cancellation_settlement_state = 'pending_settlement'
       ```
   - 按 `job_id` 去重后反序列化并保留原 Python 精确谓词复核，在 Python 侧统一按 `(to_utc(job.created_at), job.id)` 升序排序（与 `file/document_jobs.py:254` 的 `datetime` 排序口径严格对齐，消除混合时间字符串偏移导致的排序分歧）。

---

## 3. 存量数据分批回填与只读零漂移校验（复用 S1 框架）

在 S1 建立的 `scripts/ops/migrate_mysql_schema.py` 分批游标引擎上，S2 增加 3 组显式游标回填与校验（同时增加 `--ddl-timeout` 参数默认 `600` 秒覆盖 DDL 阶段 `read_timeout_seconds`/`write_timeout_seconds`）：

| 目标表 | 回填游标查询（无 `GET_LOCK`，每批独立 commit，初始空游标省略 `>` 条件） | 写入与 CAS / 幂等守卫 | 异常与漂移处理 |
| :--- | :--- | :--- | :--- |
| `document_job_publications` -> `document_job_publication_protected_files` | `SELECT publication_id, protected_file_ids FROM document_job_publications [WHERE publication_id > %s] ORDER BY publication_id LIMIT %s` | 严格 `json.loads(protected_file_ids)` 校验为 `list[str]` 且 `0 < len <= 128`；`INSERT INTO document_job_publication_protected_files (file_id, publication_id) VALUES (%s, %s) ON DUPLICATE KEY UPDATE file_id = file_id` | 损坏 JSON、非字符串列表或超长 ID 立即抛 `MysqlIndexBackfillError` 阻断回填，保留最后已提交 `publication_id` |
| `document_files` | 拆为两段定向扫描（不合并 `OR` 毁索引）：段 A 探针+游标扫 `WHERE status = ''`（命中 `idx_document_files_status_size`）；段 B 覆盖探针+游标扫 `WHERE file_type = ''` | 缺失 `"status"` 键按模型默认归一化为 `"pending_upload"`，仅对显式 `""`/纯空白/非法枚举阻断；计算 7 索引列（含 `has_deletion_claim`）；`UPDATE document_files SET job_id=%s, file_type=%s, normalized_object_key=%s, status=%s, size_bytes=%s, expires_at_utc_us=%s, has_deletion_claim=%s WHERE file_id=%s AND (file_type = '' OR status = '')` | 损坏 JSON / 空 `file_type` / 显式空 `status` / 超长 `object_key` 立即阻断并回滚当批 |
| `document_jobs` | 拆为两段定向索引扫描（避免无过滤全表传 `LONGTEXT payload`）：段 A `WHERE archived IN (0, 1) AND status = ''`；段 B `WHERE source_file_id IS NULL`（因合法 `DocumentJobRecord.source_file_id` 必填，v1 老行统一 `NULL`，100% 覆盖未回填老行且不与合法 `canceled(settlement=None)` 冲突） | 校验 `isinstance(source_file_id, str) and 0 < len(source_file_id) <= 128`；计算 6 索引列；统一 CAS：`UPDATE document_jobs SET status=%s, archived=%s, mineru_data_id=%s, mineru_batch_id=%s, source_file_id=%s, cancellation_settlement_state=%s WHERE job_id=%s AND (status = '' OR source_file_id IS NULL)` | 损坏 JSON、缺失/空 `source_file_id` 或非法字段立即阻断并回滚当批 |

### 两段定向扫描的单游标续跑切换规则（防止段 B 漏扫）
针对 `document_files`（段 A `status=''` → 段 B `file_type=''`）与 `document_jobs`（段 A `archived IN (0,1) AND status=''` → 段 B `source_file_id IS NULL`），无需新增 CLI 参数，统一按以下确定性状态机复用 `--after-file-id` / `--after-job-id`：
1. 进入表回填时，先对段 A 发只读 `LIMIT 1` 探针：
   - **若段 A 非空**：传入的 `--after-*` 仅作用于段 A；当段 A 清零切换进段 B 时，**立即将游标重置为 `""`** 再扫描段 B（若恰好在段 A 末批清零时耗尽 `--max-batches`，输出的 `last_*_id` 必须置为 `""` 并在报告中标注 `next_segment="segment_b"`，防止下一轮续跑漏扫段 B 中主键小于旧游标的行）；
   - **若段 A 探针为空**：传入的 `--after-*` 应用于段 B，并按段 B 游标推进。

### S2 阶段 `scripts/ops/migrate_mysql_schema.py` 模式状态机（承接并演进自 S1）

| 命令行组合 | 运行模式 `mode` | 写操作 | 版本门禁与登记行为 | 退出码约定 |
| :--- | :--- | :--- | :--- | :--- |
| 无模式标志（默认） | `migrated`（截断时 `partial`） | 锁内 DDL（`register_version=False`）→ 无锁三表分批回填 → 全表零漂移校验 → 依次登记 `v2` 与 `v2:backfill_verified` | 承接 S1 安全语义：单命令中断或 `--max-batches` 截断不提前解锁版本（适用于新空库或停写窗口；存量库在线滚动升级必须按 Phase 1 `--schema-only` 分步执行） | 全部归零且零漂移 `0`；截断/漂移/异常 `1` |
| `--schema-only` | `schema_only` | 仅锁内 DDL（`register_version=True`，保留旧 `v1` 行） | **演进自 S1**：仅登记 `v2` 结构版本，**绝不写 `v2:backfill_verified`**，供生产 Phase 1→Phase 2 Dual-Write（读开关默认 `False`）平滑启动；前置要求目标库已完成 S1 零残留 | 成功 `0`；失败 `1` |
| `--backfill-only` | `backfilled`（截断时 `partial`） | 无锁三表分批回填 + 全表零漂移校验 + 里程碑登记 | 前置校验新表与新列均存在；仅当无 `--after-*` 偏移、无 `--max-batches` 截断且紧接着全表零漂移校验通过后，幂等登记 `v2` 与 `v2:backfill_verified` | 全部归零且零漂移 `0`；截断/漂移/异常 `1` |
| `--check-only` / `--verify-backfill` | `check_only` / `verify_backfill` | 严格只读（零 DDL/DML，绝不写 `schema_migrations`） | `--check-only` 校验 `v2`（若附带 `--verify-backfill` 或单独 `--verify-backfill` 则额外执行三表全量零漂移只读校验并核验 `v2:backfill_verified`） | 通过 `0`；未就绪或存在漂移 `1` |

### 只读零漂移校验门禁（`--check-only --verify-backfill`，恒定 `O(batch_size)` 内存）
1. **`document_jobs` 校验**：
   - 走索引计数校验 `WHERE archived IN (0, 1) AND status = ''` 为 `0` 且 `WHERE source_file_id IS NULL` 为 `0`；
   - 按主键游标对**所有** `status = 'canceled'` 行执行**全量**比对，确认 `cancellation_settlement_state` 与 `payload.cancellation_settlement.state` 零漂移；
2. **`document_files` 校验**：
   - 拆分两条只读计数分别核验 `WHERE status = ''`（命中索引）与 `WHERE file_type = ''` 均为 `0`；
3. **`document_job_publications` vs `document_job_publication_protected_files` 双向一致快照校验（防 OOM 与在线并发误报）**：
   - 每批在独立的 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ` + `START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY` 内完成，内存恒定 `O(batch_size)`：
     - **正向核缺漏与非法 JSON**：按 `publication_id` 游标分批读取 `document_job_publications` 的 `(publication_id, protected_file_ids)`，严格 `json.loads` 校验每条 JSON 数组，并在同一快照内查询映射表 `WHERE publication_id IN (...)` 逐条核对集合完全一致；
     - **反向核孤儿**：按 `publication_id` 游标分批读取映射表 `SELECT DISTINCT publication_id FROM document_job_publication_protected_files [WHERE publication_id > %s] ORDER BY publication_id LIMIT %s`，并在同一快照内查主表 `WHERE publication_id IN (...)` 核验零孤儿行；
4. **里程碑写入约束**：
   - 仅当 `--backfill-only`（或新空库默认全流程）满足 **无 `--after-*` 起点偏移、无 `--max-batches` 截断、且紧接着执行完上述全部三项只读零漂移校验均通过（0 错误、0 漂移）** 时，方幂等写入 `v2:backfill_verified`；
   - `--check-only --verify-backfill` 严格只读，绝不写 `schema_migrations`。

---

## 4. 风险矩阵、并发分析与回滚方案

| 风险项 | 触发条件 | 影响 | 缓解措施 |
| :--- | :--- | :--- | :--- |
| Celery Worker（`initialize=False`）绕过启动门禁误切读或 `migrate_mysql_schema.py` 自锁 | 运维未走完 Phase 3 即提前开开关，或容器已配 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true` 下跑迁移脚本 | Worker 读空映射表漏保护，或迁移脚本在 `__init__` 先自爆死锁 | 1) `JOBS_MYSQL_INDEXED_READS_V2_ENABLED` 默认 `False`；2) `MysqlPersistenceBackend.__init__` 增 `verify_indexed_reads_gate: bool = False`，仅由 `factory.py::build_persistence_adapters()`（API + Worker 唯一入口）传 `True`；3) `migrate_mysql_schema.py` 固定 `indexed_reads_v2_enabled=False` 并将 `MysqlPersistenceBackend(...)` 移入 `try:` 内 |
| 滚动发布中旧 v1 实例写新发布，未写映射表 | Phase 1 误跑默认模式提前写 `v2:backfill_verified` 或未全量升级 Dual-Write | 切读后旧实例刚发布的文件漏保护 | Runbook 强约束：存量库 Phase 1 仅跑 `--schema-only`（保留旧 `v1`）；全部 API/Worker 升级 Dual-Write 后才跑无偏移完整 `--backfill-only` + 零漂移校验解锁 `v2:backfill_verified` |
| `document_jobs` 回填覆盖并发取消结算 | 扫描到未回填老行后，双写业务同步将其状态推进 | 回填把新状态覆回旧值 | 统一 CAS `WHERE job_id = %s AND (status = '' OR source_file_id IS NULL)`；双写新行 `status` 非空且 `source_file_id` 非 NULL，永不被覆盖 |
| 在线并发 `publish_document_job` 引发校验误报或百万级校验 OOM | 校验非一致快照或全量加载集合 | 发布阻断或运维脚本 OOM | 映射表校验按 `batch_size` 双向游标且每批包裹在 `REPEATABLE READ` `WITH CONSISTENT SNAPSHOT, READ ONLY` 内，恒定 `O(batch_size)` 内存 |
| 大表在线建 4 个二级索引触发 30s 超时断连 | `migrate_mysql_schema.py` 沿用默认 30s 读超时 | DDL 中断、释放锁异常 | 新增 `--ddl-timeout`（默认 600s）覆盖 DDL 阶段连接读写超时 |
| `expires_at` 时区/格式差异或候选排序偏离 | 历史 payload 混有 `+08:00` / `Z` / `z` / 无微秒 / naive 时间 | 过期误判或 `candidates` 顺序漂移 | `normalize_expires_at_utc_us` 精确 UTC 微秒整数用于过滤；输出沿用 `record.expires_at` 保持原时区显示并在 Python 侧按 `(created_at, id)` 排序 |
| 切读后发现查询计划或边界异常需要紧急回滚 | 生产观测到异常延迟或回归 | 业务风险 | 将 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED` 置回 `false`（或回退至 v1/Dual-Write 版本，`schema_migrations` 保留旧 `v1`）即可秒级切回旧读路径；所有旧列、`payload` 与 `protected_file_ids` 完好无损，零数据丢失 |
| Fake 测试通过但真实 MySQL 8.4 优化器未命中索引 | 统计信息、小表优化或 `IN` 超过 `eq_range_index_dive_limit` | 实际线上仍全表扫描 | 批上限维持 `100`（<200）；真实 MySQL 8.4 注入 300–500 条噪声行 + `ANALYZE TABLE` 断言全部 **6 条** `EXPLAIN`（禁止 `FORCE INDEX`）作为 S2 发布前硬门禁 |
