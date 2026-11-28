# 单栏重排输出策略与对象级局部兜底（技术设计）

## 1. 总体架构与核心原则

本设计围绕**不破坏既有持久化证据链、不引入第二套渲染引擎**两个前提展开：

1. **策略版本前置贯穿全链路**：把 `layout_strategy` 设为与 `renderer_content_contract_version` 同级的一等契约输入，固化在任务快照、`RenderPlan` 和渲染 `metadata` 中，贯穿全部 6 处布局/表格计划重建与持久化验真入口。
2. **双策略只读共存**：历史产物（缺省 `layout_strategy`）永远沿用 `legacy_source_layout/v1` 重读验真；新任务默认启用 `single_column_flow/v1`，并保留服务端配置回退能力。
3. **计划驱动的对象级兜底**：任何合法替代输出（`reference_image`、`pdf_crop`、`missing_notice`）必须先写入计划与 IR/证据，再由 writer 消费并由 verifier 按计划逐项验真；**未登记的丢失一律继续失败关闭**。

---

## 2. 策略版本契约与 6 处重建入口闭合（前置骨架）

### 2.1 策略枚举与默认值

```python
LayoutStrategy = Literal["legacy_source_layout/v1", "single_column_flow/v1"]
LEGACY_LAYOUT_STRATEGY: LayoutStrategy = "legacy_source_layout/v1"
SINGLE_COLUMN_LAYOUT_STRATEGY: LayoutStrategy = "single_column_flow/v1"
```

- **配置开关（`app/core/config.py`）**：新增 `default_render_layout_strategy: LayoutStrategy = "single_column_flow/v1"`，仅影响新创建任务和显式换代；历史任务不读取该运行时默认值。
- **任务快照（`request_snapshot`）**：新建任务时写入 `"layout_strategy": settings.default_render_layout_strategy`；历史任务缺少该键时一律解析为 `"legacy_source_layout/v1"`。
- **渲染选项（`app/services/renderer/word_renderer.py::DocumentIRRenderOptions`）**：新增 `layout_strategy: LayoutStrategy = "legacy_source_layout/v1"`（保持未显式传参的旧单测行为不变，由 `render_execution.py` 从 `job.request_snapshot` 显式注入）。
- **持久化身份（`RenderPlan` & `metadata`）**：
  - `legacy_source_layout/v1` 时保持既有序列化形状（省略或兼容缺省字段），确保历史 `plan_sha256`、`metadata` 与 `validate_persisted_renderer_content` 逐键比对零变化；
  - `single_column_flow/v1` 时在 `RenderPlan` 与 `metadata` 中显式写入 `"layout_strategy": "single_column_flow/v1"`，并参与 `plan_sha256` 计算。

### 2.2 必须同步透传 `layout_strategy` 的 6 处入口

经源码全量检索，当前有以下 6 处独立重建 `LayoutPlan` / `LogicalTableRenderPlan` 的入口，必须统一接收并透传 `layout_strategy`：

| 入口位置 | 职责 | 策略来源 |
|---|---|---|
| `app/services/renderer/render_preparation.py::prepare_render` | 渲染准备阶段冻结 `LayoutPlan` / `LogicalTableRenderPlan` / `RenderPlan` | `DocumentIRRenderOptions.layout_strategy` |
| `app/domains/document_jobs/render_execution.py::render_and_save_word` | 渲染完成后构造并认证 `renderer_metadata` | `job.request_snapshot.get("layout_strategy", LEGACY_LAYOUT_STRATEGY)` |
| `app/services/renderer/content_contract.py::build_v2_content_evidence` | 认证全源覆盖、表格实物与内容归属 | 显式参数 `layout_strategy`（来自 `render_result` 或持久化 `metadata`） |
| `app/services/renderer/content_contract.py::validate_v2_table_trace` | 重建表格单元合同并与运行期/持久化 trace 对账 | 从已解析 `plan.layout_strategy` 获取 |
| `app/services/renderer/render_evidence.py::build_renderer_metadata` / `validate_persisted_renderer_content` | 脱离任务对象重读并逐键复算持久化质量证据 | 从 `metadata.get("layout_strategy")` / `render_plan` 推导（缺省回退 `legacy_source_layout/v1`） |
| `app/services/renderer/image_evidence.py::verify_image_report` | 校验图片宽度、高度与布局模式 | 从 `image_layout_report["render_inputs"]` 中的策略字段推导 |

