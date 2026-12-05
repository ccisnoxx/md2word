# Runtime Configuration

本文记录 MinerU 账号 UID 与 API 密钥绑定的运行时轮换合同。其权威实现位于 `app/domains/mineru/config.py`，API、Worker、callback 验签、健康检查和业务门禁不得各自重新实现配置优先级。

## Scenario: MinerU 账号与密钥运行时轮换

### 1. Scope / Trigger

- 触发条件：修改 MinerU UID/密钥读取、管理员配置接口、MinerU 客户端创建、callback checksum、健康就绪状态、PDF 上传/恢复门禁或部署共享 volume。
- 核心不变量：API 密钥与 UID 是一组原子绑定；运行时文件存在后是唯一权威来源，文件损坏、缺字段、格式非法或不可读时明确失败，绝不混用或静默使用旧环境变量。

### 2. Signatures

- 配置服务：`MinerUConfigService.get_effective_config() -> EffectiveMinerUConfig`。
- 更新服务：`MinerUConfigService.update_credentials(*, api_token: str, uid: str, updated_by: str) -> EffectiveMinerUConfig`。
- 管理员读取：`GET /api/v1/mineru-config`。
- 管理员覆盖：`PUT /api/v1/mineru-config`，请求为 `{"api_token": "<new-secret>", "uid": "<new-account-id>"}`。
- 运行时文件：`Settings.data_path / "config/mineru_config.json"`。

### 3. Contracts

- `api_token` 与 `uid` 去除首尾空白后长度必须分别为 `1..4096`、`1..256`；PUT 必须同时提交，不提供单项更新、清空、历史、回滚或外部有效性测试。
- 文件必须是严格 JSON 对象，只含必填字段 `api_token`、`uid`、`updated_at`、`updated_by`；未知字段或缺少任一绑定字段都视为损坏。
- 文件不存在时才共同读取 `MINERU_API_TOKEN` 与 `MINERU_UID`；合法文件中的完整绑定始终共同覆盖环境变量。
- 写入使用同目录临时文件和原子替换，目标文件在支持 POSIX 权限的平台上为 `0600`，不保留备份或旧绑定。
- GET/PUT 响应只含 `api_token_configured`、`uid_configured`、`source`、`updated_at`、`updated_by`，不得返回 UID、密钥、脱敏片段、长度、指纹或请求体。
- 更新审计固定为 `action=mineru_config.update`、`target_type=mineru_config`、`target_id=default`，详情只含 `{"api_token_configured": true, "uid_configured": true}`；actor、时间和 `trace_id` 由审计记录承载。
- `DocumentJobExecutionService` 在每次创建新 `MinerUClient` 时调用同一个 resolver，并同时传入 `api_token` 与 `uid`；已经创建的客户端保持原绑定。
- callback checksum 每次先通过同一个 resolver 确认运行时绑定可读；payload 未携带 UID 时读取配置 UID，payload 自带 UID 时沿用官方 callback 合同，但损坏文件仍优先明确失败。

### 4. Validation & Error Matrix

- 运行时文件不存在 -> 分别使用去除空白后的 `MINERU_API_TOKEN` 与 `MINERU_UID`，并按实际值返回两项配置状态。
- 文件 JSON 损坏、缺少绑定字段、字段非法、不可读或目标是损坏符号链接 -> 抛出 `MinerUConfigError`；HTTP 返回 `503/mineru_config_invalid`，健康状态记录同名异常且不得混用或回退环境变量。
- PUT 任一字段缺失、空白、超长或含未知字段 -> `422/validation_error`；该接口的校验响应不得包含 Pydantic 原始 `input`。
- 原子写入失败 -> `503/service_unavailable`，不得声称更新成功。
- 文件写入成功但审计失败 -> 保留新文件并返回明确 `503/service_unavailable`；管理员刷新后可确认新的更新时间和更新人。
- 保存流程 -> 只做本地校验、持久化和审计，不调用 MinerU 或其他外部接口。

### 5. Good/Base/Bad Cases

- Good：管理员覆盖完整绑定后，后续 API 和 Celery Worker 新建的客户端无需重启即读取新 UID 与密钥，callback fallback、健康和业务门禁使用同一结论。
- Base：从未通过配置中心保存时，现有部署继续共同读取 `MINERU_API_TOKEN` 与 `MINERU_UID`，响应只显示 `source=settings` 和两项配置状态。
- Bad：只更新密钥或 UID；捕获运行时文件解析异常后混用环境变量；在响应、日志或审计中写入 UID/密钥片段；保存时发送 MinerU 测试请求；为轮换保留旧绑定副本。

### 6. Tests Required

- `tests.test_mineru_config`：断言两项环境变量 fallback、完整文件优先、任一空白拒绝、缺 UID 不混用、严格解析、损坏符号链接不回退、原子覆盖、无备份和 `0600`。
- `tests.test_fastapi_jobs_backend`：断言 admin 权限、响应/422/审计不泄露 UID 或密钥、健康与门禁一致、callback fallback、正式客户端工厂即时读取完整绑定、旧客户端不变、损坏文件和审计失败语义。
- `tests.test_openapi_export`：断言 `/api/v1/mineru-config` 及安全响应字段，并保持 `docs/api/openapi.json` 最新。
- 前端单测：断言 API method/path、两个字段必须绑定提交、独立页面不提供回显/清空/测试、保存成功清空两个输入、导航和诊断路由指向 `/settings/mineru`。
- 发布前运行 `.venv/bin/python scripts/ops/check_release.py` 和 `npm --prefix frontend run build`。

