# 第一批 P1 修复实施与最小验证计划

## 当前阶段与实施准入条件

- [x] 完成源码实证排查与设计方案收敛（P1-1 + P1-2）
- [x] 创建 Trellis 任务 `11-30-p1-table-translation-and-review-binding`（当前状态：`planning`）
- [x] 完成 `prd.md`、`design.md`、`implement.md` 与 `implement.jsonl`/`check.jsonl` 准备
- [x] **等待用户审阅并确认本规划文档**（2026-11-30 已确认）
- [x] 取得确认后执行 `python3 ./.trellis/scripts/task.py start 11-30-p1-table-translation-and-review-binding` 再开始修改代码

---

## 实施顺序

### 阶段 1：P1-1 译后原生容错表 IR 认证与落盘前闭环校验

1. **`app/services/document_ir/table_structure_recovery.py`**
   - 将 `validate_structure_reviews` 中 `blocks` 改为保留真实索引 `(index, block)`。
   - 保持未翻译路径（`direct` 模式与译前源 IR）严格校验 `fragment.raw_html == block.html and bool(block.html)` 不变。
   - 新增私有纯校验函数 `_translated_native_html_matches_source(fragment, block, *, block_index, reason)`：在 `document.metadata.translation_item_scope == "annotations-v1"` 且 `document.metadata.translation_items_applied is True` 时，依次校验双侧 `build_render_table_grid` 无 `TableBuildError` / `table_html_removed_unsafe`、网格维度与单元格骨架 1-to-1 一致、非空单元格位图一致、`reason` 语义不变量（`invalid_table_merge` 保留 `_MERGE_DIAGNOSTICS`、`invalid_table_html` 不引入新合并瑕疵）、`<eq>` 数学子树逐字一致、以及 `BeautifulSoup(..., "html.parser")` 元素标签/属性骨架与非 `<eq>` 非空文本节点数一致。
2. **`app/domains/document_jobs/translation_execution/artifacts.py`**
   - 在 `ir_content = translated.model_dump_json(indent=2).encode("utf-8")` 后、登记 `document_ir` 文件前，执行 `DocumentIR.model_validate_json(ir_content)` 闭环重验；失败时按 `translation_validating` / `translation_failed` 安全失败收口并附脱敏失败证据，不登记不合格译后 IR。
3. **定向测试补齐**
   - 在 `tests/test_object_level_local_fallback.py` 或新增专用小测试模块 `tests/test_translated_native_table_structure_recovery.py` 中补充：
     - 单栏策略下 `rowspan="3"` 两行合并瑕疵表：`direct` 与 `en2zh`（受控本地翻译提供器）端到端均成功产出原生可编辑 Word，译文表含译文、`fragment.raw_html` 保持原文、`validate_persisted_renderer_content` 通过；
     - 单栏策略下隐式闭合 `invalid_table_html`（缺 `</table>`）表：`en2zh` 端到端通过；
     - 含 `<eq>` 数学子树与公式边界的合并瑕疵表：`en2zh` 端到端通过且 `<eq>` 完整保留；
     - 负面校验：`direct` 改写 `block.html` 拒绝；译后注入 `<script>`/`<img>`、增删行/改 `rowspan`、清空原非空格、篡改 `<eq>` 子树均抛出 `table_placeholder_integrity_failed`；翻译 fan-in 落盘前校验拦截异常并在 `translation_validating` 失败关闭。

### 阶段 2：P1-2 后端 `/quality/tables` 强绑定投影与 OpenAPI 同步

1. **`app/domains/document_jobs/views/quality_review.py`**
   - 新增 `DocumentQualityTableValueCellBindingResponse` 与 `DocumentQualityTableValueFragmentBindingResponse` 严格模型。
   - 在 `DocumentQualityTableItemResponse` 新增可选字段 `value_column_review_bindings`（`default=None, exclude_if=lambda value: value is None`）。
2. **`app/domains/document_jobs/quality_review_projection.py` & `app/domains/document_jobs/use_cases/quality_review.py`**
   - 在 `get_document_quality_tables` 读取 `source_file` 元数据摘要（仅在合法 `sha256:<64hex>` 时提取 `source_pdf_sha256`），随 `report_sha256` 与 `generation` 传入 `project_table_item`。
   - 在 `project_table_item` 中实现 `_project_value_column_review_bindings`，仅针对含活动待核定数值列发现或未解析项的原生表投影绑定映射，确保不修改 `value_column_findings`、`unresolved_value_columns` 与 `source_spans`。
