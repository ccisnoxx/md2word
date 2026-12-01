# 第三批实施计划：翻译超长单元拆分、表格上下文回退与大文档复核可用性（P1-05 / P1-06 / P2-06 / P2-07 / P2-08）

## 1. 变更边界声明（`trellis-before-dev`）

- **最小行为差距**：
  1. 单个超长翻译单元（段落或 HTML 表格单元格）编码后超出 `max_chars_per_request` 时在建批阶段直接抛出 `translation_request_budget_exceeded` 拖垮整份任务；单 item 批遇 Provider `finish_reason="length"` 截断无法继续细分重试；
  2. 表格翻译上下文缺少三态策略与逐表 `best_effort` 回退，单张异常/超宽表会拖垮整份文档且缺少覆盖率可观测指标；
  3. 大文档人工复核缺少直达定位端点（`?block=` 仅在首屏 50 条内查找）、首屏无全文档源页列表、每次翻页/切块重读全量 IR/AI 日志与全部预览 PNG；单张超大表 `Part(kind="table")` 撞 `MAX_RESPONSE_BYTES=1 MiB` 返回 `409 review_content_limit_exceeded`；全量 `ai_call_log` 累计超 `64 MiB` 连带清空原文/译文/表格/预览；
  4. 人工核定抽屉进入前顺序续拉全量 `/quality/tables`（约 2000 表即阻断），缺少服务端按待核定问题过滤与抽屉按需拉取片段参考图；
  5. 文档仅剩跨页多片段只读表格语义问题时，顶栏按钮仍显示“表格值列核定模式”，误导用户进入无提交项的编辑态。
- **真实所有权位置**：
  - 超长单元安全拆分、重组复核与分片审计：`app/core/config.py`、`app/composition/document_pipeline.py`、`app/domains/translation/{protected_tokens,item_splitter,validator,document_ir_translator,audit}.py`、`app/domains/document_jobs/translation_execution/{planning,provider_call,failure}.py`、`app/domains/document_jobs/{review_content,translation_qa}.py`、`app/services/renderer/render_event_summary.py`；
  - 表格上下文三态配置与逐表回退：`app/core/config.py`、`app/composition/document_pipeline.py`、`app/domains/translation/{table_context,document_ir_translator,audit}.py`、`app/services/renderer/render_event_summary.py`；
  - 大文档复核 Manifest、直达定位、预览降载与超大表瘦身：`app/core/config.py`、`app/domains/document_jobs/{review_manifest,review_content,preview_evidence,quality_review_router}.py`、`app/domains/document_jobs/views/quality_review.py`；
  - 服务端过滤与可操作/只读分离统计：`app/domains/document_jobs/{quality_review_router,quality_review_projection}.py`、`app/domains/document_jobs/use_cases/quality_review.py`、`app/domains/document_jobs/views/quality_review.py`；
  - 前端复核工作台与核定抽屉：`frontend/src/api/{types,documentJobs}.ts`、`frontend/src/features/document-review/{useDocumentReviewSession.ts,ReviewOutlinePane.vue,ReviewContentPane.vue,TableValueColumnReviewDrawer.vue}`、`frontend/src/pages/DocumentReviewPage.vue`、`frontend/src/utils/format.ts`。
- **明确不做**：
  - 不触碰第四批（P1-07/P1-08/P1-09/P2-10/P2-11/P2-12 删除状态机、S3 物理删除、孤儿对账、取消与启动就绪态）与第五批（P2-09 语料巡检扩建）；
  - 不新增 `.github/workflows`、GitHub Actions、分支保护或自动 CI 门禁；
  - 不做 SQLite / MySQL DDL 变更；
  - 不修改外部逻辑 `item_id`、批次树结构、`source_item_ledger` 结构或 `TranslationIntegrityEvidence` 顶层字段集合。

---

## 2. 有序实施清单

> 按依赖从“翻译核心纯算法与执行链路 → 表格上下文三态回退 → 复核后端索引与超大表解阻 → 质量表过滤与可操作统计 → OpenAPI / 前端工作台 / 文档与 Spec”顺序分 Phase A → E 推进；每阶段完成后即运行该阶段定向单测确认绿灯。

