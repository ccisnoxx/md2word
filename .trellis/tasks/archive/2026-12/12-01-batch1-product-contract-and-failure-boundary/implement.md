# 第一批稳定化实施计划（P1-01 ~ P1-04）

## 1. 变更边界声明（`trellis-before-dev`）

- **最小行为差距**：
  1. `single_column_flow/v1` 默认仍产出局部双栏节，需新增严格单栏默认策略 `strict_single_column/v1` 并加 OOXML 零双栏/零断栏硬校验；
  2. 渲染降级当前使用异常黑名单，需收紧为受控可恢复异常白名单并让内部程序错误与图片 checksum 篡改失败关闭；
  3. 渲染降级默认固定 5 轮全量重渲染，需引入单遍只读对象预检批量单跳收敛 + 写期动态有界兜底与总耗时预算；
  4. 失败重试与人工新代共用 `retry_count < p0_document_job_max_retries`，需在保留 `retry_count` 单调存储代次前提下拆分计数与配额。
- **真实所有权位置**：
  - 策略与 OOXML 断言：`app/services/renderer/layout_plan.py`、`render_evidence.py`、`render_evidence_validation.py`；
  - 异常白名单与预检：`app/services/renderer/errors.py`、`render_preparation.py`、`app/domains/document_jobs/render_execution.py`；
  - 代次配额拆分：`app/domains/document_jobs/{models,new_generation,result_state}.py` 及三套仓储 `file`/`sqlite`/`mysql`。
- **明确不做**：不碰第二～五批（超宽表横向节、RenderPlan 表格策略冻结、翻译单元内拆分、复核 Manifest、删除状态机/S3 删除、P1-10 GitHub Actions / CI 门禁）；不改 SQLite/MySQL DDL 表结构；不弱化任何翻译完整性或图片缺失 V7 门禁。

---

## 2. 有序实施清单

> 按依赖从底层纯规则向执行编排与跨层契约推进；每个阶段完成后立即跑该阶段定向单测确认绿灯再进下一阶段。

### Phase A：严格单栏策略与单栏策略族抽象（P1-01）

- [x] **A1**：`app/services/renderer/layout_plan.py`
  - 新增 `STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY = "strict_single_column/v1"`、`SINGLE_COLUMN_FAMILY_STRATEGIES`、`is_single_column_strategy`、`allows_compact_feature_two_col`；
  - 更新 `LayoutStrategy`、`SUPPORTED_LAYOUT_STRATEGIES`、`build_image_plan`、`build_layout_plan` 与 `_build_single_column_regions(..., allow_compact_feature_two_col=...)`。
- [x] **A2**：全仓单栏策略族判定统一（共 12 处）
  - `app/services/renderer/render_plan.py`
  - `app/services/renderer/logical_table_plan.py`
  - `app/services/renderer/native_table_renderer.py`
  - `app/services/renderer/word_renderer.py`
  - `app/services/renderer/image_evidence.py`
  - `app/services/renderer/render_evidence.py`
  - `app/services/renderer/render_evidence_validation.py`
  - `app/services/renderer/render_event_summary.py`
  - `app/domains/document_jobs/base_quality.py`
  - `app/domains/document_jobs/execution.py`
  - `app/domains/document_jobs/render_execution.py`
  - `scripts/dev/formal_mineru_conversion.py`、`scripts/dev/run_corpus_audit.py`
- [x] **A3**：严格单栏 OOXML 实物不变量断言
  - 在 `render_evidence.py` 与 `render_evidence_validation.py` 增加 `ir_docx_integrity:strict_single_column_violated`（校验 `word/document.xml` 全部 `w:sectPr/w:cols` 与 `w:br[@w:type='column']` 及 `render_plan` 操作）。
- [x] **A4**：默认策略切换与前端文案
  - `app/core/config.py`：`default_render_layout_strategy` 默认切换为 `"strict_single_column/v1"`；
  - `frontend/src/utils/format.ts`：补充 `"strict_single_column/v1"` 中文文案。
- [x] **A5**：补充与更新单栏回归测试（`tests/test_single_column_flow_layout.py`、`tests/test_datasheet_semantics_and_corpus_audit.py`）。

### Phase B：可恢复渲染异常白名单与内部缺陷失败关闭（P1-03）

- [x] **B1**：新增 `app/services/renderer/errors.py`
  - 定义 `RecoverableRenderError`、`ImageRenderError`、`RecoverableFormulaError`、`RECOVERABLE_OBJECT_RENDER_ERRORS`、`RECOVERABLE_PAGE_RENDER_ERRORS`。
- [x] **B2**：渲染层异常收敛
  - `app/services/renderer/table_renderer.py`：`TableRenderError` 改继承 `RecoverableRenderError`；
  - `app/services/renderer/image_renderer.py`：checksum 不一致改为 `DocumentIntegrityError`，无法放入有效区域改为 `ImageRenderError("image_render_unfit")`；
  - `app/services/renderer/native_table_renderer.py`：收紧 `_append_native_rows` 的 `ValueError` 转换范围，避免掩盖 `DocumentIntegrityError`；
  - `app/domains/document_jobs/_failure_policy.py`：`SAFE_MESSAGE_ERRORS` 纳入 `RecoverableRenderError`。
