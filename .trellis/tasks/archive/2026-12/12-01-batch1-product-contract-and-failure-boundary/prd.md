# 第一批稳定化：产品契约与失败边界（P1-01 ~ P1-04）

## 目标与用户价值

在 `main`（`402c5ada`）已完成的 PR #93 局部修复之上，一次性钉死“允许降级产出草稿”与“必须失败关闭”的系统级产品边界，消除当前版本最容易导致版式偏离、整份任务失败、隐藏程序回归和人工修复受阻的四类 P1 风险：

1. **严格单栏输出契约（P1-01）**：新任务默认生成严格无双栏、无连续双栏分节、无断栏的单栏 Word 文档，不再因启发式识别 `Features`/`Applications` 列表而隐式插入双栏节；同时保留旧策略兼容历史归档与显式选择。
2. **明确可恢复渲染异常白名单（P1-03）**：只对受控的内容/排版可恢复异常触发对象级或页级降级，`AttributeError`/`TypeError`/`IndexError`/`KeyError`/`AssertionError` 与未分类运行时错误一律失败关闭，杜绝把代码回归掩盖成可下载草稿。
3. **突破固定 5 轮渲染降级上限（P1-02）**：通过渲染前单遍对象预检一次性收敛多处独立坏表/坏图，并配合动态有界写期兜底与耗时预算，确保含 6、10、20 个独立可恢复坏对象的文档仍能稳定产出可编辑内部草稿，同时大幅减少中间 IR 冗余产物。
4. **拆分失败重试与人工新代配额（P1-04）**：将失败技术重试额度与人工复核新代额度解耦，同时零破坏保留 `retry_count` 作为全仓单调存储代次键；网络或模型失败不再耗尽用户后续提交人工表列核定或发起新代的机会。

---

## 已确认事实与源码实证

以下事实均基于 `402c5ada` 源码核验，并结合用户确认的策略结论固化为本批基线：

1. **P1-01（布局策略现状）**：
   - `app/core/config.py:76` 将 `default_render_layout_strategy` 设为 `"single_column_flow/v1"`。
   - `app/services/renderer/layout_plan.py:21-24,399-499` 中 `_build_single_column_regions` 调用 `_is_feature_list_two_col_region`，对命中 `Features`/`Applications`/特性/应用 标题的短列表区保留 `LayoutRegion(kind="two_col")`，从而在 `render_plan.py` 与 `word_renderer.py` 中写入连续双栏节与 `w:br w:type="column"`。
   - 全仓共有 14 个后端模块及 `scripts/dev/formal_mineru_conversion.py`、`scripts/dev/run_corpus_audit.py`、`frontend/src/utils/format.ts` 直接比对 `== SINGLE_COLUMN_LAYOUT_STRATEGY`（覆盖图片缩放、表格列宽、逐行 `cantSplit`、对象级降级、基础质量对账与大纲标题排除）。
   - **已确认策略**：新增 `strict_single_column/v1` 作为新任务默认策略；保留 `single_column_flow/v1` 与 `legacy_source_layout/v1` 兼容历史任务重验与显式指定。
2. **P1-03（渲染降级异常分类现状）**：
   - `app/services/renderer/native_table_renderer.py:242-253` 与 `app/services/renderer/word_renderer.py:244-271` 捕获通用 `Exception` 并附加定位上下文后重抛。
   - `app/domains/document_jobs/render_execution.py:546-550`（对象级）与 `667-673`（页级）采用黑名单排除（仅排除 `ApplicationError`、`OSError`、`MinerUError`、`TablePlaceholderError`、`DocumentIntegrityError`、`SoftTimeLimitExceeded`），导致 `AttributeError`/`TypeError`/`IndexError`/`AssertionError`/裸 `RuntimeError` 等内部程序错误被当作源内容坏对象降级并使任务 `succeeded`。
   - `app/services/renderer/image_renderer.py:53-54` 图片字节与源资产 checksum 不一致目前抛出普通 `ValueError`，可能被误归为普通渲染错误而非完整性篡改失败。
