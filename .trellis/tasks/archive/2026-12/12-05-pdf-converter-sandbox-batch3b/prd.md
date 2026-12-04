# 第三批 B：独立无密网络隔离 PDF Converter 沙箱容器（PRD）

## 1. 背景与基线核验

- **代码基线**：`main` 分支 `a6425ff5`（已合入 Batch 1、Batch 2 与 Batch 3A）。
- **已核实的全部原生 PDF/Poppler 执行面（共 4 处）**：
  1. **上传 PDF 页数校验（API 容器）**：`app/domains/files/validation.py`（`read_pdf_page_count_from_path` / `read_pdf_page_count`），由 `app/domains/files/service.py::FileUploadService.upload_authorized_content` 调用，执行 `pdfinfo`。
  2. **表格占位裁切与整页栅格化（Worker 容器）**：`app/infrastructure/pdf_crop.py`（`PopplerPdfTableCropProvider.crop` 与 `PopplerPdfPageRasterizer.rasterize`），由 `app/composition/document_pipeline.py` 注入 `MinerUToDocumentIRService`，执行 `pdfinfo` 与 `pdftoppm`。
  3. **参数值列 PDF 几何观测（Worker / API）**：`app/services/document_ir/pdf_value_column_observer.py::observe_pdf_value_column_page`，执行 `pdfinfo`、`pdftotext`、`pdftocairo`、`pdftohtml`。
  4. **双 PDF 版面等价比对（Worker / API）**：`app/services/document_ir/pdf_value_source_equivalence.py::compare_pdf_pages`，执行 `pdfinfo`、`pdftotext`、`pdftoppm`。
- **当前剩余纵深安全缺口**：
  - 第一批已通过 `app/infrastructure/poppler_runner.py` 施加最小白名单 env、Linux `prlimit`（CPU/FSIZE/NOFILE/AS）与无竞态 `_ProcessGroupGuard`，并在 `docker/prod/docker-compose.yml` 对 `api`/`worker` 启用了 `read_only`、`cap_drop: ALL`、`no-new-privileges` 与资源上限；
  - 但上述 4 处 C/C++ 原生 Poppler 进程**仍运行在 `api` 与 `worker` 容器命名空间内**——这两个容器挂载着读写持久化卷 `/app/var`（含运行时凭据 `mineru_config.json`、`ai_provider_config.json` 与租户产物）、只读账号文件 `/app/deploy/auth_internal_users.json`，并拥有直连 MySQL/Redis 与出网访问 MinerU/OpenAI/S3 的网络权限。若恶意 PDF 触发 Poppler / FreeType / Cairo / libjpeg / libpng 内存破坏漏洞，攻击者仍可能接触宿容器挂载卷与内网/外网通道。

---

## 2. 目标与非目标

### 目标（方案 A：独立无密网络隔离 `pdf-sandbox` Sidecar）

1. **容器级彻底解耦**：在 `docker/prod/docker-compose.yml` 新增无密、无持久化卷、无主机端口暴露、仅挂载 `internal: true` 隔离网络的 `pdf-sandbox` sidecar 容器，使其具备**零数据库/Redis 路由、零出网权限、零 `.env` 业务密钥、零 `/app/var` 卷访问**。
2. **全量 4 处 Poppler 入口可切换远端隔离**：通过 `PDF_SANDBOX_BACKEND=local|remote` 统一控制，开启 `remote` 后，API 与 Worker 进程内的全部 4 处 Poppler 调用均经封闭、强类型的内部 HTTP RPC 发往 `pdf-sandbox` 执行；`api`/`worker` 容器内不再对不受信任 PDF 调用本地 Poppler 二进制。
3. **严格失败关闭（Fail-Closed）与一键回滚**：
   - `remote` 模式下沙箱不可达、超时、返回非法载荷或鉴权失败时，严格按既有业务错误契约失败关闭，**绝不静默降级回本地 Poppler**；
   - 默认值保持 `local`，确保既有单机开发、CI 单测与未部署 sidecar 的环境零回归，生产遇到异常可通过环境变量一键切回 `local` 零重建回滚。
4. **零新增依赖、零数据库 DDL**：服务端复用仓库既有 `fastapi` + `uvicorn` + `python-multipart`，客户端复用既有 `requests`，镜像复用同版本 `${MD2WORD_IMAGE}`。

