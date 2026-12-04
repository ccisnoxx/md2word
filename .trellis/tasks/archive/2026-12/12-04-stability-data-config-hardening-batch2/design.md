# 第二批稳定性、数据边界与配置加固（技术设计）

## 1. 模块边界总览

本批全部 4 项加固均位于后端基础设施与应用边界层，**零新增第三方依赖**、**零前端协议变更**、彼此解耦且每项均支持环境变量应急回退：

| 模块 | 责任 Owner | 核心改动 |
|---|---|---|
| M1 Worker 流式读盘 & 临时清理 | `app/domains/files/service.py`、`app/domains/files/temp_cleanup.py`（新）、`scripts/ops/cleanup_stale_temp_files.py`（新）、`mineru_execution.py`、`execution.py`、`table_value_column_sources.py` | 新增 `export_file_to_path()` 替换 3 处巨型 `read_file_content()`；新增受管前缀白名单的陈旧临时文件清理器与 CLI |
| M2 MySQL 连接池、超时、TLS 与 Schema 门禁 | `app/infrastructure/persistence/mysql/backend.py`、`schema.py`、`factory.py`、`scripts/ops/migrate_mysql_schema.py`（新）、`app/core/config.py` | 标准库有界连接池、读写超时、TLS 上下文、`schema_migrations` 版本表 + `GET_LOCK` 迁移锁 + `JOBS_MYSQL_AUTO_SCHEMA_INIT` 开关 |
| M3 生产护栏、误配检测与启动摘要 | `app/core/startup_guard.py`（新）、`app/core/config.py`、`app/main.py`、`.env.example` | 占位符密钥默认阻断、可选严格生产配置护栏、未知业务前缀环境变量告警、脱敏启动配置摘要 |
| M4 认证与回调残余收口 | `app/services/auth/service.py`、`app/api/mineru_callback_guards.py`、`app/core/config.py` | 非 ASCII Token/checksum 字节级安全比较、`iss`/`aud`/`jti` 域约束、`AUTH_JWT_PREVIOUS_SECRET_KEY` 双密钥轮换 |

---

## 2. M1：Worker 流式读盘与持久化卷陈旧临时文件清理

### 2.1 `FileUploadService.export_file_to_path()`

在 `app/domains/files/service.py` 新增：

```python
def export_file_to_path(self, record: DocumentFileRecord, target_path: Path) -> tuple[int, str]:
    """按 1 MiB 分块将对象流式导出到目标路径，并同步返回 (size_bytes, 'sha256:...')。"""
```

- 前置检查与 `read_file_content()` 一致：`record.deletion_claim is not None` 抛 `ApplicationError("conflict", "文件已预留删除，不能读取。")`。
- 写入方式：
  - **S3 存储**：调用 `self._s3_client().get_object(Bucket=..., Key=...)["Body"]`，通过 `body.iter_chunks(chunk_size=_STREAM_CHUNK_BYTES)`（兼容无 `iter_chunks` 的 fake body，退回 `while chunk := body.read(_STREAM_CHUNK_BYTES)`）逐块写入 `target_path` 并更新 `hashlib.sha256()`，`finally` 关闭 `body`；
  - **本地存储**：通过 `self.resolve_file_object_path(record).open("rb")` 按 `_STREAM_CHUNK_BYTES`（1 MiB）分块拷贝并同步更新 `sha256`；
  - 写入前确保 `target_path.parent.mkdir(parents=True, exist_ok=True)`，任何异常均 `target_path.unlink(missing_ok=True)` 后原样重抛，不留半成品。

### 2.2 切换 3 处大文件读盘热点

1. **`app/domains/document_jobs/mineru_execution.py:102-112`**：
   - 将 `source_bytes = self.file_service.read_file_content(source_file)` + `hashlib.sha256` + `source_path.write_bytes` 替换为：
     `source_size, source_sha256 = self.file_service.export_file_to_path(source_file, source_path)`；
   - 保持 `upload_binding` 判断条件 `(source_size, source_sha256) == (source_file.size_bytes, source_file.checksum_sha256)` 语义完全一致；
   - 兼容未实现 `export_file_to_path` 的历史 mock `file_service`？不留静默魔改，只针对实际 `FileUploadService` 或测试夹具统一支持（或核实相关单测是否用 `FileUploadService` 真实对象）。
