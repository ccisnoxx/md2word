# 第五批稳定化实施计划：语料巡检扩建与固定离线组合回归矩阵（P2-09）

> 前置门禁：须在用户确认 `prd.md`、`design.md`、本实施计划及 4 项策略点，并执行 `python3 ./.trellis/scripts/task.py start 12-02-batch5-corpus-audit-and-regression-matrix` 后，方可进入编码实施。

---

## Phase A：共享 DOCX 实物 XML 校验器与离线翻译转换入口扩展

### 改动清单

1. **新增 `scripts/dev/docx_physical_audit.py`**：
   - 实现 9 项自动实物校验（`zip_openable`、`xml_well_formed`、`bookmark_integrity_ok`、`image_rels_ok`、`table_grid_consistent`、`no_unregistered_dropped_blocks`、`strict_single_column_ok`、`landscape_restoration_ok`、`missing_notice_consistent`）及脱敏 `physical_failures` 明细；
   - 输出与原 `run_corpus_audit._inspect_docx_xml` 完全超集兼容的结构统计（含新增 `column_breaks`、`wide_table_landscape_sections`）。
2. **扩展 `scripts/dev/formal_mineru_conversion.py`**：
   - 在 `FormalMinerUConversionRequest` 与 `run_conversion` 增量添加 `table_context_mode: str = "best_effort"` 与可选 `translation_provider: Any | None = None`；
   - 提供确定性离线翻译替身 `DeterministicOfflineTranslationProvider`（严格遵守 `{{MD2W_PT_v1_n_k}}` 占位符与技术 token 守恒，覆盖 `en2zh`/`ru2zh`/`zh2en`/`zh2ru`）。
3. **补充基础单测**：
   - 覆盖 9 项 DOCX 物理校验的正向通过与 5 类定向损坏用例（双栏断栏、重复/未闭合书签、断裂图片关系、表格网格列数失配、横向未恢复纵向）以及 `DeterministicOfflineTranslationProvider` 四方向完整性校验。

### Phase A 定向验证

```bash
.venv/bin/python -m compileall -q scripts/dev
.venv/bin/python -m unittest tests.test_docx_physical_audit
```

---

## Phase B：扩建 `scripts/dev/run_corpus_audit.py`（多格式 + 多模式 + 9 项实物校验）

### 改动清单

1. **对齐 `mineru_package.find_content_list` 的多格式样本发现**：
   - 同时发现 `content_list_v2.json` / `*_content_list_v2.json`（v2 优先）与 `content_list.json` / `*_content_list.json`（legacy）解压目录与 `.zip` 包；
   - 样本报告新增 `mineru_input_format`（`v2` / `legacy` / `v2_premerged`）与 `has_layout_json`，汇总新增 `format_counts`。
2. **接入 `inspect_docx_physical_integrity` 与第 1–4 批指标**：
   - 用共享 `docx_physical_audit.py` 替换内联 `_inspect_docx_xml`；
   - 新增 `column_breaks`、`wide_table_landscape_sections`、`editable_transcript_tables`、`image_downscaled_count`、`physical_ok`、`physical_checks`、`physical_failures`。
3. **支持离线多模式与表格上下文 CLI**：
   - 新增 `--mode`（`direct`/`en2zh`/`ru2zh`/`zh2en`/`zh2ru`/`all`，默认 `direct`）与 `--table-context-mode`（`off`/`best_effort`/`strict`，默认 `best_effort`）；
   - 单 `direct` 模式保持 `corpus-audit/v1` 基线 100% 兼容；多模式按 `(sample_id, mode)` / `entry_id` 键隔离产出与对比；
   - `evaluate_audit_gate` 纳入 `physical_audit_failed`，保持严格门禁失败时不覆写既有基线。
4. **扩展 `tests/test_datasheet_semantics_and_corpus_audit.py`**：
   - 保留全部既有 V1–V9 用例零回归；
   - 新增 V10–V12：验证 `legacy` + `v2` + `v2_premerged` 发现与分类、离线 `--mode all` + `--table-context-mode` 五模式严格通过与隐私脱敏、`physical_audit_failed` 阻断门禁及旧基线兼容 Diff。

