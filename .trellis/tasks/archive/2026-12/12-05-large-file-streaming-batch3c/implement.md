# 第三批 C：剩余大文件读内存流式化与零缓冲校验（实施计划）

## 1. 实施步骤

### Step 1：零缓冲流式度量原语（R1）
1. 修改 `app/domains/files/service.py`：
   - 新增不可变数据类 `FileContentMeasurement(size_bytes, checksum_sha256, prefix=b"")`；
   - 抽取内部流式分块上下文 `_open_file_chunk_stream(self, record)`（统一处理 `deletion_claim`、S3 `iter_chunks`/分块 `read` + `finally: close()`、本地 `resolve_file_object_path` 分块读）；
   - 让 `export_file_to_path()` 复用 `_open_file_chunk_stream()`（严格维持先验 `deletion_claim` 与 `is_symlink()`、异常删除半成品的既有契约）；
   - 新增 `measure_file_content(self, record, *, prefix_length=0) -> FileContentMeasurement`（校验 `0 <= prefix_length <= _MAX_MEASURE_PREFIX_BYTES` 且拒绝 `bool`，恒定 1 MiB 内存、零落盘）。

### Step 2：MinerU 原始包重放流式校验（R2）
1. 修改 `app/services/document_ir/pdf_value_column_review_flow.py`：
   - `_verified_package_source()` 兼容 `source: PdfCropSource | str`，仅在 `source_path`、`deadline` 均提供且 `isinstance(source, PdfCropSource)` 时写盘比对；
   - 新增 `verify_table_value_package_origin_path(zip_path, source, *, raw_sha256=None, ...)`；
   - 原 `verify_table_value_package_origin(content: bytes, ...)` 保留签名并委托 `verify_table_value_package_origin_path()`。
2. 修改 `app/domains/document_jobs/use_cases/table_value_generation.py`：
   - 新增 `VerifiedPdfSource(file_id, checksum_sha256, has_pdf_header)`；
   - `prepare_table_value_column_replay()` 兼容 `PdfCropSource | VerifiedPdfSource`，改为 `TemporaryDirectory` + `export_table_value_mineru_result_to_path()` + `verify_table_value_package_origin_path(..., raw_sha256=raw.checksum_sha256)`。

### Step 3：渲染占位图依赖与发布/新代零内存校验（R3 & R4）
1. 修改 `app/domains/document_jobs/render_placeholders.py`：
   - 抽取 `_validate_asset_descriptor()`，新增 `_verify_current_file()` 与 `_verify_asset()`（底层调用 `measure_file_content()`）；
   - `verify_dependencies()` 切换至 `_verify_current_file()` / `_verify_asset()`，保留全部双侧与尾部 TOCTOU 复核；
   - 保持 `load_source()` 与 `build_image_loader()` 原语义不变。
2. 修改 `app/domains/document_jobs/use_cases/publication.py`：
   - `_verify_new_generation_source()` 改用 `measure_file_content(source, prefix_length=5)` 返回 `(source_snapshot, has_pdf_header)`，并向 `prepare_table_value_column_replay()` 传入 `VerifiedPdfSource`；
   - `_verify_publication_result()` 改用 `measure_file_content(file)` 核验发布 DOCX 体积与 SHA-256。

### Step 4：回归测试、规范同步与独立只读审查（R5）
1. 新增 `tests/test_large_file_streaming_batch3c.py`，覆盖全部 4 处流式改造点的正反例与零 `read_file_content()` 断言。
2. 同步更新 `.trellis/spec/backend/database-guidelines.md`，补充第三批 C 零缓冲流式度量与 4 处热点合同。
3. 运行最小定向验证矩阵（V1–V3）与独立只读审查子代理（复核边界条件、异常映射、TOCTOU 与回归风险）。

---

## 2. 最小定向验证矩阵

| 编号 | 验证目标 | 执行命令 |
| :--- | :--- | :--- |
| V1 | Batch 3C 新增流式度量与 4 处热点回归 + Batch 2 流式导出不退化 | `.venv/bin/python -m unittest tests.test_large_file_streaming_batch3c tests.test_worker_streaming_and_temp_cleanup` |
| V2 | 值列重放、新代事务、PDF 绑定与占位图失败上下文既有回归 | `.venv/bin/python -m unittest tests.test_online_table_value_worker tests.test_online_table_value_pdf_binding tests.test_online_table_value_generation_store tests.test_table_placeholder_failure_context tests.test_reviewable_table_structure_fallback` |
| V3 | 变更文件与规划文档仓库卫生检查 + 零依赖/零 OpenAPI 漂移抽检 | `.venv/bin/python scripts/ops/check_repository_hygiene.py --files <touched-files>` 与 `.venv/bin/python -m unittest tests.test_runtime_dependency_declarations` |

> **未本地覆盖范围（实施后将如实记录）**：真实远端 S3 对象存储流式下载延迟与大体积（256 MiB）真实容器内存水位压测（本地以模拟 S3 `iter_chunks`/分块 `read` 及小分块补丁验证流式行为与零整包调用）。

---

## 3. 交付与收尾约定
- 完成实施与独立只读审查后，按逻辑分组给出 `git commit` 计划待用户确认；
- **暂不执行 `task.py archive`、`git push` 或创建 PR**，待用户另行指令后统一推进。
