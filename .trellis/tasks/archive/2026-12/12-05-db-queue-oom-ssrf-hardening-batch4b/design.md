# Design：第四批 B 架构与边界设计

## 1. R1 + R6：队列单例、Redis 鉴权与生产编排

- **Celery 配置与单例生命周期**：
  - `app/workers/celery_app.py::create_celery_app()` 在 `broker_transport_options` 中新增 `socket_timeout`、`socket_connect_timeout`、`retry_on_timeout=True`、`health_check_interval`，并设置 `broker_connection_retry_on_startup=True`、`task_acks_late=True`、`task_reject_on_worker_lost=True`、`task_ignore_result=(result_backend is None)`。
  - `app/domains/document_jobs/execution.py` 抽取共享的 `_BaseCeleryTaskQueue`（含 `threading.Lock` 保护的 `_celery_app` 懒初始化与 `close()` 方法），由 `CeleryDocumentJobTaskQueue` 与 `CeleryDocumentTranslationBatchTaskQueue` 复用；`AppRuntime.close()`（经 `app/main.py` `lifespan` 与启动失败清理路径调用）负责释放数据库适配器与两个队列适配器。
- **严格启动护栏与沙箱强鉴权**：
  - `app/core/startup_guard.py` 在 `production_like` 下补充检查 `DOCUMENT_JOBS_CELERY_BROKER_URL` / `DOCUMENT_JOBS_CELERY_RESULT_BACKEND` 密码非占位符；在 `production_strict_config_guard=True` 下强制 `PDF_SANDBOX_BACKEND == "remote"` 与 Redis broker URL（若为 `redis://` / `rediss://`）含非空密码。
  - `app/sandbox/pdf_server.py::PdfSandboxServerSettings` 新增 `pdf_sandbox_require_token: bool = False`，开启时若 `pdf_sandbox_token` 为空则在应用构造期直接抛 `ValueError` 拒绝启动。
- **Compose 编排**：
  - `docker/prod/docker-compose.yml` 通过 YAML 锚点 `x-default-logging` 为 5 个服务统一启用 `json-file`（`max-size: 20m`, `max-file: "5"`）；`redis` 配置 `user: "999:1000"`（匹配 `redis:7-alpine`）、`cap_drop: [ALL]`、注入 `MD2WORD_REDIS_MAXMEMORY` 环境变量并启用 `--requirepass`、`--maxmemory`、`--maxmemory-policy noeviction` 与 `REDISCLI_AUTH` 探活；`mysql` 探活改用 `MYSQL_PWD=$$MYSQL_ROOT_PASSWORD mysqladmin ...`；`pdf-sandbox` 启用 `PDF_SANDBOX_REQUIRE_TOKEN: "true"` 与 `${PDF_SANDBOX_TOKEN:?...}` 且对齐 `2g / 2 并发 / 768 MiB`；`worker` 移除 `auth_internal_users.json` 挂载（显式 `AUTH_INTERNAL_USERS_FILE: ""` 与 `AUTH_INTERNAL_USERS_JSON: ""`）、声明依赖 `pdf-sandbox: condition: service_healthy` 并添加进程心跳健康检查。

## 2. R2：在线 Schema 迁移、精准仓储查询与健康缓存

- **MySQL/SQLite 表结构演进**：
  - `MYSQL_SCHEMA_VERSION = "2026.12.05-v1"`。
  - `document_jobs` 维护列：`status VARCHAR(32) NOT NULL DEFAULT ''`、`archived TINYINT(1) NOT NULL DEFAULT 0`、`mineru_data_id VARCHAR(128) NULL`、`mineru_batch_id VARCHAR(128) NULL`；回填 SQL 从 `payload` JSON 抽取缺失/默认值；新增索引 `idx_document_jobs_archived_status (archived, status)`、`idx_document_jobs_mineru_data_id (mineru_data_id)`、`idx_document_jobs_mineru_batch_id (mineru_batch_id)`。
  - `document_files` 维护列：`job_id VARCHAR(128) NULL`、`file_type VARCHAR(64) NULL`、`normalized_object_key VARCHAR(768) NULL`（上限 `MAX_INDEXED_OBJECT_KEY_LENGTH = 768`，满足 InnoDB utf8mb4 3072 字节索引键上限）；MySQL 在 `initialize_schema()` 中通过 Python `normalize_document_file_object_key()`（POSIX `normpath`）幂等回填以与 SQLite 及运行时发布查重严格一致；新增索引 `idx_document_files_job_id (job_id, file_type, file_id)`、`idx_document_files_norm_object_key (normalized_object_key)`。
  - SQLite `initialize_schema()` 同步维护同名列、索引与幂等回填。
  - 所有写入点（`create_document_job`/`_write_job`、`create_document_file`/`_write_file`）在同一事务内同步维护投影列，保持 `payload` 权威不变量。
- **仓储精准方法**：
  - `DocumentJobRepositoryProtocol` 新增 `find_document_job_by_mineru_reference(data_id, batch_id)`、`count_unarchived_document_jobs_by_status()`、`list_active_or_unsettled_document_jobs()`。
  - `AuditEventRepositoryProtocol` 新增 `count_audit_events() -> int`。
  - `DocumentFileRepositoryProtocol` 新增 `list_document_files_for_job(job_id, *, include_file_ids=(), file_types=None)` 与 `list_document_files_by_normalized_object_keys(normalized_keys)`。
  - 调用方通过接口调用（并保持对测试自定义 mock 仓储的最小安全兼容或直接补齐三套 adapter），`HealthService._is_writable()` 按目标路径缓存 `(monotonic_ts, result)`，TTL 默认 5 秒。

