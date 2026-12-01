# 第二批质量硬化：Word 原生排版增强（P2-01 ~ P2-05 与失败表可编辑转录）

## 目标与用户价值

在第一批（`43af7e85`）确立“严格单栏输出、异常白名单失败关闭、预检批量收敛、代次配额拆分”系统边界的基础上，第二批集中解决“生成的 Word 文档是否易读、易编辑、可观测且内存有界”六类原生排版与媒体质量问题：

1. **超宽原生表横向单栏节（P2-01）**：在严格单栏策略（`strict_single_column/v1`）下引入确定性可读性宽度预算，使 10～20 列密集 Datasheet 宽表自动获得独立的横向单栏节（表题 + 表格 + 附注同节，后续正文恢复纵向，页眉页脚正确继承、无双栏、无空白页），解决纵版极度挤字与技术 token 大量断行问题。
2. **RenderPlan 表格策略统一冻结（P2-02）**：消除 `RenderPlanV2` 仍记录旧策略（`five_column_weighted` / `repeat_first_row=true` / `cant_split_rows=true`）与 `native_table_renderer` 实际写入策略不一致的问题，让计划、writer 与实物校验三方共享唯一冻结的 `TableLayoutPolicy`。
3. **基于实际列宽与字号的表格行高分页估算（P2-03）**：在最终列宽、边距、字号与译后文本确定后估算逐行折行高度，替代固定字符阈值启发式，避免窄列长文本或超长合并行整行被推至下一页留下大块空白。
4. **组图与长图注分页解耦（P2-04）**：按图注实际文字长度、字号与槽位宽度估算图注行数与高度，防止“较高组图 + 多行长图注”被锁进不可分页的 1×N 布局表行导致整组推页、大块留白或图片过度缩小。
5. **图片像素、解码内存与媒体总量硬预算（P2-05）**：补齐入库与渲染双层图片像素数、单边宽高、解码后内存、组级总字节与单份 DOCX 媒体总量限制；超预算时先在入库侧受控确定性缩放留源并记警告，防止高分辨率大图引发 Worker OOM 且不弱化 `IMAGE-001` 校验和契约。
6. **失败表可编辑逐格转录回退（B2-06）**：对无法原生建表且无可用源图（或渲染期可恢复降级）但源 HTML 仍含可读文本的坏表，优先保留确定性 `|` 分隔逐行可编辑文本转录（支持 Word 一键“文本转换成表格”），同时维持 `quality_status="blocked"` 与 `delivery_status="internal_draft"` 发布阻断门禁，减少用户完全对着 PDF 手工重录的工作量。

---

## 已确认事实与源码实证

以下基线全部核验自 `main`（`88f52d6b`，含第一批提交 `43af7e85`）：

1. **P2-01（宽表横向现状）**：
   - `app/services/renderer/layout_plan.py` 与 `.trellis/spec/backend/word-generation-rules.md`（`LAYOUT-SINGLE-001`、`PAGE-001`）及 `tests/test_single_column_flow_layout.py::test_v3_portrait_multi_column_tables...` 约定 `single_column_flow/v1` 普通表格页固定纵向。
   - `app/services/renderer/page_layout_renderer.py` 与 `word_renderer.py` 已具备 `WD_SECTION_START.NEW_PAGE` + `WD_ORIENTATION.LANDSCAPE` 节切换和基于 margin 的 `w:ptab` 页眉页脚能力；`_violates_strict_single_column_docx` 仅禁止 `w:cols w:num > 1` 与 `w:br w:type="column"`，横向单栏节天然满足严格单栏约束。
2. **P2-02（RenderPlan 与 writer 漂移现状）**：
   - `app/services/renderer/render_plan.py:761-764` 仍向 `RenderDecision.table_policy` 写入 `width_strategy = "five_column_weighted" | "equal_or_minimum"`、`repeat_first_row = True`、`cant_split_rows = True`。
   - `app/services/renderer/native_table_renderer.py:218-231` 实际按 `content_driven_column_widths`、`unit.header_rows`、`unit.row_cant_split`、`single_column_cell_margin_dxa` 与 `table_config_for_columns` 写入 DOCX。
   - `app/services/renderer/content_contract.py::build_v2_content_evidence` 与 `validate_v2_table_trace` 重建 `LogicalTableRenderPlan` 时未注入 `TemplateConfigPackage`，必须通过 `RenderPlanV2` 冻结 `TableLayoutPolicy` 并在重验边界消费，同时保持旧产物（无 `layout_policy`）零破坏兼容。