2. **`app/domains/document_jobs/execution.py:385-388`**：
   - 普通分支将 `raw_bytes = self.file_service.read_file_content(raw_file)` + `raw_zip_path.write_bytes(raw_bytes)` 替换为 `self.file_service.export_file_to_path(raw_file, raw_zip_path)`。
3. **`app/domains/document_jobs/table_value_column_sources.py:54-91`**：
   - 新增 `export_table_value_mineru_result_to_path(job, raw_file, *, target_path, job_repository, file_repository, file_service) -> bool`：先 `ensure_table_value_mineru_result_current` 与绑定字段校验 → `size_bytes, actual_sha256 = file_service.export_file_to_path(snapshot, target_path)` → 再次 `ensure_table_value_mineru_result_current` → 校验 `size_bytes == snapshot.size_bytes` 及 `actual_sha256 == snapshot.checksum_sha256`（不一致时删除 `target_path` 并抛 `_input_failure("mineru_raw_result_content_mismatch")`）；
   - `execution.py:350-355` 切换调用 `export_table_value_mineru_result_to_path(..., target_path=raw_zip_path)`；原 `read_table_value_mineru_result()` 保持向后兼容。

### 2.3 受控陈旧临时文件清理器 `app/domains/files/temp_cleanup.py`

- **受管范围（严格白名单，绝不泛扫）**：
  - 目录 1：`settings.tmp_dir / "upload_spools"` 下匹配前缀 `upload_spool_` 的**常规文件**；
  - 目录 2：`settings.tmp_dir` 根目录下匹配前缀元组 `("document_job_mineru_", "document_job_ir_", "table_crop_", "page_raster_", "pdfinfo_env_", "poppler_obs_env_")` 的**子目录**（对应 Worker `TMPDIR=/app/var/tmp` 及 `pdfinfo`/取证临时目录）。
- **安全边界**：
  - 使用 `os.lstat` / `path.is_symlink()` 检查，**遇到符号链接一律跳过并计入 `skipped_symlinks`，绝不跟随删除**；
  - 目录内深度清理同样先拒绝符号链接再 `shutil.rmtree`（或安全递归删除）；
  - 仅删除 `mtime <= now - timedelta(seconds=grace_seconds)` 的陈旧条目（目录按目录及其直接子项最新 `mtime` 取较大值判定，避免误删仍在写入中的长任务目录！）；
  - 不触碰 `template_*.docx` 或其他未登记文件；
  - 提供独立 CLI `scripts/ops/cleanup_stale_temp_files.py`（默认 `--dry-run`，需显式传 `--execute` 才删除，支持 `--grace-seconds`）。

---

## 3. M2：MySQL 轻量连接池、超时、TLS 与可控 Schema 门禁

### 3.1 `MysqlPersistenceConfig` 与连接参数

在 `app/infrastructure/persistence/mysql/backend.py` 扩展 `MysqlPersistenceConfig`（全部新增字段带默认值，旧调用零破坏）：

```python
@dataclass(frozen=True, slots=True)
class MysqlPersistenceConfig:
    host: str
    port: int
    user: str
    password: str
    database: str
    charset: str = "utf8mb4"
    connect_timeout_seconds: int = 10
    read_timeout_seconds: int = 30
    write_timeout_seconds: int = 30
    pool_size: int = 0  # 默认 0 保持既有直连单测兼容；Settings 默认注入 8
    pool_max_overflow: int = 8
    pool_recycle_seconds: int = 1800
    pool_timeout_seconds: float = 10.0
    ssl_enabled: bool = False
    ssl_ca_path: str = ""
    ssl_verify_cert: bool = True
    auto_schema_init: bool = True
```

- `_build_pymysql_connection()`：
  - 传递 `connect_timeout`、`read_timeout`、`write_timeout`；
  - 当 `ssl_enabled=True` 时，使用标准库 `ssl.create_default_context(cafile=self.config.ssl_ca_path or None)`：
    - `ssl_verify_cert=True`（默认）：开启 `CERT_REQUIRED` 与 `check_hostname=True`；
    - `ssl_verify_cert=False`：显式关闭 hostname 校验与证书校验（仅自签测试场景）；
    - 将 `ssl=ssl_context` 传入 `pymysql.connect(...)`。

### 3.2 线程安全有界连接池 `_MysqlConnectionPool`

