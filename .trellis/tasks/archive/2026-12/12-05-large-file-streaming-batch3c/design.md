# 第三批 C：剩余大文件读内存流式化与零缓冲校验（技术设计）

## 1. 总体设计与模块影响矩阵

本批次采用“**单一流式度量原语 + 复用既有流式导出原语 + 显式不变量值对象**”的最小侵入方案：

| 模块文件 | 核心变更 | 消除的内存峰值 | 兼容性与边界 |
| :--- | :--- | :--- | :--- |
| `app/domains/files/service.py` | 新增 `FileContentMeasurement` 与 `measure_file_content(record, *, prefix_length=0)`；抽共享私有分块读取上下文 `_open_file_chunk_stream()` 供 `export_file_to_path` 与 `measure_file_content` 复用 | 零落盘、恒定 ≤1 MiB 堆内存 | 与 `read_file_content` / `export_file_to_path` 异常语义完全一致 |
| `app/services/document_ir/pdf_value_column_review_flow.py` | `_verified_package_source` 兼容 `PdfCropSource \| str`；新增 `verify_table_value_package_origin_path(zip_path, source, *, raw_sha256=None, ...)`；原 `verify_table_value_package_origin` 委托其实现 | 消除 256 MiB ZIP 整包入内存 + 二次落盘 | 保留 `verify_table_value_package_origin` 原签名与直接单测 |
| `app/domains/document_jobs/use_cases/table_value_generation.py` | 新增 `VerifiedPdfSource`；`prepare_table_value_column_replay` 兼容 `PdfCropSource \| VerifiedPdfSource`，改用 `TemporaryDirectory` + `export_table_value_mineru_result_to_path` + `verify_table_value_package_origin_path` | 消除重放接纳时 256 MiB ZIP 与 50+ MiB 源 PDF 同时驻留内存 | 不向 `PdfCropSource.content` 注入截断字节；保留全部 `NewGenerationConflict` 映射 |
| `app/domains/document_jobs/render_placeholders.py` | 拆分 `_validate_asset_descriptor()`，新增 `_verify_current_file()` 与 `_verify_asset()`；`verify_dependencies()` 改走流式度量 | 消除 receipt 复核时 50+ MiB 源 PDF 与多张占位图入内存 | `load_source()` 与 `build_image_loader()` 行为完全不变 |
| `app/domains/document_jobs/use_cases/publication.py` | `_verify_new_generation_source()` 改用 `measure_file_content(source, prefix_length=5)` 返回 `(snapshot, has_pdf_header)`；`_verify_publication_result()` 改用 `measure_file_content(file)` | 消除 API 进程内新代源 PDF 与发布 DOCX 整包入内存 | 保留全部 HTTP 状态码、`reason_code` 与并发复核顺序 |
| `.trellis/spec/backend/database-guidelines.md` | 在流式导出章节补充第三批 C 零缓冲度量与 4 处热点合同 | — | 仅增量记录已实装合同 |

---

## 2. 详细接口与边界设计

### 2.1 `FileUploadService.measure_file_content()` 与共享分块读取

在 `app/domains/files/service.py` 定义不可变度量结果：

```python
@dataclass(frozen=True, slots=True)
class FileContentMeasurement:
    """流式扫描 document_file 得到的体积、SHA-256 与受限前缀字节。"""

    size_bytes: int
    checksum_sha256: str
    prefix: bytes = b""
```

共享内部流式上下文（避免 `export_file_to_path` 与 `measure_file_content` 重复维护 S3/本地分块和关闭逻辑）：

```python
@contextmanager
def _open_file_chunk_stream(self, record: DocumentFileRecord) -> Iterator[Iterator[bytes]]:
    if record.deletion_claim is not None:
        raise ApplicationError("conflict", "文件已预留删除，不能读取。")
    if record.storage_provider == "s3":
        response = self._s3_client().get_object(Bucket=record.bucket, Key=record.object_key)
        body = response["Body"]

        def _s3_chunks() -> Iterator[bytes]:
            iter_chunks = getattr(body, "iter_chunks", None)
            if callable(iter_chunks):
                for chunk in iter_chunks(chunk_size=_STREAM_CHUNK_BYTES):
                    if chunk:
                        yield chunk
            else:
                while chunk := body.read(_STREAM_CHUNK_BYTES):
                    yield chunk

        try:
            yield _s3_chunks()
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        return

    source_path = self.resolve_file_object_path(record)
    with source_path.open("rb") as src:
        def _local_chunks() -> Iterator[bytes]:
            while chunk := src.read(_STREAM_CHUNK_BYTES):
                yield chunk

        yield _local_chunks()
```