3. **P2-03（表格行分页估算现状）**：
   - `app/services/renderer/logical_table_plan.py:113-151` 的 `_plan_row_cant_split` 仅判断 `weighted_text_length >= 240` 或 `换行 >= 6`，未结合列宽、边距、字号与页高，且任何 `rowspan > 1` 行一律强制 `cantSplit=True`。
4. **P2-04（组图与长图注现状）**：
   - `app/services/renderer/image_evidence.py:187-198` 的 `image_available_height` 仅按 `annotation_count * 0.7cm`（上限 25% 页高）预留图注高度，未读取图注正文长度、字号与槽位宽度。
   - `app/services/renderer/image_renderer.py:72-76,129-130` 将 1×N 组图及其全部图注放进单个 `w:cantSplit` 表格行，且未检查“图高 + 估算图注高”是否超页或过度挤压图片高度。
5. **P2-05（图片资源预算现状）**：
   - `app/services/document_ir/mineru_package.py` 与 `artifact_validator.py:1057-1086` 仅有单文件 128 MiB 压缩体积上限与 PIL 默认 ~89 MP 解压炸弹拦截，缺少可配置的像素数、单边宽高、解码后内存、组级总字节与单份 DOCX 媒体总量限制。
   - `app/services/renderer/image_evidence.py:534-536` 严格校验 `asset.checksum_sha256 == sha256(docx_media_bytes)`，因此受控缩放/重编码必须在 `artifact_validator` 登记资产与计算 checksum 之前完成，渲染层只做只读头检、流式释放与组/文档级预算守卫。
6. **B2-06（失败表回退现状）**：
   - `app/services/document_ir/table_structure_recovery.py` 已有 `native`（含无损合并修复）、`reference_image`、`pdf_crop`、`pdf_page`、`missing_notice` 五种 `preserved_as`。
   - 对嵌套 `<table>`、不支持的 HTML 结构或渲染期可恢复异常且无可用源图的表格，当前直接清空 `block.html` 退为仅有一句提示的 `missing_notice`，丢失了 HTML 中原本可读的单元格文本。

---

## 需求

### R1：超宽原生表确定性可读性预算与单表横向单栏节（P2-01）

1. 在 `app/core/config.py` 新增运行时配置 `render_wide_table_landscape_enabled: bool = True`（环境变量 `RENDER_WIDE_TABLE_LANDSCAPE_ENABLED`），并在新任务创建时随 `layout_strategy` 一同冻结至 `request_snapshot`（历史缺省按 `False` 解释）。
2. **严格作用域边界**：仅在 `strict_single_column/v1` 且 `wide_table_landscape_enabled=True` 时启用超宽表横向单栏节；`single_column_flow/v1` 与 `legacy_source_layout/v1` 保持纯纵向/既有行为不变，不破坏既有单测与历史归档指纹。
3. 建立纯确定性**可读性宽度预算**（位于 `app/services/renderer/table_renderer.py`，由计划与校验共用）：
   - 结合表格列数、各列不可拆技术 token / 文本需求宽度、有效字号与紧凑单元格边距，计算表格最小可读总宽 `required_width_emu`；
   - `required_width_emu <= portrait_usable_width_emu` → 保持纵向单栏（`portrait`）；
   - `portrait_usable_width_emu < required_width_emu <= landscape_usable_width_emu` → 仅该表切入横向单栏节（`landscape`，`columns=1`）；
   - `required_width_emu > landscape_usable_width_emu` → 切入横向单栏节 + 应用最小字号与最窄边距 + 设置 `wide_table_warning=True` 并记录质量警告 `table_wide_exceeds_landscape`。
