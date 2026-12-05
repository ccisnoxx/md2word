# Implementation Plan — Schema S2：高频热路径纯索引化 DDL 升级与四阶段平滑迁移

> **前置门禁**：启动本计划前，必须确认 **Schema S1（`12-05-schema-migration-hygiene-baseline-s1`）** 已完成实施、验证并归档，且当前基线 0 失败。

## 1. 分阶段实施路线

### Phase 1 — Schema DDL 定义、版本升级与共享投影 Owner 扩展（Expand 基础）
- **涉及文件**：
  - `app/core/config.py`（新增 `jobs_mysql_indexed_reads_v2_enabled: bool = False` Fail-Safe 默认配置及 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED` 环境变量）
  - `app/core/startup_guard.py`（在 `build_sanitized_startup_config_summary` 暴露脱敏开关状态）
  - `app/domains/files/models.py`（导出 `ACTIVE_DOCUMENT_FILE_STATUSES` 共享枚举常量）
  - `app/domains/files/result_registration.py`（新增 `normalize_expires_at_utc_us` 兼容 `raw.strip()` 与大小写 `Z`/`z`，扩展 `document_file_index_columns` 为 7 元组含 `has_deletion_claim`）
  - `app/domains/document_jobs/delivery_state.py`（扩展 `document_job_index_columns` 为 6 元组）
  - `app/infrastructure/persistence/mysql/schema.py`（升级 `MYSQL_SCHEMA_VERSION`、新增 `MYSQL_SCHEMA_BACKFILL_VERSION`、`document_job_publication_protected_files` 表定义显式 `utf8mb4_bin`、6 个新增列定义与 4 个新增索引定义；保持 `initialize_schema()` 严格 DDL-only 且不删旧 `v1` 版本记录）
  - `app/infrastructure/persistence/sqlite/schema.py`（对称新增表、6 列、4 索引与 SQLite 小表幂等回填，**保留对空 `{}` legacy payload 夹具宽容**）
  - `app/infrastructure/persistence/mysql/backend.py`（`MysqlPersistenceConfig.indexed_reads_v2_enabled: bool = False`；`MysqlPersistenceBackend.__init__` 新增 `verify_indexed_reads_gate: bool = False`，仅在 `initialize=True` 或 `verify_indexed_reads_gate=True and not config.auto_schema_init and config.indexed_reads_v2_enabled` 时执行只读双里程碑校验，避免离线单测与迁移脚本自爆）
  - `app/infrastructure/persistence/factory.py`（在 `build_persistence_adapters()` 中向 `MysqlPersistenceBackend` 传入 `verify_indexed_reads_gate=True`，统一封堵 API 与 Celery Worker `initialize=False` 门禁绕过）
- **阶段核查**：
  - 核实 `initialize_schema()` 在 MySQL 上仍不对 `document_jobs`/`document_files`/`document_job_publications` 执行任何业务行 DML；
  - 核实 SQLite 旧库 bootstrap 后自动补全全部新表/新列/新索引并正确回填 `expires_at_utc_us`、`has_deletion_claim`、`source_file_id`、`cancellation_settlement_state` 与映射表，且不破坏空 `{}` 夹具测试。

### Phase 2 — 全部写路径原子双写与迁移脚本同步（Dual-Write）
- **涉及文件**：
  - `app/infrastructure/persistence/mysql/document_jobs.py`（`create_document_job`、`_write_job`、`backfill_document_job_state_if_missing` 新增 2 列排在 `quality_status` 之前；`_insert_publication` 校验 `0 < len <= 128` 并改用 `ON DUPLICATE KEY UPDATE file_id = file_id` 禁 `INSERT IGNORE`）
  - `app/infrastructure/persistence/sqlite/document_jobs.py`（同上 4 处对称，映射表使用 `ON CONFLICT(file_id, publication_id) DO NOTHING`）
  - `app/infrastructure/persistence/mysql/files.py`（`_write_file` 同步写 7 个索引列，排在 `review_query_json` 之前）
  - `app/infrastructure/persistence/sqlite/files.py`（`_write_file` 同步写 7 个索引列，排在 `review_query_json` 之前）
  - `scripts/ops/migrate_document_job_state.py`（自动继承新增的 2 个 `document_jobs` 索引列，核实 `_apply_schema` 与 `_payload_and_differences` 全部对齐）
  - `tests/test_database_job_repository.py`（同步扩展 `_FakeMysqlCursor`）
  - `tests/test_document_job_delivery_state_migration.py`（同步扩展 `_MigrationMysqlCursor` 默认值字典）
  - `tests/test_document_job_delivery_state.py`、`tests/test_document_job_list_query_v2_writers.py`（对齐新列集合与写入形状断言）
- **阶段核查**：
  - `.venv/bin/python -m unittest tests/test_database_job_repository.py tests/test_document_job_delivery_state.py tests/test_document_job_delivery_state_migration.py tests/test_document_job_list_query_v2_writers.py`

### Phase 3 — S2 显式游标分批回填与恒定内存零漂移只读校验（Batched Backfill & Verify）
- **涉及文件**：
  - `app/infrastructure/persistence/mysql/schema.py`（扩展 S1 游标分批回填与校验引擎：DDL-1 映射表 `ON DUPLICATE KEY UPDATE` + 双向 `O(batch_size)` `REPEATABLE READ` 快照校验；DDL-2 拆分 `status=''`/`file_type=''` 扫描且缺失 `"status"` 键归一化为 `"pending_upload"`；DDL-3 拆分 `archived IN (0,1) AND status=''` 与 `source_file_id IS NULL` 扫描 + 统一 CAS + 所有 `canceled` 行全量比对；落实段 A 清零自动重置游标 `""` 进入段 B 的单游标续跑切换规则；仅在无 `--after-*`、无截断且全表零漂移校验通过后写入 `MYSQL_SCHEMA_BACKFILL_VERSION`）
  - `scripts/ops/migrate_mysql_schema.py`（`_build_mysql_config()` 显式固定 `auto_schema_init=False, indexed_reads_v2_enabled=False` 并将 `MysqlPersistenceBackend(...)` 构造移入 `try:` 块内防自锁；新增 `--ddl-timeout` 默认 `600` 秒覆盖 DDL 阶段连接读写超时、透传 `--after-publication-id` 与 S2 三表回填/校验脱敏报告；按 S2 CLI 状态机表演进 `--schema-only` 为 `register_version=True` 仅登记 `v2` 不写 `v2:backfill_verified`，默认模式保持 `register_version=False` 至全量校验通过后依次登记两里程碑）
  - `tests/test_db_queue_oom_ssrf_batch4b.py`（同步更新 `_backfill_mysql_document_files_index_columns` 7 索引列断言）
  - `tests/test_mysql_pool_and_schema_gate.py`（同步演进 S1 关于 `--schema-only` 不写版本的断言为 S2 语义：登记 `v2` 不写 `v2:backfill_verified`；补充 S2 游标分批回填、段 A→段 B 游标重置续跑防漏行、坏 `protected_file_ids` JSON 阻断、双向孤儿/缺漏校验、CAS 防并发覆盖、`migrate_mysql_schema.py` 在 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true` 环境下不自锁，以及 `factory.build_persistence_adapters(initialize=False)` Worker 门禁拦截与放行单测）
