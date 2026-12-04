# 第一批安全与稳定性加固（PRD）

## 目标与业务价值

基于仓库 `main` 分支提交 `f58c3b06` 的静态源码审查与交叉复核，在不改变“模块化单体 + 异步 Worker”架构、不引入过度基础设施的前提下，优先落地 5 项低改造、高收益的安全与运行稳定性加固：

1. 封堵 MinerU 上传出站通道的未校验风险并消除 `POST /file-urls/batch` 无幂等键自动重试隐患；
2. 收紧全部 Poppler 原生 PDF 子进程的环境变量与资源上限，缩小解析漏洞时的凭据暴露面；
3. 补齐共享 Token 常量时间比较、审计主体不可伪造、防用户名枚举时序平衡及登录防爆破限流；
4. 显式收敛 Celery Worker 预取/并发/子进程内存回收，并为生产 Compose 容器补齐最小权限与资源上限；
5. 将 PDF 上传代理链路改为流式临时文件 spool，消除整包 `bytes` 拼接带来的双倍内存峰值与二次落盘。

## 已证实基线事实（源码锚点：`f58c3b06`）

- **MinerU 出站与重试**：
  - `app/clients/mineru_client.py:139-143` 对 MinerU 返回的 `file_urls` 直接执行裸 `requests.put(upload_url, data=handle, timeout=300)`，无协议/域名/端口/IP 校验、默认跟踪重定向、继承环境代理；
  - `app/clients/mineru_client.py:82-87` 将 `POST` 列入 `Retry.allowed_methods`，而 `/file-urls/batch` 未提供幂等键，5xx 自动重试可能产生重复批次；
  - `app/clients/mineru_result_url.py:9-28` 与 `_MinerUResultSession`（`app/clients/mineru_client.py:38-47`）已对结果下载执行 HTTPS、host 后缀白名单、无 userinfo 与逐跳校验；既有 Spec（`.trellis/spec/backend/error-handling.md:97`）与测试（`tests/test_mineru_download_boundary.py:244-265`）明确规定**下载 Session 必须保留标准 `trust_env=True`（支持代理与 `REQUESTS_CA_BUNDLE`）及合法端口（如 `8443`）**；但下载校验器当前未显式拒绝 IP 字面量与解析到私网/回环地址；
  - MinerU 官方 `/api/v4/file-urls/batch` 线上返回阿里云 OSS 预签名上传 URL（域名与结果下载 CDN 不同），且 OSS 预签名 PUT 要求请求头干净（不得附加 API `Authorization`/`token` 或人为强加 `Content-Type`，否则触发 `403 SignatureDoesNotMatch`）。
- **Poppler 子进程执行边界**：
  - 全仓共 3 处 Poppler 子进程入口：`app/domains/files/validation.py:100-107`（上传页数 `pdfinfo`）、`app/infrastructure/pdf_crop.py:30-31`（裁图/整页栅格 `pdfinfo`/`pdftoppm`）、`app/services/document_ir/pdf_value_column_observer.py:90-95`（值列取证与 `pdf_value_source_equivalence.py` 共用的 `pdfinfo`/`pdftotext`/`pdftocairo`/`pdftohtml`/`pdftoppm`）；
  - 三处均使用 `env={**os.environ, "LC_ALL": "C"}`，将数据库密码、JWT Secret、MinerU/LLM 密钥、S3 凭据完整暴露给原生解析子进程，且未设进程组清理与 POSIX `rlimit`。
- **认证、共享 Token 与登录防护**：
  - `app/api/dependencies.py:52,129` 使用 `!=` 比较 `X-Jobs-Token`/`X-Admin-Token`；
  - `app/api/dependencies.py:58-61,135-138,178-187` 直接采信请求头 `X-Actor-Id` 作为权威 `ActorContext.actor_id` 及合成用户 `id`/`username`；全仓现有 `tests/` 中无任何测试依赖 `X-Actor-Id` 覆盖权威主体；
  - `app/services/auth/service.py:87-95` 在用户不存在或非活跃时直接跳过 PBKDF2-SHA256 验证；
  - `app/api/v1/routers/auth.py:33-65` 无登录限流；`deploy/nginx/md2word-api.962850.xyz.conf:39-48` 亦未配置登录限流，且应用已通过公网域名提供 HTTPS 服务。
