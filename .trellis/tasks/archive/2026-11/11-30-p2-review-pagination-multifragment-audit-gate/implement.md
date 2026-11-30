# 第二批 P2 修复实施与最小验证计划

## 当前阶段与实施准入条件

- [x] 完成 P2-1、P2-2、P2-3 源码实证与设计方案收敛
- [x] 创建 Trellis 任务 `11-30-p2-review-pagination-multifragment-audit-gate`（当前状态：`in_progress`，实施与定向验证已完成，待提交确认）
- [x] 完成 `prd.md`、`design.md`、`implement.md` 与 `implement.jsonl`/`check.jsonl` 准备
- [x] 用户已确认本规划文档
- [x] 已执行 `python3 ./.trellis/scripts/task.py start 11-30-p2-review-pagination-multifragment-audit-gate` 并完成全部阶段实施与定向验证

---

## 实施顺序

### 阶段 1：P2-1 后端报告级语义确认状态与 OpenAPI 同步

1. **`app/domains/document_jobs/views/quality_review.py`**
   - 在 `DocumentQualityResponse` 新增 `table_semantics_confirmation_required: bool = False` 与 `required_table_semantics_report_sha256: QualityHash | None = Field(default=None, exclude_if=lambda value: value is None)`。
   - 在 `DocumentQualityTableReportResponse` 新增 `table_semantics_confirmation_required: bool = False` 与 `table_semantics_findings_count: QualityCount = 0`。
2. **`app/domains/document_jobs/use_cases/quality_review.py` & `quality_review_projection.py`**
   - `get_document_quality` 调用与 `review_writer.py` 同源的 `required_table_semantics_report_sha256(metadata)` 填充 `DocumentQualityResponse` 确认字段（遇 `TableEvidenceError` 时 `required=True, hash=None`）。
   - `project_table_report(evidence)` 从全量 `evidence.summary` 与 `evidence.tables`（分页切片前）计算整份报告的 `table_semantics_confirmation_required` 与去重 `table_semantics_findings_count`。
3. **OpenAPI 快照与后端定向测试**
   - 运行 `.venv/bin/python scripts/ops/export_openapi.py` 刷新 `docs/api/openapi.json`。
   - 新增或扩展定向测试（如 `tests/test_quality_review_pagination_and_semantics_state.py`）：构造 >100 张表且仅第 101+ 张表含疑似数值列的场景，核验 `/quality`、`/quality/tables?limit=100` 第 1 页与游标第 2 页返回值及无发现场景省略字段。

### 阶段 2：P2-1 前端游标分页续拉与报告级语义确认接线

1. **`frontend/src/api/types.ts`**
   - 同步 `DocumentQualityResponse` 与 `DocumentQualityTableReportResponse` 新增字段。
2. **`frontend/src/features/document-review/useDocumentReviewSession.ts`**
   - `tableSemanticsReportSha256`、`tableSemanticsFindingsCount` 与 `needsTableSemanticsConfirmation` 优先消费后端整份报告级状态（旧后端回退已加载列表）。
   - 新增 `loadMoreTables`、`ensureAllTablesLoaded`、`loadMoreQualityPages`、`ensureQualityPageLoaded`、`loadMorePreviewPages`、`ensurePreviewPageLoaded`（带并发序号保护、去重追加、安全页数上限与 `409 quality_source_changed` 错误暴露）。
   - 升级 `setPreviewPageIndex`、`stepPreviewPage`、`syncPreviewToBlock` 以支持跨第 100 页按需续拉预览页与对应页级指标。
3. **`frontend/src/features/document-review/ReviewPreviewSignoffPane.vue` & `frontend/src/pages/DocumentReviewPage.vue`**
   - `ReviewPreviewSignoffPane.vue`：放开“下一页”按钮在 `hasMorePreviewPages` 时可继续翻页；在页级指标 Tab 展示已加载页数及“加载更多页级指标”入口；完善语义确认文案在 `findingsCount === 0` 但后端标记需要确认时的清晰表达。
   - `DocumentReviewPage.vue`：`openTableValueReviewDrawer` 在存在 `hasMoreTables` 时先 `await ensureAllTablesLoaded()` 再打开核定抽屉，避免第 101+ 张表发现项被截断。
4. **前端定向单测**
   - 扩展 `frontend/src/features/document-review/useDocumentReviewSession.test.ts`：覆盖“前 100 张表无问题、第 101+ 张表存在疑似项仍展示确认框并成功提交批准”、“预览跨第 100 页翻页与跳转自动消费 `next_cursor`”、“页级指标跨 100 页按需续拉”、“`/quality/tables` 多页续拉全量进入抽屉”及游标 `409` 报错处理。

### 阶段 3：P2-2 多片段逻辑表对象级恢复

