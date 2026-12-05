# 第四批 A：边缘鉴权、HTTP 安全与防信息泄露加固（PRD）

## 1. 背景与目标

对合入 Batch 1–3 后的 `main`（`bc072913`）进行全量只读安全与稳定性审计后，确认系统 HTTP 边缘层与前端会话交互仍存在若干改动面小、见效快的高/中风险缺口：
1. **匿名暴露面**：7 个内部业务只读/下载接口（模板列表/详情/`.docx` 下载、翻译术语集列表/详情/草稿、术语规则分类列表）及 `/api/v1/health/metrics` 缺少鉴权；`/api/v1/health/ready` 直接输出宿主机绝对路径 `jobs_dir`。
2. **CORS 与 HTTP 安全头缺口**：Nginx 生产站点在 `/api/` 挂载 `cors-open.conf`，与 FastAPI `CORSMiddleware(allow_credentials=True)` 冲突；配置层未禁止 `APP_CORS_ORIGINS=*`（在 Starlette 下会回显任意 `Origin` 并带凭据）；Nginx 与 FastAPI 均缺少统一基础安全响应头。
3. **无全局请求体上限**：Nginx 全站允许 `64m`，FastAPI 仅 `PUT /api/v1/files/{file_id}/content` 做了流式限额，未鉴权回调 `/api/v1/mineru-callbacks/result` 先 `await request.json()` 整包解析且未捕获 `JSONDecodeError` 直接 500。
4. **敏感信息泄露与错误边界缺失**：422 校验错误仅对 `/api/v1/mineru-config` 剔除 `input`（登录/改密/AI 配置/用户接口会回显明文密码或 `api_key`）；未注册全局 `Exception` 处理器导致未捕获异常丢失 `X-Trace-Id` 与统一 JSON 格式；`X-Trace-Id` 未做字符集/长度校验可污染日志与审计；生产环境默认暴露 `/docs`、`/redoc`、`/openapi.json`。
5. **前端跳转与多标签页 CSRF 竞态**：`LoginPage`、`ForbiddenPage` 及 stale-chunk 重载未校验站内 `redirect`（`//evil.com` 卡死登录并在重载分支触发开放重定向）；前端下载外链缺协议白名单；多标签页登出/切号不同步，且双页并发触发 `/api/v1/auth/refresh` 时因 CSRF Cookie 轮换会令后发标签页命中 `403 csrf_failed` 被误踢登出。

本批次（Batch 4A）以**零新增第三方依赖、零数据库 DDL、最小侵入**为原则，一次性收敛上述边缘安全与稳定性问题。

## 2. 需求明细

### R1：边缘鉴权补齐与 `/health/ready` 路径脱敏
1. 为以下 7 个业务只读/下载接口统一补齐 `Depends(require_authenticated_or_admin_access)`（与同级 `term_rules/sets_router.py`、`translation/router.py` 一致，允许内部用户 JWT Cookie/Bearer 与 `X-Admin-Token`，禁止匿名）：
   - `GET /api/v1/templates`、`GET /api/v1/templates/{template_id}`、`GET /api/v1/templates/{template_id}/download`；
   - `GET /api/v1/translation-term-sets`、`GET /api/v1/translation-term-sets/{set_id}`、`GET /api/v1/translation-term-sets/{set_id}/draft`；
   - `GET /api/v1/term-rule-categories`。
2. 为 `GET /api/v1/health/metrics` 补齐 `Depends(require_admin_user_or_token_actor)`（与同级 `GET /api/v1/health/ops-alerts` 完全一致；前端 `SystemStatusPage` 已受 `system:read` 管理员权限保护）。
3. `GET /api/v1/health/ready`（及 `GET /api/v1/health`）保持 `HealthReadyResponse.jobs_dir: str` 字段契约兼容，但将返回值脱敏为非宿主机绝对路径标识（相对 `data_dir` 输出规范相对路径如 `var/jobs`，若 `data_dir` 为绝对路径则输出 `<configured>`），不暴露宿主机磁盘绝对路径。
4. 同步重新导出 `docs/api/openapi.json`，并更新直接以匿名身份调用上述受保护接口的既有测试夹具。