- **阶段核查**：
  - `.venv/bin/python -m unittest tests/test_mysql_pool_and_schema_gate.py tests/test_db_queue_oom_ssrf_batch4b.py`

### Phase 4 — 纯索引读路径切换、遗漏测试夹具适配与三端契约等价验证（Switch）
- **涉及文件**：
  - `app/domains/files/repository.py`（声明 `summarize_document_file_retention_counts` 与 `list_expired_document_file_candidates` 端口协议）
  - `app/infrastructure/persistence/mysql/files.py`（按 `indexed_reads_v2_enabled` 切读映射表（批量上限 `100`）、`sum_active_document_file_bytes` 覆盖索引与 `retention` 同一 `REPEATABLE READ` 快照内覆盖计数/到期筛选端口，扣除受保护数按批 `500` 查主键列在 Python 侧精确大小写匹配，禁止跨 collation `JOIN`）
  - `app/infrastructure/persistence/sqlite/files.py`（对称切换纯索引读，`BEGIN` 一致事务内完成 `summarize_document_file_retention_counts`）
  - `app/infrastructure/persistence/file/files.py`（实现对称端口保持三端等价）
  - `app/infrastructure/persistence/mysql/document_jobs.py`（按 `indexed_reads_v2_enabled` 切读保护映射表、`find_shared_document_file_ids` Step B 索引查、`list_active_or_unsettled_document_jobs` 在显式 `REPEATABLE READ` `WITH CONSISTENT SNAPSHOT, READ ONLY` 内双索引拆分合并并按 `(to_utc(created_at), job_id)` 排序）
  - `app/infrastructure/persistence/sqlite/document_jobs.py`（对称切换纯索引读，`BEGIN` 事务内双查）
  - `app/domains/files/retention.py`（在 `build_plan()` / `mark_expired()` 接入新索引端口，0 未到期回表，Python 侧按 `(record.created_at, record.id)` 排序并保留 `self._normalize_datetime(record.expires_at)` 时区显示，对自定义桩保留回退）
  - `tests/test_hotpath_scan_lock_oom_batch3b.py`（同步写映射表，拆分为 `indexed_reads_v2=False/True` 双态验证保护与损坏 JSON 行为）
  - `tests/test_document_file_read_session.py`（`ReadConnection` 按 SQL 区分两表响应，保护 L57/L83/L194 全部准确通过）
  - `tests/test_document_file_read_session_mysql.py`（`setUpClass` 补建且 `setUp` 清理映射表，演进外部提交可见性与异常回滚断言）
  - 新增聚焦测试文件（如 `tests/test_schema_s2_indexed_queries.py`）：覆盖三端等价性、大小写精确匹配、时区/微秒/小写 `z` 边界、`candidates` 排序与时区保真、Dual-Write 开关双态（`False`/`True`）、并发保护与枚举闭合断言。
