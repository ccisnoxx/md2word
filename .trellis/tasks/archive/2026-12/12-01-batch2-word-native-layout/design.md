# 第二批技术设计：Word 原生排版增强（P2-01 ~ P2-05 与 B2-06）

## 1. 总体架构与核心不变量

第二批所有改造严格围绕“**单一真相源（Plan → Writer → Verifier）**”与“**零历史产物破坏**”两大工程底线展开：

```mermaid
flowchart TD
    A["MinerU 包 / DocumentIR"] --> B["artifact_validator.py<br/>R5 入库头检与受控缩放<br/>(保留源 SHA256 + image_asset_downscaled)"]
    B --> C["table_structure_recovery.py<br/>R6 失败表阶梯回退<br/>native → ref/crop → editable_transcript → missing_notice"]
    C --> D["render_preparation.py<br/>单遍预检 + 冻结 TableLayoutPolicy"]
    D --> E["render_plan.py<br/>R1 单表横向单栏节调度<br/>R2 冻结 TableUnitPlan.layout_policy<br/>R3 列宽/字号驱动行高 row_cant_split"]
    E --> F["word_renderer / native_table_renderer / image_renderer<br/>R4 组图长图注估算解耦 (single_column_readable/v2)<br/>R5 组级/流式释放与 DOCX 媒体总量守卫"]
    F --> G["table_content_evidence / image_evidence / content_contract<br/>三方实物验真 + 旧产物版本向下兼容"]
```

### 全批不可违背的 5 条红线

1. **历史持久化零漂移**：
   - `legacy_source_layout/v1` 与旧持久化产物（无 `TableUnitPlan.layout_policy`、旧 `sizing_policy="single_column_readable/v1"`、无 `wide_table_landscape_enabled`）继续走各自原版本验真分支，历史 `plan_sha256`、`render_inputs_sha256` 与 `docx_quality["table_observations"]` 结构零变化。
2. **严格单栏零双栏不变量保持**：
   - R1 横向节始终是**横向单栏节**（`<w:cols w:num="1"/>`，`<w:pgSz w:orient="landscape"/>`），绝不引入 `w:cols w:num > 1` 或 `w:br w:type="column"`。
3. **图片校验和不弱化（`IMAGE-001`）**：
   - 任何受控缩放/重编码均在入库登记 `DocumentIRAsset` 与计算 `checksum_sha256` 之前完成；渲染期绝不静默篡改已登记资产字节绕过 `image_evidence.py` 校验和检查。
4. **阻断门禁不弱化**：
   - `editable_transcript` 虽显著提升人工可编辑性，但仍属结构异常回退，强制锁定 `quality_status="blocked"`、`delivery_status="internal_draft"`，不可直接正式发布。
5. **无正文泄露与零 DDL**：
   - 转录文本只存于 `DocumentIRBlock.text`，不进入 `metadata`、`quality_summary`、`TableStructureReview` 或普通事件；本批不改动 SQLite/MySQL DDL。

---

## 2. 模块级详细设计

### 2.1 R1 + R2 + R3：表格可读性预算、单表横向单栏节、`TableLayoutPolicy` 冻结与列宽驱动行高分页

#### 2.1.1 唯一共享纯算法（`app/services/renderer/table_renderer.py`）

新增 4 个纯确定性函数，供计划（`render_plan.py`）、写者（`native_table_renderer.py`）和校验（`table_content_evidence.py` / `content_contract.py`）共同消费：

1. `section_usable_dimensions_emu(page_setup, *, landscape: bool) -> tuple[int, int]`
   - 从 `TemplatePageSetupConfig`（缺省 A4 `210mm × 297mm` 与默认页边距）确定性计算纵向/横向单栏正文区的 `(usable_width_emu, usable_height_emu)`，与 `page_layout_renderer._configure_layout_page_section` 共用同一短边/长边公式。
