# 第三批 A：前端 HttpOnly Cookie 会话改造、刷新登出与 CSRF 防护（技术设计）

## 1. 架构总览与信任边界

```text
Browser SPA (零 localStorage JWT)
  │  1. POST /api/v1/auth/login (withCredentials: true)
  │◀── Set-Cookie: md2word_access_token  (HttpOnly, Path=/api, Max-Age=1800)
  │◀── Set-Cookie: md2word_refresh_token (HttpOnly, Path=/api/v1/auth, Max-Age=604800)
  │◀── Set-Cookie: md2word_csrf_token    (JS可读, Path=/, Max-Age=604800)
  │
  │  2. API 读请求: Cookie 自动携带 md2word_access_token
  │  3. API 写请求: Cookie + Header X-CSRF-Token (读自 md2word_csrf_token) + Origin
  │  4. 401 静默刷新 (单飞锁): POST /api/v1/auth/refresh (Cookie 自动携带 refresh + X-CSRF-Token)
  │  5. 第三方 S3 预签名上传: fetch(..., credentials="omit") 绝不带 Cookie/CSRF
  ▼
FastAPI API
  ├── Authorization: Bearer 存在 → 仅走 Bearer 校验（CLI/脚本兼容，免 CSRF，不降级 Cookie）
  └── 无 Authorization 且 AUTH_COOKIE_ENABLED=true → 读 Access Cookie → 写请求强检 CSRF → 鉴权通过
```

---

## 2. 后端设计

### 2.1 `app/core/config.py` 与 `app/core/errors.py`

1. **`app/core/errors.py`**：
   - 在 `ApiErrorCode` 中注册 `"csrf_failed"`，在 `APPLICATION_ERROR_HTTP_STATUS` 映射为 `403`（`status.HTTP_403_FORBIDDEN`）。
2. **`app/core/config.py`** 新增配置项与校验：
   - `auth_cookie_enabled: bool = True`
   - `auth_access_cookie_name: str = "md2word_access_token"`
   - `auth_refresh_cookie_name: str = "md2word_refresh_token"`
   - `auth_csrf_cookie_name: str = "md2word_csrf_token"`
   - `auth_cookie_access_token_expire_minutes: int = Field(default=30, ge=5, le=1440)`
   - `auth_refresh_token_expire_minutes: int = Field(default=10080, ge=30, le=43200)`
   - `auth_cookie_secure: bool | None = None`
   - `auth_cookie_samesite: Literal["lax", "strict", "none"] = "lax"`
   - `auth_cookie_domain: str = ""`
   - 属性 `effective_auth_cookie_secure -> bool`：若 `auth_cookie_secure is not None` 返回其值，否则返回 `self.production_like`。
   - 校验器：
     - 3 个 Cookie 名称去空白后必须为合法非空 ASCII Cookie 名称（仅 `[A-Za-z0-9._-]`）且互不相同；
     - `auth_cookie_samesite == "none"` 时要求 `effective_auth_cookie_secure` 为 `True`（遵循浏览器规范，防配置失误）；
     - `auth_refresh_token_expire_minutes >= auth_cookie_access_token_expire_minutes`。
3. **`app/core/startup_guard.py`**：
   - 在 `build_sanitized_startup_config_summary()` 中补充非敏感字段：`auth_cookie_enabled`、`auth_cookie_secure`、`auth_cookie_samesite`、`auth_cookie_access_token_expire_minutes`、`auth_refresh_token_expire_minutes`；
   - 在 `PRODUCTION_STRICT_CONFIG_GUARD=true` 且 `auth_cookie_enabled=True` 时，若显式配置了 `AUTH_COOKIE_SECURE=false` 则阻断启动（防止生产 HTTPS 误降级为明文 Cookie）。

### 2.2 `app/services/auth/service.py`

1. **`issue_access_token(self, user: AuthenticatedUser, *, expire_minutes: int | None = None) -> IssuedToken`**：
   - 载荷新增 `"typ": "access"`；
   - `ttl_minutes = self.settings.auth_access_token_expire_minutes if expire_minutes is None else expire_minutes`。
