# 第三批 A：前端 HttpOnly Cookie 会话改造、刷新登出与 CSRF 防护（实施与最小验证计划）

## 当前阶段与实施门禁

- [x] 完成基线 `1e850360` 前后端鉴权链路、路由守卫、上传路径、既有单测与 Smoke 用例摸底。
- [x] 创建 Trellis 任务 `12-04-http-only-cookie-auth-batch3a` 并配置 `implement.jsonl` / `check.jsonl`。
- [x] 完成 `prd.md`、`design.md` 与本实施计划。
- [ ] **等待用户审核批准本规划总结与 4 项默认决策**。
- [ ] 获批后执行 `python3 ./.trellis/scripts/task.py start 12-04-http-only-cookie-auth-batch3a`，按 Step 1 → Step 4 实施并完成定向验证。

---

## 有序实施清单

### Step 1：配置、错误码与 Refresh JWT 隔离（R1）

1. **`app/core/errors.py`**：新增 `"csrf_failed"` 错误码并映射到 HTTP `403`。
2. **`app/core/config.py` & `app/core/startup_guard.py` & `.env.example`**：
   - 新增并强校验 `auth_cookie_enabled`、`auth_access_cookie_name`、`auth_refresh_cookie_name`、`auth_csrf_cookie_name`、`auth_cookie_access_token_expire_minutes`、`auth_refresh_token_expire_minutes`、`auth_cookie_secure`、`auth_cookie_samesite`、`auth_cookie_domain` 及 `effective_auth_cookie_secure` 属性；
   - `startup_guard.py` 将 Cookie 开关与参数纳入脱敏启动摘要，严格模式拦截生产显式 `AUTH_COOKIE_SECURE=false`；同步 `.env.example`。
3. **`app/services/auth/service.py`**：
   - `issue_access_token()` 新增 `"typ": "access"` 与可选 `expire_minutes` 参数；
   - `authenticate_bearer_token()` 拒绝 `typ != "access"`（兼容缺 `typ` 旧令牌）；
   - 新增 `issue_refresh_token()` 与 `authenticate_refresh_token()`（强制 `typ == "refresh"`、双密钥验签与 `token_version` 核对）。

### Step 2：Cookie/CSRF 守卫、双模鉴权依赖与 Auth 路由（R2）

1. **新增 `app/api/cookie_auth.py`**：实现 `set_auth_cookies()`、`clear_auth_cookies()`、`build_clear_auth_cookie_headers()` 与 `verify_cookie_csrf()`（Double-Submit 常量时间 ASCII 校验 + `Origin`/`Referer` 同源与 `cors_origins` 白名单校验）。
2. **`app/api/dependencies.py`**：通过 `_get_request` 子依赖安全注入 `Request`（保持直接调用签名兼容），在 `_optional_jwt_user` / `_required_jwt_user` 中实现“Bearer 优先（免 CSRF、不降级）→ Access Cookie（写请求强检 CSRF）”双模鉴权，并覆盖 `require_admin_user_or_token_actor`。
3. **`app/api/v1/routers/auth.py` & `auth_schemas.py`**：
   - `POST /api/v1/auth/login` 兼容返回 `AuthTokenResponse` 并下发 3 个安全 Cookie；
   - 新增 `POST /api/v1/auth/refresh`（CSRF + Refresh Cookie 轮换，返回 `CurrentUserResponse` 零明文令牌，401 响应带清 Cookie 头）；
   - 新增 `POST /api/v1/auth/logout`（Cookie 态校验 CSRF，清 3 个 Cookie，记录 `auth.logout` 审计，返回 `AuthLogoutResponse`）；
   - `POST /api/v1/auth/change-password` 改密后清理 3 个认证 Cookie。