### Phase A：超长翻译单元内部安全拆分、截断自适应与分片审计聚合（P1-05）

- [x] **A1**：`app/core/config.py`、`app/composition/document_pipeline.py` 与 `app/services/renderer/render_event_summary.py`
  - 新增配置 `translation_oversized_item_policy: Literal["split_or_preserve", "strict"] = "split_or_preserve"` 与 `translation_max_chunks_per_item: int = Field(default=32, ge=2, le=256)`，透传至 `DocumentIRTranslationService`；
  - 在 `FIXED_FLAGS` 注册非阻断受控警告码 `translation_oversized_item_preserved_source`。
- [x] **A2**：`ProtectedTokenCodec` 跨度导出与纯确定性分片器 `app/domains/translation/item_splitter.py`
  - 在 `ProtectedTokenCodec` 上暴露只读 `protected_spans(text: str)` 方法，复用唯一 `_spans` 实现（绝不复制正则或替换逻辑）；
  - 实现 `TranslationItemChunk`、`ItemSplitPlan`、`plan_item_split(...)` 与 `reassemble_item_chunks(...)`：合并 `protected_spans` 与 `scan_math_spans(..., standalone_footnote_markers=True)` 构成不可分割原子区间，按 `换行 → 句末 → 标点 → 空白 → 纯自然语言字符` 优先级安全切分，确保每片编码后 `<= effective_chunk_max_chars` 且 `chunk.text.strip()` 非空、前后空白无损保留；
  - 处理不可拆超限原子与超 `max_chunks` 边界（`split_or_preserve` 返回 `mode="preserved_source"`，`strict` 返回失败信号由调用方抛 `translation_request_budget_exceeded`）。
- [x] **A3**：整项二次复核与统一执行路径（`validator.py`、`document_ir_translator.py`、`translation_execution/{planning,provider_call,failure}.py`）
  - 在 `TranslationIntegrityValidator` 新增 `validate_reassembled_item(source_item, restored_text)`：对拼接后的完整逻辑项重新 `encode` 并校验逐项技术 token inventory 与未拆原文 100% 一致，签发标准 `TranslationIntegrityEvidence`（`stage="restored"`、`item_count=1`、原逻辑项 `source_sha256`/`restored_sha256`）；
  - 更新 `build_translation_plan()`：单条超限 item 若 `plan_item_split` 返回 `chunked` 或 `preserved_source`，将其规划为独占单 item 批而非建批失败；
  - 在 `DocumentIRTranslationService` 与 `translation_execution/provider_call.py` 统一支持单 item 批的分片执行（整项术语匹配投影到各 chunk、保持 `segment_id == parent_item_id` 与真实偏移、逐 chunk 独立调 Provider + 独立验真 + 写分片 `ai_call_log`、全片成功后无损重组与整项复核）以及 `preserved_source` 零调用直通并登记 `translation_oversized_item_preserved_source` warning；
  - 修复 `app/domains/document_jobs/translation_execution/failure.py:66` 缺失 `_failure_policy as failure_policy` 导入隐患；为单 item 批遇 `suspected_truncation`（`finish_reason="length"`）开启可重试并按 `max_chars // (2 ** (attempt_count - 1))`（保底 `>= 512`）自适应分片重试。
- [x] **A4**：审计日志、复核证据与调试归档分片聚合（`audit.py`、`review_content.py`、`translation_qa.py`）
  - `audit.py` 的 `record_success` / `record_failure` 与 debug archive 新增可选顶层脱敏 `chunk_execution` 元数据（`parent_item_id`、`chunk_index`、`chunk_count`、`leading_ws`、`trailing_ws`）；
  - 升级 `review_content.py::_log_evidence()`：无 `chunk_execution` 保持 100% 原逻辑；含 `chunk_execution` 时按 `batch_id + attempt_count` 聚合核验 `0..K-1` 完整分片、全部 `passed`、并通过叶子 `translation_batch_result.json` 校验整项 `source_sha256`/`restored_sha256` 及去重聚合 `glossary_trace`；同步支持 `preserved_source` 零调用批的 `translation_batch_result.json` 证据校验；
  - 升级 `translation_qa.py::_read_debug_archive_texts()`：遇到 `chunk_execution` 按 `(parent_item_id, chunk_index)` 还原拼接完整原文/译文，不覆盖前片。