2. **`authenticate_bearer_token(self, token: str) -> AuthenticatedUser`**：
   - 解码后检查 `token_type = payload.get("typ")`：若 `token_type is not None and token_type != "access"`，抛 `TokenValidationError("invalid_token", "token 类型无效。")`（阻止 Refresh Token 被当作 Access Token 使用，同时平滑兼容升级前无 `typ` 的未到期访问令牌）。
3. **新增 `issue_refresh_token(self, user: AuthenticatedUser) -> IssuedToken`**：
   - 使用主密钥签发 HS256 JWT，载荷：`iss`、`aud`、`jti: uuid4().hex`、`"typ": "refresh"`、`"sub": user.id`、`"token_version": user.token_version`、`"iat"`、`"exp"`（有效期 `auth_refresh_token_expire_minutes`）。
4. **新增 `authenticate_refresh_token(self, token: str) -> AuthenticatedUser`**：
   - 复用 hardened `_decode_jwt(token)`（纯 ASCII 3 段、字节级常量时间双密钥验签、`iss`/`aud`、`type(exp) is int`）；
   - 强制校验 `payload.get("typ") == "refresh"`；
   - 强制校验 `type(payload.get("token_version")) is int`，实时查询 `user_repository.get_internal_user(user_id)`，确认用户 `status == "active"` 且 `user.token_version == token_version`。

### 2.3 新增统一 Cookie 与 CSRF 模块 `app/api/cookie_auth.py`

职责单一、集中管理 Cookie 读写与 CSRF 校验，避免散落到各路由：

1. **`set_auth_cookies(response: Response, settings: Settings, *, access_token: str, refresh_token: str, csrf_token: str | None = None) -> str`**：
   - 若 `not settings.auth_cookie_enabled` 直接返回空串；
   - `csrf_value = csrf_token or secrets.token_urlsafe(32)`；
   - 公共参数：`secure=settings.effective_auth_cookie_secure`、`samesite=settings.auth_cookie_samesite`、`domain=settings.auth_cookie_domain.strip() or None`；
   - 写入 3 个 Cookie：
     - `settings.auth_access_cookie_name`: `httponly=True`, `path="/api"`, `max_age=settings.auth_cookie_access_token_expire_minutes * 60`
     - `settings.auth_refresh_cookie_name`: `httponly=True`, `path="/api/v1/auth"`, `max_age=settings.auth_refresh_token_expire_minutes * 60`
     - `settings.auth_csrf_cookie_name`: `httponly=False`, `path="/"`, `max_age=settings.auth_refresh_token_expire_minutes * 60`
2. **`clear_auth_cookies(response: Response, settings: Settings) -> None`**：
   - 按完全一致的 `path` / `domain` / `secure` / `samesite` / `httponly` 属性逐个 `delete_cookie`（确保浏览器精确清除）。
3. **`verify_cookie_csrf(request: Request, settings: Settings) -> None`**：
   - 仅在非安全方法（`request.method.upper() not in {"GET", "HEAD", "OPTIONS"}`）执行；
   - **Double-Submit 校验**：
     - 读取 `cookie_csrf = request.cookies.get(settings.auth_csrf_cookie_name)` 与 `header_csrf = request.headers.get("X-CSRF-Token")`；
     - 校验两者均为 `str`、纯 ASCII、`16 <= len(value) <= 256`，并以 `secrets.compare_digest(cookie_csrf.encode("ascii"), header_csrf.encode("ascii"))` 精确匹配；不符抛 `ApiError(403, "csrf_failed", "CSRF 校验失败，请刷新页面后重试。")`。
   - **同源 / 白名单 Origin 校验**：
     - 优先读取 `Origin` 头；若不存在则尝试读取 `Referer` 头并提取 `scheme://netloc`；
     - 若存在任一源标识：规范化为小写 `scheme://host[:port]`，允许集合为 `{当前请求自身有效 origin} ∪ {规范化后的 settings.cors_origins}`（请求自身 origin 计算考虑 `x-forwarded-proto`、`host`，并归一化默认端口 `:80`/`:443`）；不在允许集合内则抛 `403 csrf_failed`。