2. `estimate_table_min_readable_width_emu(grids, columns, *, font_size_pt: float, cell_margin_dxa: int | None) -> int`
   - 仅当 `columns >= WIDE_TABLE_LANDSCAPE_MIN_COLUMNS`（默认 `8`，避免 2～7 列常规表因单条超长 URL/型号误切横向）时计算各列最小可读宽度：
     - 统计每列最大不可拆 token 宽权 `max_unbreakable[c]` 与代表内容行宽 `p85_line_w[c]`；
     - 单列最小可读宽度 `col_min_emu[c] = clamp(half_em_emu * min(max_unbreakable[c] + 1.5, 22.0) + 2 * margin_emu + padding_emu, MIN_READABLE_COL_EMU, MAX_TOKEN_COL_EMU)`（其中 `half_em_emu = font_size_pt * 12700 * 0.54`，`MIN_READABLE_COL_EMU = Mm(10)`，`MAX_TOKEN_COL_EMU = Mm(38)`）；
     - 汇总 `required_width_emu = sum(col_min_emu)`。
   - **方向与告警裁决**（仅在 `layout_strategy == "strict_single_column/v1"` 且 `wide_table_landscape_enabled=True` 生效）：
     - `required_width_emu <= portrait_usable_w` → `orientation = "portrait"`, `wide_table_warning = False`；
     - `portrait_usable_w < required_width_emu <= landscape_usable_w` → `orientation = "landscape"`, `wide_table_warning = False`；
     - `required_width_emu > landscape_usable_w` → `orientation = "landscape"`, `wide_table_warning = True`（采用最小字号与最窄边距 `40 dxa`，附加警告 `table_wide_exceeds_landscape`）。
3. `estimate_wrapped_line_count(text: str, *, cell_inner_width_emu: int, font_size_pt: float) -> int`
   - 按显式 `\n` 分段，逐段确定性模拟折行：
     - `half_em_emu = font_size_pt * 12700 * 0.54`；
     - `line_capacity = max(2.0, cell_inner_width_emu / half_em_emu)`；
     - CJK 宽字符（`east_asian_width in {"W", "F"}`，权 2）任意字符边界可折行；ASCII/数字/符号连续 token（逐字符权 1）优先在空白处折行，单 token 超过 `line_capacity` 时按 `ceil(token_w / line_capacity)` 强制折行。
4. `plan_row_cant_split_by_layout(fragment_plans, header_rows, *, column_widths_emu, cell_margin_dxa, font_size_pt, line_spacing, usable_height_emu) -> tuple[bool, ...]`
   - 常量阈值：
     - `line_height_emu = font_size_pt * 12700 * max(1.15, line_spacing)`
     - `vertical_padding_emu = int(Twips(80))`（上下边距 40+40 dxa）
     - `ROW_SPLIT_RATIO = 0.35`（普通行超页高 35% 放开分页）
     - `ROW_SPLIT_MIN_LINES = 6`（单格估算折行 >= 6 行放开分页，与既有 6 行显式换行阈值一致）
     - `ROW_MUST_SPLIT_RATIO = 0.75`（超页高 75% 强制放开分页）
     - `MERGED_ROW_MUST_SPLIT_RATIO = 0.65`（`rowspan > 1` 所在行若行内非跨行单元格或跨行总高超阈值，放开分页防溢出）
   - 表头行（`output_row < header_rows`）恒为 `True`；其余行按实际列宽、边距、字号与译后文本计算 `estimated_row_height_emu` 决策。

#### 2.1.2 `RenderPlanV2` 冻结模型与节调度（`app/services/renderer/render_plan.py`）

- 新增严格合同模型 `TableLayoutPolicy(RenderContract)`：
  ```python
  class TableLayoutPolicy(RenderContract):
      policy_version: Literal["table-layout-policy/v1"] = "table-layout-policy/v1"
      width_strategy: Literal["content_driven", "five_column_weighted", "equal_or_minimum"]
      page_orientation: Literal["portrait", "landscape"]
      usable_width_emu: int
      column_widths_emu: list[int]
      header_rows: int
      row_cant_split: list[bool]
      cell_margin_dxa: int | None = None
      font_size_pt: float | None = None
      wide_table_warning: bool = False
  ```
- 在 `TableUnitPlan` 上增加可选字段：
  - `layout_policy: TableLayoutPolicy | None = Field(default=None, exclude_if=lambda value: value is None)`
- 在 `RenderPlanV2` 上增加可选策略标记（仅当启用宽表横向时序列化，避免旧快照哈希变化）：
  - `wide_table_landscape_enabled: bool = Field(default=False, exclude_if=lambda value: not value)`
