# 第五批稳定化 PRD：语料巡检扩建与固定离线组合回归矩阵（P2-09）

## 1. 背景与目标

前四批稳定化已依次完成产品契约与失败边界（第一批）、Word 原生排版与资源预算（第二批）、超长翻译拆分与大文档复核可用性（第三批）、任务生命周期与 S3/存储治理及启动就绪态（第四批）。

在多轮审查中反复出现的一类根因并非单一模块失效，而是**跨模块组合链路缺乏固定回归矩阵**：例如容错表 + 翻译、多片段表局部降级 + 译文复核追溯、宽表自动横向节 + 严格单栏 + 持久化验真、大文档超百表/超限表证据 + 游标与直达定位、删除中途失败重试 + S3/本地存储对账等。同时，当前 `scripts/dev/run_corpus_audit.py` 存在明显盲区（对应审查项 **P2-09**）：

1. 仅递归发现 `*content_list_v2*.json`，跳过正式 `mineru_package.find_content_list` 已支持的历史 `content_list.json` / `*_content_list.json`，且未区分 `v2`、`legacy` 与 `v2_premerged`（带 `layout.json` 上游预合并续表）；
2. 仅执行直转（`direct`）路径，未覆盖四种翻译方向（`en2zh`、`ru2zh`、`zh2en`、`zh2ru`）与表格上下文策略（`off`、`best_effort`、`strict`）；
3. DOCX XML 巡检未覆盖第一至四批新增的关键实物红线：严格单栏下的 `w:br w:type="column"` 断栏检查、书签唯一性与配对检查、图片关系与 `word/media/*` 存在性检查、表格网格 `w:tblGrid` 一致性检查、超宽表横向节后的纵向恢复检查，以及 `editable_transcript` 可编辑转录表和图片超预算缩放计数；
4. 缺少按审计第 8 节整理的固定离线组合回归与故障注入矩阵，以及按需一键运行并绑定当前提交 SHA 的本地回归矩阵入口。

**本批目标**：在不违反项目 `AGENTS.md` 边界的前提下，完成 **P2-09 语料巡检扩建** 并落地 **固定离线组合回归与故障注入矩阵**，提供可重复、脱敏、零外部依赖的本地验证工具与清晰的人工/在线未覆盖边界声明。

---

## 2. 范围边界与显式排除项（Non-Goals）

1. **显式排除原审查项 P1-10（GitHub Actions / 自动 CI / 分支保护 / 自动合并门禁）**
   - 严格遵守仓库根目录 `AGENTS.md` 的硬约束：“本项目仅使用 GitHub 管理代码。不新增 `.github/workflows`，不配置 GitHub Actions、自动 CI、分支保护、必需状态检查或自动合并门禁。”
   - 本批**不创建**任何 `.github/workflows` 文件，**不配置**自动 CI 或提交/合并门禁。
   - 原 P1-10 中“固定同一套检查项、记录对应 Git SHA、避免口头宣称已测”的工程治理诉求，由**本地按需执行的 `scripts/dev/run_regression_matrix.py`** 承接。
2. **不包含真实在线基础设施与人工客户端验收**
   - 真实 MySQL / S3 / Celery 集群、真实 MinerU 远端解析、真实 LLM Provider 翻译质量评测、Playwright 真实浏览器压测，以及 Microsoft Word / WPS 逐页视觉签收，均不在本次离线确定性矩阵的自动覆盖范围内。
   - 巡检与回归报告必须显式列出上述“未覆盖外部/人工验收项”，禁止将本地离线矩阵通过表述为在线或视觉签收通过。
3. **不主动重构生产运行时路径与无关历史测试**
   - 本批以 `scripts/dev/` 离线巡检/回归工具、`tests/` 自动化矩阵与文档规范为主；除非组合回归暴露出真实产品缺陷，否则不改动 `app/` 运行时核心代码，也不修改生产 `docx-quality/v2` 与 `OpenAPI` 契约。
   - 遵循 `AGENTS.md` 验证规则，不顺带修改与第五批无关的历史陈旧单测夹具。
4. **严守样本隐私与仓库卫生**
   - 禁止向仓库提交任何真实客户 PDF 或 MinerU 原始结果包；新增自动化矩阵全部采用纯合成脱敏夹具。
   - 语料巡检与回归矩阵输出的 `summary.json` / `report.md` 严禁包含文档正文文本、凭证或用户本机绝对路径（如 `${HOME}/...`）。

---

## 3. 功能需求（R1–R5）

### R1：多格式 MinerU 离线语料发现与来源分类

