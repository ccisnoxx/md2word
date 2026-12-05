# Implementation Plan — Schema S1：迁移脚本缺列修复、初始化回填解耦与历史基线清零

## 1. 实施顺序与阶段划分

本任务按 4 个清晰阶段顺序实施，**严格在 S1 全部验证并归档后再启动 Schema S2**。

### Phase 1 — RC-1：修复 `scripts/ops/migrate_document_job_state.py` 缺列缺陷
- **涉及文件**：
  - `scripts/ops/migrate_document_job_state.py`
  - `tests/test_document_job_delivery_state_migration.py`
- **具体步骤**：
  1. 引入 `DOCUMENT_JOB_INDEX_COLUMNS`（来自 `app.infrastructure.persistence.sqlite.schema`）与 `document_job_index_columns`（来自 `app.domains.document_jobs.delivery_state`）。
  2. 定义 `INDEX_COLUMNS = tuple(name for name, _ in DOCUMENT_JOB_INDEX_COLUMNS)`，将 `SCHEMA_COLUMNS` 扩展为 `STATE_COLUMNS + tuple(name for name, _ in DOCUMENT_JOB_LIST_QUERY_COLUMNS) + INDEX_COLUMNS`（保持 `quality_status` 首位、`review_status` 次位）。
  3. 扩展 `_apply_schema()` 的 SQLite 列定义映射，包含 `DOCUMENT_JOB_INDEX_COLUMNS`；核实 MySQL 分支已从 `MYSQL_SCHEMA_COLUMN_MAINTENANCE` 获取相同 4 列定义。
  4. 扩展 `_sql_batch()` 与 `_payload_and_differences()`：在校验 `STATE_COLUMNS` 的同时校验 `INDEX_COLUMNS` 漂移（`archived` 严格用 `isinstance(actual, int) and int(actual) == value` 避免 `None`/脏字符串误分类），使 `--phase schema` 后未回填状态能被 `--verify` 准确识别。
  5. 同步更新 `tests/test_document_job_delivery_state_migration.py::_MigrationMysqlCursor` 的 `defaults` 字典补齐 4 个 4B 索引列默认值；补充一条回归测试验证旧库仅执行 `--phase schema` 后 `--verify` 检出索引列漂移、`--apply` 校准后 `--verify` 返回 `0`。
- **阶段检查**：
  - `.venv/bin/python -m unittest tests/test_document_job_delivery_state_migration.py tests/test_document_job_list_query_migration.py`

### Phase 2 — RC-2（方案 A）：解耦 `initialize_schema()` 与显式游标分批回填
- **涉及文件**：
  - `app/infrastructure/persistence/mysql/schema.py`
  - `app/infrastructure/persistence/mysql/backend.py`（`initialize_schema(..., register_version: bool = True)` 透传）
  - `scripts/ops/migrate_mysql_schema.py`
  - `tests/test_database_job_repository.py`（仅补充 `_FakeMysqlCursor` 对游标分页与 `COUNT(*)`/`CAS UPDATE` 模拟，不改变既有行为）
  - `tests/test_mysql_pool_and_schema_gate.py`
  - `tests/test_document_job_list_query_v2_writers.py`（**只验证不放宽断言**）
  - `tests/test_db_queue_oom_ssrf_batch4b.py`（保持兼容验证）
