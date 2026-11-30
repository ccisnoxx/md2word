# PR #93 收口修复实施与最小验证计划

## 当前阶段与实施准入条件

- [x] 完成 P1-1、P1-2、P2 源码实证与技术方案确认（A1 复核层追溯降级前译文 IR；A2 跨页多片段表短期安全收敛；P2 基线写保护）
- [x] 创建 Trellis 任务 `12-01-pr93-review-closure-and-audit-baseline-guard`（当前状态：`in_progress`，实施与定向验证已完成，待提交确认）
- [x] 完成 `prd.md`、`design.md`、`implement.md` 与 `implement.jsonl`/`check.jsonl` 准备
- [x] 用户已审阅确认本规划文档
- [x] 已执行 `python3 ./.trellis/scripts/task.py start 12-01-pr93-review-closure-and-audit-baseline-guard` 并完成全部阶段实施与定向验证

---

## 实施顺序

### 阶段 1：P1-1 后端译后降级复核一致性与 OpenAPI 同步

1. **`app/domains/document_jobs/views/quality_review.py`**
   - 在 `DocumentReviewContentSnapshotResponse` 新增可选字段 `degraded_target_source_ir_file_id: QualityId | None = Field(default=None, exclude_if=lambda value: value is None)`。
   - 在 `DocumentReviewBlockItemResponse` 新增可选字段 `render_degradation: Literal["missing_notice"] | None = Field(default=None, exclude_if=lambda value: value is None)`。
2. **`app/domains/document_jobs/review_content.py`**
   - 在 `_Read` 扩展 `target_content_ir`、`degraded_target_source_ir_file_id`、`degraded_target_block_ids` 与 `missing_notice_block_ids`。
   - 实现 `_resolve_pre_degradation_ir(read, final_file)`：有界多跳追溯 `degraded_from_document_ir_file_id` 链（环检测、跳数上限、同租户/公司/任务/源 PDF/同代次/同翻译元数据、全链文件并入 `read.observed` 与 `read.live_files`）。
   - 实现 `_verify_object_degradation_diff(pre_ir, final_ir)`：严格白名单比对块、页面、逻辑表组（含 `upstream_coverage` 依赖闭包与已有空续片 `owner_block` 边界）、`missing_asset_notices`、`table_structure_reviews`、`pdf_value_column_unresolved`、`table_placeholders`、`assets` 与其余元数据，任何未登记差异抛 `_conflict()`。
   - 接线 `_translation`、`_log_evidence`（`restored_sha256` 校验改读 `read.target_content_ir`）、`_parts`（`side="target"` 改读 `read.target_content_ir`）、`_block`（精准标注 `render_degradation="missing_notice"`）及 `private_identity` / `Snapshot` 构建。
3. **后端定向测试**
   - 扩展 `tests/test_multifragment_table_local_fallback.py`：
     - 对 `test_v5_*`（`en2zh` 跨页第 2 片段降级 `mixed`）与 `test_v6_*`（`en2zh` 整组降级 `missing_notice`）取消仅限 `direct` 的限制，断言 `GET /review/blocks` 与 `GET /review/blocks/{degraded_block_id}` 均返回 `200`，核验 `degraded_target_source_ir_file_id`、降级块精准 `render_degradation="missing_notice"`（健康第 1 片段不含该字段）及降级前译文 `table_text` 与批次证据完整返回。
     - 新增多跳对象级降级链（同代连续降级 2 次）正例，以及降级链成环、跨代次/跨批次链接、降级后篡改非降级正文或伪造表块改动等负例（断言严格返回 `409` / 越权 `403`）。
   - 核验既有 `tests/test_document_job_review_blocks_api.py` 非降级场景保持 100% 兼容且省略新可选字段。

### 阶段 2：P1-2 后端投影收口、OpenAPI 同步与前端 P1-1 / P1-2 接线

1. **`app/domains/document_jobs/quality_review_projection.py`**
   - 在 `_project_value_column_review_bindings` 读取 `fragments = list(_field(validation, "fragments"))` 后新增 `if len(fragments) != 1: return None`。
   - 扩展 `tests/test_table_value_review_binding_api.py`：新增跨页 2 片段逻辑表（表头继承产生 `value_column_span_ambiguous`）用例，验证 `GET /quality/tables` 返回 `value_column_findings` / `unresolved_value_columns`、`source_spans` 长度为 2、`table_semantics_confirmation_required=true`，且省略 `value_column_review_bindings`；同报告中的单片段原生表仍正常返回绑定。
2. **OpenAPI 快照同步**
   - 运行 `.venv/bin/python scripts/ops/export_openapi.py` 更新 `docs/api/openapi.json`，并校验 `export_openapi.py --check`。
