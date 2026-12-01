# 第一批 P1 修复：译后原生容错表 IR 认证与人工表格核定身份绑定

## 目标

围绕当前 `main` 基线（`14e2d859`）审查确认的两项 P1 问题，完成第一批定向修复，确保：

1. **P1-1（原生容错表 + 翻译后 IR 认证）**：在 `single_column_flow/v1` 单栏策略下，包含合并瑕疵或隐式闭合 HTML 但已被容错保留为 `preserved_as="native"` 的表格，在经过正式翻译后能够通过 `DocumentIR` 认证并生成可下载的译文 Word 内部草稿（同时保留既有质量告警/阻断信号），不再在渲染准备阶段整份失败。
2. **P1-2（人工表格值列核定身份绑定）**：补齐后端 `/quality/tables` 到前端核定抽屉的稳定来源身份映射，彻底消除前端导入 `table-value-column-review/v1` JSON 时按“同页首个空项”或“数组下标”猜测绑定导致的“界面展示表 A、实际提交修改表 B”风险。

## 背景与源码实证

### 问题一（P1-1）：复杂容错表直转成功，翻译后整份失败

- **实证链路**：
  - `app/domains/document_jobs/execution.py` 在单栏策略下已对非 `direct` 翻译模式开启 `reviewable_table_structure=(direct or single_column) and replay is None` 与 `allow_missing_asset_notices=single_column and replay is None`。
  - `app/services/document_ir/mineru_converter.py` 将 `prefer_native_merge_repair=allow_missing_asset_notices` 传入 `preserve_table_structures`，使含合并瑕疵（`table_span_invalid` / `table_span_collision` / `table_span_out_of_bounds`）且未发生不安全标签移除的表格（以及隐式闭合的 `invalid_table_html`）以 `preserved_as="native"` 登记到 `document.metadata.table_structure_reviews`。
  - 翻译阶段在 `app/domains/translation/document_ir_translator.py` 中仅替换 `block.html` 的非 `<eq>` 文本节点并保持 `fragment.raw_html` 不变；`app/domains/document_jobs/translation_execution/artifacts.py` 落盘译后 `document_ir_v2.json` 时直接 `model_dump_json()`，未执行完整 `DocumentIR` 重读校验。
  - 进入渲染阶段后，`app/domains/document_jobs/render_execution.py` 调用 `DocumentIR.model_validate_json(ir_bytes)` → `app/services/document_ir/models.py` → `app/services/document_ir/table_structure_recovery.py::validate_structure_reviews`，硬性要求 `fragment.raw_html == block.html`，导致合法翻译即触发 `TablePlaceholderError("table_placeholder_integrity_failed")`；且早于对象级恢复循环，整份任务以 `render_failed` 终止。
- **核心约束**：禁止通过把译文回写到 `fragment.raw_html` 来绕过报错——`fragment.raw_html` 是源表验证、表证据与复核原译文对比的不可变来源证据。

### 问题二（P1-2）：人工核定 JSON 导入可能错绑到同页其他表格

- **实证链路**：
  - 后端标准模型 `app/services/document_ir/table_value_column_review.py::TableValueColumnReview`（`table-value-column-review/v1`）配置 `extra="forbid"` 且不含 `fragment_id`，依赖 `source_pdf_sha256`、`content_list_sha256`、`page_index`、`json_pointer`、`raw_html_sha256` 与逐格 `source_row_index`/`source_cell_index`/`content_sha256` 定位目标。
  - 后端 `GET /api/v1/document-jobs/{job_id}/quality/tables` 的当前投影（`app/domains/document_jobs/quality_review_projection.py`、`views/quality_review.py`）仅返回 `fragment_id`、`table_id`、`value_column_findings` 与 `unresolved_value_columns`，未暴露 `json_pointer`、`raw_html_sha256`、`content_list_sha256` 与逐格 `content_sha256`（尽管这些不透明定位和摘要字段均已存在于已认证的 `table-evidence.json` 报告中）。
  - 前端 `frontend/src/features/document-review/tableValueColumnReview.ts::applyProvenanceJsonToDrafts` 在缺少 `fragment_id` 时退化为“同页第一个 `jsonPointer` 为空的草稿”或“数组下标 `fragments[index]`”，导致同页多表反序导入时把表 B 的 `json_pointer` 与指纹写进表 A 的草稿；而 `TableValueColumnReviewDrawer.vue` 仍按原 `fragmentId` 展示表 A 的参考图与数值，后端 `table_value_generation.py` 则按载荷里的 `json_pointer` 改写表 B，后端哈希校验无法察觉“前端看 A、提交改 B”。