- **Celery 与生产容器资源控制**：
  - `app/workers/celery_app.py:24-42` 与 `scripts/dev/run_document_worker.py:34-53` 未显式设置 `worker_prefetch_multiplier`、并发数、`worker_max_tasks_per_child`、`worker_max_memory_per_child` 及 broker `visibility_timeout`；
  - `docker/prod/docker-compose.yml:5-66` 中 `api` 与 `worker` 未配置 `cap_drop`、`no-new-privileges`、`read_only`、`tmpfs` 及内存/CPU/PID 上限。
- **PDF 上传内存峰值**：
  - `app/domains/files/router.py:776-790` 以 `chunks.append(chunk)` + `b"".join(chunks)` 将完整上传体驻留内存，随后 `app/domains/files/validation.py:98` 又把整份 `bytes` 写到临时文件给 `pdfinfo`，`app/domains/files/service.py:281` 再走 `_write_object(record, content)`；
  - `app/domains/files/service.py:472-535,1382-1434` 已经具备成熟的 `_hash_and_size_file()` 与 `_write_object_from_path()`（支持本地 create-only 硬链接与 S3 `IfNoneMatch="*"` 流式上传），可直接复用。

## 需求清单

### R1：MinerU 上传与下载出站安全及 POST 重试收口

1. **独立上传 URL 策略与专用上传 Session**：
   - 新增独立配置 `MINERU_UPLOAD_HOST_ALLOWLIST`（`Settings.mineru_upload_host_allowlist`，默认 `mineru.net,cdn-mineru.openxlab.org.cn,aliyuncs.com`，上线后按实测上传桶域名进一步收紧至具体子域）；
   - 上传 URL 发送前必须强制校验：仅允许 `https`、无 userinfo、受控合法端口（默认 443 或显式允许端口）、非 IP 字面量、host 精确或点分隔后缀命中非空上传白名单；未通过代理直连时还须校验解析目标 IP 不得落入回环、RFC1918 私网、链路本地（含云元数据 `169.254.0.0/16`）、多播或未指定/保留地址；
   - 使用独立 `_MinerUUploadSession` 执行 PUT：默认 `allow_redirects=False`（任何 3xx 一律失败关闭，不跟随重定向发送 PDF 内容）、默认 `trust_env=False`（提供配置开关 `MINERU_UPLOAD_TRUST_ENV`，默认 `false`，供确有正向代理的部署显式开启）、不携带 API Session 的 `Authorization`/`token`/自定义 `Content-Type`/Cookie；
   - 失败时释放连接与响应资源，抛出脱敏 `MinerUError`，异常文本、异常链与日志严禁泄露原始预签名 URL、query 参数或凭据。
2. **下载 URL 边界同步增强（保持既有合同不破坏）**：
   - 在 `validate_mineru_result_url` 补充拒绝 IP 字面量，并对非代理直连路径补充可注入的私网/回环/链路本地 IP 校验；
   - 严格保留既有下载合同（`.trellis/spec/backend/error-handling.md:95-99`）：保持下载 Session `trust_env=True`、保持名单内跳转与合法端口（含 `8443`）兼容、保持 `tests/test_mineru_download_boundary.py` 全量通过。
3. **移除 `POST` 自动重试**：
   - 将 `MinerUClient` 中 `Retry.allowed_methods` 收敛为 `frozenset({"GET"})`，使 `/file-urls/batch` 5xx 失败立即上抛由任务层可控重试，避免同一调用内静默重复创建 MinerU 批次；同时在失败日志中保留可安全排查的 `trace_id`/`status_code`（不含敏感字段）。

### R2：Poppler 子进程全覆盖最小环境变量与资源上限

