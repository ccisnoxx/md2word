# 第一批安全与稳定性加固（技术设计）

## 1. 设计总览与模块边界

本批加固围绕现有模块化单体与 Celery Worker 架构做局部边界收口，不新增外部中间件或第三方依赖，不改动数据库表结构，全部 5 项设计互不耦合、可独立验证与回退：

| 模块 | 责任 Owner | 核心变更点 |
|---|---|---|
| M1 MinerU 出站边界 | `app/clients/mineru_result_url.py`、`app/clients/mineru_client.py`、`app/domains/document_jobs/mineru_execution.py`、`app/core/config.py` | 新增上传 URL 校验与 `_MinerUUploadSession`；下载 URL 补 IP/私网校验并守住 `trust_env=True` 合同；`Retry` 仅允许 `GET` |
| M2 Poppler 执行边界 | `app/infrastructure/poppler_runner.py`（新）、`validation.py`、`pdf_crop.py`、`pdf_value_column_observer.py` | 统一最小环境变量白名单、独立进程组清理与 POSIX `rlimit` |
| M3 Token 与登录防护 | `app/api/dependencies.py`、`app/domains/audit/`、`app/services/auth/`、`app/api/v1/routers/auth.py`、`app/core/errors.py` | `secrets.compare_digest`、`claimed_actor_id` 降级、dummy PBKDF2 哈希、进程内登录限流与 `429 rate_limited` |
| M4 Celery 与容器加固 | `app/core/config.py`、`app/workers/celery_app.py`、`docker/prod/docker-compose.yml`、`.env.example` | `celery_app.conf` 收敛预取/并发/子进程回收/visibility timeout；Compose 增非特权与资源上限 |
| M5 上传流式 spool | `app/domains/files/router.py`、`app/domains/files/validation.py`、`app/domains/files/service.py` | 异步流式落盘 + 边写边算大小与 SHA-256 + `pdfinfo` 直读临时文件 + 复用 `_write_object_from_path` |

---

## 2. M1：MinerU 上传与下载出站安全及 POST 重试收口

### 2.1 URL 策略与 DNS/IP 防护

复用并扩展 `app/clients/mineru_result_url.py`（保持模块路径不变，避免既有导入漂移）：

- 抽取私有共用校验函数 `_validate_mineru_https_url(raw_url: str, allowed_hosts: Sequence[str], *, label: str, allowed_ports: frozenset[int] | None = None, resolve_host_ips: Callable[[str, int], Sequence[str]] | None = None) -> tuple[str, int]`：
  1. 解析 `urlparse(raw_url)`，显式触发 `parsed.port` 校验语法合法性；
  2. 强制 `scheme == "https"`、非空 `host`、禁止 `username`/`password`（拒绝 userinfo）；
  3. 拒绝 IP 字面量（`ipaddress.ip_address(host)` 解析成功即拒绝，阻断 `127.0.0.1`、`169.254.169.254`、`[::1]` 等直接绕过或误配白名单）；
  4. 端口约束：若 `allowed_ports` 非空且显式端口不在允许集合内则拒绝（上传默认 `frozenset({443})`；下载默认 `None` 以兼容现有 `mineru.net:8443` 单测合同）；
  5. Host 精确匹配或点分隔后缀匹配非空 `allowed_hosts`（同时拒绝通配符 `*`、前导/尾随点或空条目）；
  6. 若传入 `resolve_host_ips`（非代理直连发送前启用）：解析全部 A/AAAA IP，要求至少返回 1 个 IP，且每个 IP 均须满足 `ip.is_global`（或等价显式拒绝 `is_private`、`is_loopback`、`is_link_local`、`is_multicast`、`is_reserved`、`is_unspecified` 及 IPv4-mapped IPv6 内嵌私网地址，例如 `::ffff:127.0.0.1` / `::ffff:169.254.169.254`）。
- 公开函数：
  - `validate_mineru_result_url(full_zip_url: str, allowed_hosts: Sequence[str], *, resolve_host_ips=None) -> None`（向后兼容原 2 参签名）；
  - `validate_mineru_upload_url(upload_url: str, allowed_hosts: Sequence[str], *, resolve_host_ips=None) -> None`。

### 2.2 代理模式与离线测试兼容的 DNS 校验边界