- 仅当 `config.pool_size > 0` 时启用，内部基于 `threading.Condition` + `collections.deque[_PooledConnection]`（记录 `connection` 与 `created_at: float`）实现：
  - 容量上限：`max_total = pool_size + pool_max_overflow`，追踪 `checked_out` 计数与空闲队列长度；
  - **借出 `acquire()`**：
    1. 锁内循环尝试从空闲队列弹出连接：若 `now - entry.created_at >= pool_recycle_seconds`，在锁外安全关闭并销毁、减少总计数，继续尝试；
    2. 对弹出的候选空闲连接，在锁外执行 pre-ping（若连接具有 `ping` 方法则调用 `connection.ping(reconnect=False)`；失败则销毁并重取/新建，绝不向业务返回已断开的僵尸连接）；
    3. 空闲队列为空且当前总连接数 `< max_total`：占位计数后在锁外调用 `_connect_factory()` 新建连接（若建连失败释放占位计数并原样抛异常）；
    4. 达到 `max_total` 上限：在 `Condition.wait(remaining)` 上等待直到有连接归还或超过 `pool_timeout_seconds`，超时抛 `TimeoutError("MySQL 连接池已满，获取连接超时。")`；
  - **归还 `release(connection, *, broken: bool)`**：
    - 若 `broken=True`（事务异常/回滚异常）、连接超出 `pool_recycle_seconds`、或空闲池已满（`len(idle) >= pool_size`，即 overflow 连接）或连接池已关闭：直接关闭物理连接并释放总计数；
    - 否则放回空闲队列并 `notify()` 一个等待线程；
  - **兼容 `connect()` 与 `read_session()`**：
    - `pool_size <= 0`：100% 沿用原“每次建连、退出即 `close()`”逻辑（`tests/test_document_file_read_session.py` 零变动通过）；
    - `pool_size > 0`：`connect()` 与 `read_session()` 从池借出物理连接，正常结束归还池（overflow 连接直接关闭），异常/回滚路径标记 `broken=True` 立即销毁物理连接。
  - **生命周期释放**：`MysqlPersistenceBackend.close()` 关闭所有空闲连接并标记池已关闭；在 FastAPI `lifespan` 退出阶段安全调用（若后端提供 `close()`）。

### 3.3 Schema 版本记录、迁移锁与 `JOBS_MYSQL_AUTO_SCHEMA_INIT`

- 在 `app/infrastructure/persistence/mysql/schema.py` 中：
  - 新增常量 `MYSQL_SCHEMA_VERSION = "2026.12.04-v1"` 与锁名 `MYSQL_SCHEMA_MIGRATION_LOCK_NAME = "md2word_schema_migration"`；
  - 新增建表语句 `schema_migrations`（列：`version VARCHAR(64) PRIMARY KEY`, `applied_at VARCHAR(64) NOT NULL`）；
  - `initialize_schema(connection, *, use_lock: bool = True, lock_timeout_seconds: int = 30)`：
    - 若连接支持 `SELECT GET_LOCK(%s, %s)`（真实 MySQL 返回 `1`；fake MySQL 可控兼容）：获取迁移锁，未获锁（返回 `0` 或 `None`）抛 `RuntimeError("获取 MySQL schema 迁移锁超时。")`；
    - 顺序执行既有 DDL + 列/索引维护，并 `INSERT INTO schema_migrations (version, applied_at) VALUES (%s, %s) ON DUPLICATE KEY UPDATE applied_at = applied_at`；
    - `finally` 执行 `SELECT RELEASE_LOCK(%s)`。
  - 新增只读校验函数 `verify_schema_version(connection) -> None`：查询 `SELECT version FROM schema_migrations WHERE version = %s`，表不存在或版本缺失时抛出明确 `RuntimeError`（提示运行 `scripts/ops/migrate_mysql_schema.py`），**不执行任何 DDL**；
  - `MysqlPersistenceBackend.__init__(..., initialize=True)`：
    - 当 `initialize=True` 且 `config.auto_schema_init=True`：执行 `initialize_schema()`；
    - 当 `initialize=True` 且 `config.auto_schema_init=False`：执行 `verify_schema_version()`（零 DDL，仅校验版本）；
    - 当 `initialize=False`（如 Worker 进程）：不执行 DDL 也不做冗余写操作，保持既有 `test_worker_template_bootstrap.py` 合同。
  - 新增独立迁移脚本 `scripts/ops/migrate_mysql_schema.py`：读取 `Settings`，仅在 `jobs_repository_backend == "mysql"` 时运行，支持 `--check-only` 与正式迁移并打印当前/目标版本。

---

## 4. M3：生产启动配置护栏、未知环境变量告警与脱敏配置摘要

