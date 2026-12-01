# 第二批实施计划：Word 原生排版增强（P2-01 ~ P2-05 与 B2-06）

## 1. 变更边界声明（`trellis-before-dev`）

- **最小行为差距**：
  1. `strict_single_column/v1` 极宽原生表（10～20 列）被强制压缩在纵向页，缺确定性可读性宽度预算与单表横向单栏节切换；
  2. `RenderPlanV2` 表格策略元数据仍残留旧固定描述，与 `native_table_renderer` 实际列宽、表头行数、逐行 `cantSplit` 与边距脱节；
  3. 表格逐行 `cantSplit` 未结合最终列宽、边距、字号与译后文本估算行高；
  4. 组图长图注仅按条数估算且与图片同锁于 `w:cantSplit` 单行布局表，易触发整组推页或过度压扁图片；
  5. 图片缺少统一的像素数、单边宽高、解码后内存、组级总字节与单份 DOCX 媒体总量双层限制；
  6. 无可用源图或渲染期降级的坏表直接清空为 `missing_notice`，丢失了 HTML 中仍可读的单元格文本。
- **真实所有权位置**：
  - 表格宽度预算、行高估算、横向节与 `TableLayoutPolicy` 冻结：`app/services/renderer/{table_renderer,logical_table_plan,render_plan,native_table_renderer,word_renderer,page_layout_renderer,table_content_evidence,content_contract,render_evidence}.py`、`app/core/config.py`；
  - 组图长图注估算解耦与渲染期媒体预算：`app/services/renderer/{image_evidence,image_renderer,render_preparation,errors,render_event_summary}.py`；
  - 入库像素/解码内存缩放与 `ImageResourceBudget` 装配：`app/services/document_ir/{artifact_validator,mineru_converter}.py`、`app/composition/document_pipeline.py`；
  - 失败表可编辑转录回退：`app/services/document_ir/{models,table_structure_recovery}.py`、`app/domains/document_jobs/{render_execution,base_quality,review_content}.py`。
- **明确不做**：不碰第三～五批（超长翻译单元内拆分、表格上下文 `best_effort`、复核 Manifest、删除状态机、S3 物理删除、语料巡检扩建）；不新增 `.github/workflows` 或任何 GitHub Actions；不改 SQLite/MySQL DDL；不弱化 `IMAGE-001` 校验和或 `strict_single_column/v1` 零双栏门禁。

---

## 2. 有序实施清单

> 按依赖从纯计算与计划模型 → 表格横向与三方验真 → 组图与图片预算 → 失败表可编辑转录 → 契约/文档/Spec 同步顺序推进；每完成一个阶段即跑该阶段定向单测确认绿灯。

### Phase A：表格可读性预算、列宽/字号驱动行高估算与 `TableLayoutPolicy` 冻结（P2-02 + P2-03 + P2-01 基础）

- [x] **A1**：`app/core/config.py` 与任务快照冻结
  - 新增 `render_wide_table_landscape_enabled: bool = True`；
  - 在任务创建/克隆/渲染选项（`DocumentIRRenderOptions`、`request_snapshot`、`execution.py`、`render_execution.py`）透传并冻结该开关（历史缺省 `False`）。
- [x] **A2**：`app/services/renderer/table_renderer.py` 纯算法
  - 实现 `section_usable_dimensions_emu`、`estimate_table_min_readable_width_emu`、`estimate_wrapped_line_count` 与 `plan_row_cant_split_by_layout`；
  - 保持历史 `content_driven_column_widths`、`table_config_for_columns`、`single_column_cell_margin_dxa` 确定性行为，并导出统一的 `build_table_layout_policy(...)`。
- [x] **A3**：`app/services/renderer/render_plan.py` 与 `logical_table_plan.py`
  - 定义 `TableLayoutPolicy` 并挂接至 `TableUnitPlan.layout_policy`（`exclude_if=None`）；
  - 在 `RenderPlanV2` 增加可选 `wide_table_landscape_enabled`（`exclude_if=not value`）；
  - 同步 `RenderDecisionV2.table_policy` 为真实冻结策略；
  - 实现单表横向单栏节调度（仅 `strict_single_column/v1` + `wide_table_landscape_enabled=True`，确保首/末宽表零空白页、相邻宽表共用横向节、后续正文恢复纵向、全部节 `columns=1`）。
- [x] **A4**：`native_table_renderer.py`、`word_renderer.py`、`page_layout_renderer.py`
  - `_render_native_unit` 直接消费 `contract.layout_policy`；
  - 新建 `NEW_PAGE` 节显式保持 `header.is_linked_to_previous = True` 与 `footer.is_linked_to_previous = True`；
  - 确认表题、表体、占位/续表提示、表后附注共处同一横向单栏节内。
