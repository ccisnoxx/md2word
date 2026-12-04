# 第一批安全与稳定性加固（实施与最小验证计划）

## 当前阶段与实施门禁

- [x] 完成 `f58c3b06` 源码交叉核验与既有 Spec/测试合同对齐。
- [x] 创建 Trellis 任务 `12-04-security-stability-hardening-batch1` 并配置 `implement.jsonl` / `check.jsonl`。
- [x] 完成 `prd.md`、`design.md` 与本实施计划。
- [x] **等待用户审核批准本规划总结与关键默认决策**（2026-12-04 用户已确认规划与 4 项默认决策）。
- [x] 获得批准后执行 `python3 ./.trellis/scripts/task.py start 12-04-security-stability-hardening-batch1`，按 Step 1 → Step 5 完成实施与定向验证，未提交或推送。

---

## 有序实施清单

### Step 1：MinerU 出站安全与 POST 重试收口（R1）

1. **`app/core/config.py`**：新增 `mineru_upload_host_allowlist`、`allowed_mineru_upload_hosts` 与 `mineru_upload_trust_env`（默认 `False`）。
2. **`app/clients/mineru_result_url.py`**：
   - 抽取共用 HTTPS/userinfo/host/IP 字面量/可选端口/可选 DNS 解析 IP 校验逻辑；
   - 新增 `validate_mineru_upload_url()`（默认仅允许 443 端口）；
   - 扩展 `validate_mineru_result_url()` 补充 IP 字面量拒绝与可选 `resolve_host_ips` 校验（保持旧 2 参调用与 `8443` 端口兼容）。
3. **`app/clients/mineru_client.py`**：
   - 将 `Retry.allowed_methods` 收敛为 `frozenset({"GET"})`；
   - 新增 `_MinerUUploadSession`（独立干净 Session，默认 `trust_env=False`，发送前调用 `validate_mineru_upload_url`）；
   - 更新 `_MinerUResultSession`（保持 `trust_env=True` 合同，直连时执行解析 IP 校验）；
   - `upload_files_batch()` 改用 `_MinerUUploadSession` + `allow_redirects=False`，确保响应/Session 关闭与异常/日志脱敏。
4. **`app/domains/document_jobs/mineru_execution.py`**：`build_mineru_client()` 注入 `upload_host_allowlist` 与 `upload_trust_env`。
5. **测试**：
   - 同步适配 `tests/test_mineru_download_boundary.py`（为假域名 transport 夹具注入公网测试 IP resolver，并新增下载侧 IP 字面量、私网/回环/云元数据解析拒绝用例）与 `tests/test_document_job_modes.py`（对齐 `upload_host_allowlist`）；
   - 新增专用测试模块 `tests/test_mineru_upload_boundary.py`，覆盖上传 URL 拒绝矩阵、3xx 禁跳转、干净请求头、`trust_env` 开关、脱敏以及 `POST /file-urls/batch` 5xx 零自动重试。

### Step 2：Poppler 最小环境与资源上限统一接入（R2）

1. **新增 `app/infrastructure/poppler_runner.py`**：实现 `build_poppler_env()`、POSIX 安全 `rlimit` 钩子、进程组隔离与 `terminate_process_group()`，以及供 3 处复用的 `run_poppler_capture()` / `run_poppler_to_file()`。
2. **接入全部 3 处 Poppler 入口**：
   - `app/domains/files/validation.py`（`read_pdf_page_count_from_path` / `read_pdf_page_count`）；
   - `app/infrastructure/pdf_crop.py`（`_run_poppler`）；
   - `app/services/document_ir/pdf_value_column_observer.py`（`_read_poppler`，同步覆盖 `pdf_value_source_equivalence.py`）。
3. **测试**：新增 `tests/test_poppler_isolation.py`，验证 3 处入口均不透传敏感环境变量、超时/超限能终止派生进程组、且真实样本 PDF 页数/裁图/取证回归通过。

### Step 3：共享 Token、审计主体降级与登录防护（R3）