---

## 3. 单栏流式规划与排版规则（`single_column_flow/v1`）

### 3.1 `layout_plan.py` 与阅读顺序

- 扩展 `build_layout_plan(document_ir: DocumentIR, *, layout_strategy: LayoutStrategy = LEGACY_LAYOUT_STRATEGY) -> LayoutPlan`。
- 在 `single_column_flow/v1` 模式下：
  - 继续剥离 `header` / `footer` / `page_number` 装饰块并处理 `is_exclusive_degraded_block` 独占整页降级块；
  - **不再调用 `_detect_two_col_bands`、`_detect_stable_two_col_bands` 与 `_sort_blocks`（按 y/x 几何重排）**；
  - 所有可见正文块直接按 `block.order`（MinerU IR 保留的阅读顺序）装入 `LayoutRegion(kind="one_col", blocks=...)`；
  - 普通 `LayoutPage.landscape` 固定为 `False`（仅当明确需要保留独占整页降级图的页面方向时另由该独占页决定，普通正文与表格页永不切横向）；
  - 保留原 `page_index`、`bbox` 等元数据供来源追溯、裁图和人工对照。

### 3.2 `render_plan.py` 与 `word_renderer.py`

- 在 `single_column_flow/v1` 下：
  - 首节与后续所有正文节在 `RenderSection` 中显式声明 `columns=1`、`orientation="portrait"`，写入 Word 时强制写 `<w:cols w:num="1"/>`，彻底消除继承双栏模板的风险；
  - 跳过 `_complete_two_column_text_region`、`complete_two_column_tails`、continuous 双栏分节与 `column_break`；
  - 收敛源页分页：普通相邻源页不再触发 `semantic_page_break_block_id`（不因源 PDF 某标题或表题恰好位于原页顶就插入 `pageBreakBefore`），仅在存在独占降级页或模板显式章节分页配置时创建新节/分页；
  - 清除正文段落从模板意外继承的 `keepNext` / `pageBreakBefore`，按内容角色施加受控分页属性（标题 `keep_with_next=True`、表题与表头相连、短图注与所属图相连、普通正文与长表注允许自然跨页）。

### 3.3 单栏图片尺寸与组图策略（`image_evidence.py` / `image_renderer.py`）

- 现行 `single_image_width` 使用 `available * (box_w / (page_w / columns))`，在 `columns=1` 下会把原双栏半宽图压成单栏半宽。
- 在 `single_column_flow/v1` 中采用纯确定性新策略（写入 `image_layout_report["render_inputs"]["sizing_policy"] = "single_column_readable/v1"`，writer 与 `verify_image_report` 共用同一纯函数）：
  - **自然宽度参考**：根据 `decoded.px_width` 与确定性参考 DPI（读取图片有效 DPI 或固定 `144 DPI`，避免无 DPI 图标被盲目放大）计算自然宽度 `natural_w`；
  - **小图标保护**：若 `natural_w < available_width * 0.45` 且原 `bbox` 占比也很小，保持 `natural_w` 不强行拉满整栏；
  - **工程图/曲线图适配**：普通图与原半栏宽图按单栏有效宽度 `available_width` 与扣除图注预留高度后的单页有效高度 `effective_height - caption_reserve_emu` 等比缩放，确保清晰可读且不把图注挤到下一页；
  - **复合组图退化**：严格同排图片组若单栏横排后任一子图内宽低于可读阈值（如 `2.5 cm`），自动转为纵向顺序单图输出并保留各自图注，避免窄槽挤压。