- **阶段核查**：
  - `.venv/bin/python -m unittest tests/test_schema_s2_indexed_queries.py tests/test_hotpath_scan_lock_oom_batch3b.py tests/test_document_file_read_session.py`

### Phase 5 — 真实 MySQL 8.4 `EXPLAIN` 与并发门禁 + 规范同步（Gate & Spec）
- **涉及文件**：
  - 新增真实 MySQL 8.4 门禁测试（如 `tests/test_schema_s2_mysql_explain_and_concurrency.py`，受 `MD2WORD_TEST_MYSQL_*` 环境控制，缺配置时跳过但发布前必须执行）
  - `.trellis/spec/backend/database-guidelines.md`（补充 S2 新表/新列/新索引目录、四阶段在线迁移 Runbook、禁止跨 `_bin`/`_ci` 表 JOIN 规则、`--ddl-timeout`、切读开关与回滚手册）
- **真实 MySQL 8.4 `EXPLAIN` 强制核验清单（6 条核心 SQL；每表注入 300–500 条高选择性噪声行并执行 `ANALYZE TABLE`，禁止 `FORCE INDEX`）**：
  1. 单文件保护点查：`EXPLAIN SELECT 1 FROM document_job_publication_protected_files WHERE file_id = %s LIMIT 1` → 期望 `type=ref`、`key=PRIMARY`、`Extra` 含 `Using index`；
  2. 批量文件保护查询（传 ≥2 个 `file_id`）：`EXPLAIN SELECT DISTINCT file_id FROM document_job_publication_protected_files WHERE file_id IN (%s, %s)` → 期望 `type=range`、`key=PRIMARY`、`Extra` 含 `Using index`；
  3. 活跃文件字节聚合：`EXPLAIN SELECT COALESCE(SUM(...), 0) FROM document_files WHERE status IN ('pending_upload', 'uploaded', 'expired')` → 期望 `key=idx_document_files_status_size`、`Extra` 含 `Using index`；
  4. 过期文件筛选：`EXPLAIN SELECT ... FROM document_files WHERE status IN ('pending_upload', 'uploaded', 'expired') AND has_deletion_claim = 0 AND expires_at_utc_us IS NOT NULL AND expires_at_utc_us <= %s` → 期望 `type=range`、`key=idx_document_files_status_expires`；
  5. 共享源文件查重（传 ≥2 个 `file_id`）：`EXPLAIN SELECT payload FROM document_jobs WHERE source_file_id IN (%s, %s) AND job_id != %s` → 期望 `type=range`、`key=idx_document_jobs_source_file_id`；
  6. 未归档活跃任务与待结算取消任务双查：
     - 查询 A：`EXPLAIN SELECT job_id, created_at, payload FROM document_jobs WHERE archived = 0 AND status IN ('pending', 'queued', 'running')` → 期望 `type=range`、`key=idx_document_jobs_archived_status`；
     - 查询 B：`EXPLAIN SELECT job_id, created_at, payload FROM document_jobs WHERE status = 'canceled' AND cancellation_settlement_state = 'pending_settlement'` → 期望 `type=ref`、`key=idx_document_jobs_cancel_settlement`。