4. **节边界与不变量**：
   - 表题（`caption` / `context`）、表格本体、占位/缺失提示与表后附注（`note`）全部位于同一横向单栏节内；
   - 首块即为超宽表时直接将首节配置为横向（不产生前置空白纵向页）；末块为超宽表时不追加尾部纵向节（不产生尾部空白页）；相邻连续超宽表共用同一横向节，后续非超宽正文自动新建纵向单栏节恢复纵向；
   - 横向节与恢复纵向节均显式写 `<w:cols w:num="1"/>`（继续通过 `strict_single_column/v1` 零双栏/零断栏硬校验），并保持页眉页脚 `is_linked_to_previous = True` 正确继承。

### R2：RenderPlanV2 表格策略统一冻结与三方校验（P2-02）

1. 在 `app/services/renderer/render_plan.py` 定义严格 Pydantic 模型 `TableLayoutPolicy`，冻结最终原生表格排版策略：
   - `policy_version: Literal["table-layout-policy/v1"]`
   - `width_strategy: Literal["content_driven", "five_column_weighted", "equal_or_minimum"]`
   - `page_orientation: Literal["portrait", "landscape"]`
   - `usable_width_emu: int`
   - `column_widths_emu: list[int]`
   - `header_rows: int`
   - `row_cant_split: list[bool]`
   - `cell_margin_dxa: int | None`
   - `font_size_pt: float | None`
   - `wide_table_warning: bool = False`
2. 将 `layout_policy: TableLayoutPolicy | None = Field(default=None, exclude_if=lambda value: value is None)` 挂入 `TableUnitPlan`（单栏策略族新件填充，旧策略与历史持久化件省略），并同步更新对应 `RenderDecisionV2.table_policy`，使 `RenderPlanV2` 不再输出过时的 `five_column_weighted` / `repeat_first_row=true` / `cant_split_rows=true` 失真声明。
3. **计划 / writer / 实物校验三方唯一真相源**：
   - `native_table_renderer._render_native_unit` 直接消费 `TableUnitPlan.layout_policy` 中的 `column_widths_emu`、`header_rows`、`row_cant_split`、`cell_margin_dxa` 与 `font_size_pt`；
   - `table_content_evidence._table_rendering_evidence` 与 `content_contract.validate_v2_table_trace` 在新件上独立重算预期 `TableLayoutPolicy` 核对防伪造，并直接校验 DOCX 实物 XML 的 `w:tblGrid/w:gridCol/@w:w`、`w:tblHeader`、`w:cantSplit` 与所属 `w:sectPr` 方向完全一致；
   - 不向既有 `docx_quality["table_observations"]` 无条件新增字段，保证历史持久化主件 `validate_persisted_renderer_content` 100% 兼容。

### R3：基于实际列宽与字号的表格行高估算与跨页控制（P2-03）

1. 在最终 `column_widths_emu`、`cell_margin_dxa`、`font_size_pt`、`line_spacing` 与所属节可用页高 `usable_height_emu` 确定后，执行确定性逐单元格折行行数与行高估算：
   - 区分东亚全角字符（可任意位折行，宽权 2）与 ASCII/数字/技术 token（空白优先折行、超列宽强制折行，宽权 1），兼容原文直转与译后实际文本；
   - 估算每行高度 `estimated_row_height_emu = max(wrapped_lines * line_height_emu + vertical_padding_emu)`。
2. 逐行 `row_cant_split` 决策规则：
   - 表头行（`output_row < header_rows`）恒为 `True`；
   - 普通非合并行：`estimated_row_height_emu >= usable_height_emu * 0.35` 或单格估算折行 `>= 6` 行（衔接既有 6 行显式换行阈值）时设为 `False`（允许跨页）；`estimated_row_height_emu >= usable_height_emu * 0.75` 时强制 `False`；
   - 含纵向合并（`rowspan > 1`）的行：常规短合并行保持 `True`，但若当前行内非纵向跨行单元格自身高度已超 `usable_height_emu * 0.65`（或合并组总估算高度超整页），放开 `False` 防止 Word 分页锁死与大面积空白页。
