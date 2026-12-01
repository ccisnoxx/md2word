# 第二批 P2 修复技术设计（P2-1 + P2-2 + P2-3）

> 依赖说明：本设计默认承接第一批任务 `11-30-p1-table-translation-and-review-binding` 对 `views/quality_review.py`、`quality_review_projection.py`、`use_cases/quality_review.py`、`DocumentReviewPage.vue` 与 `docs/api/openapi.json` 的改动。

## 1. 总体边界与唯一 Owner 划分

| 子项 | 唯一权威 Owner | 涉及文件 |
| --- | --- | --- |
| **P2-1 报告级语义确认与游标分页（后端）** | `app/domains/document_jobs/table_evidence.py::required_table_semantics_report_sha256` + `quality_review_projection.py` | `views/quality_review.py`、`quality_review_projection.py`、`use_cases/quality_review.py`、`docs/api/openapi.json` |
| **P2-1 复核工作台游标分页与确认接线（前端）** | `frontend/src/features/document-review/useDocumentReviewSession.ts` | `api/types.ts`、`useDocumentReviewSession.ts`、`ReviewPreviewSignoffPane.vue`、`DocumentReviewPage.vue` |
| **P2-2 多片段逻辑表对象级恢复** | `app/services/renderer/native_table_renderer.py` + `word_renderer.py`（定位） / `app/domains/document_jobs/render_execution.py::_degrade_render_failure_object`（恢复） | `native_table_renderer.py`、`word_renderer.py`、`render_execution.py` |
| **P2-3 语料巡检严格门禁** | `scripts/dev/run_corpus_audit.py` | `scripts/dev/run_corpus_audit.py` |

---

## 2. P2-1 设计：报告级语义确认状态与长文档游标分页

### 2.1 后端：单一真相源投影报告级状态

#### 1) `GET /api/v1/document-jobs/{job_id}/quality`（`DocumentQualityResponse`）
- 在 `app/domains/document_jobs/views/quality_review.py::DocumentQualityResponse` 新增两个后向兼容字段：
  ```python
  table_semantics_confirmation_required: bool = False
  required_table_semantics_report_sha256: QualityHash | None = Field(
      default=None, exclude_if=lambda value: value is None,
  )
  ```
- 在 `use_cases/quality_review.py::get_document_quality` 中复用与 `review_writer.py` 完全相同的唯一真相源 `required_table_semantics_report_sha256(metadata)`：
  - `metadata = job.prepared_result.file.metadata if job.prepared_result is not None else (file.metadata if file is not None else {})`；
  - 若 `required_table_semantics_report_sha256(metadata)` 返回 64 位 hex：置 `table_semantics_confirmation_required=True`、`required_table_semantics_report_sha256=required_hash`；
  - 若返回 `None`：置 `table_semantics_confirmation_required=False`、`required_table_semantics_report_sha256=None`；
  - 若抛出 `TableEvidenceError`（主件表格证据摘要损坏）：置 `table_semantics_confirmation_required=True`、`required_table_semantics_report_sha256=None`（前端将看到“存在表格语义确认要求但缺少有效报告摘要，暂不可直接批准”，与后端 `table_semantics_evidence_invalid` 严格一致）。
- 零额外对象存储读取，仅消费已加载的主件元数据。

#### 2) `GET /api/v1/document-jobs/{job_id}/quality/tables`（`DocumentQualityTableReportResponse`）
- 在 `views/quality_review.py::DocumentQualityTableReportResponse` 新增两个默认值字段：
  ```python
  table_semantics_confirmation_required: bool = False
  table_semantics_findings_count: QualityCount = 0
  ```
- 在 `quality_review_projection.py::project_table_report(view)` 中基于全报告 `view.summary` 与 `view.tables`（分页切片前的完整列表！）一次性计算：
  - `table_semantics_confirmation_required = VALUE_COLUMN_SPAN_AMBIGUOUS in (summary.get("issue_codes") or ())`；
  - `table_semantics_findings_count`：统计整份报告中所有表的活动 `VALUE_COLUMN_SPAN_AMBIGUOUS` flag 对应的 `finding_id` 与 `view.unresolved_value_columns` 的去重并集计数（与 `DocumentReview` 界面显示的“发现 N 处”保持精确口径，避免同一 `finding_id` 同时出现在 `value_column_findings` 和 `unresolved_value_columns` 时重复计数）。
- 兼容性：不修改 `items`、`counts`、`source` 与任何旧字段形状。

