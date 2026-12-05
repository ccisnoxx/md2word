# 第四批 A：边缘鉴权、HTTP 安全与防信息泄露加固（技术设计）

## 1. 总体架构与变更清单

| 模块 | 文件 | 核心变更 |
| :--- | :--- | :--- |
| 路由鉴权与健康脱敏 | `app/domains/templates/router.py`、`app/domains/translation/sets_router.py`、`app/domains/term_rules/categories_router.py`、`app/api/v1/routers/health.py`、`app/services/health_service.py`、`app/domains/document_jobs/downloads_router.py` | 7 处读/下载接口加 `require_authenticated_or_admin_access`；`/health/metrics` 加 `require_admin_user_or_token_actor`；`/health/ready` 脱敏 `jobs_dir`；下载响应统一补安全与禁缓存头 |
| 配置护栏与 CORS / 文档开关 | `app/core/config.py`、`app/core/startup_guard.py`、`app/main.py`、`.env.example` | 禁止 `APP_CORS_ORIGINS` 含 `*`；严格模式禁止非 HTTPS / localhost；收紧 `CORSMiddleware` 显式方法/头列表；新增 `APP_ENABLE_API_DOCS`、`APP_MAX_REQUEST_BODY_BYTES`、`MINERU_CALLBACK_MAX_BODY_BYTES`；生产默认关闭 `/docs`/`/redoc`/`/openapi.json` |
| HTTP 中间件与错误处理 | `app/api/middleware.py`、`app/api/errors.py`、`app/domains/jobs/mineru_callbacks_router.py` | `X-Trace-Id` 正则白名单；全局默认安全响应头；纯 ASGI `RequestBodyLimitMiddleware`（支持 `Content-Length` + chunked 计数）；422 全局剔除 `"input"`；全局 `Exception` 500 JSON 兜底；回调捕获畸形 JSON 返回 400 |
| Nginx 生产反代 | `deploy/nginx/md2word-api.962850.xyz.conf` | 移除 `cors-open.conf`；`server` 级补安全头与 SPA CSP；默认 `client_max_body_size 2m`，仅对上传路径放宽至 `64m` |
| 前端跳转与多标签页会话 | `frontend/src/utils/redirect.ts`（新）、`frontend/src/utils/authSessionSync.ts`（新）、`frontend/src/utils/download.ts`、`frontend/src/api/client.ts`、`frontend/src/stores/auth.ts`、`frontend/src/router/index.ts`、`frontend/src/pages/LoginPage.vue`、`frontend/src/pages/ForbiddenPage.vue` | 站内 `redirect` 严格白名单与 stale-chunk 同源复核；下载链接协议白名单；`BroadcastChannel` + `storage` 多标签页会话同步；`navigator.locks` + CSRF 轮换单次重试消除并发误踢 |
| 契约与规范同步 | `docs/api/openapi.json`、`.trellis/spec/backend/error-handling.md`、`.trellis/spec/backend/runtime-configuration.md` | 同步导出 OpenAPI 契约与后端错误/运行配置规范 |

---

## 2. 关键技术细节与边界设计

### 2.1 7 处业务读接口与 `/health/metrics` 鉴权 + `/health/ready` 脱敏
1. **业务读接口**：统一使用 `app/api/dependencies.py::require_authenticated_or_admin_access`（与 `app/domains/term_rules/sets_router.py` 及 `app/domains/translation/router.py` 完全一致）：
   - 合法用户 JWT（Bearer 或 HttpOnly Access Cookie）→ 放行；
   - 无 JWT 但带有效 `X-Admin-Token` → 放行；
   - 浏览器态（带 CSRF Cookie 提示但无有效 Access Cookie）→ 返 `401 unauthorized` 触发前端静默刷新；
   - 纯匿名请求 → 按 `require_admin_actor` 既有语义拒绝（`403`/`503`）。
2. **`/api/v1/health/metrics`**：添加 `_actor=Depends(require_admin_user_or_token_actor)`（与同文件第 39 行 `get_health_ops_alerts` 完全一致），缺失凭据返回 `401`，非管理员用户返回 `403 role_forbidden`，管理员 JWT（Cookie/Bearer）或 `X-Admin-Token` 正常返回 200。
3. **`/api/v1/health/ready` `jobs_dir` 脱敏**：
   ```python
   def _sanitized_jobs_dir_label(self) -> str:
       raw_data_dir = (self.settings.data_dir or "").strip()
       candidate = Path(raw_data_dir) if raw_data_dir else Path("var")
       if candidate.is_absolute() or ".." in candidate.parts:
           return "<configured>"
       return (candidate / "jobs").as_posix()
   ```
   - 保持 `HealthReadyResponse.jobs_dir: str` 类型与前端 `SystemStatusPage.vue:290` 显示兼容，永不输出宿主机绝对路径（如 `/app/var/jobs` 或开发者本机路径）。