- 扩展 `scripts/dev/run_corpus_audit.py` 的目录与 `.zip` 样本发现逻辑，对齐 `app/services/document_ir/mineru_package.py::find_content_list` 的唯一命名规则：
  - 同时支持 `content_list_v2.json` / `*_content_list_v2.json`（优先）与 `content_list.json` / `*_content_list.json`（legacy）；
  - 同一样本目录或 `.zip` 同时含 `v2` 与 `legacy` 时仍遵循正式加载器“v2 优先、仅算 1 个样本”规则，不重复发现。
- 逐样本记录 `mineru_input_format`（`v2`、`legacy`、`v2_premerged`）及 `has_layout_json`（布尔值），汇总统计各格式样本数分布。

### R2：9 项 DOCX 实物 XML 自动校验与第 1–4 批指标齐平

- 抽取独立只读校验模块 `scripts/dev/docx_physical_audit.py`，供 `run_corpus_audit.py` 与组合回归矩阵单测共同复用（唯一所有权），对生成的 DOCX 字节执行以下 9 项自动实物校验：
  1. **ZIP 与库可打开**：`zipfile.ZipFile` 校验无损坏成员（`testzip() is None`）且 `python-docx` `Document(...)` 可正常打开；
  2. **核心 Word XML 可解析**：`word/document.xml`、`word/styles.xml`、`[Content_Types].xml`、`word/_rels/document.xml.rels` 及所有 `word/header*.xml` / `word/footer*.xml` 均为良构 XML；
  3. **书签唯一与配对完整**：`w:bookmarkStart` 的 `w:id` 全局唯一且与 `w:bookmarkEnd` 一一配对，非空 `w:name` 无非法重复；
  4. **图片关系完整**：`word/document.xml`（及页眉页脚）中所有 `a:blip/@r:embed` 均能在对应 `.rels` 中找到目标，且目标指向的 `word/media/*` 真实存在于 ZIP 中且非空；
  5. **表格网格一致**：每个 `w:tbl` 均含非空 `w:tblGrid/w:gridCol`，且每个 `w:tr` 的单元格 `w:gridSpan` 展开列数之和与 `gridCol` 数一致；
  6. **无未登记丢块与重复块**：结合 `renderer_metadata` 校验 `layout_missing_block_ids == []`、`layout_duplicate_block_ids == []` 且 `validate_persisted_renderer_content` 通过；
  7. **严格单栏无双栏与断栏**：当 `layout_strategy == "strict_single_column/v1"` 时，`two_col_sections == 0`（无 `w:cols w:num>=2`）且 `column_breaks == 0`（无 `w:br w:type="column"`）；
  8. **超宽表横向节后恢复纵向**：区分 `wide_table_landscape_sections` 与总体 `landscape_sections`；当存在宽表横向节且横向表之后仍有非横向正文块时，必须存在后续纵向恢复节（`portrait`），且文档末尾不异常悬停在宽表横向节；
  9. **缺失提示与降级/缩放记录一致**：核对 `missing_notice_tables`、`editable_transcript_tables`、`missing_notice_images` 与 `image_downscaled_count` 与 `DocumentIR` / `renderer_metadata` / `table_evidence` 一致。
- 在 `run_corpus_audit.py` 的严格门禁（`--strict` / `--fail-on-regression`）中纳入 `physical_ok`（任何物理校验失败均触发阻断门禁 `physical_audit_failed`），并在 `compute_baseline_diff` 中对 `physical_ok`、`column_breaks`、严格单栏下的 `two_col_sections` 与 `editable_transcript_tables` 增量纳入回归对比，同时向后兼容不含新字段的历史 `corpus-audit/v1` 基线。

### R3：离线多模式（直转 + 四种翻译方向 + 表格上下文）语料巡检

- 在 `scripts/dev/formal_mineru_conversion.py` 的 `FormalMinerUConversionRequest` 增补可选字段 `table_context_mode: str = "best_effort"` 与可注入的 `translation_provider: Any | None = None`，传入 `DocumentIRTranslationService`，保持既有所有调用方零破坏兼容。
- 提供确定性离线翻译替身（`DeterministicOfflineTranslationProvider`）：
  - 按 `en2zh`、`ru2zh`、`zh2en`、`zh2ru` 分别施加纯自然语言前缀/改写，严格保留全部 `{{MD2W_PT_v1_n_k}}` 技术占位符且不引入任何额外数字、单位、型号或公式，确保 100% 走通真实 `TranslationIntegrityValidator`、超长单元拆分、表格上下文构造与 `best_effort` 逐表回退、译文 Word 渲染及持久化验真。
