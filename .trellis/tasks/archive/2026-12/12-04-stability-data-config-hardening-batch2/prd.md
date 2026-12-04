# 第二批稳定性、数据边界与配置加固（PRD）

## 目标与业务价值

在第一批安全与稳定性加固（基线 `01e13724`）之上，坚持**零新增第三方依赖（不重做 57 个离线 Linux amd64 wheel 锁）、不改变前端登录协议与公开 API 兼容契约**的原则，落地第二批 4 项高性价比运行稳定性与安全边界加固：

1. 消除 Worker 链路中剩余 3 处 50–256 MiB 巨型二进制整包读入内存热点，并补齐持久化卷临时目录（`/app/var/tmp` 与 `upload_spools`）的陈旧文件安全回收能力；
2. 基于标准库与既有 `PyMySQL` 为 MySQL 元数据后端补齐轻量有界连接池、读写超时、可选 TLS、Schema 版本记录与显式 DDL 启停门禁，消除逐次建连开销与无控制启动隐式 ALTER 风险；
3. 补齐生产启动配置护栏（拦截占位符密钥与可选严格生产合同）、业务前缀未知环境变量告警与脱敏启动配置摘要，避免生产因变量拼写错误或模板未替换带病启动；
4. 闭合历史遗留的 JWT 与 MinerU 回调非 ASCII 输入 500 缺陷，并为 JWT 补齐标准域约束（`iss`/`aud`/`jti`）及双密钥零停机轮换能力。

## 已证实基线事实（源码锚点：`01e13724`）

- **离线依赖锁约束**：
  - `requirements/locks/cp311-linux-amd64.txt` 锁定 57 个运行包，包含 `PyMySQL==1.2.3`、`cryptography==50.0.2`、`redis==6.4.0`，**不含** `SQLAlchemy`、`Alembic`、`DBUtils` 或 `PyJWT`。
- **Worker 大文件整包读内存与持久化临时目录**：
  - `app/domains/document_jobs/mineru_execution.py:104-111` 通过 `read_file_content(source_file)` 将最高 50 MiB 的源 PDF 整包读入内存算哈希后再写入 `source_path`；
  - `app/domains/document_jobs/execution.py:385-388` 与 `app/domains/document_jobs/table_value_column_sources.py:77-83` 通过 `read_file_content(raw_file)` 将最高 256 MiB 的 MinerU 结果 ZIP 整包读入内存后再写入 `raw_zip_path`；
  - 第一批将上传 spool 放入 `var/tmp/upload_spools` 并将 Worker `TMPDIR` 迁至持久化卷 `/app/var/tmp`，若进程被 `SIGKILL`/OOMKill 强杀，残留临时文件不会随重启清空；现有 `app/domains/files/orphan_reconciliation.py:25-50` 维护严格 6 类对象存储/元数据 `OrphanCategory` 契约，不扫描 `var/tmp`。
- **MySQL 连接管理与 Schema 初始化**：
  - `app/infrastructure/persistence/mysql/backend.py:50-84` 每次 `connect()` 均新建 PyMySQL TCP 连接并在结束时 `close()`，仅有 `connect_timeout`，缺少 `read_timeout`、`write_timeout`、TLS 与连接复用；
  - `app/infrastructure/persistence/mysql/schema.py:551-567` 每次 API 启动（`initialize=True`）均执行全量建表与列/索引维护 DDL，缺少 `schema_migrations` 版本表、迁移锁与关闭启动 DDL 的开关；
  - 既有 12 个 MySQL 单元测试直接构造 `MysqlPersistenceBackend(MysqlPersistenceConfig(...), connect_factory=...)`，其中 `tests/test_document_file_read_session.py:31,71,117` 严格断言单次 `read_session` 在退出时关闭物理连接且不跨线程复用。