---

## 4. 表格原生渲染增强（纵向单栏、禁止自动横向）

### 4.1 内容驱动的确定性列宽算法（`table_renderer.py` / `native_table_renderer.py`）

替换当前 5 列硬编码权重和 `>=6` 列机械等宽：

1. **输入**：当前待渲染 `TableGrid`（翻译模式中已包含译文，天然适配译后扩字）与单栏正文可用宽度 `usable_width`。
2. **逐列内容度量（纯确定性）**：
   - 计算每列所有单列单元格（`colspan == 1`）的加权文本长度：区分中文宽字符（权 2）与 ASCII/数字（权 1）、显式换行最长单行、以及不可断行技术 token 最小长度；
   - 识别短列（符号、单位、短数值列）与长列（参数名、测试条件、描述列），设置每列的最小舒适宽度 `min_w[c]` 和期望宽度 `pref_w[c]`（均受上下限夹紧，防止极长段落吞掉其他列）；
   - 将跨列单元格（`colspan > 1`）的最小宽度需求按比例分摊到其覆盖的列区间。
3. **归一化与固定布局一致性**：
   - 将列宽精确归一化使 `sum(widths) == usable_width`（余数补齐至最宽描述列）；
   - 同步写入 `w:tblW`（`dxa`）、`w:tblLayout w:type="fixed"`、`w:tblGrid/w:gridCol` 以及每个单元格 `w:tcW`，确保 Word/WPS 严格按固定列宽排版并触发单元格内自动换行；
   - **多列表内边距收窄**：`cols >= 6` 时将单元格左右 `w:tcMar` 从默认约 `108 dxa` 收窄至 `60 dxa`（`cols >= 10` 时收窄至 `40 dxa`）；仅在模板显式配置非空 `table_content.min_font_size` 时允许缩字，**永不改变页面为横向**。

### 4.2 计划驱动的逐行 `cantSplit`（`logical_table_plan.py` / `native_table_renderer.py` / `table_content_evidence.py`）

- 在 `TableRenderUnit` 中为每行记录确定性 `row_cant_split: tuple[bool, ...]`（`legacy_source_layout/v1` 恒为全 `True`，保持历史兼容；`single_column_flow/v1` 按行决定）：
  - 表头行（`row_index < header_rows`）及垂直合并组起始/延续中的短行保持 `cantSplit=True`；
  - 行内最大单格纯文本加权长度超过确定性阈值（例如 `>= 240` 加权字符或显式换行 `>= 6` 行）且不属于 `rowspan > 1` 合并块的长说明行，设为 `cantSplit=False`，允许 Word 自然跨页，减少整行跳页产生大片留白。
- `native_table_renderer.py` 按 `unit.row_cant_split[output_row]` 决定是否写入 `<w:cantSplit/>`。
- `table_content_evidence.py`（L88-89）改为逐行核对 `[row["cant_split"] for row in observed["rows"]] == list(unit.row_cant_split)`，彻底消除合法跨页行触发 `table_geometry_mismatch` 的冲突。

### 4.3 续表兼容性

- 在 `single_column_flow/v1` 下，`_layout_positions(layout)` 只存在单栏流顺序，同表续片不再因原双栏左右列分布被误标 `table_render_layout_incompatible`；
- 列数不同、关系不确定或中间夹杂其他正文时，继续按顺序输出多个独立原生表并保留各自题注/附注与 warning，不阻断内部草稿生成。

---

## 5. 对象级局部兜底与无源图缺失容错（直转 + 翻译一致）

### 5.1 统一对象级保留阶梯

