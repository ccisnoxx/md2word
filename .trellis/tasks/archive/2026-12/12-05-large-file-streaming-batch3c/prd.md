# 第三批 C：剩余大文件读内存流式化与零缓冲校验（PRD）

## 1. 背景与问题陈述

在第二批加固（`12-04-stability-data-config-hardening-batch2`）中，Worker 侧 3 处大文件读盘热点（`mineru_execution.py` 源 PDF 上传、`execution.py` 普通 IR 转换、`table_value_column_sources.py` 值列绑定 IR 导出）已切换为 `FileUploadService.export_file_to_path()` 的 1 MiB 分块流式导出。

全仓进一步核查 `app/` 全部 24 处 `read_file_content()` 调用后，确认 API 与 Worker 进程内仍存在 4 处大文件（256 MiB MinerU ZIP、50+ MiB 源 PDF、最终发布 DOCX）整包读入 Python 内存的高风险路径：

1. **MinerU 原始结果包人工重放校验（最高 256 MiB 整包入内存 + 二次落盘）**：
   - `app/domains/document_jobs/use_cases/table_value_generation.py` 的 `prepare_table_value_column_replay()` 仍调用 `read_table_value_mineru_result()` 将整份 ZIP 载入内存，再传给 `verify_table_value_package_origin()`，而后者随即 `zip_path.write_bytes(content)` 写回临时目录再解压，造成双倍 I/O 与最高 256 MiB 堆内存峰值。
2. **渲染占位图依赖复核（源 PDF 与占位图整包入内存后直接丢弃）**：
   - `app/domains/document_jobs/render_placeholders.py` 的 `RenderPlaceholderSource.verify_dependencies()` 调用 `_read_current_file()` 将整份源 PDF 与全部占位图读入内存，仅核验 `size_bytes` 与 `checksum_sha256` 后立即丢弃返回值。
3. **新代命令源 PDF 预校验（每次发起新代整包读入源 PDF 后立即丢弃）**：
   - `app/domains/document_jobs/use_cases/publication.py` 的 `_verify_new_generation_source()` 在 API 进程内全量读取源 PDF 字节，仅核对体积、SHA-256 及（带人工值列修正时）前 5 字节 `%PDF-` 魔数，随后立即 `del source_content`。实读确认 `verify_table_value_package_origin()` 并未传递 `source_path`/`deadline`，实际从不读取 `source.content`。
4. **发布结果下载鉴权（每次下载整包读入发布 DOCX 后立即丢弃）**：
   - `app/domains/document_jobs/use_cases/publication.py` 的 `_verify_publication_result()` 全量读取已发布的 `generated_word` DOCX 字节，仅核对体积与 SHA-256 后直接丢弃。

在多并发 API/Worker 请求下，上述整包读内存路径会触发不必要的堆内存峰值甚至容器 OOM。

## 2. 已确认范围与关键决策（方案 A）

- **D1（`PdfCropSource.content` 契约保持不动）**：`RenderPlaceholderSource.load_source()` 与 `PdfCropSource.content: bytes` 仅在真正触发 PDF 裁图、整页栅格化或表结构恢复时按需调用，且被 11 个跨层模块直接依赖；本次不修改 `PdfCropSource` 签名与下游裁图/沙箱协议，避免不必要的跨层震荡。
- **D2（一并消除 `publication.py` 两处只核验不消费热点）**：与 `render_placeholders.verify_dependencies()` 共用同一 `FileUploadService.measure_file_content()` 零缓冲流式度量原语，以极小改动同步消除 API 进程内新代源 PDF 与发布 DOCX 整包入内存。
- **D3（约束红线）**：
  - 零新增第三方依赖；
  - 零数据库 Schema / DDL 变更；
  - 不修改任何对外 REST API 路由、请求/响应 schema、错误码或 `reason_code` 契约；
  - 保留既有 `read_table_value_mineru_result()`、`verify_table_value_package_origin()` 及 `prepare_table_value_column_replay()` 对 `PdfCropSource` 的向后兼容，不破坏既有单测。

## 3. 需求明细

### R1：零缓冲流式文件度量原语（`FileUploadService.measure_file_content`）
- 在 `app/domains/files/service.py` 提供 `FileContentMeasurement(size_bytes, checksum_sha256, prefix)` 不可变数据对象与 `FileUploadService.measure_file_content(record, *, prefix_length=0) -> FileContentMeasurement`。
- 按既有 `_STREAM_CHUNK_BYTES`（1 MiB）分块流式读取本地对象与 S3 对象（优先 `iter_chunks`，兼容分块 `read(size)`，始终在 `finally` 关闭 S3 流），同步计算真实体积、`"sha256:..."` 摘要与可选受限前缀字节（`0 <= prefix_length <= _MAX_MEASURE_PREFIX_BYTES`，即 64 KiB，且拒绝 `bool`），**不写临时文件、不缓存整份正文**。
- 与 `read_file_content()` / `export_file_to_path()` 保持一致的 `deletion_claim` 拒绝语义（抛 `ApplicationError("conflict", ...)`）与缺失/越界/存储异常传播语义。
- 与 `export_file_to_path()` 共享底层分块读取逻辑，消除重复代码且不改变 `export_file_to_path()` 的符号链接拒绝与半成品清理合同。