新增专用纯逻辑模块 `app/core/startup_guard.py`（避免 `app/main.py` 膨胀）：

### 4.1 分层启动护栏 `validate_runtime_guardrails(settings: Settings)`

1. **始终生效的 `production_like` 硬阻断**：
   - `settings.jobs_access_mode == "open"`（沿用原报错文案）；
   - 占位符凭据阻断：检查 `auth_jwt_secret_key`、`admin_token`、`jobs_access_token`、`jobs_mysql_password`，若去除空白后小写值以 `"change-me"` 开头，立即抛出 `RuntimeError`（仅指明变量名，**绝不回显凭据值**）。
2. **显式严格模式（`settings.production_like and settings.production_strict_config_guard`）**：
   - `jobs_repository_backend != "mysql"` → 阻断；
   - `document_jobs_worker_backend != "celery"` → 阻断；
   - `len(auth_jwt_secret_key.strip()) < 32` → 阻断；
   - 当 `jobs_access_mode == "token"` 时 `len(jobs_access_token.strip()) < 24` → 阻断；
   - 当 `jobs_access_mode == "admin"` 或 `jobs_ops_access_mode == "admin"` 时 `len(admin_token.strip()) < 24` → 阻断；
   - 当 `mineru_callback_url.strip()` 非空且 `mineru_uid.strip()` 为空（且无运行时文件，或静态配置缺失）→ 阻断（注：若已配置运行时文件 `mineru_config.json`，在 `validate_runtime_guardrails` 中只对静态明显缺失给提示或核对有效配置；为避免 `build_runtime` 前置护栏访问磁盘文件，可允许通过有效配置校验或在缺失环境变量且无运行时文件时阻断！）；
   - 当 `auth_login_rate_limit_enabled` 为 `True` 且 `auth_login_trusted_proxies.strip()` 为空 → 阻断（直接把 Batch 1 留下的 C1 上线门槛纳入严格生产护栏！）。

### 4.2 未知业务前缀环境变量告警 `detect_unknown_env_vars(environ, settings_cls=Settings) -> tuple[str, ...]`

- 已知声明字段集合：`{name.upper() for name in settings_cls.model_fields}` ∪ 显式允许的既有运维/测试/部署外部变量集合（如 `MD2WORD_*`、`MYSQL_ROOT_PASSWORD`、`GOLDEN_SAMPLE_*`、`P2_ONLINE_*`、`OPENAI_HTTP_REFERER`、`OPENAI_X_TITLE`、`OPENAI_ACCEPT_LANGUAGE`、`OPENAI_USER_AGENT`、`JOBS_WORKER_ID`、`JOBS_WORKER_POLL_INTERVAL_SECONDS`、`MINERU_CALLBACK_TOKEN`、`MINERU_CALLBACK_TOKEN_QUERY_NAME`）；
- 扫描 `environ` 中命中项目业务前缀（`APP_`、`JOBS_`、`AUTH_`、`MINERU_`、`DOCUMENT_JOBS_`、`TRANSLATION_`、`OPENAI_`、`OSS_`、`PDF_`、`POPPLER_`、`WORD_PREVIEW_`、`STARTUP_RECOVERY_`、`RENDER_`、`IMAGE_`、`DOCX_`、`FILE_`、`INTEGRATION_`、`PUBLIC_DEPLOYMENT_`、`PRODUCTION_`）但不在上述集合的键名；
- 若非空，向 `system` logger 输出 `WARNING`（仅打印排序后的键名，不打印值）。

### 4.3 脱敏启动配置摘要 `build_sanitized_startup_config_summary(settings: Settings) -> dict[str, Any]`

输出字段全部为非敏感元数据或短指纹（SHA-256 前 12 位 hex）：
- `app_env`、`public_deployment_mode`、`production_like`、`production_strict_config_guard`
- `repository_backend`、`artifact_backend`、`worker_backend`
- `mysql_pool_size`、`mysql_ssl_enabled`、`mysql_auto_schema_init`
- `jobs_access_mode`、`jobs_ops_access_mode`
- `jwt_secret_configured`、`jwt_secret_fingerprint`、`jwt_previous_secret_configured`、`jwt_require_iss_aud`
- `login_rate_limit_enabled`、`login_trusted_proxies_count`
- `mineru_upload_hosts_count`、`mineru_upload_trust_env`、`mineru_callback_configured`
- `translation_provider_backend`、`word_preview_backend`、`startup_recovery_mode`、`startup_recovery_gate_ready`

