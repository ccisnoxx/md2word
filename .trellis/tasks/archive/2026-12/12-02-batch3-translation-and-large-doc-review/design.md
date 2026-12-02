# 第三批技术设计：翻译超长单元拆分、表格上下文回退与大文档复核可用性（P1-05 / P1-06 / P2-06 / P2-07 / P2-08）

## 1. 总体架构与核心不变量

第三批横跨“**翻译执行与完整性子系统**”和“**大文档复核与质量投影子系统**”两大边界，设计严格遵循“**外部稳定身份不变、内部安全分片聚合、服务端索引直达、零 DDL 变更**”四大原则：

```mermaid
flowchart TD
    subgraph T["翻译链路（P1-05 + P2-06）"]
        IR["DocumentIR (逻辑 item_id 不变)"] --> TC["TableContextBuilder<br/>off / best_effort / strict<br/>单表异常或超表预算 → 逐表回退"]
        IR --> SP["item_splitter.py<br/>保护跨度原子化 + 优先级安全切分"]
        TC --> PL["build_translation_plan<br/>单超长 item 独立成批 + 预算同构"]
        SP --> PL
        PL --> RN["TranslationBatchRunner / translate()<br/>逐 chunk 调用 Provider + 独立审计日志<br/>→ 无损拼接 + 整项完整性二次复核"]
        RN --> RES["translation_batch_result.json<br/>(逻辑 item_id + 完整 TranslationIntegrityEvidence)"]
    end
    subgraph R["大文档复核链路（P1-06 + P2-07 + P2-08）"]
        RES --> RM["ReviewManifest (强身份复合键有界 LRU)<br/>block_index / available_source_pages / problem_facets"]
        RM --> LOC["GET /review/blocks & /review/blocks/locate<br/>深链接直达 + 窗口游标 + 过滤"]
        RM --> DET["GET /review/blocks/{block_id}<br/>超大表摘要瘦身防 409 + 日志超限局部降级"]
        QT["GET /quality/tables<br/>actionable / finding_code / table_id / include_cell_grid<br/>+ actionable/readonly 分离统计"] --> UI["前端复核工作台与核定抽屉<br/>深链接直达 / 全页下拉 / 按需参考图 / 只读分流"]
        LOC --> UI
        DET --> UI
    end
```

### 全批不可违背的 5 条红线

1. **逻辑 `item_id` 与批次树/账本不变量不变**：
   - `extract_translation_items(document_ir)` 保持纯函数无预算参数；`TranslationRootPlan.item_ids`、`batch.item_ids`、`source_item_ledger`、三套仓储的 `split_translation_batch` 树校验零破坏。
2. **技术 Token / 公式保护边界绝不劈裂**：
   - 任何切分点严禁落入 `ProtectedTokenCodec` 跨度或 `scan_math_spans(..., standalone_footnote_markers=True)` 数学区间内；拼接后必须对完整逻辑项重跑逐项技术 inventory 校验，杜绝拼接边界形成伪造技术值。
3. **`TranslationIntegrityEvidence` 契约零漂移**：
   - 表上下文降级指标不塞进 `translation-integrity/v1` 字典，保持 `set(evidence) == set(expected)` 与历史产物完全同构；超长分片重组后写入 `translation_batch_result.json` 的仍是标准 `translation-integrity/v1` 整项证据。
4. **权限隔离、快照一致性与脱敏底线不弱化**：
   - `ReviewManifest` 缓存命中前必须核验租户/公司/任务权限与 `live_files` 实时状态/过期时间，以文件 ID + SHA-256 + 代次 + 批次身份做强缓存键；普通事件、日志与 `table_context` 摘要严禁记录 HTML、原文、译文或任意异常正文。
5. **公开 DTO 严格向后兼容 & 零 DDL**：
   - 所有 `QualityReviewModel` 新增字段均为向后兼容可选字段（带默认值或 `exclude_if`），新查询参数均可选且默认值保持原行为；历史游标 `version=1` 在无新过滤参数时保持原编码；零 SQLite/MySQL DDL 变更。

---

## 2. 模块级详细设计