### 2.2 CORS 校验与 `/docs` 生产关闭
1. **`Settings`（`app/core/config.py`）**：
   - 新增 `@field_validator("app_cors_origins")`：拆分逗号列表后，若任一 origin 为 `"*"` 或去除空白后含 `"*"` 通配符（如 `https://*.example.com`），立即抛 `ValueError("APP_CORS_ORIGINS 不允许包含通配符 *，因为服务启用了 allow_credentials=True。")`；
   - 新增 `app_enable_api_docs: bool | None = None`，属性 `effective_api_docs_enabled -> bool`：`return (not self.production_like) if self.app_enable_api_docs is None else self.app_enable_api_docs`；
   - 新增 `app_max_request_body_bytes: int = Field(default=2 * 1024 * 1024, ge=65_536, le=67_108_864)` 与 `mineru_callback_max_body_bytes: int = Field(default=1 * 1024 * 1024, ge=16_384, le=16_777_216)`。
2. **`validate_runtime_guardrails()`（`app/core/startup_guard.py`）**：
   - 在 `production_strict_config_guard=True` 下检查 `settings.cors_origins`：每项必须为 `https://` 且主机不得为 `localhost`、`127.0.0.1`、`::1`、`0.0.0.0`；违规写入 `violations` 拦截启动。
3. **`app/main.py`**：
   - `FastAPI(..., docs_url="/docs" if docs_enabled else None, redoc_url="/redoc" if docs_enabled else None, openapi_url="/openapi.json" if docs_enabled else None)`；
   - `CORSMiddleware` 显式声明：
     - `allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]`
     - `allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "X-Trace-Id", "X-Admin-Token", "X-Jobs-Token", "X-Actor-Id", "X-Requested-With"]`
     - `expose_headers=["X-Trace-Id", "Content-Disposition"]`。

### 2.3 中间件执行顺序、纯 ASGI 请求体上限、`X-Trace-Id` 与全局安全头
1. **中间件栈（从外到内）**：
   - `ServerErrorMiddleware`（Starlette 自动包裹，绑定 `errors.py::_unhandled_exception_handler` 作为极端兜底）
   - `CORSMiddleware`（确保 413/401/500 错误在合法跨域场景仍能正确附带 CORS 头）
   - `TraceAndSecurityHeadersMiddleware`（纯 ASGI，解析/校验 `X-Trace-Id`、统一附加安全响应头与访问日志，并在未捕获异常且未发头时在 CORS 内层发回脱敏 500 JSON）
   - `RequestBodyLimitMiddleware`（纯 ASGI，复用外层 `scope["state"]["trace_id"]`，流式统计请求字节）
   > 注意：由于 `RequestBodyLimitMiddleware` 提前返回 413 或 `_unhandled_exception_handler` 在最外层返回 500 时可能不经过 `trace_logging_middleware` 的正常返回分支，因此抽一个共享工具函数 `apply_security_headers(headers, *, path)` 和 `resolve_valid_trace_id(raw_value)`，在 `trace_logging_middleware`、`RequestBodyLimitMiddleware` 的 413 响应、以及 `_unhandled_exception_handler` 的 500 响应三处共用，确保 **2xx / 4xx / 413 / 500 全部响应** 均带合法 `X-Trace-Id` 与安全头！
2. **`X-Trace-Id` 校验规则**：
   - 正则 `_TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")`；
   - 若请求头存在且整串匹配（`fullmatch`）则沿用，否则生成 `uuid4().hex`。