3. 相同 120 字符分别处于 2.5 cm 窄说明列与 12 cm 宽说明列时，产出差异化的真实 `cantSplit` 决策。

### R4：组图与长图注分页解耦（P2-04）

1. 单栏策略族新产物将图片报告 `render_inputs["sizing_policy"]` 升级为 `"single_column_readable/v2"`；`verify_image_report` 完整向后兼容既有 `"single_column_readable/v1"` 与无 `sizing_policy` 旧产物。
2. 在 `app/services/renderer/image_evidence.py` 新增纯函数 `estimate_caption_layout(annotations, slot_width_emu, caption_style)`，按图注实际文字宽度、字号、行距与槽位宽度确定性估算总折行数与高度（EMU）。
3. **组图自动解耦**：对计划为 `group` 的 1×N 并排组图，在写入前检查每张成员图在槽宽下的“缩放后图高 + 估算图注高 + 单元格上下边距”：
   - 若任一成员估算图注行数 `>= 5`、图注高度超过页有效高度 `30%`、单槽总高超过页有效高度 `85%`，或扣除图注高度后图片高度被压缩至低于可读下限（`2.5 cm` 或宽比例高度的 `45%`），则确定性回退为 `single_sequence`（原因码 `"caption_height_unfit"`），保留逐图 `图 → 图注` 一一对应且不再将长图注锁死在 `w:cantSplit` 表格行内。
4. **单图长图注分页释放**：在 `single_sequence` 模式下，单图高度预留改用 `estimate_caption_layout`（上限 `35%` 页高避免过度压扁图片）；当单图含多条且估算总高较长的图注时，仅保留“图片段 → 首条图注”的 `keep_with_next=True`，释放后续长图注段落之间的 `keep_with_next`，允许 Word 自然分页；`verify_image_report` 在 `single_column_readable/v2` 下独立重算并严格核验原因码与 `keep_with_next` 链。

### R5：图片像素数、解码内存、组级与 DOCX 媒体总量双层预算（P2-05）

1. 在 `app/core/config.py` 新增可配置硬边界（全部在 `Settings` 构造时校验，并封装为不可变 `ImageResourceBudget`）：
   - `image_max_pixels`（默认 `25_000_000`，范围 `100_000..100_000_000`）
   - `image_max_width`（默认 `12_000`，范围 `256..32_768`）
   - `image_max_height`（默认 `12_000`，范围 `256..32_768`）
   - `image_max_decoded_bytes`（默认 `64 MiB`，范围 `1 MiB..512 MiB`）
   - `image_max_group_bytes`（默认 `32 MiB`，范围 `1 MiB..256 MiB`）
   - `docx_max_media_bytes`（默认 `128 MiB`，范围 `4 MiB..512 MiB`）
2. **第一层（入库规范化边界 `artifact_validator.py` + `mineru_converter.py`）**：
   - 在 `image.load()` 分配像素缓冲前先读头信息检查 `(width, height, mode)`；超过硬解压炸弹阈值立即拒收；
   - 合法高分辨率图超过 `image_max_pixels` / `image_max_width` / `image_max_height` / `image_max_decoded_bytes` 时，在资产登记与计算 `checksum_sha256` 之前执行确定性等比缩放与无时间戳编码（保留源格式、源尺寸与源 `sha256` 溯源记录），并登记受控质量警告 `image_asset_downscaled`（不触发阻断、不破坏 `IMAGE-001` 校验和绑定）。
3. **第二层（渲染期内存与累计媒体守卫 `render_preparation.py` + `image_renderer.py` + `image_evidence.py`）**：
   - 组图总原始字节超过 `image_max_group_bytes` 或组解码估算内存超过 `image_max_decoded_bytes` 时，确定性降级为 `single_sequence`（原因码 `"image_group_budget_exceeded"`）并逐图加载、写入后立即释放字节引用，降低峰值内存；
   - `single_sequence` 同样改为逐图加载与释放，不再一次将整 span 全部字节驻留内存；
   - 单张待渲染图片（如绕过入库校验的历史/合成 IR）超过单图像素/宽高/解码内存上限时，抛出受控 `ImageRenderError("image_budget_exceeded")`（单栏可被预检/对象级兜底收敛）；整份 DOCX 累计嵌入媒体字节（含正文图、占位图、页眉 Logo）超过 `docx_max_media_bytes` 时以受控阻断码 `ir_docx_integrity:docx_media_budget_exceeded` 失败关闭，杜绝 Worker OOM。

