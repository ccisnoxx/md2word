# PRD — Schema S2：高频热路径纯索引化 DDL 升级与四阶段平滑迁移

> **严格前置顺序**：本任务必须排在 **Schema S1（`12-05-schema-migration-hygiene-baseline-s1`）** 全部实施、验证并归档之后执行。S2 依赖 S1 建立的零失败测试基线、`initialize_schema()` 纯结构化边界以及 `scripts/ops/migrate_mysql_schema.py` 显式游标分批回填架构。

## 1. 背景与目标

Batch 3B 在零 DDL 约束下消除了全表 `SELECT payload` 与 `O(F×P)` / `O(F×J)` 循环放大，但受限于既有表结构，当前生产高频读写路径仍残留 **3 类随数据规模线性退化的 `LIKE` / `JSON_EXTRACT` 扫描热点**：

1. **发布保护查询残留 `protected_file_ids LIKE` 全表扫描（DDL-1）**：
   - `mysql/files.py:80-119`、`mysql/document_jobs.py:682-693`（及 SQLite 对称实现）在 `is_document_file_protected` 与 `list_protected_file_ids` 中对 `document_job_publications.protected_file_ids`（`LONGTEXT` JSON 数组）执行 `OR protected_file_ids LIKE %s ESCAPE '!'`；
   - 由于前缀通配 `%...%` 无法命中 B-Tree 索引，当 `document_job_publications` 增长至十万/百万级时，每次单文件保护检查与批量保留期/删除保护检查仍触发整表文本扫描。
2. **文件配额聚合与过期保留期查询残留 `JSON_EXTRACT` / 全表反序列化（DDL-2）**：
   - `mysql/files.py:151-165`（及 SQLite 对称实现）的 `sum_active_document_file_bytes()` 使用 `JSON_EXTRACT(payload, '$.size_bytes')` 与 `JSON_EXTRACT(payload, '$.status')` 逐行解析 `LONGTEXT payload`，无法走覆盖索引；
   - `app/domains/files/retention.py:88` 的 `build_plan()` / `mark_expired()` 仍需全表拉取 `list_document_files()` 并在 Python 侧过滤 `status != "deleted"` 与 `expires_at <= now`；随着历史 `deleted` 与未到期文件累积，每次保留期扫描的内存与 DB I/O 持续线性膨胀。
3. **跨任务共享源文件与待结算取消任务残留 `payload LIKE` 扫描（DDL-3）**：
   - `mysql/document_jobs.py:312-326` 的 `find_shared_document_file_ids()` Step B 通过 `payload LIKE %s ESCAPE '!'` 检索引用相同 `source_file_id` 的其他任务，在任务删除热路径上触发 `document_jobs` 全表扫描；
   - `mysql/document_jobs.py:262-284` 的 `list_active_or_unsettled_document_jobs()` 对 `status = 'canceled'` 历史行执行 `payload LIKE '%pending_settlement%'`，在长期运行积累大量历史已结算取消任务后，启动恢复、Batch 3A 低频周期扫尾与健康检查均会退化为回表扫描全部历史 `canceled` 行。

**本任务（Schema S2）目标**：通过一次结构清晰、MySQL/SQLite 对称的 Schema 版本升级（升级 `MYSQL_SCHEMA_VERSION`），落地 **3 组纯索引化 DDL**，严格按 **`Expand -> Dual-Write -> Batched Backfill & Verify -> Switch & Gate`** 四阶段完成零停机平滑迁移与可回滚切读，使全部高频热路径查询稳定命中目标 B-Tree / 覆盖索引，并通过真实 **MySQL 8.4 `EXPLAIN` 与并发集成发布门禁**。

## 2. 范围边界（In Scope / Out of Scope）

