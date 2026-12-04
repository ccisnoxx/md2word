# 第三批 B：独立无密网络隔离 PDF Converter 沙箱容器（技术设计）

## 1. 整体架构与网络隔离拓扑

```mermaid
flowchart LR
    subgraph NetDefault["default 网络（业务内网 + 宿主机出网）"]
        API["api 容器<br/>(有 .env / var 卷)"]
        Worker["worker 容器<br/>(有 .env / var 卷)"]
        MySQL[("mysql")]
        Redis[("redis")]
        Ext["外部服务<br/>MinerU / OpenAI / S3"]
        API --> MySQL
        API --> Redis
        Worker --> MySQL
        Worker --> Redis
        Worker --> Ext
    end

    subgraph NetSandbox["pdf-sandbox-internal (internal: true，零外网出口)"]
        Sandbox["pdf-sandbox 容器<br/>无 env_file / 无持久卷 / 无 ports<br/>read_only + cap_drop: ALL + tmpfs /tmp<br/>Poppler + prlimit + 有界并发"]
    end

    API -- "HTTP (X-Pdf-Sandbox-Token)<br/>5 封闭 PDF 操作端点" --> Sandbox
    Worker -- "HTTP (X-Pdf-Sandbox-Token)<br/>5 封闭 PDF 操作端点" --> Sandbox
```

### 核心安全不变量
1. **无密**：`pdf-sandbox` 不挂载 `../../.env`，不加载 `app.core.config.Settings`（避免无意读取环境中的主应用配置），仅注入显式白名单环境变量（`TMPDIR=/tmp`、`PDF_SANDBOX_MAX_REQUEST_BYTES`、`PDF_SANDBOX_MAX_CONCURRENCY`、`POPPLER_LINUX_MAX_MEMORY_BYTES` 及独立内部鉴权令牌 `PDF_SANDBOX_TOKEN`）。
2. **无卷**：不挂载 `md2word-var` 与 `/app/deploy/auth_internal_users.json`；所有输入 PDF 与中间产物仅存于只读容器内的 RAM `tmpfs /tmp` 独立单次请求子目录，请求结束 `finally` 立即销毁。
3. **无网**：仅连接 `internal: true` 的 `pdf-sandbox-internal` 网络，无外网默认网关，与 `mysql`/`redis` 完全网络隔离，且不向宿主机暴露 `ports`。
4. **封闭操作面**：沙箱仅暴露 5 个固定业务操作端点，不接受命令行参数、二进制名或文件系统路径；内部继续复用 `app/infrastructure/poppler_runner.py`（Linux `prlimit` + 最小环境 + `_ProcessGroupGuard`）形成“容器边界 + 进程级 rlimit”双层纵深防御。
5. **严格失败关闭**：`PDF_SANDBOX_BACKEND=remote` 时，`api`/`worker` 侧遇沙箱不可达、超时、鉴权失败或畸形响应均直接抛既有业务异常，绝不回退本机 Poppler。

---

## 2. 配置契约与护栏设计

### 2.1 `app/core/config.py` 新增字段

| 环境变量 | 字段名 | 默认值 | 校验规则 |
|---|---|---|---|
| `PDF_SANDBOX_BACKEND` | `pdf_sandbox_backend` | `"local"` | `Literal["local", "remote"]` |
| `PDF_SANDBOX_URL` | `pdf_sandbox_url` | `""` | 去首尾空白与尾 `/`；非空时须为 `http://` 或 `https://` + 合法 host，拒绝 userinfo/query/fragment/空白；`remote` 时必填 |
| `PDF_SANDBOX_TOKEN` | `pdf_sandbox_token` | `""` | 非空时须纯 ASCII、去空白无变化、长度 `16..256` |
| `PDF_SANDBOX_CONNECT_TIMEOUT_SECONDS` | `pdf_sandbox_connect_timeout_seconds` | `3.0` | `0.5 <= v <= 30.0` |
| `PDF_SANDBOX_REQUEST_TIMEOUT_SECONDS` | `pdf_sandbox_request_timeout_seconds` | `30.0` | `2.0 <= v <= 180.0` |
| `PDF_SANDBOX_MAX_REQUEST_BYTES` | `pdf_sandbox_max_request_bytes` | `134_217_728` | `1_048_576 <= v <= 268_435_456`（128 MiB 默认） |
| `PDF_SANDBOX_MAX_CONCURRENCY` | `pdf_sandbox_max_concurrency` | `4` | `1 <= v <= 32` |

