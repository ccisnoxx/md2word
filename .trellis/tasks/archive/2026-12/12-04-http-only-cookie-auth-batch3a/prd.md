# 第三批 A：前端 HttpOnly Cookie 会话改造、刷新登出与 CSRF 防护（PRD）

## 目标与业务价值

在第一、二批安全与稳定性加固（基线 `1e850360`）之上，消除源码审查中残留的最高优先级前端会话风险（长期 JWT 明文存放在 `window.localStorage`，一旦存在 XSS 即导致跨会话长期接管），同时坚守**零新增第三方依赖（不改动离线 wheel 锁与前端依赖锁）、零数据库 DDL、保持 CLI/运维脚本及既有后端单测的 Bearer 鉴权完全兼容**的原则：

1. 将浏览器端认证凭据从 `localStorage` 迁移为短期 `HttpOnly` Access Cookie + 窄路径 `HttpOnly` Refresh Cookie（采用已确认的**方案 A**：无状态 `token_version` 绑定 Refresh JWT，无需新增数据库表）；
2. 为浏览器 Cookie 态写请求补齐 Double-Submit Cookie + `Origin/Referer` 双重 CSRF 防护（纯 Bearer 凭据请求免检）；
3. 补齐 `POST /api/v1/auth/refresh` 与 `POST /api/v1/auth/logout` 端点，并在改密后主动清理浏览器会话 Cookie；
4. 前端彻底停止在 `localStorage` 持久化访问令牌（并主动清理升级前浏览器残留的旧键），支持页面刷新无感恢复会话与 401 单次并合静默刷新。

## 已证实基线事实（源码锚点：`1e850360`）

- **前端令牌存放与注入点**：
  - `frontend/src/utils/authStorage.ts:1-21` 将访问令牌明文保存在 `window.localStorage["md2word.frontend.access_token"]`；
  - `frontend/src/api/client.ts:15-41` 未开启 `withCredentials`，由请求拦截器附加 `Authorization: Bearer`；
  - `frontend/src/utils/upload.ts:25-58` 仅在同源 `/api/v1/files/*/content` 上传时由 `PdfUploadPanel.vue:487` 和 `TemplateDetailPage.vue:455` 传入 `auth.token` 挂 Bearer 头，未区分 `credentials: "include"` 与 S3 直传 `credentials: "omit"`；
  - `frontend/src/stores/auth.ts:73-116` 与 `frontend/src/router/index.ts:246-305` 以 `auth.token` 存在性判定已登录态，登出仅清本地状态，不调用后端登出接口；
  - `frontend/tests/smoke/*.spec.ts` 中有 12 个 Playwright 用例通过 `localStorage.setItem("md2word.frontend.access_token", ...)` 预置测试态并 mock `GET /api/v1/auth/me`（其中 `core-flow.spec.ts:2101` 另行调用 `localStorage.removeItem` 模拟失效）。
- **后端认证与代理拓扑**：
  - `app/api/dependencies.py:24-266` 集中承载全站认证入口（全部汇聚于 `_optional_jwt_user` / `_required_jwt_user`），且 `tests/test_auth_and_token_hardening.py:55-65` 等单测直接按位置/关键字参数调用 `require_jobs_actor`/`require_admin_actor`（不传 `request`）；
  - `app/api/v1/routers/auth.py:37-156` 仅有 `POST /login`、`GET /me`、`POST /change-password`，尚无 `/refresh` 与 `/logout`；改密后前端 `AppLayout.vue:276-279` 提示用户重新登录并跳转 `/login?auth=password_changed`；
  - `app/services/auth/service.py:113-196` 签发的 JWT 尚无 `typ` 用途区分字段，但已绑定 `user.token_version`、支持双密钥平滑轮换与 `iss`/`aud`/`jti`；
  - `app/main.py:155-163` 已启用 `CORSMiddleware(..., allow_credentials=True)`；开发期 `frontend/vite.config.ts:20-25` 与生产宿主机 Nginx 均为同源 `/api` 代理。

## 需求清单

### R1：无状态 Refresh JWT 与用途严格隔离（零 DDL）