- [x] **A5**：三方实物验真与历史兼容（`table_content_evidence.py`、`content_contract.py`、`render_evidence.py`、`render_event_summary.py`、`base_quality.py`）
  - `build_v2_content_evidence` 传入 `render_plan`，有 `layout_policy` 时重算防伪造并核对 DOCX 实际 `w:tblGrid/w:gridCol`、`w:tblHeader`、`w:cantSplit` 与表所属节方向；
  - 登记非阻断警告 `table_wide_exceeds_landscape`；无 `layout_policy` 历史件保持原校验路径零变化。
- [x] **A6**：新增定向测试 `tests/test_table_layout_policy_and_landscape.py`（覆盖 P2-01、P2-02、P2-03 全部正反例与篡改拒收）。

### Phase B：组图长图注分页解耦（P2-04）

- [x] **B1**：`app/services/renderer/image_evidence.py`
  - 新增 `SINGLE_COLUMN_SIZING_POLICY_V2 = "single_column_readable/v2"`；
  - 实现 `estimate_caption_layout(annotations, slot_width_emu, caption_style)`；
  - `image_available_height` 与 `verify_image_report` 支持 `v2` 真实图注高度估算、组图降级原因码 `"caption_height_unfit"` 与长多段图注 `keep_with_next` 释放，同时 100% 兼容既有 `"single_column_readable/v1"` 历史报告。
- [x] **B2**：`app/services/renderer/image_renderer.py`
  - 组图写入前按 `estimate_caption_layout` 评估行高与图片压缩比，超限确定性退回 `single_sequence`（`"caption_height_unfit"`）；
  - 单图长图注应用 `v2` 高度预留与 `keep_with_next` 策略。
- [x] **B3**：补充测试至 `tests/test_image_group_rendering.py` / 新增 `tests/test_image_caption_and_budget.py`（覆盖长图注组图解耦、短图注保持并排、历史 `v1` 报告重验）。

### Phase C：图片像素、解码内存与媒体总量双层预算（P2-05）

- [x] **C1**：`app/core/config.py` 与 `app/composition/document_pipeline.py`
  - 新增 `image_max_pixels`、`image_max_width`、`image_max_height`、`image_max_decoded_bytes`、`image_max_group_bytes`、`docx_max_media_bytes` 及不可变 `ImageResourceBudget` 装配透传。
- [x] **C2**：入库第一层（`app/services/document_ir/artifact_validator.py`、`mineru_converter.py`）
  - 解码前先读头信息检查 `(width, height, mode)` 与硬解压炸弹红线；
  - 超软预算合法大图执行确定性等比缩放与无时间戳重编码，保留 `downscaled_from` 源 `sha256` 溯源，记 `image_asset_downscaled` warning，确保 `DocumentIRAsset.checksum_sha256` 绑定规范化后字节。
- [x] **C3**：渲染第二层（`app/services/renderer/{errors,render_event_summary,render_preparation,image_renderer,image_evidence,word_renderer}.py`）
  - `ImageRenderError` 新增 `"image_budget_exceeded"`；`FIXED_FLAGS` 新增 `"ir_docx_integrity:docx_media_budget_exceeded"`；
  - 组图超 `image_max_group_bytes` / 组解码预算降级 `single_sequence`（`"image_group_budget_exceeded"`）；
  - `single_sequence` 改为逐图流式加载/写入/释放；
  - 单图超预算（未经入库缩放的 IR）抛受控 `ImageRenderError("image_budget_exceeded")`；整份 DOCX 累计媒体字节超 `docx_max_media_bytes` 以 `DocumentIntegrityError` 失败关闭。
- [x] **C4**：在 `tests/test_image_caption_and_budget.py` 补齐像素/宽高/解码内存入库缩放、硬炸弹拒绝、组级降级、流式写入、单图超预算与 DOCX 媒体总量超限失败关闭测试。

### Phase D：失败表可编辑逐格转录回退（B2-06）

- [x] **D1**：数据模型与提取器（`app/services/document_ir/models.py`、`app/services/renderer/table_renderer.py`）
  - `TableStructureReview.preserved_as` 新增 `"editable_transcript"`；
  - 实现 `extract_editable_table_transcript`、`table_editable_transcript_notice_text` 与 `table_editable_transcript_lines`。
- [x] **D2**：转换期与渲染期接入（`table_structure_recovery.py`、`render_execution.py`、`table_renderer.py`）
  - 转换期无可用源图且源 HTML 有可读文本时落 `editable_transcript`（有参考图/裁图时维持原 `TABLE-004` 合同）；
  - 渲染期单栏预检与写期降级优先输出 `editable_transcript`，空表保持 `missing_notice`；
  - `_render_table` 写入提示段 + `|` 分隔逐行可编辑段落，保留原题注/附注。
- [x] **D3**：证据、质量与译后复核同步（`render_evidence_validation.py`、`content_contract.py`、`table_content_evidence.py`、`base_quality.py`、`review_content.py`、`render_event_summary.py`）
  - 核验转录提示段与逐行文本，跳过正文公式扫描；
  - `base_quality` 记 `severity="blocker"` 与 `table_editable_transcript_fallback`，锁定 `blocked / internal_draft`；
  - `review_content.py` 白名单支持译后转录降级追溯，输出 `render_degradation="editable_transcript"`。