> Compose 容器资源变量（`MD2WORD_PDF_SANDBOX_TMPFS_SIZE:-512m`、`MD2WORD_PDF_SANDBOX_PIDS_LIMIT:-128`、`MD2WORD_PDF_SANDBOX_MEM_LIMIT:-1536m`、`MD2WORD_PDF_SANDBOX_CPUS:-1.5`）沿用 `MD2WORD_` 命名，不触发 `detect_unknown_env_vars` 告警。

### 2.2 `app/core/startup_guard.py` 扩展
- **占位符阻断**（`production_like` 恒生效）：将 `("pdf_sandbox_token", "PDF_SANDBOX_TOKEN")` 纳入 `change-me*` 占位符检查。
- **严格模式护栏**（`production_strict_config_guard=True` 且 `production_like` 且 `pdf_sandbox_backend == "remote"`）：要求 `len(settings.pdf_sandbox_token.strip()) >= 16`。
- **脱敏启动摘要**：新增 `"pdf_sandbox_backend"`、`"pdf_sandbox_url_configured"`、`"pdf_sandbox_token_configured"`（零明文令牌与 URL 凭据）。

---

## 3. 沙箱服务端设计（`app/sandbox/pdf_server.py`）

### 3.1 独立轻量配置与生命周期
- 定义 `PdfSandboxServerSettings(BaseSettings)`（`model_config = SettingsConfigDict(env_file=None, extra="ignore")`），仅声明：
  - `pdf_sandbox_token: str = ""`
  - `pdf_sandbox_max_request_bytes: int = 134_217_728`
  - `pdf_sandbox_max_concurrency: int = 4`
  - `pdf_sandbox_max_timeout_seconds: float = 180.0`
  - `poppler_linux_max_memory_bytes: int = 2 * 1024 * 1024 * 1024`
- 工厂函数 `create_pdf_sandbox_app(settings: PdfSandboxServerSettings | None = None) -> FastAPI`：
  - 不调用 `build_runtime()`、不初始化任何数据库/仓储/种子、不暴露主业务路由（不影响主应用 OpenAPI 快照 `docs/api/openapi.json`）；
  - 维护 `asyncio.Semaphore(settings.pdf_sandbox_max_concurrency)` 控制同时执行的原生 Poppler 作业槽位，槽位占用时等待上限 `0.25s` 即返回 `429 {"error_code": "sandbox_busy", "detail": "..."}`；
  - 所有 Poppler 阻塞执行均经 `anyio.to_thread.run_sync(...)` 在独立工作线程运行，确保事件循环不阻塞且 `/health/live` 持续响应。

### 3.2 鉴权与流式请求读取守卫
- **鉴权依赖 `_require_sandbox_token`**：
  - 应用于全部 `/v1/pdf/*` 端点（及 `/health/ready` 可选只读，不泄露任何路径或配置值；`/health/live` 始终免鉴权以便 Compose healthcheck 探测）；
  - 若 `settings.pdf_sandbox_token` 非空，要求请求头 `X-Pdf-Sandbox-Token` 非空且纯 ASCII，使用 `secrets.compare_digest` 常量时间比对，失败返回 `401 {"error_code": "unauthorized", "detail": "..."}`（拦截非 ASCII 字符防 `UnicodeEncodeError` 500）。
- **流式落盘辅助 `_spool_request_pdf(request, dest_path, *, max_bytes, expected_sha256=None)`**：
  - 前置校验 `Content-Length`（如提供且非法或 `> max_bytes` 直接返回 `413`）；
  - 逐块迭代 `request.stream()` 写入 `dest_path` 同时累计 `size` 与 `hashlib.sha256()`，一旦 `size > max_bytes` 立即中断并清理文件返回 `413`；
  - 校验非空且文件头前 5 字节为 `b"%PDF-"`，若携带 `X-Pdf-Sha256`（格式 `sha256:<64hex>`）则核对摘要一致，否则返回 `400 {"error_code": "invalid_pdf", ...}`。
  - 双 PDF 比对端点 `/v1/pdf/compare-pages` 接收 `multipart/form-data`（`source`、`returned` 两个 `UploadFile`），分块读取至独立临时目录并分别施加 `max_bytes` 与 `%PDF-` 校验，用后即删。

### 3.3 封闭 HTTP 端点契约表