**关键边界不变量**：
1. **`export_file_to_path(record, target_path)` 的失败顺序不变**：
   - 先检查 `record.deletion_claim is not None`（抛 `ApplicationError("conflict", ...)`）与 `target_path.is_symlink()`（抛 `ValueError`），此时尚未创建父目录或目标文件；
   - 再进入 `_open_file_chunk_stream(record)`，确保源对象可读后才打开 `target_path.open("wb")`；
   - 中途任意异常（含 `BaseException`）均执行 `target_path.unlink(missing_ok=True)` 并通过 `_open_file_chunk_stream` 的 `finally` 关闭 S3 流。
2. **`measure_file_content(record, *, prefix_length=0)` 的内存与参数边界**：
   - 入口校验：`if type(prefix_length) is not int or prefix_length < 0 or prefix_length > _MAX_MEASURE_PREFIX_BYTES: raise ValueError(...)`（硬限制 64 KiB 且拒绝 `bool`，与分块大小解耦，防止退化为整包读内存）；
   - 循环体仅做 `size_bytes += len(chunk)`、`digest.update(chunk)` 与最多截取 `prefix_length` 字节到局部 `bytearray`，不落盘、不保留任何块引用；
   - 返回 `FileContentMeasurement(size_bytes=size_bytes, checksum_sha256=f"sha256:{digest.hexdigest()}", prefix=bytes(prefix))`。

### 2.2 MinerU 原始包路径核验与 `VerifiedPdfSource`

1. **`app/services/document_ir/pdf_value_column_review_flow.py`**：
   - `_verified_package_source()` 参数 `source` 放宽为 `PdfCropSource | str`：
     - 提取 `source_checksum = source.checksum_sha256 if isinstance(source, PdfCropSource) else source`；
     - 在真正需要向 `source_path` 写 PDF 并调用 `page_comparator` 的分支前，检查 `if source_path is None or deadline is None or not isinstance(source, PdfCropSource): return False`（保证只在持有完整 `PdfCropSource` 的在线 IR 转换路径写盘比对）。
   - 新增 `verify_table_value_package_origin_path(...)`：
     ```python
     def verify_table_value_package_origin_path(
         zip_path: Path,
         source: PdfCropSource | str,
         *,
         raw_sha256: str | None = None,
         policy: MinerUValidationPolicy = DEFAULT_POLICY,
         page_lineage: PdfValueColumnPageLineage | None = None,
         frozen_page_equivalence: PdfValueColumnPageEquivalence | None = None,
         page_comparator: Callable[..., Any] | None = None,
     ) -> str | None:
     ```
     - 若 `frozen_page_equivalence is not None`：先校验 `page_lineage is not None`，再取 `actual_raw_sha256 = raw_sha256 if raw_sha256 is not None else "sha256:" + package_sha256(zip_path)`（`package_sha256` 本身已是 1 MiB 流式读取），不匹配直接返回 `None`（避免无意义解压）；
     - 随后在 `TemporaryDirectory(prefix="table_value_review_source_")` 内直接对 `zip_path` 执行 `extract_zip` → `find_content_list` → `package_sha256(content_list_path)` → `_verified_package_source(...)`。
   - 原 `verify_table_value_package_origin(content: bytes, source: PdfCropSource, ...)` 保持原签名：
     - 先做冻结页等价前置校验（避免无意义写 `input.zip`），再把 `content` 写入临时 `input.zip` 并委托 `verify_table_value_package_origin_path(..., raw_sha256=raw_digest)`。

2. **`app/domains/document_jobs/use_cases/table_value_generation.py`**：
   - 定义不可变来源身份对象，避免污染 `PdfCropSource` 语义：
     ```python
     @dataclass(frozen=True, slots=True)
     class VerifiedPdfSource:
         """已流式校验完整性的源 PDF 身份与魔数描述（不持有整包字节）。"""

         file_id: str
         checksum_sha256: str
         has_pdf_header: bool
     ```
   - `prepare_table_value_column_replay()` 参数 `source` 接受 `PdfCropSource | VerifiedPdfSource`：
     - 统一解出 `has_pdf_header = source.has_pdf_header if isinstance(source, VerifiedPdfSource) else source.content.startswith(b"%PDF-")`；
     - 取消对 `read_table_value_mineru_result()` 的调用，改为：
       ```python
       with TemporaryDirectory(prefix="table_value_replay_zip_") as directory:
           zip_path = Path(directory) / "input.zip"
           qualified = export_table_value_mineru_result_to_path(
               job, raw, target_path=zip_path,
               job_repository=job_repository, file_repository=file_repository, file_service=file_service,
           )
           lineage = (table_value_page_lineage(job, raw, frozen=page_equivalence.lineage)
                      if qualified and page_equivalence is not None else None)
           sandbox_client = getattr(file_service, "pdf_sandbox_client", None)
           content_sha256 = verify_table_value_package_origin_path(
               zip_path, source.checksum_sha256, raw_sha256=raw.checksum_sha256,
               page_lineage=lineage, frozen_page_equivalence=page_equivalence,
               page_comparator=sandbox_client.compare_pages if sandbox_client is not None else None,
           ) if qualified else None
       ```
     - **安全性说明**：`zip_path` 位于当次调用独占的 `TemporaryDirectory`，且 `export_table_value_mineru_result_to_path()` 刚刚在同一落盘过程中流式算出并核对了 `size_bytes`、`actual_sha256 == snapshot.checksum_sha256` 与双侧 TOCTOU，因此透传 `raw_sha256=raw.checksum_sha256` 既避免二次全盘哈希读取，又确保与落盘字节严格一致；`with` 块退出即销毁临时 ZIP，且临时磁盘上限不高于改造前（原 `verify_table_value_package_origin` 本就会在 `/tmp` 同时落盘 `input.zip` 与解压目录）。

