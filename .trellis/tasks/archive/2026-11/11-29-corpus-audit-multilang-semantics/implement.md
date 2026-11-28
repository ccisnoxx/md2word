# 多品牌样本巡检与中/英/俄三语语义词表外置（实施与验证计划）

## 准入状态
- [x] 已完成前置任务 `11-28-single-column-flow-local-fallback` 提交（`c216cf11`、`34af68ed`）并归档（`f7f470f2`）。
- [x] 已起草 `prd.md`、`design.md` 与本 `implement.md`。
- [x] 用户已确认规划，已执行 `python3 ./.trellis/scripts/task.py start 11-29-corpus-audit-multilang-semantics` 并启动实施。

---

## 分阶段实施清单

### Phase 1：中/英/俄三语语义词表 YAML 外置与接线
- [x] 新增 `resources/layout_rules/datasheet_semantics.yaml`（`zh` / `en` / `ru` 三语词表）。
- [x] 新增 `app/services/renderer/datasheet_semantics.py`（Pydantic 严格校验、缓存加载、安全正则编译）。
- [x] 接线到 `app/services/renderer/layout_plan.py`、`app/services/renderer/render_plan.py`、`app/services/renderer/render_evidence_validation.py`、`app/services/document_ir/caption_reconciler.py`（仅在 `single_column_flow/v1` / `allow_inline_caption_split=True` 启用俄文与扩展词表，保持 `legacy_source_layout/v1` 零回归）。

### Phase 2：目录级一键巡检与基线 Diff 脚本
- [x] 新增 `scripts/dev/run_corpus_audit.py`，复用正式 `MinerUToDocumentIRService` + `DocumentIRWordRenderer` + 持久化验真链路。
- [x] 实现样本自动发现（目录 + zip）、逐包指标采集、跨样本共性异常聚合（含缺失 LaTeX 命令频次榜）、Markdown 摘要报告与 `--baseline` 回归 Diff / `--fail-on-regression`。

### Phase 3：脱敏三语单测、Spec 同步与真实样本目录实跑验证
- [x] 新增 `tests/test_datasheet_semantics_and_corpus_audit.py`，覆盖 V1–V5 全部验收项。
- [x] 同步更新 `.trellis/spec/backend/word-generation-rules.md` 记录词表外置与三语适配边界。
- [x] 使用本地仓外样本目录（如 `~/Downloads` 下的 6 份真实 MinerU 包）实跑 `run_corpus_audit.py` 验证一键巡检、基线生成与模拟退化 Diff。

---

## 最小验证矩阵

| 编号 | 覆盖目标 | 关键输入 / 反例 | 预期结果 |
|---|---|---|---|
| V1 YAML 校验 | 合法加载 + 非法配置失败关闭 | 缺键/未知键/空词表 YAML | 合法配置正确编译三语正则；非法配置明确抛 `ValueError` |
| V2 俄文三语适配 | 俄文双栏列表、目录、连写图注与独立图注 | 脱敏俄文 IR（`Характеристики`/`Применение`、`Содержание`、`Рисунок 1`/`2`、`Таблица 1`） | 保留特征/应用双栏、目录用 `TOC Heading`、连写俄文图注守恒拆回、俄文独立短图注居中，正文引用句不被误判 |
| V3 历史零回归 | `legacy_source_layout/v1` 与默认 `reconcile_captions` | 既有单测套全量跑通 | `test_single_column_flow_layout`、`test_caption_reconciler`、`test_document_ir_word_renderer_layout`、`test_formula_rendering` 全绿 |
| V4 一键巡检与聚合 | 合成多样本目录（含缺图/公式降级/正常样本） | `run_corpus_audit.py --corpus-dir <tmp>` | 产出 `summary.json`、`report.md`，正确统计缺失 `\unknowncmd` 频次榜与各项指标 |
| V5 基线 Diff 告警 | 传入构造的旧基线对比退化样本 | `--baseline prev.json --fail-on-regression` | 准确检出退化样本与指标项并返回非零退出码；无退化时返回 0 |
