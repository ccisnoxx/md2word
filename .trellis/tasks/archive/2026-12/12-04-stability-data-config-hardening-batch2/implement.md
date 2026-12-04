# 第二批稳定性、数据边界与配置加固（实施与最小验证计划）

## 当前阶段与实施门禁

- [x] 完成基线 `01e13724` 源码、离线依赖锁及既有测试契约摸底。
- [x] 创建 Trellis 任务 `12-04-stability-data-config-hardening-batch2` 并配置 `implement.jsonl` / `check.jsonl`。
- [x] 完成 `prd.md`、`design.md` 与本实施计划。
- [ ] **等待用户审核批准本规划总结与 4 项默认决策**。
- [ ] 获批后执行 `python3 ./.trellis/scripts/task.py start 12-04-stability-data-config-hardening-batch2`，再按 Step 1 → Step 4 实施并完成定向验证。

---

## 有序实施清单

### Step 1：Worker 大文件流式读盘与陈旧临时目录清理（R1）

1. **`app/domains/files/service.py`**：新增 `export_file_to_path(record, target_path) -> tuple[int, str]`（1 MiB 分块本地/S3 流式导出 + 同步算 `size_bytes` 与 `sha256` + 异常删半成品）。
2. **切换全部 3 处大文件读盘热点**：
   - `app/domains/document_jobs/mineru_execution.py`（上传源 PDF 流式导出并保持 `upload_binding` 核验）；
   - `app/domains/document_jobs/table_value_column_sources.py`（新增 `export_table_value_mineru_result_to_path()`，保留 `read_table_value_mineru_result()` 兼容）；
   - `app/domains/document_jobs/execution.py`（普通 IR 转换与值列绑定 IR 转换均切到流式导出）。
3. **新增 `app/domains/files/temp_cleanup.py` 与 `scripts/ops/cleanup_stale_temp_files.py`**：实现严格受管前缀白名单、`dry_run`、符号链接跳过、目录最新 `mtime` 宽限期保护及脱敏报告。
4. **测试**：新增 `tests/test_worker_streaming_and_temp_cleanup.py`，覆盖本地/模拟 S3 流式导出、3 处热点零整包 `read_file_content` 断言、以及陈旧临时文件清理矩阵。

### Step 2：MySQL 轻量连接池、超时、TLS 与可控 Schema 门禁（R2）

1. **`app/core/config.py`**：新增并强校验 `jobs_mysql_read_timeout_seconds`、`jobs_mysql_write_timeout_seconds`、`jobs_mysql_pool_size`（默认 8）、`jobs_mysql_pool_max_overflow`（默认 8）、`jobs_mysql_pool_recycle_seconds`（默认 1800）、`jobs_mysql_pool_timeout_seconds`（默认 10.0）、`jobs_mysql_ssl_enabled`、`jobs_mysql_ssl_ca_path`、`jobs_mysql_ssl_verify_cert`、`jobs_mysql_auto_schema_init`（默认 `True`）。
2. **`app/infrastructure/persistence/mysql/schema.py`**：新增 `MYSQL_SCHEMA_VERSION`、`schema_migrations` 建表、MySQL `GET_LOCK`/`RELEASE_LOCK` 迁移锁以及只读 `verify_schema_version()`。
3. **`app/infrastructure/persistence/mysql/backend.py` & `app/infrastructure/persistence/factory.py` & `app/main.py`**：
   - 扩展 `MysqlPersistenceConfig`（`pool_size` 默认 `0` 兼容既有直连单测）并在 `factory.py` 注入 `Settings` 参数；
   - 实现线程安全 `_MysqlConnectionPool`（借出回收期检查 + pre-ping + 异常销毁 + 并发超限超时 + `close()` 清理）；
   - 按 `auto_schema_init` 分流 `initialize_schema()` 与 `verify_schema_version()`；
   - FastAPI `lifespan` 退出阶段安全关闭持久化后端连接池。
4. **新增 `scripts/ops/migrate_mysql_schema.py`**：支持 `--check-only` 与显式执行迁移。
5. **测试**：新增 `tests/test_mysql_pool_and_schema_gate.py`，覆盖连接复用、过期回收、pre-ping 坏连替换、异常销毁脏连、并发超时、TLS 参数拼装、迁移锁与 `auto_schema_init=False` 零 DDL 校验；并回归 `tests/test_document_file_read_session.py` 与 `tests/test_database_job_repository.py`。

### Step 3：生产启动配置护栏、未知环境变量告警与脱敏启动摘要（R3）