| 端点 | 输入格式 | 沙箱内部复用逻辑 | 成功响应 | 错误响应映射 |
|---|---|---|---|---|
| `GET /health/live` | 无 | 进程存活 | `200 {"status": "ok"}` | — |
| `GET /health/ready` | 无 | 检查 `pdfinfo`/`pdftoppm`/`pdftotext`/`pdftocairo`/`pdftohtml` 与 `TMPDIR` 可写 | `200 {"status": "ready", "poppler_tools_available": true, "all_observer_tools_available": true}` | `503 {"status": "not_ready", "poppler_tools_available": false, ...}` |
| `POST /v1/pdf/page-count` | Raw `application/pdf`；可选 query `timeout_seconds` | `read_pdf_page_count_from_path(pdf_path, ...)` | `200 {"page_count": int}` | `400 invalid_pdf` / `413 payload_too_large` / `429 sandbox_busy` / `503 tool_unavailable` |
| `POST /v1/pdf/crop` | Raw `application/pdf` + `X-Pdf-Sha256`；query `page_index, x0, y0, x1, y1, frame_w, frame_h, from_normalized_bbox, timeout_seconds` | 校验几何与 SHA-256 后调用 `PopplerPdfTableCropProvider.crop(...)` | `200 image/png` + 头 `X-Output-Sha256`、`X-Image-Width`、`X-Image-Height` | `422 table_placeholder_geometry_invalid` / `500|502 table_placeholder_crop_failed` / `413` / `429` |
| `POST /v1/pdf/rasterize` | Raw `application/pdf` + `X-Pdf-Sha256`；query `page_index, timeout_seconds` | 调用 `PopplerPdfPageRasterizer.rasterize(...)` | `200 image/png` + 头 `X-Output-Sha256`、`X-Image-Width`、`X-Image-Height` | `502 table_placeholder_crop_failed` / `413` / `429` |
| `POST /v1/pdf/observe-value-columns` | Raw `application/pdf`；query `page_index, timeout_seconds` | 调用 `observe_pdf_value_column_page(pdf_path, ...)` | `200` JSON（`PdfValueColumnPagePayload`） | `422 {"error_code": "observation_unavailable", "reason": "<PdfObservationUnavailable.reason>"}` / `413` / `429` |
| `POST /v1/pdf/compare-pages` | `multipart/form-data`（`source`, `returned`）；query `timeout_seconds` | 调用 `compare_pdf_pages(source_path, returned_path, ...)` | `200 {"matched": bool, "comparison": PdfPageComparisonPayload \| null}` | `422 {"error_code": "observation_unavailable", "reason": "..."}` / `413` / `429` |

---

## 4. 远端客户端与 4 处调用方接线设计

### 4.1 远端客户端（`app/infrastructure/pdf_sandbox_client.py`）
- **`RemotePdfSandboxClient`**：
  - 使用独立 `requests.Session()`（`session.trust_env = False`），每次请求固定 `allow_redirects=False`、`stream=True`、`timeout=(connect_timeout, min(effective_timeout + 5.0, request_timeout))`；
  - 统一附加 `X-Pdf-Sandbox-Token`（配置时）与 `X-Trace-Id`（便于排障串联日志）；
  - **有界响应读取**：通过 `iter_content(chunk_size=65536)` 限制单次响应最大字节（JSON `<= 4 MiB`，PNG `<= MAX_IMAGE_BYTES`），超限立即关闭连接并报错；
  - **严格二次校验**：
    - `crop()` / `rasterize()` 收到 PNG 后在客户端复核 `X-Output-Sha256`（如有）、`validate_image(content)` 与 `Image.open` 尺寸/格式，不盲信远端输出；
    - `observe_value_columns()` / `compare_pages()` 使用 Pydantic `ConfigDict(extra="forbid", allow_inf_nan=False)` 严格反序列化并核对元素数量上限（`<= _MAX_WORDS` / `<= _MAX_ELEMENTS` / `<= _MAX_PAGES`），再还原为原有 frozen dataclass；
  - **失败关闭错误映射**：
    - `read_page_count*`：远端 `400` → `ApplicationError("invalid_request", ...)`，远端 `413` → `ApplicationError("file_too_large", ...)`，连接失败/超时/`429`/`5xx`/`401` → `ApplicationError("service_unavailable", ...)`；
    - `crop` / `rasterize`：远端 `table_placeholder_geometry_invalid` → `TablePlaceholderError("table_placeholder_geometry_invalid")`，其余任何传输/超时/校验失败 → `TablePlaceholderError("table_placeholder_crop_failed")`；
    - `observe_value_columns` / `compare_pages`：保留远端白名单 `reason`（`pdf_geometry_unverified`、`pdf_observation_budget_exhausted`、`pdf_observation_unavailable`），任何网络/超时/反序列化失败 → `PdfObservationUnavailable(...)`（超时且已到 `deadline` 时保留 `PDF_OBSERVATION_BUDGET_EXHAUSTED`）。
