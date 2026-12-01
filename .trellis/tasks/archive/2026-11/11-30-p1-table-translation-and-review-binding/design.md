# 第一批 P1 修复技术设计（P1-1 + P1-2）

## 1. 总体边界与唯一 Owner 划分

本批修改跨越两条独立链路，分别保持单一权威 owner，不引入新服务层或重复校验器：

| 链路 | 唯一权威 Owner | 涉及文件 |
| --- | --- | --- |
| **P1-1 译后原生容错表 IR 认证** | `app/services/document_ir/table_structure_recovery.py::validate_structure_reviews` | `table_structure_recovery.py`、`translation_execution/artifacts.py` |
| **P1-2 人工核定身份绑定（后端）** | `app/domains/document_jobs/quality_review_projection.py` + `views/quality_review.py` + `use_cases/quality_review.py` | `views/quality_review.py`、`quality_review_projection.py`、`use_cases/quality_review.py`、`docs/api/openapi.json` |
| **P1-2 人工核定身份绑定（前端）** | `frontend/src/features/document-review/tableValueColumnReview.ts`（纯契约） + `useTableValueColumnReview.ts`（会话状态） | `api/types.ts`、`tableValueColumnReview.ts`、`useTableValueColumnReview.ts`、`TableValueColumnReviewDrawer.vue`、`DocumentReviewPage.vue` |

---

## 2. P1-1 设计：译后原生容错表 IR 认证与落盘前闭环

### 2.1 数据流与故障定位

```text
MinerU ZIP
  └─ mineru_converter.convert_zip(..., reviewable_table_structure=True, allow_missing_asset_notices=True)
       └─ preserve_table_structures(..., prefer_native_merge_repair=True)
            ├─ fragment.raw_html = <原文 HTML>（不可变）
            ├─ block.html        = <原文 HTML>
            ├─ fragment.structure_recovery = None
            └─ metadata.table_structure_reviews.append(TableStructureReview(reason="invalid_table_merge"|"invalid_table_html", preserved_as="native"))
  └─ translation_execution (fan-in)
       ├─ TranslationIntegrityValidator.validate_persisted(...)  # 核对 ID、技术 Token、占位符计数
       ├─ DocumentIRTranslationService.apply_replacements(...)   # 仅修改 block.html 中非 <eq> 文本节点；置 translation_items_applied=True
       ├─ service.confirm_ledger_result(...)                     # 核对列表与注释账本
       └─ artifacts.py: translated.model_dump_json() -> 落盘     # [缺口1] 未做 DocumentIR.model_validate_json 自检
  └─ render_execution.py
       ├─ DocumentIR.model_validate_json(ir_bytes)
       │    └─ validate_structure_reviews(self)
       │         └─ [故障点] fragment.raw_html == block.html     # 译文 HTML 必然不等于原文 HTML -> TablePlaceholderError
       └─ render loop (对象级/页级恢复)                          # 尚未进入即已失败
```

### 2.2 方案权衡

| 维度 | 方案 A（推荐）：原文严格相等 + 译后结构/DOM 骨架等价认证 + 落盘前闭环重验 | 方案 B：在 `TableStructureReview` 新增 `translated_html_sha256` 字段 |
| --- | --- | --- |
| **IR Schema 兼容性** | **零 schema 变更**，`TableStructureReview` 与 `source_integrity`、`base_quality` 序列化完全不变 | 需改 `TableStructureReview` 模型及所有消费方，且涉及旧 IR 兼容分支 |
| **来源不可变性** | `fragment.raw_html` 保持原值，源表验证/复核原译文对比零漂移 | 同左 |
| **防篡改强度** | 重读时无状态直接对比 `fragment.raw_html` 与 `block.html` 的规范化网格、单元格骨架、非空位图、不安全标签、`<eq>` 子树与 DOM 标签树 | 若仅由 IR 自身携带 hash，篡改同文件时可同步改写 hash；仍须做结构校验 |
| **实现复杂度** | 局部集中在 `table_structure_recovery.py` 与 `artifacts.py`，复用现有 `build_render_table_grid` 与 `BeautifulSoup` | 跨 `models.py`、`document_ir_translator.py`、`integrity.py`、`base_quality.py` 多处改动 |

**决策**：采用 **方案 A**。这与项目内已有先例保持一致：
- `app/services/document_ir/table_figure.py` 以 `translation_item_scope == "annotations-v1" and translation_items_applied is True` 区分原文与译后认证分支；
- `app/services/renderer/logical_table_plan.py` 对 `covered_owners` 译后表通过对比 `fragment.raw_html` 与 `block.html` 的规范化网格坐标进行结构认证。