1. 统一收口仓库全部 3 处 Poppler 调用入口（`validation.py`、`pdf_crop.py`、`pdf_value_column_observer.py`）的进程执行边界：
   - 仅构造最小白名单环境变量：`PATH`（保留必要可执行路径以兼容 Linux `/usr/bin` 与 macOS Homebrew 及测试 patch）、`LC_ALL=C`、`LANG=C`、`HOME` 与 `TMPDIR`（指向当前受控临时目录）；彻底移除 `os.environ` 全量继承；
   - 启用独立进程会话（`start_new_session=True`），在超时、输出超限或异常退出时终止整个进程组（`SIGTERM` → 有界等待 → `SIGKILL`），防止孤儿进程驻留；
   - 在 POSIX 平台施加子进程 `rlimit` 硬上限：CPU 时间（略高于壁钟超时）、单文件输出字节上限、打开文件描述符上限，并在 Linux 下施加有界虚拟地址空间上限（可配置，默认兼顾 Poppler 正常栅格化需求且不在 macOS 破坏 `dyld`）。
2. 保持三处入口的既有对外异常类型、错误码和返回值合同不变。

### R3：共享 Token 安全比较、`X-Actor-Id` 降级与登录基础防护

1. **常量时间 Token 比较**：`app/api/dependencies.py` 对 `X-Jobs-Token` 和 `X-Admin-Token` 的比对统一改用 `secrets.compare_digest`。
2. **`X-Actor-Id` 降级为非权威标签**：
   - 共享 Token 认证通过后，权威 `ActorContext.actor_id` 固定由已验证凭据确定（`jobs_token` → `"jobs-client"`，`admin_token` → `"admin"`）；`require_current_user_or_admin_token_user` 构造的合成用户 `id`/`username` 固定为 `"admin"`，不再采信 `X-Actor-Id`；
   - 若请求携带 `X-Actor-Id`，经长度截断（≤ 64 字符）与控制字符清理后保存在 `ActorContext.claimed_actor_id`，并由 `AuditService.build_event()` 自动合并写入 `AuditEvent.details["claimed_actor_id"]`（不覆盖调用方既有 details 字段；未提供该头时不新增此键，不影响 JWT 请求的既有审计结构）。
3. **防用户名枚举等成本哈希**：`AuthService.authenticate()` 在账号不存在或非 `active` 状态时，仍对固定合法 PBKDF2-SHA256 虚拟哈希（260,000 次迭代）执行一次 `verify_password()` 后再抛 `InvalidCredentialsError`。
4. **登录应用层最小限流**：
   - `POST /api/v1/auth/login` 接入按 `AppRuntime` 实例隔离的线程安全进程内滑动窗口限流器，按客户端 IP 与 `(client_ip, normalized_username)` 双维度统计**失败登录次数**；
   - 配置项由 `Settings` 托管并强校验：`AUTH_LOGIN_RATE_LIMIT_ENABLED`（默认 `true`）、`AUTH_LOGIN_RATE_LIMIT_WINDOW_SECONDS`（默认 `300`）、`AUTH_LOGIN_RATE_LIMIT_MAX_ATTEMPTS_PER_IP`（默认 `30`）、`AUTH_LOGIN_RATE_LIMIT_MAX_ATTEMPTS_PER_ACCOUNT`（默认 `10`）；
   - 登录成功时清除对应 `(client_ip, normalized_username)` 的失败计数；超过任一阈值时在执行密码校验前即拒绝并返回 HTTP `429`、统一错误码 `rate_limited`（在 `app/core/errors.py` 中正式注册）及 `Retry-After` 响应头，同时记录脱敏 `business` 告警日志（严禁记录密码原文）。

### R4：Celery 并发/预取/内存回收收敛与生产 Compose 容器加固

1. **Celery 运行参数显式受控**：
   - `Settings` 新增并强校验：`DOCUMENT_JOBS_CELERY_WORKER_PREFETCH_MULTIPLIER`（默认 `1`）、`DOCUMENT_JOBS_CELERY_WORKER_CONCURRENCY`（默认 `2`）、`DOCUMENT_JOBS_CELERY_WORKER_MAX_TASKS_PER_CHILD`（默认 `50`，`0` 关闭）、`DOCUMENT_JOBS_CELERY_WORKER_MAX_MEMORY_PER_CHILD_KB`（默认 `1048576` 即 1 GiB，`0` 关闭）；
   - 通过 `create_celery_app()` 写入 `celery_app.conf`（同步显式设置 Redis `broker_transport_options["visibility_timeout"] = max(3600, p0_document_job_timeout_seconds * 2)`），不破坏 `build_worker_main_args()` 既有 CLI 参数列表和测试断言；
   - 不改变现有任务 ack/redelivery 语义，避免 OOM 触发无限重投风暴。