### Phase B 定向验证

```bash
.venv/bin/python -m unittest tests.test_datasheet_semantics_and_corpus_audit tests.test_docx_physical_audit
```

---

## Phase C：固化审计第 8 节组合回归与故障注入测试矩阵

### 改动清单

1. **新增 `tests/test_combination_regression_matrix.py`**：
   - MinerU 版本矩阵（`legacy`、`v2`、`v2_premerged`）；
   - 页布局与策略矩阵（单栏、双栏、跨栏图、跨栏表 × `strict_single_column/v1` vs `single_column_flow/v1`）；
   - 富结构组合矩阵（合并/非法跨度/长表/12 列宽表横向恢复/跨页续表/同页多表 + 小图/超高图/组图/缺图/长图注/超预算缩放 + OMML/未知命令/行内与表内公式）；
   - 五种模式 × 三种表格上下文（含容错表 + 翻译、多片段降级表 + 翻译追溯）；
   - 文档长度档位（1 页、20 页、100 页、200 页轻量合成样本）。
2. **新增 `tests/test_fault_injection_regression_matrix.py`**：
   - 10 坏表 + 10 缺图单轮预检降级；
   - 内部 `AttributeError` 失败关闭；
   - 2 次自动重试后人工 `new_generation` 预算隔离；
   - 超长单条翻译拆分 + Provider 超时 + 表格上下文 `best_effort` vs `strict`；
   - 第 101 张表 + >1 MiB 表格证据裁剪的大文档复核定位流；
   - S3 部分删除失败重试收敛、CAS/元数据写失败孤儿对账、取消结算、启动恢复就绪态。

### Phase C 定向验证

```bash
.venv/bin/python -m unittest tests.test_combination_regression_matrix tests.test_fault_injection_regression_matrix
```

---

## Phase D：按需本地回归矩阵运行器与文档规范同步

### 改动清单

1. **新增 `scripts/dev/run_regression_matrix.py` 与 `tests/test_regression_matrix_runner.py`**：
   - 实现 `--profile quick`（默认）与 `--profile full`（支持 `--corpus-dir`、`--corpus-baseline`、`--skip-frontend`、`--output-dir`）；
   - 内置轻量脱敏合成多格式/多模式严格语料巡检步骤；
   - 输出含 Git HEAD SHA、工作区脏状态、分项耗时与结果及“未覆盖外部/人工验收项（含 Word/WPS 核查清单）”的 `summary.json` 与 `report.md`；
   - 单测验证报告脱敏（无绝对路径/正文）、退出码传播、步骤失败定位与零 `.github/workflows` 边界。
2. **更新文档与规范**：
   - 更新 `docs/dev/multi-vendor-corpus-audit-and-semantics-workflow.md`（同步最新默认策略 `strict_single_column/v1`、多格式发现、9 项 DOCX 实物校验、离线多模式巡检、`run_regression_matrix.py` 用法与 Word/WPS 人工核查清单）；
   - 更新 `.trellis/spec/backend/quality-guidelines.md`（登记离线语料巡检与固定组合回归矩阵合同及零 CI 边界）。
3. **触碰范围文档与注释检查**：
   - 核对全部新增/修改 Python 文件注释、docstring、日志与错误提示均符合中文项目规范。

### Phase D 最终验收

```bash
.venv/bin/python -m compileall -q app scripts/dev scripts/ops
.venv/bin/python -m unittest tests.test_docx_physical_audit tests.test_datasheet_semantics_and_corpus_audit tests.test_combination_regression_matrix tests.test_fault_injection_regression_matrix tests.test_regression_matrix_runner
.venv/bin/python scripts/dev/run_regression_matrix.py --profile quick
```

### 交付物与不变量检查

- 确认 `git status` 无 `.github/workflows`、无未跟踪临时文件、无泄露本机绝对路径或样本原文；
- 明确向用户汇报本次实际执行的命令与结果，以及未覆盖的外部/人工验收范围（MySQL / S3 / Celery / 真实 MinerU / 真实模型 / Playwright / Word & WPS 视觉签收）。