### 2.3 `validate_structure_reviews` 精确认证规则

在 `app/services/document_ir/table_structure_recovery.py` 中：

1. 将块索引表调整为 `blocks = {block.id: (index, block) for index, block in enumerate(document.blocks)}`，以便传入真实 `block_index`。
2. 定义是否处于已认证译后状态：
   ```python
   translated = (
       document.metadata.translation_item_scope == "annotations-v1"
       and document.metadata.translation_items_applied is True
   )
   ```
   > 安全性说明：`models.py` 已强制校验 `translation_item_scope is None` 时 `translation_items_applied` 不得非空，因此 `direct` 任务与未翻译源 IR 均不可能进入 `translated=True` 分支。
3. 当 `review.preserved_as == "native"` 时：
   - 先核对公共不变量：`binding is None and review.reason in {"invalid_table_html", "invalid_table_merge"} and fragment.structure_recovery is None and bool((block.html or "").strip()) and bool((fragment.raw_html or "").strip())`。
   - **分支 1（未翻译或文本完全一致快速路径）**：若 `fragment.raw_html == block.html`，直接通过（`direct` 模式、未译源 IR、以及不含可译文本节点的表均走此分支）。
   - **分支 2（译后视图结构与 DOM 等价认证）**：仅当 `translated is True` 时，调用纯函数 `_translated_native_html_matches_source(fragment, block, block_index=index, reason=review.reason)`，全部满足以下 6 项不变量方可通过，否则抛出 `TablePlaceholderError("table_placeholder_integrity_failed")`：
     1. **双侧网格可解析且无不安全剔除**：分别对 `source_block = block.model_copy(update={"html": fragment.raw_html})` 与 `block` 调用 `build_render_table_grid(..., block_index=index, header_review=fragment.header_review)`；任一抛出 `TableBuildError`、维度 `<= 0`、或诊断中出现 `table_html_removed_unsafe` 立即失败。
     2. **网格维度与单元格骨架 1-to-1 一致**：
        - `(raw_result.grid.rows, raw_result.grid.columns) == (cur_result.grid.rows, cur_result.grid.columns)`；
        - 两者的单元格列表长度一致，且每个单元格的 `(source_row_index, source_cell_index, row, column, rowspan, colspan, is_header)` 逐项相等。
     3. **非空单元格位图一致**：每个对应单元格的 `any(run.source.strip() for run in cell.runs)` 布尔值逐格一致（防止译后恶意清空原非空格或向空位注入内容）。
     4. **结构复核原因语义保持**：
        - 若 `reason == "invalid_table_merge"`：`raw_codes` 与 `cur_codes` 均必须仍包含 `_MERGE_DIAGNOSTICS`（防止合并瑕疵表被替换为完全不同的结构）。
        - 若 `reason == "invalid_table_html"`：允许 `BeautifulSoup` 序列化合法补齐隐式闭合标签（如缺失的 `</table>`），因此不要求 `cur_codes` 保留 `table_html_implicit_close`，但 `cur_codes` 不得新增 `_MERGE_DIAGNOSTICS` 或 `table_html_removed_unsafe`。
     5. **`<eq>` 数学子树逐字保留**：用与 `_replace_html_text_nodes` 相同的 `BeautifulSoup(..., "html.parser")` 解析 `fragment.raw_html` 与 `block.html`，校验 `[str(node) for node in raw_soup.find_all("eq")] == [str(node) for node in cur_soup.find_all("eq")]`。
     6. **DOM 元素树与非 `<eq>` 文本节点数量一致**：
        - 提取规范化元素骨架 `[(tag.name, tuple(sorted((k, tuple(v) if isinstance(v, list) else v) for k, v in tag.attrs.items()))) for tag in soup.find_all(True)]`，要求 `raw_soup` 与 `cur_soup` 完全一致（由于 `_replace_html_text_nodes` 只替换 `NavigableString` 且 `BeautifulSoup` 在首次解析时即闭合隐式标签，二次解析元素骨架恒等；任何新增/删改标签或属性均会被拦截）。
        - 提取非 `<eq>` 非空文本节点计数（`sum(1 for node in soup.find_all(string=True) if str(node).strip() and node.find_parent("eq") is None)`），要求双侧相等。

### 2.4 翻译落盘前闭环重验与下游验证