### R2：CORS 收紧与移除 Nginx `cors-open.conf`
1. 从 `deploy/nginx/md2word-api.962850.xyz.conf` 的 `location ^~ /api/` 移除 `include /etc/nginx/snippets/cors-open.conf;`，由 FastAPI 作为单一 CORS 决策点。
2. 在 `app/core/config.py` 对 `app_cors_origins` 增设校验：无条件拒绝包含 `"*"`（防止与 `allow_credentials=True` 组合造成任意源凭据放行）。
3. 在 `app/core/startup_guard.py` 严格生产护栏（`PRODUCTION_STRICT_CONFIG_GUARD=true`）下，拒绝 `cors_origins` 中的非 `https://` 源及 `localhost`/`127.0.0.1`/`[::1]`。
4. 在 `app/main.py` 将 `CORSMiddleware` 的 `allow_methods` 与 `allow_headers` 从 `["*"]` 收紧为显式方法与头部白名单。
5. 清理 `.env.example` 生产示例中的 `http://127.0.0.1:3000,http://localhost:3000`，替换为标准 HTTPS 示例占位域名。

### R3：全局 HTTP 安全响应头与下载响应头一致化
1. 在 FastAPI 中间件层为所有响应补齐默认安全头（`setdefault`，不覆盖单路由更严格头）：
   - `X-Content-Type-Options: nosniff`
   - `X-Frame-Options: DENY`
   - `Referrer-Policy: strict-origin-when-cross-origin`
   - `Permissions-Policy: camera=(), microphone=(), geolocation=()`
   - 非 `/docs`、`/redoc` 响应追加 `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`。
2. 为 `app/domains/document_jobs/downloads_router.py`（`FileResponse` / `RedirectResponse`）与 `app/domains/templates/router.py`（模板下载 `FileResponse`）统一补充 `X-Content-Type-Options: nosniff`、`Cache-Control: private, no-store` 与 `Referrer-Policy: no-referrer`。
3. 在 `deploy/nginx/md2word-api.962850.xyz.conf` 的 HTTPS `server` 块（配合现有 `add_header_inherit merge;`）补齐 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: strict-origin-when-cross-origin` 及兼容前端 S3 预签名直传的基线 SPA `Content-Security-Policy`。

### R4：纯 ASGI 全局请求体上限与回调畸形 JSON 收敛
1. 新增纯 ASGI `RequestBodyLimitMiddleware`（不采用缓冲整包的 `BaseHTTPMiddleware`），同时覆盖 `Content-Length` 预检与 `Transfer-Encoding: chunked` 流式分块累加计数：
   - 默认 JSON/Form 接口：受 `Settings.app_max_request_body_bytes` 约束（默认 `2 MiB`）；
   - `POST /api/v1/mineru-callbacks/result`：受 `Settings.mineru_callback_max_body_bytes` 约束（默认 `1 MiB`）；
   - 词库导入接口（`/api/v1/term-rules/import`、`/api/v1/translation-term-sets/{set_id}/import`）：允许至 `4 MiB`；
   - 模板上传 3 个接口（`POST /api/v1/templates`、`POST /api/v1/templates/{id}/versions`、`PUT /api/v1/templates/{id}/file`）：允许至 `jobs_upload_max_bytes + 1 MiB`（为 multipart 表单头留余量，仍由路由精确校验 `.docx` 字节数）；
   - `PUT /api/v1/files/{file_id}/content`：交由路由既有流式 `jobs_upload_max_bytes` 校验直接处理；
   - 超限统一返回 `413` 标准 API 错误 JSON（`error_code: "file_too_large"`，带 `X-Trace-Id` 与安全头）。
2. 在 `app/domains/jobs/mineru_callbacks_router.py` 捕获 `request.json()` 的 `ValueError`/`UnicodeDecodeError`，返回 `400 invalid_request` 而不抛出 500。
3. 在 `deploy/nginx/md2word-api.962850.xyz.conf` 将默认 `client_max_body_size` 收紧至 `2m`，仅对文件与模板上传路径放宽至 `64m`。

### R5：422 全局剔除 `input`、全局 500 兜底、`X-Trace-Id` 校验与生产关闭 `/docs`
1. `app/api/errors.py`：
   - `_validation_errors_for_response` 对**全部接口**的 422 响应统一剔除 `"input"` 字段，杜绝密码、`api_key` 等凭据在参数校验失败时回显；
   - 注册全局 `Exception` 处理器 `_unhandled_exception_handler`，对未捕获异常返回统一脱敏 `500 internal_error` JSON（附带 `X-Trace-Id` 与安全响应头），不泄露堆栈或内部路径；
   - 收敛 `not_found_http_exception` 对带绝对路径的 `FileNotFoundError` 透传风险（过滤操作系统路径形态文案）。
2. `app/api/middleware.py`：校验入站 `X-Trace-Id` 仅允许 `^[A-Za-z0-9._-]{1,64}$`，否则自动替换为 `uuid4().hex`。
3. `app/core/config.py` & `app/main.py`：新增 `APP_ENABLE_API_DOCS: bool | None = None`（`production_like=True` 默认关闭 `/docs`、`/redoc`、`/openapi.json`，本地 `dev`/`test` 默认保持开启以兼容测试与 OpenAPI 导出脚本）。

### R6：前端 `redirect` 白名单、下载链接协议校验与多标签页会话/CSRF 竞态修复
1. 新增 `frontend/src/utils/redirect.ts`（`sanitizeInternalRedirect` 与 `isSafeSameOriginReloadTarget`），仅放行以单个 `/` 开头且非 `//`、非 `\`、无控制字符、非 `/login`（含点段归一化后复核与大小写/尾斜杠归一化）的站内路径；应用于 `LoginPage.vue`、`ForbiddenPage.vue` 及 `router/index.ts`（含 `reloadForStaleChunk` 的同源二次校验）。
2. 在 `frontend/src/utils/download.ts` 新增安全链接协议校验（仅允许 `http:`、`https:` 或单斜杠站内路径 `/`），并检查下载入口链接补全 `rel="noopener noreferrer"`。
3. 新增 `frontend/src/utils/authSessionSync.ts`（`BroadcastChannel` + `storage` 事件降级），接入 `stores/auth.ts` 与 `router/index.ts`，实现多标签页登出与切换账号即时同步。
4. 修复 `frontend/src/api/client.ts` 并发刷新 CSRF 轮换竞态：通过 `navigator.locks`（带安全降级）串行跨标签页 `/api/v1/auth/refresh`，并在刷新或写请求遭遇 `403 csrf_failed` 且检测到 Cookie 中的 `md2word_csrf_token` 已与发送值不同（表明另一标签页刚完成轮换）时，自动以最新 Cookie 重试一次后再判定会话失效。