### 2.1 R1：超长翻译单元内部安全拆分与审计聚合（P1-05）

#### 2.1.1 纯确定性安全分片器（新增 `app/domains/translation/item_splitter.py`）

1. **数据结构（`frozen=True, slots=True`）**：
   - `TranslationItemChunk`：`parent_item_id: str`、`chunk_id: str`（固定 `{parent_item_id}#c{index:04d}`，仅用于内部 Provider 请求与审计定位，不进入外部 `targets`）、`segment_index: int`、`segment_count: int`、`char_start: int`、`char_end: int`、`leading_ws: str`、`text: str`（`repr=False`）、`trailing_ws: str`。
   - `ItemSplitPlan`：`parent_item_id: str`、`mode: Literal["single", "chunked", "preserved_source"]`、`chunks: tuple[TranslationItemChunk, ...]`、`reason: str | None = None`。
2. **安全拆分算法 `plan_item_split(item, *, max_encoded_chars, codec, max_chunks, oversized_policy)`**：
   - 先做单次快速检查：调用 `codec.encode((item,))`，若 `len(encoded.items[0].text) <= max_encoded_chars` → 返回 `mode="single"`（零额外开销，99.9% 常规单元直通！）。
   - 若超限：
     1. 收集不可分割保护区间：`codec.protected_spans(item.text)`（对 `ProtectedTokenCodec` 暴露只读 span 接口，复用其唯一 `_spans` 实现，绝不复制规则！）与 `scan_math_spans(item.text, standalone_footnote_markers=True)` 合并并去重叠为有序 `locked_spans`；
     2. 将 `item.text` 切为交替的“可切自然语言段”和“不可切保护原子”；
     3. 确定性贪心打包每个 chunk，按真实编码长度验证 `len(codec.encode((probe,)).items[0].text) <= max_encoded_chars`：
        - 优先在可切段内按 `换行 \n` → `句末 [.!?。！？；;]+(?:\s+|$)` → `标点 [,，、:：]+(?:\s+|$)` → `空白 \s+` → `纯自然语言字符边界` 寻找当前窗口内最靠右的合法切点；
        - 切出的每段剥离首尾空白存入 `leading_ws` / `trailing_ws`，保留核心非空 `text` 送译（若某区间全为空白或仅含空白+无需送译边界，将其附着至相邻 chunk 的 `leading_ws`/`trailing_ws`，绝不产出空 `text` chunk！）。
     4. 若成功拆分且 `1 < len(chunks) <= max_chunks` → 返回 `mode="chunked"`；
     5. 若存在单个不可拆保护原子本身编码后 `> max_encoded_chars`、或拆分片数 `> max_chunks`、或物理上无法在 `max_encoded_chars` 内切出有效非空片：
        - 若 `oversized_policy == "split_or_preserve"` → 返回 `mode="preserved_source", reason="unsplit_oversized_item"`；
        - 若 `oversized_policy == "strict"` → 返回失败信号，由调用方抛出 `TranslationIntegrityError("translation_request_budget_exceeded", stage="budget")`。
3. **无损重组与整项二次复核**：
   - `reassemble_item_chunks(plan, chunk_restored_texts) -> str`：按 `segment_index` 严格顺序拼接 `f"{chunk.leading_ws}{chunk_restored_texts[chunk.chunk_id]}{chunk.trailing_ws}"`。
   - 重组后调用 `validator.validate_reassembled_item(source_item, restored_text)`：
     - 重新对完整 `(source_item,)` 与 `(restored_item,)` 执行 `codec.encode` 并校验逐项 `Counter((kind, original_text))` 完全相等；
     - 构造标准 `TranslationIntegrityEvidence`（`status="passed"`、`stage="restored"`、`item_count=1`、`source_sha256`、`restored_sha256` 与未拆分逻辑项完全一致）返回给 `translate()` 与 `TranslationBatchRunner`！

#### 2.1.2 计划、执行与截断自适应（`document_ir_translator.py`、`provider_call.py`、`failure.py`）