---

## 5. M4：认证与回调残余安全收口

### 5.1 字节级安全比较消除非 ASCII 500

- **`app/services/auth/service.py::_decode_jwt()`**：
  - `split(".", 2)` 后，校验 `encoded_header`、`encoded_payload`、`encoded_signature` 均为纯 ASCII 字符串（`token.isascii()`，否则立刻抛 `TokenValidationError("invalid_token", "token 格式无效。")`）；
  - 签名计算使用 `signing_input.encode("ascii")`（已前置保证纯 ASCII，绝不抛 `UnicodeEncodeError`），比对使用 `hmac.compare_digest(encoded_signature.encode("ascii"), expected_signature.encode("ascii"))`。
- **`app/api/mineru_callback_guards.py::_verify_mineru_callback_checksum()`**：
  - 将第 169 行改为 `secrets.compare_digest(checksum.strip().lower().encode("utf-8"), expected.lower().encode("utf-8"))`，彻底消除非 ASCII `checksum` 触发 `TypeError -> 500`。

### 5.2 JWT 域声明与双密钥平滑轮换

- **`app/core/config.py`** 新增：
  - `auth_jwt_issuer: str = "md2word"`
  - `auth_jwt_audience: str = "md2word-api"`
  - `auth_jwt_require_iss_aud: bool = False`
  - `auth_jwt_previous_secret_key: str = ""`
- **`AuthService.issue_access_token()`**：
  - 新增载荷字段：`"iss": self.settings.auth_jwt_issuer`、`"aud": self.settings.auth_jwt_audience`、`"jti": uuid4().hex`（原有字段全部保留）。
- **`AuthService._decode_jwt()`**：
  - 构造候选密钥列表 `[primary_secret]`，若 `auth_jwt_previous_secret_key.strip()` 非空且不同于主密钥则追加；
  - 对全部候选密钥依次用字节级 `hmac.compare_digest` 验证签名，全部不匹配抛 `TokenValidationError("invalid_token", "token 签名无效。")`；
  - 校验 `iss` 与 `aud`：
    - 若 `"iss"` in payload：必须为字符串且等于 `self.settings.auth_jwt_issuer`，否则抛 `invalid_token`；若缺失且 `self.settings.auth_jwt_require_iss_aud` 为 `True`，抛 `invalid_token`；
    - 若 `"aud"` in payload：必须为字符串且等于 `self.settings.auth_jwt_audience`，否则抛 `invalid_token`；若缺失且 `self.settings.auth_jwt_require_iss_aud` 为 `True`，抛 `invalid_token`。

---

## 6. 兼容性、风险权衡与回退策略

| 风险点 | 缓解与权衡 | 回退方式 |
|---|---|---|
| MySQL 连接池在长时间空闲后被服务端 `wait_timeout` 断开 | 每次借出执行 `pool_recycle_seconds`（默认 1800s）检查与 `ping(reconnect=False)` 探活，失效即销毁重建 | 设 `JOBS_MYSQL_POOL_SIZE=0` 零代码退回逐次直连 |
| 关闭 API 自动 DDL 后忘记先跑迁移脚本 | API 启动时 `verify_schema_version()` 立即失败关闭并提示明确迁移命令；默认仍为 `true` 平滑过渡 | 设 `JOBS_MYSQL_AUTO_SCHEMA_INIT=true` 恢复原启动行为 |
| 生产开启 `PRODUCTION_STRICT_CONFIG_GUARD=true` 拦截了存量旧配置 | 代码默认 `false`，仅 `.env.example` 与运维确认就绪后开启；占位符 `change-me*` 始终拦截 | 临时设 `PRODUCTION_STRICT_CONFIG_GUARD=false` |
| 启用 `AUTH_JWT_REQUIRE_ISS_AUD=true` 过早踢掉未到期旧 Token | 默认 `false` 兼容存量旧 Token，待超过一个 `AUTH_ACCESS_TOKEN_EXPIRE_MINUTES` 周期后再开启 | 设 `AUTH_JWT_REQUIRE_ISS_AUD=false` |
| 陈旧临时文件清理误删活跃长任务文件 | 严格限定 7 个受管前缀 + 跳过符号链接 + 按目录及子项最新 `mtime` 核对宽限期（默认 3600s）+ 默认 `--dry-run` | 仅手动/运维显式执行，不自动强删未确认目录 |
