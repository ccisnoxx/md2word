# 第五批稳定化技术设计：语料巡检扩建与固定离线组合回归矩阵（P2-09）

## 1. 设计原则与边界约束

1. **生产零侵入优先**：本次扩建定位为离线质量巡检、组合回归测试矩阵与本地按需运行器，不改动 `app/` 运行时核心服务、不改动生产 `docx-quality/v2` 与 `OpenAPI` 契约，避免为离线验证引入不必要的运行时依赖或状态漂移（若回归矩阵实施期间定位到真实产品缺陷，则单独在对应最小边界修复并记录）。
2. **单一所有权复用**：
   - MinerU 包格式识别严格复用 `app/services/document_ir/mineru_package.py::find_content_list` 的命名规则；
   - 9 项 DOCX 实物 XML 校验收敛为单一只读模块 `scripts/dev/docx_physical_audit.py`，同时被 `scripts/dev/run_corpus_audit.py` 和自动化回归矩阵单测调用，禁止测试与巡检各写一套 XML 解析；
   - 离线翻译转换统一复用 `scripts/dev/formal_mineru_conversion.py::convert_formal_mineru_package` 与真实 `DocumentIRTranslationService`、`TranslationIntegrityValidator`、`DocumentIRWordRenderer` 和 `validate_persisted_renderer_content`，禁止旁路跳过完整性校验。
3. **严格遵守 `AGENTS.md` 零 CI 红线**：不新增 `.github/workflows`、不配置 GitHub Actions、不设置分支保护或自动合并门禁；固定矩阵工具定位为本地按需运行。
4. **隐私与脱敏底线**：巡检与矩阵报告只输出结构计数、枚举值、错误码、相对样本标识、Git SHA 与耗时；绝不写入原文句子、译文正文、密钥或本机绝对路径（例如 `Path.home()`）。

---

## 2. 模块一：多格式 MinerU 语料发现与来源分类

**涉及文件**：`scripts/dev/run_corpus_audit.py`

### 2.1 统一文件名匹配规则

现行 `_CONTENT_LIST_V2_RE` 仅匹配 `content_list_v2*.json`，与正式入口 `mineru_package.py:355-365` 存在偏差：

- 正式规则支持两类候选：
  - **v2**：`name == "content_list_v2.json"` 或 `name.endswith("_content_list_v2.json")`（大小写按正式规则精确匹配，同时保持排除隐藏文件 `.` 开头）；
  - **legacy**：`name == "content_list.json"` 或 `name.endswith("_content_list.json")`。
- 优先级：同一目录或 `.zip` 同时存在 `v2` 与 `legacy` 时，**优先识别为 `v2`**，且只产出 1 个 `DiscoveredSample`（不重复扫描）。

### 2.2 `DiscoveredSample` 扩展与 `mineru_input_format` 判定

```python
@dataclass(frozen=True, slots=True)
class DiscoveredSample:
    sample_id: str
    input_path: Path
    kind: str                       # "dir" | "zip"
    detected_format: str = "v2"     # "v2" | "legacy"（扫描期静态识别）
    has_layout_json: bool = False   # 同级/包内是否存在 layout.json
    source_pdf_path: Path | None = None
    embedded_pdf_member: str | None = None
```

转换完成后，基于 `DocumentIR.metadata` 与 `logical_table_groups` 判定最终 `mineru_input_format`：
- 若 `detected_format == "legacy"` → `"legacy"`；
- 若 `detected_format == "v2"` 且文档中存在任一 `upstream_coverage`（`schema_version in {"mineru-premerged-table-coverage/v1", "mineru-premerged-table-coverage/v2"}`）→ `"v2_premerged"`；
- 否则 → `"v2"`。

同时在 `build_corpus_summary` 的 `totals` 中新增增量统计：
- `format_counts: {"v2": int, "legacy": int, "v2_premerged": int}`（汇总各类 MinerU 输入数量）。

### 2.3 空目录提示修正

`main()` 中零样本提示语从 `未发现包含 *content_list_v2*.json 的样本` 同步更新为 `未发现包含 content_list_v2.json 或 content_list.json 的 MinerU 样本`。