### R6：失败表可编辑逐格转录回退（B2-06）

1. **明确回退阶梯（保持既有 `TABLE-004` 合同不退化）**：
   - `native`（含单栏无损合并修复） → `reference_image` / `pdf_crop`（有可用源图时沿用原 `TABLE-004` 合同） → **`editable_transcript`**（单栏策略族下无可用源图、或渲染期预检/写期可恢复降级，且源 HTML 可确定提取出至少 1 行非空可读文本时） → `missing_notice`（完全空表或无法提取任何可读文本时）。
2. **确定性转录格式与边界**：
   - `extract_editable_table_transcript(html)` 按源行提取可读单元格文本，剔除 XML 1.0 非法控制字符，单元格以 `" | "` 连接，受确定性上限约束（`MAX_TRANSCRIPT_ROWS = 200`、`MAX_TRANSCRIPT_CHARS = 16_000`，超限时追加确定性截断说明行）；
   - 转录文本存于表格块 `block.text`（不进入 `metadata` / `quality_summary` / 普通事件，避免正文泄露），置 `block.html = None`、`block.metadata["editable_table_transcript"] = True`、`block.metadata["missing_asset_notice"] = True`，同步登记 `MissingAssetNotice(object_kind="table")` 与 `TableStructureReview(preserved_as="editable_transcript")`；
   - Word 写入：保留全部表题（前）与附注（后），先输出固定阻断提示段（`table_note` 样式），随后逐行输出可编辑普通正文段落（`normal` 样式，纯文本 run，支持 Word 一键“文本转换成表格”）。
3. **质量门禁、持久化验真与译后复核一致**：
   - `base_quality` 对 `preserved_as == "editable_transcript"` 强制计 `severity="blocker"` 并记录受控码 `table_editable_transcript_fallback`，锁定 `quality_status="blocked"`、`delivery_status="internal_draft"`，不可绕过发布；
   - `render_evidence_validation.py`、`table_content_evidence.py`、`content_contract.py`、`review_content.py`（含译后 `/review/blocks` 根译文 IR 追溯与白名单差异核验）、`docs/api/openapi.json` 及前端类型与质量码文案全链路同步。

---

## 验收标准

- [x] **AC1 → R1（超宽表横向单栏节）**：
  - 在 `strict_single_column/v1`（`render_wide_table_landscape_enabled=True`）下分别测试：普通 5 列/9 列窄内容表保持纵向；14 列密集 Datasheet 宽表自动进入横向单栏节；20 列极宽表进入横向单栏节并带 `wide_table_warning=True` / `table_wide_exceeds_landscape`；
  - 校验表题、表格与表后附注均在同一横向节内，后续正文恢复纵向，首块/末块宽表零空白页，全文无 `w:cols w:num > 1` 或 `w:br w:type="column"`，页眉页脚保持 `is_linked_to_previous=True`；
  - `single_column_flow/v1` 与 `render_wide_table_landscape_enabled=False` 下宽表继续保持纯纵向，既有 `test_v3_portrait_multi_column_tables...` 通过。
- [x] **AC2 → R2（RenderPlan 策略冻结与三方一致）**：
  - 新生成 `strict_single_column/v1` 与 `single_column_flow/v1` 的 `RenderPlanV2.table_units[].layout_policy` 包含完整冻结的 `column_widths_emu`、`header_rows`、`row_cant_split`、`cell_margin_dxa`、`font_size_pt`、`page_orientation`、`width_strategy`；
  - `RenderDecisionV2.table_policy` 与实际写入一致，不再出现失真的 `five_column_weighted` / `repeat_first_row=true` / `cant_split_rows=true`；
  - 篡改 DOCX 中 `w:tblGrid/w:gridCol`、`w:cantSplit` 或表所属节方向时，持久化验真失败关闭；历史无 `layout_policy` 产物仍通过 `validate_persisted_renderer_content`。