- **`build_translation_plan()`（`document_ir_translator.py:286-318`）**：
  - 当单条 `item` 在 `_prepare_request_content((item,), ...)` 触发单条编码超限时，调用 `plan_item_split(...)`：
    - 若产出 `mode in {"chunked", "preserved_source"}`：将其规划为**独占单 item 批次**（`flush()` 前序批，单独 flush `[item]`），不再在建批阶段直接报错；
    - 若 `strict` 策略或不可拆失败：保留原 `TranslationIntegrityError("translation_request_budget_exceeded")` 抛出路径。
- **同步 `translate()` 与 Worker `TranslationBatchRunner` 统一消费 `execute_prepared_batch_items(...)`**：
  - 普通多 item 批与未超限单 item 批：走原单次 `build_provider_request → provider.translate → validator.validate` 路径，零行为变化；
  - 单 item 批且 `plan_item_split` 为 `mode="chunked"`（或重试时因上轮 `suspected_truncation` 触发自适应缩小 chunk 预算，如 `effective_limit = max(512, max_chars // (2 ** adaptive_level))`）：
    - 在完整 `source_item` 上执行一次术语匹配，按 `[chunk.char_start, chunk.char_end)` 投影每片所需 glossary 与 `term_traces`（保持 `segment_id = parent_item_id`、原 `match_start`/`match_end`）；
    - 按序逐 chunk 调 `build_provider_request` → `provider.translate` → `validator.validate` → 写 1 条 `ai_call_log`（带脱敏 `chunk_execution: {"parent_item_id", "chunk_index", "chunk_count", "leading_ws", "trailing_ws"}`）与对应 debug archive（如启用）；
    - 若任一 chunk 失败，整批停止并按既有错误分类/重试收口（不产生部分 replacements）；
    - 全部 chunk 成功后，执行 `reassemble_item_chunks` + `validate_reassembled_item`，校验所有 chunk 实际调用 provenance 一致，生成批次级 `TranslationIntegrityEvidence` 写入 `translation_batch_result.json`！
  - 单 item 批且 `mode="preserved_source"`：
    - 零 Provider 调用（不浪费模型额度、不伪造 AI 调用日志）；使用原文直接通过 `validate_reassembled_item` 产出合法 `translation_batch_result.json`（带 `preserved_source_item_ids` 安全标记），在译后 IR metadata / 质量警告记录受控非阻断码 `translation_oversized_item_preserved_source`（允许生成内部草稿提醒人工核对）。
- **单 item 截断自适应拆分（`failure.py`）**：
  - 补齐 `from app.domains.document_jobs import _failure_policy as failure_policy`（修复 L66 既有隐患）；
  - 当 `len(batch.item_ids) == 1` 且 `isinstance(error, TranslationProviderResponseError) and error.suspected_truncation` 且有剩余 attempt 时，允许以 `retryable=True` 重试；下一次 `attempt`（`attempt_count >= 2`）若检测到同批上次失败原因为 `translation_provider_truncated`，自动按 `max_chars // (2 ** (attempt_count - 1))`（保底 `>= 512`）启用内部 chunk 拆分！无需改动任何数据库表或 `batch_tree` 校验。

#### 2.1.3 审计日志、`/review/blocks` 与 `translation_qa` 兼容升级

- **`app/domains/translation/audit.py`**：`record_success` / `record_failure` 新增可选 `chunk_execution: dict[str, Any] | None = None` 与 `table_context_summary: dict[str, Any] | None = None`，作为可选顶层键写入 `ai-call-log/v1`（仅含 ID/序号/计数/原因码，严禁正文）；`ai_debug_archive` 同样附带 `chunk_execution` 元数据。
- **`app/domains/document_jobs/review_content.py::_log_evidence()`（L619-707）**：
  - 对同一 `batch_id + attempt_count` 的日志先分组检测是否包含 `chunk_execution`：
    - 无 `chunk_execution`：100% 沿用现行单日志逐条校验（`redacted_items == batch.item_ids`、`source_sha256`、`restored_sha256`）；
    - 含 `chunk_execution`：核验 `len(batch.item_ids) == 1`、存在完整且无重复的 `chunk_index = 0..K-1`、`parent_item_id == batch.item_ids[0]`、每条日志均 `status == "passed"`，同时读取该叶子 `batch.result_file_id`（`translation_batch_result.json`）并重算 `integrity["source_sha256"]` 与 `integrity["restored_sha256"]` 精确匹配 `source_ir` 与 `target_content_ir`；对 `preserved_source` 零调用批同样通过核验 `translation_batch_result.json` 完成证据闭环；汇总所有 chunk 的 `glossary_trace` 并按 `(unit_id, source_term, match_start, match_end)` 去重投影。
