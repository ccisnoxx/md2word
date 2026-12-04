# 第三批 B：独立无密网络隔离 PDF Converter 沙箱容器（实施与最小验证计划）

## 当前阶段与实施门禁

- [x] 完成基线 `a6425ff5` 全量 4 处 Poppler 原生二进制入口、装配层、健康探针、Worker 入口、依赖声明与 Docker Compose 编排摸底。
- [x] 创建 Trellis 任务 `12-05-pdf-converter-sandbox-batch3b` 并配置 `implement.jsonl` / `check.jsonl`。
- [x] 完成 `prd.md`、`design.md` 与本实施计划。
- [ ] **等待用户审核批准本规划范围与 4 项默认决策（D1–D4）**。
- [ ] 获批后执行 `python3 ./.trellis/scripts/task.py start 12-05-pdf-converter-sandbox-batch3b`，按 Step 1 → Step 4 实施并完成定向验证。

---

## 有序实施清单

### Step 1：配置强校验、严格护栏与传输协议模型（R1）

1. **`app/core/config.py`**：
   - 新增并强校验 `pdf_sandbox_backend`、`pdf_sandbox_url`、`pdf_sandbox_token`、`pdf_sandbox_connect_timeout_seconds`、`pdf_sandbox_request_timeout_seconds`、`pdf_sandbox_max_request_bytes`、`pdf_sandbox_max_concurrency`。
2. **`app/core/startup_guard.py` & `.env.example`**：
   - 将 `PDF_SANDBOX_TOKEN` 纳入近生产 `change-me*` 占位符拦截；
   - 严格生产护栏在 `pdf_sandbox_backend == "remote"` 时强校验 `PDF_SANDBOX_TOKEN`（`>= 16` 字符）；
   - 脱敏启动摘要补充 `pdf_sandbox_backend` / `pdf_sandbox_url_configured` / `pdf_sandbox_token_configured`；
   - `.env.example` 完整记录 `PDF_SANDBOX_*` 与 `MD2WORD_PDF_SANDBOX_*` 注释说明。
3. **新增 `app/sandbox/__init__.py` 与 `app/sandbox/schemas.py`**：
   - 定义沙箱服务端与客户端共享的封闭 Pydantic 协议模型（`extra="forbid"`, `allow_inf_nan=False`）：健康响应、页数响应、数值列观测载荷与双 PDF 比对载荷及安全转换辅助函数。

### Step 2：独立无密沙箱服务端（`app/sandbox/pdf_server.py`，R2）

1. 实现 `PdfSandboxServerSettings`（零 `.env`、零主应用依赖）与 `create_pdf_sandbox_app()`。
2. 实现 `_require_sandbox_token`（纯 ASCII + 常量时间比对）、`_spool_request_pdf`（`Content-Length` 预检 + 流式分块限额 + `%PDF-` 与可选 SHA-256 校验）与并发信号量 `_acquire_slot()`（打满返回 `429`）。
3. 落地全部 7 个端点：
   - `GET /health/live`、`GET /health/ready`；
   - `POST /v1/pdf/page-count`；
   - `POST /v1/pdf/crop`；
   - `POST /v1/pdf/rasterize`；
   - `POST /v1/pdf/observe-value-columns`；
   - `POST /v1/pdf/compare-pages`。
4. 确保所有 Poppler 调用在独立线程与单次请求独立临时目录内执行，`finally` 彻底清理临时目录并继续复用 `poppler_runner.py` 进程级隔离。

### Step 3：远端客户端、4 处 Poppler 入口接线、探针与 Compose 编排（R3–R5）

1. **新增 `app/infrastructure/pdf_sandbox_client.py`**：
   - 实现 `RemotePdfSandboxClient`（`trust_env=False`、`allow_redirects=False`、流式上传、有界响应读取、PNG 与 JSON 二次复核、精确业务错误映射与严格失败关闭）；
   - 实现 `RemotePdfTableCropProvider`、`RemotePdfPageRasterizer` 与 `build_pdf_sandbox_client(settings)`。
2. **全量 4 处入口接线**：
   - `app/domains/files/validation.py` & `app/domains/files/service.py` & `app/composition/platform.py`；
   - `app/composition/document_pipeline.py` & `app/services/document_ir/mineru_converter.py` & `app/services/document_ir/pdf_value_column_review_flow.py`；
   - `app/domains/document_jobs/use_cases/table_value_generation.py`。