3. **P1-02（固定 5 轮降级循环现状）**：
   - `app/core/config.py:74` 将 `render_degradation_max_attempts` 默认为 `5`（范围 `0..20`）；`app/domains/document_jobs/render_execution.py:379-401` 采用“每次全量渲染遇第 1 个坏对象即落盘新 IR、CAS 切换指针并从头重渲染”的循环。
   - 当文档存在 6 个及以上独立坏对象时，前 5 轮消耗完额度，第 6 个坏对象触发整份任务失败。
   - `app/domains/document_jobs/review_content.py:350-516` 的降级链白名单差异核验已支持单跳包含多个降级块（跳数上限 `MAX_DEGRADATION_CHAIN_HOPS = 32`），且 `tests/test_object_level_local_fallback.py:479-535` 确立了 V7 红线：未登记的缺失图片字节（`image_loader` 返回 `None`）必须按 `DocumentIntegrityError` 失败关闭。
4. **P1-04（共享重试预算现状）**：
   - `app/core/config.py:70` 定义 `p0_document_job_max_retries = 2`；失败重试（`app/domains/document_jobs/result_state.py:168-183`、`use_cases/read_model.py:354-365`、`use_cases/submission.py:181-231`）与人工新代（`app/domains/document_jobs/new_generation.py:274-281,336-345`、`use_cases/read_model.py:190-220`、`use_cases/publication.py:178-200`）均检查 `job.retry_count >= p0_document_job_max_retries`。
   - `job.retry_count` 已被 `file`/`sqlite`/`mysql` 三套仓储、CAS 并发更新、文件元数据归属、翻译批次 `generation`、复核 `expected_source.generation`、事件与 `list_query_v2` 深度用作单调递增代次号；三套仓储的 `document_jobs` 表均把完整 `DocumentJobRecord` 与私有 `_generation_requests_v1` 账本存在 JSON `payload` 中，可在零 SQL DDL 迁移下扩展字段。
5. **跨批已确认治理约束**：
   - 严格遵守 `AGENTS.md`：不新增 `.github/workflows`，不配置 GitHub Actions、自动 CI、分支保护或必需状态检查（排除原审查报告 P1-10 的 GitHub CI 方案，组合回归留待本地矩阵建设）。

---

## 需求

### R1：严格单栏输出策略（P1-01）

1. 在 `app/services/renderer/layout_plan.py` 新增版本化布局策略 `strict_single_column/v1`，与既有 `single_column_flow/v1`、`legacy_source_layout/v1` 并列受控。
2. 抽象单栏策略族判定（`is_single_column_strategy`）与局部双栏特例判定（`allows_compact_feature_two_col`）：
   - `strict_single_column/v1` 继承单栏策略族全部正向排版与容错能力（纵向正文流、按 `block.order` 顺序输出、内容驱动表宽与逐行 `cantSplit`、单栏图片受控缩放与 2×N 曲线配对、对象级局部兜底、基础质量双栏候选对账），但**绝不**生成 `two_col` 区域、连续双栏分节或 `column_break`，`Features`/`Applications`/特性/应用 均作为普通单栏标题与列表顺序输出。
   - `single_column_flow/v1` 保持既有局部双栏列表与历史验真行为不变；无 `layout_strategy` 的旧任务继续归一为 `legacy_source_layout/v1`。
3. 将 `Settings.default_render_layout_strategy` 默认值切换为 `"strict_single_column/v1"`，新创建任务与默认语料巡检均采用严格单栏；`keep_source_snapshot` 克隆任务继续保留源任务的冻结策略。
4. 在 `strict_single_column/v1` 渲染完成与持久化验真边界增加硬性 OOXML 不变量校验：生成的 `word/document.xml` 中所有 `w:sectPr` 不得出现 `w:cols w:num > 1`（含 `w:num="2"`），全文不得出现 `w:br w:type="column"`；违规必须失败关闭。
5. 同步更新渲染事件摘要白名单、`scripts/dev/formal_mineru_conversion.py`、`scripts/dev/run_corpus_audit.py` 及前端 `frontend/src/utils/format.ts` 的策略展示文案。