---

## 3. 模块二：共享 9 项 DOCX 实物 XML 校验器

**新增文件**：`scripts/dev/docx_physical_audit.py`

### 3.1 输入与输出契约

```python
def inspect_docx_physical_integrity(
    docx_bytes: bytes,
    *,
    layout_strategy: str,
    renderer_metadata: Mapping[str, Any] | None = None,
    document_ir: DocumentIR | None = None,
    content_table_indices: set[int] | None = None,
    has_toc_title_decision: bool = False,
) -> dict[str, Any]:
```

返回结果包含两部分：
1. **结构统计字段**（直接承接并超集替换原 `_inspect_docx_xml` 的所有指标，保证 100% 向下兼容）：
   - `sections`、`two_col_sections`、`column_breaks`（新增：`w:br[@w:type='column']` 计数）、`landscape_sections`、`wide_table_landscape_sections`（新增）、`tbl_header_count`、`tbl_header_eligible_count`、`layout_tbl_alignments`、`empty_paragraphs`、`heading_counts`、`toc_heading_style_ok`；
   - `bookmark_count`、`image_rel_count`、`checked_table_count`。
2. **9 项实物布尔校验与脱敏失败明细**：
   - `physical_ok: bool`（9 项全为 `True` 才为 `True`）
   - `physical_checks: dict[str, bool]`：
     1. `zip_openable`：`zipfile.ZipFile(BytesIO(docx_bytes))` 存在且 `testzip() is None`，同时 `docx.Document(BytesIO(docx_bytes))` 成功打开无异常；
     2. `xml_well_formed`：对 `[Content_Types].xml`、`_rels/.rels`、`word/document.xml`、`word/styles.xml`、`word/_rels/document.xml.rels` 及所有 `word/header*.xml`、`word/footer*.xml`、`word/_rels/header*.xml.rels`、`word/_rels/footer*.xml.rels` 均能用 `ElementTree.fromstring` 正常解析；
     3. `bookmark_integrity_ok`：在 `word/document.xml` 及所有 header/footer 部件内，每个部件自身：
        - 所有 `w:bookmarkStart` 具备非空 `w:id` 且不重复；
        - 每个 `w:bookmarkStart` 的 `w:id` 对应恰好一个 `w:bookmarkEnd`，无悬空 `bookmarkEnd`；
        - 非空 `w:name`（忽略 Word 内置特殊前缀如 `_GoBack` 若未重复，或统一要求非空名不重复）在 `word/document.xml` 内全局唯一；
     4. `image_rels_ok`：扫描 `word/document.xml` 与所有 `word/header*.xml` / `word/footer*.xml` 中的 `a:blip[@r:embed]` 与 `v:imagedata[@r:id]`：
        - 每个关系 ID 均存在于对应部件的 `.rels` 中；
        - 非 `TargetMode="External"` 的内部图片目标规范化解析到 ZIP 路径后（如 `word/media/image1.png`），必须真实存在于 ZIP 中且字节数 > 0；
     5. `table_grid_consistent`：扫描 `word/document.xml` 中全部 `w:tbl`（含内容表与布局表）：
        - `w:tblGrid/w:gridCol` 数量 `grid_cols >= 1`；
        - 每个 `w:tr` 中所有直属 `w:tc` 的 `w:gridSpan`（缺省为 1，合法正整数）累加加上可选 `w:trPr/w:gridBefore` + `w:trPr/w:gridAfter` 等于 `grid_cols`；
     6. `no_unregistered_dropped_blocks`：当传入 `renderer_metadata` 时，校验 `layout_missing_block_ids == []`、`layout_duplicate_block_ids == []` 且 `layout_block_count_delta == 0`（若未传 `renderer_metadata` 则校验 `word/document.xml` 存在 `w:body`）；
     7. `strict_single_column_ok`：当 `layout_strategy == "strict_single_column/v1"` 时，强制要求 `two_col_sections == 0` 且 `column_breaks == 0`；非 `strict_single_column/v1` 策略下恒为 `True`；
     8. `landscape_restoration_ok`：
        - 按 `word/document.xml` 中 `w:body` 子节点顺序提取所有节（段落级 `w:p/w:pPr/w:sectPr` 及末尾 `w:body/w:sectPr`）及其方向（`landscape` / `portrait`）和是否包含正文块/宽表；
        - 结合 `render_plan`（`table_policies[*].page_orientation == "landscape"`）识别宽表自动横向节数量 `wide_table_landscape_sections`；
        - 验证：若启用宽表横向节且某个横向节之后存在非横向正文内容（段落或纵向表格），则紧随其后的节必须恢复为 `portrait`（即不得把后续普通正文误留在横向节中）；若整个文档无宽表横向节则恒为 `True`；
     9. `missing_notice_consistent`：当同时提供 `document_ir` 与 `renderer_metadata` 时，校验：
        - `missing_notice_table_block_ids(document_ir)` 与 `table_evidence` 中 `missing_notice` 片段集合一致；
        - `editable_transcript_table_pointers(document_ir)` 与 `table_evidence` 中 `editable_transcript` 片段集合一致；
        - `missing_notice_image_block_ids(document_ir)` 与 `expected_inline_shape_count` / `inline_shape_count` 核算一致（`inline_shape_count_delta == 0`）。
   - `physical_failures: list[str]`：仅包含脱敏错误码与局部结构定位（如 `strict_single_column_violation:two_col=1,column_breaks=2`、`table_grid_mismatch:tbl=0,row=2,expected=5,actual=4`、`image_rel_missing_media:rId7`），不含任何文档文本。

