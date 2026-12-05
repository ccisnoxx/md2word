# PRD — Schema S1：迁移脚本缺列修复、初始化回填解耦与历史基线清零

## 1. 背景与目标

在 Batch 2A/2B 与 Batch 3A/3B 完成后，当前仓库的日常测试基线中仍残留 **6 个测试文件共 15 项历史基线失败**，经实证归因对应 **2 项真实生产缺陷/架构职责冲突（RC-1、RC-2）** 与 **3 处历史测试夹具滞后（RC-3、RC-4、RC-5）**，具体如下：

1. **RC-1（生产迁移脚本真实缺列缺陷，9 项失败）**：
   - `scripts/ops/migrate_document_job_state.py:39-40` 定义的 `SCHEMA_COLUMNS` 仅包含 `DOCUMENT_JOB_STATE_COLUMNS`（4 列）与 `DOCUMENT_JOB_LIST_QUERY_COLUMNS`（4 列），遗漏 Batch 4B 新增的 4 个 `DOCUMENT_JOB_INDEX_COLUMNS`（`status`、`archived`、`mineru_data_id`、`mineru_batch_id`）；
   - 但 `SqliteDocumentJobRepository.backfill_document_job_state_if_missing()`（`sqlite/document_jobs.py:546-553`）与 `MysqlDocumentJobRepository.backfill_document_job_state_if_missing()`（`mysql/document_jobs.py:561-568`）都会在 `UPDATE document_jobs` 中写入全部 12 列；
   - 结果导致在老库执行 Migration A 补列并回填时触发 `OperationalError -> category: storage_error`，直接阻塞老库升级链路（影响 `tests/test_document_job_delivery_state_migration.py` 8 项与 `tests/test_document_job_list_query_migration.py:199` 1 项）。
2. **RC-2（Schema 初始化职责冲突与锁内无分批全表回填风险，1 项失败，确认采用方案 A）**：
   - `app/infrastructure/persistence/mysql/schema.py:549-555`（`MYSQL_SCHEMA_POST_COLUMN_MAINTENANCE_STATEMENTS` 第 3 条无分批 `UPDATE document_jobs ... WHERE status = ''`）与 `mysql/schema.py:664, 761-795`（`_backfill_mysql_document_files_index_columns` 全表拉取并逐行 `UPDATE`）被放入 `initialize_schema()` 且全程持有 `GET_LOCK` 并在单一事务提交；
   - 该设计一方面违背既有契约测试 `tests/test_document_job_list_query_v2_writers.py:348-357`（`test_schema_adds_missing_keys_without_rewriting_job_or_file_data`："schema 初始化只补结构不改写业务表数据"），另一方面在生产大表升级时会造成长事务、大锁范围与迁移锁超时风险，且无法断点续跑；
   - 按已确认的 **方案 A**：将 `document_jobs`/`document_files` 历史索引列回填从 `initialize_schema()` 解耦，收敛为 `scripts/ops/migrate_mysql_schema.py` 的显式游标分批回填与只读校验能力，同时保留 `initialize_schema()` 严格只做 DDL 与版本登记（及既有小配置表 `term_rules` 幂等维护）。
3. **RC-3（SQLite 旧表列断言滞后，1 项失败）**：
   - `tests/test_document_job_delivery_state.py:397-420` 仍断言旧表初始化后只有 12 列，未包含 Batch 4B 新增的 4 个 `DOCUMENT_JOB_INDEX_COLUMNS`。
4. **RC-4（S3 上传测试夹具滞后，3 项失败）**：
   - `tests/test_s3_file_upload.py:68-69` 复用已在 `setUp` 登录的 `self.client`（携带登录写入的 HttpOnly Access + CSRF Cookie；`build_test_runtime` 默认 `app_env="dev"` 非 `Secure`）向 `https://testserver/...` 发起无 `Authorization` 的 `PUT`，被 Batch 4A CSRF 保护拦截为 `403` 而非无凭据 `401`；
   - `tests/test_s3_file_upload.py:93-99, 152-155` 仍断言 `s3.put_object(..., Body=bytes)`，而 `_write_object_from_path` 已演进为流式文件句柄上传。
