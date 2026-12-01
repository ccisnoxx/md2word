# 第一批稳定化技术设计：产品契约与失败边界（P1-01 ~ P1-04）

## 1. 总体架构边界与唯一 Owner 划分

| 子项 | 唯一权威 Owner | 核心触碰文件 |
| --- | --- | --- |
| **P1-01 严格单栏策略与策略族抽象** | `app/services/renderer/layout_plan.py`（策略定义与判定）；`app/services/renderer/render_evidence.py` + `render_evidence_validation.py`（严格单栏 OOXML 断言） | `app/core/config.py`、`layout_plan.py`、`render_plan.py`、`logical_table_plan.py`、`native_table_renderer.py`、`word_renderer.py`、`image_evidence.py`、`render_evidence.py`、`render_evidence_validation.py`、`render_event_summary.py`、`base_quality.py`、`execution.py`、`render_execution.py`、`scripts/dev/{formal_mineru_conversion,run_corpus_audit}.py`、`frontend/src/utils/format.ts` |
| **P1-03 可恢复渲染异常白名单** | `app/services/renderer/errors.py`（异常层次与白名单元组）；`app/domains/document_jobs/render_execution.py`（降级入口守卫） | `app/services/renderer/errors.py`（新增）、`table_renderer.py`、`image_renderer.py`、`native_table_renderer.py`、`app/domains/document_jobs/_failure_policy.py`、`render_execution.py` |
| **P1-02 两阶段对象预检与动态有界兜底** | `app/services/renderer/render_preparation.py`（单遍只读对象预检）；`app/domains/document_jobs/render_execution.py`（单跳批量降级与写期动态有界兜底） | `app/core/config.py`、`render_preparation.py`、`render_execution.py` |
| **P1-04 失败重试与人工新代配额拆分** | `app/domains/document_jobs/new_generation.py`（代次计数器纯推导与新代资格）；`app/domains/document_jobs/result_state.py`（失败重试状态跃迁） | `app/core/config.py`、`models.py`、`new_generation.py`、`result_state.py`、`repository.py`、`use_cases/{submission,publication,read_model}.py`、`views/jobs.py`、`http_responses.py`、`app/infrastructure/persistence/{file,sqlite,mysql}/document_jobs.py`、`docs/api/openapi.json`、`frontend/src/api/types.ts` |

---

## 2. P1-01 设计：`strict_single_column/v1` 与单栏策略族抽象

### 2.1 策略枚举与双谓词收口（`layout_plan.py`）

新增常量与唯一判定函数，避免各模块继续硬编码 `== SINGLE_COLUMN_LAYOUT_STRATEGY`：

```python
LayoutStrategy = Literal[
    "legacy_source_layout/v1",
    "single_column_flow/v1",
    "strict_single_column/v1",
]
LEGACY_LAYOUT_STRATEGY: LayoutStrategy = "legacy_source_layout/v1"
SINGLE_COLUMN_LAYOUT_STRATEGY: LayoutStrategy = "single_column_flow/v1"
STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY: LayoutStrategy = "strict_single_column/v1"
SUPPORTED_LAYOUT_STRATEGIES = frozenset({
    LEGACY_LAYOUT_STRATEGY,
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
})
SINGLE_COLUMN_FAMILY_STRATEGIES = frozenset({
    SINGLE_COLUMN_LAYOUT_STRATEGY,
    STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY,
})

def is_single_column_strategy(value: object) -> bool:
    """判断策略是否属于单栏重排策略族（包含 strict_single_column/v1 与 single_column_flow/v1）。"""
    return isinstance(value, str) and value in SINGLE_COLUMN_FAMILY_STRATEGIES

def allows_compact_feature_two_col(value: object) -> bool:
    """仅 single_column_flow/v1 允许对特征/应用短列表区保留局部双栏。"""
    return value == SINGLE_COLUMN_LAYOUT_STRATEGY
```

### 2.2 区域规划与调用方分流