### 非目标（明确边界）

- **不修改 Word→PDF 预览沙箱**：`app/services/preview/sandbox_adapter.py`（`WORD_PREVIEW_BACKEND=disabled|sandboxed` 与 `word-preview-exec/v1` 协议）保持正交不变，不将 LibreOffice 预览并入本批。
- **不拆分第二套 Dockerfile**：本批继续复用 `${MD2WORD_IMAGE}`（保留 `poppler-utils` 以支撑 `local` 一键应急回退与单一镜像发布）；是否拆出不含 `poppler-utils` 的精简 `api`/`worker` 镜像作为后续可选演进。
- **不修改数据库 Schema、不改动前端页面、不新增 `.github/workflows` 或 CI 门禁**。
- **不强改 `docker/dev/docker-compose.yml` 的现有单网开发体验**（本地开发默认 `PDF_SANDBOX_BACKEND=local` 零改动即可运行）。

---

## 3. 详细需求清单

### R1：沙箱配置模型、启动护栏与脱敏摘要
- 在 `app/core/config.py` 新增并强校验以下配置（沿用既有 `PDF_` 前缀，兼容 `detect_unknown_env_vars`）：
  - `PDF_SANDBOX_BACKEND`：`Literal["local", "remote"] = "local"`
  - `PDF_SANDBOX_URL`：`str = ""`（`remote` 模式必填，须为合法 `http://` 或 `https://` 基址，无 userinfo/query/fragment，自动去尾部 `/`）
  - `PDF_SANDBOX_TOKEN`：`str = ""`（可选内部共享鉴权令牌；非空时强制纯 ASCII `16..256` 字符）
  - `PDF_SANDBOX_CONNECT_TIMEOUT_SECONDS`：`float = 3.0`（范围 `0.5..30.0`）
  - `PDF_SANDBOX_REQUEST_TIMEOUT_SECONDS`：`float = 30.0`（范围 `2.0..180.0`）
  - `PDF_SANDBOX_MAX_REQUEST_BYTES`：`int = 134_217_728`（128 MiB，范围 `1 MiB..256 MiB`）
  - `PDF_SANDBOX_MAX_CONCURRENCY`：`int = 4`（范围 `1..32`）
- 在 `app/core/startup_guard.py` 中：
  - 近生产环境始终阻断 `PDF_SANDBOX_TOKEN` 的 `change-me*` 占位符；
  - `PRODUCTION_STRICT_CONFIG_GUARD=true` 且 `PDF_SANDBOX_BACKEND=remote` 时强制要求配置 `PDF_SANDBOX_TOKEN`（`>= 16` 字符）；
  - `build_sanitized_startup_config_summary()` 输出 `pdf_sandbox_backend`、`pdf_sandbox_url_configured`、`pdf_sandbox_token_configured`（零明文令牌）。

### R2：独立无密沙箱服务（`app/sandbox/pdf_server.py`）
- 独立 `PdfSandboxServerSettings`（`_env_file=None`，零主应用 `Settings`/MySQL/Redis/JWT/MinerU 依赖），通过 `app.sandbox.pdf_server:create_pdf_sandbox_app --factory` 启动。
- 提供 **5 个强类型封闭协议操作端点**与 **2 个健康探针**（严禁接受任何任意 CLI 命令、标志或宿主机路径参数）：
  1. `GET /health/live`：进程存活探针（免令牌，恒返回 `200`）。
  2. `GET /health/ready`：检查 Poppler 全部必需工具（`pdfinfo`/`pdftoppm`/`pdftotext`/`pdftocairo`/`pdftohtml`）可用且 `TMPDIR` 可写（若配置了 `PDF_SANDBOX_TOKEN`，支持同令牌校验或仅暴露非敏感布尔状态，详见 `design.md`）。
  3. `POST /v1/pdf/page-count`：流式接收原始 `application/pdf` 请求体，单次请求独立临时目录落盘，返回 `{"page_count": int}`。
  4. `POST /v1/pdf/crop`：流式接收 `application/pdf` + 强校验查询参数（`page_index`、`x0`、`y0`、`x1`、`y1`、`frame_w`、`frame_h`、`from_normalized_bbox`、`timeout_seconds`）与 `X-Pdf-Sha256`，返回 `image/png` 二进制。
  5. `POST /v1/pdf/rasterize`：流式接收 `application/pdf` + `page_index`、`timeout_seconds` 与 `X-Pdf-Sha256`，返回 `image/png` 二进制。
  6. `POST /v1/pdf/observe-value-columns`：流式接收 `application/pdf` + `page_index`、`timeout_seconds`，返回封闭 JSON 结构的 `PdfValueColumnPage`。
  7. `POST /v1/pdf/compare-pages`：接收两份有界 PDF 文件流（`source` 与 `returned`）+ `timeout_seconds`，返回封闭 JSON 结构的 `PdfPageComparison | null`。