### 2.2 前端：游标分页与报告级状态消费

#### 1) 语义确认状态解耦（`useDocumentReviewSession.ts`）
- `tableSemanticsReportSha256` 优先级：
  1. `quality.value?.required_table_semantics_report_sha256`
  2. `tablesResponse.value?.report?.report_sha256`
  3. `quality.value?.producers.items.find(p => p.producer === "table_evidence")?.report_sha256`
  4. `null`
- `tableSemanticsFindingsCount` 优先级：
  1. 若 `tablesResponse.value?.report?.table_semantics_findings_count` 为非负整数，直接使用后端全报告精确值；
  2. 否则回退到已加载 `tablesResponse.value?.items` 的去重 `finding_id` 计数（兼容旧后端）。
- `needsTableSemanticsConfirmation`：
  ```ts
  Boolean(quality.value?.table_semantics_confirmation_required)
    || Boolean(tablesResponse.value?.report?.table_semantics_confirmation_required)
    || tableSemanticsFindingsCount.value > 0
    || hasTableSemanticsConflict.value
  ```
- 效果：即使前 100 张表没有任何发现、仅第 101 张表有疑似值列，首页初始化即准确显示确认复选框并具备正确的 `tableSemanticsReportSha256`，不再卡死批准。

#### 2) 三类列表游标续拉机制（`useDocumentReviewSession.ts`）
为避免重复编写三套脆弱分页代码，在 `useDocumentReviewSession.ts` 内集中管理三类分页状态与并发序列号（`tablesSeq`、`pagesSeq`、`previewSeq`），并设置安全循环上限（`MAX_AUTO_PAGINATION_ROUNDS = 20`，覆盖 2000 项，防止坏游标死循环）：

- **表格列表（`/quality/tables`）**：
  - 状态：`tablesLoadingMore`、`hasMoreTables = computed(() => Boolean(tablesResponse.value?.next_cursor))`。
  - `loadMoreTables(): Promise<boolean>`：使用 `tablesResponse.value.next_cursor` 与 `limit: 100` 拉取下一页，按 `table_id` 去重追加到 `tablesResponse.value.items` 并更新 `next_cursor`。
  - `ensureAllTablesLoaded(): Promise<boolean>`：当用户点击“进入表格值列核定模式”且 `hasMoreTables.value === true` 时循环调用 `loadMoreTables()` 直到 `next_cursor === null`（受 `MAX_AUTO_PAGINATION_ROUNDS` 限制）。若任一页触发 `409 quality_source_changed`，写入 `tablesError` 并提示用户刷新，阻止使用截断列表打开抽屉。
- **Word 预览页（`/preview`）**：
  - 状态：`previewLoadingMore`、`hasMorePreviewPages = computed(() => Boolean(previewResponse.value?.next_cursor))`。
  - `loadMorePreviewPages(): Promise<boolean>`：消费 `previewResponse.value.next_cursor`（`limit: 100`），按 `page_index` 去重追加到 `previewResponse.value.items` 并更新 `next_cursor`。
  - `ensurePreviewPageLoaded(targetPageIndex: number): Promise<boolean>`：若 `targetPageIndex` 尚未出现在 `previewPages.value` 中且存在 `next_cursor`，按需续拉直到命中目标页或无更多游标。
  - `setPreviewPageIndex(pageIndex)` 与 `syncPreviewToBlock(block)` 升级为异步按需加载：若目标页未加载且存在 `next_cursor`，先 `await ensurePreviewPageLoaded(pageIndex)` 再切换并拉图，同时按需触发 `ensureQualityPageLoaded(pageIndex)`。
  - `stepPreviewPage(delta)`：当 `delta === 1` 到达已加载列表末尾且 `hasMorePreviewPages.value === true` 时，自动 `await loadMorePreviewPages()` 后步进到下一页。
- **页级指标（`/quality/pages`）**：
  - 状态：`pagesLoadingMore`、`hasMorePages = computed(() => Boolean(pagesResponse.value?.next_cursor))`。
  - `loadMoreQualityPages(): Promise<boolean>`：消费 `pagesResponse.value.next_cursor`（`limit: 100`），按 `preview_page_index` 去重追加到 `pagesResponse.value.items`。
  - `ensureQualityPageLoaded(targetPreviewPageIndex: number): Promise<boolean>`：当当前预览页（或点击“加载更多页级指标”）指向尚未加载的 `preview_page_index` 且存在 `next_cursor` 时按需续拉。