### 3.2 `run_corpus_audit.py` 新增第 1–4 批指标

在单样本报告与汇总中新增以下无正文脱敏字段：
- `mineru_input_format`: `"v2" | "legacy" | "v2_premerged"`
- `has_layout_json`: `bool`
- `mode`: `"direct" | "en2zh" | "ru2zh" | "zh2en" | "zh2ru"`
- `table_context_mode`: `"off" | "best_effort" | "strict" | None`（`direct` 模式为 `None`）
- `translation_provider`: `None | "offline_deterministic"`
- `column_breaks`: `int`
- `wide_table_landscape_sections`: `int`
- `editable_transcript_tables`: `int`
- `image_downscaled_count`: `int`（从 `document_ir.assets` 的 `metadata.downscaled_from` 或 `renderer_metadata` 统计）
- `physical_ok`: `bool`
- `physical_checks`: `dict[str, bool]`
- `physical_failures`: `list[str]`

---

## 4. 模块三：离线确定性翻译替身与多模式巡检

**涉及文件**：`scripts/dev/formal_mineru_conversion.py`、`scripts/dev/run_corpus_audit.py`

### 4.1 `FormalMinerUConversionRequest` 最小增量扩展

在 `scripts/dev/formal_mineru_conversion.py` 中仅新增两个带默认值的可选字段：

```python
table_context_mode: str = "best_effort"
translation_provider: Any | None = field(default=None, repr=False)
```

在 `_translate_if_needed(...)` 中：
1. 若 `request.translation_provider is not None`，直接使用该 Provider（优先于 `translation_response` 与 `_build_openai_provider`）；
2. 初始化 `DocumentIRTranslationService` 时透传 `table_context_mode=request.table_context_mode`；
3. 既有 `run_conversion(...)` 和所有调用方在不传这两个参数时行为保持 100% 不变。

### 4.2 确定性离线翻译替身（`DeterministicOfflineTranslationProvider`）

实现位置：可放在 `scripts/dev/formal_mineru_conversion.py`（或 `scripts/dev/docx_physical_audit.py` 同级的小型离线工具类，优先放在 `scripts/dev/formal_mineru_conversion.py` 或 `scripts/dev/run_corpus_audit.py` 中减少文件碎片化）。