3. **健康与启动门禁适配**：
   - `app/services/health_service.py`（双模式 `pdf_crop_tools_available` + `pdf_sandbox_backend`/`pdf_sandbox_error`）；
   - `scripts/dev/run_document_worker.py`（`check_poppler_tools` 支持 `remote` 模式校验远端沙箱就绪）。
4. **生产 Compose 编排加固**：
   - `docker/prod/docker-compose.yml` 新增 `pdf-sandbox` 服务与 `pdf-sandbox-internal`（`internal: true`）网络，并将 `api`/`worker` 接入双网。

### Step 4：回归测试、规范同步与定向验证

1. **新增 `tests/test_pdf_sandbox.py`**：
   - 配置强校验与严格生产护栏（含非 ASCII/占位符 `PDF_SANDBOX_TOKEN`、非法 URL）；
   - 独立 `pdf-sandbox` ASGI 服务端单测（`TestClient`：`/health/live`、`/health/ready`、鉴权 401/非 ASCII 防 500、超限 413、并发饱和 429、真实 PDF 页数/裁切/栅格/数值列观测/双 PDF 比对、损坏 PDF 400、临时目录清理）；
   - 真实本地回环 HTTP 沙箱端到端闭环（`PDF_SANDBOX_BACKEND=remote` 驱动全部 4 处入口 + `FileUploadService` + `HealthService` + `run_document_worker.check_poppler_tools`，以 spy 断言调用方进程内**零本地 `poppler_runner` 调用**）；
   - 失败关闭测试（沙箱不可达、超时、返回损坏 PNG/超限响应/篡改 JSON 时严格报错且零本地回退）。
2. **更新既有测试与文档**：
   - `tests/test_document_worker_entrypoint.py`：新增 `pdf-sandbox` 生产 Compose 安全加固（无 `env_file`、无 `ports`、无持久卷、`internal: true` 隔离网、只读/降权/资源限额）与 `remote` 模式 Worker 门禁测试；
   - `tests/test_startup_config_guard.py`：覆盖 `PDF_SANDBOX_TOKEN` 占位符与严格护栏；
   - 同步 `.trellis/spec/backend/runtime-configuration.md`、`.trellis/spec/backend/error-handling.md` 与 `docker/README.md`。

---

## 最小有效验证矩阵

| 编号 | 覆盖范围 | 定向验证命令 |
|---|---|---|
| V1 | PDF 沙箱全链路、Poppler 隔离、裁切/观测与上传流式回归 | `.venv/bin/python -m unittest tests.test_pdf_sandbox tests.test_poppler_isolation tests.test_pdf_crop tests.test_pdf_value_column_observer tests.test_file_upload_spool` |
| V2 | Worker 入口/Compose 加固、启动护栏与数值列同包集成回归 | `.venv/bin/python -m unittest tests.test_document_worker_entrypoint tests.test_startup_config_guard tests.test_table_value_pdf_binding_poppler` |
| V3 | OpenAPI 快照不受沙箱内部路由污染、零新增依赖与仓库卫生 | `.venv/bin/python -m unittest tests.test_openapi_export tests.test_runtime_dependency_declarations` + `python3 scripts/ops/check_repository_hygiene.py --files <changed>` |

> **未本地覆盖范围（实测记录中如实注明）**：真实 Linux Docker Engine 构建 `${MD2WORD_IMAGE}` 并拉起 `docker/prod/docker-compose.yml` 实测 `pdf-sandbox-internal (internal: true)` 跨容器无外网与容器级 `prlimit` 行为（需在具备 Docker 环境的宿主机/测试机验收）。

---

## 风险文件与回退点

- **高敏感文件**：`app/sandbox/pdf_server.py`、`app/infrastructure/pdf_sandbox_client.py`、`app/domains/files/service.py`、`app/composition/document_pipeline.py`、`app/services/health_service.py`、`scripts/dev/run_document_worker.py`、`docker/prod/docker-compose.yml`。
- **应急回退**：生产环境将 `.env` 中 `PDF_SANDBOX_BACKEND` 由 `remote` 改回 `local` 并重启 `api`/`worker` 即可零重建切回现有容器内 `poppler_runner` 隔离模式。