- 在 `app/domains/document_jobs/translation_execution/artifacts.py` 生成 `ir_content = translated.model_dump_json(indent=2).encode("utf-8")` 之后、`register_generated_content` 之前，执行 `DocumentIR.model_validate_json(ir_content)`：
  - 若捕获 `TablePlaceholderError` / `DocumentIntegrityError` / `ValueError`，直接走 `translation_validating` 阶段的 `mark_failed(..., failed_stage="translation_validating", error_code="translation_failed", ...)` 安全失败收口，不登记破损译后 IR，不推进到 `rendering`。
- **下游全链路兼容性确认**（经本轮核验均无需改动）：
  - `logical_table_plan.py`：`single_column_flow/v1` 下 `repair_merge_geometry=True`，对译后 `block.html` 执行几何容错修复并产生 `table_merge_geometry_repaired` 警告；`value_column_review` 仅在 `direct` 模式启用，不受影响。
  - `table_evidence.py`：源验证基于 `fragment.raw_html`（未变），原生渲染基于译后 `block.html`（已修复几何并写入 Word），`validate_persisted_renderer_content` 重算完全闭合。
  - `base_quality.py`：`table_structure_reviews` 中 `preserved_as="native"` 保留 `warning` 级别与原 `reason`（若源表本身含 `table_span_out_of_bounds` blocker，由 `table_evidence` 决定 `quality_status="blocked"`，与 `direct` 模式表现一致）。
  - `review_content.py`：继续从 `fragment.raw_html` 读原文、从 `block.html` 读译文，原译文对照完全保真。

---

## 3. P1-2 设计：人工表格值列核定的强身份绑定

### 3.1 现状错绑路径与设计原则

```text
当前缺陷路径：
GET /quality/tables  ──(缺 json_pointer / raw_html_sha256 / content_list_sha256 / content_sha256)──▶ 前端草稿仅知 fragmentId + pageIndex
                                                                                                              │
导入无 fragment_id 的标准 JSON [表B(/0/1), 表A(/0/0)] ──▶ 按“同页首个空项 / 数组下标”猜中 ──▶ 表A草稿被写入表B的 /0/1
                                                                                                              │
Drawer 按表A的 fragmentId 展示 A 参考图与数值 ──▶ 用户按 A 选择列 ──▶ POST /new-generation 按 /0/1 改写表 B！
```

**修复原则**：
1. 后端是“报告 / 代次 / 片段 / 源格 / 指纹”映射的**唯一权威来源**，且必须与 `value_column_findings`、`unresolved_value_columns` 来自**同一已认证读取快照**。
2. 前端彻底消除一切位置猜测（同页顺序、数组下标），改由稳定身份（后端绑定的 `json_pointer` + 摘要集合；无服务端绑定时仅限显式唯一 `fragment_id`）匹配。
3. 任何无法唯一确定目标、指纹冲突、代次/报告过期、重复目标或含 `pdf_binding` 的导入，必须**整批原子拒绝**且保持草稿零变更。

### 3.2 后端 API 契约扩展（方案对比与选型）

对比“在 `GET /quality/tables` 新增可选字段 `value_column_review_bindings`”与“新增独立接口 `GET /quality/tables/value-column-review-template`”：
- **选用在 `GET /quality/tables` 增加可选 `value_column_review_bindings`**：
  - 与 `source`、`report.report_sha256`、`value_column_findings`、`unresolved_value_columns` 共享同一次 `get_table_evidence` + `finish_review_read` 原子快照，天然消除跨请求代次错位；
  - 零新增 HTTP 路由、零重复 `verify_report()` 磁盘/对象存储读取；
  - 所有所需字段（`source_content_sha256`、`normalizer_version`、`fragment.json_pointer`、`fragment.page_index`、`fragment.raw_html_sha256`、`cell.source_row_index`、`cell.source_cell_index`、`cell.content_sha256`）均已在 `TableEvidenceReport` 内存中，`source_pdf_sha256` 仅从已有的 `file_repository.get_document_file(job.source_file_id)` 读取元数据摘要；
  - 使用 `exclude_if=lambda value: value is None`：仅当表格存在活动待核定数值列发现或未解析项时输出，**不修改 `value_column_findings`、`unresolved_value_columns`、`source_spans` 任何已有字段**，既有测试与历史调用方 100% 向后兼容。

#### 新增严格响应 DTO（`app/domains/document_jobs/views/quality_review.py`）