3. **OpenAPI 快照与后端定向测试**
   - 执行 `scripts/ops/export_openapi.py` 刷新 `docs/api/openapi.json`。
   - 在 `tests/test_online_table_value_quality.py`（或新增 `tests/test_table_value_review_binding_api.py`）验证：有活动发现时返回完整 `value_column_review_bindings`（同页多表不同 `json_pointer`/`raw_html_sha256`/`content_sha256`）、无活动发现时省略该字段、不泄露原始 HTML/正文、既有断言零回归。

### 阶段 3：P1-2 前端强身份绑定、原子 JSON 导入与抽屉保护

1. **`frontend/src/api/types.ts`**
   - 同步 `DocumentQualityTableValueCellBindingResponse`、`DocumentQualityTableValueFragmentBindingResponse` 与 `DocumentQualityTableItemResponse.value_column_review_bindings`。
2. **`frontend/src/features/document-review/tableValueColumnReview.ts`**
   - 扩展 `TableValueFragmentDraft` / `TableValueCorrectionDraft` 增加 `provenanceBound`、`boundReportSha256`、`boundGeneration`、`cellId`。
   - 升级 `buildInitialFragmentDrafts` 消费 `value_column_review_bindings` 并校验 `report_sha256` / `generation` 一致性。
   - 重写 `applyProvenanceJsonToDrafts`：彻底移除“同页首个空项”和“数组下标”猜测逻辑，改为两阶段原子校验（按服务端绑定 `json_pointer` 精确匹配、校验 `fragment_id` 冲突、校验指纹/原列区间/报告摘要与代次/去重/禁止 `pdf_binding`，失败零脏写）。
   - 增强 `validateAndBuildTableValueReviews` 对报告/代次一致性与锁定身份字段完整性校验。
3. **`frontend/src/features/document-review/useTableValueColumnReview.ts`、`TableValueColumnReviewDrawer.vue`、`frontend/src/pages/DocumentReviewPage.vue`**
   - `open()` 接收当前 `reportSha256` 与 `generation`，检测代次不一致即阻止打开过期草稿；`applyImportedJson()` 透传报告与代次上下文。
   - 抽屉工具栏展示已绑定 `json_pointer` 与绑定状态标签；对 `provenanceBound` 片段锁定来源指纹与源格定位字段为只读，仅放开人工核定决策列。
   - `hydrateSourcePdfSha256` 仅在缺失时按需补全，不覆盖服务端已绑定摘要。
4. **前端定向单测**
   - 更新并扩展 `frontend/src/features/document-review/tableValueColumnReview.test.ts`：覆盖后端自动绑定直提、同页两表反序标准 JSON（无 `fragment_id`）精确回填、未绑定且无 `fragment_id` 拒绝、`fragment_id`/`json_pointer` 冲突拒绝、指纹或列区间不符原子拒绝、过期 `report_sha256`/`generation` 拒绝、重复目标拒绝与 `pdf_binding` 拒绝。

### 阶段 4：文档与 Spec 收口

- 按项目 `AGENTS.md` 对所有触碰的 Python/TS 代码注释、docstring、日志与错误提示做中文文档自检。
- 同步更新：
  - `.trellis/spec/backend/word-generation-rules.md`（补充译后原生容错表认证边界与 `/quality/tables` `value_column_review_bindings` 合同）；
  - `docs/api/document-jobs.md`（补充 `/quality/tables` `value_column_review_bindings` 说明）。

---

## 最小验证矩阵

| 编号 | 验证场景 | 预期结果 | 证据层级 |
| --- | --- | --- | --- |
| **V1** | 单栏策略下 `rowspan="3"`（2 行表）执行 `direct` 与 `en2zh` 完整本地任务流 | 两种模式均 `succeeded`，生成可下载原生可编辑 Word；`en2zh` 表内为译文、`fragment.raw_html` 保持原文、`validate_persisted_renderer_content` 通过 | 后端 `unittest`（正式 eager Worker + 受控本地翻译提供器） |
| **V2** | 单栏策略下隐式闭合 `invalid_table_html` 及含 `<eq>` 容错表执行 `en2zh` | `succeeded` 并产出原生译文表格，`<eq>` 数学节点未损坏 | 后端 `unittest` |
| **V3** | 负面安全校验：`direct` 改写 `block.html`；译后注入不安全标签/改跨度/增删行/清空非空格/改 `<eq>`；fan-in 落盘前不合法 IR | 均以 `table_placeholder_integrity_failed` 拒绝；fan-in 异常在 `translation_validating` 失败关闭 | 后端 `unittest` |
| **V4** | `GET /quality/tables` 同页多表存在待核定发现 vs 无发现 | 有发现表返回完整 `value_column_review_bindings`（同快照 `report_sha256`/`generation`/`json_pointer`/全部指纹）；无发现表省略该字段；旧 `value_column_findings`/`unresolved_value_columns` 零变化 | 后端 FastAPI `TestClient` 定向测试 |
| **V5** | OpenAPI 快照与前端合同一致性 | `check_openapi_export` 与 `check_frontend_contracts` 通过 | `tests.test_openapi_export` |
| **V6** | 前端同页两表 `[A(/0/0), B(/0/1)]` 反序导入无 `fragment_id` 标准 JSON `[B, A]` | B 精确绑定 B、A 精确绑定 A；展示值、参考图 `fragmentId` 与提交 `json_pointer` 100% 同对象 | 前端 Vitest 单测 |
| **V7** | 前端负例导入：未绑定无 `fragment_id`、冲突 `fragment_id`、指纹不符、列区间不符、过期 `report_sha256`/`generation`、重复目标、含 `pdf_binding` | 全部返回 `ok=false` 且零部分草稿修改 | 前端 Vitest 单测 |
| **V8** | 前端类型与 SFC 编译检查 | TypeScript + Vite 生产构建零报错 | `cd frontend && npm run build` |