### 2.4 `app/api/dependencies.py`（双模鉴权且 100% 兼容直接调用）

- 新增轻量依赖：
  ```python
  def _get_request(request: Request) -> Request:
      return request
  ```
- 各认证依赖（`require_jobs_access`、`require_jobs_actor`、`require_job_ops_access`、`require_job_ops_actor`、`require_admin_access`、`require_authenticated_or_admin_access`、`require_admin_actor`、`require_admin_user_or_token_actor`、`require_current_user`、`require_current_user_or_admin_token_user`）在参数列表尾部增加 `request: Request | None = Depends(_get_request)`，内部通过 `_as_request(request)`（`request if isinstance(request, Request) else None`）兼容直接 Python 位置/关键字调用；
- `_optional_jwt_user(runtime, authorization, request)` 与 `_required_jwt_user(runtime, authorization, request)` 统一实现优先级：
  1. 若 `_normalize_optional_text(authorization) is not None`：严格按 Bearer 解析并验证（**不回退 Cookie、免检 CSRF**）；
  2. 否则若 `request is not None and runtime.settings.auth_cookie_enabled`：读取 `cookie_token = _normalize_optional_text(request.cookies.get(runtime.settings.auth_access_cookie_name))`：
     - 若存在：先调用 `_validate_token(runtime, cookie_token)`，再对非安全 HTTP 方法调用 `verify_cookie_csrf(request, runtime.settings)`！（注：先验 CSRF 还是先验 Token？**先验 CSRF** 更好——跨站伪造写请求在无合法 CSRF 头时直接 403 拒绝，不暴露 Token 是否过期；但若 Cookie 已过期而前端准备 401 刷新，注意前端对所有写请求始终自带 `X-CSRF-Token` 头，因此正常浏览器请求在 Access Cookie 过期时 CSRF 校验必过，随后由 `_validate_token` 返回 `401 token_expired` 精准触发前端静默 `/auth/refresh`！这完美兼顾防跨站探测与 401 自动刷新！）
     - 对 `require_admin_user_or_token_actor`：当 `authorization` 为空且存在 Access Cookie 时同样路由至 `require_admin_actor`。

### 2.5 `app/api/v1/routers/auth.py` 与 `auth_schemas.py`

- **`POST /api/v1/auth/login`**：
  - 接收 `response: Response`；
  - 签发 JSON 返回用 `access_token`（沿用 `auth_access_token_expire_minutes`）；若 `auth_cookie_enabled=True`，另签发短期 Cookie `cookie_access = auth_service.issue_access_token(user, expire_minutes=settings.auth_cookie_access_token_expire_minutes)` 与 `refresh = auth_service.issue_refresh_token(user)`，调用 `set_auth_cookies(response, settings, access_token=cookie_access.access_token, refresh_token=refresh.access_token)`；
  - 响应体结构保持 `AuthTokenResponse` 完全不变。
- **`POST /api/v1/auth/refresh`**（响应模型 `CurrentUserResponse`）：
  - 若 `not settings.auth_cookie_enabled`：返回 `ApiError(404, "not_found", "Cookie 会话刷新未启用。")`；
  - 强制执行 `verify_cookie_csrf(http_request, settings)`；
  - 读取 `md2word_refresh_token` Cookie；缺失或无效/过期/用户停用/`token_version` 不匹配时调用 `clear_auth_cookies(response, settings)` 并抛 `401`（`unauthorized` / `token_expired` / `invalid_token`）；
  - 校验通过后轮换签发全新 `cookie_access`、`refresh` 与 `csrf_token` 写入响应 Cookie，返回 `CurrentUserResponse`（零明文 Token 出现在响应体）；
  - **注意**：异常响应（如 401）通过 FastAPI `ApiError` handler 返回新 `JSONResponse` 时，原 `response` 参数上的 `Set-Cookie` 不会自动合并到异常响应里！因此失败清 Cookie 需借助 `ApiError(..., headers=...)` 或返回自定义清理头，或新增小 helper `build_clear_cookie_headers(settings)` 挂到 `ApiError.headers`（`design.md` 提前识别该 FastAPI 经典陷阱，实施时零踩坑！）。