2. **生产 Compose 容器最小权限与资源上限**：
   - `docker/prod/docker-compose.yml` 的 `api` 与 `worker` 服务增加：`cap_drop: ["ALL"]`、`security_opt: ["no-new-privileges:true"]`、`read_only: true`、`tmpfs: ["/tmp:rw,noexec,nosuid,size=${MD2WORD_TMPFS_SIZE:-512m}"]`、`pids_limit`（默认 `256`）、`mem_limit`（默认 `api: 1g`、`worker: 3g`）、`cpus`（默认 `api: 2.0`、`worker: 2.0`），全部支持环境变量覆盖；
   - 同步更新 `.env.example` 说明新增配置项，确保与隔离 Compose 测试（`tests/integration/template_catalog_compose.py`）完全兼容。

### R5：PDF 上传代理链路流式临时文件 spool

1. `PUT /api/v1/files/{file_id}/content` 改用流式分块落盘到受控临时文件（`runtime.settings.tmp_dir`），边接收边累计字节数与计算 SHA-256，超 `jobs_upload_max_bytes` 立即中断返回 `413 file_too_large` 并删除临时文件，彻底消除 `b"".join(chunks)` 双倍内存峰值。
2. `app/domains/files/validation.py` 新增基于文件路径的 `validate_pdf_upload_path()` / `read_pdf_page_count_from_path()`，直接将 spool 临时文件传给 `pdfinfo`，消除二次写盘；保留既有 `validate_pdf_upload(content=...)` 与 `read_pdf_page_count(content=...)` 签名兼容。
3. `FileUploadService.upload_authorized_content()` 扩展支持 `source_path: Path | None = None`（与既有 `content: bytes | None = None` 互斥），走 `source_path` 时直接复用既有 `_write_object_from_path()`（保持本地硬链接 create-only 与 S3 `IfNoneMatch="*"` 幂等防覆盖语义）；路由层在 `finally` 中保证无论成功、失败或请求取消均删除临时文件。

## 可观察验收标准

- **AC1 → R1**：
  - `MinerUClient.upload_files_batch()` 拒绝 `http://`、非白名单域名、含 userinfo、非法端口、IP 字面量、解析到私网/回环/云元数据 IP 及 3xx 重定向响应，违规目标收到 0 次 HTTP PUT，抛出的 `MinerUError` 与日志不含签名 URL/query；
  - 合法上传 URL 正常发送干净 PUT 请求（无 API `Authorization`/`token`/强加 `Content-Type`），且默认 `trust_env=False`（显式开启 `MINERU_UPLOAD_TRUST_ENV=true` 时允许读取环境代理）；
  - `POST /file-urls/batch` 返回 500/502/503/504 时仅请求 1 次不自动重试；`GET /extract-results/batch/{batch_id}` 保持重试；
  - `tests/test_mineru_download_boundary.py` 全部既有断言（含下载 `trust_env=True`、合法端口 `8443` 与名单内跳转）继续通过，并新增下载侧 IP 字面量与私网解析拒绝验证。
- **AC2 → R2**：
  - 全部 3 处 Poppler 入口在测试注入敏感环境变量（如 `JOBS_MYSQL_PASSWORD`、`AUTH_JWT_SECRET_KEY`、`MINERU_API_TOKEN`、`OPENAI_API_KEY`）时，子进程实际观测到的环境变量中**均不包含**任何业务密钥，仅包含白名单键；
  - 子进程超时或输出超限时，其派生的后台孙进程也被进程组终止，不留孤儿进程；POSIX `rlimit` 生效且不破坏既有真实 PDF 样本页数校验、裁图与值列取证测试。