核心契约（严格匹配 `app/domains/translation/integrity.py`）：
- 接收 `TranslationProviderRequest`，按原顺序逐项返回 `TranslationProviderResult(items=..., response_id="offline-deterministic")`；
- 按 `request.language_pair` 选择纯自然语言标记（**不含任何数字、ASCII 技术代号、下划线或 LaTeX 符号**，避免触发 `translation_integrity_technical_mismatch`）：
  - `en2zh`: `"译文 "`
  - `ru2zh`: `"译文 "`
  - `zh2en`: `"Translated "`
  - `zh2ru`: `"Перевод "`
- 对单条 `item.text` 的转换规则：
  - 若 `item.text` 去除空白后仅包含 `{{MD2W_PT_v1_...}}` 占位符及标点（无自然语言字母/汉字/西里尔字母），原样返回 `item.text`；
  - 若存在自然语言文本，则在首段非占位文本前插入目标语标记（且确保所有 `{{MD2W_PT_v1_n_k}}` 占位符完整、不重排、不增删、不破坏边界空格）；
  - 这样既产生可验证的译文文本变化（验证容错表/复核内容确实消费译文而非原文），又 100% 满足 `protected_token_codec` 与 `translation_integrity_validator` 的全部守恒约束。

### 4.3 `run_corpus_audit.py` 多模式 CLI 与基线兼容设计

- CLI 新增参数：
  - `--mode`（`action="append"`, choices `("direct", "en2zh", "ru2zh", "zh2en", "zh2ru", "all")`, 默认 `["direct"]`；传入 `all` 展开为全部 5 种模式并去重保序）；
  - `--table-context-mode`（choices `("off", "best_effort", "strict")`, 默认 `"best_effort"`，仅在翻译模式生效）。
- 基线兼容策略（保留 `AUDIT_SCHEMA_VERSION = "corpus-audit/v1"`，零破坏升级）：
  - 汇总顶层新增 `modes: list[str]`、`table_context_mode: str | None`、`translation_provider: str | None`；
  - 单模式 `direct` 时，每条样本保留原 `sample_id`（例如 `"vendor_a"`），`mode = "direct"`，DOCX 文件名维持 `_safe_docx_filename(sample_id)`；
  - 多模式（`len(modes) > 1`）或显式非 `direct` 模式时，样本条目同时包含 `sample_id`（原始相对路径）、`mode` 与稳定主键 `entry_id = f"{sample_id}::{mode}"`（单 `direct` 模式时 `entry_id == sample_id`），DOCX 存放在 `docx/<mode>/<filename>` 以免多模式互相覆盖；
  - `compute_baseline_diff` 键匹配函数：`_sample_diff_key(item)` 优先取 `item.get("entry_id")`（若缺省且 `item.get("mode", "direct") == "direct"` 则回退 `item["sample_id"]`，否则 `f"{item['sample_id']}::{item['mode']}"`）。这样历史 `corpus-audit/v1` 基线（无 `entry_id` 和 `mode` 字段）与新单 `direct` 巡检无缝匹配！
  - 新增退化规则（仅当基线与当前同时包含对应字段时才比较，避免旧基线误报）：
    - `physical_ok`: `True -> False` 记为 `blocking`；
    - `column_breaks`: 增大记为 `blocking`；
    - `two_col_sections`（当 `layout_strategy == "strict_single_column/v1"`）: 增大记为 `blocking`；
    - `editable_transcript_tables`: 增大记为 `quality`（可编辑转录回退增多提示质量下降，但非直接阻断）；
  - `evaluate_audit_gate` 同步新增：任意样本 `physical_ok is False` 产生 `physical_audit_failed` 阻断失败项，且在 `strict` / `fail_on_regression` 下返回退出码 `2` 并阻止覆盖既有基线。

---

## 5. 模块四：固定离线组合回归与故障注入测试矩阵

### 5.1 套件一：`tests/test_combination_regression_matrix.py`

聚焦审计第 8 节“输入结构 × 模式组合 × DOCX 实物检查”的跨模块联合验证，每个矩阵用例均运行真实管线并通过 `inspect_docx_physical_integrity` + `validate_persisted_renderer_content` 断言：