5. **RC-5（Worker 流式测试断言滞后，1 项失败）**：
   - `tests/test_worker_streaming_and_temp_cleanup.py:276-301` 仍断言 `_convert_and_save_document_ir` 将 `convert_zip` 抛出的 `RuntimeError` 直接向上透传，而现实现（`execution.py:719` + `_failure_policy.py:71-90`）已在 `StageLeaseGuard` 内统一捕获并经 `fail_stage_attempt` 脱敏收口为 `status="failed"` 任务记录。

**本任务（Schema S1）目标**：在不改变 `MYSQL_SCHEMA_VERSION`、不引入任何新表/新列/新索引的前提下，修复 RC-1 真实迁移脚本缺陷、按方案 A 完成 RC-2 架构解耦与显式分批回填闭环、同步修正 RC-3/RC-4/RC-5 历史测试夹具，彻底清零全部 15 项历史基线失败，并为后续 **Schema S2** 建立干净的零失败基线与可复用的显式分批回填框架。

## 2. 范围边界（In Scope / Out of Scope）

### In Scope
- **RC-1 修复**：
  - `scripts/ops/migrate_document_job_state.py` 将 `DOCUMENT_JOB_INDEX_COLUMNS`（`status`, `archived`, `mineru_data_id`, `mineru_batch_id`）纳入 `SCHEMA_COLUMNS` 与 `_apply_schema()`（SQLite/MySQL 对称），并在 `verify` / `dry-run` 路径中准确识别索引列缺失与列漂移；
  - 同步补齐 `tests/test_document_job_delivery_state_migration.py` 中 `_MigrationMysqlCursor` 的 4 列默认值定义，确保 fake MySQL 测试与真实 SQLite/File 契约一致。
- **RC-2 方案 A 解耦与显式游标分批回填**：
  - 从 `app/infrastructure/persistence/mysql/schema.py::initialize_schema()` 移除对 `document_jobs` 的 `UPDATE`（原 `MYSQL_SCHEMA_POST_COLUMN_MAINTENANCE_STATEMENTS` L549-555）及对 `_backfill_mysql_document_files_index_columns` 的锁内调用（L664），确保 `initialize_schema()` 不再对 `document_jobs`/`document_files` 执行任何 `UPDATE`/`INSERT`；
  - 在 MySQL 持久化迁移层提供基于主键游标（`job_id > %s` / `file_id > %s`）、每批独立 `commit()`、带 CAS 守卫（`WHERE job_id = %s AND status = ''` / `WHERE file_id = %s AND file_type = ''`）、不持 `GET_LOCK` 的分批回填与只读缺行校验能力，同时保留 `_backfill_mysql_document_files_index_columns` 兼容入口或平滑迁移其既有单测；
  - 扩展 `scripts/ops/migrate_mysql_schema.py` CLI 支持默认“先 DDL（不提前登记版本）→ 释放锁 → 显式幂等分批回填 → 归零后登记 `schema_migrations`”、`--schema-only`、`--backfill-only`、`--verify-backfill`、`--batch-size`、`--max-batches`、`--after-job-id`、`--after-file-id`，并与现有 `--check-only` / `--lock-timeout` / `--json` 契约 100% 兼容，防止回填中断或截断后 `verify_schema_version()` 误放行未回填库；
  - 同步更新 `.trellis/spec/backend/database-guidelines.md` 中关于 `initialize_schema` 职责边界与 `migrate_mysql_schema.py` 分批回填运维流程的说明。
- **RC-3 / RC-4 / RC-5 基线测试夹具修复**：
  - `tests/test_document_job_delivery_state.py:397-420` 补齐 4 个索引列断言并保留原 payload/列值不变量检查；
  - `tests/test_s3_file_upload.py` 拆分无 Cookie 客户端验证未认证 `401`（同时补测无 CSRF Cookie 拦截 `403`），并更新 `put_object` 桩消费流式 `Body` 验证内容字节与流式句柄契约；
  - `tests/test_worker_streaming_and_temp_cleanup.py:276-301` 适配 `StageLeaseGuard` 异常收口语义，断言返回任务 `status == "failed"`、错误信息记录、租约释放且仍未调用 `read_file_content`。

