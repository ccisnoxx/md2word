# PR #93 收口修复：译后降级复核一致、跨页表核定只读收敛与巡检基线写保护

## 目标

基于 `43e7f265`（PR #93 分支 `fix/p1-p2-table-review-audit` / 当前本地 `main`）的复查结论与已确认技术路线，补齐合并前的最后三项关键收口问题，打通“转换容错 → 人工复核 → 离线巡检基线保护”闭环：

1. **P1-1（翻译表格降级后复核工作台一致可读）**：采用**复核层追溯降级前译文 IR**方案。当翻译任务在 Word 渲染期发生对象级降级（清空失败表块 `block.html` 转为 `missing_notice`）后，`GET /api/v1/document-jobs/{job_id}/review/blocks` 与 `GET /api/v1/document-jobs/{job_id}/review/blocks/{block_id}` 不再返回 `409`，而是沿 `degraded_from_document_ir_file_id` 链严格核验并读取降级前译文 IR 提供译文对照与批次哈希验真，同时基于最终 IR 在 API 与界面清晰标明该表块在 Word 中已降级为可见缺失提示。
2. **P1-2（跨页多片段表参数值列核定短期安全收敛）**：后端在投影 `value_column_review_bindings` 时仅对单片段原生逻辑表输出可操作绑定，避免跨页多片段表被暴露为可核定却在提交新代时必然撞 `409 / unsupported_shape`；前端同步识别跨页多片段表并置为明确只读提示、禁止手工填写指纹或导入/提交，引导用户在生成的 Word 中人工修改。
3. **P2（严格巡检失败不得覆盖基线文件）**：保护 `scripts/dev/run_corpus_audit.py` 的 `--write-baseline` 写入路径——默认隐式启用严格门禁，只要 `gate_failures` 非空即拒绝写入或覆盖既有基线文件并返回退出码 `2`；仅在显式传入 `--force-write-failing-baseline` 时才允许强制写入失败基线，并统一使用临时文件原子 `replace()` 落盘。

## 背景与源码实证

### 问题一（P1-1）：翻译表格渲染期对象级降级后 `/review/blocks` 返回 409

- **实证位置**：
  - `app/domains/document_jobs/render_execution.py`（`_degrade_table_blocks_to_missing_notice` 与 `_degrade_render_failure_object`）：翻译模式表格在渲染期降级时将目标块 `block.html = None`，写入 `missing_asset_notices` 与 `table_structure_reviews`，并在注册新 `document_ir` 文件元数据时记录 `degraded_from_document_ir_file_id = ir_file.id`（连续多次降级会形成多跳链）。
  - `app/domains/document_jobs/review_content.py`（`_translation` 与 `_log_evidence`）：
    1. `_translation()` 分别对 `read.source_ir` 与 `read.final_ir` 抽取翻译单元，严格要求 `set(read.source_units) == set(read.target_units)`；因降级后 `final_ir` 目标表格 `block.html` 被清空，表内目标单元全部消失，直接抛出 `409 quality_evidence_conflict`。
    2. `_log_evidence()` 亦直接从 `read.final_ir` 重算各成功批次的 `restored_sha256` 并与 AI 调用日志比对，同样因 `block.html` 为空而冲突。
    3. `_parts()` 从 `read.final_ir` 投影 `target` 侧表格文本；若不回溯降级前译文 IR，即便放行状态码，人工复核仍看不到原译文内容。
  - 既有测试 `tests/test_multifragment_table_local_fallback.py`（`test_v5_*` 与 `test_v6_*`）仅在 `mode == "direct"` 时断言了 `review_blocks_status == 200`，未覆盖 `mode == "en2zh"`。
  - 前端 `frontend/src/features/document-review/ReviewContentPane.vue` 仅在 `tableItem.render_state === "missing_notice"` 时显示缺失提示横幅，对跨页表局部降级产生的 `render_state === "mixed"` 坏片段未显式提示“Word 未写入、下方译文来自降级前译文 IR”。

### 问题二（P1-2）：跨页多片段表投影了可操作绑定，但提交新代必被拒绝