1. **`app/services/renderer/native_table_renderer.py` & `app/services/renderer/word_renderer.py`**
   - 在 `native_table_renderer.py::_render_native_unit` 的逐片段写入循环中，为非 `TableRenderError` 异常记录轻量 `_md2word_failing_block_index = fragment.block_index` 后原样抛出。
   - 在 `word_renderer.py::_dispatch_operation` 处理 `operation.kind == "logical_table"` 异常时，优先提取 `TableRenderError.block_index` 或 `_md2word_failing_block_index` 对应的单个成员块 ID 与该块真实 `source_page_index` 写入 `attach_failure_context`；无单片段索引时保留全部 `operation.block_ids`。
2. **`app/domains/document_jobs/render_execution.py`**
   - 抽离局部表块降级辅助函数 `_degrade_table_blocks_to_missing_notice`，处理 `MissingAssetNotice` 去重与失效 `upstream_coverage` 清理。
   - 扩展 `_degrade_render_failure_object`：
     - `len(block_ids) == 1` 保持单块（表/图）局部恢复；
     - `len(block_ids) > 1` 且 `operation_kind == "logical_table"` 且全部块属于同一个 `LogicalTableGroup` 时，将该逻辑表全部未降级成员表块作为整体局部单元降级为 `missing_notice`；跨组或非法异常保持 `return None` 失败关闭。
   - 记录事件 `payload` 保留 `missing_notice_block_id` 并附带 `missing_notice_block_ids`。
3. **后端定向测试**
   - 在 `tests/test_object_level_local_fallback.py`（或新增 `tests/test_multifragment_table_local_fallback.py`）覆盖：
     - 跨 2 页逻辑表仅第 2 片段在 writer 阶段抛出异常（`direct` 与 `en2zh` 均验证）：第 1 片段保持原生表格、第 2 片段降级为 `missing_notice`，`render_state="mixed"`，前后正文可编辑，`validate_persisted_renderer_content` 通过；
     - 跨 2 页逻辑表在表级 setup 阶段抛出无法定位单片段的异常（`direct` 与 `en2zh` 均验证）：整张逻辑表降级为 `missing_notice`，`render_state="missing_notice"`，前后正文可编辑，无重复 `MissingAssetNotice` 冲突，`validate_persisted_renderer_content` 通过；
     - 含 `upstream_coverage` 空续片的多片段逻辑表降级时自洽通过 `DocumentIR` 与 `table_evidence` 校验；
     - 非同组多块或 `DocumentIntegrityError` 仍失败关闭。

### 阶段 4：P2-3 语料巡检脚本严格门禁与文档对齐

1. **`scripts/dev/run_corpus_audit.py`**
   - 在 `compute_baseline_diff` 增加 `matched_samples` 列表。
   - 新增纯函数 `evaluate_audit_gate(...)` 统一计算严格门禁失败项（零样本、`persisted_failed > 0`、基线交集为空、缺失基线样本、指标退化）。
   - 新增 `--strict` 参数，收紧 `--fail-on-regression` 退出码判定并在 `summary.json` / `report.md` / stderr 输出明确失败原因。
2. **巡检定向测试**
   - 扩展 `tests/test_datasheet_semantics_and_corpus_audit.py`：覆盖零样本、空交集、无 `--filter` 缺失基线样本、带 `--filter` 命中子集通过 vs `--strict` 拒绝、新增样本 `persisted_ok=False` 拒绝，以及默认非严格模式向后兼容。
3. **文档与 Spec 对齐**
   - 对所有触碰的 Python/TypeScript 注释、docstring、日志与错误文案做中文核对。
   - 同步更新 `.trellis/spec/backend/error-handling.md`（多片段逻辑表对象级恢复与精确片段定位）、`.trellis/spec/backend/word-generation-rules.md`（报告级语义确认投影）与 `docs/api/document-jobs.md`（`/quality` 与 `/quality/tables` 新增报告级语义确认字段）。

---

## 最小验证矩阵