### Out of Scope（明确不做）
- **任何新表、新列、新索引或 `MYSQL_SCHEMA_VERSION` 变更**：所有纯索引化 DDL 升级均归入后续 **Schema S2（`12-05-schema-indexed-scaleout-ddl-s2`）**。
- **修改 SQLite `initialize_schema()` 的自动补列与小表回填行为**：SQLite 仅用于本地单机/测试环境，保持 `sqlite/schema.py::_backfill_sqlite_index_columns` 不动，避免无故破坏既有 SQLite 夹具。
- **移除 `term_rules` 的两条历史幂等维护语句**：`term_rules` 属于小体量配置表且不在 `test_schema_adds_missing_keys_without_rewriting_job_or_file_data` 断言范围内，S1 不扩大修改范围。
- **不新增 `.github/workflows` / CI / 自动推送**。

## 3. 验收标准（Acceptance Criteria）

1. **AC-1（RC-1 真实迁移修复）**：
   - `scripts/ops/migrate_document_job_state.py` 在旧 `document_jobs`（仅含 4 个基础列）上执行 `--apply`（SQLite 与 fake MySQL）可一次性补齐全部 12 列（4 状态列 + 4 列表查询列 + 4 索引列）并完成状态回填，`--verify` 返回退出码 `0`；
   - `tests/test_document_job_delivery_state_migration.py` 与 `tests/test_document_job_list_query_migration.py` 全部通过（9 项历史失败清零）。
2. **AC-2（RC-2 方案 A 解耦与分批回填闭环）**：
   - `initialize_schema()` 执行后不再发出任何 `UPDATE document_jobs`、`INSERT INTO document_jobs`、`UPDATE document_files`、`INSERT INTO document_files` 语句，`tests/test_document_job_list_query_v2_writers.py::MysqlV2WriterShapeTests::test_schema_adds_missing_keys_without_rewriting_job_or_file_data` 原生通过（不得通过放宽测试断言绕过）；
   - `scripts/ops/migrate_mysql_schema.py` 支持默认全流程（DDL 传 `register_version=False` → 释放 `GET_LOCK` 后游标分批回填 → 两表归零后再登记 `MYSQL_SCHEMA_VERSION`）、`--schema-only`、`--backfill-only`（按列存在检查前置并支持断点续跑解锁版本）、`--batch-size`、`--max-batches`（截断时不登记版本且返回非 0）、`--after-job-id`/`--after-file-id`、`--check-only` 与 `--verify-backfill`；
   - 分批回填在每批独立提交、不持 `GET_LOCK`、CAS 守卫避免覆盖并发新写、PAD SPACE 空白串/类型/长度严检、POSIX `normpath` 规范化与 768 字符长度上限守卫、遇坏数据/超长键抛专用脱敏异常 `MysqlIndexBackfillError` 保留最后已提交游标并在 CLI 文本/JSON 完整输出等核心不变量均有自动化单元测试覆盖；
   - 既有 `tests/test_mysql_pool_and_schema_gate.py` 与 `tests/test_db_queue_oom_ssrf_batch4b.py` 全部保持通过。
3. **AC-3（RC-3 / RC-4 / RC-5 基线清零且零安全降级）**：
   - `tests/test_document_job_delivery_state.py`、`tests/test_s3_file_upload.py`、`tests/test_worker_streaming_and_temp_cleanup.py` 全部通过（6 项历史失败清零）；
   - 全部修复不得以跳过测试、注释断言或削弱 CSRF/流式/租约/错误脱敏安全检查为代价。
4. **AC-4（零回归与规范同步）**：
   - 本次涉及的 6 个历史失败测试文件及直接受影响的 MySQL/SQLite 迁移、Schema Gate、Batch 4B、Batch 3B 关键回归集合全部 0 失败；
   - `.trellis/spec/backend/database-guidelines.md` 同步记录 `initialize_schema` 纯结构化边界与 `migrate_mysql_schema.py` 显式回填规范。

## 4. 前置依赖与后续衔接

- **前置依赖**：无阻塞依赖（当前 `main` 分支 `49ac4854` 已包含 Batch 3A/3B 全部交付且工作区干净）。
- **后续衔接**：Schema S1 实施、验证并归档后，方可启动 **Schema S2（`12-05-schema-indexed-scaleout-ddl-s2`）**；S2 将直接复用 S1 在 `migrate_mysql_schema.py` 建立的显式游标分批回填与 `--verify-backfill` 校验框架。