- 全端点统一防线：
  - 内部令牌校验（配置 `PDF_SANDBOX_TOKEN` 时强制常量时间比对 `X-Pdf-Sandbox-Token`，拦截非 ASCII 防 500）；
  - `Content-Length` 预检 + 流式分块计数硬上限（超限即中止并返回 `413`）；
  - 进程内有界并发信号量（`PDF_SANDBOX_MAX_CONCURRENCY`），打满快速失败返回 `429`；
  - 每次请求独占临时目录，`finally` 强制回收，内部继续复用 `poppler_runner.py` 的 `prlimit` 与 `_ProcessGroupGuard`。

### R3：远端客户端与全量 4 处 Poppler 入口接入
- 新增 `app/infrastructure/pdf_sandbox_client.py`：
  - 独立 `requests.Session()`，强制 `trust_env = False`、`allow_redirects = False`、显式 `(connect_timeout, read_timeout)`；
  - 磁盘文件优先流式上传（`open(path, "rb")`），避免整包再拷贝一份进内存；
  - 响应体有界分块读取，PNG 响应经客户端 `validate_image()` + `Image.open()` 二次复核，JSON 响应经 Pydantic `extra="forbid"` + 有限浮点数 + 元素数量上限复核；
  - 精确映射远端错误至既有业务异常（`ApplicationError` / `TablePlaceholderError` / `PdfObservationUnavailable`），严禁将远端原始 traceback 或内部路径透传给上游。
- 装配接线覆盖全部 4 处 Poppler 调用方：
  - `FileUploadService` → `validate_pdf_upload_path` / `validate_pdf_upload`；
  - `PopplerPdfTableCropProvider` / `PopplerPdfPageRasterizer`（或对应 `RemotePdfTableCropProvider` / `RemotePdfPageRasterizer` 实现同一协议）；
  - `MinerUToDocumentIRService` → `pdf_value_column_review_flow`（`observe_pdf_value_column_page` 与 `compare_pdf_pages`）；
  - `table_value_generation.py`（`verify_table_value_package_origin` → `compare_pdf_pages`）。

### R4：健康就绪与 Worker 启动门禁双模适配
- `app/services/health_service.py`：
  - `local` 模式保持调用 `poppler_tools_available()`；
  - `remote` 模式通过短超时（`<= 2.0s`）探测 `GET {PDF_SANDBOX_URL}/health/ready`，并将 `pdf_sandbox_backend`、`pdf_sandbox_ready` 暴露至 `dependency_checks`；沙箱不可用时 `pdf_crop_tools_available=False`，生产环境触发 `pdf_crop_tools_missing` 阻断门禁。
- `scripts/dev/run_document_worker.py::check_poppler_tools(settings)`：
  - `local` 模式行为 100% 不变；
  - `remote` 模式校验远端 `pdf-sandbox` 就绪（生产不可达则启动前 fail-fast 抛 `RuntimeError`，开发模式告警），不再要求 Worker 本机存在 `pdfinfo`/`pdftoppm`。

### R5：生产 Compose 隔离编排与文档同步
- `docker/prod/docker-compose.yml`：
  - 定义 `default` 与 `pdf-sandbox-internal`（`internal: true`）双网络；
  - 新增 `pdf-sandbox` 服务：复用 `${MD2WORD_IMAGE}`、仅挂 `pdf-sandbox-internal`、无 `env_file`、无 `ports`、无持久化 `volumes`、`read_only: true`、`cap_drop: ["ALL"]`、`security_opt: ["no-new-privileges:true"]`、`tmpfs: /tmp:rw,noexec,nosuid`、可配置 `pids_limit`/`mem_limit`/`cpus` 与 `healthcheck`；
  - `api` 与 `worker` 同时挂载 `default` 与 `pdf-sandbox-internal`。