- **实证位置**：
  - 表格校验器 `app/services/tables/validator.py` 支持跨页多片段逻辑表继承前页表头并产出 `table_semantics:value_column_span_ambiguous` 发现项。
  - 后端投影 `app/domains/document_jobs/quality_review_projection.py::_project_value_column_review_bindings` 遍历 `validation.fragments`，未检查 `len(fragments) == 1`，因此会向前端输出跨页多片段表的 `value_column_review_bindings`。
  - 后端重放核验 `app/services/document_ir/table_value_column_review.py::resolve_table_value_column_review` 与 `app/services/document_ir/logical_table_group.py::validate_logical_table_groups` 均明确限制 `len(group.fragments) != 1`，导致提交新代入口 `app/domains/document_jobs/use_cases/table_value_generation.py` 必然拒绝（`409 / table_value_column_review_invalid`）。
  - **前端实证补充**：`frontend/src/features/document-review/tableValueColumnReview.ts` 与 `TableValueColumnReviewDrawer.vue` 在后端不返回 `binding` 时会将 `provenanceBound` 设为 `false`，并开放手工填写指纹/指针和导入表单。因此仅在后端隐藏 binding 仍会留下“可手填提交后撞 409”的体验缺陷，前端必须同步识别跨页多片段表并明确置为只读不可提交态。

### 问题三（P2）：严格巡检失败时仍覆盖基线文件

- **实证位置**：
  - `scripts/dev/run_corpus_audit.py::run_corpus_audit` 在计算完 `gate_failures` 并写出 `summary.json` / `report.md` 后，仅判断 `if write_baseline_path is not None:` 即直接 `target_baseline.write_text(...)`，随后 `main()` 才依据 `gate_failures` 返回退出码 `2`。
  - 这导致 `--baseline baseline.json --write-baseline baseline.json --fail-on-regression`（或 `--strict`）在发生退化、零样本、空交集、缺基线或验真失败时，已经用失败结果覆写了基线文件；同时单独传 `--write-baseline` 未隐式启用严格门禁，且直接写文件缺少原子替换保护。

## 需求

1. **R1 译后表格对象级降级后的复核内容一致性与前端可见提示（P1-1）**：
   - 翻译任务在渲染期发生表格（或图片）对象级降级后，`GET /review/blocks` 与 `GET /review/blocks/{block_id}` 必须返回 `200`（不返回 `409`）。
   - 复核层仅在最终 IR 存在合法 `degraded_from_document_ir_file_id` 链时追溯降级前根译文 IR，并执行严格对账：
     - 同一租户/公司/任务、同一源 PDF、同一代次（`retry_count`）、同一 `translation` 元数据（含 `source_document_ir_file_id`、`batch_ids`、`ai_call_log_file_ids`）；
     - 降级链无环、无超长跳数、全链文件均受 `snapshot_id` 与读尾 TOCTOU 一致性检查覆盖；
     - 降级前译文 IR 与最终 IR 的差异严格限定在已登记 `missing_asset_notices` 对应的对象级降级字段内（不得出现任何非降级块正文/HTML/注释/列表/页面/元数据篡改）。
   - 使用已验证的降级前译文 IR 完成 `source_units == target_units` 与 AI 调用日志 `restored_sha256` 校验，并在 `/review/blocks/{block_id}` 返回可复核的 `target` 侧译文分片；同时以最终 IR 作为渲染态真相源保留 `missing_notice` / `mixed` 表格状态、位置与阻塞标记。
   - 在复核 API 响应中以向后兼容可选字段（非降级时省略）标明降级前译文来源 IR 与单个降级块的 `missing_notice` 渲染降级态；前端 `ReviewContentPane.vue` 据此明确提示“目标译文仍可复核、该表块未成功进入 Word、Word 中使用了缺失提示”，覆盖整表 `missing_notice` 与跨页局部降级 `mixed` 两种场景。
   - 任何伪造降级链、跨任务/跨代/跨批次链接、或最终 IR 存在未登记篡改的情况，必须继续严格返回 `409`（或越权 `403`）失败关闭。