| 对象异常 | 处理优先级（对象级，不影响同页其他正常块） | 质量状态影响 |
|---|---|---|
| 坏表（无效 HTML / 合并冲突 / 空表） | `native`（可安全归一化）→ `reference_image` → `pdf_crop` → **`missing_notice`**（可见缺失提示 + 保留题注/附注） | `reference_image`/`pdf_crop` 沿用现行受控复核/占位分级；**`missing_notice` 强制 `blocked`** |
| 图片资产缺失 / 坏图 / 解码失败 | `original_asset` → `word_compatible_png` → `pdf_region_crop` → **`missing_notice`**（可见缺失提示 + 保留全部图注/附注） | `pdf_region_crop` 沿用 warning；**`missing_notice` 强制 `blocked`** |
| 渲染期单对象异常（`TableRenderError` / 单图写入异常） | 定位出错 `block_id`，仅将该对象切换为局部兜底（优先单表/单图源图，无源图则 `missing_notice`），复用既有 IR 从干净 `Document` 重渲染 | 不拖垮同页正常正文；不重调 MinerU 或翻译模型 |

> **为什么仍坚持“从干净 Document 重渲染”而非在半写 DOCX 内 `try/except`**：半写入状态可能已产生悬空书签、图片关系（`rId`）、表格锚点与 collector 记录；复用内存中已有 IR 重新渲染文档（受 `render_degradation_max_attempts` 上限约束）开销极小（毫秒至秒级），同时保证最终 DOCX 与 `BlockRenderEvidence` 100% 一致。

### 5.2 无源图可见缺失提示（`missing_notice`）契约

1. **IR 侧显式登记（`DocumentIR`）**：
   - 坏表无源图：在 `TableStructureReview.preserved_as` 扩展受控值 `"missing_notice"`（沿用 `source_pointer`、`page_index`、`block_id`、`reason`），同时在 `TableFragment` 标记受控占位策略，不伪造空表或假图片资产；
   - 图片缺失无回退：在 `DocumentIRBlock.metadata`（及 `DocumentIRMetadata` 专用列表 `missing_asset_notices`）记录受控 `MissingAssetNotice(block_id, page_index, reason, source_pointer)`，明确该图片块按计划以可见缺失提示输出。
2. **Word 输出（`image_renderer.py` / `table_renderer.py`）**：
   - 在原对象所在位置输出统一、醒目的中文占位提示段落（含原 PDF 页码、对象类型/标识与人工补图/补表指引），保留原有全部题注、表题和附注，保持书签/块定位锚点完整以便前端复核工作台精确跳转到该块。
3. **证据与完整性门禁（`render_evidence.py` / `content_contract.py` / `render_evidence_validation.py`）**：
   - `RenderDecision` 显式区分 `mode="missing_notice"`（或 `image_strategy="missing_notice"` / `table_strategy="missing_notice"`）；
   - `render_evidence.py` 在计算 `expected_inline_shapes` 和 `expected_tables` 时，扣除**计划中明确登记为 `missing_notice` 的块数**，并同时校验对应 `missing_notice` 段落、锚点与文案确实存在于 DOCX 中；
   - **安全底线**：任何未在计划中登记的缺图、缺表、缺段或计数不符，仍 100% 触发 `ir_docx_integrity:*` 并由 `ensure_renderer_integrity` 失败关闭，绝不弱化内容守恒校验。
4. **质量分级与发布阻断（`base_quality.py`）**：
   - 只要存在任一 `missing_notice`（无源图缺失表或缺失图），`derive_base_quality` 必须向 `blockers` 累加计数，使任务 `quality_status` **强制为 `"blocked"`**，并将对应机器码（如 `table_missing_source_notice`、`image_missing_source_notice`）及定位信息暴露给复核视图；
   - 结果效果：任务执行状态为 `succeeded`、可正常下载内部可编辑 Word 草稿供人工补图/补表，但**正式发布门禁恒为阻断**，不能被普通 warning 确认绕过。

### 5.3 打通翻译模式