| 测试组 | 覆盖维度 | 核心组合验证断言 |
|---|---|---|
| `test_mineru_format_matrix_legacy_v2_premerged` | `legacy` (`content_list.json`)、`v2` (`content_list_v2.json`)、`v2_premerged` (`v2` + `layout.json` 跨页续表) | 三种格式均由 `run_corpus_audit` 自动发现并正确标记 `mineru_input_format`；`v2_premerged` 跨页续表合并无虚假占位，DOCX 9 项实物全通过 |
| `test_layout_and_strategy_matrix` | 单栏、双栏、跨栏图、跨栏表 + 特征/应用短列表 × `strict_single_column/v1` vs `single_column_flow/v1` | `strict_single_column/v1` 下 `two_col_sections == 0` 且 `column_breaks == 0`；`single_column_flow/v1` 可按需保留紧凑双栏；两者均无丢块且实物检查通过 |
| `test_rich_table_image_formula_combination_matrix` | 合并单元格表、非法跨度容错/可编辑转录表、长表、12 列超宽表、跨页续表、同页多表；小图、超高图、并排组图、缺图、长图注、超预算像素图；OMML、未知 TeX 命令、行内公式、表内公式 | 12 列宽表自动进横向节且后续正文恢复纵向（`landscape_restoration_ok == True`）；长图注不被锁死在单行不可拆布局表；超预算大图被确定性缩放；非法表降级为 `editable_transcript` 或容错原生表且与质量报告一致；9 项 DOCX 实物全通过 |
| `test_five_modes_and_table_context_matrix` | `direct`、`en2zh`、`ru2zh`、`zh2en`、`zh2ru` × `table_context_mode` (`off`/`best_effort`/`strict`) | 全部 5 种模式离线走通完整性校验与渲染；含容错原生表 + 翻译不误报结构篡改；多片段降级表 + 翻译在 `DocumentIR` 与 DOCX 中可追溯译文；9 项 DOCX 实物全通过 |
| `test_document_length_tiers_1_20_100_200_pages` | 1 页、20 页、100 页、200 页轻量合成文档 | 四个长度档位均正确生成可打开 DOCX，200 页文档在秒级完成并无未登记丢块，实物 9 项全通过 |

### 5.2 套件二：`tests/test_fault_injection_regression_matrix.py`

聚焦审计第 8 节“故障注入 × 端到端任务链路”，覆盖所有 11 项指定故障场景的端到端组合：

| 测试用例 | 注入故障 | 期望跨层行为与断言 |
|---|---|---|
| `test_ten_bad_tables_and_ten_missing_images_degrade_in_single_pass` | 单文档 10 个独立坏表（writer 异常）+ 10 个缺图 | 单轮预检全部局部降级为 `editable_transcript` / `missing_notice`，不触发旧 5 轮上限失败，生成可下载草稿且 DOCX 9 项实物全通过 |
| `test_internal_attribute_error_fails_closed` | 表格/图片渲染期抛出内部 `AttributeError` | 白名单拦截，绝不降级成草稿，任务/渲染确定性失败并上报明确错误 |
| `test_two_auto_retries_then_manual_new_generation_succeeds` | 2 次自动重试耗尽后，用户发起人工 `new_generation` | `auto_retry_count` 与 `manual_revision_count` / `generation` 隔离，人工新代可创建并成功生成新代产物 |
| `test_oversized_translation_item_split_and_provider_timeout` | 单条 > `max_chars` 段落/单元格 + 模拟 Provider 超时重试 | 超长项被内部确定性拆分并安全重组通过完整性校验；超时可按既有重试契约处理并区分错误码 |
| `test_table_context_error_best_effort_fallback_vs_strict_fail` | 表格上下文构造注入异常（分别在 `best_effort` 与 `strict` 模式） | `best_effort` 逐表降级继续完成整份翻译且记录诊断；`strict` 显式失败关闭 |
| `test_large_doc_101st_table_and_over_1mib_evidence_review_flow` | 105 张表（第 101 张有异常）+ 单张超大表证据 > 1 MiB | `review-manifest`、`blocks/locate` 直接定位第 101 张表，超大表证据裁剪且不报错，支持 `actionable_only` 过滤 |
| `test_s3_partial_delete_failure_and_retry_convergence` | S3 删除首批部分对象失败 | 任务进入 `delete_failed` 并记录失败明细，复调同一 DELETE 接口幂等重试并最终收敛为 `deleted` |
| `test_cas_and_metadata_write_failure_orphan_reconciliation` | 模拟 CAS 切换失败与元数据写入失败遗留非权威文件 | `OrphanReconciliationService` 识别 `non_authoritative_obsolete` 与未引用 provisional 产物并安全清理，不误删当前权威产物 |
| `test_cancellation_during_active_work_and_startup_recovery_readiness` | 运行中取消任务与终态并发竞争 + 启动恢复状态机切换 | 记录 `cancellation_settlement` 对账事实；启动恢复由 `in_progress` 转 `ready`（失败时阻断 `/health/ready`） |