### R2：MinerU 原始包重放校验流式化（`pdf_value_column_review_flow.py` + `table_value_generation.py`）
- 在 `app/services/document_ir/pdf_value_column_review_flow.py` 新增 `verify_table_value_package_origin_path(zip_path, source, *, raw_sha256=None, ...)`，直接从已落盘 ZIP 路径执行解压与来源核验（未显式传入 `raw_sha256` 且启用冻结页等价时，通过流式 `package_sha256(zip_path)` 计算原包哈希）；同时支持仅传入已核验的源 PDF 摘要字符串（`str`）或 `PdfCropSource`。
- 保留原 `verify_table_value_package_origin(content: bytes, source: PdfCropSource, ...)` 并委托同一内部实现，保持语义与返回值完全一致。
- 在 `app/domains/document_jobs/use_cases/table_value_generation.py` 引入显式值对象 `VerifiedPdfSource(file_id, checksum_sha256, has_pdf_header)`，使 `prepare_table_value_column_replay()` 同时兼容 `VerifiedPdfSource` 与既有 `PdfCropSource`（绝不向 `PdfCropSource.content` 塞入截断假字节）。
- `prepare_table_value_column_replay()` 改为在私有 `TemporaryDirectory(prefix="table_value_replay_zip_")` 中调用既有 `export_table_value_mineru_result_to_path()` 流式落盘并做双侧 TOCTOU + 体积 + SHA-256 核验，再调用 `verify_table_value_package_origin_path(..., raw_sha256=raw.checksum_sha256)`，不再触发整包 `read_file_content()`。

### R3：渲染占位图依赖核验零内存化（`render_placeholders.py`）
- 在 `RenderPlaceholderSource` 中拆分资产描述符核验 `_validate_asset_descriptor()`，新增 `_verify_current_file()` 与 `_verify_asset()`（底层调用 `file_service.measure_file_content(snapshot)`，保留读前/读后 `ensure_file_current()` 双侧 TOCTOU 复核与稳定错误码 `table_placeholder_integrity_failed`）。
- `verify_dependencies()` 对源 PDF 与全部占位图资产均改走零内存流式校验，保留尾部全量 `snapshots` 二次 `ensure_file_current()` 对账。
- `build_image_loader()` 继续使用 `_read_asset()` 读取实际嵌入 DOCX 所需的小图片字节；`load_source()` 保持原有 `PdfCropSource` 契约不变。

### R4：新代源 PDF 预校验与发布件下载鉴权零内存化（`publication.py`）
- `_verify_new_generation_source()` 改用 `file_upload_service.measure_file_content(source, prefix_length=5)`，核验 `size_bytes` 与 `checksum_sha256` 并返回 `(source_snapshot, has_pdf_header)`；在存在 `table_value_column_reviews` 时构造 `VerifiedPdfSource` 传入 `prepare_table_value_column_replay()`。
- `_verify_publication_result()` 改用 `file_upload_service.measure_file_content(file)` 核验发布 DOCX 的 `size_bytes` 与 `record.result_sha256`，随后保留 `check_publication_download_current()` 复核。
- 两处均保持既有全部错误映射（`not_found`、`service_unavailable`、`conflict` 及全部 `reason_code`）完全不变。

### R5：回归测试与规范同步
- 新增 `tests/test_large_file_streaming_batch3c.py`，覆盖：
  1. `FileUploadService.measure_file_content()` 本地、S3 `iter_chunks`、S3 `read(size)` 回退、受限 `prefix_length`、越界参数、`deletion_claim` 拒绝及 S3 流异常必关；
  2. `prepare_table_value_column_replay()` 流式导出与路径校验（含精确同源哈希、冻结页等价校验、篡改/非 PDF 头/TOCTOU 拒绝）且零触发 `read_file_content()`；
  3. `RenderPlaceholderSource.verify_dependencies()` 零触发 `read_file_content()`，同时捕获源 PDF / 占位图字节篡改、体积不符、缺失与 TOCTOU 漂移；
  4. `publication.py` 新代源 PDF 校验与发布件下载鉴权零触发 `read_file_content()`，并完整覆盖缺失、存储异常、内容篡改与非 PDF 头拒绝分支。
- 同步更新 `.trellis/spec/backend/database-guidelines.md`，补充第三批 C 的零缓冲流式度量与剩余热点流式化合同。

## 4. 非目标（Out of Scope）
- 不改造 `PdfCropSource.content: bytes` 及下游 Poppler/沙箱/裁图模块的二进制传输契约；
- 不改造 `preview_evidence.py`、`render_result.py` 等预览/DOCX 结构解析路径（其部分环节需实际解析 ZIP/XML 内容，不属于本次范围）；
- 不执行历史任务归档、`git push` 或创建 PR（留待实施收尾后按用户单独指令执行）。

## 5. 验收标准（AC）
- **AC1**：`FileUploadService.measure_file_content()` 在本地与模拟 S3 存储下按 1 MiB 分块流式计算精确 `(size_bytes, checksum_sha256, prefix)`，不创建临时文件，异常时关闭 S3 流，非法 `prefix_length` 与 `deletion_claim` 均显式报错。
- **AC2**：`prepare_table_value_column_replay()` 在合法与失败路径均不再对 `mineru_raw_result` 或 `source_pdf` 调用 `read_file_content()`，临时目录退出即销毁，原 `verify_table_value_package_origin()` 与 `read_table_value_mineru_result()` 保持向后兼容。
- **AC3**：`RenderPlaceholderSource.verify_dependencies()` 在核验源 PDF 与占位图依赖时不调用 `read_file_content()`，错误码与 TOCTOU 防护与改造前一致。
- **AC4**：`PublicationUseCases` 发起新代（含带/不带人工值列修正）与最终发布件下载鉴权时，不再对源 PDF 或发布 DOCX 调用 `read_file_content()`，全部错误码与 `reason_code` 与改造前一致。
- **AC5**：最小定向回归测试全部通过，变更文件仓库卫生检查 0 命中，且无新增依赖、无 DDL 变更。