- 同步 `.env.example`、`docker/README.md`、`.trellis/spec/backend/runtime-configuration.md` 与 `.trellis/spec/backend/error-handling.md`。

---

## 4. 待确认的 4 项默认决策

| 编号 | 决策项 | 推荐默认方案 | 备选方案及取舍 |
|---|---|---|---|
| **D1** | `PDF_SANDBOX_BACKEND` 默认值 | 代码与 `.env.example` 默认保持 `"local"`，生产上线时显式置为 `"remote"` | 若直接默认 `"remote"` 会破坏本地开发、单测与未启 sidecar 的既有 Compose 覆盖文件 |
| **D2** | `pdf-sandbox` 容器镜像策略 | 复用同版本 `${MD2WORD_IMAGE}`（零新增 Dockerfile，保留应急切回 `local` 能力） | 拆第二套 Dockerfile 需维护双镜像发布锁且丧失一键无重建回退能力，留作后续可选演进 |
| **D3** | Poppler 隔离覆盖范围与失败策略 | 一次性覆盖全部 **4 处** Poppler 调用入口；`remote` 异常**严格失败关闭**，绝不静默降级到本地 | 仅覆盖前 2 处会在启用数值列绑定时留有容器内 Poppler 执行面；静默回退本地会破坏隔离安全不变量 |
| **D4** | 沙箱内部鉴权与 Compose 启动耦合 | 支持 `PDF_SANDBOX_TOKEN`（严格生产护栏 + `remote` 时必填）；`pdf-sandbox` 在生产 Compose 常驻但不硬阻塞 `api` 在 `local` 模式启动 | 不加令牌则同内网任意容器可无鉴权调用沙箱消耗算力；强写 `depends_on` 会影响仅启 `local` 模式的分层部署 |

---

## 5. 验收标准

- **AC1（配置与护栏）**：`PDF_SANDBOX_BACKEND=remote` 缺 URL 或非法 URL/Token/超时在 `Settings` 构造即报错；生产严格护栏拦截 `remote` 缺 `PDF_SANDBOX_TOKEN` 与占位符；启动摘要零明文令牌；`.env.example` 通过 `detect_unknown_env_vars` 零误报。
- **AC2（沙箱服务端契约）**：`pdf-sandbox` 独立 ASGI 应用在零主应用配置、零数据库环境下正常启动；5 个操作端点全量覆盖合法输入、损坏 PDF、超大小 `413`、并发打满 `429`、错令牌/非 ASCII 令牌 `401` 与临时目录 100% 清理。
- **AC3（4 处入口远端闭环）**：在真实本地 `TestClient` / HTTP 本地回环对端沙箱测试中，设置 `PDF_SANDBOX_BACKEND=remote` 后，上传页数校验、表格裁切、整页栅格、数值列观测与双 PDF 比对全部通过远端沙箱完成，**零本地 `poppler_runner` 调用**（以 spy 断言 0 次调用）。
- **AC4（失败关闭不回退）**：`remote` 模式下沙箱宕机、超时、返回损坏 PNG 或篡改 JSON 时，严格抛出对应既有业务异常，**绝不触发本地 Poppler 回退**。
- **AC5（就绪与 Worker 门禁）**：`remote` 模式下 `/health/ready` 与 `run_document_worker.check_poppler_tools` 准确反映远端沙箱就绪状态；`local` 模式既有行为与全部既有测试 100% 保持通过。
- **AC6（Compose 安全断言）**：自动化 YAML 校验 `docker/prod/docker-compose.yml` 确认 `pdf-sandbox` 仅连 `internal: true` 网络、无 `env_file`、无 `ports`、无持久卷、具备完整容器只读/降权/资源限额与健康检查。
- **AC7（零新增依赖与卫生）**：`tests.test_runtime_dependency_declarations`、`tests.test_openapi_export` 与 `check_repository_hygiene.py` 全部通过（0 命中）。