- **UI 接线（`ReviewPreviewSignoffPane.vue`、`DocumentReviewPage.vue`）**：
  - `ReviewPreviewSignoffPane.vue`：`canStepNextPage` 放开条件为 `currentPreviewPosition < previewPages.length - 1 || hasMorePreviewPages`；在“页级指标”Tab 存在 `hasMorePages` 时展示已加载页数及“加载更多页级指标”按钮，避免当前预览页在 101+ 页时误显示“暂无对应页级指标明细”；在 `tableSemanticsFindingsCount` 为 0 但 `needsTableSemanticsConfirmation` 为 true（例如 `/quality/tables` 暂不可用但 `/quality` 报告需要确认）时，文案显示“需确认表格语义归属报告（摘要 ...）”而非误导性的“发现 0 处”。
  - `DocumentReviewPage.vue`：`openTableValueReviewDrawer` 改为 `async`，在 `hasMoreTables` 时先 `await ensureAllTablesLoaded()` 再打开抽屉；若存在未加载全表且续拉失败则给出提示而不打开半截核定抽屉。

---

## 3. P2-2 设计：多片段逻辑表的对象级恢复

### 3.1 现状缺口与两层恢复模型

在 `single_column_flow/v1` 策略下，跨页逻辑表对应一个 `operation.kind == "logical_table"`，其 `operation.block_ids` 包含全部原生片段的 `block_id`（例如 `["block_1", "block_2"]`）。本设计补齐两层精度的局部恢复：

```text
logical_table 渲染异常
  ├─ 层级 1：可精确定位单个出错片段（如 TableRenderError.block_index 或逐片段写入循环内异常）
  │    └─ 附加内层 failure_context(block_ids=[failing_block_id], source_page_index=failing_page, ...)
  │    └─ _degrade_render_failure_object 仅降级 failing_block_id 为 missing_notice
  │         ├─ 同逻辑表其余健康片段保持原生可编辑表格
  │         └─ table_evidence.render_state = "mixed"（blocked / internal_draft）
  └─ 层级 2：无法定位到单个片段（如表头/列宽/表创建等逻辑表级异常，block_ids 含同组多个 table 块）
       └─ _degrade_render_failure_object 验证全部 block_ids 属于同一个 LogicalTableGroup
       └─ 将该逻辑表内所有成员 table 块作为单个局部单元统一降级为 missing_notice
            ├─ 同页与全文档其他内容保持可编辑
            └─ table_evidence.render_state = "missing_notice"（blocked / internal_draft）
```

### 3.2 精确定位增强（`native_table_renderer.py` & `word_renderer.py`）

1. **`app/services/renderer/native_table_renderer.py::_render_native_unit`**：
   - 在 `for fragment in unit.fragments:` 循环调用 `_append_native_rows(...)` 处捕获异常时，若异常尚未携带 `block_index`（非 `TableRenderError`），在其上附加单片段定位属性（或由 `word_renderer.py::_dispatch_operation` 统一通过 `attach_failure_context` 写入，避免 `native_table_renderer.py` 重复拼装 `operation_index`/`section_id`/`source_page_count`）：
     - 更简洁且保持唯一上下文装配 owner 的方式：在 `native_table_renderer.py` 的单片段循环内捕获异常后，记录一个窄内部属性或只对 `TableRenderError` 保留 `error.block_index`，对其他非 `TableRenderError` 异常在 `_render_native_unit` 片段循环中先调用 `attach_failure_context` 还是传递 `failing_block_id`？
     - **注意 `failure_context.py:10` 的契约**：“已有（更内层）上下文时保留原值”。如果在 `native_table_renderer.py` 直接调用 `attach_failure_context`，会缺少 `operation_index`/`section_id`/`source_page_count`！
     - **更优方案（单一 owner 在 `word_renderer.py::_dispatch_operation`）**：
       - 在 `native_table_renderer.py` 的 `for fragment in unit.fragments:` 循环中，捕获非 `TableRenderError` 异常时仅挂一个轻量内部定位标记（例如若 `getattr(error, "_md2word_failing_block_index", None) is None: setattr(error, "_md2word_failing_block_index", fragment.block_index)`）后原样 `raise`（不改变异常类型与原链）；`TableRenderError` 本身已有 `error.block_index`。
       - 在 `word_renderer.py::_dispatch_operation` 的 `except Exception as error:` 中，当 `operation.kind == "logical_table"` 时：
         - 检查 `block_index = error.block_index if isinstance(error, TableRenderError) else getattr(error, "_md2word_failing_block_index", None)`；
         - 若 `type(block_index) is int and 0 <= block_index < len(document_ir.blocks)` 且 `document_ir.blocks[block_index].id in operation.block_ids`：
           - 将 `failure_block_ids = [document_ir.blocks[block_index].id]`；
           - 将 `page_index` 优先取该失败块的 `decisions[failing_id].source_page_index`（或 `document_ir.blocks[block_index].page_index`），而非首块页码！
         - 否则保持 `failure_block_ids = list(operation.block_ids)`（整逻辑表）。
       - 这样 `word_renderer.py::_dispatch_operation` 仍然是 `attach_failure_context` 的唯一装配者，完整保留 `operation_index`、`operation_kind`、`section_id`、`unit_id`、`source_page_count`、`page_count_basis`，且 `failure_diagnostic` 也同步更准确地指向真正出错的续页！