- **生产启动护栏与配置可观测性**：
  - `app/main.py:27-34` 仅拦截 `production_like and jobs_access_mode == "open"`；`app/core/config.py:31` 使用 `extra="ignore"` 静默忽略拼写错误的环境变量；
  - `tests/test_fastapi_jobs_backend.py:1695-1814` 使用 `app_env="prod"` + 非 MySQL 或 15 字符 `"test-jwt-secret"` 构造 runtime 以验证 `health_service.build_dependency_checks()` 的 `readiness_blockers`，因此严厉的默认启动阻断必须避开破坏既有就绪测试契约。
- **认证与回调历史非 ASCII 缺陷及 JWT 约束**：
  - `app/services/auth/service.py:178-181` 在 `_decode_jwt()` 中对未校验字符集的 `signing_input` 调用 `.encode("ascii")` 及 `hmac.compare_digest(str, str)`，客户端发送含非 ASCII 字符的 Bearer Token 会抛未捕获 `UnicodeEncodeError`/`TypeError` 返回 HTTP 500；
  - `app/api/mineru_callback_guards.py:169` 对 `checksum` 调用 `secrets.compare_digest(str, str)`，非 ASCII `checksum` 同样触发 `TypeError` 返回 HTTP 500；
  - `app/services/auth/service.py:119-129` 签发的 JWT 未包含 `iss`、`aud`、`jti`，仅支持单密钥 `AUTH_JWT_SECRET_KEY`，轮换密钥会立即踢掉全部在线用户。

## 需求清单

### R1：Worker 大文件流式读盘与持久化临时目录陈旧清理

1. **流式落盘导出与边写边哈希**：
   - `FileUploadService` 新增 `export_file_to_path(self, record: DocumentFileRecord, target_path: Path) -> tuple[int, str]`：校验 `deletion_claim` 状态，本地存储按 1 MiB 分块拷贝、S3 按流式分块读取写入 `target_path`，同步返回 `(size_bytes, "sha256:...")`，严禁将整份文件载入内存；失败时清理不完整目标文件。
2. **切换全部 3 处大文件读盘热点**：
   - `app/domains/document_jobs/mineru_execution.py` 改用 `export_file_to_path()` 写出上传临时 PDF 并以返回的 `(size_bytes, sha256)` 校验 `upload_binding`；
   - `app/domains/document_jobs/execution.py` 普通 IR 转换分支改用 `export_file_to_path()` 写出 `raw_zip_path`；
   - `app/domains/document_jobs/table_value_column_sources.py` 新增 `export_table_value_mineru_result_to_path()` 供 `execution.py` 的 `bind_values=True` 分支流式落盘并核验 `size_bytes`/`checksum_sha256`（保留原 `read_table_value_mineru_result()` 兼容既有调用方与测试）。
3. **持久化卷陈旧临时文件安全清理**：
   - 新增独立组件 `app/domains/files/temp_cleanup.py`（`StaleTempFileCleaner`）及运维脚本 `scripts/ops/cleanup_stale_temp_files.py`；
   - 仅扫描并清理受管前缀白名单内且修改时间早于宽限期（默认复用 `orphan_reconciliation_grace_seconds = 3600` 秒）的条目：`upload_spools/upload_spool_*` 与 Worker 临时目录前缀（`document_job_mineru_*`、`document_job_ir_*`、`table_crop_*`、`page_raster_*`、`pdfinfo_env_*`、`poppler_obs_env_*`）；
   - 必须跳过符号链接与非受管文件（例如 `template_*.docx`），支持 `dry_run=True` 预览与 `dry_run=False` 执行，输出脱敏统计报告（文件数、目录数、释放字节数），不改动既有 6 类 `OrphanCategory` 公开 API。

### R2：MySQL 轻量连接池、读写超时、TLS 与可控 Schema 门禁

1. **连接超时与可选 TLS**：
   - `Settings` 与 `MysqlPersistenceConfig` 新增并强校验：`JOBS_MYSQL_READ_TIMEOUT_SECONDS`（默认 `30`）、`JOBS_MYSQL_WRITE_TIMEOUT_SECONDS`（默认 `30`）、`JOBS_MYSQL_SSL_ENABLED`（默认 `false`）、`JOBS_MYSQL_SSL_CA_PATH`（默认 `""`）、`JOBS_MYSQL_SSL_VERIFY_CERT`（默认 `true`）；启用 TLS 且配置 `ssl_ca_path` 时由 `ssl.create_default_context(cafile=...)` 构造真实 TLS 上下文传给 `pymysql.connect`。