### 2.3 `RenderPlaceholderSource.verify_dependencies()` 零内存核验

在 `app/domains/document_jobs/render_placeholders.py`：
- 新增 `_verify_current_file(self, job, file, error_code="table_placeholder_integrity_failed") -> None`：
  1. 深拷贝 `snapshot = file.model_copy(deep=True)`；
  2. 读前 `self.ensure_file_current(job, snapshot, error_code)`；
  3. `try: measured = self.file_service.measure_file_content(snapshot)`；`except Exception: raise TablePlaceholderError(error_code) from None`；
  4. 读后 `self.ensure_file_current(job, snapshot, error_code)`；
  5. 校验 `measured.size_bytes == snapshot.size_bytes and measured.checksum_sha256 == snapshot.checksum_sha256`，否则抛 `TablePlaceholderError("table_placeholder_integrity_failed")`。
- 抽取 `_validate_asset_descriptor(self, job, document, asset, binding) -> DocumentFileRecord` 复用全部元数据/来源/重试代校验逻辑：
  - `_read_asset(...)` → `(file, self._read_current_file(job, file))`（供 `build_image_loader()` 使用）；
  - `_verify_asset(...)` → `self._verify_current_file(job, file); return file`（供 `verify_dependencies()` 使用）。
- `verify_dependencies()`：
  - `if crop_hashes:` 调用 `self._verify_current_file(job, source)`；
  - 遍历 `bindings` 调用 `file = self._verify_asset(job, document, assets[binding.asset_ref], binding)` 并加入 `snapshots`；
  - 保留尾部 `for file in snapshots: self.ensure_file_current(...)` 全量后置对账。

### 2.4 `PublicationUseCases` 两处只核验不消费热点

在 `app/domains/document_jobs/use_cases/publication.py`：
1. `_verify_new_generation_source(self, job: DocumentJobRecord) -> tuple[DocumentFileRecord, bool]`：
   - 将 `content = self.file_upload_service.read_file_content(source)` 替换为 `measured = self.file_upload_service.measure_file_content(source, prefix_length=5)`；
   - 保持全部 `FileNotFoundError` / `ClientError` / `ApplicationError` / `ValueError` 映射完全不变；
   - 核验 `measured.size_bytes != source.size_bytes or measured.checksum_sha256 != source.checksum_sha256` → 抛 `NewGenerationConflict("new_generation_source_changed")`；
   - 返回 `(source.model_copy(deep=True), measured.prefix.startswith(b"%PDF-"))`；
   - 调用处（第 188–196 行）直接用 `VerifiedPdfSource(source.id, source.checksum_sha256, has_pdf_header)` 传入 `prepare_table_value_column_replay()`，不再持有或 `del source_content`。
2. `_verify_publication_result()`：
   - 将第 394 行 `content = self.file_upload_service.read_file_content(file)` 替换为 `measured = self.file_upload_service.measure_file_content(file)`；
   - 核验 `measured.size_bytes != file.size_bytes or measured.checksum_sha256 != record.result_sha256` → 抛 `ApplicationError("conflict", "发布结果完整性核验失败。", reason_code="publication_result_integrity_failed")`；
   - 保留前后全部排他性校验、`check_publication_download_current()` 与存储异常映射。

---

## 3. 风险分析与回滚策略

- **风险 1（测试 stub 仅模拟 `read_file_content`）**：已全仓检索 `tests/`，不存在自定义类覆盖 `def read_file_content`；唯一使用 `patch.object(..., "read_file_content")` 拦截上述路径的相关测试（`test_reviewable_table_structure_fallback.py:181`）发生在 Word 渲染加载图片阶段（走 `build_image_loader` → `_read_asset`），不受影响。实施后仍会跑完定向回归确认。
- **风险 2（`export_file_to_path` 重构引入回归）**：必须通过现有 `tests/test_worker_streaming_and_temp_cleanup.py` 完整验证符号链接拒绝、`deletion_claim` 拒绝、S3 流关闭与中途故障清理半成品。
- **风险 3（`/tmp` 空间占用）**：`table_value_generation.py` 与 `verify_table_value_package_origin_path()` 组合使用的临时目录总空间与改造前一致（均在 `with` 退出时自动删除），不增加额外持久卷占用。
- **回滚策略**：无 DDL、无配置键变更、无新依赖，直接回滚对应提交即可零副作用恢复。
