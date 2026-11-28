# 多品牌样本巡检与中/英/俄三语语义词表外置（技术设计）

## 1. 模块边界与职责拆分

遵循“最小充分实现、声明式词表与结构算法解耦”的原则，仅新增 1 个配置文件、1 个只读词表加载模块和 1 个本地开发巡检脚本，并复用现有正式转换与证据校验链路。

### 1.1 三语语义词表配置与共享加载器
- **配置文件**：`resources/layout_rules/datasheet_semantics.yaml`
  - 独立放在 `resources/layout_rules/`，避免干扰 `resources/template_configs/` 的模板包目录发现。
  - 结构 schema（顶层 `version: "datasheet-semantics/v1"` + `languages: {zh, en, ru}`）：
    - `feature_list_headings`: 字符串短语列表（特征/应用类列表双栏标题，支持前缀编号与可选“产品”前缀）
    - `major_chapter_headings`: 主章节标题短语列表（供无编号 1–3 级标题推断识别一级主章节）
    - `cover_doc_keywords`: 首页型号标题辅助识别关键词（如 `数据手册` / `datasheet` / `техническое описание`）
    - `toc_titles`: 目录标题短语（`目录` / `table of contents` / `содержание` / `оглавление`）
    - `figure_labels`: 图注标签（`图` / `Figure` / `Fig.` / `Рисунок` / `Рис.`）
    - `table_labels`: 表题标签（`表` / `Table` / `Таблица` / `Табл.`）
    - `figure_prose_ref_verbs`: 排除把正文引用句（如“图 22 给出了…”、“Figure 1 shows…”、“На рисунке 1 показано…”）误判为独立短图注的关键词
- **加载模块**：`app/services/renderer/datasheet_semantics.py`
  - 使用 Pydantic 严格模型（`extra="forbid"`）校验 YAML，提供 `@functools.lru_cache(maxsize=1)` 单例加载 `load_datasheet_semantics(path=None)`，并支持测试传入自定义路径或对象；
  - 从校验后的词表确定性编译各正则（统一按长度降序 `re.escape` 拼接，避免前缀短词抢先匹配长词），并提供纯只读查询接口：
    - `feature_list_heading_regex()`
    - `major_chapter_heading_regex()`
    - `cover_doc_keyword_regex()`
    - `toc_title_regex()`（俄文扩展仅在 `single_column_flow/v1` 消费，或与现有 `TOC_TITLE_RE` 向后兼容）
    - `standalone_figure_caption_regex()` & `figure_prose_ref_regex()`
    - `multilang_caption_labels()`（供 `caption_reconciler.py` 在 `allow_inline_caption_split=True` 时支持 `Рисунок`/`Рис.`/`Таблица`/`Табл.` 编号解析与守恒拆回）
  - **兼容性与缓存策略**：
    - `legacy_source_layout/v1` 与默认 `reconcile_captions(raw_blocks)`（`allow_inline_caption_split=False`）不改变原有正则集合与行为，确保历史 `plan_sha256` 逐字节兼容；
    - YAML 仅包含纯声明式词表，不包含任意可执行正则（所有词条经 `re.escape` + 空白归一化 `\s+` 转义），避免手写配置引发 ReDoS 或非法正则崩溃。

### 1.2 目录级一键巡检与基线 Diff 脚本
- **脚本路径**：`scripts/dev/run_corpus_audit.py`
- **输入与发现**：
  - `--corpus-dir <PATH>`：递归扫描两类样本：
    1. 解压后的 MinerU 目录（含 `*content_list_v2*.json` 且不含嵌套子样本）；
    2. 压缩包 `.zip`（通过 `zipfile` 探测含 `*content_list_v2*.json`）；
  - 若同目录存在 `*_origin.pdf`（或同名 `.pdf`），自动绑定为 `PdfCropSource`，无 PDF 时仍以 `placeholder_source_loader=None` 跑完 `missing_notice` 容错路径并显式标注 `has_source_pdf=false`。
  - 支持 `--layout-strategy`（默认 `single_column_flow/v1`）、`--output-dir`（默认 `tests/tmp/corpus_audit`）、`--baseline <prev_summary.json>`、`--write-baseline <path>`、`--fail-on-regression`、`--filter <substring>`。
- **采集指标（纯结构/XML 观测，不泄露原文敏感片段到汇总键）**：
  - 基础与验真：`persisted_ok`、`error`、`elapsed_sec`、`sections`、`two_col_sections`、`landscape_sections`
  - 表格：`table_count`、`table_placeholders`、`table_status`、`table_blockers`、`table_blocker_codes`、`tbl_header_count`、`tbl_header_eligible_count`、`missing_notice_tables`
  - 图片与图注：`image_count`、`img_groups`、`img_singles`、`layout_tbl_alignments`、`uncaptioned_images`、`caption_uncertain_reasons`、`missing_notice_images`
  - 公式：`omml_count`、`formula_fallbacks`、`formula_fallback_reasons`、`missing_tex_commands`（从降级公式源串提取未知 `\cmd` 计数，仅统计命令名不落原文）
  - 文本与结构：`empty_paragraphs`、`heading_counts`（H1/H2/H3）、`toc_heading_style_ok`、`cover_roles`
- **基线 Diff 规则**：
  - 对同名样本比较关键退化指标：
    - 阻断级退化：`persisted_ok` 由 `True → False`、`table_placeholders` 上升、`table_blockers` 上升、`missing_notice_*` 上升；
    - 质量级退化：`formula_fallbacks` 上升、`empty_paragraphs` 上升、`uncaptioned_images` 上升、`tbl_header_count` 下降（总表数不变时）；
  - 输出 `regressions`、`improvements`、`new_samples`、`missing_samples` 四类分组清单。

## 2. 风险与防回归措施

1. **避免 `re.escape` 破坏词边界**：中文与俄文/英文在 `\b` 行为上有差异；对纯 ASCII 词条加词边界，对中文/西里尔词条按起止边界或标点/空白界定，并用中/英/俄三语单测覆盖正反例（例如 `Рис.` 后带点号、`Характеристики` 不误匹配长正文句）。
2. **避免巡检脚本触发任何网络调用或污染仓库**：脚本强制纯离线直转模式（不调用 MinerU API 或翻译模型），默认输出落入 gitignored 的 `tests/tmp/corpus_audit/`，且 `summary.json` 不写入用户文档正文或绝对主目录路径（仅存相对样本名，确保 `check_repository_hygiene.py` 友好）。