- **节调度改造（零空白页 + 页眉页脚继承）**：
  - `build_render_plan` 先为每个 `TableRenderUnit` 计算 `TableLayoutPolicy`（含 `page_orientation`）；
  - 在生成 `sections` 与 `operations` 时追踪当前节方向 `current_orientation` 与当前节是否已写入任何正文块 `section_has_body`：
    - 当即将发射某个 `logical_table` 且目标方向 `target_orientation != current_orientation`：
      - 若 `not section_has_body`（例如文档首块就是超宽表）：原地将当前首节 `sections[-1].orientation = target_orientation` 并更新对应 `configure_page(landscape=...)`，不新增空白前导节；
      - 否则：发射 `section(start="new_page", columns=1, landscape=(target_orientation == "landscape"))` + `configure_page(landscape=...)`；
    - 当后续非表/普通表正文需要回到 `portrait` 而当前节是 `landscape` 时，发射 `section(start="new_page", columns=1, landscape=False)` + `configure_page(landscape=False)`；
    - 若超宽表是文档最后一块正文，不追加尾部纵向节，杜绝末页空白；
    - `word_renderer._dispatch_operation` 在创建 `WD_SECTION_START.NEW_PAGE` 新节后显式确保 `section.header.is_linked_to_previous = True` 与 `section.footer.is_linked_to_previous = True`。
- **同步 `RenderDecisionV2.table_policy`**：
  - 对属于 `TableUnitPlan` 的决策项，将其 `decision.table_policy` 同步改写为 `layout_policy` 的真实字段（`width_strategy`、`page_orientation`、`header_rows`、`cell_margin_dxa`、`font_size_pt`、`wide_table_warning`、`cant_split_rows_summary`），彻底消除过时误导字段。

#### 2.1.3 Writer 与三方验真（`native_table_renderer.py`, `table_content_evidence.py`, `content_contract.py`, `render_evidence.py`）

- **Writer**：`native_table_renderer._render_native_unit` 在 `contract.layout_policy is not None` 时直接读取 `column_widths_emu`、`row_cant_split`、`cell_margin_dxa`、`header_rows` 与 `font_size_pt` 写入 OOXML，不再另起炉灶重算。
- **实物校验与持久化兼容**：
  - `build_v2_content_evidence` 接收可选 `render_plan`（生成期传 `render_result.plan`，持久化恢复传 `metadata.get("render_plan")`）；
  - 当 `unit_plan.layout_policy` 存在时：
    1. 独立使用 `document_ir` + `plan.sections`（`page_setup`）+ `plan.styles["table_content"]` + `plan.layout_strategy` + `plan.wide_table_landscape_enabled` 重算预期 `TableLayoutPolicy`，验证 `unit_plan.layout_policy == expected`（防篡改计划）；
    2. 校验实际 DOCX `w:tblGrid/w:gridCol/@w:w` 与 `column_widths_emu` 逐列一致（dxa 精确匹配）、`w:tblHeader` 与 `header_rows` 一致、`w:cantSplit` 与 `row_cant_split` 逐行一致、表所属实际 `w:sectPr` 方向与 `page_orientation` 一致；
    3. 若 `layout_policy.wide_table_warning` 为 `True`，在表格证据中登记非阻断 warning `table_wide_exceeds_landscape`（`base_quality` 记入 `warning_count`，不阻断内部草稿）。
  - 当旧产物 `unit_plan.layout_policy is None`（或 `render_plan` 缺失）时，沿用历史 `unit.row_cant_split` 与原校验分支，历史件 100% 兼容。

---

### 2.2 R4：组图与长图注分页解耦（`image_evidence.py`, `image_renderer.py`）

1. **版本化缩放策略**：
   - 新增常量 `SINGLE_COLUMN_SIZING_POLICY_V2 = "single_column_readable/v2"`，保留 `SINGLE_COLUMN_SIZING_POLICY = "single_column_readable/v1"` 供历史报告验证。
   - `new_image_report` 在 `is_single_column_strategy(layout_strategy)` 时写入 `inputs["sizing_policy"] = SINGLE_COLUMN_SIZING_POLICY_V2`。
   - `verify_image_report` 对单栏策略接受 `{SINGLE_COLUMN_SIZING_POLICY, SINGLE_COLUMN_SIZING_POLICY_V2}`，并严格按报告自身声明的 `sizing_policy` 分派验证逻辑（绝不以 v2 规则去否定已存 v1 报告）。