- [x] **B3**：`app/domains/document_jobs/render_execution.py` 双降级入口切换为严格白名单
  - `_degrade_render_failure_object` 仅放行 `RECOVERABLE_OBJECT_RENDER_ERRORS`；
  - `_degrade_render_failure_page` 仅放行 `RECOVERABLE_PAGE_RENDER_ERRORS`。
- [x] **B4**：更新历史宽泛异常模拟测试并补齐负例（见第 3 节）。

### Phase C：两阶段对象预检批量收敛与写期动态有界兜底（P1-02）

- [x] **C1**：`app/core/config.py` 新增配置
  - `render_object_degradation_max_rounds: int = Field(default=32, ge=1, le=32)`；
  - `render_degradation_time_budget_seconds: float = Field(default=120.0, ge=1.0, le=600.0)`。
- [x] **C2**：`app/services/renderer/render_preparation.py` 新增只读预检
  - 实现 `RenderObjectPreflightResult` 与 `preflight_single_column_render_objects(...)`（含 XML 1.0 合法字符检查、逐表/逐组可恢复异常采集、带字节图片 checksum 强校验与解码校验、V7 缺失字节不降级保护、总耗时预算守卫）。
- [x] **C3**：`app/domains/document_jobs/render_execution.py` 接入两阶段预检与动态写期上限
  - 抽取 `_degrade_image_blocks_to_missing_notice` 与 `_apply_object_degradation_batch` 供预检与写期共用；
  - 渲染前执行预检批量单跳降级；写期循环区分 `object_degradation_rounds`（动态上限，封顶 `render_object_degradation_max_rounds`）与 `page_degradation_rounds`（上限 `render_degradation_max_attempts`），并检查 `render_degradation_time_budget_seconds`。
- [x] **C4**：新增 6 / 10 / 20 个独立坏表（含直转与翻译模式 + `/review/blocks` 验真）、混合坏图、写期多对象注入、超时预算及 V7 负例测试。

### Phase D：失败重试与人工新代配额拆分（P1-04）

- [x] **D1**：`app/core/config.py` 新增配置
  - `document_job_max_manual_generations: int = Field(default=5, ge=0, le=20)`；
  - `document_job_max_total_generations: int = Field(default=20, ge=1, le=50)`。
- [x] **D2**：领域模型与纯推导函数
  - `app/domains/document_jobs/models.py`：`DocumentJobRecord` 新增 `failure_retry_count`、`current_generation_retry_count`、`manual_generation_count`（`StrictInt | None = Field(default=None, ge=0)`）；
  - `app/domains/document_jobs/new_generation.py`：实现 `GenerationCounters`、`derive_generation_counters`、`hydrate_job_generation_counters`；更新 `new_generation_eligibility_reason` 与 `accept_new_generation` 校验独立人工新代配额与总代次上限并在接纳时归零 `current_generation_retry_count`；
  - `app/domains/document_jobs/result_state.py`：更新 `retry_job` 校验 `current_generation_retry_count < max_retries` 与总代次上限并原子递增三项计数。
- [x] **D3**：三套仓储与用例接线
  - `app/domains/document_jobs/repository.py` 及 `app/infrastructure/persistence/{file,sqlite,mysql}/document_jobs.py`：读/锁路径水化历史计数器，更新 `retry_document_job` 与 `accept_document_job_new_generation` 签名与透传；
  - `app/domains/document_jobs/use_cases/{submission,publication,read_model}.py`：新任务初始化计数为 0，读取与执行使用分离配额并完善事件/审计字段与禁用提示；
  - `app/domains/document_jobs/views/jobs.py` 与 `app/domains/document_jobs/http_responses.py`：暴露只读计数字段。
- [x] **D4**：新增与更新代次配额测试（覆盖“2 次失败重试后再人工新代”、“人工新代失败后再重试”、“人工新代超额拒收”、“总代次上限拒收”、“历史无新字段 JSON 账本还原”与 `file`/`sqlite` 仓储一致性）。

### Phase E：契约、文档与 Spec 同步

- [x] **E1**：刷新 OpenAPI 快照并更新前端类型
  - 运行 `.venv/bin/python scripts/ops/export_openapi.py` 刷新 `docs/api/openapi.json`；
  - 同步 `frontend/src/api/types.ts` 中 `DocumentJobResponse` 新增只读计数字段。
- [x] **E2**：更新文档与 Trellis Spec
  - `docs/api/document-jobs.md`
  - `.trellis/spec/backend/word-generation-rules.md`
  - `.trellis/spec/backend/error-handling.md`
  - `.trellis/spec/backend/runtime-configuration.md`
- [x] **E3**：触碰范围中文注释/日志/异常文案复核与 `git diff` 审计。

---

## 3. 既有测试合同调整说明（区分行为收紧适配与回归保护）

按 `AGENTS.md` Validation 规则，明确区分以下两类测试改动：