- **具体步骤**：
  1. 在 `app/infrastructure/persistence/mysql/schema.py` 中：
     - 从 `MYSQL_SCHEMA_POST_COLUMN_MAINTENANCE_STATEMENTS` 移除第 3 条 `UPDATE document_jobs ... WHERE status = ''`；
     - 从 `initialize_schema()` 移除 `_backfill_mysql_document_files_index_columns(cursor)` 调用，并增加 `register_version: bool = True` 参数，确保 `initialize_schema()` 严格不对 `document_jobs`/`document_files` 执行任何 `UPDATE`/`INSERT`；
     - 新增 `record_schema_version()`、`verify_index_columns_exist()` 与专用脱敏异常 `MysqlIndexBackfillError`；
     - 实现共享纯解析与严检辅助函数 `_extract_document_job_index_values` 与 `_extract_document_file_index_values`（校验 JSON、非空无首尾空白防 PAD SPACE 死循环、合法枚举、`archived_at` 语义、列长上限与 `MAX_INDEXED_OBJECT_KEY_LENGTH`）；
     - 保留 `_backfill_mysql_document_files_index_columns(cursor)` 兼容实现与 4 元组参数顺序（复用纯解析辅助）；
     - 新增分批游标回填入口 `backfill_mysql_document_jobs_index_columns`（带 `archived IN (0, 1)` 命中索引）、`backfill_mysql_document_files_index_columns`（先发覆盖窄索引探针 `SELECT file_id ... LIMIT 1` 判空）、`backfill_mysql_index_columns`（初始空游标省略 `>` 条件且不包 `CAST AS BINARY`、每批独立提交、不持 `GET_LOCK`、CAS 守卫 `AND status = ''` / `AND file_type = ''`、遇坏数据抛 `MysqlIndexBackfillError` 并保留最后已提交游标）与只读计数函数 `count_unbackfilled_mysql_index_rows`。
  2. 在 `app/infrastructure/persistence/mysql/backend.py` 中：
     - 为 `MysqlPersistenceBackend.initialize_schema(..., register_version: bool = True)` 增加关键字参数透传（默认 `True` 零破坏），保持库名隔离迁移锁名 `mysql_schema_migration_lock_name(self.config.database)`。
  3. 在 `scripts/ops/migrate_mysql_schema.py` 中：
     - 扩展 CLI 参数与显式互斥状态机：`--schema-only`、`--backfill-only`、`--verify-backfill`、`--batch-size`（默认 200，校验 `1..2000`）、`--max-batches`（校验 `>= 1`）、`--after-job-id`、`--after-file-id`（非法组合统一退出码 `2`）；
     - 默认执行顺序：`backend.initialize_schema(..., register_version=False)` → 释放 `GET_LOCK` → 游标分批回填 → `has_more=False` 后**实查 `count_unbackfilled_mysql_index_rows()`**，仅当两表均为 `0` 才调用 `record_schema_version()`；`--max-batches` 截断或残留非零时返回退出码 `1` 且不登记版本；
     - `--schema-only` 传 `register_version=False` 并提示继续执行 `--backfill-only`；`--backfill-only` 前置调用 `verify_index_columns_exist()`，支持默认模式中断后续跑，游标结束后同样**实查 `count_unbackfilled_mysql_index_rows()`** 确认两表全零（防 `--after-*` 跳过前序未回填行）后再登记版本；
     - `--check-only` 与 `--verify-backfill`（含单独 `--verify-backfill`）保持严格只读（先 `verify_schema_version()` 再计数），有未回填残留行时返回退出码 `1`；
     - 显式捕获 `MysqlIndexBackfillError`；`--json` 模式下 `ok`/`partial`/`error`（含 `--verify-backfill` 残留与 `MysqlIndexBackfillError`）均向 `stdout` 输出脱敏结构化 JSON，非 `--json` 错误保持写 `stderr`。
  4. 同步更新 `tests/test_database_job_repository.py::_FakeMysqlCursor`：移除/替换 L388-414 会劫持新 CAS `UPDATE` 的旧全表分支，改为按主键 + 哨兵（`status == ""` / `file_type == ""`）精确单行更新并维护 `self.rowcount`，补齐游标分页 `SELECT`、探针 `LIMIT 1`、`COUNT(*)` 与 `INFORMATION_SCHEMA.COLUMNS` 模拟。
  5. 补充单元测试（放在 `tests/test_mysql_pool_and_schema_gate.py` 或同级聚焦测试类）：
     - 分批游标推进（含初始空游标不漏行、`batch_size=1/2`、`--max-batches` 截断返回非 0 且不登记版本、`--backfill-only --after-*` 存在前序残留行时实查拒绝登记版本、两表归零后解锁登记版本）；
     - CAS 守卫验证（模拟并发写者抢先写入新状态后回填不覆盖且 `rowcount == 0`）；
     - 坏 JSON / 纯空白串（PAD SPACE）/ 非法 `archived_at=""` / 空 `file_type` / 超长字段与超长 `object_key`（>768）显式抛 `MysqlIndexBackfillError`、回滚当批、保留已提交游标且 CLI `--json` 向 `stdout`、文本模式向 `stderr` 完整输出断点游标；
     - CLI 参数互斥与越界校验（退出码 `2`）、`--schema-only`、`--backfill-only`、`--verify-backfill`、`--check-only --verify-backfill` 完整状态机验证；
     - 确认 `initialize_schema()` 对 `document_jobs`/`document_files` 发出 0 条 `UPDATE`/`INSERT`，且回填期间未申请 `GET_LOCK`。
- **阶段检查**：
  - `.venv/bin/python -m unittest tests/test_document_job_list_query_v2_writers.py tests/test_mysql_pool_and_schema_gate.py tests/test_db_queue_oom_ssrf_batch4b.py`

### Phase 3 — RC-3 / RC-4 / RC-5：清零其余 3 处历史基线测试夹具
- **涉及文件**：
  - `tests/test_document_job_delivery_state.py`
  - `tests/test_s3_file_upload.py`
  - `tests/test_worker_streaming_and_temp_cleanup.py`