2. **确定性图注高度估算器 `estimate_caption_layout(annotations, slot_width_emu, caption_style)`**：
   - 使用 `caption_style` 冻结的 `font_size`（默认 `9.0 pt`）、`line_spacing`（默认 `1.15`）、`space_before`、`space_after` 与 `estimate_wrapped_line_count`，精确计算每条图注的折行数和总高度 `total_caption_height_emu`、总折行数 `total_caption_lines`。
3. **组图长图注自动解耦（`v2` 专属）**：
   - 常量：
     - `GROUP_MAX_CAPTION_LINES_PER_MEMBER = 5`
     - `GROUP_MAX_CAPTION_HEIGHT_RATIO = 0.30`
     - `GROUP_MAX_TOTAL_ROW_HEIGHT_RATIO = 0.85`
     - `SINGLE_COLUMN_GROUP_MIN_IMAGE_HEIGHT_EMU = int(Cm(2.5))`
   - 对计划为 `group` 的 span，在 `image_renderer._render_image_span`（及 `verify_image_report` 重验）中检查每张成员图：
     - 用 `slot["inner_width"]` 估算 `caption_lines` 与 `caption_height_emu`；
     - 计算无高限时的宽比例图高 `prop_h = round(decoded.px_height * (slot["inner_width"] / decoded.px_width))` 与扣除图注后的 `avail_h = effective_height - caption_height_emu - cell_tb_margin`；
     - 实际图高 `fitted_h = min(prop_h, avail_h)`；
     - 若任一成员满足 `caption_lines >= 5` 或 `caption_height_emu > effective_height * 0.30` 或 `fitted_h + caption_height_emu + cell_tb_margin > effective_height * 0.85` 或（当 `prop_h >= 2.5cm` 时）`fitted_h < max(2.5cm, prop_h * 0.45)` → 整组确定性降级为 `single_sequence`，原因码 `"caption_height_unfit"`。
4. **单图长图注高度预留与 `keep_with_next` 释放（`v2` 专属）**：
   - `image_available_height(..., annotations=..., available_width_emu=..., caption_style=..., sizing_policy=...)`：
     - `v1` 沿用旧公式 `min(0.25 * effective_height, annotation_count * 0.7cm)`；
     - `v2` 使用 `min(int(effective_height * 0.35), total_caption_height_emu)`。
   - 当 `mode == "single_sequence"` 且 `v2` 且 `total_caption_lines >= 6`（或 `total_caption_height_emu > effective_height * 0.25`）时：
     - 图片段仍保持 `keep_with_next = True`（至少带住首条图注标题不孤立）；
     - 多条图注之间释放 `keep_with_next = False`（不再把后续长说明死锁在同一页），`verify_image_report` 在 `v2` 下按同一纯函数核验 `_keep_next`。

---

### 2.3 R5：图片像素数、解码内存与媒体总量双层硬预算（`config.py`, `artifact_validator.py`, `image_renderer.py`, `render_preparation.py`, `image_evidence.py`, `errors.py`）

1. **统一配置对象 `ImageResourceBudget`**：
   - 由 `Settings` 构造并经 `app/composition/document_pipeline.py` 同步注入 `MinerUToDocumentIRService`（`MinerUArtifactValidator`）与 `DocumentIRWordRenderer`（`DocumentIRRenderOptions.image_budget`），确保入库与渲染读取同一组边界值。
   - 默认值：
     - `max_image_pixels = 25_000_000`（硬炸弹红线仍为 PIL `89_478_485`，超过硬红线直接拒收不缩放）
     - `max_image_width = 12_000`
     - `max_image_height = 12_000`
     - `max_image_decoded_bytes = 64 * 1024 * 1024`（按 `w * h * bytes_per_pixel(mode)` 在 `load()` 前估算）
     - `max_image_group_bytes = 32 * 1024 * 1024`
     - `max_docx_media_bytes = 128 * 1024 * 1024`