### 7. Wrong vs Correct

#### Wrong

```python
try:
    token, uid = read_runtime_file()
except Exception:
    token = settings.mineru_api_token
    uid = settings.mineru_uid
```

#### Correct

```python
config = runtime.mineru_config_service.get_effective_config()
client = MinerUClient(api_token=config.api_token, user_token=config.uid or "", ...)
```

只有 `FileNotFoundError` 表示配置中心尚未接管；其他读取或解析失败必须继续作为明确错误传播，禁止从运行时文件和环境变量拼接绑定。

## Scenario: Poppler 门禁、单栏渲染策略、降级预算与代次配额

- 生产判断只有 `Settings.production_like` 一处：`APP_ENV` 不属于 `dev`、`local`、`test`，或 `PUBLIC_DEPLOYMENT_MODE=single_tenant_public`。
- `pdf_crop.poppler_tools_available()` 是工具判断的唯一实现。生产环境缺失时 `/health/ready` 报阻断项 `pdf_crop_tools_missing`，`run_document_worker.main()` 在启动 Celery 前抛错；开发环境只告警。不得放进 `worker_ready` 信号：Celery 的 `Signal.send` 会捕获接收方异常，Worker 仍继续运行。
- `DEFAULT_RENDER_LAYOUT_STRATEGY`（默认 `"strict_single_column/v1"`，可选 `"single_column_flow/v1"` / `"legacy_source_layout/v1"`）控制新任务默认冻结的 Word 输出排版策略；历史已冻结任务继续按其 `request_snapshot.layout_strategy`（缺失为 `legacy_source_layout/v1`）执行与验真。
- `RENDER_WIDE_TABLE_LANDSCAPE_ENABLED`（默认 `true`）控制新建任务在 `strict_single_column/v1` 下是否冻结启用超宽表自动单表横向单栏节（`request_snapshot.wide_table_landscape_enabled`；历史无此键的任务默认 `false` 保持零漂移，且在 `single_column_flow/v1` / `legacy_source_layout/v1` 下不生效）。
- 图片双层资源预算配置（全部在 `Settings` 构造时强校验，经 `Settings.image_resource_budget()` 封装为不可变 `ImageResourceBudget` 并同步注入入库 `MinerUToDocumentIRService` 与渲染 `DocumentIRRenderOptions`）：
  - `IMAGE_MAX_PIXELS`（默认 `25_000_000`，范围 `100_000..100_000_000`）：单图像素软上限（入库超限触发确定性等比缩放；硬解压炸弹红线仍为 `89_478_485`，超红线在 `load()` 前直接拒收）。
  - `IMAGE_MAX_WIDTH` / `IMAGE_MAX_HEIGHT`（默认各 `12_000`，范围 `256..32_768`）：单图单边像素上限。
  - `IMAGE_MAX_DECODED_BYTES`（默认 `64 MiB`，范围 `1 MiB..512 MiB`）：单图及并排图片组估算解码内存上限。
  - `IMAGE_MAX_GROUP_BYTES`（默认 `32 MiB`，范围 `1 MiB..256 MiB`）：并排图片组原始字节总上限，超限时在 `single_column_readable/v2` 下退回流式顺序单图（`image_group_budget_exceeded`）。
  - `DOCX_MAX_MEDIA_BYTES`（默认 `128 MiB`，范围 `4 MiB..512 MiB`）：单份 DOCX 累计嵌入媒体字节硬上限（含正文图、占位图、页眉 Logo），超限以 `ir_docx_integrity:docx_media_budget_exceeded` 失败关闭。
- `PAGE_DEGRADATION_MAX_RATIO`（默认 `0.5`，范围 `(0, 1]`）、`PAGE_DEGRADATION_ALLOW_SINGLE_PAGE`（默认 `false`）由 `build_runtime` 经 `app/composition/document_pipeline.py` 构造为 `PageDegradationPolicy` 并注入 converter，Worker 读取同一实例。单页文档只看开关，不看比例。
- 渲染降级预算配置（均在 `Settings` 构造时强校验）：
  - `RENDER_DEGRADATION_MAX_ATTEMPTS`（默认 `5`，范围 `0..20`）：设为 `0` 时关闭全部渲染阶段降级（含单栏对象预检与写期对象/页级降级）；非零时约束页级降级轮数上限。
  - `RENDER_OBJECT_DEGRADATION_MAX_ROUNDS`（默认 `32`，范围 `1..32`）：约束单栏策略族写期对象级降级的动态轮数硬上限，与 `review_content.py::MAX_DEGRADATION_CHAIN_HOPS = 32` 对齐。
  - `RENDER_DEGRADATION_TIME_BUDGET_SECONDS`（默认 `120.0`，范围 `1.0..600.0`）：约束单次任务渲染对象预检与写期降级重渲染的累计耗时预算；超预算时失败关闭，不输出未经验真的残缺 DOCX。