1. **建 IR 与结构恢复阶段（`table_structure_recovery.py` / `mineru_converter.py`）**：
   - 放开 `validate_structure_reviews`（L193）对 `translation_item_scope is not None` 的禁止条件，允许含 `table_structure_reviews`（`reference_image` / `pdf_crop` / `missing_notice`）的 IR 进入翻译流水线；
   - 翻译单元提取（`document_ir_translator.py`）对已降级为非原生表的片段跳过其 `html` 单元格提取，但**继续正常提取并翻译其 `captions`、`footnotes` 及页面其余正文/表格**；
   - 在缺失提示/表图占位文案与质量摘要中明确标出“原表结构异常，表内文字未自动翻译，请人工核对补修”。
2. **渲染失败局部兜底阶段（`render_execution.py`）**：
   - 将 `_degrade_render_failure_page` 演进为先尝试 `_degrade_render_failure_object`（按失败上下文 `block_ids` 定位出错表/图块，单对象降级为源图或 `missing_notice`，写新 IR 指针后重渲染，**同时允许直转与翻译模式**）；仅在无法定位具体对象且满足策略时再回退原整页降级（翻译模式下仍不静默将已翻译整页退回未翻译英文原 PDF 整页图，除非明确受控策略允许）。

### 5.4 `base_quality.py` 单栏提示对账

- 在 `derive_base_quality` 中，当已认证 `plan.layout_strategy == "single_column_flow/v1"` 时：
  - 所有出现在 `layout_quality_flags` 中的 `layout_two_column_candidate:*`（以及由单栏策略接管不再表示分栏风险的同源几何提示）加入 `compared_layout_hints`，避免正常单栏文档落入 `unknown_flag_count > 0` 而卡在 `pending`（`base_risk_unclassified`）；
  - 真正的结构缺失、公式降级、参数列警告、表头/题注歧义等质量信号不受影响，继续按原合同精确归类。

---

## 6. 兼容性、配置回退与 Spec 修订清单

- **回退方式**：通过环境变量 `DEFAULT_RENDER_LAYOUT_STRATEGY=legacy_source_layout/v1` 可立即将所有新建任务切回旧双栏策略；已使用 `single_column_flow/v1` 生成的历史任务仍由代码内置双策略读者完整支持，无需数据回滚。
- **需同步修订的权威 Spec**：
  - `.trellis/spec/backend/word-generation-rules.md`：新增 `LAYOUT-SINGLE-001`（纵向单栏重排、禁止宽表切横向、内容驱动列宽、逐行 `cantSplit`、单栏图片缩放），并修订 `COL-001/002`、`FLOW-002`、`TABLE-003/004`、`IMAGE-001` 的策略适用范围（明确标注旧策略 vs `single_column_flow/v1`）。
  - `.trellis/spec/backend/error-handling.md`：补充对象级局部兜底、无源图 `missing_notice` 与 `quality_status=blocked` 分层边界。

---

## 7. Phase 5 实包验收调优技术设计（批次 1–3）

### 7.1 批次 1：预合并续表 `v2` 证明 + 表格合并几何原生容错

1. **上游覆盖证明 `mineru-premerged-table-coverage/v2`（`models.py` / `table_upstream_coverage.py` / `logical_table_group.py` / `quality.py` / `mineru_converter.py`）**：
   - `UpstreamTableCoverage.schema_version` 扩展 `"mineru-premerged-table-coverage/v2"` 并新增可选 `boundary_merged: bool = False`（`exclude_if=lambda v: not v`，对历史 `v1` JSON 字节零影响）；
   - 保持 `v1` 严格契约供旧链路不变；在 `single_column_flow` 转换开关启用（`allow_missing_asset_notices=True`）时，允许对连续多页（2 页、3 页及以上）`normalized_empty_placeholder` 链执行 `v2` 证明：
     - 仍严格要求 `preproc_blocks` 与 `para_blocks` 的 `(index, bbox)` 一致、续页 `para_blocks.table_body` 为 `lines=[]` 且 `lines_deleted=True`、双侧均有表题时编号不得冲突、续页表注完整保留；
     - 行指纹比较支持 `rowspan > 1`、忽略 `layout.json` 与 `content_list_v2.json` 间内联 `$...$` 公式定界符与空白包装差异、支持 `0..3` 行重复表头自动匹配（不依赖 `<th>`），并在边界行被 MinerU 单元格拼接时核验文本包含守恒。