### R2：渲染降级显式异常白名单与内部缺陷失败关闭（P1-03）

1. 在渲染层建立唯一受控的可恢复异常集合：
   - 仅 `TableRenderError`、`TableBuildError`、新增的受控 `ImageRenderError`、`docx.image.exceptions` 解码异常（`InvalidImageStreamError`、`UnexpectedEndOfFileError`、`UnrecognizedImageError`）与预留的 `RecoverableFormulaError` 属于对象级可恢复渲染异常；页级降级仅允许显式可恢复渲染异常（继承自 `RecoverableRenderError` 或上述白名单）。
2. `WordRenderExecution._degrade_render_failure_object` 与 `_degrade_render_failure_page` 均从异常黑名单改为严格白名单：
   - 任何 `AttributeError`、`TypeError`、`IndexError`、`KeyError`、`AssertionError`、`ZeroDivisionError`、未分类 `RuntimeError`、未分类 `ValueError`，以及既有不可降级异常（`DocumentIntegrityError`、`TablePlaceholderError`、`ApplicationError`、`OSError`、`MinerUError`、`SoftTimeLimitExceeded`）必须立即失败关闭，绝不降级成 `missing_notice` 或整页图像。
   - 未预期程序错误继续保留脱敏 `failure_context` 以便排障，并按现有 `_failure_policy.render_failure` 落为 `status="failed"`、`error_code="document_job_unexpected_error"`。
3. 固化图片完整性边界：`image_renderer.py` 检测到图片字节与源资产 `checksum_sha256` 不一致时，抛出 `DocumentIntegrityError` 而非普通 `ValueError`；图片尺寸无法放入有效区域时抛出受控 `ImageRenderError`（安全消息，不泄露原始数据）。

### R3：多对象渲染预检批量收敛与动态有界兜底（P1-02）

1. 在单栏策略族且非 `legacy_value_column_replay` 渲染路径（且 `render_degradation_max_attempts > 0`）中，于正式写入 DOCX 前执行一次只读**对象预检**：
   - 逐个检查所有待原生渲染的表格片段/逻辑表组（HTML 编码、预算上限、Grid 构建、合并修复、行遍历、上游覆盖几何一致与单元格 OOXML XML 字符合法性）与带有效字节的图片（先验 checksum 完整性，再验解码与尺寸有效性）。
   - **严守 V7 底线**：仅收集白名单内的可恢复坏对象；未登记的缺失资产字节（`image_loader` 返回 `None`）、checksum 篡改和任何内部程序异常绝不吸收，继续失败关闭。
   - 若预检发现 1 个或多个独立可恢复坏对象（含 6、10、20 个），一次性在单份新 IR 上批量完成 `missing_notice` 登记、表组依赖清理与占位/资产清理，仅执行 1 次新 IR 登记与 CAS 指针切换（形成单跳 `degraded_from_document_ir_file_id` 链，完全兼容译后复核追溯），随后单次正式渲染 DOCX。
2. 对逃逸预检、在正式写入期才暴露的独立可恢复坏对象：
   - 对象级降级不再受固定 `render_degradation_max_attempts = 5` 截断，改为按待渲染可恢复对象数动态计算上限，并受受控硬上限（`render_object_degradation_max_rounds`，默认 `32`，与复核降级链上限 `MAX_DEGRADATION_CHAIN_HOPS = 32` 对齐）与渲染降级总耗时预算（`render_degradation_time_budget_seconds`，默认 `120.0` 秒）约束。
   - 保留 `render_degradation_max_attempts == 0` 作为关闭全部渲染阶段降级的总开关；页级降级（`_degrade_render_failure_page`）继续遵守 `render_degradation_max_attempts`（默认 `5`）上限。
   - 若超过写期轮数上限或总耗时预算仍无法完成有效 DOCX 渲染，必须失败关闭并记录明确失败上下文，绝不输出未经完整性验真的残缺 DOCX。

