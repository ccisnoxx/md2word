# 多品牌手册适配闭环指南：仓外样本池、一键巡检对比、词表配置化与脱敏单测沉淀

面向 TI、ADI、ST、NXP、Infineon、国产半导体厂商及俄文等外文原厂数据手册（Datasheet）的持续适配，本项目采用**“仓外样本池 + 一键巡检对比 + 词表配置化 + 脱敏单测沉淀”**的轻量闭环：

- 绝不针对单份 PDF 写特判，也不把客户真实 PDF / MinerU 结果包提交进 Git 仓库；
- 每次接入新品牌样本或调整排版规则，通过本地一键巡检与历史基线 Diff 量化收益并拦截旧样本退化；
- 语言/厂商惯用标题与题注词汇优先在声明式 YAML 中扩充；仅共性结构能力（几何排版、表格、公式、题注算法）进入通用 Python 规则层并沉淀脱敏最小单测。

---

## 1. 轻量闭环总览

```mermaid
flowchart LR
    A["1. 仓外样本池<br/>本地任意目录：解压包 / .zip"] --> B["2. 一键离线巡检<br/>run_corpus_audit.py"]
    B --> C{"与基线 Diff<br/>& 异常 Top 榜"}
    C -->|"仅词表缺失<br/>（新厂商/新语种标题与题注词）"| D["3a. 改 YAML 词表<br/>datasheet_semantics.yaml"]
    C -->|"共性结构/公式/题注问题<br/>（如缺失 TeX 命令、跨页表头）"| E["3b. 改通用规则层<br/>app/services/renderer & document_ir"]
    D --> F["4. 沉淀最小脱敏单测<br/>+ 复跑基线验证"]
    E --> F
    F -->|"0 退化且指标改善"| G["固化新基线<br/>--write-baseline"]
```

| 闭环环节 | 权威载体 | 是否入 Git | 核心职责 |
|---|---|---|---|
| 仓外样本池 | 本地仓外目录（如 `~/DatasheetCorpus/`、`~/Downloads/`） | **否** | 存放多品牌真实 MinerU 结果包与源 PDF，作为离线回归压测集 |
| 一键巡检与基线 Diff | `scripts/dev/run_corpus_audit.py` | **是**（产物落入 gitignored `tests/tmp/corpus_audit/`） | 自动遍历全目录，经正式转换与持久化验真链路产出指标汇总、异常 Top 榜与回归 Diff |
| 词表配置化 | `resources/layout_rules/datasheet_semantics.yaml` + `app/services/renderer/datasheet_semantics.py` | **是** | 集中维护中/英/俄（及可扩展语种）声明式标题与题注词表，改配置即生效 |
| 脱敏单测沉淀 | `tests/test_datasheet_semantics_and_corpus_audit.py` 及对应领域测试 | **是** | 将新发现的共性模式抽象为最小合成 JSON/IR 单测，永久防止回归 |

---

## 2. 步骤一：维护仓外样本池

在 Git 仓库之外建立独立的本地样本目录（例如 `~/datasheet_corpus/`），按品牌或语种分目录存放 MinerU 导出的结果包：

```text
~/datasheet_corpus/
├── cn/
│   ├── vendor_a_chip01/              # 解压后的 MinerU 目录（含 *content_list_v2*.json）
│   │   ├── xxx_content_list_v2.json
│   │   ├── xxx_origin.pdf            # 可选：存在时自动绑定为裁图源 PdfCropSource
│   │   └── images/
│   └── vendor_b_chip02.zip           # 也直接支持未解压的 .zip 结果包
├── en/
│   ├── ti_adc_sample.zip
│   └── adi_amp_sample/
└── ru/
    └── ru_opamp_sample/
```