- **`app/domains/document_jobs/translation_qa.py::_read_debug_archive_texts()`（L325-348）**：
  - 检测到 `chunk_execution` 条目时，按 `(parent_item_id, chunk_index)` 排序并以 `leading_ws + text + trailing_ws` 拼接还原完整对照原文/译文，彻底避免被最后一个 chunk 覆盖。

---

### 2.2 R2：表格翻译上下文三态配置与逐表 `best_effort` 回退（P2-06）

1. **配置与装配（`app/core/config.py`, `app/composition/document_pipeline.py`）**：
   - `translation_table_context_mode: Literal["off", "best_effort", "strict"] = "best_effort"`
   - `translation_table_context_enabled: bool | None = None`（兼容旧环境变量：若显式提供且未显式覆盖 `translation_table_context_mode`，`True -> "best_effort"`，`False -> "off"`；新增 `Settings.effective_translation_table_context_mode` 属性作为唯一解析入口）
   - `translation_table_context_max_table_chars: int = Field(default=64_000, ge=1024, le=2_000_000)`
   - `DocumentIRTranslationService.__init__` 接收 `table_context_mode`（继续向后兼容 `table_context_enabled: bool | None` 关键字参数供既有测试零破坏调用！）与 `max_table_context_chars`。
2. **纯表级构建与降级结果（`app/domains/translation/table_context.py`）**：
   - 新增不可变结果模型 `TableContextBuildResult`：
     - `contexts: dict[str, TranslationTableContext | TranslationTableAnnotationContext]`
     - `tables_total: int`、`tables_applied: int`、`tables_fallback: int`
     - `fallback_tables: tuple[tuple[str, str], ...]`（`(table_block_id, reason_code)`）
     - `fallback_reason_counts: dict[str, int]`
   - 受控原因码集合（无自由文本）：
     - `table_context_logical_group_invalid`
     - `table_context_grid_build_failed`
     - `table_context_dom_mapping_mismatch`
     - `table_context_table_budget_exceeded`
     - `table_context_item_budget_exceeded`
   - 逐表构建流程（仅依赖整份 `document_ir` + 固定 `max_table_context_chars`）：
     - `best_effort` 下，表级构建异常（`TableContextMappingError`、`TableBuildError`、`TableHeaderReviewError`、`ValueError`）与单表估算上下文总字符 `> max_table_context_chars` 均仅丢弃该表的全部上下文（单元格 + 表注释同步一致），累加 `tables_fallback` 与 `fallback_reason_counts`；
     - `encode_and_select(..., best_effort: bool)` 中，对每个单元格/表注释若最小上下文骨架自身已超 `max_chars - body_lengths[item_id]`，`best_effort=True` 时仅丢弃该项上下文并记录 `table_context_item_budget_exceeded`，绝不拖垮正文预算；`best_effort=False`（`strict`）保持原 `translation_request_budget_exceeded` 行为！
3. **可观测性与安全白名单**：
   - `PreparedTranslationRequest` 新增 `table_context_summary: dict[str, Any] | None = None`（仅内存/审计使用，不传给 Provider）；
   - `ai-call-log/v1` 顶层可选写入脱敏 `table_context` 摘要（含 `mode`、`context_tables_total`、`context_tables_applied`、`context_tables_fallback`、`attached_item_count`、`truncated_item_count`、`fallback_reason_counts`）；
   - 当 `context_tables_fallback > 0` 时，在 `FIXED_FLAGS`（`render_event_summary.py`）与前端 `format.ts` 注册非阻断警告码 `table_context_unavailable`，并在翻译完成批次事件中透传覆盖率计数。

---

### 2.3 R3：大文档复核直达定位、Review Manifest 与超大表格明细解阻（P1-06）