2. **第一层（入库受控缩放 `artifact_validator.py`）**：
   - 打开图像头信息读取 `(w, h, mode)`，先检验硬炸弹上限（超限即拒收，不调用 `load()`）；
   - 若超过 `ImageResourceBudget` 任一单图软限（像素/宽/高/估算解码字节）：
     - 计算确定性等比缩放因子 `scale = min(max_w/w, max_h/h, sqrt(max_pixels/(w*h)), sqrt(max_decoded/(w*h*bpp)))`，向下取整得到 `(new_w, new_h)`（保底 `>= 1`）；
     - 仅在通过硬红线后解码并使用 `Image.Resampling.LANCZOS` 确定性缩放，保留 DPI，无时间戳重新编码为 PNG（含透明通道或非 JPEG 源）或确定性 JPEG（`quality=90, optimize=False, subsampling=0` 无 EXIF 时间戳）；
     - 校验输出受 `python-docx` 支持且不超过 `max_file_bytes`，记录 `downscaled_from = {"format": ..., "width": w, "height": h, "sha256": orig_sha256}` 至资产元数据，并以受控 warning 码 `image_asset_downscaled` 记入验证报告（`base_quality` 记为非阻断 warning）。
   - 若缩放后仍超 `max_file_bytes` 或无法编码，沿用原 `invalid_image_asset` 失败路径。
3. **第二层（渲染期头检、组级降级与累计媒体上限）**：
   - `image_renderer.py`：
     - `mode == "group"` 检查组内全部图片原始字节之和 `<= budget.max_image_group_bytes` 且估算解码字节之和 `<= budget.max_image_decoded_bytes`；超限时确定性退为 `single_sequence`（原因码 `"image_group_budget_exceeded"`，在 `single_column_readable/v2` 下由 `verify_image_report` 独立验证）并立即清空预加载列表；
     - `mode == "single_sequence"` 逐图按需 `image_loader(asset)` → 头检/checksum/写入 → 立即释放引用，将峰值内存降至单图级；
     - 单图超 `max_image_pixels` / `max_image_width` / `max_image_height` / `max_image_decoded_bytes`（例如历史或手工构造 IR 未经入库缩放）时，在 `preflight_single_column_render_objects` 与 `image_renderer.py` 均抛出受控 `ImageRenderError("image_budget_exceeded")`；
     - `_RenderContext` 维护 `embedded_media_bytes: int = 0`（统计正文图片、占位图、页眉 Logo 累计字节）；写入前预判 `embedded_media_bytes + len(content) > budget.max_docx_media_bytes` 时抛出 `DocumentIntegrityError("DocumentIR→DOCX", {"blocking_quality_flags": ["ir_docx_integrity:docx_media_budget_exceeded"]})` 失败关闭，杜绝 Worker OOM 或静默丢尾图。

---

### 2.4 R6：失败表可编辑逐格转录回退（B2-06）

1. **触发与优先级阶梯（仅单栏策略族）**：
   - 转换期（`table_structure_recovery.py`）：
     1. 可原生建表或可无损修复合并格 → `preserved_as = "native"`；
     2. 存在合法 MinerU 参考图或成功源 PDF 裁图 → `preserved_as = "reference_image"` / `"pdf_crop"`（完整保留 `TABLE-004` 既有合同）；
     3. 无可用源图，且 `extract_editable_table_transcript(raw_html)` 提取出非空可读文本行 → **`preserved_as = "editable_transcript"`**；
     4. 无可用源图且无可读文本（空表）→ `preserved_as = "missing_notice"`。
   - 渲染期（`render_execution.py` 预检/写期对象级局部降级）：
     - 当 `block.html` 触发白名单内可恢复表格异常（如非法 XML 控制字符、不支持嵌套结构、`TableRenderError`）时，优先尝试 `extract_editable_table_transcript(block.html)`；有非空行则落为 `editable_transcript`，否则落为 `missing_notice`。