1. **严格单栏唯一分叉点（`layout_plan.py::_build_single_column_regions`）**：
   - 增加 `*, allow_compact_feature_two_col: bool` 参数；当为 `False`（即 `strict_single_column/v1`）时直接返回 `[LayoutRegion(kind="one_col", blocks=body_blocks)]`，不运行 `_detect_two_col_bands` 与 `_is_feature_list_two_col_region`。
   - `build_layout_plan` 按 `is_single_column_strategy(strategy)` 进入单栏主路径，并将 `allow_compact_feature_two_col=allows_compact_feature_two_col(strategy)` 传入 `_build_single_column_regions`。
2. **共享单栏正向能力的全部调用方统一切换为 `is_single_column_strategy(...)`**：
   - 渲染层：`layout_plan.py::build_image_plan`、`render_plan.py`、`logical_table_plan.py`（`repair_merge_geometry`、表头推断、逐行 `cantSplit`）、`native_table_renderer.py`（内容驱动列宽、窄边距）、`word_renderer.py`（样式同步、首节与新节强制 `<w:cols w:num="1"/>`）、`image_evidence.py`（`sizing_policy`、图片缩放、图注预留）、`render_evidence.py`（`non_outline_heading_block_ids`）、`render_evidence_validation.py`（`_ensure_toc_policies_inside_region`）、`render_event_summary.py`（白名单改为 `SUPPORTED_LAYOUT_STRATEGIES`）。
   - 任务与脚本层：`base_quality.py`（对账 `layout_two_column_candidate:*`）、`execution.py`（`reviewable_table_structure` 与 `allow_missing_asset_notices`）、`render_execution.py`（单栏对象级降级入口）、`scripts/dev/formal_mineru_conversion.py`、`scripts/dev/run_corpus_audit.py`（默认策略切换为 `STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY`）。
   - 前端展示：`frontend/src/utils/format.ts` 新增 `"strict_single_column/v1"` → `"严格单栏（strict_single_column/v1）"`，保留其余两个策略的展示文案。
3. **默认策略切换与历史兼容**：
   - `app/core/config.py`：`default_render_layout_strategy: LayoutStrategy = STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY`。
   - 历史无 `layout_strategy` 的任务仍由 `normalize_layout_strategy(None)` 归一为 `legacy_source_layout/v1`；历史已冻结 `"single_column_flow/v1"` 的任务与 `keep_source_snapshot` 克隆任务保持原策略，持久化指纹零变化。

### 2.3 严格单栏 OOXML 实物不变量防线

在 `render_evidence.py`（`build_renderer_evidence` 与 `validate_persisted_renderer_content` 共用逻辑）新增受控阻断码 `ir_docx_integrity:strict_single_column_violated`（同步登记到 `render_evidence_validation.py::RENDER_EVIDENCE_CODES`）：

- 当 `resolved_strategy == STRICT_SINGLE_COLUMN_LAYOUT_STRATEGY` 时，解析 `word/document.xml`：
  1. 检查所有 `<w:sectPr>`（含 `w:body/w:sectPr` 及段落属性中的 `w:pPr/w:sectPr`）：若任意 `<w:cols>` 的 `w:num` 缺失非 1 或可解析为 `> 1`（例如 `w:num="2"`），或 `render_plan.sections` 存在 `columns != 1`，触发 `ir_docx_integrity:strict_single_column_violated`；
  2. 检查全文 `<w:br>`：若存在 `w:type="column"`，或 `render_plan.operations` 存在 `kind == "column_break"`，触发 `ir_docx_integrity:strict_single_column_violated`。
- `ensure_renderer_integrity` 将该阻断码直接以 `DocumentIntegrityError` 失败关闭，保证严格单栏契约同时在计划层、写入层和 DOCX 实物层闭环。

---

## 3. P1-03 设计：可恢复渲染异常白名单与内部缺陷失败关闭

### 3.1 受控异常层次（新增 `app/services/renderer/errors.py`）

为避免 `table_renderer.py`、`image_renderer.py`、`render_execution.py` 之间的循环导入，新增极简异常模块 `app/services/renderer/errors.py`：