#### 2.3.1 强身份不可变 `ReviewManifest`（新增 `app/domains/document_jobs/review_manifest.py`）

- **复合缓存键 `ReviewManifestKey`（全量身份强绑定）**：
  - `(job_id, generation, mode, source_ir_file_id, source_ir_sha256, final_ir_file_id, final_ir_sha256, result_file_id, result_sha256, batch_identity_sha256, preview_run_id, preview_revision, preview_attempt, degraded_chain_digest)`
- **有界 LRU 缓存**：
  - 进程内 `OrderedDict` 缓存（默认上限 `MAX_CACHED_MANIFESTS = 16`，带线程锁，单 Manifest 估算内存受控）；
  - 缓存内容（只读不可变）：`review_manifest_sha256`、`snapshot`、`ordered_blocks: tuple[Block, ...]`、`block_index_by_id: dict[str, int]`、`table_to_block_ids: dict[str, tuple[str, ...]]`、`available_source_pages: tuple[int, ...]`、`problem_counts: dict[str, int]`、`read_state`（含已验真的 `source_ir`/`target_content_ir`/`basis`/`mapping_by_id`/`tables_by_block`/`references`/`terms`/`batch_evidence` 等）；
  - **每次请求的安全门禁（零绕过）**：
    1. 每次请求仍先执行 `access.get_job(...)` 权限校验；
    2. 读取当前 `job` 指针与 `observed` 文件元数据拼装 `ReviewManifestKey` 并验证文件未删除/未过期（`live_files` TOCTOU 检查）；
    3. 命中缓存 → 直接复用已验证索引（免去 O(全文) IR 解析、全量 AI 日志校验、全量表格重投影与全量 PNG 读取）；未命中 → 走完整 `_load()` 验证并写入缓存。
- **预览读路径降载（`app/domains/document_jobs/preview_evidence.py`）**：
  - 为 `read_current_preview_evidence(..., verify_page_images: bool = True)` 增加可选布尔参数：
    - `/preview/pages/{n}` 下载与质量发布门禁继续默认 `verify_page_images=True`（逐张校验全部 PNG 字节与 SHA-256）；
    - `/review/blocks`、`/review/blocks/locate`、`/review/blocks/{block_id}` 仅需 `page_mapping` 与预览页数/修订号，传入 `verify_page_images=False`（仍完整校验 `preview_run` 元数据、manifest、`page_mapping` 文件与 `preview.pdf` 元数据绑定，避免翻页时重读 200 张 PNG 二进制！）。

#### 2.3.2 列表增强与新增直达定位端点（`quality_review_router.py`, `review_content.py`, `views/quality_review.py`）

1. **`GET /api/v1/document-jobs/{job_id}/review/blocks`**：
   - 新增可选 query：`table_id: str | None = Query(default=None, max_length=160)`、`q: str | None = Query(default=None, max_length=120)`（与现有 `source_page_index`/`block_type`/`problem`/`severity` 一同计算 `filter_sha256` 写入游标）；
   - `DocumentReviewBlocksResponse` 新增向后兼容可选字段：
     - `available_source_pages: list[int] = Field(default_factory=list, exclude_if=lambda value: not value)`（基于当前文档全部可见块提取的有序去重源页索引，不随 50 条分页切片截断）；
     - `problem_counts: dict[str, int] | None = Field(default=None, exclude_if=lambda value: value is None)`（`{"flagged": ..., "blocker": ..., "warning": ..., "info": ...}`）；
     - `review_manifest_sha256: str | None = Field(default=None, exclude_if=lambda value: value is None)`。