1. **Token 用途隔离（`typ` 声明）**：
   - `AuthService.issue_access_token(user, *, expire_minutes: int | None = None)`：在载荷中写入 `"typ": "access"`（允许可选覆写有效期，供短期浏览器 Access Cookie 签发复用）；
   - `AuthService.authenticate_bearer_token(token)`：若载荷中存在 `"typ"` 且不等于 `"access"`（特别是 `"refresh"`），必须拒绝返回 `invalid_token`（旧无 `typ` 未到期访问令牌平滑兼容）；
   - 新增 `AuthService.issue_refresh_token(user)` 与 `AuthService.authenticate_refresh_token(token)`：载荷含 `iss`、`aud`、`jti`、`"typ": "refresh"`、`sub`、`token_version`、`iat`、`exp`；校验强制要求 `payload.get("typ") == "refresh"`、签名有效（支持 `AUTH_JWT_PREVIOUS_SECRET_KEY` 双密钥平滑轮换）、未过期、且对应用户仍 `status == "active"` 且 `user.token_version == token_version`。
2. **配置项（均强校验，支持应急开关回退）**：
   - `AUTH_COOKIE_ENABLED: bool = True`（设为 `false` 时后端不下发也不读取认证 Cookie，一键回退纯 Bearer）；
   - `AUTH_ACCESS_COOKIE_NAME: str = "md2word_access_token"`；
   - `AUTH_REFRESH_COOKIE_NAME: str = "md2word_refresh_token"`；
   - `AUTH_CSRF_COOKIE_NAME: str = "md2word_csrf_token"`；
   - `AUTH_COOKIE_ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=30, ge=5, le=1440)`（浏览器 Access Cookie 默认 30 分钟短期有效）；
   - `AUTH_REFRESH_TOKEN_EXPIRE_MINUTES: int = Field(default=10080, ge=30, le=43200)`（Refresh Cookie 默认 7 天有效）；
   - `AUTH_COOKIE_SECURE: bool | None = None`（默认 `None` 自动跟随 `settings.production_like`：生产/公开部署自动 `True`，本地 `dev`/`local`/`test` 自动 `False`）；
   - `AUTH_COOKIE_SAMESITE: Literal["lax", "strict", "none"] = "lax"`（若设为 `"none"` 且有效 `secure=False` 则构造校验失败关闭）；
   - `AUTH_COOKIE_DOMAIN: str = ""`（默认空串即最安全的 host-only Cookie）。

### R2：后端双模鉴权、CSRF 守卫与会话端点（兼容 Bearer CLI/脚本）

1. **双模鉴权优先级（`app/api/dependencies.py`）**：
   - 通过 FastAPI 子依赖安全注入 `Request`（保持 `require_jobs_actor`/`require_admin_actor` 等函数在直接 Python 单测调用时的签名 100% 向后兼容）；
   - 存在非空白 `Authorization` 头时：严格仅按 Bearer 校验（无效 Bearer 直接 401，绝不静默降级到 Cookie），且纯 Bearer 请求免检 CSRF；
   - 未提供 `Authorization` 头且 `AUTH_COOKIE_ENABLED=true` 且存在 `md2word_access_token` Cookie 时：校验 Access Cookie，若 HTTP 方法属于非安全写方法（`POST`/`PUT`/`PATCH`/`DELETE`），**必须先通过 CSRF 校验**再返回用户上下文。
2. **CSRF 双重防护（`app/api/cookie_auth.py`）**：
   - 新增稳定错误码 `csrf_failed`（映射 HTTP `403`）；
   - Double-Submit Cookie：读取 `md2word_csrf_token` Cookie 与请求头 `X-CSRF-Token`，二者均须为非空纯 ASCII（长度 16..256）且经字节级 `secrets.compare_digest` 精确匹配；
   - 同源校验：若请求携带 `Origin` 头（或无 `Origin` 但携带 `Referer` 头），提取其 `scheme://host[:port]`，必须匹配当前请求自身有效 Origin（识别可信 `X-Forwarded-Proto`/`Host`）或命中 `settings.cors_origins`；跨站未知源直接返回 `403 csrf_failed`。