1. **因本次产品契约明确收紧而需同步适配的既有测试（与本批改动直接相关）**：
   - `tests/test_single_column_flow_layout.py`：`test_v9_feature_list_preserves_two_col...` 若未显式传入 `SINGLE_COLUMN_LAYOUT_STRATEGY` 则固定传 `single_column_flow/v1`（保留旧策略回归），同时新增 `strict_single_column/v1` 的严格单栏断言用例；
   - `tests/test_multifragment_table_local_fallback.py`：现有用裸 `RuntimeError` 模拟表格写期错误的用例改为注入受控 `TableRenderError`，同时新增裸 `RuntimeError`/`AttributeError` 必须失败关闭的负例；
   - `tests/test_render_page_degradation.py`：现有用裸 `ValueError` 模拟页级渲染错误的用例改为注入受控 `RecoverableRenderError`，同时新增 `AttributeError`/`TypeError`/`IndexError`/裸 `ValueError` 必须失败关闭的负例；
   - `tests/test_online_table_value_generation_store.py`、`tests/test_document_job_list_query_v2_writers.py`、`tests/test_table_value_rollout_mysql.py`：适配 `accept_document_job_new_generation` 明确化后的 `max_manual_generations` 参数。
2. **新增核心回归测试**：
   - P1-01：严格单栏面对双栏模板 + `Features`/`Applications`/特性/应用 列表的 OOXML 零 `w:cols w:num="2"` / 零 `column_break` 校验与篡改失败关闭；
   - P1-02：6、10、20 个独立坏表（直转 + 翻译 + `/review/blocks`）预检单跳收敛、写期多坏表动态兜底、总耗时预算触发、V7 缺失字节拒降级；
   - P1-03：`AttributeError`/`TypeError`/`IndexError`/`KeyError`/`AssertionError`/裸 `RuntimeError`/图片 checksum 篡改失败关闭；
   - P1-04：两次失败重试后人工新代成功、人工新代失败后再重试、人工新代上限拒收、总代次上限拒收、历史 payload 账本还原与三后端一致性。

---

## 4. 定向最小验证命令清单

> 遵守 `AGENTS.md` Validation 边界：仅运行覆盖本批改动与直接受影响合同的最小有效命令，不配置 GitHub Actions，不自动扩大为全仓或线上验收。

```bash
# 1. Python 语法与导入冒烟
.venv/bin/python -m compileall -q app scripts/dev

# 2. P1-01 严格单栏与巡检策略定向测试
.venv/bin/python -m unittest \
  tests.test_single_column_flow_layout \
  tests.test_document_ir_word_renderer_layout \
  tests.test_datasheet_semantics_and_corpus_audit

# 3. P1-02 / P1-03 异常白名单、对象预检与降级定向测试
.venv/bin/python -m unittest \
  tests.test_object_level_local_fallback \
  tests.test_multifragment_table_local_fallback \
  tests.test_render_page_degradation \
  tests.test_render_failure_context \
  tests.test_worker_failure_message \
  tests.test_worker_failure_policy

# 4. P1-04 配额拆分、三后端仓储与 API 定向测试
.venv/bin/python -m unittest \
  tests.test_online_table_value_generation_store \
  tests.test_document_job_list_query_v2_writers \
  tests.test_fastapi_jobs_backend.FastAPIJobsBackendTests.test_document_job_retry_rejects_retry_count_limit \
  tests.test_generation_budget_split

# 5. OpenAPI 契约核对
.venv/bin/python scripts/ops/export_openapi.py --check
.venv/bin/python -m unittest tests.test_openapi_export

# 6. 前端类型、定向单测与构建
npm --prefix frontend run test:unit -- src/utils/format.test.ts
npm --prefix frontend run build
```

---

## 5. 高风险文件、质量门禁与回滚点

- **高风险文件**：
  - `app/services/renderer/layout_plan.py` & `render_evidence.py`（影响历史件持久化指纹，必须保证 `legacy_source_layout/v1` 与 `single_column_flow/v1` 既有证据哈希零变化）；
  - `app/domains/document_jobs/render_execution.py`（同时掌管预检、写期对象降级、页级降级与 CAS 指针切换）；
  - `app/infrastructure/persistence/{file,sqlite,mysql}/document_jobs.py`（三套仓储必须完全同构，避免 `file`/`sqlite` 与 `mysql` 行为漂移）。
- **回滚点**：
  - Phase A / B / C / D 各自边界独立，可按阶段审查与回滚；运行时均保留环境变量开关（`DEFAULT_RENDER_LAYOUT_STRATEGY`、`RENDER_DEGRADATION_MAX_ATTEMPTS`、`DOCUMENT_JOB_MAX_MANUAL_GENERATIONS`）。
- **进入 Phase 2（`task.py start`）前的确认门禁**：
  - [x] 用户审阅并明确批准本任务 `prd.md`、`design.md`、`implement.md` 最终规划摘要；
  - [x] `python3 ./.trellis/scripts/task.py validate 12-01-batch1-product-contract-and-failure-boundary` 通过。