- 任务失败重试与人工新代配额配置（零 DDL 迁移，新计数存入 `DocumentJobRecord` JSON `payload`，`retry_count` 保持单调总代次号）：
  - `P0_DOCUMENT_JOB_MAX_RETRIES`（默认 `2`）：约束单个任务在**当前人工代次内**的技术失败重试上限（`current_generation_retry_count`）；人工新代接纳后归零，不因技术重试耗尽人工新代机会。
  - `DOCUMENT_JOB_MAX_MANUAL_GENERATIONS`（默认 `5`，范围 `0..20`）：约束任务允许的人工新代上限（`manual_generation_count`，覆盖普通新代与 `replay_table_value_columns` 同包重放）。
  - `DOCUMENT_JOB_MAX_TOTAL_GENERATIONS`（默认 `20`，范围 `1..50`）：约束任务 `retry_count` 单调总代次的安全硬上限，同时保护失败重试与人工新代。
- 翻译超长单元、表格上下文三态与大文档复核索引缓存配置（均在 `Settings` 构造时强校验，零 DDL，均可按需即时回滚）：
  - `TRANSLATION_OVERSIZED_ITEM_POLICY`（默认 `"split_or_preserve"`，可选 `"strict"`）：控制不可安全拆分的超长受保护翻译单元策略；设为 `"strict"` 即刻退回失败关闭（`translation_request_budget_exceeded`）。
  - `TRANSLATION_MAX_CHUNKS_PER_ITEM`（默认 `32`，范围 `2..256`）：单个超长翻译单元允许拆分的最大分片数上限。
  - `TRANSLATION_TABLE_CONTEXT_MODE`（默认 `"best_effort"`，可选 `"off"` / `"strict"`）：表格翻译上下文三态总开关；未显式覆盖时兼容旧 `TRANSLATION_TABLE_CONTEXT_ENABLED`（`false -> "off"`，`true -> "best_effort"`），统一通过 `Settings.effective_translation_table_context_mode` 解析。
  - `TRANSLATION_TABLE_CONTEXT_MAX_TABLE_CHARS`（默认 `64_000`，范围 `1024..2_000_000`）：单张表格完整上下文字符预算上限，`best_effort` 下超限逐表回退。
  - `REVIEW_MANIFEST_CACHE_SIZE`（默认 `16`，范围 `0..128`）：进程内 `ReviewManifestCache` 有界 LRU 槽位数；设为 `0` 即刻关闭缓存退回逐次构建。
- **第一批安全与稳定性加固配置（`app/core/config.py` / `app/workers/celery_app.py` / `docker/prod/docker-compose.yml`）**：
  - MinerU 上传出站：`MINERU_UPLOAD_HOST_ALLOWLIST`（默认 `"mineru.net,cdn-mineru.openxlab.org.cn,aliyuncs.com"`，上线后按实测上传桶域名进一步收紧）、`MINERU_UPLOAD_TRUST_ENV`（默认 `false`，控制 `_MinerUUploadSession` 是否继承环境代理）。
  - Poppler 隔离：`app/infrastructure/poppler_runner.py` 是仓库全部三处 Poppler 调用（`files/validation.py`、`pdf_crop.py`、`pdf_value_column_observer.py`）的统一执行边界，仅传白名单环境变量（`PATH`/`LC_ALL`/`LANG`/`HOME`/`TMPDIR`）、移除 `preexec_fn` 避免多线程 `fork()` 死锁，在 Linux 下经外部 `prlimit` 施加 CPU/文件/FD 与可配置虚拟地址空间上限 `POPPLER_LINUX_MAX_MEMORY_BYTES`（默认 2 GiB，`0` 关闭），并采用 `_ProcessGroupGuard` 串行化进程组终止与回收（绝不对已回收 PID 发送 `killpg`）。
  - 共享 Token 与登录防护：`app/api/dependencies.py` 对 `X-Jobs-Token`/`X-Admin-Token` 使用 UTF-8 字节级 `secrets.compare_digest` 常量时间比对，权威 `ActorContext.actor_id` 与合成用户固定由已验证凭据确定（`"jobs-client"`/`"admin"`），清洗后的 `X-Actor-Id` 仅作为补充标签记入 `AuditEvent.details["claimed_actor_id"]`；`AuthService.authenticate()` 对不存在、禁用账号或空密码均执行等成本 PBKDF2-SHA256 校验不抛 500；`AuthLoginRequest` 限制 `username` 1..256、`password` 1..1024；`POST /api/v1/auth/login` 接入按 `AppRuntime` 隔离的定长键 `LoginRateLimiter`，受 `AUTH_LOGIN_RATE_LIMIT_ENABLED`（默认 `true`）、`AUTH_LOGIN_RATE_LIMIT_WINDOW_SECONDS`（默认 `300`）、`AUTH_LOGIN_RATE_LIMIT_MAX_ATTEMPTS_PER_IP`（默认 `30`）、`AUTH_LOGIN_RATE_LIMIT_MAX_ATTEMPTS_PER_ACCOUNT`（默认 `10`）及受信任代理白名单 `AUTH_LOGIN_TRUSTED_PROXIES`（支持精确 IP/CIDR，禁止 `*`，自右向左剥离代理节点）控制，超限返回 `429 rate_limited` 与 `Retry-After` 头。
  - Celery 运行收敛：`DOCUMENT_JOBS_CELERY_WORKER_PREFETCH_MULTIPLIER`（默认 `1`，范围 `1..16`）、`DOCUMENT_JOBS_CELERY_WORKER_CONCURRENCY`（默认 `2`，范围 `1..32`）、`DOCUMENT_JOBS_CELERY_WORKER_MAX_TASKS_PER_CHILD`（默认 `50`，`0` 关闭）、`DOCUMENT_JOBS_CELERY_WORKER_MAX_MEMORY_PER_CHILD_KB`（默认 `1048576` 即 1 GiB，`0` 关闭），统一由 `create_celery_app()` 写入 `celery_app.conf` 并同步对齐 `broker_transport_options["visibility_timeout"] = max(3600, p0_document_job_timeout_seconds * 2)`。
  - 生产 Compose 加固与流式上传：`docker/prod/docker-compose.yml` 为 `api` 与 `worker` 配置 `read_only: true`、`cap_drop: ["ALL"]`、`security_opt: ["no-new-privileges:true"]`、独立 `/tmp` `tmpfs`（`MD2WORD_API_TMPFS_SIZE:-256m` / `MD2WORD_WORKER_TMPFS_SIZE:-512m`）、`pids_limit`、`mem_limit` 与 `cpus`，`api` 参数化 `--forwarded-allow-ips=${MD2WORD_FORWARDED_ALLOW_IPS:-127.0.0.1}`，`worker` 显式配置 `TMPDIR=/app/var/tmp` 将大体积下载/解压临时目录落盘；`PUT /api/v1/files/{file_id}/content` 先做只读预检再经线程池异步分块 spool 至专用 `upload_spools` 子目录并复用 `_write_object_from_path()`，`pdfinfo` 使用独立临时目录。