### R4：拆分失败重试与人工新代配额，保留 `retry_count` 单调代次（P1-04）

1. **三类概念清晰分层**：
   - `retry_count`：保持现有全仓单调递增总代次号语义不变（所有 CAS、文件元数据、翻译批次、复核快照、事件与列表查询零破坏兼容）。
   - `failure_retry_count`（累计失败重试次数）与 `current_generation_retry_count`（当前人工代次内的技术失败重试次数）：失败任务 `POST /retry` 时二者与 `retry_count` 各 `+1`；仅校验 `current_generation_retry_count < p0_document_job_max_retries`（默认 `2`）及总代次安全上限。
   - `manual_generation_count`（人工新代次数）：成功任务 `POST /new-generations`（含普通新代与表格值列核定同包重放）接纳时，`manual_generation_count` 与 `retry_count` 各 `+1`，并将 `current_generation_retry_count` 归零（使新的人工代次拥有独立的失败重试额度）；仅校验 `manual_generation_count < document_job_max_manual_generations`（默认 `5`）及总代次安全上限 `document_job_max_total_generations`（默认 `20`）。
2. **零 DDL 迁移与历史兼容**：
   - 新字段持久化在现有 `DocumentJobRecord` JSON `payload` 内，不改动 SQLite/MySQL 表结构。
   - `file`、`sqlite`、`mysql` 三套仓储共享唯一的纯计数推导函数：读取或锁定未写入新字段的历史记录时，直接结合 `_generation_requests_v1` 账本准确还原 `manual_generation_count`、`failure_retry_count` 与 `current_generation_retry_count`；对直接修改 `retry_count` 的既有测试夹具自动归入未归因重试，保持向后兼容。
3. **API 与可观测性**：
   - `DocumentJobResponse` 新增只读字段 `failure_retry_count`、`current_generation_retry_count`、`manual_generation_count`；`available_actions.new_generation` 耗尽提示更新为明确的人工新代配额提示（保持错误码 `new_generation_budget_exhausted` 不变）；同步刷新 `docs/api/openapi.json`、`frontend/src/api/types.ts` 与运维配置说明。

### R5：文档、规范与项目约束

1. 同步更新 `docs/api/openapi.json`、`frontend/src/api/types.ts`、`docs/api/document-jobs.md` 及 `.trellis/spec/backend/{word-generation-rules,error-handling,runtime-configuration}.md`。
2. 保持所有新增/触碰代码的注释、日志、异常文案为中文；按 `AGENTS.md` Validation 规则执行最小有效定向检查，不新增 GitHub Actions 或强制 CI 门禁。

---

## 验收标准

- [x] **AC1 → R1（严格单栏策略与 OOXML 硬不变量）**：
  - 使用 `strict_single_column/v1`（及新任务默认配置）渲染包含 `Features`/`Applications`/特性/应用 标题与双栏短列表、且输入模板显式含 `w:cols w:num="2"` 的文档：
    - 生成的 `word/document.xml` 及全部 `w:sectPr` 中不存在 `w:cols w:num="2"`（或任何 `w:num > 1`），不存在 `w:br w:type="column"`；
    - 所有正文块与列表项按 `block.order` 顺序输出，持久化重读验真通过；
    - 篡改严格单栏 DOCX 注入双栏或断栏时，完整性验真以受控阻断码失败关闭。
  - 显式指定 `single_column_flow/v1` 与 `legacy_source_layout/v1` 的既有单测与历史持久化验真全部保持通过。
