# 第二批 P2 修复：长文档复核分页、多片段逻辑表恢复与语料巡检严格门禁

## 目标

围绕当前审查报告（基线 `14e2d859`，并承接第一批 `11-30-p1-table-translation-and-review-binding` 已完成的 P1 改动）补齐三项 P2 交叉边界：

1. **P2-1（长文档复核分页与整份报告级语义确认）**：在后端由与 `review_writer` 同源的逻辑显式投影整份报告的表格语义确认状态与全报告计数，避免“前 100 张表无问题、第 101 张表有疑似值列”导致复核界面隐藏确认框并永久卡死批准流程；同时在前端复核工作台完整接通 `/quality/tables`、`/quality/pages` 与 `/preview` 的 `next_cursor` 游标分页续拉与按需加载。
2. **P2-2（多片段逻辑表的对象级局部恢复）**：补齐单栏策略下跨页/多片段 `logical_table` 在 writer 阶段出错时的对象级恢复缺口——能精确定位到单个出错片段时仅局部降级该片段并保住同组其余健康原生片段；无法定位到单片段时以整个逻辑表作为局部处理单元降级为显式登记的 `missing_notice`，避免直转或翻译任务因一张跨页表而整份失败。
3. **P2-3（离线语料巡检脚本严格验收门禁）**：收紧 `scripts/dev/run_corpus_audit.py` 的退出码与报告判定逻辑，消除“零样本、基线无交集/基线样本意外缺失、新增样本 `persisted_ok=False` 仍返回 0”的误读风险，同时不引入任何 GitHub Actions 或自动 CI 门禁。

## 背景与源码实证

### 问题一（P2-1）：长文档复核仅加载前 100 项且可能卡住批准流程

- **实证位置**：
  - 前端 `frontend/src/features/document-review/useDocumentReviewSession.ts` 在 `loadAll` 中固定以 `{ limit: 100 }` 请求一次 `/quality/tables`、`/quality/pages` 与 `/preview`，未消费三者返回的 `next_cursor`（后端 `app/domains/document_jobs/use_cases/quality_review.py` 已完整实现游标分页，且预览默认上限为 200 页）。
  - `ReviewPreviewSignoffPane.vue` 的 `canStepNextPage` 仅依据已加载的 `previewPages.length` 判断，第 101 页及之后的预览页既不能通过“下一页”翻阅，也不能由大纲块点击（`syncPreviewToBlock`）跳转，且页级质量指标 `activePageMetrics` 仅能查询前 100 页。
  - `DocumentReviewPage.vue` 打开参数值列核定抽屉时仅传入 `tablesResponse.value?.items`（最多前 100 张表），第 101 张表之后的发现项无法进入核定列表。
  - `useDocumentReviewSession.ts` 通过遍历已加载的 `tablesResponse.value?.items` 推算 `tableSemanticsFindingsCount` 与 `needsTableSemanticsConfirmation`；而后端 `review_writer.py` → `review.py::table_semantics_approval_conflict` → `table_evidence.py::required_table_semantics_report_sha256` 依据整份报告的 `table_evidence_summary.issue_codes` 裁决。当前 100 张表无问题、第 101 张表之后存在 `table_semantics:value_column_span_ambiguous` 时，前端不显示确认复选框、提交时不带 `acknowledged_table_semantics_report_sha256`，后端以 `409 table_semantics_confirmation_required` 拒绝，刷新后依然卡死。

### 问题二（P2-2）：多片段逻辑表 writer 失败无法进入对象级恢复

- **实证位置**：
  - `app/services/renderer/word_renderer.py::_dispatch_operation` 对 `operation.kind == "logical_table"` 捕获异常时，将 `block_ids=list(operation.block_ids)`（含全部成员片段 block ID）写入 `failure_context`。
  - `app/services/renderer/native_table_renderer.py::_render_native_unit` 逐片段渲染时未在片段边界附加单片段上下文（即使 `_append_native_rows` 抛出的 `TableRenderError` 已携带 `block_index=fragment.block_index`，外层仍覆盖/附带整组 `operation.block_ids`）。
  - `app/domains/document_jobs/render_execution.py::_degrade_render_failure_object` 硬性限制 `if len(block_ids) != 1: return None`，而翻译模式又不进入 `_degrade_render_failure_page`，导致多片段逻辑表在 writer 阶段任一异常都直接整份任务失败。

### 问题三（P2-3）：语料巡检脚本退出码容易被误读为验收通过