## 需求

1. **R1 原生容错表译后 IR 认证（P1-1）**：
   - `fragment.raw_html` 保持不可变，继续作为源表验证、证据归属和复核对照的权威来源。
   - 非译后 IR（`direct` 模式及翻译前源 IR，`translation_items_applied` 非 `True`）继续执行 `fragment.raw_html == block.html` 严格相等校验，不放宽直转安全边界。
   - 译后 IR（`translation_item_scope == "annotations-v1"` 且 `translation_items_applied is True`）对 `TableStructureReview(preserved_as="native")` 改用结构与受保护 DOM 骨架等价认证，同时覆盖 `invalid_table_merge` 与 `invalid_table_html` 两类容错原生表；任何非法结构篡改、不安全标签注入、单元格清空或 `<eq>` 数学子树破坏仍必须以 `table_placeholder_integrity_failed` 拒绝。
2. **R2 译后 IR 落盘前契约闭环（P1-1）**：
   - 翻译 fan-in 阶段在登记译后 `document_ir_v2.json` 前必须执行 `DocumentIR` 重读校验，确保不合格译后 IR 在 `translation_validating` 阶段失败关闭，不再带着损坏 IR 进入 `rendering`。
3. **R3 后端人工核定身份绑定投影（P1-2）**：
   - `GET /api/v1/document-jobs/{job_id}/quality/tables` 从同一已认证 `table-evidence` 快照为含有效待核定数值列发现的原生表投影强绑定来源映射，明确关联当前 `report_sha256`、`generation`、`table_id`、`fragment_id`、`page_index`、`json_pointer`、`raw_html_sha256`、`content_list_sha256`、`source_pdf_sha256`、`normalizer_version` 以及逐格 `finding_id`/`cell_id`/`source_row_index`/`source_cell_index`/`content_sha256`/`original_column_range`。
   - 仅暴露不透明指纹与零基结构索引，不泄露原始 HTML、正文、存储路径或内部凭据；不得破坏既有 `value_column_findings`、`unresolved_value_columns`、`source_spans` 字段结构及历史无发现表响应形状。
4. **R4 前端强身份绑定与原子去猜测导入（P1-2）**：
   - 前端打开核定抽屉时自动消费后端同快照绑定映射，使展示表、参考图、数值、来源指纹与提交目标天然锁定为同一对象；已绑定的来源指纹和源格定位字段在抽屉中保持只读，避免人工误改指向其他表。
   - 彻底移除 `applyProvenanceJsonToDrafts` 中的“同页首个空 `jsonPointer`”与“数组下标”猜测匹配逻辑。
   - JSON 导入采用严格唯一匹配与全量原子校验：支持标准 `table-value-column-review/v1`（无需 `fragment_id`）按已绑定 `json_pointer` 精确匹配；遇无法唯一确定目标、重复目标、`fragment_id` 与 `json_pointer` 冲突、指纹/原列区间不符、报告摘要或代次过期、包含 `pdf_binding` 等任一异常时整批拒绝且不产生部分脏写。
5. **R5 兼容与权限边界**：
   - 不改变 `POST /api/v1/document-jobs/{job_id}/new-generation` 的 `require_admin_user` 鉴权、试点公司白名单、`direct` 模式限制、UUID 幂等对账与服务端 `verify_report` 复核合同。
   - 同步更新 `docs/api/openapi.json` 快照与 `frontend/src/api/types.ts`，保持前后端契约一致。
   - 不引入新数据库表/列、新第三方依赖、新环境变量或自动 CI/GitHub Actions。
6. **R6 范围控制**：
   - 本任务仅覆盖第一批 P1-1 与 P1-2，不扩大至 P2 项或无关重构。

## 验收标准