---

## 最小执行命令（实施后执行，规划阶段不运行）

```bash
# 1. P1-1 后端定向测试
.venv/bin/python -m unittest -v \
  tests.test_translated_native_table_structure_recovery \
  tests.test_reviewable_table_structure_fallback \
  tests.test_object_level_local_fallback \
  tests.test_document_ir_translation

# 2. P1-2 后端定向测试与 OpenAPI 契约检查
.venv/bin/python -m unittest -v \
  tests.test_online_table_value_quality \
  tests.test_online_table_value_admin_api \
  tests.test_online_table_value_pdf_binding \
  tests.test_document_job_list_publish_light_check \
  tests.test_openapi_export.OpenAPIExportTests.test_export_openapi_writes_snapshot_and_check_passes

# 3. P1-2 前端定向单测与构建校验
cd frontend && npx vitest run src/features/document-review/tableValueColumnReview.test.ts
cd frontend && npm run build
```

---

## 评审门禁与回退点

- **不扩大范围**：不顺带修改 P2 分页/多片段恢复/巡检脚本，不运行全仓回归或发布聚合门禁，不自动提交或推送。
- **回退点**：
  - 阶段 1 与阶段 2/3 相互独立，可按阶段独立验证或回退；
  - 若阶段 2 新增字段导致任何既有契约断言冲突，先停下核对是否破坏历史合同，不通过放松既有测试强行通过。
- **未覆盖边界**（实施报告中须如实标注）：真实 MinerU 在线回调、真实翻译模型实译、浏览器 E2E 视觉验收与 Word/WPS 人工视觉验收不在本批离线最小验证范围内。

---

## 实施与验证记录（2026-11-30）

- [x] 阶段 1：`app/services/document_ir/table_structure_recovery.py`、`app/domains/document_jobs/translation_execution/artifacts.py`、`tests/test_translated_native_table_structure_recovery.py`。
- [x] 阶段 2：`app/domains/document_jobs/views/quality_review.py`、`app/domains/document_jobs/quality_review_projection.py`、`app/domains/document_jobs/use_cases/quality_review.py`、`docs/api/openapi.json`、`tests/test_table_value_review_binding_api.py`。
- [x] 阶段 3：`frontend/src/api/types.ts`、`frontend/src/features/document-review/tableValueColumnReview.ts`、`useTableValueColumnReview.ts`、`TableValueColumnReviewDrawer.vue`、`DocumentReviewPage.vue`、`tableValueColumnReview.test.ts`。
- [x] 阶段 4：同步 `.trellis/spec/backend/word-generation-rules.md` 与 `docs/api/document-jobs.md`。
- 实际执行命令与结果：
  - `.venv/bin/python -m unittest -v tests.test_translated_native_table_structure_recovery tests.test_translation_integrity_execution`：24 tests OK（此前同期运行 `tests.test_reviewable_table_structure_fallback`、`tests.test_object_level_local_fallback`、`tests.test_document_ir_translation` 35 项亦全部 OK）。
  - `.venv/bin/python -m unittest -v tests.test_table_value_review_binding_api tests.test_online_table_value_quality tests.test_online_table_value_admin_api tests.test_document_job_list_publish_light_check tests.test_openapi_export.OpenAPIExportTests.test_export_openapi_writes_snapshot_and_check_passes`：27 tests OK。
  - `.venv/bin/python -m unittest -v tests.test_table_value_review_binding_api tests.test_online_table_value_pdf_binding`：15 tests OK（`skipped=3`，均为缺少仓外真实样本/条件跳过项）。
  - `cd frontend && npx vitest run src/features/document-review/tableValueColumnReview.test.ts`：6/6 passed。
  - `cd frontend && npm run build`：`vue-tsc --noEmit && vite build` 通过。
  - 未提交、未推送、未归档。