- **实证位置**：
  - `scripts/dev/run_corpus_audit.py::main` 中，`--fail-on-regression` 仅在 `diff["regressions"]` 非空时返回 `2`。
  - 当样本目录为空（`sample_count == 0`）、当前与基线交集为空（所有基线样本落入 `missing_samples`）、部分基线样本意外缺失、或新增样本 `persisted_ok=False`（因不在基线交集中不进入 `regressions`）时，命令均返回 `0`。

## 需求

1. **R1 后端整份报告级语义确认状态（P2-1）**：
   - `GET /api/v1/document-jobs/{job_id}/quality` 与 `GET /api/v1/document-jobs/{job_id}/quality/tables` 由与 `review_writer` 同源的规则提供整份报告级确认状态：
     - `GET /quality` 暴露 `table_semantics_confirmation_required`（布尔）与可选 `required_table_semantics_report_sha256`（64 位小写 hex）；
     - `GET /quality/tables` 的 `report` 摘要暴露整份报告的 `table_semantics_confirmation_required` 与 `table_semantics_findings_count`（覆盖全部表格而非当前分页切片）。
   - 不改变 `PATCH /review` 现有校验与拒绝原因码合同，不破坏既有测试字段断言，同步刷新 `docs/api/openapi.json`。
2. **R2 前端长文档游标分页与按需加载（P2-1）**：
   - `useDocumentReviewSession` 完整接通 `/quality/tables`、`/quality/pages`、`/preview` 的 `next_cursor` 分页续拉（带并发序号竞态保护、有界页数上限与 `409 quality_source_changed` 明确提示）。
   - 批准流程的语义确认判断与提交摘要消费后端整份报告级状态，不依赖已加载的前 100 张表推算。
   - Word 预览翻页超过已加载页且存在 `next_cursor` 时自动续拉下一页批次；点击大纲块跳转至第 101+ 预览页时按需续拉预览页与对应页级指标；打开人工值列核定抽屉时自动补齐剩余 `/quality/tables` 分页，确保第 101 张表之后的待核定发现全部进入核定列表。
3. **R3 多片段逻辑表精确单片段与整组对象级恢复（P2-2）**：
   - 在 `single_column_flow/v1` 单栏策略下，多片段 `logical_table` 渲染异常时：
     - 若异常可精确定位到单个表格片段（如携带有效 `TableRenderError.block_index` 或在逐片段渲染循环中抛出），优先仅将该出错片段块降级为显式登记的 `missing_notice`，同逻辑表其余健康片段保持原生可编辑表格，且重算 `table_evidence` 形成合法的 `mixed` 混合态；
     - 若无法定位到单个片段但全部 `block_ids` 属于同一个 `LogicalTableGroup` 的未降级 `table` 块，则以整个逻辑表作为局部处理单元统一降级为 `missing_notice`，清理失效的 `upstream_coverage`/占位绑定并去重 `MissingAssetNotice`，确保同页/同文档其他内容继续生成可下载内部草稿且强制 `quality_status="blocked"`。
   - 同时适用于直转（`direct`）与翻译模式；严禁放宽未登记缺表、篡改、`ApplicationError`/`OSError`/`DocumentIntegrityError`/`TablePlaceholderError` 的失败关闭边界。
4. **R4 语料巡检严格验收退出码与可读摘要（P2-3）**：
   - 为 `scripts/dev/run_corpus_audit.py` 新增 `--strict` 参数，并收紧 `--fail-on-regression` 的失败关闭判定：
     - `--strict`（无需 `--baseline` 即可使用）：若 `sample_count == 0` 或 `persisted_failed > 0` 返回非零退出码；若同时提供 `--baseline`，额外要求基线匹配非空、无基线样本缺失且无质量退化；
     - `--fail-on-regression`（配合 `--baseline`）：除 `regressions` 非空外，遇到 `sample_count == 0`、`matched_sample_count == 0`、任意当前样本 `persisted_failed > 0`，或未传 `--filter` 却存在 `missing_samples` 时，均返回非零退出码（`2`），并在 `summary.json` 与 `report.md` 输出明确的 `gate_failures` 失败原因列表；
     - 保持默认探索模式（不传 `--fail-on-regression` / `--strict`）行为与退出码 `0` 向后兼容。
5. **R5 范围与项目约束**：
   - 不新增数据库表/字段、新依赖或 GitHub Actions/自动 CI 门禁；不改变 P1-1/P1-2 既有契约；仅运行定向有效检查。

## 验收标准