2. **新增 `GET /api/v1/document-jobs/{job_id}/review/blocks/locate`**：
   - Query：`block_id: str | None = None`、`table_id: str | None = None`、`source_page_index: int | None = Query(default=None, ge=0)`、`block_type`、`problem`、`severity`、`q`、`limit: int = Query(default=50, ge=1, le=100)`；
   - 解析顺序：优先按 `block_id` 精确匹配；否则按 `table_id` 匹配该表首块（`table_to_block_ids[table_id][0]`）；否则按 `source_page_index` 匹配该页首块；未找到返回 `404`（受控错误码 `review_block_not_found`）；
   - 计算目标块在当前筛选列表中的下标 `target_idx`，取其所在对齐页窗口 `window_start = (target_idx // limit) * limit`，返回 `DocumentReviewBlockLocateResponse`：
     - `job_id`、`source`、`content_snapshot`、`block`、`index_in_filtered`、`total`、`window_start`、`page_cursor`（指向 `window_start`）、`next_cursor`（指向 `window_start + limit`）、`prev_block_id`、`next_block_id`、`available_source_pages`、`window_items`（目标所在窗口完整块列表，前端一步落地无需二次往返！）。

#### 2.3.3 超大表格明细瘦身防 409 与翻译日志局部降级

1. **`_compact_table_part(table: DocumentQualityTableItemResponse, *, max_part_bytes: int = 256 * 1024)`**：
   - `DocumentQualityTableItemResponse`（`views/quality_review.py`）新增向后兼容可选字段（均为默认省略）：
     - `detail_truncated: bool = Field(default=False, exclude_if=lambda value: not value)`
     - `omitted_output_row_count: int = Field(default=0, exclude_if=lambda value: value == 0)`
     - `omitted_findings_count: int = Field(default=0, exclude_if=lambda value: value == 0)`
   - 在 `review_content.py::_parts()` 产出 `Part(kind="table")` 时：
     - 若原 `table` JSON 字节 `<= 256 KiB`：原样输出，零变化；
     - 若 `> 256 KiB`：
       1. 第一级瘦身：折叠省略 `outputs[*].rows`（保留 `output_table_key`、`anchor_block_id`、`grid_columns`、`row_count`、`fragments`），记录 `omitted_output_row_count` 并置 `detail_truncated = True`；
       2. 第二级瘦身（若仍 `> 256 KiB`，如单表数千条 `value_column_findings`）：保留前 `50` 条 `value_column_findings` / `unresolved_value_columns` 与对应 `value_column_review_bindings`，记录 `omitted_findings_count`，并在 `Part(kind="table")` 后继续通过分片或引导前端按 `GET /quality/tables?table_id=...&include_cell_grid=false&findings_limit=50` 分页读取剩余发现！
     - 彻底杜绝单条 `Part(kind="table")` 超过 `MAX_RESPONSE_BYTES (1 MiB)` 导致 `get_block()` 返回 409！
2. **翻译日志超限局部降级（`review_content.py::_translation()`）**：
   - 在遍历 `ai_call_log_file_ids` 时单独捕获 `_ContentLimit`：仅将 `read.components["translation"]` 置为 `_component("unavailable", "review_content_limit_exceeded")` 并清空 `read.terms` / `read.batch_evidence`，**不再**向上抛出触发 `_load()` 清空 `source_content`/`target_content`/`tables`/`preview`！

---

### 2.4 R4 + R5：服务端过滤、可操作/只读分离统计与前端工作台升级（P2-07 / P2-08 / P1-06 前端）

1. **`GET /api/v1/document-jobs/{job_id}/quality/tables` 与 `GET /quality` 增强**：
   - `quality_review_router.py` 新增可选参数：
     - `actionable: bool = Query(default=False)`
     - `finding_code: str | None = Query(default=None, max_length=120)`
     - `table_id: str | None = Query(default=None, max_length=160)`
     - `include_cell_grid: bool = Query(default=True)`
     - `findings_limit: int | None = Query(default=None, ge=1, le=200)`
     - `findings_cursor: str | None = Query(default=None, max_length=2048)`（与 `table_id` 配合对超大单表发现分页）
   - `TableCursor` 增加可选 `filter_sha256: str | None = Field(default=None, exclude_if=lambda value: value is None)`，当任一过滤参数非默认时绑定游标，无过滤时与旧游标字节一致；
   - `project_table_report()` 与 `DocumentQualityTableReportResponse` 新增向后兼容可选统计：
     - `table_semantics_actionable_findings_count: int = Field(default=0)`（单片段且可生成 `value_column_review_bindings` 的待核定发现去重总数）
     - `table_semantics_readonly_findings_count: int = Field(default=0)`（跨页多片段等只读待复核发现去重总数）
     - 同步在 `DocumentJobQualityResponse`（`GET /quality`）投影 `table_semantics_actionable_findings_count`（可选）。