**自动发现与容错规则**：
- 巡检脚本会递归扫描目录下所有包含 `*content_list_v2*.json` 的解压目录与 `.zip` 包（自动跳过 `.git`、`__MACOSX`、隐藏文件与符号链接）；
- 若解压目录内存在 `*_origin.pdf`（或唯一 `.pdf` / 同级同名 `.pdf`），或 `.zip` 包同级/内部存在 `*_origin.pdf`，会自动绑定为 `PdfCropSource`；
- 缺少源 PDF 时依然能完整跑完转换（在 `single_column_flow/v1` 下走对象级 `missing_notice` 容错路径），并在报告中标注 `has_source_pdf: false`；
- **卫生红线**：真实客户文档与外部样本池路径永远不要提交进仓库；巡检脚本输出的 `summary.json` 与 `report.md` 仅记录相对样本名，不写入文档正文与用户主目录绝对路径。

---

## 3. 步骤二：一键离线巡检与基线回归 Diff

巡检脚本 `scripts/dev/run_corpus_audit.py` 全程离线运行（不调用 MinerU 在线 API 或翻译模型），统一复用正式 `MinerUToDocumentIRService` → `DocumentIRWordRenderer` → `ensure_renderer_integrity` → `validate_persisted_renderer_content` 完整链路。

### 3.1 常用命令速查

```bash
# 1. 首次巡检整批样本并固化历史基线（产物默认写入 tests/tmp/corpus_audit/）
.venv/bin/python scripts/dev/run_corpus_audit.py \
  --corpus-dir ~/datasheet_corpus \
  --write-baseline tests/tmp/corpus_audit/baseline.json

# 2. 按子串筛选特定品牌/目录（例如只跑 Downloads 下 mineru_raw_result* 目录）
.venv/bin/python scripts/dev/run_corpus_audit.py \
  --corpus-dir ~/Downloads \
  --filter mineru_raw_result \
  --write-baseline tests/tmp/corpus_audit/baseline.json

# 3. 调整规则或词表后，对比基线并拦截退化（发现退化返回退出码 2）
.venv/bin/python scripts/dev/run_corpus_audit.py \
  --corpus-dir ~/datasheet_corpus \
  --baseline tests/tmp/corpus_audit/baseline.json \
  --fail-on-regression

# 4. 仅需指标与报告、不保留生成的 .docx 文件（提速且省空间）
.venv/bin/python scripts/dev/run_corpus_audit.py \
  --corpus-dir ~/datasheet_corpus \
  --baseline tests/tmp/corpus_audit/baseline.json \
  --fail-on-regression \
  --no-write-docx

# 5. 按需对比 legacy_source_layout/v1 旧布局策略
.venv/bin/python scripts/dev/run_corpus_audit.py \
  --corpus-dir ~/datasheet_corpus \
  --layout-strategy legacy_source_layout/v1 \
  --output-dir tests/tmp/corpus_audit_legacy
```

### 3.2 输出产物与核心指标

默认输出在 `tests/tmp/corpus_audit/`（已被 `.gitignore` 忽略）：
- `summary.json`：机器可读的完整汇总、跨样本共性异常 Top 榜、逐样本指标及基线 Diff（可用作下一轮 `--baseline`）；
- `report.md`：人类可读 Markdown 报告（逐样本明细表 + Top 异常榜 + 退化/改善明细）；
- `docx/<sample_id>.docx`：各样本转换后的 Word 文档，便于对异常样本定向在 Word / WPS 中人工抽检。