1. **`app/core/errors.py` & `app/api/errors.py`**：注册 `"rate_limited"`（HTTP 429），支持 `ApiError` 附加可选响应头（`Retry-After`）透传。
2. **`app/domains/audit/models.py` & `app/domains/audit/service.py`**：`ActorContext` 增加 `claimed_actor_id: str | None = None`；`build_event()` 在存在时写入 `details["claimed_actor_id"]`。
3. **`app/api/dependencies.py`**：`X-Jobs-Token` / `X-Admin-Token` 改用 `secrets.compare_digest`；固定权威 `actor_id` 与合成用户身份；清洗并透传 `X-Actor-Id` 至 `claimed_actor_id`。
4. **`app/services/auth/service.py`**：引入预计算 260,000 次迭代 dummy PBKDF2-SHA256 哈希，确保不存在/禁用账号等成本验证。
5. **新增 `app/services/auth/rate_limit.py`**：实现线程安全、有界容量、可注入时钟的 `LoginRateLimiter`；在 `app/core/config.py`、`app/core/runtime.py`、`app/composition/platform.py` 与 `app/api/v1/routers/auth.py` 接入。
6. **测试**：新增 `tests/test_auth_and_token_hardening.py`，覆盖常量时间比对、`X-Actor-Id` 降级、dummy hash 调用、IP/账号双维度登录限流 `429 + Retry-After` 及成功清零与 `AppRuntime` 隔离。

### Step 4：PDF 上传流式临时文件 spool（R5）

1. **`app/domains/files/validation.py`**：新增 `read_pdf_page_count_from_path()` 与 `validate_pdf_upload_path()`，旧 `bytes` 入口委托复用。
2. **`app/domains/files/service.py`**：扩展 `upload_authorized_content()` 支持 `source_path` 与预计算 size/sha256，复用 `_write_object_from_path()`；保留 `content: bytes` 兼容分支。
3. **`app/domains/files/router.py`**：将 `upload_file_content()` 改为 `_spool_body_to_temp_file()` 流式落盘，移除 `b"".join(chunks)`，保证任何分支均清理临时文件。
4. **测试**：新增/补充 `tests/test_file_upload_spool.py`（并回归 `tests/test_input_resource_boundaries.py`），覆盖流式写入、超限即时 413 且无残留临时文件、checksum/大小/页数校验、异常清理及 `content` 兼容路径。

### Step 5：Celery 配置收敛、生产 Compose 加固与文档同步（R4）

1. **`app/core/config.py` & `app/workers/celery_app.py`**：新增 4 项 Celery 强校验配置并写入 `celery_app.conf` 与 `broker_transport_options["visibility_timeout"]`。
2. **`docker/prod/docker-compose.yml` & `.env.example`**：为 `api` 和 `worker` 增加 `read_only`、`cap_drop: ALL`、`no-new-privileges`、`tmpfs`、`pids_limit`、`mem_limit`、`cpus` 及对应样例说明。
3. **测试与文档同步**：
   - 在 `tests/test_document_worker_entrypoint.py` 增补 `create_celery_app` conf 断言与 `docker/prod/docker-compose.yml` 静态安全配置断言；
   - 更新 `.trellis/spec/backend/error-handling.md`（补充上传边界合同与 `rate_limited` 错误码）与 `.trellis/spec/backend/runtime-configuration.md`（补充新增 MinerU/Auth/Celery 配置项合同）；
   - 如 OpenAPI 存在差异，核对 `tests/test_openapi_export.py` 并同步 `docs/api/openapi.json`。

---

## 最小有效验证矩阵

遵循 `AGENTS.md` Validation 规则，只执行直接验证本批改动与受影响合同的最小定向测试，不盲目运行全仓回归或线上部署流程：

| 编号 | 覆盖范围 | 定向验证命令 |
|---|---|---|
| V1 | R1 MinerU 上传/下载边界与模式集成 | `.venv/bin/python -m unittest tests.test_mineru_upload_boundary tests.test_mineru_download_boundary tests.test_document_job_modes` |
| V2 | R2 Poppler 三入口隔离与真实 PDF 样本 | `.venv/bin/python -m unittest tests.test_poppler_isolation tests.test_input_resource_boundaries` |
| V3 | R3 Token 比较、`X-Actor-Id` 降级、dummy hash、登录限流与用户管理回归 | `.venv/bin/python -m unittest tests.test_auth_and_token_hardening tests.test_internal_user_management tests.test_acceptance_center_api` |
| V4 | R5 上传 spool、对象 create-only 与临时文件清理 | `.venv/bin/python -m unittest tests.test_file_upload_spool tests.test_input_resource_boundaries` |
| V5 | R4 Celery 配置、Worker 入口与 Compose 静态约束 | `.venv/bin/python -m unittest tests.test_document_worker_entrypoint tests.test_worker_template_bootstrap` |
| V6 | OpenAPI 导出与错误码一致性 | `.venv/bin/python -m unittest tests.test_openapi_export` |