```python
class RecoverableRenderError(ValueError):
    """由文档源内容或受控排版约束引起、允许触发局部或页级降级的安全领域异常。"""

    def __init__(self, code: str, message: str, *, block_index: int | None = None) -> None:
        self.code = code
        self.block_index = block_index
        super().__init__(message)


class ImageRenderError(RecoverableRenderError):
    """单张图片在解码或布局尺寸约束下无法写入，不携带原始字节或路径。"""

    def __init__(self, code: Literal["image_decode_failed", "image_render_unfit"], *, block_index: int | None = None) -> None:
        super().__init__(code, f"图片渲染失败：{code}。", block_index=block_index)


class RecoverableFormulaError(RecoverableRenderError):
    """公式转换或写入阶段明确可恢复的源内容异常。"""

    def __init__(self, code: str, *, block_index: int | None = None) -> None:
        super().__init__(code, f"公式渲染失败：{code}。", block_index=block_index)
```

- `app/services/renderer/table_renderer.py::TableRenderError` 改为继承 `RecoverableRenderError`（仍满足 `isinstance(err, ValueError)`，完全向后兼容）。
- 白名单常量（唯一真相源，供 `render_execution.py` 与 `render_preparation.py` 共用）：
  - `RECOVERABLE_OBJECT_RENDER_ERRORS = (TableRenderError, TableBuildError, ImageRenderError, InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError, RecoverableFormulaError)`
  - `RECOVERABLE_PAGE_RENDER_ERRORS = (*RECOVERABLE_OBJECT_RENDER_ERRORS, RecoverableRenderError)`
- 将 `RecoverableRenderError` 加入 `app/domains/document_jobs/_failure_policy.py::SAFE_MESSAGE_ERRORS`（因所有子类仅由固定码构造安全中文消息，绝不泄露原始正文或内部细节）。

### 3.2 关键边界收紧

1. **`app/services/renderer/image_renderer.py`**：
   - 第 53–54 行 checksum 校验失败：改为抛出 `DocumentIntegrityError("DocumentIR→DOCX", {"blocking_quality_flags": ["ir_docx_integrity:image_checksum_mismatch"]})`（篡改/完整性错误，任何时候都不得降级！）。
   - 第 150–151 行 `min(width, height) <= 0`：改为抛出 `ImageRenderError("image_render_unfit")`（明确属于可恢复图片布局失败）。
   - `add_picture(io.BytesIO(content), ...)` 若抛 `InvalidImageStreamError`/`UnexpectedEndOfFileError`/`UnrecognizedImageError`：自然命中 `RECOVERABLE_OBJECT_RENDER_ERRORS`。
2. **`app/services/renderer/native_table_renderer.py`**：
   - `_append_native_rows:165` 中 `except ValueError as error:` 保留对 `lxml`/`python-docx` 非法 XML 控制字符的包装，但显式排除 `DocumentIntegrityError` 与内部契约类错误（仅在 `not isinstance(error, (DocumentIntegrityError, RecoverableRenderError))` 且为字符/内容写入 `ValueError` 时转 `TableRenderError("table_render_failed", block_index=fragment.block_index)`；若原本就是 `RecoverableRenderError` 则保留原异常类型）。
   - `_render_native_unit:242` 继续为异常挂 `_md2word_failing_block_index`（用于 `failure_diagnostic` 精准定位崩溃片段），但**不再决定是否允许降级**。
3. **`app/domains/document_jobs/render_execution.py`**：
   - `_degrade_render_failure_object` 入口首行校验：
     ```python
     if not isinstance(error, RECOVERABLE_OBJECT_RENDER_ERRORS):
         return None
     ```
   - `_degrade_render_failure_page` 入口首行校验：
     ```python
     if not isinstance(error, RECOVERABLE_PAGE_RENDER_ERRORS):
         return None
     ```
   - 效果：`AttributeError`、`TypeError`、`IndexError`、`KeyError`、`AssertionError`、`ZeroDivisionError`、裸 `RuntimeError`、裸 `ValueError`、`DocumentIntegrityError`、`TablePlaceholderError`、`ApplicationError`、`OSError`、`MinerUError`、`SoftTimeLimitExceeded` 均直接返回 `None` 并走 `render_failure` 失败关闭（非预期程序异常落为 `error_code="document_job_unexpected_error"`，并记录 `logger.exception` 与脱敏 `failure_context`）。