| 指标字段 | 含义 | 关注重点 |
|---|---|---|
| `persisted_ok` | 正式渲染完整性与持久化重读验真是否通过 | 必须为 `true`；由 `true → false` 为阻断级退化 |
| `sections` / `two_col_sections` / `landscape_sections` | 分节总数、局部双栏节数、横向节数 | `single_column_flow/v1` 下 `landscape_sections` 应为 `0`，双栏仅出现在特征/应用列表区 |
| `table_count` / `table_placeholders` / `table_blockers` | 内容表格数、非编辑图片占位表数、表格校验阻塞数 | 越低越好；上升触发阻断级退化 |
| `tbl_header_count` / `tbl_header_eligible_count` | 具备跨页重复表头（`w:tblHeader`）的多行表覆盖率 | 覆盖率下降触发质量级退化 |
| `missing_notice_tables` / `missing_notice_images` | 触发可见缺失提示占位（无源图兜底）的表/图数 | 上升触发阻断级退化 |
| `img_groups` / `uncaptioned_images` / `layout_tbl_alignments` | 并排图片布局表组数、无图注图片数、布局表对齐分布 | 布局表应为 `center`；无图注数上升触发质量级退化 |
| `omml_count` / `formula_fallbacks` / `missing_tex_commands` | 原生 OMML 公式数、公式文本降级数、降级公式中未知 `\cmd` 频次 | **优先看跨样本 `missing_tex_commands` Top 榜**，集中攻克高频未知命令 |
| `empty_paragraphs` | 正文顶层可见空段落数（不含纯分节符段落） | `single_column_flow/v1` 下应保持为 `0` |
| `heading_counts` / `toc_heading_style_ok` / `cover_roles` | H1/H2/H3 分布、目录是否使用 `TOC Heading` 样式、封面 `part_number`/`category` 识别 | 核对无编号手册是否正常分出多级标题、目录未误入大纲 |

### 3.3 退出码、严格门禁与基线写保护

- 退出码 `0`：巡检完成，且未开启门禁或全部门禁项通过；
- 退出码 `1`：命令行参数非法（例如单独传 `--fail-on-regression` 未指定 `--baseline`，或单独传 `--force-write-failing-baseline` 未指定 `--write-baseline`）；
- 退出码 `2`：开启 `--strict`、`--fail-on-regression` 或 `--write-baseline`（隐式开启严格验收），且检出零样本（`empty_sample_set`）、持久化验真失败（`persisted_verification_failed`）、基线交集为空（`empty_baseline_overlap`）、缺失基线样本（`missing_baseline_samples`）或阻断级/质量级指标退化（`baseline_regression`）。
- **基线写保护与原子落盘**：
  - 传入 `--write-baseline` 时默认隐式启用严格验收；只要 `gate_failures` 非空，脚本会**跳过写入并保持既有基线文件完全不变**（新路径亦不创建），在 `summary.json`（`baseline_write.status = "skipped_gate_failed"`）、`report.md` 与 stderr 明确记录跳过原因并返回退出码 `2`；
  - 仅在显式传入 `--force-write-failing-baseline` 时才允许将门禁未通过的结果原子覆写到目标基线（退出码仍返回 `2`）；
  - 基线文件均通过同目录临时文件 + `fsync` + `os.replace()` 原子写入，防止写盘中断损坏既有基线。

---

## 4. 步骤三：声明式词表配置化（YAML）

所有语言/厂商惯用标题与题注词表集中在 [datasheet_semantics.yaml](../../resources/layout_rules/datasheet_semantics.yaml)（由 [datasheet_semantics.py](../../app/services/renderer/datasheet_semantics.py) 加载校验）。

### 4.1 词表字段与影响范围

| YAML 键 | 作用模块 | 语义用途 |
|---|---|---|
| `feature_list_headings` | `layout_plan.py`、`render_plan.py` | 首页/前部允许保留局部双栏及列表缩进的特征/应用区块标题（支持前置序号） |
| `major_chapter_headings` | `render_plan.py` | 整篇标题层级塌缩时，优先识别为一级主章节（`Heading 1`）的标题白名单 |
| `cover_doc_keywords` | `render_plan.py` | 首页 `part_number` 型号标题辅助识别词（如 `数据手册`、`datasheet`、`техническое описание`） |
| `toc_titles` | `render_plan.py`、`render_evidence_validation.py` | 识别目录标题并套用 `TOC Heading` 样式，同步界定唯一目录区 |
| `figure_labels` | `caption_reconciler.py`、`render_plan.py` | 图注标签（如 `图`、`Figure`、`Fig.`、`Рисунок`、`Рис.`），驱动连写拆回、跨族回绑与独立短图注居中 |
| `table_labels` | `caption_reconciler.py`、`render_plan.py` | 表题标签（如 `表`、`Table`、`Таблица`、`Табл.`），驱动表题编号识别与跨族切分 |
| `figure_prose_ref_verbs` | `render_plan.py` | 排除正文引用句（如 `给出了`、`shows`、`показано`），避免将正文误设为居中图注 |