- [x] **AC2 → R2（内部程序缺陷失败关闭）**：
  - 分别在表格计划、表格原生写入、图片写入、普通正文渲染中注入 `AttributeError`、`TypeError`、`IndexError`、`KeyError`、`AssertionError`、未分类 `RuntimeError`、以及图片 checksum 篡改：
    - 任务均以 `status="failed"` 结束，不产生 `missing_notice` 降级草稿或整页栅格降级，不返回 `succeeded`；
    - 内部程序缺陷落为 `error_code="document_job_unexpected_error"` 且仍保留脱敏 `failure_context`。
  - 注入白名单内可恢复异常（`TableRenderError`、`TableBuildError`、`ImageRenderError`）仍按预期触发局部对象级降级并产出 `blocked / internal_draft`。
- [x] **AC3 → R3（多坏对象预检批量收敛与写期动态上限）**：
  - 构造包含 **6 个、10 个、20 个**独立可恢复坏表格（及混合可恢复坏图）的文档，在默认配置（`render_degradation_max_attempts=5`）下执行直转与翻译模式端到端任务：
    - 预检阶段在单跳内批量收敛全部可恢复坏对象，仅登记 1 份降级 IR、仅执行 1 次正式 DOCX 写入；
    - 写期故障注入 6～10 个独立 `TableRenderError`（模拟逃逸预检的写期错误）亦能成功收敛为 `succeeded` + `blocked / internal_draft`，同页正常正文全部可编辑；
    - 翻译模式下 `/review/blocks` 与 `/review/blocks/{id}` 正常返回 `200` 并可读降级前译文；
    - 未登记的缺失图片字节（V7）仍严格失败关闭；`render_degradation_max_attempts=0` 仍完全禁用渲染阶段降级；超过耗时预算或写期轮数硬上限时失败关闭。
- [x] **AC4 → R4（失败重试与人工新代配额解耦与三后端一致）**：
  - 在 `file`、`sqlite`（及 `mysql` SQL/仓储单测逻辑）验证：
    - 任务连续失败并成功重试 2 次（达到 `p0_document_job_max_retries=2`，`retry_count=2, failure_retry_count=2, current_generation_retry_count=2, manual_generation_count=0`）：第 3 次失败重试被拒，但任务随后成功后发起人工新代（含 `replay_table_value_columns`）必须被接受（`retry_count=3, manual_generation_count=1, current_generation_retry_count=0`）；
    - 该人工新代若遇短暂失败，仍允许按 `p0_document_job_max_retries` 重试，且沿用冻结的同包核定意图；
    - 达到 `document_job_max_manual_generations` 或 `document_job_max_total_generations` 后，新的 `POST /new-generations` 被拒并返回 `409 / new_generation_budget_exhausted`；
    - 历史未落新字段的旧任务 JSON 结合 `_generation_requests_v1` 账本能正确推导三项计数，不破坏既有重试上限测试。
- [x] **AC5 → R1/R4/R5（契约与定向回归验证）**：
  - `export_openapi.py --check`、后端定向 `unittest` 套件、前端类型检查/定向单测与 `npm --prefix frontend run build` 通过；相关文档与 `.trellis/spec/` 同步到位。

---

## 不在本任务范围内

- **第二批（Word 原生排版增强）**：P2-01 超宽表横向节（当前仍按既定策略保持纵向）、P2-02 RenderPlan 表格策略冻结、P2-03 基于列宽的表格行分页估算、P2-04 组图与长图注分页解耦、P2-05 图片像素/解码内存预算、失败表可编辑逐格转录回退。
- **第三批（翻译与人工复核）**：P1-05 超长翻译单元内拆分、P2-06 表格上下文 `best_effort`、P1-06 复核定位/Manifest/大表证据分片、P2-07/P2-08 核定抽屉服务端过滤与只读文案区分。
- **第四批（生命周期与存储治理）**：P1-07 删除状态机、P1-08 全 job 历史产物删除清单、P1-09 S3 物理删除、P2-10 孤儿产物对账、P2-11 外部取消对账、P2-12 启动恢复就绪态。
- **第五批及规则排除项**：P2-09 语料巡检与本地组合回归矩阵扩建；**不实施 P1-10 的 `.github/workflows`、GitHub Actions、分支保护与必需状态检查**；不实施“超过渲染预算时跳过完整性校验强行输出残缺草稿”。