2. **前端复核工作台与核定抽屉（`frontend/src/features/document-review/`、`DocumentReviewPage.vue`）**：
   - **`frontend/src/api/documentJobs.ts` & `types.ts`**：新增 `locateReviewBlock(...)`、`listQualityTables` 支持 `actionable`/`finding_code`/`table_id`/`include_cell_grid`/`findings_limit`/`findings_cursor`、同步所有新增可选响应字段类型；
   - **`useDocumentReviewSession.ts`**：
     - 初始化与 `watch(() => [route.query.block, route.query.table, route.query.page])`：优先通过 `locateReviewBlock` 定位不在首屏 50 条的目标块/表/页，载入其所在窗口并高亮选中、联动预览；
     - `availableSourcePages` 优先使用后端 `blocksResponse.available_source_pages`（旧后端缺字段时平滑回退从已加载块推导）；
     - `stepBlock(+1)` 触底且 `hasMoreBlocks` 时自动 `await loadMoreBlocks()` 再推进；
     - 核定抽屉改用独立 filtered 查询 `listQualityTables(jobId, { finding_code: "value_column_span_ambiguous", include_cell_grid: false, limit: 100 })` 拉取问题表（不再全量续拉 2000+ 张正常表），支持显式继续加载剩余问题表；切换/打开抽屉片段时按需拉取当前片段 `tableRefObjectUrls`；
     - 暴露 `tableSemanticsActionableFindingsCount` 与 `tableSemanticsReadonlyFindingsCount`（优先读后端 `report`，旧后端缺字段时按已加载 `tables` 推导）。
   - **`DocumentReviewPage.vue`、`ReviewOutlinePane.vue`、`ReviewContentPane.vue`、`TableValueColumnReviewDrawer.vue`**：
     - 顶栏按钮按 `tableSemanticsActionableFindingsCount > 0` vs `=== 0` 分流显示 `进入表格值列核定` 或 `查看表格语义问题（仅只读，N）`；
     - 大纲区新增块/关键字搜索定位输入框与全文档源页下拉直达；
     - 中栏显式处理 `review_content_limit_exceeded` 与 `table.detail_truncated`，展示友好中文提示、表格摘要/参考图与“查看全部发现”分页加载，大列表默认折叠防 DOM 卡顿。

---

## 3. 版本兼容与风险控制矩阵

| 资产 / 接口 | 新件（第三批后） | 旧件 / 历史快照兼容 | 保障机制 |
|---|---|---|---|
| `extract_translation_items` & `TranslationRootPlan` | 逻辑 `item_id` 与树结构零变化 | 100% 兼容 | 超长拆分只发生在单 item 批执行内部，重组后写回原逻辑 `item_id` |
| `translation-integrity/v1` evidence | 字段集合与哈希算法零变化 | 100% 兼容 | 表上下文摘要写 `ai-call-log` 顶层；分片重组后产标准整项 evidence |
| `ai-call-log/v1` | 新增可选 `chunk_execution`、`table_context` | 缺字段走原单日志校验 | `_log_evidence` 按是否含 `chunk_execution` 分派，零破坏历史日志 |
| `GET /quality/tables` & `TableCursor` | 新增可选过滤参数与 `actionable/readonly` 计数 | 无过滤时游标与旧结构一致 | `filter_sha256` 仅在非默认过滤时序列化 |
| `GET /review/blocks` & `/blocks/{id}` | 新增 `available_source_pages`、`/locate`、超大表瘦身 | 常规表原样输出零变化 | 仅单表 Part `> 256 KiB` 才触发摘要折叠；新字段均为可选/省略 |
| 紧急回滚开关 | `TRANSLATION_OVERSIZED_ITEM_POLICY=strict`、`TRANSLATION_TABLE_CONTEXT_MODE=off`、`REVIEW_MANIFEST_CACHE_SIZE=0` | 零迁移 | 零 DDL，环境变量即可即时退回原策略 |