2. **纯提取与格式函数（`app/services/renderer/table_renderer.py`）**：
   - `extract_editable_table_transcript(html: str | None) -> list[str]`：
     - 使用 `BeautifulSoup(html, "html.parser")` 剔除 `<script>`/`<style>` 等不安全节点，按最内层有效行 `<tr>`（无 `<tr>` 时退化按块级/纯文本行）提取单元格纯文本；
     - 剔除所有 XML 1.0 非法控制字符与孤立代理项，折叠单元内多余空白，单元格以 `" | "` 拼接；
     - 上限：`MAX_TRANSCRIPT_ROWS = 200`、`MAX_TRANSCRIPT_CHARS = 16_000`；截断时末尾追加 `"【转录内容超出上限已截断，完整内容请对照原 PDF】"`；
   - `table_editable_transcript_notice_text(block, *, translated: bool) -> str`：
     - 返回固定中文阻断提示：`【原 PDF 第 N 页表格结构异常，已保留可编辑文本转录（| 分隔，可在 Word 中一键“文本转换成表格”），请对照原 PDF 核对后再排版】`（翻译模式下额外注明未完整按表结构回填/需对照原 PDF 核对）。
3. **跨模块契约同步**：
   - `models.py`：`TableStructureReview.preserved_as` 扩展 `"editable_transcript"`；
   - `table_renderer.py`：`_render_table(..., table_strategy="fallback")` 当 `block.metadata.get("editable_table_transcript") is True` 时，输出 `notice_paragraph`（`table_note` 样式）+ 逐行 `transcript_paragraph`（`normal` 样式，纯 `_add_text_run` 不做公式解析），前后保留原题注与附注；
   - `render_evidence_validation.py`：当 `editable_table_transcript is True` 时，校验 `body_roles == ["body"] * (1 + len(expected_lines))` 并逐段核对固定提示与 `table_editable_transcript_lines(block)` 原文一致；
   - `content_contract.py`：`formula_sources` 跳过 `editable_table_transcript` 块正文（仅保留题注与附注公式来源）；
   - `table_content_evidence.py`：支持 `render_state = "editable_transcript"`（多片段部分原生时仍为 `"mixed"`）并记录 `table_editable_transcript_fallback` blocker；
   - `base_quality.py`：`TableStructureReviewSummary.preserved_as` 扩展 `"editable_transcript"`，强制 `severity="blocker"` 并累加 `blocker_count`，锁定 `quality_status="blocked"` / `delivery_status="internal_draft"`；
   - `review_content.py`：译后降级链白名单允许 `block.html -> None`、`block.text -> transcript`、`block.metadata["editable_table_transcript"] = True`（须有 `missing_asset_notices` 与 `table_structure_reviews` 共同作证），并在 `/review/blocks` 块投影上返回 `render_degradation = "editable_transcript"`；
   - OpenAPI 与前端：刷新 `docs/api/openapi.json`，同步 `frontend/src/api/types.ts` 与 `frontend/src/utils/format.ts`（新增 `table_editable_transcript_fallback`、`table_wide_exceeds_landscape`、`image_asset_downscaled` 中文文案）。

---

## 3. 版本兼容与风险控制矩阵

| 资产 / 报告类型 | 新件（第二批后） | 旧件（历史持久化恢复） | 保障机制 |
|---|---|---|---|
| `RenderPlanV2.table_units[].layout_policy` | 单栏策略族填充 `TableLayoutPolicy` | 省略（`None`） | `exclude_if=lambda v: v is None`，缺字段按旧分支校验 |
| `RenderPlanV2.wide_table_landscape_enabled` | 开启横向时为 `True` | 省略（`False`） | `exclude_if=lambda v: not v`，零破坏旧 `plan_sha256` |
| `image_layout_report["render_inputs"]["sizing_policy"]` | 单栏写入 `"single_column_readable/v2"` | `"single_column_readable/v1"` 或省略 | `verify_image_report` 按报告声明版本分派，双版本共存 |
| `docx_quality["table_observations"]` | 保持原字典键集合不变 | 保持原字典键集合不变 | 实物列宽/方向校验直接读 `word/document.xml`，不改旧快照字典 |
| `TableStructureReview.preserved_as` | 新增 `"editable_transcript"`（additive） | 原 5 种枚举完全不变 | 仅无源图/渲染降级且含可读文本时触发，`TABLE-004` 参考图/裁图不变 |
| 紧急回滚开关 | `RENDER_WIDE_TABLE_LANDSCAPE_ENABLED=false`、`IMAGE_MAX_*` / `DOCX_MAX_MEDIA_BYTES` 环境变量 | 无需迁移 | 零 DDL，配置即可降级回退 |