1. **`app/core/config.py`**：新增 `production_strict_config_guard: bool = False`。
2. **新增 `app/core/startup_guard.py`**：实现 `validate_runtime_guardrails()`、`detect_unknown_env_vars()` 与 `build_sanitized_startup_config_summary()`。
3. **`app/main.py`**：在 `build_runtime()` 接入上述 3 项能力，并在 `initialize=True` 完成时向 `system` logger 输出单条脱敏摘要。
4. **`.env.example`**：同步补充本批全部新增配置项与说明注释（`PRODUCTION_STRICT_CONFIG_GUARD=true` 等）。
5. **测试**：新增 `tests/test_startup_config_guard.py`，覆盖 `change-me*` 占位符默认阻断、严格模式各项拦截、未知前缀变量仅报键名不泄露值、启动摘要字段与零明文密钥断言，并回归 `tests/test_fastapi_jobs_backend.py` 相关生产就绪用例。

### Step 4：认证与回调残余安全收口及 Spec 同步（R4）

1. **`app/core/config.py`**：新增 `auth_jwt_issuer`、`auth_jwt_audience`、`auth_jwt_require_iss_aud`、`auth_jwt_previous_secret_key`。
2. **`app/services/auth/service.py`**：修复 `_decode_jwt()` 非 ASCII 字符 500 改用纯 ASCII 校验 + 字节级 `hmac.compare_digest`；签发写入 `iss`/`aud`/`jti`；实现主/备双密钥平滑验签与 `iss`/`aud` 过渡校验。
3. **`app/api/mineru_callback_guards.py`**：修复 `_verify_mineru_callback_checksum()` 为 UTF-8 字节级 `secrets.compare_digest`。
4. **测试与 Spec 同步**：
   - 新增/扩展 `tests/test_jwt_and_callback_hardening.py`，覆盖非 ASCII Bearer Token 返回 401、非 ASCII callback checksum 返回 403、`iss`/`aud`/`jti` 签发与校验、旧 Token 过渡开关以及主/备密钥平滑轮换；
   - 更新 `.trellis/spec/backend/database-guidelines.md`、`.trellis/spec/backend/runtime-configuration.md` 与 `.trellis/spec/backend/error-handling.md`；
   - 运行 `tests/test_openapi_export.py`、`tests/test_runtime_dependency_declarations.py` 与 `scripts/ops/check_repository_hygiene.py`。

---

## 最小有效验证矩阵

遵循 `AGENTS.md` Validation 规则，按改动范围运行最小有效定向单测，不机械运行全仓回归或上线门禁：

| 编号 | 覆盖范围 | 定向验证命令 |
|---|---|---|
| V1 | R1 Worker 流式导出与陈旧临时文件清理 | `.venv/bin/python -m unittest tests.test_worker_streaming_and_temp_cleanup tests.test_file_upload_spool tests.test_document_job_modes` |
| V2 | R2 MySQL 连接池、超时、TLS、Schema 门禁与既有 read_session 兼容 | `.venv/bin/python -m unittest tests.test_mysql_pool_and_schema_gate tests.test_document_file_read_session tests.test_worker_template_bootstrap` |
| V3 | R3 生产配置护栏、未知变量告警、脱敏摘要与既有 prod 就绪基线 | `.venv/bin/python -m unittest tests.test_startup_config_guard tests.test_startup_recovery_readiness` |
| V4 | R4 非 ASCII JWT/回调 401/403、`iss`/`aud`/`jti` 与双密钥轮换 | `.venv/bin/python -m unittest tests.test_jwt_and_callback_hardening tests.test_auth_and_token_hardening tests.test_input_resource_boundaries` |
| V5 | OpenAPI 一致性、零新增依赖守卫与仓库卫生检查 | `.venv/bin/python -m unittest tests.test_openapi_export tests.test_runtime_dependency_declarations` + `python3 scripts/ops/check_repository_hygiene.py --files <changed>` |

> **未本地覆盖范围（将在实测记录中如实注明）**：真实 MySQL 8.4 物理引擎的连接池压测与 `GET_LOCK`/TLS 握手（除非获单独授权启动隔离 MySQL 容器）、真实 S3 流式下载以及生产宿主机运行验收。

---

## 风险文件与回退点

- **高敏感文件**：
  - `app/infrastructure/persistence/mysql/backend.py`、`schema.py`、`factory.py`（影响全部 MySQL 持久化读写与启动初始化）；
  - `app/services/auth/service.py`、`app/api/mineru_callback_guards.py`（影响全站 Bearer 鉴权与 MinerU 回调验签）；
  - `app/domains/document_jobs/execution.py`、`mineru_execution.py`、`table_value_column_sources.py`（影响 PDF 解析与 IR 转换主链路）；
  - `app/main.py`（影响所有环境运行时装配）。
- **应急回退**：
  - 4 个 Step 边界正交，可独立按模块回退；
  - 关键新能力全部提供环境变量开关零代码回退：`JOBS_MYSQL_POOL_SIZE=0`、`JOBS_MYSQL_AUTO_SCHEMA_INIT=true`、`PRODUCTION_STRICT_CONFIG_GUARD=false`、`AUTH_JWT_REQUIRE_ISS_AUD=false`、`AUTH_JWT_PREVIOUS_SECRET_KEY=""`。