- [x] **D4**：新增定向测试 `tests/test_table_editable_transcript_fallback.py`（直转、嵌套表、非法 XML 字符、渲染期写错、翻译模式 + `/review/blocks` 追溯、有参考图优先保图、空表保持 `missing_notice`、篡改转录正文拒收）。

### Phase E：契约、前端、文档与 Spec 同步

- [x] **E1**：刷新 OpenAPI 快照与前端同步
  - 运行 `.venv/bin/python scripts/ops/export_openapi.py` 刷新 `docs/api/openapi.json`；
  - 同步 `frontend/src/api/types.ts`（`preserved_as` 联合类型与 `render_degradation`）及 `frontend/src/utils/format.ts`（新增质量码中文标签：`table_wide_exceeds_landscape`、`image_asset_downscaled`、`table_editable_transcript_fallback`）与 `frontend/src/utils/format.test.ts`。
- [x] **E2**：更新文档与 Trellis Spec
  - `docs/api/document-jobs.md`
  - `.trellis/spec/backend/word-generation-rules.md`
  - `.trellis/spec/backend/error-handling.md`
  - `.trellis/spec/backend/runtime-configuration.md`
- [x] **E3**：触碰范围中文注释/日志/异常文案复核与 `git diff` 审计。

---

## 3. 既有测试合同调整说明

1. **因本次行为演进而可能需精准核对/适配的既有测试**：
   - `tests/test_render_preflight_and_allowlist.py`：若用例中使用含可读单元格文字但带 `\x00` 控制字符的坏表断言 `missing_notice`，需按 B2-06 明确区分“含可读文本的坏表 → `editable_transcript`”与“无可读文本/空表 → `missing_notice`”；
   - `tests/test_single_column_flow_layout.py`：确认 `test_v3_portrait_multi_column_tables...`（显式使用 `single_column_flow/v1`）保持纯纵向零回归，同时在 `strict_single_column/v1` 下单独覆盖横向单栏节新行为；
   - `tests/test_image_group_rendering.py`：确认现有短图注组图测试继续以 `mode="group"` 通过，并兼容 `single_column_readable/v2` 与历史 `v1` 报告验证；
   - `tests/test_reviewable_table_structure_fallback.py`：确认 `TABLE-004` 有参考图/裁图时优先保持图像占位，零退化。
2. **新增核心回归测试模块**：
   - `tests/test_table_layout_policy_and_landscape.py`（P2-01 + P2-02 + P2-03）
   - `tests/test_image_caption_and_budget.py`（P2-04 + P2-05）
   - `tests/test_table_editable_transcript_fallback.py`（B2-06）

---

## 4. 定向最小验证命令清单

```bash
# 1. Python 语法与导入冒烟
.venv/bin/python -m compileall -q app scripts/dev

# 2. Phase A：表格策略冻结、横向单栏节与列宽行高分页
.venv/bin/python -m unittest \
  tests.test_table_layout_policy_and_landscape \
  tests.test_single_column_flow_layout \
  tests.test_document_ir_word_renderer_layout \
  tests.test_datasheet_semantics_and_corpus_audit

# 3. Phase B & C：组图长图注解耦与图片双层预算
.venv/bin/python -m unittest \
  tests.test_image_caption_and_budget \
  tests.test_image_group_rendering \
  tests.test_image_normalization_pipeline \
  tests.test_mineru_artifact_validator

# 4. Phase D：失败表可编辑转录与降级复核
.venv/bin/python -m unittest \
  tests.test_table_editable_transcript_fallback \
  tests.test_object_level_local_fallback \
  tests.test_multifragment_table_local_fallback \
  tests.test_render_preflight_and_allowlist \
  tests.test_reviewable_table_structure_fallback

# 5. OpenAPI 契约核对
.venv/bin/python scripts/ops/export_openapi.py --check
.venv/bin/python -m unittest tests.test_openapi_export

# 6. 前端定向单测与构建
npm --prefix frontend run test:unit -- src/utils/format.test.ts
npm --prefix frontend run build
```

---

## 5. 高风险文件、质量门禁与回滚点

- **高风险文件**：
  - `app/services/renderer/render_plan.py`、`content_contract.py`、`render_evidence.py`（影响 `plan_sha256` 与历史持久化主件重验，必须坚守新字段 `exclude_if` 省略与 `docx_quality` 结构不变）；
  - `app/services/renderer/image_evidence.py`（RND-503 严格三方认证，必须严格区分 `single_column_readable/v1` 与 `v2`）；
  - `app/services/document_ir/artifact_validator.py`（必须先头检硬红线再解码，防止大图缩放前 OOM）。
- **进入 Phase 2（`task.py start`）前的确认门禁**：
  - [x] 用户审阅并明确批准本任务 `prd.md`、`design.md`、`implement.md` 及两项策略确认点；
  - [x] `python3 ./.trellis/scripts/task.py validate 12-01-batch2-word-native-layout` 通过。