---

## 4. P1-02 设计：两阶段对象预检批量收敛 + 动态有界写期兜底

### 4.1 阶段一：单遍只读对象预检（`render_preparation.py::preflight_single_column_render_objects`）

触发条件（在 `WordRenderExecution.render_and_save_word` 进入 `while True` 渲染前执行一次）：
- `is_single_column_strategy(layout_strategy)` 为真；
- `self.settings.render_degradation_max_attempts > 0`（保持 `0` 关闭全部渲染降级）；
- `document_ir.metadata.legacy_value_column_replay is None`（人工值列重放不静默丢表）。

预检步骤（纯只读，不构建 `python-docx` `Document`，零临时文件写入）：
1. **表格预检**：
   - 先执行 `validate_source_item_ledgers(document_ir)`、`validate_logical_table_groups(document_ir)`（若存在）与 `build_layout_plan(document_ir, layout_strategy=layout_strategy)`（结构/账本/布局契约异常直接外抛，绝不吞掉）。
   - 若存在 `logical_table_groups`：逐组遍历，复用与 `logical_table_plan._build_group_current` 一致的构建规则（跳过已 `missing_notice`、占位、图转表或带 `value_column_review` 的片段）：
     - 对每个待渲染片段，依次检查 UTF-8 编码、组累计 `MAX_RAW_HTML_BYTES`、`_build_current(..., repair_merge_geometry=True)`、`iter_grid_rows`、上游覆盖几何一致、累计 `MAX_CELLS`/`MAX_GRID_SLOTS`/`MAX_OCCUPANCY_CHECKS` 以及全部单元格文本 run 的 XML 1.0 合法性（禁止 `\x00-\x08`、`\x0b`、`\x0c`、`\x0e-\x1f`、代理对及 `\ufffe`/`\uffff`）。
     - 若某片段抛 `RECOVERABLE_OBJECT_RENDER_ERRORS`（`TableRenderError`/`TableBuildError`）：
       - 能确定归属单个片段块（且非组级累计限额）时，将 `fragment.block_id` 记入 `bad_table_block_ids`，继续检查同组其余健康片段；
       - 属于组级累计超限或无单块归属时，将该组全部未降级表块 ID 记入 `bad_table_block_ids`。
     - 若抛任何非白名单异常（如 `AttributeError`、`TableValueColumnReviewError`、`DocumentIntegrityError`）：**立即向外传播，不捕获**。
   - 若无 `logical_table_groups`（旧结构独立表格块）：逐块尝试 `prepare_table_input` 与 XML 合法性检查，仅捕获 `RECOVERABLE_OBJECT_RENDER_ERRORS` 收集 `block.id`。
2. **图片预检**：
   - 遍历所有未标记 `missing_asset_notice`、无 `TABLE_FIGURE_FIELD` 的可见正文 `image` 块：
     - 取 `asset = assets_by_id.get(block.asset_ref or "")`，若 `asset is None`，跳过（交由原有完整性校验失败关闭，严守 V7）；
     - 调用 `content = image_loader(asset)`，若 `content is None`，**严禁降级**，跳过（交由原有完整性校验按 V7 失败关闭！）；
     - 若 `asset.checksum_sha256` 存在且与 `sha256(content)` 不一致：立即抛 `DocumentIntegrityError`（严守防篡改红线！）；
     - 尝试 `decoded = Image.from_blob(content)`：若抛 `(InvalidImageStreamError, UnexpectedEndOfFileError, UnrecognizedImageError)` 或 `decoded.px_width <= 0 or decoded.px_height <= 0`，将 `block.id` 记入 `bad_image_block_ids`。
   - 预检循环每处理一个对象检查耗时不超过 `render_degradation_time_budget_seconds`（超预算立即停止预检并由正常路径失败关闭）。