- [x] **AC1 → R1（后端整份报告级语义确认投影）**：
  - 构造 >100 张表的报告（例如 105 张表，仅第 105 张表含 `table_semantics:value_column_span_ambiguous`）：`GET /quality` 返回 `table_semantics_confirmation_required=true` 与正确的 `required_table_semantics_report_sha256`；`GET /quality/tables?limit=100` 第 1 页响应的 `report` 即返回 `table_semantics_confirmation_required=true` 与 `table_semantics_findings_count=1`，且 `next_cursor` 非空，续拉第 2 页可取回第 101–105 张表。
  - 无语义疑似项的报告返回 `table_semantics_confirmation_required=false`、`table_semantics_findings_count=0`，`GET /quality` 省略 `required_table_semantics_report_sha256`。
  - `docs/api/openapi.json` 与 `check_openapi_export` / `check_frontend_contracts` 一致通过。
- [x] **AC2 → R2（前端 >100 项分页与批准不卡死）**：
  - 前 100 张表无发现、但服务端返回 `table_semantics_confirmation_required=true` 与摘要时，前端仍展示语义确认复选框、允许勾选并携带 `acknowledged_table_semantics_report_sha256` 成功提交批准。
  - `/preview` 与 `/quality/pages` 超过 100 页时：点击“下一页”跨越第 100 页或点击定位到第 120 页块时，自动消费 `next_cursor` 加载后续页并返回对应页图与页级指标。
  - `/quality/tables` 超过 100 张表时：点击打开人工值列核定抽屉可自动拉全后续游标页，将第 101+ 张表的待核定项纳入抽屉，且游标返回 `409 quality_source_changed` 时给出明确刷新提示而不静默截断。
- [x] **AC3 → R3（多片段逻辑表单片段局部恢复）**：
  - `single_column_flow/v1` 下跨 2 页逻辑表（`block_1`、`block_2`），仅 `block_2` 在 writer 阶段抛出可定位渲染异常（覆盖 `direct` 与 `en2zh` 翻译模式）：仅 `block_2` 降级为 `missing_notice`，`block_1` 保持原生可编辑表格，同页/前后正文完整保留，任务 `succeeded`（`quality_status="blocked"`、`delivery_status="internal_draft"`），`table_evidence` 中该表 `render_state="mixed"`，`validate_persisted_renderer_content` 通过。
- [x] **AC4 → R3（多片段逻辑表整组局部恢复与边界保护）**：
  - 同一逻辑表在无法定位单片段的 writer 异常下（覆盖 `direct` 与 `en2zh`）：整个逻辑表（全部成员块及已关联续片，含 `upstream_coverage` 或已有 `MissingAssetNotice` 边界）统一降级为 `missing_notice`（无重复 `MissingAssetNotice`），其余页面正文正常生成可下载草稿，`table_evidence` 中该表 `render_state="missing_notice"`，`validate_persisted_renderer_content` 通过。
  - 跨不同逻辑表组的异常 `block_ids` 或 `DocumentIntegrityError`/`TablePlaceholderError` 仍保持失败关闭，不误降级。
- [x] **AC5 → R4（巡检脚本严格门禁与向后兼容）**：
  - 零样本目录、基线交集为空、未传 `--filter` 但基线样本缺失、或新增样本 `persisted_ok=False` 时，`--fail-on-regression` 与 `--strict` 均返回非零退出码（`2`），并在 `summary.json`/`report.md` 准确输出 `gate_failures`；
  - 显式传入 `--filter` 且命中基线子集且全部通过无退化时，`--fail-on-regression` 返回 `0`（而 `--strict --baseline` 因基线缺项仍拒绝）；
  - 不传 `--fail-on-regression` / `--strict` 的既有探索调用行为保持不变。
- [x] **AC6 → R5（定向回归与文档同步）**：后端定向 `unittest`、前端 `vitest` + `build`、OpenAPI 检查均通过；同步更新 `.trellis/spec/` 与 `docs/api/document-jobs.md`。

## 不在本任务范围内

- **后续视觉与内容保留增强（第三批候选）**：运行期失败表的“逐格可读文本/译文转录 → 已有参考图/PDF 裁图 → 缺失提示”渐进保留阶梯、严格单栏开关、长图注按实际换行高度预算、极宽表可读性调优、`TableContextBuilder` 表格翻译上下文增强。
- 真实 MinerU / 真实翻译模型 / 线上 MySQL / Word 与 WPS 人工逐页视觉验收、全仓测试、GitHub Actions / 自动 CI、代码提交或推送。