3. **Auth 路由端点（`app/api/v1/routers/auth.py`）**：
   - `POST /api/v1/auth/login`：保持既有 `AuthTokenResponse` 响应结构不变（兼容运维脚本与既有测试），当 `AUTH_COOKIE_ENABLED=true` 时同步下发：
     - `md2word_access_token`（`HttpOnly=True`, `Path="/api"`, `max_age=cookie_access_ttl`）
     - `md2word_refresh_token`（`HttpOnly=True`, `Path="/api/v1/auth"`, `max_age=refresh_ttl`）
     - `md2word_csrf_token`（`HttpOnly=False`, `Path="/"`, `max_age=refresh_ttl`，由 `secrets.token_urlsafe(32)` 生成）
   - `POST /api/v1/auth/refresh`（新增）：在 `AUTH_COOKIE_ENABLED=false` 时返回 `404`/`503` 或明确拒绝；启用时强制校验 CSRF 与 `md2word_refresh_token` Cookie，签发并轮换全新的 Access Cookie、Refresh Cookie 与 CSRF Cookie，返回 `CurrentUserResponse`（响应体**绝不暴露**任何原始 Token）；刷新失败时主动清理损坏/过期 Cookie 并返回 `401`；
   - `POST /api/v1/auth/logout`（新增）：若携带 Cookie 则校验 CSRF（避免跨站强制登出攻击），清理全部 3 个认证 Cookie（精确匹配 `path`/`domain`/`samesite`/`secure`），若能解析出当前用户则记录 `auth.logout` 审计事件，幂等返回 `{"status": "ok"}`；
   - `POST /api/v1/auth/change-password`：改密成功后除原响应 `CurrentUserResponse` 外，同步清理全部 3 个认证 Cookie，与前端“密码已修改，请重新登录”流程闭环；
   - 同步刷新 `docs/api/openapi.json` 并保证 `tests/test_openapi_export.py` 通过。

### R3：前端零 `localStorage` 令牌迁移与静默刷新

1. **彻底移除 `localStorage` 令牌存储**：
   - `frontend/src/utils/authStorage.ts`：不再读写 `localStorage["md2word.frontend.access_token"]`；提供 `purgeLegacyStoredToken()`（启动与登出时清除升级前浏览器遗留的旧键）与 `getCsrfTokenFromCookie()`；
   - `frontend/src/api/client.ts`：开启 `withCredentials: true`；请求拦截器不再挂 `Authorization: Bearer`，对 `POST`/`PUT`/`PATCH`/`DELETE` 自动注入 `X-CSRF-Token`；响应拦截器遇 `401`（排除 `/api/v1/auth/login`、`/api/v1/auth/refresh`、`/api/v1/auth/logout` 与已重试请求）通过单飞并发并合锁触发一次 `POST /api/v1/auth/refresh`，成功后重放原请求，失败则调用 `unauthorizedHandler`；
   - `frontend/src/utils/upload.ts`：同源 `/api/v1/files/*/content` 上传改用 `credentials: "include"` 并附带 `X-CSRF-Token`（不再注入 Bearer 头）；第三方 S3 预签名 URL 显式设置 `credentials: "omit"` 防止泄露会话或 CSRF Cookie；
   - `frontend/src/stores/auth.ts`、`frontend/src/router/index.ts`、`AppLayout.vue`、`ForbiddenPage.vue`、`PdfUploadPanel.vue`、`TemplateDetailPage.vue`：
     - `isAuthenticated` 改由 `Boolean(user.value)` 驱动；
     - `router.beforeEach` 在 `!auth.bootstrapped` 时通过 `auth.loadCurrentUser()`（`GET /api/v1/auth/me`）恢复 Cookie 会话（401 时经单飞刷新尝试恢复，仍失败则进入登录页）；
     - 用户主动退出（`AppLayout.vue` / `ForbiddenPage.vue`）调用 `await auth.logout()` 触发 `POST /api/v1/auth/logout` 清理后端 Cookie 并重置本地状态；被动 401 失效调用 `auth.clearSession()`（仅清本地状态，避免 401 递归触发 `/logout`）。
2. **前端测试与构建对齐**：
   - 更新 `frontend/src/stores/auth.test.ts`、`frontend/src/router/index.test.ts`，新增 `frontend/src/api/client.test.ts` 与 `frontend/src/utils/upload.test.ts`；
   - 评估并同步 `frontend/tests/smoke/user-auth.spec.ts` 及 `core-flow.spec.ts` 中对 `localStorage` 令牌的强耦合断言，保证 `npm --prefix frontend run test:unit` 与 `npm --prefix frontend run build` 全绿。

## 可观察验收标准