```python
class DocumentQualityTableValueCellBindingResponse(QualityReviewModel):
    """当前报告中单个待核定数值单元格的权威来源定位与内容摘要。"""

    finding_id: QualityId
    cell_id: QualityId
    source_row_index: QualityCount
    source_cell_index: QualityCount
    content_sha256: QualityHash
    original_column_range: tuple[QualityCount, QualityCount]


class DocumentQualityTableValueFragmentBindingResponse(QualityReviewModel):
    """当前报告、代次与原生表片段的权威核定绑定，不含原始 HTML 或正文。"""

    schema_version: Literal["table-value-column-review/v1"] = "table-value-column-review/v1"
    report_sha256: QualityHash
    generation: QualityCount
    table_id: QualityId
    fragment_id: QualityId
    page_index: QualityCount
    json_pointer: Annotated[str, Field(pattern=r"^/(?:content_list/)?(?:0|[1-9][0-9]*)(?:/(?:0|[1-9][0-9]*))?$")]
    raw_html_sha256: QualityHash
    content_list_sha256: QualityHash
    source_pdf_sha256: QualityHash | None = None
    normalizer_version: Literal["table-html/v1"] = "table-html/v1"
    cells: list[DocumentQualityTableValueCellBindingResponse] = Field(min_length=1)
```

在 `DocumentQualityTableItemResponse` 新增：
```python
value_column_review_bindings: list[DocumentQualityTableValueFragmentBindingResponse] | None = Field(
    default=None, exclude_if=lambda value: value is None,
)
```

#### 后端投影逻辑（`app/domains/document_jobs/quality_review_projection.py` & `use_cases/quality_review.py`）

1. `get_document_quality_tables` 读取 `source_file = self.file_repository.get_document_file(job.source_file_id)`，若 `source_file.checksum_sha256` 符合 `sha256:<64hex>` 则提取 64 位小写 hex 作为 `source_pdf_sha256`（否则为 `None`），并随 `report_sha256=evidence.report_sha256`、`generation=job.retry_count` 传入 `project_table_item(...)`。
2. `project_table_item` 内新增 `_project_value_column_review_bindings(...)`：
   - 仅当 `render_state == "native"`、`report_sha256` 有效、`validation.source_content_sha256` 有效、`validation.normalizer_version == "table-html/v1"`，且该表存在活动 `value_column_findings` 或 `unresolved_value_columns` 时生成；否则返回 `None`。
   - 从 `validation.fragments` 按 `fragment_id` 索引（要求 `html_state == "present"`、`page_index is not None`、`raw_html_sha256` 非空、`json_pointer` 非空），从 `validation.cells` 按 `cell.id` 索引取得 `source_row_index`、`source_cell_index`、`content_sha256` 与 `(column, column + colspan)`。
   - 汇总该表所有活动待核定 finding（优先覆盖 `value_column_findings` 与 `unresolved_value_columns` 的并集，按 `finding_id` 去重），按 `fragment_id` 分组并按源顺序输出；若某个片段下无有效可绑定格则不输出该片段。
   - `source_pdf_sha256` 字段缺失时仍保留其余 100% 完整的片段和单元格指纹（由前端 `filesApi.get` 或绑定逻辑兜底补齐）。
   - 安全说明：所有字段均为不透明哈希或零基整数/JSON Pointer，符合 `TableFragmentReference` 无原文泄露合同，且不弱化 `POST /new-generation` 的 `require_admin_user` / 试点名单 / 服务端复核。

### 3.3 前端状态绑定、原子导入与 UI 锁定设计

#### 1) 草稿模型（`frontend/src/features/document-review/tableValueColumnReview.ts`）

在 `TableValueFragmentDraft` 中新增显式绑定元信息（保持提交载荷 `ManualTableValueColumnReviewRequest` 字段 100% 不变）：
- `provenanceBound: boolean`：标识是否已由当前报告的服务端 `value_column_review_bindings` 锁定身份。
- `boundReportSha256: string | null` 与 `boundGeneration: number | null`：锚定草稿所属报告与代次。
- 在 `TableValueCorrectionDraft` 新增 `cellId: string | null` 与 `provenanceBound: boolean`，同时保留原始锁定值以便提交前自检无漂移。

#### 2) 初始草稿构建（`buildInitialFragmentDrafts`）