- **第二批稳定性、数据边界与配置加固（`app/core/config.py` / `app/core/startup_guard.py` / `app/main.py`）**：
  - MySQL 运行参数：`JOBS_MYSQL_READ_TIMEOUT_SECONDS`（默认 `30`）、`JOBS_MYSQL_WRITE_TIMEOUT_SECONDS`（默认 `30`）、`JOBS_MYSQL_POOL_SIZE`（默认 `8`，`0` 关闭连接池）、`JOBS_MYSQL_POOL_MAX_OVERFLOW`（默认 `8`）、`JOBS_MYSQL_POOL_RECYCLE_SECONDS`（默认 `1800`）、`JOBS_MYSQL_POOL_TIMEOUT_SECONDS`（默认 `10.0`）、`JOBS_MYSQL_SSL_ENABLED`（默认 `false`）、`JOBS_MYSQL_SSL_CA_PATH`、`JOBS_MYSQL_SSL_VERIFY_CERT`（默认 `true`）及 `JOBS_MYSQL_AUTO_SCHEMA_INIT`（默认 `true`）。
  - 生产启动配置护栏与可观测性：`app/core/startup_guard.py::validate_runtime_guardrails()` 在 `production_like` 下始终阻断 `JOBS_ACCESS_MODE=open` 及 `AUTH_JWT_SECRET_KEY`/`AUTH_JWT_PREVIOUS_SECRET_KEY`/`ADMIN_TOKEN`/`JOBS_ACCESS_TOKEN`/`JOBS_MYSQL_PASSWORD`/`PDF_SANDBOX_TOKEN`/Celery Redis URL 的 `change-me*` 占位符凭据；`PRODUCTION_STRICT_CONFIG_GUARD` 默认 `true`（`production_like` 下自动生效，`dev`/`local`/`test` 不受影响），启动即强校验 MySQL/非空 MySQL 密码/`JOBS_MYSQL_AUTO_SCHEMA_INIT=false`/Celery/非空 Redis 密码、密钥最小长度、经 `MinerUConfigService.get_effective_config()` 校验的回调有效 UID（损坏 `mineru_config.json` 同样阻断）、已解析非空的登录限流可信代理 `parsed_auth_login_trusted_proxies`、HTTPS 非本地 CORS、Cookie Secure 与远程 PDF 沙箱。显式配置 `PRODUCTION_STRICT_CONFIG_GUARD=false` 作为受审计应急逃生开关时，启动向 `system` logger 输出 `production_strict_config_guard_disabled` 脱敏告警，且 `HealthService` 同步将其写入 `/health/ready` 的 `readiness_warnings` 与 `/health/ops-alerts` 告警项。`build_runtime()` 先初始化日志再执行护栏校验，对未知业务前缀环境变量向 `system` logger 输出仅含键名的 `WARNING`，并在 `initialize=True` 结束时输出单条脱敏启动配置摘要（仅含 12 位密钥指纹，零明文凭据）。
  - JWT 域约束与双密钥平滑轮换：`AUTH_JWT_ISSUER`（默认 `"md2word"`）、`AUTH_JWT_AUDIENCE`（默认 `"md2word-api"`）、`AUTH_JWT_REQUIRE_ISS_AUD`（默认 `false` 平滑兼容未到期旧令牌，待一个周期后可置 `true` 收紧）、`AUTH_JWT_PREVIOUS_SECRET_KEY`（默认空串；配置时同时覆盖 Bearer JWT 与 `download_tokens.py` 临时/发布最终件下载令牌的旧主密钥平滑验签，新签发始终使用主密钥且 JWT 携带唯一 `jti`）。测试：`tests/test_startup_config_guard.py`、`tests/test_jwt_and_callback_hardening.py`。