3. **单跳批量降级（`WordRenderExecution._apply_object_degradation_batch`）**：
   - 将现有 `_degrade_render_failure_object` 内的 IR 改写、去重登记与持久化逻辑抽取为共享方法 `_apply_object_degradation_batch(job, ir_file, document_ir, *, table_block_ids, image_block_ids, failure_context, trace_id)`：
     - 在单份 `document_ir.model_copy(deep=True)` 上依次调用 `_degrade_table_blocks_to_missing_notice` 与 `_degrade_image_blocks_to_missing_notice`；
     - 统一 `DocumentIR.model_validate(...)`；
     - 仅登记 **1 份**新 `document_ir`（元数据 `degraded_from_document_ir_file_id = ir_file.id`），仅执行 **1 次** CAS 指针切换与 **1 条** `file_registered` 事件（`missing_notice_block_ids` 覆盖本批全部降级块）。
   - **与 PR #93 复核追溯兼容**：`review_content.py::_verify_object_degradation_diff` 原本即按集合比对 `degraded_table_block_ids` 与 `degraded_image_block_ids`，单跳批量降级 6/10/20 个对象只需 1 跳即可通过全部哈希与差异核验，完全不会触及 `MAX_DEGRADATION_CHAIN_HOPS = 32`。

### 4.2 阶段二：写期动态有界兜底（逃逸预检的可恢复失败）

当某个可恢复对象异常仅在实际 `python-docx` 写入期触发时（例如复杂样式/表结构组合导致的写期 `TableRenderError` 或测试故障注入）：

1. **新增运行时预算配置（`app/core/config.py`）**：
   - `render_degradation_max_attempts: int = Field(default=5, ge=0, le=20)`（保持现有语义：0 关闭全部渲染降级；`>0` 限制页级降级轮数，并作为对象级写期兜底保底值）。
   - `render_object_degradation_max_rounds: int = Field(default=32, ge=1, le=32)`（写期单对象逐轮兜底硬上限，与 `review_content.py::MAX_DEGRADATION_CHAIN_HOPS = 32` 严格对齐，防止超过复核链追溯上限）。
   - `render_degradation_time_budget_seconds: float = Field(default=120.0, ge=1.0, le=600.0)`（单次渲染任务预检 + 降级重渲染总耗时预算）。
2. **动态上限计算（`render_execution.py`）**：
   - 统计初始 IR 中可恢复候选对象数 `recoverable_object_count`（可见正文非占位、非已降级的表块 + 图块数）。
   - 对象级写期循环上限：`object_max_rounds = min(max(self.settings.render_degradation_max_attempts, recoverable_object_count), self.settings.render_object_degradation_max_rounds)`（若 `render_degradation_max_attempts == 0` 则为 `0`）。
   - 独立计数 `object_degradation_rounds`（对象级写期轮数，上限 `object_max_rounds`）与 `page_degradation_rounds`（页级降级轮数，上限 `self.settings.render_degradation_max_attempts`），并在每次降级前校验 `time.perf_counter() - render_started_at <= self.settings.render_degradation_time_budget_seconds`。
   - 超轮数或超耗时预算时直接 `raise` 原异常并失败关闭，不输出未经完整性验真的残缺 DOCX。

---

## 5. P1-04 设计：保留 `retry_count` 单调代次，拆分失败重试与人工新代配额

### 5.1 计数语义模型与零 DDL 持久化

**核心架构决策**：不改变 `DocumentJobRecord.retry_count` 作为全仓单调存储代次号的语义（保护 CAS、文件元数据、翻译批次、复核 `expected_source.generation`、事件与 `list_query_v2` 零破坏），在 `DocumentJobRecord` 的 JSON `payload` 中新增 3 个可选非负整数字段（SQLite/MySQL 无需 `ALTER TABLE`）：