- **静态预检与发送前解析分层**：
  - 入口静态预检（如 callback 验签入队前）只做纯语法 + 白名单 + 非 IP 字面量校验，不发网络 DNS 查询，避免阻塞回调入口；
  - 真正发起网络传输前（`_MinerUUploadSession.send()` 与 `_MinerUResultSession.send()` 边界）：
    - 若当前请求经正向代理发出（`kwargs.get("proxies")` 命中 `https`/`all` 代理），本地 DNS 无法代表代理出口解析，跳过本地 DNS 查询；
    - 直连模式（无代理）下，默认调用 `socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)` 校验全部解析 IP 非私网/回环/链路本地/保留/IPv4-mapped 私网地址；
- **可测性边界**：`MinerUClient` 提供可选 `host_ip_resolver` 参数（生产默认真实 `socket.getaddrinfo`，绝不留绕过后门）；`tests/test_mineru_download_boundary.py` 的离线 `DownloadTransport.installed()`（涉及 `.test` 假域名）统一注入公网测试 IP resolver（如 `93.184.216.34`），同时新增针对私网/回环/云元数据/IPv4-mapped IPv6 解析结果的专项拒绝测试。

### 2.3 `_MinerUUploadSession` 与 `MinerUClient` 接口变更

- **新增配置**（`app/core/config.py`）：
  - `mineru_upload_host_allowlist: str = "mineru.net,cdn-mineru.openxlab.org.cn,aliyuncs.com"` + 只读属性 `allowed_mineru_upload_hosts -> tuple[str, ...]`；
  - `mineru_upload_trust_env: bool = False`。
- **`MinerUClient.__init__` 签名**：
  - 增加可选参数 `upload_host_allowlist: Sequence[str] | None = None`、`upload_trust_env: bool = False`、`host_ip_resolver: HostIpResolver | None = None`。
  - 当 `upload_host_allowlist is None` 时，退回 `tuple(result_host_allowlist)`（仅兼容历史直接实例化 `MinerUClient(api_token=..., result_host_allowlist=...)` 的单测；生产工厂 `MinerUExecution.build_mineru_client()` 必须显式传入 `upload_host_allowlist=self.settings.allowed_mineru_upload_hosts` 与 `upload_trust_env=self.settings.mineru_upload_trust_env`）。
- **`_MinerUUploadSession(requests.Session)`**：
  - `self.trust_env = trust_env`（默认 `False`）；
  - 不设置 `Authorization`、`token`、`Content-Type` 或 Cookie；
  - `send()` 中先调用 `validate_mineru_upload_url(request.url, self.allowed_hosts, resolve_host_ips=...)`，再调用 `super().send(request, **kwargs)`。
- **`upload_files_batch()` 上传循环**：
  - 先对全部 `file_urls` 执行前置静态校验，任一非法即全部拒绝（零上传）；
  - 逐文件使用 `with _MinerUUploadSession(...) as upload_session:` 与 `with file_path.open("rb") as handle, upload_session.put(upload_url, data=handle, timeout=300, allow_redirects=False) as put_response:`；
  - 非 `200`（含任何 `3xx` 重定向状态码）抛脱敏 `MinerUError(f"上传失败: {file_path.name}, HTTP {put_response.status_code}")`（禁止在异常或日志中打印 `upload_url`）；
  - 捕获 `ValueError` → `raise MinerUError("上传 MinerU 源文件失败：上传地址不符合安全策略") from None`；
  - 捕获 `requests.RequestException` → `raise MinerUError("上传 MinerU 源文件失败：网络请求失败") from None`。
- **Retry 收敛**：
  - `app/clients/mineru_client.py:86` 修改为 `allowed_methods=frozenset({"GET"})`。

---

## 3. M2：Poppler 子进程最小环境变量与资源上限

### 3.1 新增共用执行辅助模块 `app/infrastructure/poppler_runner.py`

仅服务于仓库全部 3 处 Poppler 入口，不引入通用进程框架：

- **白名单环境变量构造** `build_poppler_env(*, temp_dir: Path | None = None) -> dict[str, str]`：
  - `PATH`: 取当前 `os.environ.get("PATH") or "/usr/bin:/bin"`（兼容 macOS Homebrew `/opt/homebrew/bin`、Linux `/usr/bin` 及单测对 `PATH` 的 patch）；
  - `LC_ALL`: `"C"`；
  - `LANG`: `"C"`；
  - `HOME` / `TMPDIR`: 优先使用调用方当前受控临时目录 `str(temp_dir)`，未提供时使用 `tempfile.gettempdir()`；
  - 明确**不复制** `os.environ` 中的任何其他键。