2. **零新增依赖轻量连接池**：
   - `Settings` 新增 `JOBS_MYSQL_POOL_SIZE`（默认 `8`，`0` 关闭池化回退直连）、`JOBS_MYSQL_POOL_MAX_OVERFLOW`（默认 `8`）、`JOBS_MYSQL_POOL_RECYCLE_SECONDS`（默认 `1800`）、`JOBS_MYSQL_POOL_TIMEOUT_SECONDS`（默认 `10.0`）；
   - `MysqlPersistenceConfig.pool_size` 默认为 `0`（确保既有 12 个直接构造 `MysqlPersistenceConfig` 的测试行为 100% 不变），由 `factory.py::build_persistence_adapters()` 将 `Settings.jobs_mysql_pool_size` 注入运行时；
   - 连接池基于标准库线程安全实现：借出时检查连接存活时间（超过 `pool_recycle_seconds` 则关闭重建）与 pre-ping 探活（仅在连接实现 `ping` 时调用）；并发超出 `pool_size + pool_max_overflow` 且等待超过 `pool_timeout_seconds` 时明确抛出 `TimeoutError` 失败关闭；发生异常、回滚失败或断连时立即销毁物理连接，绝不放回池中；提供 `close()` 供进程退出释放池连接。
3. **Schema 版本记录、迁移锁与显式门禁**：
   - 在 `app/infrastructure/persistence/mysql/schema.py` 定义 `MYSQL_SCHEMA_VERSION` 常量与 `schema_migrations` 表，迁移执行前获取 MySQL 命名锁 `GET_LOCK('md2word_schema_migration', timeout)` 并在 `finally` 释放 `RELEASE_LOCK`，完成后记录/校验当前版本；
   - 新增 `JOBS_MYSQL_AUTO_SCHEMA_INIT`（默认 `true` 保兼容）：为 `false` 时，API 启动不执行任何 DDL，仅只读核对 `schema_migrations` 中已登记 `MYSQL_SCHEMA_VERSION`，缺失或表不存在时启动立即抛错失败关闭；
   - 新增独立迁移 CLI `scripts/ops/migrate_mysql_schema.py`（支持 `--check-only` 只读检查与显式执行迁移）。

### R3：生产启动配置护栏、未知环境变量告警与脱敏配置摘要

1. **生产启动配置护栏**：
   - `app/main.py::_validate_runtime_guardrails()` 在 `production_like` 下：
     - **始终硬阻断**：`jobs_access_mode == "open"`（既有）以及 `auth_jwt_secret_key`、`admin_token`、`jobs_access_token`、`jobs_mysql_password` 中任一非空值命中 `.env.example` 占位符前缀 `change-me`（不区分大小写）；
     - **显式严格模式**（`PRODUCTION_STRICT_CONFIG_GUARD`，默认 `false` 保既有 `app_env="prod"` 就绪测试兼容，`.env.example` 设为 `true` 推荐生产开启）：开启时启动即强校验 `jobs_repository_backend == "mysql"`、`document_jobs_worker_backend == "celery"`、JWT Secret 与启用的 Admin/Jobs Token 均非空且长度 ≥ 32 字符、配置 `mineru_callback_url` 时必配 `mineru_uid`、启用登录限流时若 `auth_login_trusted_proxies` 为空则拒绝启动。