### 4.2 扩充词表与边界约束

1. **新增同语种厂商习惯词**：直接在对应语言（`zh` / `en` / `ru`）列表下追加纯文本短语即可，无需改动 Python 代码。
2. **新增语种（如 `de` / `ja`）**：在 `languages:` 下新增语种键并补齐全部 7 个非空列表字段，加载器会自动跨语言去重、按长度降序编译并生效。
3. **严格安全与兼容约束**：
   - **禁止写可执行正则**：所有词条都会经 `re.escape` 转义、内部空白归一为 `\s+` 并自动按字符类型（CJK / 带点缩写 / 拉丁与西里尔字母）加词边界；
   - **配置非法失败关闭**：缺键、未知字段、空列表、缺少必需语言（`zh`/`en`/`ru`）或 YAML 语法错误会显式抛出 `ValueError`，绝不静默降级；
   - **历史策略零侵入**：扩展词表仅作用于 `single_column_flow/v1` 与 `allow_inline_caption_split=True` 路径，`legacy_source_layout/v1` 与历史 `plan_sha256` 保持逐字节兼容。
4. **何时改 YAML vs 何时改通用代码**：
   - 新厂商用了未收录的同义标题词或外文图/表前缀 → **只改 YAML**；
   - 异常 Top 榜显示高频未知 TeX 命令（如 `\operatorname`）、复合图号格式（如 `Figure 3-1`）或新的跨页表格合并形态 → **抽象进对应通用规则模块**（`formula.py`、`caption_reconciler.py`、`logical_table_plan.py`），绝不写文档名/型号特判。

---

## 5. 步骤四：脱敏单测沉淀与提交前验证

每通过仓外样本池发现并修复一类共性模式后，将触发该模式的最小结构抽离成纯脱敏的合成 MinerU v2 JSON / `DocumentIR` 测试用例，补充到对应单元测试文件：

- 三语语义词表、俄文/外文端到端适配、巡检与基线 Diff：`tests/test_datasheet_semantics_and_corpus_audit.py`
- 单栏流、局部双栏、封面、标题层级、并排图居中、`tblHeader`：`tests/test_single_column_flow_layout.py`
- 连写图注拆分与跨族图注回绑：`tests/test_caption_reconciler.py`
- OMML 数学命令子集与降级边界：`tests/test_formula_rendering.py`
- 对象级局部兜底与合并几何容错：`tests/test_object_level_local_fallback.py`

### 提交前最小有效验证清单

```bash
# 1. 跑受影响的靶向单测集
.venv/bin/python -m unittest \
  tests.test_datasheet_semantics_and_corpus_audit \
  tests.test_single_column_flow_layout \
  tests.test_caption_reconciler \
  tests.test_document_ir_word_renderer_layout \
  tests.test_formula_rendering \
  tests.test_document_ir_mineru_converter_layout \
  tests.test_object_level_local_fallback \
  tests.test_image_group_rendering

# 2. 用仓外样本池跑一次基线回归检查（确保旧品牌 0 退化）
.venv/bin/python scripts/dev/run_corpus_audit.py \
  --corpus-dir ~/datasheet_corpus \
  --baseline tests/tmp/corpus_audit/baseline.json \
  --fail-on-regression \
  --no-write-docx

# 3. 仓库卫生检查（防止误提交绝对路径、临时文件或敏感片段）
.venv/bin/python scripts/ops/check_repository_hygiene.py --staged
```