- [x] **A5**：新增定向测试 `tests/test_translation_oversized_item_split.py`（覆盖超长段落/超长 HTML 单元格、公式与技术 token 零劈裂、同步与 Worker 批次执行、`/review/blocks` 分片证据追溯、`translation_qa` 拼接还原、`suspected_truncation` 自适应缩片重试、`split_or_preserve` vs `strict`）。

### Phase B：表格翻译上下文三态策略与逐表 `best_effort` 回退（P2-06）

- [x] **B1**：配置三态化与向后兼容（`app/core/config.py`、`app/composition/document_pipeline.py`）
  - 新增 `translation_table_context_mode: Literal["off", "best_effort", "strict"] = "best_effort"`、`translation_table_context_max_table_chars: int = Field(default=64_000, ge=1024, le=2_000_000)`，保留兼容字段 `translation_table_context_enabled: bool | None = None` 与统一解析属性 `effective_translation_table_context_mode`；
  - `DocumentIRTranslationService.__init__` 接收 `table_context_mode` 与 `max_table_context_chars`，同时向后兼容既有关键字参数 `table_context_enabled: bool | None`。
- [x] **B2**：纯表级构建、逐表回退与覆盖率模型（`app/domains/translation/table_context.py`）
  - 引入不可变 `TableContextBuildResult`（`contexts`、`tables_total`、`tables_applied`、`tables_fallback`、`fallback_tables`、`fallback_reason_counts`）及固定原因码集合；
  - 在 `TableContextBuilder.build()` 仅依据整份 `document_ir` 与固定 `max_table_context_chars` 执行逐表判定（保证建批计划期与批执行期 100% 同构不漂移）：
    - `off`：直接返回空上下文；
    - `strict`：保留原单表映射异常或超预算即失败关闭行为；
    - `best_effort`：单表网格构建/表头复核/DOM↔Grid 映射失败或整表上下文超 `max_table_context_chars` 时仅跳过该表（同步跳过其单元格与表注释），同批与其他正常表继续享有上下文；
  - `encode_and_select(..., best_effort: bool)` 在 `best_effort=True` 下若单格/表注释最小上下文骨架超出剩余预算 `max_chars - body_len`，仅放弃该项上下文并计数 `table_context_item_budget_exceeded`，不阻断正文。
- [x] **B3**：审计摘要与非阻断警告透传（`document_ir_translator.py`、`audit.py`、`render_event_summary.py`）
  - `PreparedTranslationRequest` 新增内部 `table_context_summary`；`ai-call-log/v1` 顶层可选写入脱敏 `table_context` 摘要，保持 `TranslationIntegrityEvidence` 顶层结构零变化；
  - 在 `FIXED_FLAGS` 注册非阻断警告码 `table_context_unavailable`，存在表回退时写入批次事件与质量摘要。
- [x] **B4**：更新并扩充 `tests/test_translation_table_context.py`（既有严格模式断言显式锁定 `table_context_mode="strict"`；新增 `best_effort` 混排表逐表回退、超 `max_table_context_chars`、最小骨架超剩余预算、`off` 模式、旧布尔兼容及跨批计划/执行一致性断言）。

### Phase C：大文档复核直达定位、强身份 Review Manifest、预览降载与超大表解阻（P1-06 后端）

- [x] **C1**：强身份不可变 `ReviewManifest` 缓存（新增 `app/domains/document_jobs/review_manifest.py`、`app/core/config.py`）
  - `Settings` 新增 `review_manifest_cache_size: int = Field(default=16, ge=0, le=128)`（设 `0` 可瞬时关闭缓存）；
  - 实现 `ReviewManifestKey`（覆盖 `job_id`、代次、模式、源/终 IR 文件 ID+SHA-256、结果文件 ID+SHA-256、批次身份哈希、预览运行 ID/修订/尝试、降级链摘要）与线程安全有界 LRU `ReviewManifestCache`；
  - 每次命中缓存前严格保留租户权限校验与 `live_files` 实时状态/过期 TOCTOU 复核，任何文件变更即时失效。