- [x] **AC1 → R1（合并瑕疵表翻译端到端通过）**：`single_column_flow/v1` 下含 `rowspan` 越界（如 2 行表内 `rowspan="3"`）的复杂表，通过正式翻译链路（`en2zh`，使用受控本地翻译提供器）执行完成后任务状态为 `succeeded`，生成可下载的原生可编辑译文 Word 草稿，表格内为译文，`fragment.raw_html` 仍保持原始英文 HTML，`table_structure_reviews` 与质量状态/告警标记按原合同保留，且 `validate_persisted_renderer_content` 通过。
- [x] **AC2 → R1（隐式闭合 HTML 表翻译通过）**：`single_column_flow/v1` 下含隐式闭合 `invalid_table_html`（如缺失 `</table>`）并保留为 `preserved_as="native"` 的表格，经正式翻译后同样通过 IR 重读认证与渲染，生成译文原生表格。
- [x] **AC3 → R1/R2（译后篡改与直转严格边界拒绝）**：
  - `direct` 模式或未译源 IR 修改 `block.html` 仍抛出 `table_placeholder_integrity_failed`。
  - 译后 IR 对 `preserved_as="native"` 表注入不安全标签（如 `<script>`/`<img>`）、增删行/改跨度、清空原非空单元格、或修改 `<eq>` 数学子树时，均被 `validate_structure_reviews` 拒绝。
  - 翻译 fan-in 阶段若产生不合法 IR，在 `translation_validating` 阶段失败关闭且不推进到 `rendering`。
- [x] **AC4 → R3（后端 `/quality/tables` 绑定投影契约）**：
  - 存在有效待核定数值列发现的原生表返回 `value_column_review_bindings`，内含与当前报告一致的 `report_sha256`、`generation`、`fragment_id`、`json_pointer`、`raw_html_sha256`、`content_list_sha256`、`source_pdf_sha256` 与逐格 `content_sha256` / `original_column_range`。
  - 无待核定发现的表格省略该字段；既有 `value_column_findings` 与 `unresolved_value_columns` 字段形状与旧测试断言保持完全一致。
  - `docs/api/openapi.json` 与 `check_openapi_export` / `check_frontend_contracts` 一致通过。
- [x] **AC5 → R4（同页多表反序导入精确绑定与歧义拒绝）**：
  - 同页两张待核定表（界面顺序 A、B，导入标准 `table-value-column-review/v1` JSON 顺序为 B、A 且无 `fragment_id`）：在后端提供绑定映射时，精确将 B 回填至 B、A 回填至 A，界面展示表、参考图、数值与提交目标完全一致。
  - 当草稿未获得服务端绑定且导入 JSON 未显式提供唯一 `fragment_id` 时，拒绝导入（`ok=false`）且零局部修改。
  - 遇到 `fragment_id` 与 `json_pointer` 冲突、指纹（`raw_html_sha256`/`content_list_sha256`/`source_pdf_sha256`/`content_sha256`）或 `original_column_range` 不符、重复目标、未知单元格、过期 `report_sha256`/`generation` 或含 `pdf_binding` 时，整批拒绝且不污染任何草稿字段。
- [x] **AC6 → R4（交互式 UI 锁定与只读保护）**：已由后端绑定来源的片段，打开核定抽屉即可直接点选目标值列并提交（无需手工粘贴哈希），且来源指纹与源格定位字段锁定不可误改。
- [x] **AC7 → R5/R6（定向回归与文档对齐）**：P1-1 与 P1-2 对应后端定向 `unittest`、前端 `vitest` + `build` 及 OpenAPI 导出检查通过；同步更新相关 `.trellis/spec/` 与 `docs/api/document-jobs.md` 说明。

## 不在本任务范围内

- 第二批 P2 项：长文档 >100 项复核分页（`next_cursor` 消费与报告级语义确认标志）、多片段逻辑表对象级恢复与渐进降级阶梯、`scripts/dev/run_corpus_audit.py` 严格退出码门禁。
- `TableContextBuilder` 表格翻译上下文增强、严格单栏开关、长图注按实际换行测量。
- 真实 MinerU / 真实翻译供应商 / 真实 MySQL 线上验收、全仓测试、自动 CI/GitHub Actions、代码提交或推送。