- **真实 MySQL 8.4 并发门禁场景**：
  - 多线程并发 `publish_document_job` + `is_document_file_protected` / `mark_expired` / `delete_document_job`，断言零死锁、受保护文件零误删；
  - 从 v1 存量表结构执行 `migrate_mysql_schema.py --schema-only` → 模拟双写 + 并发新写 → `--backfill-only` → `--check-only --verify-backfill` → 开启切读验收全流程端到端验证（并验证旧 v1 行仍存在于 `schema_migrations` 支持回滚）。

---

## 2. 验证矩阵（Verification Matrix）

| 组别 | 验证命令 | 覆盖目标 |
| :--- | :--- | :--- |
| **V1：S2 新增与三端契约测试** | `.venv/bin/python -m unittest tests/test_schema_s2_indexed_queries.py tests/test_mysql_pool_and_schema_gate.py tests/test_document_file_read_session.py` | 3 组 DDL、Dual-Write/Switch 双态、分批回填/校验与读会话契约 |
| **V2：全量持久化与迁移回归** | `.venv/bin/python -m unittest tests/test_database_job_repository.py tests/test_document_job_delivery_state.py tests/test_document_job_delivery_state_migration.py tests/test_document_job_list_query_migration.py tests/test_document_job_list_query_v2_writers.py tests/test_hotpath_scan_lock_oom_batch3b.py tests/test_db_queue_oom_ssrf_batch4b.py` | 仓储写路径、Migration A/B、4B 索引回填与 Batch 3B 热点零回归 |
| **V3：保留期、配额、任务删除与恢复业务回归** | `.venv/bin/python -m unittest tests/test_artifact_retention.py tests/test_document_job_result_persistence.py tests/test_startup_recovery_readiness.py tests/test_fastapi_jobs_backend.py` | 验证 `retention`、`quota`、任务删除共享检测、启动恢复与扫尾业务零偏差 |
| **V4：真实 MySQL 8.4 门禁（发布前强制）** | `MD2WORD_TEST_MYSQL_* ... .venv/bin/python -m unittest tests/test_schema_s2_mysql_explain_and_concurrency.py tests/test_document_file_read_session_mysql.py` | 6 条核心 SQL `EXPLAIN`（300–500 噪声行 + `ANALYZE TABLE`）零全表扫、v1->v2 端到端四阶段演练与并发安全 |
| **V5：代码卫生与契约守卫** | 触达文件 `py_compile` + OpenAPI/仓库卫生脚本 + `git diff` 审计 | 确认零多余改动、无泄露、中文文档与注释规范达标 |

## 3. 提交拆分建议（待实施完成后提请用户确认）
1. **Commit 1（DDL、双写、回填引擎与读路径代码/测试/Spec）**：完整 S2 变更及文档（如实施体量较大，可经确认按“Expand + Dual-Write + Backfill”与“Switch + Gate”拆为两笔本地提交，且每笔自洽可测）。
2. **Commit 2（Trellis 归档与会话记录）**：归档 `12-05-schema-indexed-scaleout-ddl-s2` 并更新开发日志（不执行 `git push`）。