## 3. 非目标（Out of Scope）
- 不处理 Batch 4B（Redis 鉴权/Celery 单例/MySQL 索引替换全表扫/预览发布大文件流式化/翻译 `base_url` SSRF/DOCX 解压炸弹/Compose 编排）及 Batch 4C（有状态 Refresh `jti` 吊销与分布式限流）；
- 不修改数据库表结构，不新增第三方 Python/npm 依赖；
- 不自动提交、归档或推送。

## 4. 验收标准（AC）
- **AC1**：7 个业务只读/下载路由对匿名请求返回 401/403（对有效用户 JWT 或 `X-Admin-Token` 正常返回 200）；`GET /api/v1/health/metrics` 对匿名/非管理员返回 401/403（对管理员 JWT 或 `X-Admin-Token` 返回 200）；`GET /api/v1/health/ready` 的 `jobs_dir` 不含宿主机绝对路径前缀。
- **AC2**：`APP_CORS_ORIGINS=*` 构造 `Settings` 立即报错；严格生产模式拒绝 `http://` 或 `localhost` 源；`CORSMiddleware` 使用显式方法/头部白名单；Nginx `/api/` 无 `cors-open.conf` 且具备统一安全响应头与收敛后的 `client_max_body_size`。
- **AC3**：普通 API 响应均带 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy`、`Permissions-Policy` 与基线 `CSP`；模板与任务下载带 `no-store` 与 `nosniff`；超限 JSON 与 chunked 请求均返回统一 `413` JSON；MinerU 回调畸形 JSON 返回 `400` 而非 `500`。
- **AC4**：登录/改密/AI 配置等任意接口 422 响应均不包含 `"input"` 字段；未捕获异常返回统一 `500` JSON 且带合法 `X-Trace-Id` 与安全头；含换行/超长/非法字符的 `X-Trace-Id` 被自动替换为安全 UUID；`production_like=True` 默认 `/docs`、`/redoc`、`/openapi.json` 返回 `404`（本地 `test`/`dev` 仍可用）。
- **AC5**：前端拒绝 `//evil.com`、`https://evil.com`、`/\evil.com`、`javascript:...` 重定向与下载链接；双标签页并发刷新遇 CSRF 轮换不会误踢登出，跨标签页登出/切号能即时同步；前后端定向测试、`vue-tsc && vite build`、OpenAPI 导出一致性及仓库卫生检查全部通过。
