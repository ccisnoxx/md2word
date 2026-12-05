# 第四批 A：边缘鉴权、HTTP 安全与防信息泄露加固（实施计划）

## 1. 实施步骤

### Step 1：配置护栏、CORS 收紧与生产 `/docs` 开关（R2 & R5 部分）
1. 修改 `app/core/config.py`：
   - 新增 `app_cors_origins` 校验器（无条件禁止 `*`）；
   - 新增 `app_enable_api_docs`（及 `effective_api_docs_enabled` 属性）、`app_max_request_body_bytes`（默认 2 MiB）、`mineru_callback_max_body_bytes`（默认 1 MiB）。
2. 修改 `app/core/startup_guard.py`：严格生产模式下拒绝非 `https://` 或 `localhost`/`127.0.0.1`/`[::1]` 的 CORS 源，并在脱敏启动摘要中记录 `api_docs_enabled`。
3. 修改 `.env.example`：移除生产模板中 `APP_CORS_ORIGINS` 的 `localhost` 项，并补充可选文档/请求体上限注释。
4. 修改 `deploy/nginx/md2word-api.962850.xyz.conf`：移除 `cors-open.conf`，补齐全局安全头与兼容 S3 的 SPA CSP，将默认 `client_max_body_size` 收紧至 `2m` 并为上传路径单设 `64m`。

### Step 2：HTTP 中间件、纯 ASGI 请求体上限与统一错误处理（R3, R4, R5）
1. 修改 `app/api/middleware.py`：
   - 新增 `resolve_valid_trace_id()`（`^[A-Za-z0-9._-]{1,64}$` 白名单）与 `apply_security_headers()`（统一默认安全头 + 非文档路径 `CSP`）；
   - 新增纯 ASGI `RequestBodyLimitMiddleware`（`Content-Length` 预检 + chunked 实读计数 + 分路径限额 + 413 统一 JSON）；
   - 更新 `trace_logging_middleware` 使用合法化 `trace_id` 并补齐安全响应头。
2. 修改 `app/api/errors.py`：
   - `_validation_errors_for_response` 对全部接口统一剔除 `"input"`；
   - `not_found_http_exception` 过滤系统绝对路径形态文案；
   - 注册全局 `Exception` 处理器 `_unhandled_exception_handler` 返回统一脱敏 500 JSON（含 `X-Trace-Id` 与安全头）。
3. 修改 `app/main.py`：接入 `effective_api_docs_enabled`、显式 `CORSMiddleware` 方法/头白名单与 `RequestBodyLimitMiddleware`。
4. 修改 `app/domains/jobs/mineru_callbacks_router.py`：捕获 `request.json()` 的 `ValueError`/`UnicodeDecodeError` 返回 `400 invalid_request`。

### Step 3：7 处业务读接口与 `/health/metrics` 鉴权、`/health/ready` 脱敏及下载头补齐（R1 & R3 部分）
1. 修改 `app/domains/templates/router.py`（3 处读/下载路由加 `require_authenticated_or_admin_access`，模板下载补 `nosniff` + `private, no-store` + `no-referrer`）。
2. 修改 `app/domains/translation/sets_router.py`（3 处读/草稿路由加 `require_authenticated_or_admin_access`）。
3. 修改 `app/domains/term_rules/categories_router.py`（分类列表加 `require_authenticated_or_admin_access`）。
4. 修改 `app/api/v1/routers/health.py`（`/health/metrics` 加 `require_admin_user_or_token_actor`）与 `app/services/health_service.py`（脱敏 `jobs_dir`）。
5. 修改 `app/domains/document_jobs/downloads_router.py`（`FileResponse`/`RedirectResponse` 统一补 `nosniff`、`private, no-store`、`no-referrer`）。
6. 运行 `scripts/ops/export_openapi.py` 同步 `docs/api/openapi.json`，并更新直接匿名调用上述接口的既有测试夹具。

### Step 4：前端安全跳转、下载校验与多标签页会话/CSRF 竞态修复（R6）
1. 新增 `frontend/src/utils/redirect.ts`（`sanitizeInternalRedirect`、`isSafeSameOriginReloadTarget`）并接入 `LoginPage.vue`、`ForbiddenPage.vue`、`router/index.ts`。
2. 更新 `frontend/src/utils/download.ts`（`isSafeDownloadUrl`）及模板/任务页外链 `rel="noopener noreferrer"`。
3. 新增 `frontend/src/utils/authSessionSync.ts`（`BroadcastChannel` + `storage` 降级）并接入 `stores/auth.ts` 与 `router/index.ts`。
4. 更新 `frontend/src/api/client.ts`：加入 `navigator.locks` 跨页刷新串行与 `403 csrf_failed` 轮换单次自动重试。

### Step 5：全栈回归测试、规范同步与独立只读审查
1. 新增后端测试 `tests/test_edge_auth_and_http_security_batch4a.py` 与前端测试（覆盖 `redirect.ts`、`download.ts`、`authSessionSync.ts`、`client.ts` 并发 CSRF 轮换竞态与 `router/index.test.ts`）。
2. 同步 `.trellis/spec/backend/error-handling.md` 与 `.trellis/spec/backend/runtime-configuration.md`。
3. 运行最小定向验证矩阵（V1–V4）并派发独立只读审查子代理做完整边界与回归审查。

---

## 2. 最小定向验证矩阵

| 编号 | 验证目标 | 执行命令 |
| :--- | :--- | :--- |
| V1 | Batch 4A 后端专项测试 + Cookie/CSRF + 启动护栏 + OpenAPI 导出与依赖声明 | `.venv/bin/python -m unittest tests.test_edge_auth_and_http_security_batch4a tests.test_cookie_auth_and_csrf tests.test_production_startup_guardrails tests.test_openapi_export tests.test_runtime_dependency_declarations` |
| V2 | 受鉴权变更影响的既有后端路由与健康检查用例 | `.venv/bin/python -m unittest tests.test_fastapi_jobs_backend`（或精准受影响测试类，确认零回归） |
| V3 | 前端单测（含新增跳转/下载/跨页同步/CSRF 竞态用例）与类型/构建检查 | `cd frontend && npm test -- --run` 与 `cd frontend && npx vue-tsc --noEmit && npm run build` |
| V4 | 变更文件仓库卫生检查 | `.venv/bin/python scripts/ops/check_repository_hygiene.py --files <touched-files>` |

> **未本地覆盖范围（实施后将如实记录）**：生产宿主机真实 Nginx 重载与跨浏览器真实双标签页端到端网络延迟实测（本地通过 Vitest 模拟 `BroadcastChannel`/`navigator.locks`/Cookie 轮换及 `nginx` 静态规则核对覆盖）。