2. **R2 跨页多片段表参数值列核定短期只读收敛（P1-2）**：
   - 后端 `_project_value_column_review_bindings` 仅当 `len(validation.fragments) == 1` 且 `render_state == "native"` 时投影 `value_column_review_bindings`；对跨页多片段逻辑表（`len(validation.fragments) > 1`）不投影可操作 binding，同时完整保留 `value_column_findings`、`unresolved_value_columns`、`source_spans` 及整份报告级 `table_semantics_confirmation_required` / `table_semantics_findings_count`。
   - 前端复核工作台对多片段逻辑表（`source_spans.length > 1` 且无服务端 binding）明确标记为只读不可重放：
     - 在核定抽屉内展示明确只读提示（“该问题位于跨页多片段逻辑表，当前不支持自动重放核定，请在生成的 Word 中人工修改”），默认不勾选、禁用单元格核定控件/指纹输入与 JSON 导入回填；
     - 当文档同时包含单片段表与多片段表时，仅允许编辑、导入与提交单片段表；当文档全部待核定项均位于多片段表时，禁用提交按钮并展示清晰只读说明（不显示误导性的指纹/勾选缺失错误）；
     - 导入 JSON 若试图通过显式 `fragment_id` 指向只读多片段表，整批原子拒绝并给出明确原因；
     - 在内容对照区的表格语义发现区块同步给出跨页只读提示。
   - 不放宽后端 `resolve_table_value_column_review` / `validate_logical_table_groups` 的 `len(group.fragments) != 1` 失败关闭约束。

3. **R3 离线语料巡检脚本基线写保护与原子落盘（P2）**：
   - `scripts/dev/run_corpus_audit.py` 在传入 `--write-baseline` 时默认隐式启用严格门禁（检查零样本、`persisted_failed > 0`，配合 `--baseline` 时额外检查空交集、缺失基线样本与指标退化）。
   - 只要门禁失败项 `gate_failures` 非空，默认**严禁写入或覆盖** `--write-baseline` 目标文件（既有基线字节与哈希保持不变，新路径不创建文件），在 `summary.json`、`report.md` 与 stderr 明确记录已跳过基线写入，并返回退出码 `2`。
   - 新增显式开关 `--force-write-failing-baseline`（必须与 `--write-baseline` 配合使用，否则返回退出码 `1`）：仅在显式指定时允许将失败结果写入基线文件，但门禁失败仍返回退出码 `2`。
   - 基线文件写入统一改为“目标同目录临时文件 + 原子 `os.replace()`”，异常时清理临时文件，防止半写入损坏基线。
   - 不传 `--write-baseline` / `--strict` / `--fail-on-regression` 的默认探索模式行为与退出码 `0` 保持向后兼容。

4. **R4 范围与项目约束**：
   - 同步刷新 `docs/api/openapi.json`、`frontend/src/api/types.ts`、`docs/api/document-jobs.md`、`docs/dev/multi-vendor-corpus-audit-and-semantics-workflow.md` 及相关 `.trellis/spec/` 文档。
   - 不新增数据库表/字段、新第三方依赖或 GitHub Actions / 自动 CI 门禁；不改变 DocumentIR 持久化渲染契约；按项目规则仅执行定向有效检查。

## 验收标准

- [x] **AC1 → R1（翻译表格单片段与整组降级后复核可读）**：
  - 翻译模式（如 `en2zh`）下，跨页逻辑表仅第 2 片段渲染失败降级（`mixed`）以及整张逻辑表 setup 失败降级（`missing_notice`），以及单次渲染连续触发两次对象级降级（多跳 `degraded_from_document_ir_file_id` 链）：
    - `GET /review/blocks` 返回 `200`，`content_snapshot.degraded_target_source_ir_file_id` 指向降级前根译文 IR，且精确在降级表块上标注 `render_degradation="missing_notice"`（未降级的同组第 1 片段不标注）；
    - `GET /review/blocks/{degraded_block_id}` 返回 `200`，包含源文与降级前已核验译文 `table_text` 分片、批次完整性证据与 `missing_notice`/`mixed` 表格状态；
    - 未降级的正常翻译/直转任务响应中省略上述两个可选字段，与既有契约逐字段一致。