2. **表格合并几何原生容错（`table_structure_recovery.py` / `logical_table_plan.py` / `table_renderer.py`）**：
   - `repair_table_grid_geometry(grid)`：对具备可读行/列的网格，按确定性算法夹紧越界 `rowspan`、为重叠碰撞单元格分配同行的下一个空闲列（必要时扩展列数），100% 保留全部 `TableCell` 与 `CellRun`，输出合法 OOXML 原生可编辑表格并记录 `table_merge_geometry_repaired` 警告；
   - 在单栏策略下（`prefer_native_merge_repair=True`），`inspect_structure` 对仅含合并瑕疵的可读表返回 `("invalid_table_merge", True)` 保留原生 HTML，不再替换为不可编辑图片。

### 7.2 批次 2：图片按比例缩放 + 双栏图行优先配对

1. **受控单图缩放（`image_evidence.py`）**：
   - 调整 `single_column_image_width`：依据原 PDF `bbox_width / page_width * available` 与像素自然宽（`144 DPI`）协同定宽——保留原 PDF 相对宽比例（半栏图保持约 42%–55% 舒适宽而不撑满 180.8 mm，宽图/架构图可铺至 85%–100%，小图标不放大），同时仍受扣除图注后的单页可用高度约束。
2. **双栏图行优先配对（`layout_plan.py` / `image_evidence.py`）**：
   - 在 `single_column_flow/v1` 下的 `build_image_plan`：支持对同页纯图片序列按几何行（`y` 重叠齐平 + 水平无重叠）将先左栏后右栏输出的 2×N 组图按行优先配对为 1×2 并排组，并将 `caption_binding_uncertain` 与双栏几何排布解耦（保留独立图注质量告警，不拆散双栏图）。

### 7.3 批次 3：列表型局部双栏 + 模板样式表/封面/多级标题对齐

1. **列表型双栏保留（`layout_plan.py` / `render_plan.py` / `text_renderer.py`）**：
   - 在 `single_column_flow/v1` 中增加受控白名单判定 `_detect_feature_list_two_col_regions`：仅当原始 PDF 存在对称左右栏坐标、区块由短列表条目/特征/应用/概述构成且无表格或跨栏大图时，保留该局部 `two_col` 连续分节；
   - 对 `特征/特性/产品特点/Features`、`应用/应用场景/Applications` 标题下的短独立条目（即使 MinerU 丢掉了 `■`/`•` 符号）按规范列表悬挂缩进输出，消除 `21pt` 首行两汉字缩进违和感。
2. **模板样式表同步 + 封面样式 + 多级标题层级推断（`text_renderer.py` / `word_renderer.py` / `render_plan.py` / `semantic_text.py`）**：
   - 渲染初始化时将 `template_config` 的 `normal`、`heading1`、`heading2`、`heading3` 同步写入 DOCX `styles.xml`（与已有 `_configure_toc_styles` 保持一致），并给缺失/占位提示段显式应用模板字体；
   - 识别首页主型号/标题行（如 `CM1348 数据手册`、`OPA228`）和紧随品类描述行，按 `part_number` / `category` 配置样式渲染；
   - 当全篇 IR 标题层级塌缩为单一 `level=1`（MinerU 常见行为）时，在 `render_plan` 文本策略阶段结合章节编号（`1` / `1.1` / `1.1.1`）、目录缩进/页内结构以及 `layout.json`/IR `bbox` 标题行高分级，确定性推断 `Heading 1 / 2 / 3` 层级。