2. **未知业务前缀环境变量告警**：
   - 新增纯函数检测当前 `os.environ` 中以项目保留业务前缀开头但未在 `Settings.model_fields`（及显式部署/测试白名单如 `MD2WORD_`、`MYSQL_ROOT_`、`GOLDEN_SAMPLE_`、`P2_ONLINE_`、`OPENAI_HTTP_REFERER`/`OPENAI_X_TITLE`/`OPENAI_ACCEPT_LANGUAGE`/`OPENAI_USER_AGENT`、`JOBS_WORKER_ID`/`JOBS_WORKER_POLL_INTERVAL_SECONDS`）中声明的键；
   - 在 `build_runtime()` 阶段向 `system` logger 输出脱敏 `WARNING`（仅打印排序后的变量名列表，**严禁输出任何变量值**）。
3. **脱敏启动配置摘要**：
   - 新增 `build_sanitized_startup_config_summary(settings: Settings) -> dict[str, Any]`，并在 `build_runtime(..., initialize=True)` 结束时输出单条脱敏结构化摘要日志；字段仅含非敏感开关/后端/池化/超时参数及密钥存在性与 12 位 SHA-256 指纹（绝不含密钥、密码、Token 原文或连接密码）。

### R4：认证与回调残余安全收口（零前端破坏）

1. **消除历史非 ASCII 500 缺陷**：
   - `app/services/auth/service.py::_decode_jwt()`：解析前校验 token 仅含合法 ASCII 字符并用字节级 `hmac.compare_digest` 校验签名，任何非 ASCII 或非法格式 Bearer Token 稳定返回 `401 invalid_token`；
   - `app/api/mineru_callback_guards.py::_verify_mineru_callback_checksum()`：改用 UTF-8 字节级 `secrets.compare_digest`，任何非 ASCII `checksum` 稳定返回 `403`。
2. **JWT 域声明与双密钥平滑轮换**：
   - `Settings` 新增：`AUTH_JWT_ISSUER`（默认 `"md2word"`）、`AUTH_JWT_AUDIENCE`（默认 `"md2word-api"`）、`AUTH_JWT_REQUIRE_ISS_AUD`（默认 `false` 平滑过渡）、`AUTH_JWT_PREVIOUS_SECRET_KEY`（默认 `""`）；
   - `AuthService.issue_access_token()` 始终使用主密钥签发，载荷新增 `iss`、`aud`、`jti`（每令牌唯一 UUID hex）；
   - `_decode_jwt()` 按“主密钥 → 非空 `auth_jwt_previous_secret_key`”顺序执行字节级常量时间验签；若载荷含 `iss`/`aud` 则必须精确匹配当前配置，缺失时仅在 `auth_jwt_require_iss_aud=True` 下拒绝；保持前端与运维脚本现有 Bearer 流程零改动。

## 可观察验收标准

- **AC1 → R1**：
  - `FileUploadService.export_file_to_path()` 在本地与模拟 S3 存储下按分块流式写出文件并返回精确 `(size_bytes, sha256)`，调用 `mineru_execution` 上传源 PDF 与 `execution` 普通/值列绑定 IR 转换时不再触发整包 `read_file_content()`；
  - `StaleTempFileCleaner` 在 `dry_run=True` 下零删除，在 `dry_run=False` 下精确清理超宽限期的受管前缀临时文件/目录，跳过未过宽限期条目、符号链接与非受管文件（如 `template_*.docx`）。
- **AC2 → R2**：
  - `MysqlPersistenceBackend` 启用连接池时可复用空闲连接、回收过期连接、探活剔除坏连、在异常回滚时销毁脏连、在超出并发上限后按 `pool_timeout_seconds` 抛出 `TimeoutError`，并正确传递 `read_timeout`/`write_timeout`/TLS 参数给 `pymysql.connect`；
  - `MysqlPersistenceConfig` 默认 `pool_size=0` 使 `tests/test_document_file_read_session.py` 全部既有断言零改动通过；
  - `jobs_mysql_auto_schema_init=False` 时启动零 DDL 且缺版本即失败关闭；`initialize_schema` 与 `migrate_mysql_schema.py` 获取/释放 `GET_LOCK` 并登记 `MYSQL_SCHEMA_VERSION`。