- **POSIX 资源上限钩子** `_make_rlimit_preexec(*, cpu_seconds: int, max_file_bytes: int, max_open_files: int, max_memory_bytes: int | None)`：
  - 仅在 `resource` 模块可用（POSIX）时生成极简 `preexec_fn`；钩子体内**只调用 C 级 `resource.setrlimit`**，严禁日志、锁、导入或复杂 Python 分配，最大程度降低多线程下 `fork` 风险；
  - 若当前软/硬限制已低于目标值，则取 `min(target, hard)` 避免 `EPERM`/`ValueError`；
  - 限制项默认值：
    - `RLIMIT_CPU`: `max(5, math.ceil(timeout) + 5)`；
    - `RLIMIT_FSIZE`: 按场景传入（`pdfinfo` 2 MiB、`pdftoppm` 裁图/栅格 64 MiB、取证输出 32 MiB）；
    - `RLIMIT_NOFILE`: `128`（仅在当前 hard >= 64 时收紧）；
    - `RLIMIT_AS`: **仅在 `sys.platform.startswith("linux")` 时启用**，默认 `1024 * 1024 * 1024`（1 GiB，可通过 `Settings` 或常量微调）；macOS 下跳过 `RLIMIT_AS`，避免 `dyld` 虚拟内存预留机制导致 `pdfinfo`/`pdftoppm` 启动即崩溃。
- **进程组终止** `terminate_process_group(process: subprocess.Popen[Any], *, grace_seconds: float = 0.5) -> None`：
  - 配合 `start_new_session=True`，在超时、输出超限或异常退出时先 `os.killpg(process.pid, signal.SIGTERM)`，等待至多 `grace_seconds`，仍存活则 `os.killpg(process.pid, signal.SIGKILL)` 并 `wait()` 回收僵尸进程。
- **三处调用方接入**：
  1. `app/domains/files/validation.py`（`read_pdf_page_count_from_path` / `read_pdf_page_count`）：使用 `run_poppler_capture(...)` 替代原 `subprocess.run(..., env={**os.environ, ...})`，同时限制 `stdout` 读取上限（256 KiB）；
  2. `app/infrastructure/pdf_crop.py`（`_run_poppler`）：使用 `run_poppler_to_file(...)`，将 `temp_dir=output.parent` 传给 `HOME`/`TMPDIR`；
  3. `app/services/document_ir/pdf_value_column_observer.py`（`_read_poppler`）：改为使用 `build_poppler_env()`、`start_new_session=True`、`_make_rlimit_preexec(...)` 与 `terminate_process_group()`，保留其流式 `max_bytes + 1` 上限与 deadline 预算语义。

---

## 4. M3：共享 Token 安全比较、`X-Actor-Id` 降级与登录防护

### 4.1 常量时间比较与 `X-Actor-Id` 降级

- **`app/domains/audit/models.py`**：
  - `ActorContext` 新增可选字段 `claimed_actor_id: str | None = None`（默认值 `None`，所有既有 3 参构造零破坏）。
- **`app/domains/audit/service.py`**：
  - `AuditService.build_event()` 中：当 `actor.claimed_actor_id` 非空时，先归一化 `details` 字典，在未显式设置 `"claimed_actor_id"` 时写入 `normalized_details["claimed_actor_id"] = actor.claimed_actor_id`。当 `claimed_actor_id` 为 `None`（全部 JWT、open 或未传该头的 Token 请求）时，输出与原来字节级一致。
- **`app/api/dependencies.py`**：
  - 新增 `_constant_time_token_matches(provided: str | None, expected: str) -> bool`：仅当 `provided` 为非空字符串且 `secrets.compare_digest(provided, expected)` 为 `True` 时返回 `True`；
  - 新增 `_sanitize_claimed_actor_id(value: str | None) -> str | None`：去除首尾空白、剔除 ASCII 控制字符（`< 0x20` 或 `0x7f`）、截断至最大 64 字符，空则返回 `None`；
  - `require_jobs_actor`（`token` 模式）：返回 `ActorContext(actor_id="jobs-client", actor_role="jobs", source="jobs_token", claimed_actor_id=_sanitize_claimed_actor_id(x_actor_id))`；
  - `require_admin_actor`（`admin_token` 模式）：返回 `ActorContext(actor_id="admin", actor_role="admin", source="admin_token", claimed_actor_id=_sanitize_claimed_actor_id(x_actor_id))`；
  - `require_current_user_or_admin_token_user`：合成用户 `id="admin"`、`username="admin"`，不受 `X-Actor-Id` 影响。