签名扩展为兼容可选上下文参数：
```ts
export type TableValueDraftContext = {
  sourcePdfSha256?: string;
  reportSha256?: string | null;
  generation?: number | null;
};
```
（兼容旧调用方传 `string` 第二个参数或对象参数，或统一收口内部全部调用方。）
- 构建时优先索引每个表返回的 `value_column_review_bindings`：
  - 若上下文提供了 `reportSha256` 或 `generation`，且 `binding.report_sha256 !== context.reportSha256` 或 `binding.generation !== context.generation`，则认为报告已过期，**拒绝预绑定**（标记上下文不匹配并在抽屉提示刷新）。
  - 绑定一致时，将 `jsonPointer`、`rawHtmlSha256`、`contentListSha256`、`sourcePdfSha256`（若后端已给）、`pageIndex` 以及逐格 `sourceCellIndex`、`contentSha256`、`rangeStart`、`rangeEnd` 直接写入草稿，并置 `provenanceBound = true`。
  - 参考图、表标题、展示数值与 `jsonPointer`/指纹全部由同一 `fragmentId` + `findingId` 唯一关联。

#### 3) 去猜测化原子 JSON 导入（`applyProvenanceJsonToDrafts`）

彻底删除旧的“同页首个未填 `jsonPointer`”与“数组下标 `fragments[index]`”回退，改为**两阶段原子校验 → 提交**：

- **阶段 A：结构与时效性预检**
  1. 解析 JSON，支持单对象、数组、以及 `{ table_value_column_reviews: [...], report_sha256?, generation? }` 包装对象；若外层或任一项携带 `report_sha256` / `generation` 且与当前会话上下文不符，立即返回 `{ ok: false, error: "导入 JSON 对应的报告摘要或任务代次已过期，请刷新后重新导出。" }`。
  2. 检查每个条目的 `schema_version`（若提供必须为 `"table-value-column-review/v1"`）、`normalizer_version`（若提供必须为 `"table-html/v1"`），并继续严禁任何 correction 含 `pdf_binding` 键。

- **阶段 B：唯一身份匹配与一致性核对（写入暂存计划，不修改原 `fragments`）**
  对导入列表中的每一项 `entry`：
  1. 解析 `entryFragmentId`（若存在）、`entryPointer = entry.json_pointer?.trim()`、`entryPageIndex`、`entryRawHtmlHash`、`entryContentListHash`、`entryPdfHash`。
  2. **目标片段唯一解析规则**：
     - 若存在 `entryFragmentId`：按 `item.fragmentId === entryFragmentId` 查找唯一草稿 `byFragmentId`；找不到则拒绝。
     - 若存在 `entryPointer`：在所有 `item.provenanceBound && item.jsonPointer === entryPointer` 的草稿中查找 `byPointer`；若命中 `> 1` 个则拒绝（数据异常）。
     - 联合裁决：
       - 若两者都存在且指向不同草稿 → **冲突拒绝**（`fragment_id` 与 `json_pointer` 指向不同表格片段）。
       - 若目标为 `byPointer` 或 `byFragmentId` 唯一确定 → 选定 `target`。
       - 若两者皆未唯一命中（例如：草稿未绑定服务端映射且 JSON 不含 `fragment_id`，或 `entryPointer` 未命中当前报告中任何已绑定片段）→ **拒绝导入**，明确提示“无法唯一匹配目标表格片段，请确认导入 JSON 与当前报告一致”。
  3. **禁止重复目标**：同一 `target.fragmentId` 在单次导入中出现多次 → 拒绝。
  4. **不可变来源核对**（当 `target.provenanceBound === true` 时全部强制一致；当 `target.provenanceBound === false` 时只允许在显式 `fragment_id` 唯一匹配且不与已有非空指纹冲突时补填）：
     - `entryPointer`（若有）须等于 `target.jsonPointer`；
     - `entryPageIndex`（若有）须等于 `target.pageIndex`；
     - `entryRawHtmlHash`（若有）须等于 `target.rawHtmlSha256`；
     - `entryContentListHash`（若有）须等于 `target.contentListSha256`；
     - 若 `target.sourcePdfSha256` 已知且 `entryPdfHash` 存在，须完全一致。
  5. **逐格核定校验**（当 `entry.corrections` 为数组时）：
     - 每条 `corr` 必须具备合法非负整数 `source_row_index` 与 `source_cell_index`；在 `target.corrections` 中查找精确匹配 `item.sourceRowIndex === rowIndex && item.sourceCellIndex === cellIndex`（仅当草稿未绑定且 `item.sourceCellIndex === null` 时才允许按唯一行匹配，若同行命中多条则因歧义拒绝）。
     - 未命中或同一单元格在导入 JSON 中重复 → 拒绝。
     - 若 `matched.provenanceBound === true`：
       - `corr.content_sha256`（若有）必须等于 `matched.contentSha256`；
       - `corr.original_column_range`（若有）必须等于 `[matched.rangeStart, matched.rangeEnd]`；
     - 若提供 `corr.target_column`，须落在目标列区间 `[rangeStart, rangeEnd)` 内；若提供 `corr.target_header`，须属于 `TABLE_VALUE_TARGET_HEADERS`。
  6. 记录待应用补丁计划。

