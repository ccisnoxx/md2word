# PRD：第四批 B — 数据库/队列/OOM 稳定性与 SSRF/解压炸弹加固

## 1. 背景与目标

Batch 4A 已完成边缘鉴权、HTTP 安全头、请求体限额与前端会话同步。本批次（Batch 4B）聚焦生产放量前残余的**数据库全表扫、Celery/Redis 稳定性、1 GiB API 容器 OOM 风险、出站 SSRF/密钥重定向、DOCX/ZIP 解压炸弹及生产 Compose / `pdf-sandbox` 编排缺口**，同时为 Batch 4C（Redis 有状态会话与分布式限流）夯实 Redis 鉴权与内存护栏基础。

## 2. 核心约束

- 零新增第三方依赖（复用 `httpx`、`celery`/`redis`、`ipaddress`、`zipfile`、`lxml`、`measure_file_content`、`mineru_result_url`）。
- 仅采用项目既有的 MySQL/SQLite 在线 Schema 维护框架（命名锁 + 幂等补列/回填/建索引 + `MYSQL_SCHEMA_VERSION` 递增），不引入 ORM 或破坏存量数据。
- 所有改动均须在严格生产与本地开发双模式保持平滑兼容，不得破坏既有业务合同。

## 3. 范围拆解（R1–R6）与已确认决策（D1–D4）

- **R1：Redis 鉴权/内存上限 + Celery 单例与连接保活超时**
  - Celery 配置补齐 `socket_timeout`、`socket_connect_timeout`、`retry_on_timeout=True`、`health_check_interval`、`broker_connection_retry_on_startup=True`、`task_acks_late=True`、`task_reject_on_worker_lost=True` 与无 `result_backend` 时 `task_ignore_result=True`。
  - `CeleryDocumentJobTaskQueue` / `CeleryDocumentTranslationBatchTaskQueue` 改为线程安全懒加载单例并提供 `close()`，由 `AppRuntime` / FastAPI `lifespan` 统一释放连接池。
  - 生产 Compose 中 Redis 启用 `--requirepass`（`REDISCLI_AUTH` 探活）、`--maxmemory` 与 `--maxmemory-policy noeviction`，补齐 `mem_limit`/`pids_limit`/`cap_drop: [ALL]`/`no-new-privileges:true`。
- **R2：MySQL/SQLite 索引查询替换全表扫 + `/health/ready` 写探针短缓存（D1 已确认）**
  - 升级 `MYSQL_SCHEMA_VERSION` 至 `2026.12.05-v1`，为 `document_jobs` 幂等补齐 `status`/`archived`/`mineru_data_id`/`mineru_batch_id` 列与索引，为 `document_files` 幂等补齐 `job_id`/`file_type`/`normalized_object_key` 列与索引（SQLite 同步维护）。
  - 三套持久化 adapter（MySQL / SQLite / File）补齐 `find_document_job_by_mineru_reference`、`count_unarchived_document_jobs_by_status`、`list_active_or_unsettled_document_jobs`、`count_audit_events`、`list_document_files_for_job`、`list_document_files_by_normalized_object_keys`，替换 MinerU 回调验签前、健康统计、单任务文件列举、占位图加载与发布对象查重的全表扫。
  - `HealthService._is_writable()` 引入线程安全短 TTL 缓存（默认 5 秒）。
- **R3：`preview_evidence` / `publication_evidence` 热路径流式化与去重读（D2 已确认）**
  - 仅校验体积与 SHA-256 处改用 `measure_file_content()`。
  - `preview_evidence` 与 `publication_evidence` 消除单次调用内对主 DOCX / 源 PDF / DocumentIR 的多倍重复读取。
  - `GET /api/v1/document-jobs/{job_id}` 默认 `check_publication_evidence=False`（发布面板经 `GET /document-jobs/{id}/publications` 与 `POST /publish` 执行完整核验）。
- **R4：翻译 AI Provider SSRF 防护、改 URL 禁沿用旧密钥、httpx 连接池收敛与 3 项出站加固（D3 已确认）**
  - 翻译 `base_url` 默认强制 `https://`、禁 `userinfo` 与私网/保留 IP（支持只读环境变量内网白名单），保存与调用前双校验。
  - 变更 `base_url` 的 `(scheme, host, port)` 时未传新 `api_key` 且未显式 `clear_api_key=True` 直接拒绝沿用旧密钥。
  - `OpenAICompatibleTranslationProvider` 使用显式 `with httpx.Client(follow_redirects=False, trust_env=False, ...)` 并校验单次响应体大小上限。
  - 同步加固：`mineru_client.py` 流式下载总墙钟超时与非 200 错误体截断、`mineru_callback_guards.py` 强制核对 `payload.uid == configured_uid`、`real_alert_delivery.py` Slack Webhook 强制 `https://` 与禁私网/禁重定向。
- **R5：DOCX/ZIP 有界解压炸弹防护、XMLParser 加固与模板清单路径白名单**
  - `ooxml_package.py` 与 `preview/models.py` 施加条目数、单部件及累计实际解压字节硬上限（流式计数，不轻信 ZIP header），`_verify_raster_media` 移除忽略 `DecompressionBombWarning` 并执行像素上限校验。
  - `block_evidence.py` 的 `PackageIndex` 显式使用禁外部实体/DTD/网络的 `XMLParser` 与有界字节读取。
  - `templates/read_service.py::_resolve_manifest_path()` 限制解析目标严格位于允许目录白名单内。
- **R6：生产 Compose 与 `pdf-sandbox` 编排收口（D4 已确认）**
  - 严格生产护栏新增 `PDF_SANDBOX_BACKEND=remote` 与 Celery Redis URL 含非占位符密码校验。
  - `pdf-sandbox` 增加 `PDF_SANDBOX_REQUIRE_TOKEN`（Compose 中默认 `true` 且 `PDF_SANDBOX_TOKEN:?...` 必填），对齐内存与并发配额（`mem_limit: 2g`、`MAX_CONCURRENCY: 2`、`POPPLER_LINUX_MAX_MEMORY_BYTES: 768 MiB`）。
  - `mysql` 探活改用 `MYSQL_PWD` 环境变量；`worker` 补齐健康检查、显式设 `AUTH_INTERNAL_USERS_FILE: ""` 并移除 `auth_internal_users.json` 挂载；5 个服务统一配置 `json-file` 日志轮转。

## 4. 验收标准

1. 定向后端安全、数据库、沙箱、启动护栏与业务回归测试全部通过。
2. 仓库卫生检查（`check_repository_hygiene.py`）针对所有新增/修改文件 0 命中。
3. 独立只读审查确认无高/中危回归或遗漏，且 Spec 文档与代码同步一致。