- **AC3 → R3**：
  - `production_like` 下出现 `change-me*` 占位符凭据立即阻断 `build_runtime()`；`production_strict_config_guard=True` 时逐项拦截弱密钥、非 MySQL/非 Celery、缺 `mineru_uid` 与缺可信代理配置；`tests/test_fastapi_jobs_backend.py` 原有 `app_env="prod"` 就绪测试全部继续通过；
  - 注入未知业务前缀环境变量（如 `MINERU_UPLOAD_HOST_ALLOWLST`）时记录 `WARNING` 且日志中仅含键名不含敏感值；启动摘要日志包含预期结构字段且经断言不含任何明文密钥/密码。
- **AC4 → R4**：
  - 携带含非 ASCII 字符的 `Authorization: Bearer ...` 请求稳定返回 `401 invalid_token`（非 500）；携带含非 ASCII 字符 `checksum` 的 MinerU 回调稳定返回 `403`（非 500）；
  - 新签发 JWT 包含 `iss`、`aud`、`jti`；错误 `iss`/`aud` 均被拒绝；缺 `iss`/`aud` 旧 Token 在 `AUTH_JWT_REQUIRE_ISS_AUD=false` 下兼容通过、为 `true` 时拒绝；配置 `AUTH_JWT_PREVIOUS_SECRET_KEY` 时旧密钥签发的未过期 Token 可正常验签，新签发始终使用主密钥。
- **AC5 → 边界守恒**：
  - 零新增第三方依赖（`requirements.txt` 与 `requirements/locks/cp311-linux-amd64.txt` 不变，`tests/test_runtime_dependency_declarations.py` 通过）；无前端改动；无 `.github/workflows` 或自动 CI 配置；不破坏既有 6 类 `OrphanCategory` 契约与 OpenAPI 快照（若有变更须同步核对）；全部改动通过 `check_repository_hygiene.py`。

## 不在范围内

- 不新增任何 Python 第三方依赖（不引入 SQLAlchemy、Alembic、DBUtils、PyJWT）；
- 不改前端代码与浏览器登录协议（不改 `localStorage` → HttpOnly Cookie / Refresh Token 轮换）；
- 不做跨 Repository Unit of Work、Transactional Outbox、文件上传数据库 `writing` claim 或多节点 Startup Recovery Leader Election（留待 Batch 3）；
- 不拆独立 Converter 容器、不拆 `AppRuntime` / `files/service.py` / `Settings` 嵌套结构；
- 不新增 `.github/workflows`、GitHub Actions、分支保护或自动合并门禁；不操作生产环境、不提交、不推送。

## 关键默认值与确认项（随本规划一并评审）

1. **MySQL 连接池默认策略**：`Settings.jobs_mysql_pool_size` 默认 `8`（`pool_max_overflow=8`、`pool_recycle=1800s`、`read/write_timeout=30s`），`MysqlPersistenceConfig.pool_size` 默认 `0` 保持既有直连测试兼容，并允许线上通过 `JOBS_MYSQL_POOL_SIZE=0` 一键回退直连。
2. **MySQL 自动 DDL 开关默认值**：`JOBS_MYSQL_AUTO_SCHEMA_INIT` 默认 `true` 保持现有启动行为兼容，生产可按发布流程切换为 `false` 配合 `scripts/ops/migrate_mysql_schema.py` 独立执行迁移。
3. **生产严格配置护栏默认策略**：占位符密钥（`change-me*`）在 `production_like` 下**默认硬阻断**；更全面的严格生产合同通过 `PRODUCTION_STRICT_CONFIG_GUARD`（代码默认 `false` 保现有测试兼容，`.env.example` 默认 `true` 供生产开启）控制。
4. **JWT `iss`/`aud` 过渡策略**：新签发立即写入 `iss`/`aud`/`jti`，校验侧若存在即强校验，对未到期旧 Token 的缺失声明默认由 `AUTH_JWT_REQUIRE_ISS_AUD=false` 平滑过渡（待一个令牌周期后可在 `.env` 置 `true` 收紧）。