- **第三批 A：前端 `HttpOnly` Cookie 会话、Refresh 隔离与 CSRF 防护（`app/core/config.py` / `app/api/cookie_auth.py` / `app/api/dependencies.py` / `app/api/v1/routers/auth.py`）**：
  - 会话 Cookie 配置：`AUTH_COOKIE_ENABLED`（默认 `true`，应急一键关闭 Cookie 下发与校验）、`AUTH_ACCESS_COOKIE_NAME`（默认 `"md2word_access_token"`，`HttpOnly`，`Path=/api`）、`AUTH_REFRESH_COOKIE_NAME`（默认 `"md2word_refresh_token"`，`HttpOnly`，`Path=/api/v1/auth`）、`AUTH_CSRF_COOKIE_NAME`（默认 `"md2word_csrf_token"`，非 `HttpOnly`，`Path=/`）、`AUTH_COOKIE_ACCESS_TOKEN_EXPIRE_MINUTES`（默认 `30`，范围 `5..1440`，控制 Access JWT `exp`；Cookie 传输层 `Max-Age` 对齐刷新窗口以确保过期后全站统一返回 `401 token_expired` 触发前端静默刷新）、`AUTH_REFRESH_TOKEN_EXPIRE_MINUTES`（默认 `10080` 即 7 天，范围 `30..43200`，且强制 `>=` Access 有效期）、`AUTH_COOKIE_SECURE`（默认未设置，由 `Settings.effective_auth_cookie_secure` 按 `production_like` 自动推断；`SameSite=none` 时强制要求 `Secure=true`）、`AUTH_COOKIE_SAMESITE`（默认 `"lax"`，可选 `"lax"|"strict"|"none"`）与 `AUTH_COOKIE_DOMAIN`（默认空串即 Host-Only，非空时启动期强校验为合法 ASCII 域名，拒绝协议/端口/分号/空白）。三枚 Cookie 名称须为纯 ASCII token 且两两互异。
  - 生产严格护栏：`PRODUCTION_STRICT_CONFIG_GUARD=true` 且 `production_like` 时，开启 `AUTH_COOKIE_ENABLED` 却显式设置 `AUTH_COOKIE_SECURE=false` 会在启动阶段直接阻断；脱敏启动摘要同步输出 Cookie 开关、有效期与属性元数据（不含任何令牌值）。
  - 双模鉴权与 Refresh 令牌隔离：`AuthService.issue_access_token()` 写入 `"typ": "access"`，`issue_refresh_token()` 写入 `"typ": "refresh"` 并绑定当前 `token_version`；`authenticate_bearer_token()` 拒绝 `typ != "access"`（兼容升级前缺 `typ` 旧令牌），`authenticate_refresh_token()` 强制 `typ == "refresh"` 并支持主/旧双密钥平滑轮换与 `token_version` 校验。`app/api/dependencies.py` 严格执行“非空 `Authorization` 走 Bearer（免 CSRF、校验失败不降级 Cookie）→ Access Cookie（写请求强制 Double-Submit + `Origin`/`Referer` CSRF 校验）”；`POST /api/v1/auth/login` 保持返回 `AuthTokenResponse` 并下发 3 枚 Cookie，新增 `POST /api/v1/auth/refresh`（仅旋转 Cookie 并返回 `CurrentUserResponse` 零明文令牌；401 时一并清除 3 枚 Cookie）与 `POST /api/v1/auth/logout`（清理 3 枚 Cookie 并尽力记 `auth.logout` 审计），`POST /api/v1/auth/change-password` 改密递增 `token_version` 后同步清理 3 枚 Cookie。测试：`tests/test_cookie_auth_and_csrf.py`。
- **第三批 B：独立无密网络隔离 PDF Converter 沙箱容器（`app/sandbox/pdf_server.py` / `app/infrastructure/pdf_sandbox_client.py` / `docker/prod/docker-compose.yml`）**：
  - 沙箱配置：`PDF_SANDBOX_BACKEND`（默认 `"local"` 零破坏兼容，生产可切换 `"remote"` 将全部 4 处 Poppler 调用迁出 `api`/`worker`）、`PDF_SANDBOX_URL`（`remote` 时必填合法 `http://`/`https://` 基址，禁 userinfo/query/fragment）、`PDF_SANDBOX_TOKEN`（可选内部共享鉴权令牌，非空须为 16..256 位可见 ASCII，通过 `X-Pdf-Sandbox-Token` 常量时间比对；近生产与沙箱自身均阻断 `change-me*` 占位符，`PRODUCTION_STRICT_CONFIG_GUARD=true` 且 `remote` 时必填）、`PDF_SANDBOX_CONNECT_TIMEOUT_SECONDS`（默认 `3.0`）、`PDF_SANDBOX_REQUEST_TIMEOUT_SECONDS`（默认 `60.0`）、`PDF_SANDBOX_MAX_REQUEST_BYTES`（默认 128 MiB）、`PDF_SANDBOX_MAX_CONCURRENCY`（默认 `4`）。
  - 隔离编排：`docker/prod/docker-compose.yml` 新增复用同版本 `${MD2WORD_IMAGE}` 的 `pdf-sandbox` 服务，零 `env_file`、零 `ports`、零持久化卷、仅连 `internal: true` 的 `pdf-sandbox-internal` 网络（`mysql`/`redis` 仅连 `default`，`api`/`worker` 双网挂载），配合 `read_only: true`、`cap_drop: ["ALL"]`、`no-new-privileges:true`、RAM `tmpfs /tmp` 与独立 `pids_limit`/`mem_limit`/`cpus`；内部继续复用 `poppler_runner.py` 进程级 `prlimit`。
  - 双模探针与门禁：`HealthService._check_pdf_tools_availability()`（远端探活结果带 3 秒线程安全短缓存，避免高频业务路由同步阻塞）与 `scripts/dev/run_document_worker.py::check_poppler_tools()` 在 `remote` 模式下改为探测 `GET {PDF_SANDBOX_URL}/health/ready`（同步校验内部令牌），不再要求 `api`/`worker` 本机存在 Poppler；`remote` 故障严格失败关闭，绝不静默回退本地执行。测试：`tests/test_pdf_sandbox.py`、`tests/test_document_worker_entrypoint.py`、`tests/test_startup_config_guard.py`。