- **具体步骤**：
  1. `tests/test_document_job_delivery_state.py:397-420`：将列集合断言补齐 4 个 `DOCUMENT_JOB_INDEX_COLUMNS`，补充断言验证旧行索引列回填为 `status == "pending"`、`archived == 0`、`mineru_data_id is None`、`mineru_batch_id is None` 且原 `payload`/`created_at`/`updated_at` 保持不变。
  2. `tests/test_s3_file_upload.py`：
     - 在 `setUp` 准备独立无 Cookie 的 `TestClient`（不重复触发 `self.app` lifespan），在 L68-69 验证无认证 HTTPS `PUT` 返回 `401`；
     - **在 L70 `operator2` 登录覆写 `self.client.cookies` 之前**，新增断言验证在已登录 `self.client` 上仅凭登录 Cookie 无 CSRF Header 发起 HTTPS `PUT` 返回 `403`（`error_code == "csrf_failed"`）；
     - 提取流式捕获 callable `side_effect` 统一覆写 `self.s3.put_object`（同时覆盖 L93-99 正常上传与 L142-155 `PreconditionFailed` 412 分支，每轮 `subTest` 清空捕获列表），在句柄关闭前即时断言 `hasattr(Body, "read") and not isinstance(Body, (bytes, bytearray))` 并读取完整字节校验 `Bucket`/`Key`/`ContentType`/`IfNoneMatch` 与内容一致。
  3. `tests/test_worker_streaming_and_temp_cleanup.py:276-301`：
     - 将 `_convert_and_save_document_ir` 调用断言更新为检验返回的 `DocumentJobRecord` 满足 `status == "failed"`、`stage == "failed"`、`failed_stage == "ir_converting"`、`error_code == "document_ir_failed"`、`error_message == "Worker 执行失败（RuntimeError），详见事件 trace_id。"`（且不包含原始异常正文）、已持久化且 `stage_lease is None`，同时保留 `observed_zip_bytes == [raw_zip_bytes]`、`ir_export_spy.assert_called_once()` 与零 `read_file_content` 断言。
- **阶段检查**：
  - `.venv/bin/python -m unittest tests/test_document_job_delivery_state.py tests/test_s3_file_upload.py tests/test_worker_streaming_and_temp_cleanup.py`

### Phase 4 — 规范同步、中文注释审查与全量聚焦回归
- **涉及文件**：
  - `.trellis/spec/backend/database-guidelines.md`
- **具体步骤**：
  1. 在 `.trellis/spec/backend/database-guidelines.md` 补充 Schema S1 约束：
     - `mysql/schema.py::initialize_schema()` 严格 DDL-only 边界（禁止在 `GET_LOCK` 内对 `document_jobs`/`document_files` 执行业务行全表回填）；
     - `scripts/ops/migrate_mysql_schema.py` 显式游标分批回填与 `--check-only --verify-backfill` 发布门禁规范；
     - 提醒所有新增 `document_jobs` 索引列必须同步更新 `migrate_document_job_state.py` 与仓储写路径（作为防 RC-1 复发的铁律）。
  2. 执行触达范围中文注释/docstring/日志/错误消息一致性审查（符合 `AGENTS.md` 要求）。
  3. 运行完整验证矩阵（见下节）与 `git diff` 逐项审计。

---

## 2. 验证矩阵（Verification Matrix）

| 组别 | 验证命令 | 覆盖目标 |
| :--- | :--- | :--- |
| **V1：6 个历史失败文件清零** | `.venv/bin/python -m unittest tests/test_document_job_delivery_state_migration.py tests/test_document_job_list_query_migration.py tests/test_document_job_list_query_v2_writers.py tests/test_document_job_delivery_state.py tests/test_s3_file_upload.py tests/test_worker_streaming_and_temp_cleanup.py` | 15 项历史基线失败全部清零（0 failures, 0 errors） |
| **V2：Schema Gate / 4B / 仓储核心回归** | `.venv/bin/python -m unittest tests/test_mysql_pool_and_schema_gate.py tests/test_db_queue_oom_ssrf_batch4b.py tests/test_database_job_repository.py` | 验证方案 A 分批回填、锁门禁与 `_FakeMysqlCursor` 零回归 |
| **V3：Batch 3B 热点与上传回归** | `.venv/bin/python -m unittest tests/test_hotpath_scan_lock_oom_batch3b.py tests/test_file_upload_async.py tests/test_fastapi_jobs_backend.py` | 验证 S3 上传、CSRF 与近期热点优化零回归 |
| **V4：代码卫生与差异检查** | `git status --short`、`git diff --stat` 及触达文件编译检查 `.venv/bin/python -m py_compile ...` | 确认零脏文件、零意外改动、中文注释规范达标 |

> 注：真实 MySQL 8.4 在线验证（如配置了 `MD2WORD_TEST_MYSQL_*`）列为可选增量验证；本任务不新增 DDL 或改变 `MYSQL_SCHEMA_VERSION`，无结构级线上迁移阻断。

## 3. 提交拆分建议（待实施完成后提请用户确认）
1. **Commit 1（代码、测试与 Spec）**：S1 修复代码（`migrate_document_job_state.py`、`mysql/schema.py`、`mysql/backend.py`、`migrate_mysql_schema.py`）、基线与新增单测、`.trellis/spec/backend/database-guidelines.md`。
2. **Commit 2（Trellis 归档与会话记录）**：归档 `12-05-schema-migration-hygiene-baseline-s1` 并更新开发日志（不执行 `git push`）。