- **AC1 → R1（令牌隔离与零 DDL）**：Access Cookie 与 Refresh Cookie 分别携带 `typ="access"`/`typ="refresh"`，Refresh Token 不可访问业务接口，Access Token 不可调用 `/auth/refresh`；改密/管理员重置密码/禁用账号后 `token_version` 变更使既有 Access 与 Refresh Cookie 立即失效；零数据库表/列变更。
- **AC2 → R2（双模鉴权、CSRF 与会话端点）**：
  - 浏览器经 `POST /auth/login` 收到 3 个属性合规 Cookie（`HttpOnly`/`Path`/`SameSite`/`Secure`），仅凭 Cookie 即可完成 `GET /auth/me`、读接口与携带 `X-CSRF-Token` 的写接口；
  - Cookie 态写请求缺失或伪造 `X-CSRF-Token`、或携带非允许跨站 `Origin` 均稳定返回 `403 csrf_failed`（含非 ASCII/孤立代理 `X-CSRF-Token` 不抛 500）；
  - `POST /auth/refresh` 在 Refresh Cookie + CSRF 有效时轮换新 Cookie 且响应体不含明文 Token；`POST /auth/logout` 与 `POST /auth/change-password` 均清理全部 3 个 Cookie；
  - 纯 `Authorization: Bearer` 请求无需 Cookie 与 CSRF，既有后端认证与接口测试零回归；`AUTH_COOKIE_ENABLED=false` 时不下发不读取 Cookie。
- **AC3 → R3（前端零 `localStorage` 令牌与无感刷新）**：
  - 登录后 `window.localStorage` 中不存在 `md2word.frontend.access_token`，升级前残留键被主动清除；
  - `client.ts` 发送 `withCredentials: true` + `X-CSRF-Token`，并发 401 仅触发单次 `/auth/refresh` 并重放原请求；`upload.ts` 同源上传带 Cookie+CSRF、S3 外站直传显式 `credentials: "omit"`；
  - `npm --prefix frontend run test:unit` 与 `npm --prefix frontend run build` 通过。
- **AC4 → 边界守恒**：零新增 Python/Node 第三方依赖；`tests/test_openapi_export.py`、`tests/test_runtime_dependency_declarations.py` 与 `check_repository_hygiene.py` 全部通过；不新增 `.github/workflows`。

## 不在范围内

- 不新增 `refresh_sessions` 数据库表或单设备撤销管理页（已确认采用方案 A：无状态 `token_version` 绑定）；
- 不实施 Batch 3B（独立 `pdf-sandbox` 容器）或 Batch 3C（剩余 2 处大文件读盘流式化与历史任务归档）；
- 不修改运维脚本（`run_golden_sample_regression.py`、`run_p2_online_gate.py`）的 Bearer 登录方式；
- 不操作生产环境，不自动提交、推送或归档。

## 关键默认值与确认项（随本规划一并评审）

1. **浏览器 Access Cookie 与 JSON `access_token` 有效期分离**：浏览器 `HttpOnly` Access Cookie 默认使用 `AUTH_COOKIE_ACCESS_TOKEN_EXPIRE_MINUTES=30`（30 分钟短期有效 + 自动无感刷新），JSON 响应体中的 `access_token` 继续沿用 `AUTH_ACCESS_TOKEN_EXPIRE_MINUTES`（保持长耗时 CLI/回归脚本零中断）。
2. **Cookie `Secure` 与 `SameSite` 默认策略**：`AUTH_COOKIE_SECURE` 默认 `None`（自动按 `production_like` 在生产强制 `True`、本地 HTTP 开发/测试自动 `False`），`AUTH_COOKIE_SAMESITE` 默认 `"lax"`，`AUTH_COOKIE_DOMAIN` 默认空串（host-only），`AUTH_COOKIE_ENABLED` 默认 `true`（可一键置 `false` 回退）。
3. **改密后强制清 Cookie 重新登录**：`POST /api/v1/auth/change-password` 沿用现有前端提示“密码已修改，请重新登录”的契约，改密成功后同时递增 `token_version` 并清除全部 3 个认证 Cookie。
4. **Playwright Smoke 测试处理边界**：本批将同步更新与 `localStorage` 令牌强耦合的前端单元测试及 `user-auth.spec.ts`/`core-flow.spec.ts` 相关清理行，其余仅通过 `addInitScript` 预置旧 key 但完全由 `page.route("**/api/v1/auth/me")` 驱动的 Smoke 用例因新路由守卫直接调 `/auth/me` 仍天然兼容，仅在必要时同步去除冗余 `localStorage` 写入。