3. **纯 ASGI `RequestBodyLimitMiddleware` 路径限额分档**：
   - 仅对包含请求体的常见写方法（`POST`、`PUT`、`PATCH`、`DELETE`）生效；
   - 路径分档（均先做归一化 path 匹配）：
     - `PUT /api/v1/files/{file_id}/content`：返回 `None`（跳过中间件，交由路由既有流式 `jobs_upload_max_bytes` 校验保留精确错误文案）；
     - 模板上传 3 路径（`POST /api/v1/templates`、`POST /api/v1/templates/{id}/versions`、`PUT /api/v1/templates/{id}/file`）：`settings.jobs_upload_max_bytes + 1_048_576`；
     - `POST /api/v1/mineru-callbacks/result`：`settings.mineru_callback_max_body_bytes`（默认 1 MiB）；
     - 词库导入（`POST /api/v1/term-rules/import`、`POST /api/v1/translation-term-sets/{id}/import`）：`max(settings.app_max_request_body_bytes, 4 * 1024 * 1024)`；
     - 其他全部路由：`settings.app_max_request_body_bytes`（默认 2 MiB）。
   - 双重拦截机制：
     1. 预检 `Content-Length`：若存在合法非负整数且 `> limit`，不读 body 直接返回 413 JSON；若 `Content-Length` 格式非法直接返回 400 JSON；
     2. 包装 `receive()`：累计 `bytes_read += len(message.get("body", b""))`；一旦 `> limit`，抛内部 `_BodyLimitExceeded`，若尚未发送响应头（`response_started == False`）则发送 413 JSON（`error_code: "file_too_large"`），绝不将超限数据继续读入内存。
4. **安全响应头集合**：
   - `X-Content-Type-Options: nosniff`
   - `X-Frame-Options: DENY`
   - `Referrer-Policy: strict-origin-when-cross-origin`
   - `Permissions-Policy: camera=(), microphone=(), geolocation=()`
   - 当路径不是 `/docs`、`/redoc`、`/docs/oauth2-redirect` 时，`Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`。
5. **422 剔除 `input` 与全局 500 兜底（`app/api/errors.py`）**：
   - `_validation_errors_for_response` 统一对所有路径执行 `[{k: v for k, v in err.items() if k != "input"} for err in exc.errors()]`；
   - 注册 `app.add_exception_handler(Exception, _unhandled_exception_handler)`：仅输出 `"服务器内部错误，请稍后重试。"`（不带 `str(exc)` 或堆栈），记录带 `trace_id` 的日志，并写入 `X-Trace-Id` 与安全头；
   - `not_found_http_exception(exc)`：若 `str(exc)` 包含系统路径特征（`os.sep` 开头、`[Errno 2]` 等），收敛为 `"请求的资源不存在。"`，保留业务中文提示（如 `"模板不存在: xxx"`）。

### 2.4 Nginx 站点配置（`deploy/nginx/md2word-api.962850.xyz.conf`）
- 移除 `location ^~ /api/` 下的 `include /etc/nginx/snippets/cors-open.conf;`；
- 在 443 `server` 块（已有 `add_header_inherit merge;`）追加：
  - `add_header X-Content-Type-Options "nosniff" always;`
  - `add_header X-Frame-Options "DENY" always;`
  - `add_header Referrer-Policy "strict-origin-when-cross-origin" always;`
  - `add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;`
  - `add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; font-src 'self' data:; connect-src 'self' https:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'" always;`
- `server` 级改为 `client_max_body_size 2m;`；新增精准上传 location（`location ~ ^/api/v1/(files/[^/]+/content|templates(?:/[^/]+/(?:versions|file))?)$`）继承相同代理片段并将 `client_max_body_size` 设为 `64m;`。

### 2.5 前端安全跳转、下载校验与多标签页会话/CSRF 竞态修复
1. **`frontend/src/utils/redirect.ts`**：
   - `sanitizeInternalRedirect(raw: unknown): string | null`：
     - 仅接受非空字符串；拒绝含控制字符（`[\u0000-\u001F\u007F]`）或反斜杠 `\`；
     - 必须以 `/` 开头且第 2 字符不得为 `/`（拦协议相对 `//evil.com`）；
     - 借助 `new URL(value, "https://md2word.invalid")` 复核 `parsed.origin === "https://md2word.invalid"`；
     - 拒绝 `parsed.pathname === "/login"`（防登录循环）；
     - 返回 `parsed.pathname + parsed.search + parsed.hash`。
   - `isSafeSameOriginReloadTarget(href: unknown, currentOrigin?: string): boolean`：供 `router/index.ts::reloadForStaleChunk` 校验 `router.resolve(to.fullPath).href` 与 `window.location.origin` 同源后再执行 `window.location.assign`。