- **`POST /api/v1/auth/logout`**（响应模型 `AuthLogoutResponse(status: Literal["ok"] = "ok")`）：
  - 若请求携带任意认证 Cookie 且未带合法 Bearer 头：执行 `verify_cookie_csrf(http_request, settings)` 防跨站登出攻击；
  - 尽力识别当前用户（优先 Bearer，其次 Access Cookie，其次 Refresh Cookie；识别失败不阻断登出）并记录 `auth.logout` 审计事件；
  - 调用 `clear_auth_cookies(response, settings)` 返回 `{"status": "ok"}`。
- **`POST /api/v1/auth/change-password`**：
  - 改密成功并记录审计后，调用 `clear_auth_cookies(response, settings)`，保持返回 `CurrentUserResponse`。

---

## 3. 前端设计

### 3.1 `frontend/src/utils/authStorage.ts`

- 废弃 `localStorage` 存储令牌：
  - 新增 `LEGACY_TOKEN_STORAGE_KEY = "md2word.frontend.access_token"` 与 `DEFAULT_CSRF_COOKIE_NAME = "md2word_csrf_token"`；
  - `purgeLegacyStoredToken()`：安全删除 `window.localStorage.removeItem(LEGACY_TOKEN_STORAGE_KEY)`（吞掉隐私模式 `SecurityError` 以外的异常？仅 `try { window.localStorage.removeItem(...) } catch { /* 忽略受限存储环境 */ }`）；
  - `getCsrfTokenFromCookie(cookieName = DEFAULT_CSRF_COOKIE_NAME): string | null`：解析 `document.cookie`，URL 解码并返回对应值；
  - 移除或废弃 `setStoredToken`/`getStoredToken` 写 `localStorage` 能力（绝不再向 `localStorage` 写入任何令牌）。

### 3.2 `frontend/src/api/client.ts`

- `apiClient = axios.create({ baseURL: ..., timeout: 50_000, withCredentials: true, headers: { "Content-Type": "application/json" } })`；
- **请求拦截器**：
  - 不再注入 `Authorization: Bearer`；
  - 对非安全方法（`POST`/`PUT`/`PATCH`/`DELETE`），读取 `getCsrfTokenFromCookie()` 并写入 `X-CSRF-Token` 请求头。
- **响应拦截器（单飞静默刷新）**：
  - 仅在 `status === 401` 且当前请求未标记 `_csrfRetried/_authRefreshed` 且 URL 非 `/api/v1/auth/login`、`/api/v1/auth/refresh`、`/api/v1/auth/logout` 时：
    - 复用模块级 `let pendingRefresh: Promise<void> | null = null` 并合并发 401，调用一次原生 `apiClient.post("/api/v1/auth/refresh", undefined, { _skipAuthRefresh: true })`；
    - 刷新成功后重放原请求（标记 `_authRefreshed = true`，且请求拦截器会自动读取轮换后的最新 `X-CSRF-Token`！）；
    - 刷新失败则调用 `unauthorizedHandler?.(clientError)` 并 reject 原始/最新错误。

### 3.3 `frontend/src/utils/upload.ts`

- `uploadFileContent(authorization: FileUploadUrlResponse, file: File): Promise<FileUploadResponse>`（保留可选第 3 参 `_token?: string | null` 兼容旧调用签名，但不再使用 Bearer）：
  - 判断 `isApiProxyUpload = shouldAttachBearerForApiUpload(authorization.upload_url)`（改名为 `isApiProxyUploadUrl`）：
    - `true`（同源 `/api/v1/files/*/content`）：`credentials = "include"`，读取 `getCsrfTokenFromCookie()` 写入 `X-CSRF-Token`；若响应 401 可在调用前/失败后按与 `client.ts` 一致的刷新策略重试一次或交由 `unauthorizedHandler`；
    - `false`（外部 S3 预签名 URL）：`credentials = "omit"`，绝不附加 `X-CSRF-Token` 或 `Authorization`。