- 扩展 `scripts/dev/run_corpus_audit.py` CLI：
  - 新增 `--mode`（可重复，支持 `direct`、`en2zh`、`ru2zh`、`zh2en`、`zh2ru`、`all`，**默认仍为 `direct`**）；
  - 新增 `--table-context-mode`（`off`、`best_effort`、`strict`，翻译模式下默认 `best_effort`）；
  - 单 `direct` 模式默认输出键与 `corpus-audit/v1` 完全兼容；多模式或非 `direct` 模式下每条样本记录明确携带 `mode`、`table_context_mode`、`translation_provider: "offline_deterministic"`，基线 Diff 按 `(sample_id, mode)` 精确匹配且在 `report.md` 中清晰区分离线确定性翻译与真实模型质量。

### R4：固定离线组合回归与故障注入测试矩阵

按审查第 8 节落地两套聚焦跨模块 A+B 组合的确定性自动化测试套件（全部纯合成夹具、零外网依赖、执行高效）：

1. **`tests/test_combination_regression_matrix.py`**（输入结构 × 布局 × 模式 × DOCX 实物矩阵）：
   - **MinerU 版本**：`legacy`（`content_list.json`）、`v2`（`content_list_v2.json`）、`v2_premerged`（`v2` + `layout.json` 跨页续表预合并）；
   - **页布局与策略**：单栏、双栏、跨栏图、跨栏表，对比验证 `strict_single_column/v1`（0 双栏节、0 断栏）与可选 `single_column_flow/v1`（特征/应用局部紧凑双栏）；
   - **表格与图片与公式**：合并单元格、非法跨度（容错恢复 / `editable_transcript` 降级）、长表分页、12 列超宽表横向节及纵向恢复、跨页续表、同页多表；小图、超高图、并排组图、缺图、长图注、超预算缩放；OMML、未知 TeX 命令、行内公式、表格内公式；
   - **文档长度档位**：1 页、20 页、100 页、200 页轻量合成文档，验证长文档渲染、>100 块/表游标分页与直达定位及 DOCX 实物一致性；
   - **五种模式 × 表格上下文**：`direct`、`en2zh`、`ru2zh`、`zh2en`、`zh2ru` 与 `table_context_mode`（`off`/`best_effort`/`strict`），覆盖容错表 + 翻译 + 复核追溯、多片段降级表 + 翻译 + DOCX 实物检查。
2. **`tests/test_fault_injection_regression_matrix.py`**（故障注入 × 端到端生命周期与大文档复核矩阵）：
   - 单文档 10 个独立表格 writer 异常 + 10 个缺图 → 单轮预检局部降级生成可下载草稿，不受旧 5 轮上限阻断，DOCX 物理校验通过；
   - 表格/图片渲染阶段注入内部程序错误 `AttributeError` → 严格失败关闭（`failed`），绝不降级成可下载草稿；
   - 2 次自动重试耗尽后再触发人工 `new_generation` → 验证自动重试与人工修订预算隔离，人工新代可继续成功；
   - 单条超长翻译单元（> `max_chars`）内部安全拆分 + 翻译 Provider 超时 / 表格上下文异常在 `best_effort` 下逐表回退而在 `strict` 下失败关闭；
   - 第 101 张表出现问题 + 单张表证据 > 1 MiB 裁剪，通过 `review-manifest`、`blocks/locate` 与 `actionable_only` 完整定位并核定；
   - S3 删除中途失败进入 `delete_failed` 并通过原删除接口重试收敛至 `deleted`；CAS 切换失败与元数据写入失败产生非权威产物并由 `OrphanReconciliationService` 对账清理；取消中终态并发产生 `cancellation_settlement`；启动恢复状态机就绪态转换。

### R5：按需本地回归矩阵运行器与文档规范同步

- 新增 `scripts/dev/run_regression_matrix.py`（纯本地按需运行，**无 CI / 无自动门禁**）：
  - 支持 `--profile quick`（默认：Python `compileall` + OpenAPI `--check` + 第 1–5 批高风险与组合/故障回归单测 + 内置合成多格式/多模式严格语料巡检）与 `--profile full`（在 `quick` 基础上追加前端 `vue-tsc` / 核心 Vitest / `build` 及可选 `--corpus-dir` 仓外语料严格巡检，提供 `--skip-frontend` 开关）；
  - 在 `tests/tmp/regression_matrix/` 输出脱敏 `summary.json` 与 `report.md`，记录：当前 Git HEAD SHA、工作区是否脏、执行参数、分项状态与耗时、物理检查摘要，以及固定的“未覆盖外部/人工验收清单（MySQL/S3/Celery/真实 MinerU/真实模型/浏览器 Playwright/Microsoft Word 与 WPS 视觉核查项）”。
