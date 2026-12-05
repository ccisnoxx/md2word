# Error Handling

## 正式翻译完整性错误

`TranslationIntegrityError` 只携带固定中文消息、稳定 `code` 和脱敏 `evidence`，没有 partial replacements。具体错误矩阵见 [翻译完整性合同](translation-integrity-validator.md)。同步 `DocumentIRTranslationError` 保留 code/evidence；Worker 在通用 ValueError 映射前识别完整性错误，批次保留专用码，主任务顶层仍为既有 `translation_failed`。Provider JSON/传输/截断保留原分类，不把完整性失败伪装成截断。

外部 Provider 的任意异常不能直接以 `str(error)` 或原异常链进入普通日志、job event 或审计；边界输出固定安全描述及允许的类型/状态/usage/hash 元数据。只替换已知 Prompt 字符串不足以保证脱敏。真实调用只记一次成功/失败审计，调用前验证失败不伪造调用；审计写失败保持可见，不能吞掉后标记成功或再次伪造一次 Provider 失败审计。

首次计划尚无 batch 时的预算错误同样保留顶层 `translation_failed`，通过既有 `stage_failed.payload.integrity` 留下专用机器码与安全摘要；没有 batch 的 binding 为 null，不创建假的调用日志或批次。普通非翻译错误与条件状态更新不改变。