- 提供配套适配器类：
  - `RemotePdfTableCropProvider(client)`：实现与 `PopplerPdfTableCropProvider` 相同的 `crop(request: PdfCropRequest) -> PdfCropResult` 接口（前置本地 `validate_geometry` 与 `checksum` 校验，避免非法请求浪费网络往返）；
  - `RemotePdfPageRasterizer(client)`：实现与 `PopplerPdfPageRasterizer` 相同的 `rasterize(source: PdfCropSource, page_index: int) -> bytes` 接口；
  - `build_pdf_sandbox_client(settings: Settings) -> RemotePdfSandboxClient | None`：唯一工厂，仅在 `pdf_sandbox_backend == "remote"` 返回客户端实例。

### 4.2 全量 4 处调用方接线
1. **`app/domains/files/validation.py` + `app/domains/files/service.py` + `app/composition/platform.py`**：
   - `validate_pdf_upload_path` 与 `validate_pdf_upload` 新增可选 `page_count_reader: Callable[[Path], int] | None = None`（缺省走本地 `read_pdf_page_count_from_path`，100% 兼容既有单测直接调用）；
   - `FileUploadService` 在 `pdf_sandbox_backend == "remote"` 时将 `sandbox_client.read_page_count_from_path`（直接从落盘 `source_path` 流式上传，零整包内存复制）注入 `validate_pdf_upload_path`（以及兼容 `bytes` 入口的 `sandbox_client.read_page_count_bytes`）。
2. **`app/composition/document_pipeline.py`**：
   - 构造 `sandbox_client = build_pdf_sandbox_client(settings)`；
   - `remote` 模式下向 `MinerUToDocumentIRService` 注入 `RemotePdfTableCropProvider(sandbox_client)`、`RemotePdfPageRasterizer(sandbox_client)`、`pdf_value_column_observer=sandbox_client.observe_value_columns` 与 `pdf_page_comparator=sandbox_client.compare_pages`；`local` 模式保持现有本地实现不变。
3. **`app/services/document_ir/mineru_converter.py` + `app/services/document_ir/pdf_value_column_review_flow.py`**：
   - `MinerUToDocumentIRService.__init__` 与 `attach_automatic_table_value_column_reviews` / `verify_table_value_package_origin` / `_verified_package_source` 新增可选注入参数 `page_observer` 与 `page_comparator`（缺省分别回落本地 `observe_pdf_value_column_page` 与 `compare_pdf_pages`，保持既有测试零破坏）。
4. **`app/domains/document_jobs/use_cases/table_value_generation.py`**：
   - 在 `prepare_table_value_column_replay()` 中按 `file_service.settings` 判断：若为 `remote` 模式，将 `page_comparator=sandbox_client.compare_pages` 传入 `verify_table_value_package_origin(...)`，确保 API 侧同包核定同样不触碰本地 Poppler。

---

## 5. 健康就绪、Worker 启动门禁与生产 Compose 设计

### 5.1 `app/services/health_service.py`
- 新增内部方法 `_check_pdf_tools_availability() -> tuple[bool, str | None]`：
  - `local` 模式：返回 `(poppler_tools_available(), None)`；
  - `remote` 模式：通过 `sandbox_client.check_ready(timeout=2.0)` 探测 `GET {PDF_SANDBOX_URL}/health/ready`；仅当 HTTP `200` 且返回体 `poppler_tools_available is True` 时返回 `(True, None)`，否则返回 `(False, "pdf_sandbox_unreachable" | "pdf_sandbox_not_ready")`。
- `dependency_checks` 保持既有 `pdf_crop_tools_available` 字段及 `pdf_crop_tools_missing` blocker 契约完全兼容，同时补充只读元数据 `pdf_sandbox_backend` 与 `pdf_sandbox_error`（不含密钥或敏感内网细节）。