3. **前端 P1-1 降级译文提示（`frontend/src/api/types.ts`、`ReviewContentPane.vue`）**
   - 在 `types.ts` 同步 `degraded_target_source_ir_file_id` 与 `render_degradation`。
   - 在 `ReviewContentPane.vue`：
     - 对 `selectedBlock.render_degradation === "missing_notice"` 的翻译表块（含 `mixed` 混合表坏片段）展示醒目警告条，明示“Word 已降级为可见缺失提示、下方译文取自降级前已核验译文 IR 供人工对照补表”，并将表格译文列标签切换为 `降级前译文（Word 未写入）`；
     - 对直转模式 `mixed` 混合表坏片段同步补齐缺失提示横幅。
4. **前端 P1-2 跨页多片段表只读收敛（`tableValueColumnReview.ts`、`useTableValueColumnReview.ts`、`TableValueColumnReviewDrawer.vue`、`ReviewContentPane.vue`）**
   - 在 `TableValueFragmentDraft` 增加 `sourceSpanCount` 与 `readOnlyReason: "multifragment_unsupported" | null`。
   - 在 `buildInitialFragmentDrafts` 对 `source_spans.length > 1 && !binding` 的片段标记 `readOnlyReason = "multifragment_unsupported"` 且其 correction 默认 `enabled = false`。
   - 更新 `validateAndBuildTableValueReviews` 与 `applyProvenanceJsonToDrafts`：禁止将只读多片段表写入提交载荷、纯只读文档返回明确只读提示、混合文档仅允许提交单片段表、显式 `fragment_id` 导入指向只读片段时整批原子拒绝。
   - 更新 `useTableValueColumnReview.ts` 暴露 `hasEditableFragments`，更新 `TableValueColumnReviewDrawer.vue` 呈现只读警示条并禁用相关编辑/导入/提交控件；在 `ReviewContentPane.vue` 表格发现卡片同步显示跨页只读提示。
5. **前端定向单测与生产构建**
   - 扩展 `frontend/src/features/document-review/tableValueColumnReview.test.ts`：覆盖纯多片段只读态、混合文档（单片段可提 + 多片段隔离只读）、显式 `fragment_id` 导入原子拒绝多片段表。
   - 如适合，补充组件/辅助函数测试覆盖 `ReviewContentPane.vue` 降级译文提示逻辑，并执行 `cd frontend && npm run build`。

### 阶段 3：P2 离线语料巡检脚本基线写保护与原子落盘

1. **`scripts/dev/run_corpus_audit.py`**
   - 新增 `_atomic_write_text(target: Path, content: str)` 原子写入辅助函数（同目录临时文件 + `fsync` + `os.replace` + 异常清理）。
   - 新增 CLI 参数 `--force-write-failing-baseline`（校验必须与 `--write-baseline` 配合使用，否则返回退出码 `1`）。
   - 在 `run_corpus_audit` 与 `main` 中统一 `effective_strict = bool(strict or (write_baseline_path is not None))`：
     - 当 `gate_failures` 非空且未传 `--force-write-failing-baseline` 时，跳过写入 `write_baseline_path`，保护原基线文件不被修改；
     - 在 `summary.json` 记录 `baseline_write` 状态（无绝对路径），在 `report.md` 与 stderr 明确输出基线写入/跳过/强制覆写状态；
     - 门禁失败一律返回退出码 `2`（即使显式强制写入基线）。
2. **巡检定向测试**
   - 扩展 `tests/test_datasheet_semantics_and_corpus_audit.py`：
     - 预先计算 `baseline.json` 的 SHA-256 哈希，覆盖指标退化、缺失基线样本、零样本、持久化验真失败时带 `--write-baseline` 运行：断言退出码为 `2` 且基线文件哈希不变（或新路径未创建）、`summary.json`/`report.md` 准确标注跳过写入；
     - 覆盖 `--force-write-failing-baseline` 强制写入时基线更新且退出码仍为 `2`；
     - 覆盖单独传入 `--force-write-failing-baseline` 返回退出码 `1`；
     - 覆盖全通过时 `--write-baseline` 原子写入成功且返回 `0`。

### 阶段 4：文档、中文注释核对与 Spec 同步

1. 对本次所有新增/修改的 Python、TypeScript、Vue 注释、docstring、日志与错误文案做中文核对。
2. 同步更新：
   - `docs/api/document-jobs.md`（补充 `/quality/tables` 的多片段不投影 binding 边界与 `/review/blocks` 降级前译文来源字段说明）；
   - `docs/dev/multi-vendor-corpus-audit-and-semantics-workflow.md`（同步 `--strict`、`--write-baseline` 写保护与 `--force-write-failing-baseline` 用法与退出码）；
   - `.trellis/spec/backend/error-handling.md`（记录翻译模式对象级降级后复核层沿 `degraded_from_document_ir_file_id` 链严格白名单核验合同）与 `.trellis/spec/backend/word-generation-rules.md`（记录多片段表参数值列 binding 短期收敛边界）。

---

## 最小验证矩阵