- **第四批 A：边缘鉴权、CORS、请求体上限与文档端点开关（`app/core/config.py` / `app/core/startup_guard.py` / `app/main.py` / `deploy/nginx/md2word-api.962850.xyz.conf`）**：
  - 边缘鉴权与脱敏：模板只读/下载（`GET /api/v1/templates`、`/{template_id}`、`/{template_id}/download`）、翻译术语集（`GET /api/v1/translation-term-sets`、`/{set_id}`、`/{set_id}/draft`）与术语规则分类（`GET /api/v1/term-rule-categories`）均接入 `require_authenticated_or_admin_access`；`GET /api/v1/health/metrics` 接入 `require_admin_user_or_token_actor`；`GET /api/v1/health/ready`（及 `GET /api/v1/health`）对 `jobs_dir` 脱敏，绝不输出宿主机绝对路径；任务与模板下载响应统一附带 `Cache-Control: private, no-store`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`。
  - CORS、文档与请求体限额：`Settings` 无条件禁止 `APP_CORS_ORIGINS` 含通配符 `*` 或非 `http(s)` Origin；`PRODUCTION_STRICT_CONFIG_GUARD=true` 进一步拦截非 `https://` 与 `localhost`/`127.0.0.1`/`::1` 源；`CORSMiddleware` 收紧为显式方法与头部白名单，Nginx `/api/` 移除 `cors-open.conf` 并补齐安全响应头、SPA CSP 与分路径 `client_max_body_size`（默认 `2m`、上传路径 `64m`）；`APP_ENABLE_API_DOCS`（默认跟随 `not production_like`，生产自动关闭 `/docs`、`/redoc`、`/openapi.json`）、`APP_MAX_REQUEST_BODY_BYTES`（默认 `2 MiB`）与 `MINERU_CALLBACK_MAX_BODY_BYTES`（默认 `1 MiB`）记入脱敏启动摘要。测试：`tests/test_edge_auth_and_http_security_batch4a.py`。
- **第四批 B：Redis/Celery 单例保活、出站 SSRF 防护、有界解压与生产 Compose 收口（`app/workers/celery_app.py` / `app/core/startup_guard.py` / `app/domains/translation/provider*.py` / `docker/prod/docker-compose.yml`）**：
  - Celery 与 Redis：`create_celery_app()` 新增 `broker_connection_retry_on_startup=True`、`task_acks_late=True`、`task_reject_on_worker_lost=True`、无结果后端时 `task_ignore_result=True`，并在 `broker_transport_options` 配置 `DOCUMENT_JOBS_CELERY_SOCKET_TIMEOUT_SECONDS`（默认 `10s`）、`DOCUMENT_JOBS_CELERY_SOCKET_CONNECT_TIMEOUT_SECONDS`（默认 `5s`）、`retry_on_timeout=True` 与 `DOCUMENT_JOBS_CELERY_HEALTH_CHECK_INTERVAL_SECONDS`（默认 `30s`）；任务队列 adapter 改为 fork 隔离单例并在 `AppRuntime.close()` 统一释放连接池；生产 Compose 中 Redis 以 `user: "999:1000"`（`redis:7-alpine`）+ `cap_drop: [ALL]` 运行并显式注入 `MD2WORD_REDIS_MAXMEMORY`，启用 `--requirepass`（`REDISCLI_AUTH` 探活）、`--maxmemory` + `--maxmemory-policy noeviction`；严格生产护栏强制校验 Redis URL 含非占位符密码与 `PDF_SANDBOX_BACKEND=remote`。
  - 出站 SSRF 与解压防护：`TRANSLATION_PROVIDER_ALLOWED_PRIVATE_HOSTS`（仅只读环境变量放行内网私有模型，Web UI 不可绕过）、`TRANSLATION_PROVIDER_MAX_RESPONSE_BYTES`（默认 `8 MiB`）与 `MINERU_RESULT_DOWNLOAD_TOTAL_TIMEOUT_SECONDS`（默认 `600s`）纳入强校验；`validate_outbound_https_url` 同步拦截八进制/十六进制/单整数混淆 IPv4 字面量；变更 AI Provider `base_url` 端点时禁止沿用旧 `api_key` 且通过 `api_key_cleared` 标志防止回退读取 `OPENAI_API_KEY`，`OpenAICompatibleTranslationProvider` 基于 `openai.DefaultHttpxClient`（兼容 `httpx`/`httpx2`）关闭重定向与代理、强制 `Accept-Encoding: identity` 并对压缩流实施有界解压计数；MinerU 下载叠加 `(10s, 30s)` 单次超时与墙钟截止，回调强制核对 `payload.uid == configured_uid`（孤立代理项返 `400`）且非 200 错误体截断至 512 字符；Slack Webhook 强制 `https://`、禁私网 IP 与禁重定向；`ooxml_package` / `preview/models`（含 `zlib.error`/`EOFError` 归一化）/ `block_evidence` 执行真实流式解压上限与安全 `XMLParser` 校验；`TemplateReadService._resolve_manifest_path()` 仅允许模板专用受控目录（排除仓库根与数据根敏感文件）。
  - 生产编排收口：`pdf-sandbox` 新增 `PDF_SANDBOX_REQUIRE_TOKEN`（Compose 强制 `true` 且 `PDF_SANDBOX_TOKEN` 必填），配额对齐 `2g / 2 并发 / 768 MiB`；`mysql` 探活改用 `MYSQL_PWD` 环境变量；`worker` 补齐健康检查、声明依赖 `pdf-sandbox: service_healthy` 并移除 `auth_internal_users.json` 挂载；全部 5 个服务启用 `json-file` 日志轮转（`20m × 5`）。测试：`tests/test_db_queue_oom_ssrf_batch4b.py`。