### 4.2 防用户名枚举等成本哈希

- **`app/services/auth/service.py`**：
  - 模块级常量 `_DUMMY_PASSWORD_HASH: str = hash_password("md2word-dummy-password-for-timing-equalization", salt="md2word-fixed-dummy-salt-v1", iterations=260_000)`（或在首次加载时生成一次，避免启动耗时过高可预计算常量字面量！**采用预计算合法 260,000 次迭代 PBKDF2-SHA256 字面量常量**，启动零额外 CPU 开销！）；
  - `AuthService.authenticate()`：
    ```python
    user = self.user_repository.get_internal_user_by_username(normalized_username)
    if user is None:
        verify_password(password, _DUMMY_PASSWORD_HASH)
        raise InvalidCredentialsError("用户名或密码错误。")
    password_ok = verify_password(password, user.password_hash)
    if user.status != "active" or not password_ok:
        raise InvalidCredentialsError("用户名或密码错误。")
    ```
  - 无论账号存在与否、是否禁用，均精确执行一次 260,000 次 PBKDF2-SHA256 计算。

### 4.3 登录最小限流器

- **错误码注册**（`app/core/errors.py`）：
  - `ApiErrorCode` 与 `ApplicationErrorCode` 增加 `"rate_limited"`；
  - `APPLICATION_ERROR_HTTP_STATUS["rate_limited"] = 429`。
- **配置项**（`app/core/config.py`）：
  - `auth_login_rate_limit_enabled: bool = True`
  - `auth_login_rate_limit_window_seconds: int = Field(default=300, ge=10, le=3600)`
  - `auth_login_rate_limit_max_attempts_per_ip: int = Field(default=30, ge=1, le=1000)`
  - `auth_login_rate_limit_max_attempts_per_account: int = Field(default=10, ge=1, le=500)`
- **限流器实现**（`app/services/auth/rate_limit.py`）：
  - `LoginRateLimiter`：使用 `threading.Lock` + `collections.deque[float]`（基于 `time.monotonic` 或可注入时钟函数 `clock`，便于单测确定性推进时间窗口不 `sleep`）；
  - 双维度：`ip_failures[ip]` 与 `account_failures[(ip, normalized_username)]`；
  - 有界内存保护：维护最大追踪桶数（如 `max_keys = 10_000`），超限时先淘汰过期桶、再按 LRU 淘汰最旧桶，防止随机源 IP 洪泛撑爆内存；
  - 核心方法：
    - `check_allowed(client_ip: str, username: str) -> int | None`：若任一维度在窗口内达到阈值，返回需等待的 `retry_after_seconds`（至少 `1`），否则返回 `None`；
    - `record_failure(client_ip: str, username: str) -> None`：仅登录凭据失败时调用；
    - `clear_account_failures(client_ip: str, username: str) -> None`：登录成功时清零该 `(ip, username)` 计数（保留 IP 级计数防止用合法账号重置同一 IP 对其他账号的爆破配额）。
- **装配与路由接入**：
  - 在 `app/composition/platform.py` 构造 `LoginRateLimiter` 并挂入 `AppRuntime.login_rate_limiter`（按实例隔离，避免跨测试污染）；
  - `app/api/v1/routers/auth.py::login` 接收 `http_request: Request`：
    1. 提取 `client_ip = (http_request.client.host if http_request.client else "") or "unknown"`（生产经本机 Nginx + Uvicorn `--proxy-headers --forwarded-allow-ips=127.0.0.1` 透传真实源 IP）；
    2. 调用 `retry_after = runtime.login_rate_limiter.check_allowed(client_ip, request.username)`；若超限则记脱敏 `business` 告警日志（仅记录 `client_ip`、归一化 `username`、`retry_after`、`trace_id`），返回 `429` 统一错误结构 + `Retry-After: <seconds>` 响应头；
    3. `InvalidCredentialsError` 时调用 `record_failure(client_ip, request.username)`；
    4. 登录成功时调用 `clear_account_failures(client_ip, request.username)`。
  - **注意 `ApiError` 响应头透传**：检查 `app/api/errors.py` 是否支持附加响应头（如 `Retry-After`）；若当前不支持，可在 `ApiError` 增加可选 `headers: dict[str, str] | None = None` 并由 `register_api_error_handlers` 透传至 `JSONResponse(..., headers=...)`，零破坏现有调用方。