- 同步更新：
  - `docs/dev/multi-vendor-corpus-audit-and-semantics-workflow.md`（修正过时的 `single_column_flow/v1` 默认策略、`content_list_v2` 独占与 `landscape_sections == 0` 描述，补齐多格式/多模式巡检、9 项 DOCX 实物校验、本地回归矩阵运行说明与 Word/WPS 人工核查清单）；
  - `.trellis/spec/backend/quality-guidelines.md`（新增“离线语料巡检与固定组合回归矩阵”章节，明确与 `AGENTS.md` 零 CI 约束的边界）。

---

## 4. 验收标准（AC1–AC6）

- **AC1（多格式语料巡检）**：`run_corpus_audit.py` 能同时发现并转换 `legacy`（`content_list.json`）、`v2`（`content_list_v2.json`）与 `v2_premerged` 目录/`.zip` 样本，准确输出 `mineru_input_format`，既有 `tests/test_datasheet_semantics_and_corpus_audit.py` 全部回归继续通过。
- **AC2（9 项 DOCX 实物检查与严格门禁）**：`docx_physical_audit.py` 对 9 项实物规则均具备正向通过与定向破坏（含双栏断栏、重复书签、损坏图片关系、网格列数失配、横向未恢复纵向）负向拦截单测；`run_corpus_audit.py --strict` 在任一物理检查失败时返回退出码 `2` 且拒绝覆写既有基线。
- **AC3（离线五模式与表格上下文）**：`run_corpus_audit.py --mode all --table-context-mode best_effort --strict` 可在无外网与无 `OPENAI_API_KEY` 环境下对合成样本完成 `direct`/`en2zh`/`ru2zh`/`zh2en`/`zh2ru` 全部转换、完整性校验与 DOCX 实物检查，返回退出码 `0` 且不泄露正文与用户绝对路径。
- **AC4（审计第 8 节全矩阵自动化）**：`tests/test_combination_regression_matrix.py` 与 `tests/test_fault_injection_regression_matrix.py` 完整覆盖输入结构（含 1/20/100/200 页）、五种模式 × 三种表格上下文 × 两种单栏策略以及全部 11 类故障注入，离线可重复执行且全部通过。
- **AC5（本地按需矩阵入口与零 CI 红线）**：`scripts/dev/run_regression_matrix.py --profile quick` 可稳定运行并产出含 Git SHA 与未覆盖外部/人工项声明的脱敏报告；仓库内不存在任何 `.github/workflows` 或自动门禁配置。
- **AC6（文档与规范一致性）**：`docs/dev/multi-vendor-corpus-audit-and-semantics-workflow.md` 与 `.trellis/spec/backend/quality-guidelines.md` 与当前实现 100% 一致，无遗留的旧策略或矛盾描述。

---

## 5. 待用户确认策略点

1. **P1-10 处理方式**：严格按 `AGENTS.md` 排除 GitHub Actions / 分支保护 / 自动 CI，改以按需本地运行的 `scripts/dev/run_regression_matrix.py` 承接固定检查与 SHA 报告（**推荐默认**）。
2. **`run_corpus_audit.py` 默认运行行为与基线兼容**：
   - 默认仍保持 `--mode direct`、`--layout-strategy strict_single_column/v1`、`schema_version: "corpus-audit/v1"`（新增字段向后兼容旧基线，避免破坏现有仓外基线与调用习惯），多翻译方向与表格上下文通过 `--mode all` / `--mode en2zh` 与 `--table-context-mode` 显式开启（**推荐默认**）。
3. **与 `scripts/ops/check_release.py` 的关系**：
   - 保持 `scripts/ops/check_release.py` 现有发布聚合职责不变，新建独立的 `scripts/dev/run_regression_matrix.py` 负责离线多维组合回归与合成语料巡检，避免拉长既有发布脚本或在 `check_release.py` 中引入额外耦合（**推荐默认**）；若希望在 `check_release.py` 中增加可选 `--include-regression-matrix` 开关，也可按需加上。
4. **200 页长文档测试粒度**：
   - 使用纯合成轻量 MinerU/DocumentIR 夹具构造 1/20/100/200 页样本（覆盖真实分页、>100 块/表定位与 DOCX 实物检查，同时将单测总耗时控制在数十秒内，避免拖慢本地回归）（**推荐默认**）。