- **第四批删除、孤儿对账、取消对账与启动恢复配置**（`app/core/config.py`）：
  - `INTEGRATION_S3_DELETION_ENABLED`（默认 `false`）、`INTEGRATION_S3_DELETION_DRY_RUN`（默认 `true`）、`INTEGRATION_S3_DELETION_KILL_SWITCH`（默认 `false`）：S3 物理删除与 Multipart 中止三层安全门控，默认安全关闭，仅 `ENABLED=true && DRY_RUN=false && !KILL_SWITCH` 时进入真实删除模式。
  - `FILE_DELETION_CLAIM_LEASE_SECONDS`（默认 `300`，范围 `10..86400`）与 `DOCUMENT_JOB_DELETION_LEASE_SECONDS`（默认 `300`，范围 `10..86400`）：单文件与任务级删除状态机租约超时阈值，超期允许 Admin 续删或孤儿对账接管。
  - `ORPHAN_RECONCILIATION_GRACE_SECONDS`（默认 `3600`，范围 `0..31536000`）：孤儿扫描与对账默认宽限期，防误删正在写入的临时产物。
  - `CANCELLATION_SETTLEMENT_ALERT_AFTER_SECONDS`（默认 `600`，范围 `10..86400`）：取消任务停留在 `pending_settlement` 超期触发 `/health/ops-alerts` 告警阈值。
  - `STARTUP_RECOVERY_MODE`（默认 `"background"`，可选 `"background" | "blocking" | "disabled"`）、`STARTUP_RECOVERY_GATE_READY`（默认 `false`，按部署显式开启）、`STARTUP_RECOVERY_LOCK_TTL_SECONDS`（默认 `120`，范围 `10..3600`）、`STARTUP_RECOVERY_COOLDOWN_SECONDS`（默认 `30`，范围 `0..600`，`0` 关闭）与 `STARTUP_RECOVERY_SHUTDOWN_TIMEOUT_SECONDS`（默认 `10.0`，范围 `1.0..60.0`）：控制启动恢复执行方式、集群防重租约与成功冷却、API 停机协作退出宽限期及是否将未就绪纳入 `/health/ready` 阻断项；`/health/live` 恒返回 200。
- **第二批 B：DocumentJob 主任务阶段执行租约与防饿死续投配置（`app/core/config.py` / `app/core/startup_guard.py` / `.env.example`）**：
  - `DOCUMENT_JOB_STAGE_LEASE_SECONDS`（默认 `90`，范围 `15..900`）：单阶段执行租约 TTL（秒），控制 Worker 异常退出后的最长接管等待窗口。
  - `DOCUMENT_JOB_STAGE_LEASE_RENEW_INTERVAL_SECONDS`（默认 `30`，范围 `0..300`）：后台心跳续租间隔（秒），设为 `0` 时关闭后台心跳线程；非零时在 `Settings` 构造期强制校验严格小于 `DOCUMENT_JOB_STAGE_LEASE_SECONDS`。
  - `DOCUMENT_JOB_STAGE_LEASE_RETRY_MAX_DELAY_SECONDS`（默认 `30`，范围 `5..300`）：Celery 命中活跃阶段租约让出后的单次续投延时上限（秒）；三项配置均纳入 `build_sanitized_startup_config_summary()` 脱敏启动摘要。测试：`tests/test_document_job_stage_lease.py`、`tests/test_startup_config_guard.py`。