| 编号 | 验证场景 | 预期结果 | 证据层级 |
| --- | --- | --- | --- |
| **V1** | 105 张表且仅第 105 张含疑似数值列：调用 `/quality` 与 `/quality/tables?limit=100`（含游标第 2 页） | `/quality` 与 `/quality/tables` 第 1 页均报告 `table_semantics_confirmation_required=true`、`table_semantics_findings_count=1` 及摘要；第 2 页完整取回第 101–105 张表 | 后端 FastAPI `TestClient` 定向测试 |
| **V2** | OpenAPI 导出与前端契约检查 | `export_openapi.py --check` 与 `test_openapi_export` 通过 | 后端 `unittest` |
| **V3** | 前端 >100 项场景：首屏批准不卡死、预览跨 100 页翻页/跳转续拉、页级指标续拉、打开核定抽屉自动拉全多页表格、游标 `409` 处理 | 所有状态与 API 调用符合设计预期 | 前端 Vitest 单测 |
| **V4** | 前端类型与 SFC 生产构建 | `vue-tsc --noEmit && vite build` 零错误 | `cd frontend && npm run build` |
| **V5** | 跨 2 页逻辑表单片段 writer 异常（`direct` & `en2zh`） | 仅坏片段转 `missing_notice`，健康片段保留原生表，`render_state="mixed"`，可下载草稿且 `quality_status="blocked"`，验真通过 | 后端 eager Worker `unittest` |
| **V6** | 跨 2 页逻辑表整表级 writer 异常（含 `upstream_coverage` / `direct` & `en2zh`） | 整逻辑表转 `missing_notice`，`render_state="missing_notice"`，无重复登记，同文档其余内容保留，验真通过 | 后端 eager Worker `unittest` |
| **V7** | 跨组多块异常与 `DocumentIntegrityError` 负例 | 拒绝降级并按既有错误失败关闭 | 后端 `unittest` |
| **V8** | `run_corpus_audit.py` 严格门禁矩阵（零样本、空交集、缺基线样本、带 `--filter`、新增失败样本、非严格默认） | 退出码与 `summary.json`/`report.md` 门禁明细全部准确 | 后端 `unittest` |

---

## 最小执行命令（实施后执行，规划阶段不运行）

```bash
# 1. P2-1 & P2-2 & P2-3 后端定向测试与 OpenAPI 检查
.venv/bin/python -m unittest -v \
  tests.test_quality_review_pagination_and_semantics_state \
  tests.test_object_level_local_fallback \
  tests.test_render_failure_context \
  tests.test_datasheet_semantics_and_corpus_audit \
  tests.test_document_job_list_publish_light_check \
  tests.test_openapi_export.OpenAPIExportTests.test_export_openapi_writes_snapshot_and_check_passes

.venv/bin/python scripts/ops/export_openapi.py --check

# 2. P2-1 前端定向单测与生产构建
cd frontend && npx vitest run \
  src/features/document-review/useDocumentReviewSession.test.ts \
  src/features/document-review/tableValueColumnReview.test.ts
cd frontend && npm run build
```

---

## 评审门禁与回退点

- **不扩大范围**：不顺带引入运行期失败表的逐格可读译文转录/参考图降级阶梯、长图注换行高度估算、严格单栏开关或 `TableContextBuilder`；不运行全仓回归或自动 CI。
- **回退点**：阶段 1/2（P2-1）、阶段 3（P2-2）、阶段 4（P2-3）三部分相互正交，可分阶段验证与回退。
- **未覆盖边界**（实施报告须如实标注）：真实浏览器 Playwright 滚动/翻页视觉交互验收、真实 MinerU/翻译模型长文档压测及 Word/WPS 人工逐页视觉验收不在本批离线最小验证范围内。

---

## 实际实施补充与验证记录

### 实施过程中发现并收口的两个真实边界

1. **`app/services/document_ir/table_annotations.py::_annotation_groups`**：跨页逻辑表在渲染期降级单个或全部片段后，若直接清空 `block.html` 且不纳入 `render_failed` 片段，会触发 `validate_table_annotation_sources` 与源/译文冻结的 `table_annotation_source` 冲突。已在 `_annotation_groups` 中对 `structure_recovery == "render_failed"` 的表块保留原组关系，不改动源冻结绑定，同时确保 `direct` 模式复核工作台 `GET /review/blocks` 返回 `200`。
2. **`app/services/renderer/logical_table_plan.py`**：当跨页逻辑表中拥有独立 `block_id` 的单个片段降级为 `missing_notice` 时，该片段不落入剩余原生单元的 `unit.fragments`，其阻断由 `missing_notice_table_block_count`、`table_evidence` 的 `table_missing_source_notice` 与 `base_quality` 共同承担；仅对 `fragment.block_id is None` 的空续片 `missing_notice` 向原生单元附加 `table_fragment_missing`，与 `render_event_summary.is_valid_table_rendering_evidence` 严格自洽。

### 实际执行的定向验证记录

- `.venv/bin/python -m unittest -v tests.test_quality_review_pagination_and_semantics_state` → **3/3 OK**（联合 `test_document_job_list_publish_light_check`、`test_online_table_value_quality`、`test_table_value_review_binding_api`、`test_openapi_export` 共 20 项通过）
- `cd frontend && npx vitest run src/features/document-review/useDocumentReviewSession.test.ts src/features/document-review/tableValueColumnReview.test.ts` → **12/12 passed**
- `cd frontend && npm run build` → **`vue-tsc --noEmit && vite build` 通过**
- `.venv/bin/python -m unittest -v tests.test_multifragment_table_local_fallback tests.test_object_level_local_fallback tests.test_render_failure_context tests.test_translated_native_table_structure_recovery tests.test_datasheet_semantics_and_corpus_audit` → **28/28 OK**
- `.venv/bin/python scripts/ops/export_openapi.py --check` → **`ok: True, changed: False`**