- [x] **AC2 → R1（降级链防篡改与失败关闭负例）**：
  - 若降级链存在环、指向其他任务/其他代次/其他批次日志的 IR、降级前 IR 不可用、或最终 IR 除合法对象级降级之外篡改了非降级正文/表块 HTML/题注/页信息：`GET /review/blocks` 仍严格返回 `409`（越权文件返回 `403`），绝不静默跳过哈希核验或放行篡改内容。
- [x] **AC3 → R1（前端降级译文提示展示）**：
  - `ReviewContentPane.vue` 在 `selectedBlock.render_degradation === "missing_notice"` 且为翻译降级译文来源时，明确展示“该表块未成功进入 Word，Word 中已使用缺失提示，下方译文来自降级前译文 IR 仍可复核”的醒目提示，并将表格文本译文列标明为非 Word 实写译文；直转或 `mixed` 混合表坏片段亦展示清晰缺失提示。
- [x] **AC4 → R2（后端不投影多片段 binding + 前端只读收敛）**：
  - 后端构造跨页 2 片段逻辑表（含跨页表头继承产生的 `value_column_span_ambiguous`）：`GET /quality/tables` 返回 `value_column_findings` / `unresolved_value_columns` 与 `source_spans`（长度 2）且 `table_semantics_confirmation_required=true`，但省略 `value_column_review_bindings`；同报告中的单片段原生表仍正常返回 `value_column_review_bindings`。
  - 前端单测覆盖：
    - 纯多片段待核定表：片段标记 `readOnlyReason="multifragment_unsupported"`，默认不勾选、`canSubmit === false`、不展示指纹缺失误导错误、拒绝显式 `fragment_id` 导入；
    - 混合文档（1 张单片段表 + 1 张多片段表）：仅单片段表可编辑并成功构造 `replay_table_value_columns` 提交载荷，多片段表绝不混入提交数组；
    - 既有单片段已绑定/未绑定单测保持全部通过。
- [x] **AC5 → R3（严格巡检失败不覆盖基线 + 原子写入）**：
  - 预先记录已有 `baseline.json` 的 SHA-256 哈希；分别在零样本、缺失基线样本、持久化验真失败、指标退化场景下运行带 `--write-baseline baseline.json`（含组合 `--baseline baseline.json --fail-on-regression` / `--strict` / 仅 `--write-baseline`）的巡检：
    - 退出码均为 `2`；
    - `baseline.json` 的 SHA-256 哈希完全不变（若原文件不存在则仍不创建）；
    - `summary.json` 与 `report.md` 明确记录 `baseline_write.status = "skipped_gate_failed"` 及跳过原因；
  - 显式传入 `--force-write-failing-baseline` 时：基线文件被原子更新，但门禁失败退出码仍为 `2`；单独传入 `--force-write-failing-baseline` 无 `--write-baseline` 返回退出码 `1`；
  - 全部通过场景下 `--write-baseline` 原子写入成功并返回 `0`。
- [x] **AC6 → R4（定向验证、OpenAPI 与文档同步）**：
  - 后端定向 `unittest`、`export_openapi.py --check`、前端定向 `vitest` 与 `npm run build` 均通过；相关 API 文档与 `.trellis/spec/` 同步更新，且触碰范围中文注释/日志/异常文案一致。

## 不在本任务范围内

- **长期内容与呈现分离架构改造**：在 `DocumentIR` 中保留失败表 `block.html` 并引入独立 `render_disposition` 驱动渲染器与持久化验真（留作后续阶段与“失败表可编辑逐格转录/参考图降级阶梯”一并设计）。
- **跨页多片段表在线人工核定完整支持**：放开 `resolve_table_value_column_review`、`validate_logical_table_groups`、`logical_table_plan._apply_value_column_review` 与 `pdf_value_column_review_flow` 的多片段重放闭环（留作后续独立任务）。
- 全仓回归测试、真实 MinerU/真实翻译模型长文档验证、Playwright 真实浏览器验收、Word/WPS 逐页视觉检查、GitHub Actions / 自动 CI、代码提交或推送。