| 编号 | 验证场景 | 预期结果 | 证据层级 |
| --- | --- | --- | --- |
| **V1** | 翻译模式跨页表第 2 片段降级（`mixed`）与整组降级（`missing_notice`）后调用 `/review/blocks` 与 `/review/blocks/{id}` | 均返回 `200`；`degraded_target_source_ir_file_id` 指向根译文 IR；仅降级块标注 `render_degradation="missing_notice"`；返回源文与降级前译文 `table_text` 与批次证据 | 后端 eager Worker `TestClient` 定向测试 |
| **V2** | 翻译模式单次渲染连续两次对象级降级（多跳 `degraded_from_document_ir_file_id` 链） | 正确追溯到根译文 IR，`/review/blocks` 与详情返回 `200` | 后端 `unittest` |
| **V3** | 降级链防篡改负例（环链、跨代/跨任务/跨批次、篡改非降级正文或未登记表块改动） | 严格失败关闭（`409` / 越权 `403`） | 后端 `unittest` |
| **V4** | 跨页 2 片段表参数值列歧义 vs 同报告单片段原生表调用 `/quality/tables` | 多片段表保留 findings/unresolved/`source_spans`(len=2) 与报告级确认标志但省略 `value_column_review_bindings`；单片段表正常返回 binding | 后端 FastAPI `TestClient` 定向测试 |
| **V5** | OpenAPI 快照一致性 | `export_openapi.py --check` 与 `test_openapi_export` 通过 | 后端 `unittest` |
| **V6** | 前端跨页多片段只读收敛（纯多片段、单/多混合、显式 `fragment_id` 导入拒绝） | 多片段只读不可提交、不阻断单片段提交、非法导入整批原子拒绝 | 前端 Vitest 单测 |
| **V7** | 前端类型检查与生产构建（含 `ReviewContentPane.vue` 降级提示与 `TableValueColumnReviewDrawer.vue` 只读态） | `vue-tsc --noEmit && vite build` 零错误 | `cd frontend && npm run build` |
| **V8** | `run_corpus_audit.py` 基线写保护（退化/缺样本/零样本/验真失败） | 退出码为 `2`，既有 `baseline.json` SHA-256 哈希完全不变，报告明确标注跳过写入 | 后端 `unittest` |
| **V9** | `run_corpus_audit.py` `--force-write-failing-baseline` 正反例与全通过原子写入 | 无 `--write-baseline` 返回 `1`；带开关强制写入后退出码仍为 `2`；全通过返回 `0` 且无残留 `.tmp` 文件 | 后端 `unittest` |

---

## 最小执行命令（规划阶段不执行，实施完成后执行）

```bash
# 1. P1-1 & P1-2 & P2 后端定向测试与 OpenAPI 检查
.venv/bin/python -m unittest -v \
  tests.test_multifragment_table_local_fallback \
  tests.test_document_job_review_blocks_api \
  tests.test_table_value_review_binding_api \
  tests.test_quality_review_pagination_and_semantics_state \
  tests.test_datasheet_semantics_and_corpus_audit \
  tests.test_openapi_export.OpenAPIExportTests.test_export_openapi_writes_snapshot_and_check_passes

.venv/bin/python scripts/ops/export_openapi.py --check

# 2. P1-1 & P1-2 前端定向单测与生产构建
cd frontend && npx vitest run \
  src/features/document-review/tableValueColumnReview.test.ts \
  src/features/document-review/useDocumentReviewSession.test.ts
cd frontend && npm run build
```

---

## 评审门禁、回退点与未覆盖边界

- **不扩大范围**：不改造 DocumentIR 长期内容/呈现分离结构，不放开跨页多片段表核定重放，不顺带做全仓回归或配置自动 CI。
- **回退点**：P1-1（`review_content.py` + `views/quality_review.py` + `ReviewContentPane.vue`）、P1-2（`quality_review_projection.py` + `tableValueColumnReview*` + `TableValueColumnReviewDrawer.vue`）、P2（`scripts/dev/run_corpus_audit.py`）三者正交解耦，可独立核查与回退。
- **未覆盖边界**（实施结果中须如实披露）：真实浏览器 Playwright 视觉交互验收、真实 MinerU 与翻译模型长文档压测、Word/WPS 逐页视觉检查不在本轮离线定向验证范围内。

---

## 实际执行验证记录

- `.venv/bin/python -m unittest -v tests.test_multifragment_table_local_fallback tests.test_document_job_review_blocks_api tests.test_table_value_review_binding_api tests.test_quality_review_pagination_and_semantics_state tests.test_datasheet_semantics_and_corpus_audit tests.test_openapi_export.OpenAPIExportTests.test_export_openapi_writes_snapshot_and_check_passes` → **22/22 OK**（耗时 44.492s）
- `.venv/bin/python scripts/ops/export_openapi.py --check` → **`ok: True, changed: False`（180 paths / 401 schemas）**
- `cd frontend && npx vitest run src/features/document-review/tableValueColumnReview.test.ts src/features/document-review/useDocumentReviewSession.test.ts` → **13/13 passed（2 files）**
- `cd frontend && npm run build` → **`vue-tsc --noEmit && vite build` 通过（4.10s）**