- [x] **AC3 → R3（列宽与字号驱动行高分页）**：
  - 相同 120 字符分别处于窄说明列（≈ 2.5 cm）与宽说明列（≈ 12 cm）时，窄列行放开 `cantSplit=False`、宽列行保持 `cantSplit=True`；
  - 译后文本变长导致估算行高超阈值的行自动放开 `cantSplit=False`，且 `table_content_evidence` 实物校验通过；
  - 超长纵向合并单元格（估算高度超页高阈值）放开分页而不形成不可拆溢出锁，常规短 `rowspan` 仍保持 `cantSplit=True`。
- [x] **AC4 → R4（组图与长图注分页解耦）**：
  - 常规短图注 2 图组保持 `mode="group"` 无边框布局表；
  - 含多行长图注的 2 图组在 `single_column_readable/v2` 下自动回退 `single_sequence`（原因码 `caption_height_unfit`），不再被锁进 `w:cantSplit` 布局表行，且通过 `verify_image_report` 三方认证；
  - 历史 `single_column_readable/v1` 图片报告与旧件重验全部保持通过。
- [x] **AC5 → R5（图片资源双层硬预算）**：
  - 入库超像素/超宽高/超解码内存合法大图自动确定性缩放、保留源 `sha256` 溯源并记录 `image_asset_downscaled` warning，最终 DOCX 通过 `verify_image_report` 校验和认证；
  - 超硬解压炸弹阈值图片在 `load()` 前直接拒绝；
  - 渲染期组图超 `image_max_group_bytes` 自动降级 `single_sequence`（`image_group_budget_exceeded`）；单张超像素未缩放图受控报 `ImageRenderError("image_budget_exceeded")`；整份 DOCX 累计媒体超 `docx_max_media_bytes` 明确失败关闭（`ir_docx_integrity:docx_media_budget_exceeded`）。
- [x] **AC6 → R6（失败表可编辑转录回退）**：
  - 含嵌套 `<table>` 或含非法 XML 字符/渲染期 `TableRenderError` 且无可用源图的坏表，在单栏模式下保留 `|` 分隔可编辑逐行正文段落 + 提示头 + 原题注/附注，`preserved_as="editable_transcript"`，`quality_status="blocked"`、`delivery_status="internal_draft"`；
  - 翻译模式下触发渲染期转录回退时，`/review/blocks` 与 `/review/blocks/{id}` 仍可正常追溯降级前译文 IR 并返回 `200`；
  - 有可用 `reference_image`/`pdf_crop` 的坏表继续保持原 `TABLE-004` 行为；全空无文本坏表保持 `missing_notice`。
- [x] **AC7（契约、文档与定向回归）**：
  - OpenAPI 快照检查（`export_openapi.py --check`）、前端定向单测与生产构建、后端第二批定向 `unittest` 套件及受影响的既有测试全部通过；接口文档与 Trellis Spec 同步更新。

---

## 不在本任务范围内

- **第三批（翻译与人工复核）**：P1-05 超长翻译单元内拆分、P2-06 表格上下文 `best_effort`、P1-06 复核定位/Review Manifest/超大表证据分片、P2-07/P2-08 核定抽屉服务端过滤与只读文案。
- **第四批（生命周期与存储治理）**：P1-07 删除状态机、P1-08 全 job 文件清单、P1-09 S3 物理删除、P2-10 孤儿产物对账、P2-11 外部取消对账、P2-12 启动恢复就绪态。
- **第五批及治理排除项**：P2-09 语料巡检与本地组合回归矩阵扩建；**不新增 `.github/workflows`、GitHub Actions、分支保护或自动 CI 门禁**。
- **数据库 DDL**：本批不新增或修改 SQLite / MySQL 表结构。