2. **`frontend/src/utils/download.ts`**：
   - 新增 `isSafeDownloadUrl(url: string): boolean`：仅放行单斜杠站内路径（`/` 开头且非 `//`、无 `\`/控制字符）或 `http:` / `https:` 绝对 URL；`openDownloadLink` 遇到非法协议（如 `javascript:`、`data:`、`//evil.com`）直接返回 `false`。
   - 检查使用 `target="_blank"` 的下载 `<a>` 标签（`JobDetailHeader.vue`、`JobPublicationPanel.vue`、`JobsListPanel.vue`），统一使用 `isSafeDownloadUrl` 过滤并设 `rel="noopener noreferrer"`。
3. **`frontend/src/utils/authSessionSync.ts`**：
   - 使用 `BroadcastChannel("md2word.auth.session")` 广播 `{ type: "logout" | "login", userId?: string, at: number }`，并在不支持 `BroadcastChannel` 时自动降级至 `localStorage` 瞬时事件键 + `window.addEventListener("storage", ...)`（不存储任何令牌或敏感信息，仅存事件类型与时间戳）。
   - `stores/auth.ts`：`login()` 成功时广播 `"login"`，`logout()` 时广播 `"logout"`（提供 `subscribeAuthSessionSync` 供 `router/index.ts` 注册）；
   - `router/index.ts` 收到 `"logout"` 时清空本地 Pinia 会话并跳回 `/login`；收到 `"login"` 且当前在 `/login` 或 `auth.user?.id !== event.userId` 时刷新 `auth.loadCurrentUser()`（防止旧账号菜单或错误身份滞留）。
4. **`frontend/src/api/client.ts`（并发刷新 CSRF 轮换竞态修复）**：
   - 新增内部跨标签页互斥包装 `runWithCrossTabRefreshLock(task)`：若浏览器支持 `navigator.locks?.request`，以锁名 `"md2word-auth-refresh"` 串行跨页刷新；否则直接执行 `task()`（兼容 jsdom/旧浏览器）；
   - 在 `triggerSingleFlightRefresh()` 内：
     1. 锁外记录进入前的 `csrfBeforeLock = getCsrfTokenFromCookie()`；
     2. 进入锁后再次读取 `csrfInLock = getCsrfTokenFromCookie()`：若 `csrfBeforeLock` 非空且 `csrfInLock` 非空且两者不同，说明刚在等锁期间另一标签页已完成刷新并轮换了 Cookie，可直接返回 `undefined` 让原请求用最新 Access/CSRF Cookie 重放，无需重复打 `/refresh`；
     3. 否则发送 `POST /api/v1/auth/refresh`；若返回 `403` 且 `code === "csrf_failed"`，且此时 `getCsrfTokenFromCookie()` 与发送前 `csrfSent` 不同（另一标签页恰在飞行途中完成轮换），则以最新 CSRF Cookie **重试 1 次**；仍失败或出现 `401`/非轮换 `403` 时再调用 `unauthorizedHandler`。
   - 对普通写请求响应拦截器：若遇 `403` 且 `code === "csrf_failed"`、尚未重试（`!originalConfig._csrfRetried`）、且最新 Cookie 与当时请求头 `X-CSRF-Token` 不同，则标记 `_csrfRetried = true` 并用最新 Cookie 重试一次（零死循环风险）。

---

## 3. 风险与兼容影响说明

1. **匿名调用历史测试更新（预期契约收敛）**：
   - `tests/test_fastapi_jobs_backend.py` 中对 `/api/v1/health/metrics`、`/api/v1/templates`、`/api/v1/translation-term-sets`、`/api/v1/term-rule-categories` 的既有匿名调用需补传测试鉴权头（同时新增专门的匿名拒绝断言），以确保既落实鉴权收敛又不破坏既有回归。
   - `tests/test_template_default_switch_mysql.py` 与 `tests/integration/template_catalog_compose.py` 中如存在匿名读取 `/api/v1/templates` 也同步检查补齐。
2. **OpenAPI 契约导出**：
   - 7 个业务读接口与 `/health/metrics` 新增安全依赖后，必须运行 `scripts/ops/export_openapi.py` 更新 `docs/api/openapi.json` 并通过 `tests/test_openapi_export.py` 校验。
3. **测试中 500 预期行为**：
   - 注册全局 `Exception` 处理器后，`TestClient(app)` 默认 `raise_server_exceptions=True` 仍会在测试中抛出服务端未捕获异常（Starlette 机制），仅当 `raise_server_exceptions=False` 或真实生产 uvicorn 运行时输出脱敏 500 JSON，不影响既有异常传播单测。