- [x] **C2**：预览读路径降载（`app/domains/document_jobs/preview_evidence.py`）
  - 为 `read_current_preview_evidence(..., verify_page_images: bool = True)` 增加可选参数；`/review/blocks*` 读路径传 `verify_page_images=False`（仍强验 manifest、`page_mapping` 与 `preview.pdf` 元数据绑定，免去翻页/切块重读全部预览 PNG）；`/preview/pages/{n}` 与发布质量门禁保持默认 `True`。
- [x] **C3**：复核列表增强、直达定位端点与超大表/日志超限局部降级（`review_content.py`、`quality_review_router.py`、`views/quality_review.py`）
  - `GET /review/blocks` 新增可选参数 `table_id`、`q`（纳入游标 `filter_sha256`），响应新增向后兼容可选字段 `available_source_pages`、`problem_counts`、`review_manifest_sha256`；
  - 新增 `GET /review/blocks/locate`（支持 `block_id` / `table_id` / `source_page_index` + 同组筛选参数），返回 `DocumentReviewBlockLocateResponse`（含目标块、筛选序号、窗口 `page_cursor` / `next_cursor`、`prev_block_id`、`next_block_id`、`available_source_pages` 与 `window_items`），未命中返回 `404 review_block_not_found`；
  - `DocumentQualityTableItemResponse` 新增向后兼容可选字段 `detail_truncated`、`omitted_output_row_count`、`omitted_findings_count`；在 `review_content.py::_parts()` 实现 `_compact_table_part(..., max_part_bytes=256 * 1024)`，对超 `256 KiB` 的单表自动折叠 `outputs[*].rows` 与超 50 条发现，消除单表 `409 review_content_limit_exceeded`；
  - `review_content.py::_translation()` 捕获 `MAX_LOG_TOTAL_BYTES` 触发的 `_ContentLimit`，仅将 `translation` 批次日志组件局部降级为 `unavailable / review_content_limit_exceeded`，保留 `source_content`/`target_content`/`tables`/`preview` 正常返回。
- [x] **C4**：新增定向测试 `tests/test_large_doc_review_locate_and_limits.py`（覆盖 >150 块直达定位、窗口游标续拉、`available_source_pages`、`table_id`/`q` 过滤、Manifest 强键命中与文件变化即失效、跨租户/过期拒访、>1 MiB 超大表明细返回 200 与截断摘要、`ai_call_log` 累计超限局部降级）。

### Phase D：质量表服务端过滤与可操作/只读语义问题分离统计（P2-07 + P2-08 后端）

- [x] **D1**：`GET /quality/tables` 服务端过滤与单表发现分页（`quality_review_router.py`、`use_cases/quality_review.py`、`quality_review_projection.py`、`views/quality_review.py`）
  - 新增可选查询参数 `actionable: bool = False`、`finding_code: str | None = None`、`table_id: str | None = None`、`include_cell_grid: bool = True`、`findings_limit: int | None = None`、`findings_cursor: str | None = None`；
  - `TableCursor` 增加可选 `filter_sha256`（仅在非默认过滤时序列化，无过滤时与历史游标字节完全兼容）；`report` 始终保持整份文档权威统计。
- [x] **D2**：可操作与只读语义问题分离统计（`quality_review_projection.py`、`views/quality_review.py`、`use_cases/quality_review.py`）
  - 在 `DocumentQualityTableReportResponse` 与 `DocumentJobQualityResponse`（`GET /quality`）新增向后兼容可选统计 `table_semantics_actionable_findings_count: int = 0` 与 `table_semantics_readonly_findings_count: int = 0`（精确区分可提交的单片段表绑定发现与只读跨页多片段发现），原 `table_semantics_findings_count` 与 `table_semantics_confirmation_required` 合同保持不变。
- [x] **D3**：扩充后端测试 `tests/test_quality_review_pagination_and_semantics_state.py` 与 `tests/test_table_value_review_binding_api.py`（覆盖 >2200 表过滤直达、`actionable`/`finding_code`/`table_id`/`include_cell_grid`/`findings_limit`、`TableCursor.filter_sha256` 防篡改、可操作=0/只读=N 与混合态计数精确性）。