### 3.3 对象级恢复扩展（`render_execution.py::_degrade_render_failure_object`）

1. **目标块集合解析（替代原 `len(block_ids) != 1` 硬限制）**：
   - 去重保序得到 `unique_block_ids`。若为空则 `return None`。
   - **单块路径（`len(unique_block_ids) == 1`）**：沿用既有单表/单图块校验规则（`type in {"table", "image"}`、未标记 `missing_asset_notice`、非 `table_figure`、表块非 `legacy_value_column_replay`）。
   - **多块逻辑表路径（`len(unique_block_ids) > 1`）**：仅当同时满足以下严格前提才允许进入：
     1. `context.get("operation_kind") == "logical_table"`；
     2. `document_ir.metadata.legacy_value_column_replay is None`；
     3. 每个 `block_id` 在 `document_ir.blocks` 中存在，且全部为 `type == "table"`、非 `TABLE_FIGURE_FIELD`；
     4. 至少有一个目标块尚未标记 `missing_asset_notice`；
     5. 所有 `unique_block_ids` 均属于**同一个** `LogicalTableGroup`（检查该 group 的所有成员 `block_id` / `render_owner_block_id` 包含全部 `unique_block_ids`；若跨组或找不到唯一 group，立即 `return None`，绝不盲目降级无关表格）。
     6. 最终降解目标集合扩展为该 `LogicalTableGroup` 下所有仍未降级的 `table` 成员块（保证无法定位单片段时，将用户眼里的整张跨页逻辑表作为完整局部单元处理）。

2. **单/多表块降级原子变换（防重复 `MissingAssetNotice` 与悬挂 `upstream_coverage`）**：
   对目标集合中的每个未降级 `table` 块执行统一降级步骤（提取清晰局部辅助函数 `_degrade_table_block_to_missing_notice` 供单块/整组复用）：
   - `block.html = None`，`block.metadata["missing_asset_notice"] = True`。
   - 收集该块关联的所有片段 `matched_fragments`（`fragment.block_id == block.id or fragment.render_owner_block_id == block.id`），以及同一 `LogicalTableGroup` 内 `upstream_coverage.primary_fragment_id in matched_fids` 的依赖空续片：
     - 将每条片段的 `structure_recovery = "render_failed"`、`value_column_review = None`；
     - 若依赖片段带有指向本次已降级主片的 `upstream_coverage`，将其 `upstream_coverage = None`（使其退出无效上游覆盖并合法转入 `missing_notice` 集合，防止 `table_evidence` 校验 `primary is None` 报错）；
     - 在 `table_structure_reviews` 中以 `source_pointer` 为键写入/更新 `TableStructureReview(source_pointer=span.json_pointer, page_index=span.page_index, block_id=fragment.render_owner_block_id, reason="render_failed", preserved_as="missing_notice")`。
   - 清理 `pdf_value_column_unresolved`、`table_placeholders`（若清空则重置 `table_placeholders_version = None`）以及不再被引用的 `table-placeholder:*` 资产。
   - **`MissingAssetNotice` 去重写入**：仅当 `block.id` 尚未在 `candidate.metadata.missing_asset_notices` 中登记时追加（若该块此前已因空续片登记过 `MissingAssetNotice`，更新其 `reason="render_failed"` 或保留唯一记录，杜绝 `validate_missing_asset_notices` 重复登记冲突）。
   - 完成所有目标块变换后执行 `candidate = DocumentIR.model_validate(candidate.model_dump(mode="python"))` 全量自检（捕获 `TablePlaceholderError`/`ValueError` 即放弃降级返回 `None`）。
   - 事件 `payload` 同时保留既有 `missing_notice_block_id`（首块 ID，向后兼容）并追加 `missing_notice_block_ids`（完整列表）。