> **未在本地覆盖的范围（需在结果中如实记录）**：真实 MinerU 在线上传/回调端到端链路、生产宿主机 Docker Compose 实容器启动与内存压测（不在本地启动 MySQL/Redis/生产容器）。

---

## 风险文件与回退点

- **高敏感文件**：
  - `app/clients/mineru_client.py`、`app/clients/mineru_result_url.py`（影响全部在线 PDF 解析上传与结果下载）；
  - `app/api/dependencies.py`、`app/services/auth/service.py`、`app/api/v1/routers/auth.py`（影响全站鉴权与登录入口）；
  - `app/domains/files/router.py`、`app/domains/files/service.py`（影响所有源文件上传入口）；
  - `docker/prod/docker-compose.yml`（影响生产容器启动与文件系统写权限）。
- **回退策略**：
  - 全部 5 个 Step 边界正交，可按 Step 粒度独立回退；
  - 线上运行时层面：`MINERU_UPLOAD_HOST_ALLOWLIST`、`MINERU_UPLOAD_TRUST_ENV`、`AUTH_LOGIN_RATE_LIMIT_ENABLED`、Celery 并发/回收阈值及 Compose 资源上限均可通过 `.env` 环境变量零代码应急调整。

---

## 实施纪律与实际验收结果（2026-12-04）

- [x] Step 1–Step 5 全部按规划落地，并完成两轮独立只读代码审查与缺陷闭环：
  - **首轮独立审查（11 项问题：C1、H1–H4、M1–M5、L1）**：已全部修复并补齐回归测试；
  - **第二轮独立复审**：确认无新增 Critical/High 缺陷、首轮 9 项已完全闭合；对复审指出的 3 处收尾项（多条 `X-Forwarded-For` 头拼接 `getlist`、`Settings.poppler_linux_max_memory_bytes` 接线与 `<64 MiB` 校验、`pdf_value_column_observer._read_poppler` 每调用独立临时目录）已当场闭合；
  - 同步更新 `docs/api/openapi.json`、`.trellis/spec/backend/error-handling.md` 与 `.trellis/spec/backend/runtime-configuration.md`。
- [x] 最终合并定向测试（14 个模块，114 项测试）全部通过：
  ```bash
  .venv/bin/python -m unittest \
    tests.test_mineru_upload_boundary tests.test_mineru_download_boundary tests.test_document_job_modes \
    tests.test_poppler_isolation tests.test_input_resource_boundaries \
    tests.test_auth_and_token_hardening tests.test_internal_user_management tests.test_acceptance_center_api \
    tests.test_file_upload_async tests.test_file_upload_spool \
    tests.test_document_worker_entrypoint tests.test_worker_template_bootstrap \
    tests.test_openapi_export tests.test_runtime_dependency_declarations
  ```
  结果：`Ran 114 tests in 24.220s — OK`。
- [x] 仓库卫生检查（44 个新增/改动文件）：`python3 scripts/ops/check_repository_hygiene.py --files ...` → `文件 44，内容跳过 0，未发现规则命中`。
- **未本地验证范围与上线前必做配置**：
  - 未本地运行真实 MinerU 在线预签名上传/回调链路、生产宿主机 Docker Compose 实容器（含 Linux `prlimit` 与 `read_only` + `/tmp` `tmpfs` + `/app/var/tmp`）以及并发大文件内存压测；
  - **上线前必做（C1 运维门槛）**：因生产运行于 Docker bridge + 冻结基础 Compose，上线前须在生产 `.env` 中填入宿主机实际 Docker 网桥网关 IP/CIDR 至 `AUTH_LOGIN_TRUSTED_PROXIES`（及后续 Compose 同步 `MD2WORD_FORWARDED_ALLOW_IPS`，严禁 `*`），避免所有用户共享同一网关 IP 桶触发登录限流；上线后按实测上传桶域名进一步收紧 `MINERU_UPLOAD_HOST_ALLOWLIST`。
  - 未执行 `git commit`、`git push` 或生产操作。