### Phase E：OpenAPI、前端复核工作台升级、文档与 Spec 同步

- [x] **E1**：刷新 OpenAPI 快照并验证
  - 运行 `.venv/bin/python scripts/ops/export_openapi.py` 刷新 `docs/api/openapi.json` 并核对 `export_openapi.py --check` 与 `tests.test_openapi_export`。
- [x] **E2**：前端 API 与会话层升级（`frontend/src/api/{types,documentJobs}.ts`、`frontend/src/features/document-review/useDocumentReviewSession.ts`、`frontend/src/utils/format.ts`）
  - 补充 `locateReviewBlock`、`listQualityTables` 过滤参数及新增可选字段类型；
  - `useDocumentReviewSession.ts` 实现：
    - `?block=` / `?table=` / `?page=` 深链接及同页路由变化自动调 `locateReviewBlock` 直达并选中高亮、联动预览；
    - `availableSourcePages` 优先消费后端全文档源页列表；
    - `stepBlock(+1)` 到达末尾且 `hasMoreBlocks` 时自动续拉下一页；
    - 核定抽屉独立按 `finding_code=value_column_span_ambiguous&include_cell_grid=false` 服务端分页拉取（解除 2000 表上限阻断），并提供继续加载剩余问题表与按需拉取当前片段参考图；
    - 暴露 `tableSemanticsActionableFindingsCount` 与 `tableSemanticsReadonlyFindingsCount`（兼容旧响应缺省回退）；
  - `utils/format.ts` 补齐 `translation_oversized_item_preserved_source` 与 `table_context_unavailable` 中文标签。
- [x] **E3**：前端视图与交互升级（`ReviewOutlinePane.vue`、`ReviewContentPane.vue`、`TableValueColumnReviewDrawer.vue`、`DocumentReviewPage.vue`）
  - `DocumentReviewPage.vue`：当 `tableSemanticsActionableFindingsCount === 0 && tableSemanticsFindingsCount > 0` 时按钮切换为只读语义 `查看表格语义问题（仅只读，N）`；存在可核定项时显示 `进入表格值列核定`；
  - `ReviewOutlinePane.vue`：支持全文档源页直达下拉与块/关键字快速搜索定位；
  - `ReviewContentPane.vue`：友好提示 `review_content_limit_exceeded`、处理 `table.detail_truncated` 并提供“展开更多发现”按需分页查询、对超大 `contentPairs`/发现列表默认折叠；
  - `TableValueColumnReviewDrawer.vue`：消费服务端过滤问题表流、支持“继续加载剩余问题表”与按需加载当前片段参考图。
- [x] **E4**：更新/补充前端定向单测与构建
  - `frontend/src/api/documentJobs.test.ts`
  - `frontend/src/features/document-review/useDocumentReviewSession.test.ts`
  - `frontend/src/features/document-review/tableValueColumnReview.test.ts`
  - `frontend/src/utils/format.test.ts`
  - 运行 `npm --prefix frontend run build` 确认类型与产物零错误。
- [x] **E5**：更新项目文档与 Trellis Spec + 触碰范围中文规范及 diff 审计
  - `docs/api/document-jobs.md`
  - `.trellis/spec/backend/translation-integrity-validator.md`
  - `.trellis/spec/backend/translation-batch-lifecycle.md`
  - `.trellis/spec/backend/runtime-configuration.md`
  - `.trellis/spec/backend/error-handling.md`
  - 核查所有新增/改动 Python/TS 注释、docstring、日志与错误文案符合中文与项目规范，复核 `git status` / `git diff`。

---

## 3. 既有测试合同调整说明