### In Scope
- **Schema 版本与迁移框架演进**：
  - 升级 `MYSQL_SCHEMA_VERSION`（由 `"2026.12.05-v1"` 递进至 S2 目标版本，例如 `"2026.12.06-v2"`，以实施日为准），并在 `schema_migrations` 中区分结构版本与回填就绪里程碑（`f"{MYSQL_SCHEMA_VERSION}:backfill_verified"`），同时严禁删除旧 `v1` 版本记录以保障滚动期与回滚兼容；
  - 复用 S1 建立的 `scripts/ops/migrate_mysql_schema.py` 显式游标分批回填框架，扩展支持 S2 的 3 组存量数据分批回填、恒定内存双向一致快照校验（`--backfill-only`、`--check-only --verify-backfill`）与大表建索引 `--ddl-timeout`（默认 600s）；
  - 引入显式切读开关 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED`（**默认 `false` Fail-Safe**，覆盖 API 与 Celery Worker 全入口门禁，支撑多实例滚动升级期间“先双写、后全表回填校验、再切读”的零漏读窗口）。
- **DDL-1：发布保护文件关系表 `document_job_publication_protected_files`**：
  - MySQL 与 SQLite 对称新增关系表 `(file_id, publication_id)`（主键 `(file_id, publication_id)` + 二级索引 `(publication_id)`；MySQL 两列显式 `CHARACTER SET utf8mb4 COLLATE utf8mb4_bin`，禁止与默认 `_ci` 表直接 `JOIN`）；
  - `publish_document_job` 在同一事务内原子双写 `document_job_publications` 与 `document_job_publication_protected_files`（MySQL 用 `ON DUPLICATE KEY UPDATE file_id = file_id`，SQLite 用 `ON CONFLICT DO NOTHING`，禁用 `INSERT IGNORE` 防止静默截断丢保护）；
  - 切读后 `is_document_file_protected` 与 `list_protected_file_ids`（`files.py` 与 `document_jobs.py` 全部四处，批量上限维持 `100` 以严格低于 MySQL `eq_range_index_dive_limit=200`）改为主键点查/批量 `IN` 查询，彻底消除 `protected_file_ids LIKE`；
  - 明确迁移 `protected_file_ids = "{broken"` 完整性校验契约：写入口与迁移回填/校验门禁强制 `json.loads` 严检，同步演进 `tests/test_document_file_read_session.py`、`tests/test_document_file_read_session_mysql.py` 与 `tests/test_hotpath_scan_lock_oom_batch3b.py`。
- **DDL-2：`document_files` 状态/大小/删除占位/到期时间索引列**：
  - MySQL 与 SQLite 对称新增 `status`、`size_bytes`、`expires_at_utc_us`（规范化 UTC 整数微秒，彻底规避时区与字符串格式排序歧义）与 1 字节布尔列 `has_deletion_claim`，以及复合索引 `idx_document_files_status_size (status, size_bytes)`、`idx_document_files_status_expires (status, has_deletion_claim, expires_at_utc_us, file_id)`；
  - 扩展 `document_file_index_columns()`（7 元组）与全部文件写路径原子双写；
  - 切读后 `sum_active_document_file_bytes()` 走覆盖索引聚合；`retention.py::build_plan()` / `mark_expired()` 走覆盖索引精确计数（0 `payload` 读取）+ 仅对已到期少数候选回表加载并在 Python 侧按 `(record.created_at, record.id)` 排序，保持 `DocumentFileRetentionPlan.totals`、时区显示与 `candidates` 顺序 100% 等价。
- **DDL-3：`document_jobs` 源文件与取消结算状态索引列**：
  - MySQL 与 SQLite 对称新增 `source_file_id`、`cancellation_settlement_state` 及复合索引 `idx_document_jobs_source_file_id (source_file_id, job_id)`、`idx_document_jobs_cancel_settlement (status, cancellation_settlement_state, created_at, job_id)`；
  - 扩展 `document_job_index_columns()`（6 元组）、全部任务写路径以及 **`scripts/ops/migrate_document_job_state.py`**（杜绝 RC-1 缺列缺陷重演）；
  - 切读后 `find_shared_document_file_ids()` Step B 改为 `source_file_id IN (...)` 索引查，`list_active_or_unsettled_document_jobs()` 在一致读事务快照内拆为两条确定性命中各自复合索引的查询并按 `(to_utc(created_at), job_id)` 合并去重。
- **规范与门禁**：
  - 更新 `.trellis/spec/backend/database-guidelines.md`；
  - 新增真实 MySQL 8.4 `EXPLAIN` 断言与并发发布/删除/取消/上传集成测试。

### Out of Scope（明确不做）
- **删除任何历史列或 JSON 字段**：全程不执行 `DROP COLUMN` / `DROP TABLE`，`payload` 与 `document_job_publications.protected_file_ids` 保持权威完整以保证随时可零数据丢失回滚。
- **低频管理报表全盘重塑**：`storage_usage.py`（按 `storage_provider` 分组的全量报表）、`library_search.py`、`orphan_reconciliation.py` 全盘对账不在 S2 为其新增冗余列（如 `storage_provider`），保持表结构与写放大精简。
- **历史基线失败修复**：必须在 **Schema S1** 先行完成，S2 不混杂 S1 改动。
- **不新增 `.github/workflows` / CI / 自动推送**。

## 3. 验收标准（Acceptance Criteria）

1. **AC-1（Schema 版本与四阶段平滑迁移闭环）**：
   - `MYSQL_SCHEMA_VERSION` 升级且 `initialize_schema()` 继续严格保持 **纯结构化（DDL-only）**，不对 `document_jobs`/`document_files`/`document_job_publications` 执行业务行回填；
   - `JOBS_MYSQL_INDEXED_READS_V2_ENABLED` 默认 `false`（Fail-Safe）；开启后，API 与 Celery Worker（即使 `initialize=False`）在 `auto_schema_init=false` 下均强制只读校验 `MYSQL_SCHEMA_VERSION` 与 `v2:backfill_verified`；
   - `migrate_mysql_schema.py` 支持 `--schema-only`（Phase 1 仅登记 `v2` 且保留旧 `v1`）、`--backfill-only`（无 `--after-*`、无未完批次且全表零漂移校验通过后方写入 `v2:backfill_verified`）、`--check-only --verify-backfill`、`--ddl-timeout`（默认 600s）、游标续跑与 CAS 防并发覆盖；
   - 切读开关关闭时（Dual-Write 阶段），全部新写原子同步到新表/新列，读路径走旧逻辑且对未回填老行零漏读；切读开关开启且校验里程碑就绪后，读路径走纯索引查询且结果 100% 等价。
2. **AC-2（DDL-1 发布保护映射表纯索引化）**：
   - `publish_document_job` 原子写入 `document_job_publications` 与 `document_job_publication_protected_files`（`utf8mb4_bin` 大小写精确匹配、禁 `INSERT IGNORE`、含重复 ID 去重、长度严检与回滚原子性）；
   - 切读后 `is_document_file_protected` 与 `list_protected_file_ids`（批大小 `100`）在 MySQL/SQLite/File 三端返回 100% 等价，且 SQL 不含 `LIKE` 与 `json.loads`；
   - 损坏 `protected_file_ids = "{broken"` 在迁移回填与 `--verify-backfill` 阶段显式失败阻断，且 `read_session` 与 `batch3b` 双态测试全部通过。
3. **AC-3（DDL-2 `document_files` 索引列、覆盖计数与时区安全）**：
   - `expires_at_utc_us` 对 UTC、大小写 `Z`/`z`、带偏移（如 `+08:00`）、含/不含微秒及 naive `datetime` 的归一化与原 Python `_normalize_datetime` 比较结果 100% 等价；
   - `sum_active_document_file_bytes()` 与 `retention.py::build_plan()` / `mark_expired()` 在 MySQL/SQLite/File 三端输出（含 `totals` 全部计数字段、`candidates` 原时区显示与 `(created_at, id)` 排序）100% 等价，不再触发 `JSON_EXTRACT` 或全表/未到期活跃文件反序列化。
4. **AC-4（DDL-3 `document_jobs` 索引列与同步防漂移）**：
   - `find_shared_document_file_ids()` 与 `list_active_or_unsettled_document_jobs()`（显式一致读快照双查合并）在 MySQL/SQLite/File 三端行为 100% 等价，SQL 不含 `payload LIKE`；
   - `scripts/ops/migrate_document_job_state.py` 同步支持 S2 新增的 `document_jobs` 索引列，老库 Migration A 升级零报错。
5. **AC-5（真实 MySQL 8.4 `EXPLAIN` 与并发门禁 — 发布前强制）**：
   - 在真实 MySQL 8.4 实例注入每表 300–500 条高选择性噪声行并执行 `ANALYZE TABLE` 后，验证全部 **6 条核心查询**（单文件保护、批量保护、活跃文件字节聚合、到期文件筛选、共享源文件查重、未归档活跃任务与待结算取消任务双查）的 `EXPLAIN` 计划均命中目标索引（`ref` / `range` / `index`，零全表 `ALL` 扫描，禁止 `FORCE INDEX`）；
   - 并发发布 + 并发保留期/任务删除 + 并发上传/取消集成测试零死锁、零漏保护、零数据漂移。
6. **AC-6（回滚安全）**：
   - 任意阶段关闭切读开关或回退应用版本均可立即恢复旧读路径，已增表/列/索引无破坏性副作用、零数据丢失。