- **阶段 C：原子提交**
  - 仅当所有条目及所有单元格校验 100% 通过后，遍历暂存计划一次性更新草稿字段（对已绑定草稿仅更新人工决策字段 `enabled`、`targetColumn`、`targetHeader` 及缺失的 `sourcePdfSha256`，不覆盖已锁定的 `jsonPointer`/`rawHtmlSha256`/`contentListSha256`/`contentSha256`/`pageIndex`/`rangeStart`/`rangeEnd`），返回 `{ ok: true, appliedFragments, appliedCorrections }`。
  - 若任何一步失败，直接返回 `{ ok: false, error, appliedFragments: 0, appliedCorrections: 0 }`，确保所有草稿保持导入前原样。

#### 4) 抽屉 UI 与会话接线（`useTableValueColumnReview.ts` / `TableValueColumnReviewDrawer.vue` / `DocumentReviewPage.vue`）

- `DocumentReviewPage.vue::openTableValueReviewDrawer` 将 `tablesResponse.value?.items ?? []`、`expectedSource.value` 以及 `{ reportSha256: tablesResponse.value?.report?.report_sha256 ?? null, generation: tablesResponse.value?.source?.generation ?? expectedSource.value.generation }` 一并传入 `tableValueReview.open(...)`。
- 若 `tablesResponse.value?.source?.generation` 与 `expectedSource.value.generation` 不一致，直接提示来源代次已变化并阻止打开过期草稿。
- `TableValueColumnReviewDrawer.vue`：
  - 在参考图工具栏明确同时展示 `activeFragment.fragmentId`、`activeFragment.jsonPointer`（若已绑定）与源页码，便于人工对照核验；
  - 对 `activeFragment.provenanceBound === true` 的片段，将 `source_pdf_sha256`（已存在时）、`content_list_sha256`、`raw_html_sha256`、`json_pointer` 以及已绑定单元格的 `source_cell_index`、`rangeStart`、`rangeEnd`、`content_sha256` 输入框设为只读/禁用，并标明“已由当前报告自动绑定”；
  - JSON 导入仍保留，用于运维/CLI 导出的核定决策一键回填，且导入前/后都受上述强身份与原子校验保护。
- `hydrateSourcePdfSha256` 仅在存在缺少 `sourcePdfSha256` 的片段时发起 `filesApi.get`，避免冗余请求，且不覆盖后端已绑定的有效值。

---

## 4. 兼容、风险与回退边界

- **向后兼容**：
  - 历史无 `table_structure_reviews` 的 IR 与全部 `direct` 任务走原有代码路径，无任何行为漂移。
  - 历史无待核定数值列发现的 `/quality/tables` 响应不包含 `value_column_review_bindings` 键；有发现的响应仅新增可选字段，不改旧字段类型或名称。
  - 若前端临时连接尚未升级的旧后端（无 `value_column_review_bindings`），手工逐字段填写和携带显式 `fragment_id` 的导入仍可用，但无 `fragment_id` 的猜测导入会被安全拒绝，不再静默错绑。
- **部署与回退**：
  - 无数据库迁移、无存储格式迁移、无数据回填。
  - 若需要回退：代码回退即可恢复原状（注意回退会重新暴露两项 P1 缺陷）；已按新逻辑生成并通过实物验证的译文 DOCX 与报告完全符合现有 `table-evidence/v1` 与 `renderer-content/v2` 契约，可由旧版读路径正常读取（除重读译后含原生容错表的 IR 会受旧校验限制）。
- **OpenAPI 与规范同步**：
  - 实施阶段通过 `scripts/ops/export_openapi.py` 刷新 `docs/api/openapi.json` 并核验 `check_openapi_export` 与 `check_frontend_contracts`；
  - 同步更新 `.trellis/spec/backend/word-generation-rules.md`（TABLE-004 / TABLE-005 对应段落）与 `docs/api/document-jobs.md`（`/quality/tables` 新增 `value_column_review_bindings` 契约说明）。