---

## 5. M4：Celery 收敛与生产 Docker Compose 加固

### 5.1 Celery 配置收敛

- **`app/core/config.py`** 新增强校验配置：
  - `document_jobs_celery_worker_prefetch_multiplier: int = Field(default=1, ge=1, le=16)`
  - `document_jobs_celery_worker_concurrency: int = Field(default=2, ge=1, le=32)`
  - `document_jobs_celery_worker_max_tasks_per_child: int = Field(default=50, ge=0, le=10_000)`
  - `document_jobs_celery_worker_max_memory_per_child_kb: int = Field(default=1_048_576, ge=0, le=16_777_216)`
- **`app/workers/celery_app.py`**：
  - 在 `celery_app.conf.update(...)` 中下发：
    - `worker_prefetch_multiplier=resolved_settings.document_jobs_celery_worker_prefetch_multiplier`
    - `worker_concurrency=resolved_settings.document_jobs_celery_worker_concurrency`
    - `worker_max_tasks_per_child=resolved_settings.document_jobs_celery_worker_max_tasks_per_child or None`（`0` 转 `None` 表示禁用）
    - `worker_max_memory_per_child=resolved_settings.document_jobs_celery_worker_max_memory_per_child_kb or None`
    - `broker_transport_options={"visibility_timeout": max(3600, resolved_settings.p0_document_job_timeout_seconds * 2)}`
  - `scripts/dev/run_document_worker.py::build_worker_main_args()` 保持原列表返回，确保 `tests/test_document_worker_entrypoint.py` 现有断言完全兼容。

### 5.2 生产 Docker Compose 加固

在 `docker/prod/docker-compose.yml` 中为 `api` 和 `worker` 增加：

```yaml
    read_only: true
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    tmpfs:
      - /tmp:rw,noexec,nosuid,size=${MD2WORD_TMPFS_SIZE:-512m}
    pids_limit: ${MD2WORD_API_PIDS_LIMIT:-256}       # worker 使用 MD2WORD_WORKER_PIDS_LIMIT:-256
    mem_limit: ${MD2WORD_API_MEM_LIMIT:-1g}          # worker 使用 MD2WORD_WORKER_MEM_LIMIT:-3g
    cpus: ${MD2WORD_API_CPUS:-2.0}                   # worker 使用 MD2WORD_WORKER_CPUS:-2.0
```

- 兼容性核对：
  - `docker/prod/Dockerfile` 已设 `PYTHONDONTWRITEBYTECODE=1` 并以非 root `md2word` 运行；持久化写入全在 `/app/var`（已挂载卷 `md2word-var`）；临时目录走 `/tmp`（已挂 `tmpfs`）或 `/app/var/tmp`；
  - `tests/integration/template_catalog_compose.py` 仅只读挂载 `/fixture/mineru_fixture.py`，且所有新增参数带默认值插值，与隔离 Compose 测试零冲突。

---

## 6. M5：PDF 上传代理链路流式临时文件 spool

### 6.1 数据流变化

改造前：
`request.stream()` → `chunks: list[bytes]` → `b"".join(chunks)`（2× 内存峰值）→ `read_pdf_page_count(content)` 再写临时文件 → `hashlib.sha256(content)` → `_write_object(record, content)`

改造后：
`request.stream()` → 逐块写入 `runtime.settings.tmp_dir` 临时文件（同步累加 `size_bytes`、超 `max_bytes` 立即中断删文件、同步 `hashlib.sha256().update(chunk)`）→ `upload_authorized_content(..., source_path=temp_path, precomputed_size_bytes=..., precomputed_sha256=...)` → `validate_pdf_upload_path()` 直接把 `temp_path` 交给 `pdfinfo`（零二次落盘）→ `_write_object_from_path()` 流式硬链接或 S3 `IfNoneMatch="*"` 上传 → `finally: temp_path.unlink(missing_ok=True)`