1. **因默认行为演进需精准对齐的既有测试**：
   - `tests/test_translation_table_context.py`（L248-253、L275-285）：原有测试验证“开启表格上下文时单表 DOM 映射不一致或超预算直接抛错失败”，因 P2-06 新增三态且默认 `best_effort`，原有严格失败断言需显式传 `table_context_mode="strict"` 保留严格模式契约，同时新增 `best_effort` 逐表回退与旧布尔参数兼容用例；
   - `tests/test_document_ir_translation.py` / `tests/test_translation_integrity.py`：若存在直接构造超 `max_chars` 单条纯自然语言文本并期望 `translation_request_budget_exceeded` 的用例，需按 P1-05 区分“可安全拆分文本 → 自动分片成功”与“显式 `oversized_item_policy="strict"` 不可拆超限 → `translation_request_budget_exceeded`”；
   - `frontend/src/features/document-review/useDocumentReviewSession.test.ts`：对齐核定抽屉改为直接走服务端过滤参数调用 `listQualityTables`、深链接走 `locateReviewBlock` 及按钮可操作/只读文案分离断言。
2. **新增核心回归测试模块**：
   - `tests/test_translation_oversized_item_split.py`（P1-05）
   - `tests/test_large_doc_review_locate_and_limits.py`（P1-06）

---

## 4. 定向最小验证命令清单

```bash
# 1. Python 语法与导入冒烟
.venv/bin/python -m compileall -q app scripts/dev

# 2. Phase A：超长翻译单元拆分、截断重试、完整性与分片审计
.venv/bin/python -m unittest \
  tests.test_translation_oversized_item_split \
  tests.test_document_ir_translation \
  tests.test_translation_integrity \
  tests.test_translation_integrity_execution \
  tests.test_translation_batch_workflow \
  tests.test_translation_batch_failure_semantics \
  tests.test_formula_translation_boundary

# 3. Phase B：表格翻译上下文三态与逐表回退
.venv/bin/python -m unittest \
  tests.test_translation_table_context \
  tests.test_p1_translation_batch_diagnostics

# 4. Phase C & D：大文档复核直达定位、Manifest、超大表解阻与服务端过滤/只读统计
.venv/bin/python -m unittest \
  tests.test_large_doc_review_locate_and_limits \
  tests.test_document_job_review_blocks_api \
  tests.test_quality_review_pagination_and_semantics_state \
  tests.test_table_value_review_binding_api \
  tests.test_preview_page_mapping

# 5. OpenAPI 契约核对
.venv/bin/python scripts/ops/export_openapi.py --check
.venv/bin/python -m unittest tests.test_openapi_export

# 6. 前端定向单测与构建
npm --prefix frontend run test:unit -- \
  src/api/documentJobs.test.ts \
  src/features/document-review/useDocumentReviewSession.test.ts \
  src/features/document-review/tableValueColumnReview.test.ts \
  src/utils/format.test.ts
npm --prefix frontend run build
```

---

## 5. 高风险文件、质量门禁与回滚点

- **高风险文件**：
  - `app/domains/translation/document_ir_translator.py`、`table_context.py` 与 `translation_execution/provider_call.py`（必须守住“计划期与执行期表上下文决策完全一致”、“逻辑 `item_id` 零变化”与“`TranslationIntegrityEvidence` 结构零漂移”三条底线）；
  - `app/domains/document_jobs/review_content.py`、`review_manifest.py` 与 `preview_evidence.py`（必须守住强身份复合键、实时 `live_files` 过期/权限检查与不破坏历史未分片 `ai_call_log` 校验）；
  - `app/domains/document_jobs/views/quality_review.py`（`extra="forbid", strict=True`，所有新字段必须提供安全默认值或 `exclude_if`，防止破坏 OpenAPI 与历史序列化契约）。
- **紧急回滚开关（零 DDL、无需数据迁移）**：
  - `TRANSLATION_OVERSIZED_ITEM_POLICY=strict`：不可拆超限单元退回失败关闭；
  - `TRANSLATION_TABLE_CONTEXT_MODE=off`（或 `strict`）：即时关闭表格上下文或恢复严格模式；
  - `REVIEW_MANIFEST_CACHE_SIZE=0`：即时关闭进程内 `ReviewManifest` 缓存退回无缓存逐次构建。
- **进入 Phase 2（`task.py start`）前的确认门禁**：
  - [x] 用户审阅并明确批准本任务 `prd.md`、`design.md`、`implement.md` 及两项策略确认点；
  - [x] `python3 ./.trellis/scripts/task.py validate 12-02-batch3-translation-and-large-doc-review` 通过。