## 3. R3：预览与发布取证流式度量与请求级去重

- `preview_evidence.py::artifact_evidence()`：主件 DOCX 校验改用 `file_service.measure_file_content(source)`（避免为了校验 `size_bytes`/`sha256` 整包读入内存）；`read_current_preview_evidence(..., include_render=True)` 仅在 `include_render` 时读主 DOCX 字节一次（并复用校验结果，不重复读盘）；`verified_current_preview_files` / `preview_download_ttl` 核验复用 `verify_page_images=False` 避免仅列表或签发单件下载 URL 时反复读取全套 PNG 与 PDF 字节。
- `publication_evidence.py::prepare_publication_evidence()`：
  - `require()` 改用 `file_service.measure_file_content(file)`；
  - 构造轻量只读请求级 `_PublicationFileServiceProxy`（按 `(id, storage_provider, bucket, object_key, size_bytes, checksum_sha256, etag, deletion_claim)` 缓存单次预检内已校验的 `measure_file_content` 摘要与必须加载的只读字节，且 `deletion_claim is not None` 时旁路不缓存），同时透传给 `read_current_preview_evidence` 与 `verify_report`，退出 `prepare_publication_evidence` 即释放内存；
  - 发布物理身份查重改用 `file_repository.list_document_files_by_normalized_object_keys(...)` 替代 `list_document_files()` 全表扫。
- `http_responses.py::build_document_job_response()`：默认传 `check_publication_evidence=False` 并保留 `check_legacy_template_binding=True`（`GET /api/v1/document-jobs/{job_id}` 轻检查仍检出 `legacy_internal_only`），完整发布预检由 `GET /api/v1/document-jobs/{job_id}/publications` 与 `POST /api/v1/document-jobs/{job_id}/publish` 唯一承载。

## 4. R4 + R5：出站 SSRF 防护与有界解压

- **通用出站 URL 校验**：在 `app/clients/mineru_result_url.py` 提供 `validate_outbound_https_url`，强制 HTTPS、禁 `userinfo`/片段/控制字符、经 `socket.inet_aton` 拦截八进制/十六进制/单整数等混淆 IPv4 字面量、执行 DNS 解析并拒绝私网/回环/链路本地/云元数据 IP，同时支持显式只读环境变量白名单 `TRANSLATION_PROVIDER_ALLOWED_PRIVATE_HOSTS`。
- **翻译 Provider**：
  - `AiProviderConfigService.update_config()` 校验 `base_url` 合法性；比较规范化后的 `(scheme, host, port)`，若目标端点变更且未传新 `api_key` 且未 `clear_api_key=True`，抛 `AiProviderConfigValidationError`（路由映射为 `400`）；持久化 `api_key_cleared: bool` 标志，防止显式清空密钥或端点变更后回退读取环境变量 `OPENAI_API_KEY`。
  - `OpenAICompatibleTranslationProvider.translate()` 在调用前再次执行出站 URL + DNS 校验，动态解析 `openai.DefaultHttpxClient` 底层 HTTP 模块（零未声明顶层 `import httpx`，同时兼容本地 `httpx` 与 Linux 锁文件 `httpx2`），使用 `with DefaultHttpxClient(follow_redirects=False, trust_env=False, ...)`，强制发送 `Accept-Encoding: identity`，并对传输层与 `gzip/deflate` 压缩响应实施有界字节上限检查（默认 `8 MiB`）。
- **3 项出站/回调加固**：
  - `MinerUClient.download_result_zip()` 增加单次 socket 超时 `(min(10, total), min(30, total))` 与总墙钟截止时间检查（`time.monotonic() > deadline`），并在 `_check_response()` 将非 200 错误体截断至 ≤512 字符；
  - `verify_mineru_callback_checksum_for_job()` 在配置了 `configured_uid` 时若 payload 显式提供 `uid` 且去空白后不等于 `configured_uid` 直接返回 `403`，对含孤立代理项（surrogate）编码失败的 `uid` 归一返回 `400`；
  - `RealAlertDelivery` Slack Webhook 调用前校验 `https://`、禁私网 IP，并通过无重定向/无代理 `urllib.request.build_opener` 发送且在 `HTTPError` 中及时关闭响应句柄。
- **有界解压与路径边界**：
  - `ooxml_package.py` 新增 `_read_bounded_member()`（最大条目数 `4096`、单部件 `64 MiB`、累计 `256 MiB`），替换 `archive.read()` 与无界 `part.read()`，`_verify_raster_media()` 显式检查像素上限（不再 `ignore` `DecompressionBombWarning`）；
  - `preview/models.py::validate_docx()` 将 `package.read(item)` 替换为按剩余预算 `min(65536, remaining + 1)` 分块限额读取并校验实际解压比，同步将损坏压缩流的 `zlib.error`/`EOFError` 归一化为 `preview_input_invalid`；
  - `block_evidence.py::PackageIndex` 使用安全 `etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)` 并对 XML 部件实施有界读取及禁 `doctype`；
  - `templates/read_service.py::_resolve_manifest_path()` 解析后校验 `is_relative_to(...)` 仅允许模板专用受控目录（`resources/templates`、`resources/template_configs`、`templates_storage_dir`、`templates_manifest_file.parent`，排除仓库根与数据根敏感文件），越界抛 `RuntimeError`。