### 6.2 接口设计与向后兼容

- **`app/domains/files/router.py`**：
  - 新增 `@dataclass(frozen=True, slots=True) class _SpoolUploadResult: path: Path; size_bytes: int; checksum_sha256: str`；
  - 新增 `async def _spool_body_to_temp_file(request: Request, max_bytes: int, *, temp_dir: Path) -> _SpoolUploadResult`：创建 `temp_dir` 后使用 `tempfile.mkstemp(prefix="upload_spool_", suffix=".pdf.tmp", dir=temp_dir)` 顺序写入，任一异常（含 `413 file_too_large`、`asyncio.CancelledError`、客户端断连）均在 `except BaseException` 关闭 fd 并 `unlink(missing_ok=True)` 后重抛；
  - `upload_file_content()` 外层用 `try ... finally: spool.path.unlink(missing_ok=True)` 保证临时文件 100% 回收。
- **`app/domains/files/validation.py`**：
  - 新增 `read_pdf_page_count_from_path(pdf_path: Path, *, pdfinfo: str | None = None, timeout: float = _PDFINFO_TIMEOUT_SECONDS) -> int`；
  - 新增 `validate_pdf_upload_path(*, filename: str, content_type: str | None, source_path: Path, max_bytes: int, max_pages: int, size_bytes: int | None = None) -> PdfValidationResult`：读取前 5 字节检查 `%PDF-` 魔数，调用 `validate_pdf_metadata()` 与 `read_pdf_page_count_from_path()`；
  - 既有 `read_pdf_page_count(content: bytes, ...)` 与 `validate_pdf_upload(content=...)` 保留原签名并委托给 path 版实现。
- **`app/domains/files/service.py`**：
  - `upload_authorized_content(*, file_id, user, content: bytes | None = None, source_path: Path | None = None, content_type: str | None, precomputed_size_bytes: int | None = None, precomputed_sha256: str | None = None) -> DocumentFileRecord`；
  - 强约束 `(content is None) == (source_path is None)` 时抛 `ValueError`；
  - `source_path` 分支直接调用 `validate_pdf_upload_path()`；校验授权 `record.size_bytes` 与 `record.checksum_sha256`（若未传 `precomputed_sha256` 则调既有 `_hash_and_size_file(source_path)`）；再调用既有 `self._write_object_from_path(record, source_path, checksum=checksum_sha256)` 写入对象。

---

## 7. 兼容性、风险权衡与回退策略

| 风险点 | 权衡与缓解 | 回退方式 |
|---|---|---|
| MinerU 线上上传域名变更导致拒传 | 默认白名单包含 `aliyuncs.com` 以兼容阿里云 OSS 预签名，日志记安全失败分类并可随时通过环境变量 `MINERU_UPLOAD_HOST_ALLOWLIST` 热调 | 调整 `.env` 白名单变量重启 Worker 即可；代码级按单提交回退 |
| 正向代理环境上传被 `trust_env=False` 拦住 | 提供显式开关 `MINERU_UPLOAD_TRUST_ENV=true` 恢复代理继承 | 无需改代码，设环境变量即可 |
| Linux `RLIMIT_AS` 过严导致超大矢量 PDF 栅格失败 | 默认设为 1 GiB，且仅在 Linux 启用；通过单测校验真实样本，必要时可调高或设为 0 关闭 | 调整阈值常量或配置 |
| 进程内登录限流不跨多 API 进程 | 当前单机单 Uvicorn 进程拓扑完全覆盖；未来横向扩容多 API 节点时再迁移至 Redis 后端 | 设 `AUTH_LOGIN_RATE_LIMIT_ENABLED=false` 即时关闭 |
| `read_only: true` 导致某些依赖写 `/tmp` 外路径 | 实施验证中核查容器运行路径；`/app/var` 为可写卷、`/tmp` 为 `tmpfs` | Compose 单行回退，不涉及数据状态 |
| `429 rate_limited` 新增错误码 | 同步更新 `app/core/errors.py`、OpenAPI 导出（如有引用）及 `.trellis/spec/backend/error-handling.md` | 不影响现有 200/401/403/503 响应体结构 |