### 5.2 `scripts/dev/run_document_worker.py`
- `check_poppler_tools(settings)`：
  - `local` 模式：保持调用 `poppler_tools_available()` 与原中文报错/告警文案不变；
  - `remote` 模式：探测远端沙箱就绪（支持启动期短暂等待，如最多 3 次间隔 1s 防 Compose 同启竞态）；就绪失败在 `production_like` 下抛 `RuntimeError("远端 PDF 沙箱（PDF_SANDBOX_URL）不可用或缺少 Poppler 工具...")`，开发环境记 `WARNING`。

### 5.3 `docker/prod/docker-compose.yml` 加固编排
- 新增网络声明：
  ```yaml
  networks:
    default:
    pdf-sandbox-internal:
      internal: true
  ```
- 新增 `pdf-sandbox` 服务（复用 `${MD2WORD_IMAGE}`）：
  - `command: ["python", "-m", "uvicorn", "app.sandbox.pdf_server:create_pdf_sandbox_app", "--factory", "--host", "0.0.0.0", "--port", "8090"]`
  - **无 `env_file`**、**无 `ports`**、**无 `volumes`**；
  - `environment` 仅传 `TMPDIR: /tmp`、`PDF_SANDBOX_TOKEN: ${PDF_SANDBOX_TOKEN:-}`、`PDF_SANDBOX_MAX_REQUEST_BYTES: ${PDF_SANDBOX_MAX_REQUEST_BYTES:-134217728}`、`PDF_SANDBOX_MAX_CONCURRENCY: ${PDF_SANDBOX_MAX_CONCURRENCY:-4}`、`POPPLER_LINUX_MAX_MEMORY_BYTES: ${POPPLER_LINUX_MAX_MEMORY_BYTES:-2147483648}`；
  - `networks: [pdf-sandbox-internal]`；
  - `read_only: true`、`cap_drop: ["ALL"]`、`security_opt: ["no-new-privileges:true"]`、`tmpfs: ["/tmp:rw,noexec,nosuid,size=${MD2WORD_PDF_SANDBOX_TMPFS_SIZE:-512m}"]`、`pids_limit: ${MD2WORD_PDF_SANDBOX_PIDS_LIMIT:-128}`、`mem_limit: ${MD2WORD_PDF_SANDBOX_MEM_LIMIT:-1536m}`、`cpus: ${MD2WORD_PDF_SANDBOX_CPUS:-1.5}`、`restart: unless-stopped`；
  - `healthcheck` 探测 `http://127.0.0.1:8090/health/live`（interval `20s`, timeout `5s`, retries `5`, start_period `10s`）。
- `api` 与 `worker` 均增加 `networks: [default, pdf-sandbox-internal]`；`mysql` 与 `redis` 保留在 `default` 网络，不接入 `pdf-sandbox-internal`。

---

## 6. 关键边界与风险控制

| 风险场景 | 缓解措施 |
|---|---|
| 客户端误读系统代理变量把内部 PDF 发往外部代理 | `RemotePdfSandboxClient` 强制 `session.trust_env = False` 与 `allow_redirects=False` |
| 大体积恶意 PDF 撑爆沙箱内存或 `/tmp` tmpfs | `Content-Length` 预检 + 流式分块落盘硬限 `PDF_SANDBOX_MAX_REQUEST_BYTES` + 每请求独立临时目录 `finally` 清理 + `prlimit` |
| 突发并发请求耗尽 `pids_limit` / `mem_limit` | 服务端 `asyncio.Semaphore(PDF_SANDBOX_MAX_CONCURRENCY)` 有界排队并快速返 `429` |
| 远端沙箱返回篡改 PNG / 畸形浮点 `NaN`/`Inf` / 超大 JSON | 客户端对响应字节流有界读取，PNG 复用 `validate_image()` + Pillow 尺寸复核，JSON 采用 Pydantic `extra="forbid", allow_inf_nan=False` + 数量硬限 |
| 恶意或误配非 ASCII `X-Pdf-Sandbox-Token` 引发 500 | 服务端与配置层前置 `isascii()` 校验并用字节级 `secrets.compare_digest` 比较 |
| `remote` 模式沙箱故障时静默在主容器本地执行 Poppler | 客户端工厂与 4 处调用方均严格按 `pdf_sandbox_backend` 绑定单一路径，无任何 `except -> local fallback` 分支 |