### 3.4 `frontend/src/stores/auth.ts` 与 `frontend/src/router/index.ts`

- **`useAuthStore`**：
  - 启动时执行一次 `purgeLegacyStoredToken()`；
  - 状态：`user = ref<CurrentUserResponse | null>(null)`、`bootstrapped = ref(false)`、`isAuthenticated = computed(() => Boolean(user.value))`（不再持久化 `token`）；
  - `login(payload)`：调用 `authApi.login(payload)`，仅提取用户上下文写入 `user`、`bootstrapped = true`，绝不把 `response.access_token` 存入 `localStorage` 或 store；
  - `loadCurrentUser()`：调用 `authApi.me()`，成功写 `user`、`bootstrapped = true`；失败（401）清 `user`、`bootstrapped = true` 并向外抛出以便路由守卫识别失效原因；
  - `clearSession()`：同步清空 `user = null`、`bootstrapped = true` 并 `purgeLegacyStoredToken()`（供 401 拦截器、改密后与测试使用，不触发网络请求）；
  - `logout()`：异步方法，先尽力调用 `await authApi.logout().catch(() => undefined)` 清理后端 Cookie，再 `clearSession()`。
- **`frontend/src/router/index.ts`**：
  - `beforeEach`：
    - 若 `!auth.bootstrapped`：先调用 `await auth.loadCurrentUser()`（捕获 401 记录原因并 `auth.clearSession()`）；
    - `to.path === "/login"` 且 `auth.isAuthenticated` → 跳转默认受保护首页；
    - `!isPublic` 且 `!auth.isAuthenticated` → `loginRedirect(to, reason)`；
    - 角色与权限检查保持不变；
  - `setUnauthorizedHandler` 改为调用 `auth.clearSession()` 并跳转 `/login`（避免被动 401 再次调用 `/auth/logout`）。

---

## 4. 风险权衡与回退策略

| 风险点 | 缓解措施 | 回退方式 |
|---|---|---|
| FastAPI 抛 `ApiError` 时响应对象上 `set_cookie`/`delete_cookie` 丢失 | 新增显式响应头构造方法，在 `/auth/refresh` 401 路径通过 `ApiError.headers`（或 `JSONResponse`）输出 `Set-Cookie` 清理头，并用单测断言响应头含 `Max-Age=0` | 无需特殊回退 |
| 并发请求同时遇到 Access Cookie 过期触发刷新风暴 | 前端 `client.ts` 单飞 `pendingRefresh` 锁合并所有并发 401 为单次 `/auth/refresh`，刷新后再统一用新 `X-CSRF-Token` 重放 | — |
| 前端上传 S3 预签名 URL 意外附带 Cookie 导致 CORS 预检失败或凭据泄露 | `upload.ts` 按 URL 路径显式分支：同源 `/api/v1/files/*/content` 用 `credentials: "include"` + CSRF，S3 外站显式 `credentials: "omit"` | — |
| 生产反向代理未转发 `X-Forwarded-Proto: https` 导致 Origin 校验误判 | `verify_cookie_csrf` 同时允许匹配 `settings.cors_origins`（生产已配置 `https://md2word.962850.xyz`）与请求自身有效 Origin | `AUTH_COOKIE_ENABLED=false` 一键回退 |
| 本地 HTTP 开发环境 `Secure` Cookie 无法写入 | `AUTH_COOKIE_SECURE` 默认 `None` 自动跟随 `production_like`（`dev`/`local`/`test` 为 `False`，生产为 `True`） | `AUTH_COOKIE_SECURE=false`（仅非严格模式） |