4. **导出 OpenAPI 快照与后端测试**：
   - 运行 `.venv/bin/python scripts/ops/export_openapi.py` 更新 `docs/api/openapi.json`；
   - 新增 `tests/test_cookie_auth_and_csrf.py`，覆盖登录种 Cookie、Access/Refresh `typ` 隔离、Cookie 读写与 CSRF 拦截（缺头/篡改/非 ASCII/跨站 Origin）、刷新轮换、改密与登出清 Cookie、`token_version` 吊销、双密钥轮换 Refresh、Bearer 免 CSRF 兼容及 `AUTH_COOKIE_ENABLED=false` 回退。

### Step 3：前端零 `localStorage` 迁移、CSRF 注入与单飞静默刷新（R3）

1. **`frontend/src/utils/authStorage.ts`**：停止写 `localStorage`，提供 `purgeLegacyStoredToken()` 与 `getCsrfTokenFromCookie()`。
2. **`frontend/src/api/auth.ts` & `frontend/src/api/types.ts`**：新增 `authApi.refresh()` 与 `authApi.logout()`。
3. **`frontend/src/api/client.ts`**：开启 `withCredentials: true`，写请求自动附加 `X-CSRF-Token`，实现 401 单飞并合 `/api/v1/auth/refresh` 与单次重放。
4. **`frontend/src/utils/upload.ts` & `PdfUploadPanel.vue` & `TemplateDetailPage.vue`**：同源上传改用 `credentials: "include"` + `X-CSRF-Token`，S3 预签名直传显式 `credentials: "omit"`。
5. **`frontend/src/stores/auth.ts` & `frontend/src/router/index.ts` & `AppLayout.vue` & `ForbiddenPage.vue`**：切换为 Cookie 会话驱动（`isAuthenticated` 基于 `user`）、路由首次加载经 `loadCurrentUser()` 恢复会话、主动登出调用后端 `/auth/logout`、被动 401 仅执行 `clearSession()`。

### Step 4：前端单测、构建、Smoke 兼容检查与 Spec 同步

1. 更新 `frontend/src/stores/auth.test.ts`、`frontend/src/router/index.test.ts`，新增 `frontend/src/api/client.test.ts` 与 `frontend/src/utils/upload.test.ts`；
2. 同步 `frontend/tests/smoke/user-auth.spec.ts` 与 `frontend/tests/smoke/core-flow.spec.ts` 中对旧 `localStorage` 键的直接断言；
3. 更新 `.trellis/spec/backend/runtime-configuration.md` 与 `.trellis/spec/backend/error-handling.md`；
4. 运行后端 V1–V3 与前端单测 + `npm --prefix frontend run build` + `check_repository_hygiene.py`。

---

## 最小有效验证矩阵

| 编号 | 覆盖范围 | 定向验证命令 |
|---|---|---|
| V1 | 后端 Cookie/Refresh/Logout/CSRF 与既有认证回归 | `.venv/bin/python -m unittest tests.test_cookie_auth_and_csrf tests.test_jwt_and_callback_hardening tests.test_auth_and_token_hardening tests.test_internal_user_management tests.test_startup_config_guard` |
| V2 | OpenAPI 快照一致、零新增依赖与卫生检查 | `.venv/bin/python -m unittest tests.test_openapi_export tests.test_runtime_dependency_declarations` + `python3 scripts/ops/check_repository_hygiene.py --files <changed>` |
| V3 | 前端单元测试与 TypeScript/Vite 构建 | `npm --prefix frontend run test:unit` + `npm --prefix frontend run build` |

> **未本地覆盖范围（实测记录中如实注明）**：真实浏览器跨页面 HTTPS `Secure` Cookie 实测（Playwright 端到端需另行按需运行）及生产 Nginx 反代实测验收。

---

## 风险文件与回退点

- **高敏感文件**：`app/api/dependencies.py`、`app/api/cookie_auth.py`、`app/api/v1/routers/auth.py`、`app/services/auth/service.py`、`frontend/src/api/client.ts`、`frontend/src/router/index.ts`、`frontend/src/utils/upload.ts`。
- **应急回退**：后端通过 `AUTH_COOKIE_ENABLED=false` 一键关闭 Cookie 下发与校验；前端可按独立逻辑提交安全回滚。
