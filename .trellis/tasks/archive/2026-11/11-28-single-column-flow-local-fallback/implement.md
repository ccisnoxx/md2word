# 单栏重排输出策略与对象级局部兜底（实施与验证计划）

## 当前阶段与准入条件

- [x] 盘点现有渲染器、6 处计划重建入口、`table_structure_recovery.py`、`render_execution.py`、`base_quality.py` 与 `word-generation-rules.md` 现行合同。
- [x] 与用户确认两条核心边界（无源图缺失对象输出可见提示并强制 `blocked`；禁止宽表自动切横向页，纵向单栏自动换行）。
- [x] 形成可审阅的 `prd.md`、`design.md` 与本 `implement.md`。
- [x] 用户审阅并批准本规划后，执行 `python3 ./.trellis/scripts/task.py start 11-28-single-column-flow-local-fallback` 再开始编码。
- [x] Phase 1–4 编码、Spec 更新与定向自动化回归（V1–V8）均已完成；真实 Word/WPS 客户端视觉抽检待用户按需安排。

---

## 分阶段实施清单

### Phase 1：策略版本骨架 + 纵向单栏重排（`single_column_flow/v1`）

**目标**：打通策略版本冻结与 6 处持久化重读入口，上线纵向单栏输出，确保旧双栏产物零回归、新单栏产物不卡 `pending`。

- **预计改动文件**：
  - `app/core/config.py`：新增 `default_render_layout_strategy`（默认 `"single_column_flow/v1"`）。
  - `app/domains/document_jobs/use_cases/request_snapshot.py`（或任务创建快照构建点）：新任务 `request_snapshot` 写入 `layout_strategy`。
  - `app/services/renderer/layout_plan.py`：`build_layout_plan` 支持 `layout_strategy`，`single_column_flow/v1` 下全正文 `one_col`、按 `block.order` 顺序输出、普通页固定纵向。
  - `app/services/renderer/render_plan.py` & `app/services/renderer/render_preparation.py`：显式固化 `layout_strategy`，单栏下所有正文节显式 `columns=1`、跳过双栏分节与源页顶非必要分页。
  - `app/services/renderer/word_renderer.py` & `app/services/renderer/page_layout_renderer.py`：`DocumentIRRenderOptions` 透传 `layout_strategy`，单栏节强制写 `<w:cols w:num="1"/>`。
  - `app/services/renderer/content_contract.py`、`app/services/renderer/render_evidence.py`、`app/services/renderer/render_evidence_validation.py`、`app/domains/document_jobs/render_execution.py`：闭合全部 6 处重建与持久化验真入口。
  - `app/domains/document_jobs/base_quality.py`：`single_column_flow/v1` 下对账 `layout_two_column_candidate:*`。
- **回滚点**：单栏行为完全隔离在 `single_column_flow/v1` 分支内，配置切回 `legacy_source_layout/v1` 即可回退新任务行为。

### Phase 2：对象级局部兜底 + 无源图 `missing_notice` + 翻译模式打通

**目标**：消除“单张坏表/单张缺图导致整单失败或整页栅格化”，并在直转与翻译模式保持一致行为，同时锁死无源图缺失必进 `quality_status=blocked`。

- **预计改动文件**：
  - `app/services/document_ir/models.py`：`TableStructureReview.preserved_as` 扩展 `"missing_notice"`，新增受控 `MissingAssetNotice` 元数据模型。
  - `app/services/document_ir/mineru_converter.py` & `app/services/document_ir/table_structure_recovery.py`：
    - 无源图坏表与无回退缺图落入 `missing_notice` 而非直接中止整单转换；
    - 解除 `validate_structure_reviews` 对 `translation_item_scope is not None` 的禁止条件，保持译后坏表结构审核记录自洽。
  - `app/domains/translation/document_ir_translator.py`：跳过已降级非原生表的表内 HTML 提取，继续翻译其题注、附注及周边正文。
  - `app/domains/document_jobs/render_execution.py`：新增对象级失败重渲染（优先按失败 `block_ids` 单表/单图局部降级，支持直转与翻译），不再动辄整页栅格。
  - `app/services/renderer/image_renderer.py`、`app/services/renderer/table_renderer.py`、`app/services/renderer/native_table_renderer.py`：按计划渲染受控中文缺失提示并保留完整题注/附注与定位锚点。
  - `app/services/renderer/render_evidence.py`、`app/services/renderer/content_contract.py`、`app/services/renderer/render_evidence_validation.py`：按计划扣除受控 `missing_notice` 计数并验真对应提示段落，同时保持未登记丢失 100% 失败关闭。
  - `app/domains/document_jobs/base_quality.py`：`missing_notice` 强制计入 `blocker_count`，锁定 `quality_status="blocked"`。

### Phase 3：纵向单栏表格与图片可读性精修

**目标**：在不切横向页的前提下，显著降低人工整理 Word 表格和图片的时间。

- **预计改动文件**：
  - `app/services/renderer/table_renderer.py` & `app/services/renderer/native_table_renderer.py`：
    - 基于当前 `TableGrid` 文本的内容驱动确定性列宽计算（替换 5 列固定权重与 6 列以上等宽）；
    - 多列表格（`>=6` 列、`>=10` 列）收窄 `w:tcMar` 左右内边距，显式设置 `w:tblLayout w:type="fixed"` 确保单元格自然换行且不超正文宽；
    - 按计划逐行写 `w:cantSplit`。
  - `app/services/renderer/logical_table_plan.py` & `app/services/renderer/table_content_evidence.py`：在 `TableRenderUnit` 固化 `row_cant_split`，证据校验改为逐行比对计划而非强制全表 `True`。
  - `app/services/renderer/image_evidence.py` & `app/services/renderer/image_renderer.py`：实现 `single_column_readable/v1` 确定性单栏图片宽高预算（扣除图注预留高度、不缩小原半栏图、不拉伸小图标、窄槽复合组图自动转纵向单图）。