- **第三批 A：低频周期扫尾、翻译 `queued` 滞留回收与 Worker 优雅停机配置（`app/core/config.py` / `app/core/startup_guard.py` / `docker/prod/docker-compose.yml` / `.env.example`）**：
  - `TRANSLATION_BATCH_QUEUED_STALE_SECONDS`（默认 `120`，`0` 关闭或 `30..86400`）：翻译批次滞留 `queued` 自动回退 `pending` 的超时阈值。
  - `PERIODIC_RECOVERY_SWEEP_ENABLED`（默认 `true`）、`PERIODIC_RECOVERY_SWEEP_INTERVAL_SECONDS`（默认 `60`，`0` 关闭或 `15..3600`）、`PERIODIC_RECOVERY_SWEEP_LOCK_TTL_SECONDS`（默认 `120`）、`PERIODIC_RECOVERY_SWEEP_COOLDOWN_SECONDS`（默认 `45`）、`PERIODIC_RECOVERY_SWEEP_QUEUED_GRACE_SECONDS`（默认 `60`）与 `PERIODIC_RECOVERY_SWEEP_MAX_JOBS_PER_RUN`（默认 `100`）：控制 API `lifespan` 中受集群锁保护的低频守护线程 `md2word-periodic-recovery-sweeper`（仅在 `document_jobs_worker_backend="celery"` 且未禁用启动恢复时自启），关闭时复用 `STARTUP_RECOVERY_SHUTDOWN_TIMEOUT_SECONDS` 协作 `join`，状态摘要经 `PeriodicRecoverySweepStateTracker` 只读透出至 `/health/ready`；上述参数均纳入 `build_sanitized_startup_config_summary()` 脱敏摘要。
  - `MD2WORD_WORKER_STOP_GRACE_PERIOD`（默认 `120s`）：生产 Compose `worker` 服务的容器停机宽限期，与 `prefork` 跨进程停机标记文件协作释放租约。测试：`tests/test_document_job_async_resilience_batch3a.py`、`tests/test_startup_config_guard.py`。

## API 初始化和 Worker 装配

### 1. 范围

调整 API、Celery、持久化装配或 Compose 启动顺序时使用本合同。适用于使用同一份存储的单 API 部署。

### 2. 入口

- `build_runtime(settings=None, *, initialize=False)` 默认只装配。无参数 `create_app()` 显式启用初始化，`create_app(runtime=...)` 使用已准备好的运行时。
- Uvicorn 启动命令使用 `app.main:create_app --factory`。Compose 中 Worker 的 `depends_on.api.condition` 为 `service_healthy`，对应 `GET /api/v1/health/live`。

### 3. 职责与约束

- API 依次准备存储目录和 schema、装配服务、导入配置内部用户、执行验收记录、翻译术语、术语规则、翻译 Profile 和模板的现有 bootstrap。保持后端适用条件和现有默认指针规则。
- Worker 子进程首次执行文档或翻译批次任务时构造 Runtime，成功后以当前 PID 复用。MinerU 和 AI Provider 的有效配置仍在实际调用时解析。file/SQLite 路径每次读取最新模板清单，MySQL 继续使用模板目录仓储和资源版本。
- Worker 主进程仅在轮询模式执行 `worker_ready` 恢复，使用独立装配得到的运行时调用 `run_startup_recovery(trace_id="worker_startup", polling_only=True)`。该业务恢复可以写事件并续投，子进程任务也可正常写入业务状态。
- API `lifespan` 按 `STARTUP_RECOVERY_MODE`（`background`/`blocking`/`disabled`）驱动 `DocumentJobRecoveryService.run_startup_recovery`（窄查询合并 `list_active_or_unsettled_document_jobs()` 与 `list_replayable_callback_messages()` 涉及的终态任务，绝不全表调用 `list_document_jobs()`），并统一经线程安全 `StartupRecoveryStateTracker` 暴露至 `/health/ready` 与 `/health/ops-alerts`。`background` 模式由具名线程 `md2word-startup-recovery` 与协作 `stop_event` 驱动，停机 `finally` 阶段先置位 `stop_event` 并在 `STARTUP_RECOVERY_SHUTDOWN_TIMEOUT_SECONDS` 内 `join` 等待恢复线程退出（释放恢复锁、不写冷却）后再调用 `AppRuntime.close()`；`AppRuntime.close()` 对单资源关闭异常向 `system` logger 输出脱敏告警（资源名 + 异常类名）并继续释放其余资源。测试：`tests/test_startup_recovery_readiness.py`、`tests/test_worker_template_bootstrap.py`、`tests/test_startup_config_guard.py`。

### 4. 失败处理

| 情形 | 行为 |
| --- | --- |
| 存储或 seed 初始化异常 | API 工厂失败，健康探针不能成功，依赖它的 Worker 等待。 |
| Worker 初次装配抛错 | 错误继续传播，后续任务调用可以重新构造。 |
| 配置了 MinerU callback | Worker 应用 `LOG_FORMAT` 后直接返回，跳过 Runtime 装配和轮询恢复。 |

### 5. 运行场景

- 空库首次启动由 API 初始化。已有库重启沿用原 schema maintenance 和幂等 seed。Worker 独立重启依赖已经准备好的存储，并按现有恢复规则续投。
- 分层部署命令使用 `--no-deps` 时，应先核对新 API 容器身份和 `/api/v1/health/live` 成功，再启动同镜像 Worker。

### 6. 验证

验证 API 初始化成功和失败、三种持久化后端的 Worker 装配无写入、两种任务按 PID 复用、配置和模板清单更新可见，以及 callback/轮询恢复路径。解析 dev/prod Compose 核对工厂参数、探针与启动条件。

### 7. 接线示例

```python
# API 工厂
runtime = build_runtime(initialize=True)

# Worker 或只需读取已初始化存储的运维脚本
runtime = build_runtime()
```

在 Worker 调用中传入 `initialize=True` 会重新触发 schema 维护与种子写入，使 Worker 参与 API 的初始化职责。