| 字段 | 含义 | 变化规则 | 配额上限配置 |
| --- | --- | --- | --- |
| `retry_count` | 既有单调总代次号（存储/CAS/批次/复核键） | 失败重试 `+1`；人工新代 `+1` | `document_job_max_total_generations`（默认 `20`，范围 `1..50`） |
| `failure_retry_count` | 任务累计技术失败重试次数 | 仅失败重试 `+1`；人工新代不变 | 审计观测指标 |
| `current_generation_retry_count` | 当前人工代次内的技术失败重试次数 | 失败重试 `+1`；人工新代接纳时归 `0` | `p0_document_job_max_retries`（保持原配置名，默认 `2`） |
| `manual_generation_count` | 任务累计人工新代次数（含普通新代与值列核定同包重放） | 仅人工新代 `+1`；失败重试不变 | `document_job_max_manual_generations`（默认 `5`，范围 `0..20`） |

### 5.2 唯一纯推导函数与历史/测试全兼容（`new_generation.py`）

新增冻结数据类 `GenerationCounters(failure_retry_count, current_generation_retry_count, manual_generation_count)` 与唯一纯函数 `derive_generation_counters(job, *, generation_payload=None)`：

1. **优先读取已显式记录且自洽的计数**：
   - 若 `job.failure_retry_count is not None`、`job.current_generation_retry_count is not None`、`job.manual_generation_count is not None`，且 `job.failure_retry_count + job.manual_generation_count == job.retry_count`：直接返回三者。
2. **历史持久化记录（缺新字段）或 `retry_count` 被直接改写的测试夹具**：
   - 若传入了 `generation_payload`（三套仓储的读取与加锁写入口均持有完整 JSON `payload`）：
     - 解码 `entries = decode_generation_requests(generation_payload)`；
     - `manual = len(entries)`；
     - `latest_manual_gen = max((e.acceptance.accepted_generation for e in entries.values()), default=0)`；
     - `failure = max(0, job.retry_count - manual)`；
     - `current_gen_retry = max(0, job.retry_count - latest_manual_gen)`。
   - 若未传入 `generation_payload`（纯内存构造的 `DocumentJobRecord`）：
     - `manual = job.manual_generation_count or 0`；
     - `unattributed = max(0, job.retry_count - (job.failure_retry_count or 0) - manual)`；
     - `failure = (job.failure_retry_count or 0) + unattributed`；
     - `current_gen_retry = (job.current_generation_retry_count or 0) + unattributed`。

**关键不变量验证**：
- **历史生产老任务**（2 次失败重试后成功，`retry_count=2`，无新字段，`_generation_requests_v1={}`）：仓储读取时自动水化为 `failure=2, current_gen_retry=2, manual=0`，立即获得人工新代额度，无需数据回填脚本！
- **既有单测 `test_fastapi_jobs_backend.py:10773`**（创建任务后直接 `update_document_job(job_id, retry_count=1)`）：`unattributed = 1` → `current_gen_retry = 1 >= p0_document_job_max_retries(1)` → 仍正确拒绝重试，零测试破坏！
- **新任务生命周期**：
  - `submission.py::create_job` 初始化 `failure_retry_count=0, current_generation_retry_count=0, manual_generation_count=0`；
  - `result_state.py::retry_job` 校验 `counters.current_generation_retry_count < max_retries` 且 `job.retry_count < max_total_generations`，原子写入 `retry_count = expected + 1`、`failure_retry_count = counters.failure_retry_count + 1`、`current_generation_retry_count = counters.current_generation_retry_count + 1`、`manual_generation_count = counters.manual_generation_count`；
  - `new_generation.py::accept_new_generation` 校验 `counters.manual_generation_count < max_manual_generations` 且 `job.retry_count < max_total_generations`，原子写入 `retry_count = job.retry_count + 1`、`failure_retry_count = counters.failure_retry_count`、`current_generation_retry_count = 0`、`manual_generation_count = counters.manual_generation_count + 1`。

### 5.3 三套仓储、用例、API 与前端同步