### Phase 4：Spec 同步、定向回归验证与样例抽检

- 同步更新 `.trellis/spec/backend/word-generation-rules.md` 与 `.trellis/spec/backend/error-handling.md`；
- 按下方最小验证矩阵补齐定向测试，并保留真实样例结构验真与 Word/WPS 视觉抽检记录（不以结构测试代替视觉验收）。

---

## 最小验证矩阵

| 编号 | 覆盖目标 | 关键输入 / 反例 | 预期可观察结果 |
|---|---|---|---|
| V1 历史兼容 | 旧双栏产物重读零回归 | 缺省 `layout_strategy` 的既有双栏 IR + DOCX + metadata | `validate_persisted_renderer_content` 通过，旧 `plan_sha256` 与双栏回归全绿 |
| V2 单栏流与顺序 | 混合单双栏 + 跨栏图表 | 含左右双栏文本、跨栏图表的 v2 IR | 全节 `w:cols=1` 且 `portrait`，无 `column_break`，块顺序与 `block.order` 一致；`base_quality` 不因 `layout_two_column_candidate:*` 卡 `pending` |
| V3 纵向宽表与列宽 | 6–12 列表 & 译后长说明 | 含长测试条件/描述、短数值/单位列、跨列合并的表 | 页面保持纵向，总表宽 `== usable_width`，说明列明显宽于单位列，长文本行 `cantSplit=False` 且通过 `table_content_evidence` 实物校验 |
| V4 对象级坏表兜底 | 同页 1 坏表 + 正常正文/图 | `invalid_table_merge`（有参考图 / 无参考图两例） | 有图时仅坏表替换为局部源图，前后正文可编辑；无图时输出可见缺失提示 + 保留题注/附注，产出可打开草稿且 `quality_status=blocked`、禁止发布 |
| V5 缺图无回退兜底 | 正文图片资产缺失且无 PDF 裁图 | 缺失图片资产 + 存在图注与前后正文 | 输出可见缺失提示并保留图注与前后正文，产出草稿且 `quality_status=blocked` |
| V6 翻译模式打通 | `en2zh` 遇坏表与缺图 | 含 1 张坏表 + 1 张正常表 + 正文的翻译任务 | 坏表走局部兜底（表内标明未翻译），题注/附注及正常正文/表完成翻译并产出译文草稿 |
| V7 内容守恒底线 | 未登记静默丢块/丢图 | 篡改 DOCX 删除 1 张计划内正常图片或 1 段正文 | `ensure_renderer_integrity` 严格抛 `DocumentIntegrityError` 失败关闭，不放行草稿 |
| V8 单栏图片缩放 | 小图标 vs 原半栏工程图 + 长图注 | 原 `bbox` 半栏宽图、小像素图标、窄槽复合组图 | 原半栏图按单栏合理放大、小图标不盲目拉宽、高度预留图注空间、窄槽组图自动纵向排列，`verify_image_report` 验真通过 |

---

## 拟执行验证命令（实施后运行）

```bash
# 新增专用回归模块
.venv/bin/python -m unittest \
  tests.test_single_column_flow_layout \
  tests.test_object_level_local_fallback

# 直接受影响的既有渲染、表格、图片与输入边界回归
.venv/bin/python -m unittest \
  tests.test_input_resource_boundaries \
  tests.test_document_ir_word_renderer_layout \
  tests.test_two_column_reading_order \
  tests.test_image_group_rendering \
  tests.test_image_pdf_fallback \
  tests.test_reviewable_table_structure_fallback \
  tests.test_document_ir_mineru_converter_layout \
  tests.test_formula_rendering \
  tests.test_online_table_value_pdf_binding
```

> 注：以上命令仅覆盖直接受影响的渲染、对象级兜底、输入边界与质量契约，不运行全仓测试、前端构建或生产发布脚本。真实样例的 Microsoft Word / WPS 视觉排版抽检作为后续人工验收项独立保留。

---

## Phase 5 实包调优实施清单（2026-11-28 追加）

- [x] **批次 1**：升级 `table_upstream_coverage.py`（`v2` 多页/无续标/`rowspan`/内联公式/边界行拼接证明）与 `table_structure_recovery.py`/`logical_table_plan.py`（合并瑕疵表几何容错原生化），定向单测 + 5 份实包确认 22 处假阳性占位清零。
- [x] **批次 2**：优化 `image_evidence.py` 单图按比例受控缩放与 `layout_plan.py` 同页 2×N 双栏图行优先配对及图注解耦，定向单测 + `CM1348` 图 3–21 验证。
- [x] **批次 3**：`layout_plan.py`/`render_plan.py` 保留 `特征`/`应用` 等列表型双栏并修正列表缩进；`text_renderer.py`/`word_renderer.py` 同步 `styles.xml`、落地 `part_number`/`category` 与多级标题层级推断，定向单测 + 6 份真实包全量复跑与 Spec 同步。