---

## 6. 模块五：按需本地回归矩阵运行器

**新增文件**：`scripts/dev/run_regression_matrix.py`（配套单测 `tests/test_regression_matrix_runner.py`）

### 6.1 Profile 设计

- `--profile quick`（默认，目标本地耗时约 30–60 秒）：
  1. `python-compile`：`python -m compileall -q app scripts/dev scripts/ops`
  2. `openapi-check`：`python scripts/ops/export_openapi.py --check`
  3. `high-risk-and-matrix-tests`：运行第 1–5 批核心高风险定向单测 + `tests.test_combination_regression_matrix` + `tests.test_fault_injection_regression_matrix` + `tests.test_datasheet_semantics_and_corpus_audit`
  4. `synthetic-corpus-audit-strict`：在临时目录生成覆盖 `legacy` + `v2` + `v2_premerged` + 宽表 + 缺图 + 公式的脱敏合成语料，调用 `run_corpus_audit.main(["--mode", "all", "--table-context-mode", "best_effort", "--strict", "--no-write-docx", ...])`，验证多格式多模式严格门禁通过。
- `--profile full`：
  - 执行全部 `quick` 步骤；
  - 除非传入 `--skip-frontend`，追加前端 `npm --prefix frontend run typecheck`（或 `vue-tsc --noEmit`，按 `frontend/package.json` 实际脚本名核验）、核心 Vitest 套件与 `npm --prefix frontend run build`；
  - 若传入 `--corpus-dir <path>`，追加仓外真实语料严格巡检（支持可选 `--corpus-baseline <path>`、`--corpus-mode <mode>`）。

### 6.2 输出报告契约（`tests/tmp/regression_matrix/<timestamp>/` 或 `--output-dir`）

产出 `summary.json` 与 `report.md`，强制包含：
- `schema_version`: `"local-regression-matrix/v1"`
- `git`: `{"head_sha": "...", "branch": "...", "dirty": bool}`（只取相对信息，无本机绝对路径）
- `profile`: `"quick" | "full"`
- `ok`: `bool`
- `steps`: 每步的 `name`、`ok`、`returncode`、`elapsed_sec`、`summary`（截断脱敏，不输出大段原始日志或敏感路径）
- `unverified_external_scope`: 固定声明列表（真实 MySQL / S3 / Celery、真实 MinerU API、真实 LLM 模型翻译质量、Playwright 真实浏览器、Microsoft Word / WPS 逐页视觉签收清单）

---

## 7. 兼容性、风险与回滚

- **生产运行时风险**：极低（不修改 `app/` 核心运行时逻辑与 API 契约；仅扩建离线脚本、测试与文档）。
- **既有基线兼容风险**：通过保留 `corpus-audit/v1`、单 `direct` 模式沿用原 `sample_id`、增量字段在旧基线缺省时不误报退化，确保现有仓外基线可直接继续对比。
- **性能风险**：200 页长文档测试与多模式合成语料巡检需控制单页块密度，确保 `tests/test_combination_regression_matrix.py` 与 `tests/test_fault_injection_regression_matrix.py` 总运行时间可控（避免过长导致本地开发者不愿运行）。
- **回滚方案**：本批全部增量集中在 `scripts/dev/`、`tests/` 与文档，如任意扩展出现回归，可按单文件独立回退且不影响线上服务。