1. **仓储层（`repository.py` 及 `file`/`sqlite`/`mysql` 三个 `document_jobs.py`）**：
   - 新增辅助读解析 `_hydrate_job_record(payload: dict)`：在 `get_document_job`、`list_document_jobs`、`_locked_job` 返回 `DocumentJobRecord` 前，若 JSON 缺少新字段或计数与 `retry_count` 存在未归因差额，用 `derive_generation_counters(job, generation_payload=payload)` 填齐内存对象（不修改磁盘原 JSON，保证只读 GET 零副作用！）。
   - `accept_document_job_new_generation` 参数更新为 `max_manual_generations: int, max_total_generations: int | None = None`（透传给 `accept_new_generation`）；
   - `retry_document_job` 新增可选参数 `max_total_generations: int | None = None`（透传给 `retry_job`）。
2. **用例层（`submission.py`、`publication.py`、`read_model.py`）**：
   - `read_model.retry_disabled_reason(job)`：先查 `counters.current_generation_retry_count >= settings.p0_document_job_max_retries` 或 `job.retry_count >= settings.document_job_max_total_generations`（分别给出明确中文原因）。
   - `read_model.build_new_generation_action(job, ...)` 与 `publication.request_new_generation(...)`：调用 `new_generation_eligibility_reason(job, max_manual_generations=settings.document_job_max_manual_generations, max_total_generations=settings.document_job_max_total_generations)`；错误码继续保持 `"new_generation_budget_exhausted"`，文案更新为 `"任务的人工新代配额已用尽。"`（避免误称“共享重试预算”）。
   - `submission.retry_job` 在 `retry_requested` 事件 payload 中附加 `failure_retry_count`、`current_generation_retry_count`、`manual_generation_count`，`accept_new_generation` 在审计 `details` 中附加 `manual_generation_count`。
3. **API 与前端类型**：
   - `app/domains/document_jobs/views/jobs.py::DocumentJobResponse` 新增只读字段：`failure_retry_count: int = 0`、`current_generation_retry_count: int = 0`、`manual_generation_count: int = 0`；
   - `app/domains/document_jobs/http_responses.py::build_document_job_response` 通过 `derive_generation_counters(job)` 填充上述三项只读计数；
   - 刷新 `docs/api/openapi.json` 与 `frontend/src/api/types.ts`（不改变现有前端筛选器与 `retry_count` 排序兼容）。

---

## 6. 关键权衡、兼容性与回滚设计

1. **为什么 P1-04 不重命名或重置 `retry_count`？**
   - `retry_count` 是全仓 30+ 处持久化对象版本、CAS 条件更新、翻译批次归属与复核快照的唯一单调键。保留其单调代次语义并用 3 个独立计数器分离配额，既完全解决共享额度痛点，又做到零表结构变更、零历史任务失配。
2. **为什么 P1-02 预检绝不吸收 `image_loader(asset) is None`？**
   - 对象存储丢文件或未上传完整资产属于基础设施/完整性错误（V7 红线），必须在交付前阻断而非静默替换成 `missing_notice`。
3. **为什么 P1-02 写期硬上限默认对齐 `32`？**
   - 翻译任务对象级降级后，`review_content.py` 沿 `degraded_from_document_ir_file_id` 链最多回溯 `MAX_DEGRADATION_CHAIN_HOPS = 32` 跳。预检单跳收敛已覆盖任意数量可预测坏对象（6、10、20、50+），写期逐轮兜底以 `32` 封顶保证绝不会产生复核工作台无法追溯的过长链。
4. **回滚点**：
   - **P1-01**：通过环境变量 `DEFAULT_RENDER_LAYOUT_STRATEGY=single_column_flow/v1` 可秒级回退新任务默认策略，无需代码回滚。
   - **P1-02**：`RENDER_DEGRADATION_MAX_ATTEMPTS=0` 可关闭全部渲染期降级；`RENDER_OBJECT_DEGRADATION_MAX_ROUNDS` 与 `RENDER_DEGRADATION_TIME_BUDGET_SECONDS` 均支持配置即时收敛。
   - **P1-03**：独立异常模块与两处白名单判断，边界清晰，无持久化格式变化。
   - **P1-04**：新增字段全在 JSON `payload` 内且可缺省推导，代码回滚后旧版本仍可直接按 `retry_count` 读取（Pydantic 默认忽略未知字段），无不可逆数据迁移。