批次终态、树损坏和 attempt/lease 停止原因由 [批次生命周期合同](translation-batch-lifecycle.md#4-校验与错误矩阵) 定义：叶子终败立即归 `translating/translation_failed`，不等待兄弟或改记质量 blocked；fan-in 来源/完整性问题归 `translation_validating`。条件竞争不能吞掉真实仓储异常，同代停止拒绝后须锁外幂等收口，重复消息不重复写终态事件。

The backend uses a centralized API error response shape around `ApiError`, while some legacy/specialized routers still raise `HTTPException` directly.

Evidence:

- `app/core/errors.py`
- `app/api/errors.py`
- `app/api/dependencies.py`
- `app/main.py`
- `app/domains/document_jobs/use_cases/`
- `app/domains/document_jobs/router.py`
- `app/domains/files/service.py`
- `tests/test_internal_user_management.py`
- `tests/test_fastapi_jobs_backend.py`

## Public API Error Shape

`app/api/errors.py` registers FastAPI exception handlers in `register_api_error_handlers(app)`. `app/main.py` calls that during `create_app()`.

The current error response contains:

- `detail`
- `error_code`
- `request_id`
- `trace_id`
- nested `error.code`, `error.message`, `error.status_code`, `error.request_id`, `error.trace_id`

`trace_id` is set by the HTTP middleware in `app/api/middleware.py` from `X-Trace-Id` or a generated UUID hex value.

## Application Errors

`app/core/errors.py` 定义两层错误：

- `ApplicationError(code, message, *, reason_code=None)`：应用层业务错误，只携带语义错误码（`ApplicationErrorCode` 子集）、对外消息和可选原因码，**不选择 HTTP 状态**。`APPLICATION_ERROR_HTTP_STATUS` 与 `http_status_for(error)` 是“错误码 → HTTP 状态”的唯一 owner（400 invalid_request、401 unauthorized、403 forbidden/role_forbidden/csrf_failed、404 not_found、409 conflict、422 validation_error、429 rate_limited、503 service_unavailable）；未登记的类别（`category`，缺省为 `code`）在构造时直接 `ValueError`。映射另含 `file_too_large → 413`。
- `ApiError(status_code, code, message, *, reason_code=None, headers=None)`：继承 `ApplicationError`，显式携带 HTTP 状态与可选响应头（如登录限流的 `Retry-After`），**只供 HTTP 层使用**（`app/api/`、各领域 router、`http_responses`、`quality_review_http`）；构造签名保持兼容。

`register_api_error_handlers` 把处理器注册在 `ApplicationError` 上（`ApiError` 经 MRO 命中同一处理器），状态码统一经 `http_status_for` 决定。捕获业务错误一律 `except ApplicationError`；需要状态码的地方（批量条目的 `status_code` 合同字段等）调用 `http_status_for`，不读取 `.status_code`。

`document_jobs` 应用层（use_cases、review_content、incidents、preview、recovery 等）只抛 `ApplicationError`，不构造 `ApiError`。当对外错误码比语义类别更具体时，用 `ApplicationError(code, message, category=...)`：`code` 是对外 `error_code`，HTTP 状态按 `category` 映射。jobs 域 `JobResourceSnapshotError(message, *, category, code)` 只携带语义类别与具体错误码；`use_cases/request_snapshot.py` 把它转为 `ApplicationError(exc.code, exc.message, category=exc.category)`，未经转换直接到达 API 的快照错误仍以 `resource_snapshot_error` 输出、状态按类别映射。其他领域的应用层（files、term_rules、saved_views、ops、users、terminology、acceptance 等 service 模块）同样只抛 `ApplicationError`；比类别更具体的对外错误码用 `category`（如 users 的 `user_conflict`/`last_admin_conflict` → `conflict`）。领域内自带状态的校验错误也改为语义类别：`JobResourceSnapshotError`、`FileRetentionCleanupPlanValidationError` 均携带 `category` 而非 `status_code`。Worker 失败消息对恰为 `ApplicationError` 的错误沿用历史名称 `ApiError`，保持任务 `error_message` 不变。`ApiError` 字段说明保留如下：

- HTTP status code
- stable `ApiErrorCode`
- user-facing message

Examples:

- `DocumentJobAccess.get_job()` / `get_authorized_job()` raise `ApplicationError("not_found", ...)`（经映射输出 404）。
- `DocumentJobQueries.list_jobs()` raises `invalid_request` for illegal filters and sort values.
- `FileUploadService.create_upload_authorization()` raises `service_unavailable` when S3 storage is selected without a bucket.
- `app/api/dependencies.py` raises `unauthorized`, `invalid_token`, `role_forbidden`, and `auth_unconfigured` for auth failures.

When introducing a new stable API error code, add it to the `ApiErrorCode` literal in `app/core/errors.py` and ensure tests assert it where the behavior is externally visible.

## HTTPException And Existing Helpers

新应用层行为使用 `ApplicationError`；`ApiError` 与 `HTTPException` 仅用于 HTTP 边界，现有路由仍有直接 `HTTPException`：

- `app/api/errors.py` wraps `HTTPException` into the unified error shape.
- `not_found_http_exception()` 和 `bad_request_http_exception()` 将底层异常映射为 HTTP 错误。
- Some existing routers, such as parts of `app/domains/term_rules/proposals_router.py` and `app/domains/config_workbench/router.py`, still raise `HTTPException` directly.

新增 domain/service 行为使用 `ApplicationError`，由中央类别映射选择 HTTP 状态；仅在现有路由 helper 或 FastAPI 边界模式中使用 `ApiError` / `HTTPException`。

## 正式任务与资源快照错误

正式任务状态规则由 `document_jobs` 领域维护，API 使用 `ApiError` 统一错误合同。旧 workflow/conversion 专属异常和 HTTP 映射已删除。

`JobResourceSnapshotError` 仍由正式任务资源绑定使用，只携带语义 `category` 与具体 `code`，HTTP 状态由中央类别映射决定。正式用例转为 `ApplicationError` 并保留具体 code；未经转换直接到 API 时才以 `resource_snapshot_error` 输出。不能随旧 Jobs 实现删除。

## MinerU 出站上传与结果下载边界

### 1. 范围与触发

修改 MinerU 预签名源文件上传、结果 ZIP 下载、callback URL guard 或正式客户端工厂时应用此合同。供应商 API 返回值、已入队消息和持久化 URL 均须在实际发送边界检查；入队时已验证不能代替发送前校验。

### 2. 签名与 owner

- 唯一策略：`app/clients/mineru_result_url.py::validate_mineru_result_url(full_zip_url, allowed_hosts, *, ip_resolver=None)` 与 `validate_mineru_upload_url(upload_url, allowed_hosts, *, allowed_ports=frozenset({443}), ip_resolver=None)`，策略违规抛安全 `ValueError`（含严格域名字符校验，拒绝反斜杠、通配符与 IP 字面量）；`resolve_host_ips()` 在 DNS 解析瞬断时抛独立 `MinerUDnsResolutionError`，与“不符合安全策略”清晰区分；直连模式拒绝解析到回环、RFC1918 私网、链路本地/云元数据、多播、保留及 IPv4-mapped 私网地址。
- `MinerUClient(*, api_token, result_host_allowlist, upload_host_allowlist=None, upload_trust_env=False, host_ip_resolver=None, model_version="vlm", user_token="", max_result_bytes=...)`：结果与上传白名单均由正式 `MinerUExecution.build_mineru_client()` 从 `Settings.allowed_mineru_result_hosts` / `Settings.allowed_mineru_upload_hosts` 与 `mineru_upload_trust_env` 注入；`Retry.allowed_methods` 仅允许 `{"GET"}`，禁止 `POST /file-urls/batch` 在 5xx 时静默自动重试。
- `upload_files_batch(...)`：前置静态检查全部 `file_urls`，再由独立 `_MinerUUploadSession`（默认 `trust_env=False`、不复制 API `Authorization`/`token`/`Content-Type`/Cookie、固定 `allow_redirects=False`）逐文件 PUT，直连模式下发送前校验解析 IP 非私网；任何 3xx 或校验失败均抛脱敏 `MinerUError`。
- `download_result_zip(result_url: str, output_path: Path) -> Path`：先检查初始 URL，再由下载专用 Session（`_MinerUResultSession`）在公开 `send` 边界检查每个实际请求（直连时同时校验解析 IP 非私网；经正向代理发出时跳过本地 DNS 校验）。

### 3. 合同

结果下载仅允许 HTTPS，host 精确或点分隔子域命中非空名单，拒绝 IP 字面量、URL userinfo 和无效端口；合法端口（如 `8443`）、签名 query 保持。复用 Requests 的重定向和跳转上限，不在下载后才检查最终 response，不因越界自动放宽名单或回退旧下载器。

上传仅允许 HTTPS + 443 端口 + 独立上传白名单，拒绝任何 3xx 重定向与 IP 字面量；默认 `trust_env=False`（仅在显式开启 `MINERU_UPLOAD_TRUST_ENV=true` 时读取环境代理）。下载 Session 不复制 API Session 的 Authorization、token、auth 或 cookie；保持标准 TLS 验证与代理/CA 环境设置。标准 `trust_env`/netrc 行为不变，不能把 API 凭据隔离解释为禁用所有环境凭据。

最终 200 后才创建/打开输出；非法初始 URL、越界跳转和非 200 不得截断已有文件。流读取开始后的失败沿用既有临时目录/Artifact 生命周期，不能登记部分 ZIP。Session 和已持有响应须释放；不新增无限重试。

### 4. 校验与错误矩阵

| 场景 | 结果 |
|---|---|
| callback 初始 URL 非法 | 安全 ValueError → HTTP 400，不入队。 |
| 下载策略、Requests 传输/解析/流读取或跳转上限失败 | 安全 MinerUError，抑制原始异常链；违规目标零请求。 |
| 最终非 200 | MinerUError，可保留状态码，不含完整 URL/上游异常。 |
| 正式 Worker 下载失败 | parsing/mineru_failed；不登记成功原始 ZIP。 |
| 本地文件 OSError | 保持原错误类别，不包装为供应商错误。 |

应用主动记录的下载日志、外抛错误及格式化异常链不得包含原始 URL、Location、query、userinfo 或上游异常 repr。此合同不声明依赖库 DEBUG/代理日志已全面脱敏。

### 5. 正常、基线与拒绝案例

- 正常：名单内源站经相对 Location 或名单内 CDN HTTPS 跳转，最终 200 字节完整写入；结果 ZIP 大小受 `Settings.mineru_result_max_bytes`（默认 256 MiB）硬上限约束，在 `Content-Length` 预检与流式分块下载双边界强制中止并清理半成品，Worker 经 `source_path` 流式登记，不整包 `read_bytes()` 进内存。
- 回调验签与字段绑定：`app/api/mineru_callback_guards.py` 在存在签名 `content` 时严格从已验签的 `content` 提取 `batch_id`/`data_id`/`state`/`full_zip_url`/`data`/`uid`，并拒绝外层与签名载荷冲突或夹带的未签名字段（HTTP 400）。
- PDF 页数读取：`app/domains/files/validation.py::read_pdf_page_count` 改由 Poppler `pdfinfo` 读取真实页数，不再依赖 `/Type /Page` 正则扫描；损坏/加密/0 页 PDF 按 HTTP 400 `invalid_request` 失败关闭，`pdfinfo` 不可用时返回 HTTP 503 `service_unavailable`。
- 定向验证：`tests.test_input_resource_boundaries`。
- 基线：无跳转结果仍按原分块方式下载，状态/CAS/checksum/ZIP 校验不变。
- 拒绝：合法首跳返回名单外 Location，先前合法请求可以发生，但违规目标收到零次请求，文件和状态不能伪装成功。

### 6. 定向验证

`tests.test_mineru_download_boundary` 保留真实客户端和 Requests 重定向流程，只替换网络发送端；检查请求目标、字节、资源关闭、错误/日志脱敏、正式客户端工厂及轮询/回调入口。保留既有 callback checksum、入队、去重与取消回归；不运行整个大型 backend 测试模块或发布聚合脚本。

### 7. 错误与正确做法

错误：入口校验一次后调用无保护的 requests.get，或下载完成后检查 response.url；越界请求已经发出。

正确：初始 URL 预检，并在实际 Session.send 前调用同一策略；校验通过才交给 Requests 发送，合法跳转沿用库流程。

## DocumentJob 转换失败定位投影

- 唯一读侧 owner 为 `app/domains/document_jobs/failure_diagnostic.py::project_failure_diagnostic`；沿用当前代（`payload.retry_count == job.retry_count`）最新、带受支持证据的 `stage_failed` 事件选择。优先消费有效 MinerU 致命报告（`can_convert=false` 且有 `first_fatal.code`）；不能形成验证诊断时消费同一事件的已脱敏 `failure_context`，两者均不可用才为 `null`。缺代数的历史事件不猜，不能从另一代借定位。
- 页码对外 1 起始；`first_fatal` 无 `page_index` 时 `scope=document`、`page_number=null`，不得伪造第 1 页。`details_truncated=true` 时受影响页列表可能不完整，UI 必须提示。
- 仅 `GET /document-jobs/{id}` 与异常中心诊断接口填充；列表等共用 `DocumentJobResponse` 的接口恒为 `null`，不做逐行事件查询。前端只消费该投影，不解析事件 payload。
- `error_code`/`failed_stage` 合同不变。异常中心分类中失败任务的明确错误码优先于关键词：`mineru_failed`/`document_ir_failed`/`render_failed` → `conversion_failed`，`translation_failed`/`translation_fan_in_mismatch` → `translation_failed`（历史 `ir_converting + translation_failed` 仍为翻译失败）。
- 测试：`tests/test_document_job_failure_diagnostic.py`（含真实 eager Worker 页级与文档级失败）。
- 渲染来源与可恢复异常白名单（P0-6 / P1-02 / P1-03 / P2-05）：`app/services/renderer/errors.py` 是受控可恢复渲染异常的唯一 owner，定义 `RecoverableRenderError`、`TableRenderError`（携带可选 `block_index`）、`ImageRenderError`（原因码含 `image_decode_failed`、`image_render_unfit`、`image_budget_exceeded`）、`RecoverableFormulaError` 以及严格降级白名单 `RECOVERABLE_OBJECT_RENDER_ERRORS`（仅包含 `TableRenderError`、`TableBuildError`、`ImageRenderError`、`RecoverableFormulaError` 与 `docx.image.exceptions` 的 `InvalidImageStreamError`/`UnexpectedEndOfFileError`/`UnrecognizedImageError`）与 `RECOVERABLE_PAGE_RENDER_ERRORS`（包含 `RecoverableRenderError` 与上述白名单）。`image_renderer.py` 在图像解码前强校验源资产 `checksum_sha256`，不一致时抛 `DocumentIntegrityError`（`ir_docx_integrity:image_checksum_mismatch`）而非普通 `ValueError`；单图头检超像素/宽高/解码内存预算（含硬解压炸弹红线）时在 `preflight_single_column_render_objects` 与 `image_renderer.py` 分别收敛或抛受控 `ImageRenderError("image_budget_exceeded")`；整份 DOCX 累计嵌入媒体字节（含正文图、占位图、页眉 Logo）超过 `docx_max_media_bytes` 时抛 `DocumentIntegrityError`（`ir_docx_integrity:docx_media_budget_exceeded`）失败关闭；目标宽高非正时抛 `ImageRenderError("image_render_unfit")`；入库阶段（`artifact_validator.py`）超硬解压炸弹红线在 `load()` 前直接以 `invalid_image_asset`（`reason="image_decompression_bomb"`）拒收，超软预算合法大图等比缩放后记非阻断 warning `image_asset_downscaled`。`native_table_renderer.py` 仅将单元格 XML 字符非法等局部 `ValueError` 转为 `TableRenderError` 且绝不吞并 `DocumentIntegrityError` 或程序缺陷。`word_renderer.DocumentIRWordRenderer._dispatch_operation` 与 `render_preparation.prepare_render` 捕获异常后只用 `app/services/failure_context.py::attach_failure_context` 挂载脱敏定位（序号、类型、分节、块 ID、源页索引、逻辑表格单元）并原样重抛，不改变异常类型与失败分类；对 `operation.kind == "logical_table"`，若写期异常携带有效 `TableRenderError.block_index` 或 `_md2word_failing_block_index`，精确收敛至该出错片段块及其真实源页。`WordRenderExecution._degrade_render_failure_object` 与 `_degrade_render_failure_page` 均只对各自白名单异常触发降级：任何 `AttributeError`/`TypeError`/`IndexError`/`KeyError`/`AssertionError`/`ZeroDivisionError`、裸 `RuntimeError`、裸 `ValueError` 及既有不可降级异常（`DocumentIntegrityError`/`TablePlaceholderError`/`ApplicationError`/`OSError`/`MinerUError`/`SoftTimeLimitExceeded`）必须立即失败关闭（内部缺陷落 `error_code="document_job_unexpected_error"` 并保留脱敏 `failure_context`），绝不掩盖为 `missing_notice`、`editable_transcript` 或整页图像。在单栏策略族（`strict_single_column/v1` / `single_column_flow/v1`）且 `render_degradation_max_attempts > 0`、非 `legacy_value_column_replay` 时，正式写入前先经 `render_preparation.preflight_single_column_render_objects` 单遍只读预检批量单跳降级全部独立可恢复坏表/坏图（跳过 `image_loader` 返回 `None` 的缺失字节以坚守 V7 失败关闭）；写期逃逸对象降级受动态上限封顶 `render_object_degradation_max_rounds`（默认 `32`，与 `review_content.py::MAX_DEGRADATION_CHAIN_HOPS=32` 对齐）与总耗时预算 `render_degradation_time_budget_seconds`（默认 `120.0` 秒）约束，仅无法对象级兜底时才在非翻译旧策略下按 `render_degradation_max_attempts` 尝试整页降级；`render_plan` 的合同错误转 `DocumentIntegrityError` 后上下文挂在新异常上，仍不降级。`app/domains/document_jobs/_failure_policy.py::worker_failure_evidence` 以“固定错误码 → 完整性首个阻断码 → 异常类型名”取原因码写入 `failure_context`，`render_event_summary._safe_failure_context` 逐字段白名单过滤（含新增可恢复原因码注册于 `FAILURE_REASON_CODES`，不收异常正文）；含 `failure_context` 的 payload 同样附 `retry_count`。投影来源为 `render_operation`，新增 `block_ids`、`operation_kind`、`source_page_count`、`page_count_basis`（MinerU 验证来源取 `inventory.raw_page_count`，依据固定 `content_blocks`，0 视为未知）；无源页的操作为 `scope=document`。测试：`tests/test_render_failure_context.py`、`tests/test_object_level_local_fallback.py`、`tests/test_multifragment_table_local_fallback.py`、`tests/test_render_preflight_and_allowlist.py`、`tests/test_image_caption_and_budget.py`、`tests/test_table_editable_transcript_fallback.py`。
- 对象级局部兜底、`editable_transcript` 与 `missing_notice` 分层边界（单栏策略族 `strict_single_column/v1` / `single_column_flow/v1`）：坏表无参考图/无法 PDF 裁图、正文图片缺失且无法 PDF 裁图、渲染预检或写期白名单可恢复单表/单图异常、或同组多片段逻辑表白名单可恢复渲染异常时，表格若可确定提取可读文本行则优先落 `editable_transcript`（写 `block.text` + `editable_table_transcript=True` + `TableStructureReview(preserved_as="editable_transcript")` + `table_editable_transcript_fallback` blocker），空表或坏图则落 `missing_notice`（`table_missing_source_notice` / `image_missing_source_notice` blocker）；均经 `DocumentIRMetadata.missing_asset_notices` 显式登记，以可见中文提示（与逐行可编辑转录）保留位置及全部题注/附注，任务可产出内部可编辑草稿（`status="succeeded"`、`delivery_status="internal_draft"`），同时 `base_quality` 强制累加 `blocker_count` 锁定 `quality_status="blocked"` 阻断正式发布。任何未在 `missing_asset_notices` 登记的缺图、缺表、缺段、篡改或伪造标记继续按 `DocumentIntegrityError` / `ValueError` 失败关闭，不放行草稿。
- 翻译模式对象级降级后的复核内容一致性（`app/domains/document_jobs/review_content.py`）：翻译任务发生渲染期对象级降级清空 `block.html` 后，`/review/blocks` 与 `/review/blocks/{block_id}` 沿 `degraded_from_document_ir_file_id` 链（支持多跳、环检测与跳数上限 `32`，链上所有文件并入 `observed`/`live_files` 接受 `snapshot_id` 与读尾 TOCTOU 复核）追溯并核验同任务/同源/同代/同批次日志的降级前根译文 IR；通过严格白名单差异核验（仅允许已登记 `missing_asset_notices` 对应的表块 `html -> None` + 可选确定性 `editable_table_transcript` 转录写入 `block.text` / 图块 `asset_ref -> None` 与关联逻辑表组/占位/资产清理，覆盖已有空续片 owner 去重场景）后，以根译文 IR 校验 `source_units == target_units` 与 AI 日志 `restored_sha256` 并投影 `target` 侧译文，同时沿用最终 IR 投影实际渲染态并仅对降级场景输出 `content_snapshot.degraded_target_source_ir_file_id` 与降级块 `render_degradation="missing_notice" | "editable_transcript"`；任何环链、跨代/跨任务或非降级块篡改继续返回 `409` / 越权 `403` 失败关闭。测试：`tests/test_multifragment_table_local_fallback.py`、`tests/test_render_preflight_and_allowlist.py`、`tests/test_table_editable_transcript_fallback.py`。
- 大文档复核直达定位、有界索引缓存与超限局部降级（P1-06 / P2-07 / P2-08，`review_manifest.py`、`review_content.py`、`preview_evidence.py`、`quality_review_projection.py`）：
  - `GET /review/blocks/locate` 未命中目标块/表/页时返回 `404`（`reason_code="review_block_not_found"`），不猜测或静默回退到首块；
  - `ReviewManifestCache` 以强复合键（`job_id`、代次、模式、源/终 IR 文件 ID+SHA-256、结果文件 ID+SHA-256、批次身份摘要、预览运行 ID/修订/尝试、降级链摘要）缓存只读索引，每次命中前仍强制执行租户权限校验与 `live_files` 实时状态/过期及本地 `os.stat` 指纹 TOCTOU 复核，任何文件变更即时失效；
  - `/review/blocks*` 读路径调用 `read_current_preview_evidence(..., verify_page_images=False)` 仅免去全量预览 PNG 逐张哈希读盘，保留 manifest/`page_mapping`/`preview.pdf` 强校验；`/preview/pages/{n}` 与发布质量门禁维持 `verify_page_images=True`；
  - 单张超大表 `Part(kind="table")` 序列化超 `256 KiB` 时经 `_compact_table_part()` 自动两级瘦身（省略 `outputs[*].rows`、必要时截断前 50 条发现）并标记 `detail_truncated=True`，防止单表触发 `409 review_content_limit_exceeded`；累计 `ai_call_log` 超过 `MAX_LOG_TOTAL_BYTES`（`64 MiB`）时仅将 `content_snapshot.translation` 局部降级为 `unavailable / review_content_limit_exceeded`，不清空源文/译文/表格/预览；
  - 非阻断受控翻译告警码 `translation_oversized_item_preserved_source` 与 `table_context_unavailable` 统一注册于 `render_event_summary.FIXED_FLAGS` 并在 `base_quality` 记为 `warning`（不阻断内部草稿与正常审批）。测试：`tests/test_large_doc_review_locate_and_limits.py`、`tests/test_quality_review_pagination_and_semantics_state.py`。
- Worker 失败消息：`app/domains/document_jobs/_failure_policy.py` 是失败分类、消息和证据的唯一 owner；`worker_failure_message` 构造安全消息，`stage_attempt_failure` 与 `render_failure` 分别拥有普通阶段与渲染路径的最终错误覆盖规则。只有消息由固定码构造的类型（`SAFE_MESSAGE_ERRORS`：MinerU 验证、表格占位/渲染/构建/证据/验证、`RecoverableRenderError`、翻译完整性）保留原消息；`DocumentIRTranslationError` 只输出 `翻译处理失败：{code}。`；完整性、MinerU 外部调用、OSError 维持固定文案；其余异常输出 `Worker 执行失败（{异常类型名}），详见事件 trace_id。`，不记录异常原文。翻译流程中直接写 `error_message` 的位置同样经该函数。测试：`tests/test_worker_failure_message.py`。


### 表格占位失败诊断合同

#### 1. 范围与触发

修改 `prepare_placeholders`、失败上下文脱敏、诊断投影或前端失败摘要时适用。解决转换阶段的真实占位失败只有错误码、源片段页码未进入事件，以及通过的验证报告遮蔽随后失败的问题。

#### 2. 签名与所有权

- `app/services/failure_context.py` 统一拥有 `FAILURE_CONTEXT_ATTRIBUTE` 和 `attach_failure_context(error: BaseException, **context)`；仅首次附加，保留更内层位置，不包装异常。IR 转换层不得反向导入 Word renderer 获取此函数。
- `prepare_placeholders(...)` 在真实来源片段操作处补上下文后原样抛出 `TablePlaceholderError`；`worker_failure_evidence` 仍是安全事件证据的唯一 owner。
- `DocumentJobFailureDiagnosticResponse.source` 为 `mineru_validation | render_operation | table_placeholder`。端点与原字段不变；前端类型和 OpenAPI 快照同步来源枚举。

#### 3. 字段与行为合同

- 新操作类型固定为 `table_placeholder`，保留已有四类受控原因码：`table_placeholder_geometry_invalid`、`table_placeholder_crop_failed`、`table_placeholder_integrity_failed`、`table_placeholder_source_unavailable`。
- 片段上下文的 `source_page_index` 取可信 `fragment.source_span.page_index`；不能以逻辑表格 owner 的首页代替后续片段页。`block_ids` 可记录 owner 标识，但不决定页码。
- 全局数量/累计预算及源文件整体身份校验错误为文档范围；内层文档范围上下文也不能被外层片段补定位覆盖。没有可靠源页时不填 0。
- 页数复用 `integrity.build_page_counts`，仅公开 `source_page_count/page_count_basis`，不声明已成功页数。`content_blocks` 仍只代表页数下限。
- 新上下文仍经过 `_safe_failure_context` 逐字段白名单：只增加固定操作值，不放宽现有 ID、页索引、原因码验证，不公开正文、HTML、bbox、URL、文件路径或任意异常正文。
- 操作诊断每次只证明当前停止的首个失败：已知页 `fatal_count=1`、`affected_page_numbers=[page_number]`；文档范围 `page_number=null`、受影响页为空。旧缺证据记录不回填，非致命表格告警不能替代实际失败位置。

#### 4. 诊断选择矩阵

| 同一当前代失败事件证据 | 结果 |
|---|---|
| 有效 MinerU 致命报告 | 保持 `mineru_validation` 的原位置与多页诊断 |
| 验证报告通过或无法形成诊断，且有有效占位上下文 | `table_placeholder`，按真实片段索引 +1 显示源 PDF 页 |
| 同上，操作是既有渲染操作 | `render_operation`，保留原定位语义 |
| 有文档范围占位上下文 | 原因可读，明确无法定位单页 |
| 无有效当前代证据 | `null`，UI 明确未记录失败页码 |

#### 5. 正常、缺省与禁止案例

正常：合并表格首页为第 2 页，第 5 页片段裁切失败，诊断显示第 5 页。缺省：历史任务只有通过的验证报告，继续返回 null。禁止：把 `empty_table_html` 非致命告警页当作几何失败页，或因增加定位而触发新的重试/降级策略。

#### 6. 必要测试

- `tests/test_table_placeholder_failure_context.py`：真实 converter→eager Worker→事件→详情/异常 API；跨页后续片段、页 0、全局预算/源身份失败。
- 正常占位路径复用 `tests/test_image_normalization_pipeline.py` 的表格参考图用例及 `tests/test_document_ir_mineru_converter_layout.py` 的续表占位用例；直接受影响的降级回归由 `tests/test_page_degradation.py`、`tests/test_render_page_degradation.py` 覆盖。
- `tests/test_document_job_failure_diagnostic.py`、`tests/test_worker_failure_policy.py`、`tests/test_render_failure_context.py`：报告与操作证据并存、旧代隔离、字段脱敏、原渲染诊断和异常类型不变。
- 前端 `failureDiagnostic.test.ts` 和 `JobOverviewPanel.test.ts`：新来源的中文原因、一基源页和块/操作技术信息；旧 null 回退不变。API 枚举变更后导出并比对 OpenAPI 快照。

#### 7. 错误与正确做法

错误：看到 `mineru_validation.can_convert=true` 就直接返回 null，或者为跨页表格取 owner 页作为失败页。

正确：无有效验证诊断时继续消费同一事件的操作上下文；在片段实际失败处保留其 source_span 页索引，按既有白名单过滤后仅在读侧转为一基页码。

## Scenario: DocumentIR Translation Provider Failures

### 1. Scope / Trigger

- Trigger: changing `app/domains/translation/document_ir_translator.py`, `app/domains/translation/provider.py`, `app/domains/translation/audit.py`, or document job `ir_converting` / `translating` / `translation_validating` behavior.
- DocumentIR translation is a provider boundary: raw DocumentIR text is transformed into provider JSON, provider JSON is parsed back into replacements, and failures must become job diagnostics instead of partial translated documents.

### 2. Signatures

- `DocumentIRTranslationService(provider, max_items_per_request=300, max_chars_per_request=8000)`
- `TranslationProvider.translate(TranslationProviderRequest) -> TranslationProviderResult`
- `TranslationCallAuditRecorder.record_success(...)` and `record_failure(...)` may be called once per provider batch.

### 3. Contracts

- Each provider request contains only one bounded batch of `TranslationTextItem` values.
- Returned `items` must match the request item IDs in the same order.
- One `ai_call_log` document file is written per provider call; if full-text debug is enabled, one `ai_debug_archive` is written per provider call.
- `DocumentJobExecutionService` keeps compatibility fields `ai_call_log_file_id` / `debug_archive_file_id` and also records plural `ai_call_log_file_ids` / `debug_archive_file_ids` in translation metadata and stage payloads.

### 4. Validation & Error Matrix

- Provider raises, returns invalid JSON, missing `items`, empty item text, or mismatched item IDs -> raise `DocumentIRTranslationError`.
- `app/domains/document_jobs/_failure_policy.py::classify_worker_failure()` 将 Provider/单批次翻译失败映射为 `error_code="translation_failed"`、`failed_stage="translating"`；全量合并/回填失败定位 `translation_validating`，missing/extra ID 保留 `translation_fan_in_mismatch`，文件/存储错误保留 `oss_failed`。历史 `ir_converting` 诊断仍可读取；阶段与恢复的唯一合同见 [DocumentJob 模式与阶段合同](./document-job-mode-contract.md#8-执行阶段与恢复合同con-102)。
- Already written call logs are still recorded as job events, but translated text replacements are applied only after all batches validate.

### 5. Good/Base/Bad Cases

- Good: 1500+ text fragments are split into multiple provider calls; all batches validate; DocumentIR is saved once with complete replacements.
- Base: a small document fits one batch and still produces the historical single `ai_call_log`.
- Bad: sending the full document as one provider request can produce malformed provider JSON and user-visible `translation_failed`.

### 6. Tests Required

- Unit: `tests.test_document_ir_translation` must assert batch sizes, request order, trace `batch_id`, and final replacement order.
- API/domain: `tests.test_fastapi_jobs_backend` must cover successful batched audit artifacts, provider failure audit logs, and retry after translation failure.

### 7. Wrong vs Correct

#### Wrong

```python
request = TranslationProviderRequest(items=tuple(all_document_items), ...)
provider.translate(request)
```

#### Correct

```python
targets, items, batches = self.build_translation_plan(
    document_ir, max_pages_per_batch=max_pages_per_batch,
    max_chars_per_batch=self.max_chars_per_request,
    batch_id_prefix="document_ir_provider_request",
)
items_by_id = {item.id: item for item in items}
for batch in batches:
    batch_items = [items_by_id[item_id] for item_id in batch.item_ids]
    prepared = self.build_provider_request(..., items=batch_items)
    result = provider.translate(prepared.request)
    validated = self.validator.validate(prepared.source_items, prepared.encoded_batch, result)
    replacements.update(validated.replacements)
# 所有批次成功后才回填；不能在循环内 apply。
```

## Validation Boundaries

Request schema validation is handled by FastAPI/Pydantic. `RequestValidationError` is mapped to HTTP 422 and `error_code="validation_error"`.

Business validation belongs in services and should raise `ApplicationError`; `ApiError` is reserved for the HTTP layer. Examples include:

- File upload metadata/content validation in `app/domains/files/service.py` and `app/domains/files/validation.py`.
- Document job visibility, state, retry, cancel, delete, and download validation in `app/domains/document_jobs/use_cases/`（可见性在 `access.py`，动作禁用原因在 `read_model.py`，命令校验在各用例模块）。
- Auth and role checks in `app/api/dependencies.py`.

Pydantic model validators are used for record invariants. `DocumentJobRecord._validate_state()` rejects invalid status/stage combinations.

## Bulk And Partial Failure Behavior

Some bulk endpoints intentionally catch `ApplicationError` per item (deriving each item's `status_code` via `http_status_for`) and return item-level failures instead of failing the whole request. `app/domains/document_jobs/router.py` does this for bulk retry/archive/cancel.

Only use this pattern when the API response schema explicitly represents per-item success/failure. Otherwise let `ApplicationError`/`ApiError` propagate to the registered handler.

## Unexpected Exceptions

The HTTP middleware in `app/api/middleware.py` logs unexpected exceptions on the `system` logger with trace, method, path, and duration, then re-raises. 正式阶段失败由 `document_jobs` execution 与 `_failure_policy.py` 更新任务、追加事件并记录脱敏业务错误。

Do not add broad silent `except Exception` blocks that hide errors. If an exception is caught, either convert it to a stable `ApiError`/workflow transition or preserve it in stage/job diagnostic state.

## DocumentJob 结果登记竞争与真实错误

- first-valid-receipt选定/完成的当前代、最终IR或receipt条件不符，是正常竞争失效：返回最新权威任务，不伪造oss_failed或成功事件。
- receipt前候选的迟到异常按本次实际阶段定位，并原子要求槽位仍空；不能重新读取另一调用的current.stage后将其流程标failed。receipt后收尾错误必须匹配选定file ID。
- 阶段 helper 成功 CAS 推进后，关键事件在 MySQL/SQLite 同一短事务内经 `SAVEPOINT sp_job_events` 原子写入（File 后端在 `job.lock` 内异常隔离追加）；所有外围/非事务 `record_event()`（含执行、预览、恢复与用例层复核事件）统一隔离写入异常，输出脱敏 `system` 错误日志、递增 `JobEventFailureTracker` 并返回 `bool`，**严禁因 `job_events` 故障把已提交的业务阶段、成品、复核状态或兜底失败反杀为 `failed` 或 HTTP 500**（`recovery.execute_replay()` 仅在事件写入返回 `True` 时递增 `recovery_events_written`）。定向证据见 `tests/test_document_job_event_consistency.py`、`tests/test_document_job_execution_stages.py` 与 `tests/test_document_job_delivery_state_api.py`。
- 阶段推进或条件失败收尾可以返回另一调用的权威新代记录。batch 调用者在阶段 helper 返回后、claim 之前，必须同时复查 `job.retry_count == batch.job_retry_count == batch.generation`，再检查状态/阶段；不能把新代任务快照用于旧代 Provider 或审计。该局部复查不承诺消除所有外部调用期间的并发换代，既有返回后 generation 保护仍须保留。
- 对象写入、legacy完整性/checksum、候选descriptor冲突、到期/删除后的物化错误按uploading/oss_failed失败关闭，保留receipt/候选及审计，不换同代结果以掩盖损坏。
- 真正任务timeout仍使用document_job_timeout；取消或超时先赢时，后续结果完成不得复活终态。retry提交发现状态/代数已变继续返回既有409 conflict。
- 具体流程和局部原子持久化保证分别由document-job-mode-contract.md §8、database-guidelines.md的DocumentJob结果登记章节定义；本节不复制结果状态机。

## CON-103/104 交付错误

复核批准必须满足成功任务、当前主 DOCX 和非阻断质量，并在同任务锁内比较 generation/result ID；不授予发布权限。`published` 记录在文件副作用前拒绝删除或内容变更。下载拒绝的 `ApiError` 可通过 keyword-only `reason_code` 透传到嵌套 `error.reason_code`，保留既有 HTTP、`error_code`、`detail` 和权限边界；未明确原因的错误不补空字段。下载动作与签发接口共用 metadata guard，真实存储/审计错误继续显式传播。

## 删除部分失败、取消协作中止与启动恢复异常脱敏（第四批 P1-07 / P2-11 / P2-12）

- **任务删除部分失败**：`DocumentJobLifecycleCommands.delete_job` 捕获物理删除逐项失败或分块中途异常后，必须落盘 `deletion_state="delete_failed"`（保持 `deleted_at=None`）并记录 `job_delete_failed` 事件；HTTP 返回 `200` 与脱敏 `error_code`（绝不泄露底层路径、凭据或原始异常正文），允许 Admin 复用原 `delete-preview` → `delete` 接口断点续删。
- **取消协作中止异常**：`MinerUDownloadCanceledError`（流式下载分块间触发并立即 `unlink` 临时文件）与 `TranslationCanceledError`（超长单单元分片间触发并立即停止后续 Provider 调用）均为预期协作中止信号，执行层捕获后按正常取消收敛并调用 `DocumentJobLifecycle.settle_cancellation_if_ready` 推进 `cancellation_settlement.state="settled"`，绝不能记为 `mineru_failed` 或 `translation_failed`。
- **启动恢复失败脱敏**：`DocumentJobRecoveryService.run_startup_recovery` 顶层异常仅提取 `type(exc).__name__` 记入 `StartupRecoverySnapshot.error_code`，不得将数据库连接串、密钥或原始堆栈写入 `/health/ready` 与 `/health/ops-alerts`。
- **认证、下载令牌与回调非 ASCII 输入防 500 合同（第二批 R4）**：`app/services/auth/service.py::_decode_jwt()`、`app/domains/document_jobs/use_cases/download_tokens.py`、`app/domains/files/cleanup_history.py` 与 `app/api/mineru_callback_guards.py::_verify_mineru_callback_checksum()` 均前置纯 ASCII 校验并采用字节级常量时间比较，严格拦截非 ASCII 字符及 JSON 孤立代理码位（如 `\ud800`）与 `bool` 类型伪装，稳定返回 `401 invalid_token` / `403` / 计划签名不匹配业务错误，绝不触发 `UnicodeEncodeError`/`TypeError` 导致 HTTP 500。测试：`tests/test_jwt_and_callback_hardening.py`。
- **Cookie 会话 CSRF 拦截与刷新失败清 Cookie 合同（第三批 A）**：`app/api/cookie_auth.py::verify_cookie_csrf()` 在 Cookie 态写请求（及 `/api/v1/auth/refresh`、Cookie 态 `/api/v1/auth/logout`）上强制校验纯 ASCII `16..256` 字符的 Double-Submit 令牌（字节级常量时间比对）与 `Origin`/`Referer` 同源或 `cors_origins` 白名单（拒绝 `"null"` 来源；仅当直连 peer 命中 `AUTH_LOGIN_TRUSTED_PROXIES` 时采信首跳 `X-Forwarded-Proto` 推导同源协议），失败统一返回 HTTP `403` 与 `error_code="csrf_failed"`，不触发 `UnicodeEncodeError` 500。Access Cookie 过期或浏览器仅残留 CSRF Cookie 命中管理/治理接口（未携带共享密钥）时统一返回 `401`（`token_expired`/`unauthorized`）触发前端静默刷新，不回落共享 Token 的 `403`/`503` 分支。`POST /api/v1/auth/refresh` 遇到 Refresh Cookie 缺失、过期、被改密/禁用吊销或误用 Access JWT 时，统一以 `api_error_response` 返回 `401`（`unauthorized`/`token_expired`/`invalid_token`）并附带 3 条清除认证 Cookie 的 `Set-Cookie` 响应头，避免前端陷入无效刷新循环。测试：`tests/test_cookie_auth_and_csrf.py`。
- **独立 PDF 沙箱封闭协议与严格失败关闭合同（第三批 B）**：`app/sandbox/pdf_server.py` 仅暴露 5 个强类型 Poppler 操作端点（`/v1/pdf/page-count`、`/v1/pdf/crop`、`/v1/pdf/rasterize`、`/v1/pdf/observe-value-columns`、`/v1/pdf/compare-pages`，其中双 PDF 比对采用单遍二进制流式帧 `X-Source-Size-Bytes` 零 multipart 二次落盘，裁切/栅格采用 `crop_path`/`rasterize_path` 零堆内存与二次 `/tmp` 复制），前置校验纯 ASCII `X-Pdf-Sandbox-Token`（阻断 `change-me*` 与非 ASCII 防 500）、`Content-Length` 与流式分块字节硬上限（超限返 `413`）、磁盘 `OSError` 脱敏转 `503` 及并发信号量（饱和返 `429`）；`app/infrastructure/pdf_sandbox_client.py::RemotePdfSandboxClient` 强制 `trust_env=False`、`allow_redirects=False`、有界响应读取、强制 `X-Output-Sha256` 与裁切像素尺寸复核及封闭 Pydantic JSON 校验（完整保留 `pdf_text_unavailable` 等白名单原因码与 `RemotePdfPageRasterizer.DPI=144`）。开启 `PDF_SANDBOX_BACKEND=remote` 后，全部 4 处 Poppler 调用方遇沙箱不可达、鉴权失败、超时、损坏 PNG 或畸形 JSON 必须按既有业务异常失败关闭，绝不静默回退至 `api`/`worker` 本地执行 Poppler。测试：`tests/test_pdf_sandbox.py`。
- **HTTP 边缘错误边界、请求体上限与敏感入参防回显合同（第四批 A）**：`app/api/middleware.py` 对入站 `X-Trace-Id` 执行 `^[A-Za-z0-9._-]{1,64}$` 白名单校验（非法值替换为安全随机 hex），为全站响应统一补设 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy`、`Permissions-Policy` 及非文档路径 `Content-Security-Policy`；纯 ASGI `RequestBodyLimitMiddleware` 同时在 `Content-Length` 预检与 `Transfer-Encoding: chunked` 流式读取阶段按路径限额拦截超限请求并输出统一 `413 file_too_large` JSON（合法 `PUT /api/v1/files/{id}/content` 沿用路由流式守卫），非法 `Content-Length` 返回 `400 invalid_request`；`POST /api/v1/mineru-callbacks/result` 捕获畸形 JSON 返回 `400 invalid_request`。`app/api/errors.py` 全站 422 响应统一剔除 `"input"` 字段防止密码/密钥回显，`not_found_http_exception()` 过滤宿主机绝对路径形态文本，全局 `Exception` 处理器对未捕获异常返回脱敏 `500 internal_error` JSON 并确保携带合法 `X-Trace-Id` 与安全头。测试：`tests/test_edge_auth_and_http_security_batch4a.py`。