- **AC3 → R3**：
  - `X-Jobs-Token` / `X-Admin-Token` 使用常量时间比对，正确 Token 通过、错误 Token 拒绝 `403`；
  - 携带 `X-Admin-Token` + `X-Actor-Id: spoofed` 调用管理接口与用户摘要接口时，审计记录 `actor_id == "admin"`、合成用户 `id == username == "admin"`，`details["claimed_actor_id"] == "spoofed"`；不带该头时 `details` 无 `claimed_actor_id`；
  - `AuthService.authenticate()` 对不存在用户与禁用用户同样执行一次 PBKDF2-SHA256 哈希校验（可通过单测验证 `verify_password` 调用）；
  - 连续失败登录超过配置阈值后，后续请求在密码验证前即被拒绝，返回 HTTP `429`、`error_code == "rate_limited"` 及正整数 `Retry-After` 头；正常登录成功清零对应账号维度失败计数，不同 `AppRuntime` 实例互不干扰；`tests/test_openapi_export.py` 与文档保持一致。
- **AC4 → R4**：
  - `create_celery_app(settings)` 生成的 `celery_app.conf` 精确反映 `worker_prefetch_multiplier`、`worker_concurrency`、`worker_max_tasks_per_child`、`worker_max_memory_per_child` 与 `broker_transport_options["visibility_timeout"]`，非法配置在 `Settings` 构造时即报错；`tests/test_document_worker_entrypoint.py` 原有断言保持通过；
  - 解析 `docker/prod/docker-compose.yml` 可验证 `api` 和 `worker` 均包含 `cap_drop: ["ALL"]`、`no-new-privileges:true`、`read_only: true`、`tmpfs`、资源限制及环境变量默认值插值。
- **AC5 → R5**：
  - `PUT /api/v1/files/{file_id}/content` 不再调用整包 `b"".join(chunks)`，经 spool 临时文件完成校验、哈希与对象写入；超限上传在流式接收阶段即中止返回 `413 file_too_large` 且不残留临时文件；
  - 正常上传、内容大小/checksum 不一致、PDF 损坏/超页数、重复上传幂等/冲突、以及旧 `upload_authorized_content(content=...)` 调用方测试均全部通过，且结束后临时目录无泄漏文件。
- **AC6 → 范围与项目规范守恒**：
  - 无数据库 DDL/schema 迁移，无新增第三方依赖，无 `.github/workflows` 或任何 GitHub CI/门禁配置，无前端代码变更，不触碰生产环境或真实 `.env`。

## 不在范围内

- 不新增 `.github/workflows`、GitHub Actions、分支保护或自动合并门禁（严格遵守 `AGENTS.md`）；
- 不调整前端 Token 存储与登录会话协议（不引入 HttpOnly Cookie / Refresh Token 轮换，不改动默认 JWT 有效期 10080 分钟——生产环境已在部署配置中单独设为 120 分钟）；
- 不拆分独立 Converter Sandbox 容器，不引入 Vault/KMS/SBOM/容器签名；
- 不改造跨 Repository Unit of Work、Transactional Outbox、MySQL 连接池/Alembic、`AppRuntime`/`Settings` 嵌套重构或分布式 Leader Election；
- 不直接修改线上宿主机 Nginx、不执行生产部署、不自动 `git commit` 或 `git push`。

## 关键默认值与确认项（随本规划一并评审）

1. **MinerU 上传白名单默认值**：默认 `mineru.net,cdn-mineru.openxlab.org.cn,aliyuncs.com`（兼顾官方 OSS 预签名上传开箱可用与彻底阻断内网/云元数据/未知外站），同时在部署指引中标注上线后根据实际 MinerU 返回域名进一步收紧到具体 OSS 桶子域。
2. **上传/下载 `trust_env` 策略分层**：上传 Session 默认 `MINERU_UPLOAD_TRUST_ENV=false`（可配置开启）；下载 Session 严格维持现有 Spec 合同（`trust_env=True` 不变）。
3. **登录限流形态与默认阈值**：采用进程内、按 `AppRuntime` 隔离的滑动窗口限流（适配当前单机单 API 拓扑且不引入 Redis 强依赖），默认 300 秒窗口内单 IP 最多 30 次失败、单 IP+账号最多 10 次失败。
4. **Compose 资源默认上限**：`api` 默认 `1g` 内存 / `2.0` CPU / `256` PIDs；`worker` 默认 `3g` 内存 / `2.0` CPU / `256` PIDs；`/tmp` `tmpfs` 默认 `512m`（均可经环境变量覆盖）。
