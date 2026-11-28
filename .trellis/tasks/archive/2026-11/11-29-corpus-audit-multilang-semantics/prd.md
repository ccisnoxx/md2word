# 多品牌样本巡检与中/英/俄三语语义词表外置（PRD）

## 1. 背景与问题

`single_column_flow/v1` 单栏重排与对象级局部兜底已上线，但在面向多品牌（TI、ADI、ST、NXP、Infineon、国产厂商及俄文原厂手册）持续迭代时，存在两个影响长期效率的痛点：

1. **多品牌样本验证依赖人工会话逐包跑脚本**：新到一批不同品牌 PDF/MinerU 结果包后，缺少一键遍历本地仓外样本目录、按问题类型聚合异常榜单并与历史基线做回归 Diff 的轻量工具，容易出现“修了新品牌、退化旧品牌”的风险。
2. **中/英/俄语义词表硬编码在 Python 正则中**：特征/应用列表双栏标题、主章节标题、封面关键字、图注/表题标签、目录标题等词表分散在 `layout_plan.py`、`render_plan.py`、`caption_reconciler.py` 与 `text_semantics.py`，当前仅覆盖中文与英文；遇到俄文手册（如 `Характеристики`、`Применение`、`Рисунок 1`、`Таблица 1`、`Содержание`）或新厂商惯用短语时必须改 Python 代码。

## 2. 目标与范围

### 本任务交付范围
1. **目录级一键巡检与基线 Diff 脚本（`scripts/dev/run_corpus_audit.py`）**：
   - 支持指定任意仓外本地样本目录（递归扫描含 `*content_list_v2*.json` 的 MinerU 结果目录或 `.zip` 包），统一经正式 `MinerUToDocumentIRService` + `DocumentIRWordRenderer`（默认 `single_column_flow/v1`）执行离线转换与 `ensure_renderer_integrity` / `validate_persisted_renderer_content` 验真；
   - 输出机器可读 JSON（可保存为基线）及人类可读 Markdown/控制台摘要：
     - 逐包核心指标：分节/双栏节数、非编辑表格占位、表格阻塞/警告数、`tblHeader` 覆盖率、并排图组/单图数与对齐、图注缺失/歧义数、可见空段落数、公式降级数与缺失 LaTeX 命令频次、标题层级分布与封面识别；
     - 跨样本共性异常聚合榜（Top 缺失 LaTeX 命令、Top 表格阻塞码、Top 图注歧义原因）；
     - 传入 `--baseline <prev.json>` 时自动输出回归 Diff（标出退化项与改善项），支持 `--fail-on-regression` 返回非零退出码供本地自检；
   - 产物输出默认写入 gitignore 临时目录（`tests/tmp/corpus_audit/`），不向 Git 仓库写入任何真实 PDF 或用户文档。
2. **中/英/俄三语语义词表 YAML 外置（`resources/layout_rules/datasheet_semantics.yaml`）**：
   - 集中外置按语言分组（`zh` / `en` / `ru`）的声明式词表：
     - 特征/应用类列表双栏标题词表（`feature_list_headings`）
     - 主章节标题词表（`major_chapter_headings`）
     - 封面文档类型关键词（`cover_doc_keywords`）
     - 目录标题词表（`toc_titles`）
     - 题注/引用标签与正文引用排除词（`figure_labels`、`table_labels`、`figure_prose_ref_verbs`）
   - 补齐俄文 Datasheet 常见词条（`Характеристики`、`Основные характеристики`、`Применение`、`Область применения`、`Описание`、`Содержание`、`Оглавление`、`Рисунок`、`Рис.`、`Таблица`、`Табл.` 等），并支持中文/英文新厂商习惯词只改 YAML 即生效；
   - 仅在 `single_column_flow/v1` 与 `allow_inline_caption_split=True` 路径启用扩展词表，`legacy_source_layout/v1` 与历史 `plan_sha256` 保持零回归。

### 明确非目标
- 不新增 GitHub Actions / 自动 CI 流水线或远程门禁；
- 不新增数据库表、Web 前端页面或在线 API 接口；
- 不将用户真实 PDF/MinerU 结果包提交进 Git 仓库（仓内仅新增纯脱敏最小单测）；
- 不把复杂几何算法（双栏检测、表格列宽、跨页 span 闭合、守恒拆图注算法）搬进 YAML，YAML 仅承载声明式词表。

## 3. 验收标准

1. **AC-1 一键目录巡检**：对包含多份真实 MinerU 包的目录执行 `run_corpus_audit.py`，自动完成全部样本转换与持久化验真，生成 `summary.json`、`report.md` 及各样本 `.docx`，输出跨样本共性问题 Top 聚合。
2. **AC-2 基线回归 Diff**：传入 `--baseline` 且某指标出现退化（如 `table_placeholders`、`table_blockers`、`formula_fallbacks`、`empty_paragraphs` 上升或 `tbl_header_ratio` 下降、持久化验真失败）时，准确标出具体样本与退化指标，并在 `--fail-on-regression` 下返回非零退出码。
3. **AC-3 三语 YAML 外置与俄文适配**：`resources/layout_rules/datasheet_semantics.yaml` 通过统一加载器校验与缓存；脱敏俄文样例（`Характеристики` / `Применение` 双栏列表、`Содержание` 目录、`Рисунок 1`/`2` 连写图注、`Таблица 1` 表题）正确命中双栏保留、`TOC Heading`、图注守恒拆回与居中样式。
4. **AC-4 配置异常失败关闭与历史兼容**：YAML 缺失必要键或格式非法时显式抛 `ValueError`（不静默吞错）；既有 `legacy_source_layout/v1`、既有中文/英文回归用例（`test_single_column_flow_layout`、`test_caption_reconciler`、`test_document_ir_word_renderer_layout`、`test_formula_rendering`）零回归。