3. **安全与重渲染预算边界**：
   - 沿用既有 `self.settings.render_degradation_max_attempts` 上限，避免无限降级循环；
   - `ApplicationError`、`OSError`、`MinerUError`、`TablePlaceholderError`、`DocumentIntegrityError`、`SoftTimeLimitExceeded` 继续直接退出，不降级；
   - 降级后 `base_quality` 为每条 `MissingAssetNotice` 强制累加 `blocker_count` 并写入 `table_missing_source_notice`，确保产出 `internal_draft` 可下载草稿但强制 `quality_status="blocked"` 阻断正式发布。

---

## 4. P2-3 设计：`scripts/dev/run_corpus_audit.py` 严格验收门禁

### 4.1 门禁判定模型（纯函数抽离，易于单测）

新增纯函数 `evaluate_audit_gate(summary, diff, *, strict: bool, fail_on_regression: bool, filtered: bool) -> list[dict[str, Any]]`：

| 检查项 | 触发条件 | 原因码 | 适用模式 |
| --- | --- | --- | --- |
| **零样本运行** | `summary["totals"]["sample_count"] == 0` | `empty_sample_set` | `--strict` 或 `--fail-on-regression` |
| **持久化验真失败** | `summary["totals"]["persisted_failed"] > 0`（含新增样本失败） | `persisted_verification_failed` | `--strict` 或 `--fail-on-regression` |
| **基线交集为空** | `diff is not None and diff["matched_samples"] == 0` | `empty_baseline_overlap` | `--strict`（带 `--baseline`）或 `--fail-on-regression` |
| **基线样本缺失** | `diff is not None and len(diff["missing_samples"]) > 0` | `missing_baseline_samples` | `--strict`（带 `--baseline`，无论是否传 `--filter`）；或 `--fail-on-regression` 且未传 `--filter` |
| **指标退化** | `diff is not None and len(diff["regressions"]) > 0` | `baseline_regression` | `--strict`（带 `--baseline`）或 `--fail-on-regression` |

### 4.2 CLI 参数、产物与退出码约定

- 新增参数 `--strict`（`action="store_true"`）：开启严格本地验收模式；不强制要求 `--baseline`（无基线时核验 `sample_count > 0` 且 `persisted_failed == 0`；提供 `--baseline` 时同时核验基线全量匹配、零缺失与零退化）。
- 保留既有 `--fail-on-regression` 必须配合 `--baseline` 使用的校验（缺失 `--baseline` 仍返回退出码 `1`）。
- 在 `compute_baseline_diff` 返回字典中补充 `matched_samples: list[str]`（排序后的交集样本 ID 列表，仅增新字段不删旧字段）。
- 在 `render_markdown_report` 中：
  - 若提供 `diff`，显式打印“基线匹配样本数：`len(diff['matched_samples'])`”；
  - 若提供 `gate_failures` 且非空，增加“## 4. 严格验收门禁失败原因”小节逐条列出原因码与受影响样本；
  - 若门禁启用且为空，打印“验收门禁：PASS”。
- 退出码：
  - 参数非法：`1`；
  - 启用 `--strict` 或 `--fail-on-regression` 且 `gate_failures` 非空：`2`（并在 stderr 逐条打印清晰中文原因）；
  - 未启用门禁或全部门禁条件满足：`0`。

---

## 5. 兼容、风险与回退边界

- **向后兼容**：
  - `GET /quality` 与 `GET /quality/tables` 新增字段均带默认值或 `exclude_if`，不破坏现有消费方与既有测试断言；
  - 前端若临时对接旧后端（未返回 `table_semantics_confirmation_required` 或 `table_semantics_findings_count`），平滑回退到已加载列表推算；
  - `run_corpus_audit.py` 未传 `--strict` / `--fail-on-regression` 时退出码与输出完全兼容；已有 `test_datasheet_semantics_and_corpus_audit.py` 全部既有断言保持通过。
- **部署与回退**：
  - 无数据库变更、无环境变量变更、无新依赖、无 CI 门禁变更；
  - P2-1、P2-2、P2-3 三个子项代码边界清晰解耦，可按阶段独立验证与回退。
