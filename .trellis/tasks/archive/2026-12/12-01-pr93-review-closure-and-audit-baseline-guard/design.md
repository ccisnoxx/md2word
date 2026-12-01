# PR #93 收口修复技术设计（P1-1 + P1-2 + P2）

## 1. 总体边界与唯一 Owner 划分

| 子项 | 唯一权威 Owner | 涉及文件 |
| --- | --- | --- |
| **P1-1 译后降级复核读取与防篡改核验（后端）** | `app/domains/document_jobs/review_content.py` | `app/domains/document_jobs/review_content.py`、`app/domains/document_jobs/views/quality_review.py`、`docs/api/openapi.json` |
| **P1-1 降级译文与缺失提示展示（前端）** | `frontend/src/features/document-review/ReviewContentPane.vue` | `frontend/src/api/types.ts`、`frontend/src/features/document-review/ReviewContentPane.vue` |
| **P1-2 跨页多片段表不投影核定绑定（后端）** | `app/domains/document_jobs/quality_review_projection.py::_project_value_column_review_bindings` | `app/domains/document_jobs/quality_review_projection.py` |
| **P1-2 跨页多片段表只读态与禁提交（前端）** | `frontend/src/features/document-review/tableValueColumnReview.ts` + `useTableValueColumnReview.ts` | `tableValueColumnReview.ts`、`useTableValueColumnReview.ts`、`TableValueColumnReviewDrawer.vue`、`ReviewContentPane.vue` |
| **P2 巡检基线写保护与原子落盘** | `scripts/dev/run_corpus_audit.py` | `scripts/dev/run_corpus_audit.py` |

---

## 2. P1-1 设计：复核层沿降级链追溯并核验降级前译文 IR

### 2.1 双 IR 职责分离（复核读模型内）

翻译任务发生渲染期对象级降级后，当前代存在两份已登记的 `document_ir` 产物：
- **`read.final_ir`（当前 `job.document_ir_file_id` 指向的降级后 IR）**：权威表达最终 Word 文档的实际渲染结果、表格证据绑定（`missing_notice` / `mixed`）、`PageMapping` 位置与阻塞告警；继续作为 `read.basis`、`snapshot.final_ir_file_id` 与 `tables` / `mapping` / `flags` 的唯一来源。
- **`read.target_content_ir`（沿 `degraded_from_document_ir_file_id` 链追溯并核验通过的降级前根译文 IR）**：
  - 未发生对象级降级时，直接指向 `read.final_ir`（零额外 I/O，零行为变化）。
  - 发生对象级降级时，指向降级前完整译文 IR，用于：
    1. `_translation(read)` 计算 `read.target_units = _units(read.target_content_ir)` 并执行 `set(read.source_units) == set(read.target_units)` 与目标定位一致校验；
    2. `_log_evidence(read, ...)` 按真实回填值重算 `restored_sha256` 并与 AI 调用日志比对（不放松任何密码学完整性检查）；
    3. `_parts(read, block)` 对 `side="target"` 输出降级前译文 `table_text` 分片，使人工复核员能直接对照原文与译文补表。

### 2.2 降级链解析与安全约束（`_resolve_pre_degradation_ir`）

在 `app/domains/document_jobs/review_content.py` 新增常量 `MAX_DEGRADATION_CHAIN_HOPS = 32` 与受控解析函数 `_resolve_pre_degradation_ir(read, final_file)`：

1. **触发条件**：仅当 `is_translation_document_job_mode(read.job.mode)` 且 `read.final_ir is not None` 且 `final_file is not None` 且 `"degraded_from_document_ir_file_id" in final_file.metadata` 时进入追溯。
   - 若键存在但值为 `None`：视为无父链接，不进入追溯；若为非字符串或空字符串：立即抛 `_conflict()`。
2. **多跳链追溯与边界保护**：
   - 从 `current_file = final_file` 出发，维护 `seen = {final_file.id}` 与跳数计数 `hops`：
   - 每一步取 `parent_id = current_file.metadata.get("degraded_from_document_ir_file_id")`：
     - 校验 `isinstance(parent_id, str) and parent_id` 且 `parent_id not in seen`，且 `hops <= MAX_DEGRADATION_CHAIN_HOPS`，否则抛 `_conflict()`；
     - 调用 `parent_file = read.observe(parent_id)`（自动写入 `read.observed`，从而被 `snapshot_id` 摘要与 `read.finish()` TOCTOU 复核覆盖）；
     - 校验 `parent_file` 存在；归属 `(tenant_id, company_id, job_id)` 与当前任务一致（否则抛 `403 review_access_denied`）；
     - 校验 `parent_file.file_type == "document_ir"`、`mime_type == "application/json"`、`status == "uploaded"` 且未过期（并加入 `read.live_files` 接受 `finish()` 过期检查）；
     - 校验同一任务、同一源 PDF、同一代次、同一翻译批次及调用日志：
       - `parent_file.metadata.get("source_file_id", read.job.source_file_id) == read.job.source_file_id`；
       - `parent_file.metadata.get("retry_count") == final_file.metadata.get("retry_count")`；
       - `parent_file.metadata.get("translation") == final_file.metadata.get("translation")`（确保同一 `applied=True`、`source_document_ir_file_id`、`batch_ids`、`ai_call_log_file_ids`）；
     - 若 `parent_file.metadata.get("degraded_from_document_ir_file_id")` 仍存在则继续向上，直到找到无父指针的根译文 IR 文件 `root_file`。
3. **加载根译文 IR**：
   - 通过 `root_ir = read.read_ir(root_file.id, required=True)` 读取并反序列化（自动校验字节上限 `MAX_IR_BYTES`、`MAX_BLOCKS`、块 ID 唯一性、`job_id`/`source_file_id` 一致性，若存储不可读则失败关闭）；
   - 同时核对 `root_ir.metadata.translation_item_scope == read.source_ir.metadata.translation_item_scope`、`translation_items_applied` 与 `validate_ledger_source_identity(read.source_ir, root_ir)`。

### 2.3 严格白名单差异核验（`_verify_object_degradation_diff`）

对 `(pre_ir, final_ir)` 执行白名单结构核验，返回本次由对象级降级清空 `html` 的表块集合 `degraded_table_block_ids: set[str]`，任何越权差异均抛 `_conflict()`（HTTP 409）：

1. **页面与块序列不变**：
   - `pre_ir.pages == final_ir.pages`（翻译模式不允许整页栅格降级）；
   - `len(pre_ir.blocks) == len(final_ir.blocks)` 且 `[b.id for b in pre_ir.blocks] == [b.id for b in final_ir.blocks]`。
2. **逐块严格比对**：
   - 若 `pre_block.model_dump(mode="python") == final_block.model_dump(mode="python")`：未变更，通过；
   - 若 `pre_block.type == "table"` 且 `pre_block.html is not None` 且 `final_block.html is None` 且 `final_block.metadata.get("missing_asset_notice") is True`：
     - 必须满足 `pre_block.model_copy(update={"html": None, "metadata": {**pre_block.metadata, "missing_asset_notice": True}}).model_dump(mode="python") == final_block.model_dump(mode="python")`（证明 `captions`、`footnotes`、`layout`、`annotation_ledger`、`order`、`page_index` 等零篡改）；
     - 记入 `degraded_table_block_ids`；
   - 若 `pre_block.type == "image"` 且 `pre_block.asset_ref is not None` 且 `final_block.asset_ref is None` 且 `final_block.metadata.get("missing_asset_notice") is True`：
     - 必须满足 `pre_block.model_copy(update={"asset_ref": None, "metadata": {**pre_block.metadata, "missing_asset_notice": True}}).model_dump(mode="python") == final_block.model_dump(mode="python")`；
     - 记入 `degraded_image_block_ids`；
   - 其他任何块变更：立即抛 `_conflict()`。
   - 若 `not (degraded_table_block_ids or degraded_image_block_ids)`：立即抛 `_conflict()`（防止空壳或伪造降级链）。
3. **逻辑表组与依赖空续片闭包**：
   - 在 `pre_ir.metadata.logical_table_groups` 中找出所有 `fragment.block_id in degraded_table_block_ids or fragment.render_owner_block_id in degraded_table_block_ids` 的片段 ID 集合 `degraded_fids`，并做一层 `upstream_coverage.primary_fragment_id in degraded_fids` 的闭包扩充（与 `render_execution.py:104-113` 严格对应）。
   - `logical_table_groups` 数量、组 ID、`continuation_relations`、`diagnostics` 与各组片段序列必须一致：
     - 非 `degraded_fids` 片段必须全字段一致；
     - `degraded_fids` 片段只允许 `value_column_review` 变为 `None`、`upstream_coverage` 变为 `None`、`structure_recovery` 保持原预存空续片原因或变为 `"render_failed"`，其余字段（含 `raw_html`、`source_span`、`header_review`、`repeated_header_hint`）必须一致。
4. **登记账本与占位清理核验**：
   - `missing_asset_notices`（按 `block_id` 建映射）：
     - `pre_ir` 原有 notice 必须原样保留（允许 `owner_block` 此前已因空续片存在非 `"render_failed"` 的 `MissingAssetNotice`，对应 `render_execution.py:150` 去重逻辑）；
     - 每个 `block_id in degraded_table_block_ids` 必须在 `final_ir.metadata.missing_asset_notices` 中存在 `object_kind == "table"` 的记录（若为新增记录，必须 `reason == "render_failed"`；若为既有空续片 owner 记录，则该块对应片段必须在 `table_structure_reviews` 中具有 `reason == "render_failed", preserved_as == "missing_notice"`）；
     - 每个 `block_id in degraded_image_block_ids` 必须新增 `object_kind == "image", reason == "render_failed"` 记录；
     - 不允许出现针对 `degraded_table_block_ids | degraded_image_block_ids` 之外的新增或删除。
   - `table_structure_reviews`（按 `source_pointer` 建映射）：非 `degraded_fids` 指针的记录必须全等；新增或更新的记录必须属于 `degraded_fids` 且 `reason == "render_failed"`、`preserved_as == "missing_notice"`。
   - `pdf_value_column_unresolved`：必须是 `pre_ir` 的有序子集，且被移除项的 `fragment_id` 均属于 `degraded_fids`。
   - `table_placeholders`、`table_placeholders_version` 与 `assets`：
     - 仅允许移除 `fragment_id in degraded_fids or owner_block_id in degraded_table_block_ids` 的占位绑定；
     - `table_placeholders_version` 要么与 `pre_ir` 一致，要么在 `final_ir.metadata.table_placeholders` 为空时变为 `None`；
     - `assets` 仅允许移除不再被剩余占位绑定的 `table-placeholder:*` 资产，其余资产顺序与内容全等。
   - **其余所有 `DocumentIRMetadata` 字段**（排除上述 6 个白名单键）：必须严格全等，否则抛 `_conflict()`。

### 2.4 API 视图与前端提示接线（向后兼容，非降级零变化）

1. **后端 DTO（`app/domains/document_jobs/views/quality_review.py`）**：
   - `DocumentReviewContentSnapshotResponse` 新增可选字段：
     ```python
     degraded_target_source_ir_file_id: QualityId | None = Field(
         default=None, exclude_if=lambda value: value is None,
     )
     ```
     仅当复核层追溯并采用了降级前根译文 IR 时输出其 `file_id`。
   - `DocumentReviewBlockItemResponse` 新增可选字段：
     ```python
     render_degradation: Literal["missing_notice"] | None = Field(
         default=None, exclude_if=lambda value: value is None,
     )
     ```
     在 `_block(read, block)` 中：若 `block.id` 在当前 `read.basis`（最终 IR）上处于对象级 `missing_notice` 降级态（`block.metadata.get("missing_asset_notice") is True`、且存在对应 `MissingAssetNotice`，且表块 `html is None` 或图块 `asset_ref is None`），输出 `"missing_notice"`；正常块省略该字段。
   - `private_identity`（用于生成 `snapshot_id`）纳入 `degraded_target_source_ir_file_id` 与 `sorted(read.degraded_target_block_ids)`，确保游标翻页与详情快照绑定一致。
2. **前端提示（`frontend/src/api/types.ts` & `ReviewContentPane.vue`）**：
   - 同步 `DocumentReviewContentSnapshotResponse.degraded_target_source_ir_file_id` 与 `DocumentReviewBlockItemResponse.render_degradation`。
   - 在 `ReviewContentPane.vue` 中计算：
     - `isSelectedBlockMissingNotice = selectedBlock?.render_degradation === "missing_notice"`；
     - `isDegradedTranslationTableBlock = isTranslationJob && selectedBlock?.block_type === "table" && isSelectedBlockMissingNotice && Boolean(blockDetail?.content_snapshot.degraded_target_source_ir_file_id)`。
   - 在正文对比区顶部：
     - 当 `isDegradedTranslationTableBlock` 为真时，展示醒目 `el-alert`（`type="warning"`）：
       > 该表格块在 Word 渲染阶段失败，Word 中已降级为可见缺失提示（未写入原生表格，阻断正式发布）；下方译文取自降级前已核验译文 IR，仍可对照复核并用于人工补表。
     - 当 `isSelectedBlockMissingNotice && !isDegradedTranslationTableBlock`（如直转降级或跨页 `mixed` 表格中的坏片段）时，同样展示缺失提示横幅，补齐原仅判断 `tableItem.render_state === "missing_notice"` 时遗漏 `mixed` 坏片段的缺口。
   - 在 `table_text` 对比列标题处：若 `isDegradedTranslationTableBlock && pair.kind === "table_text"`，右侧标签显示 `降级前译文（Word 未写入）`，避免误解为已写入 Word 的最终表格。

---

## 3. P1-2 设计：跨页多片段逻辑表参数值列核定短期安全收敛

### 3.1 后端投影收口（`quality_review_projection.py`）

- 在 `app/domains/document_jobs/quality_review_projection.py::_project_value_column_review_bindings` 中读取 `fragments = list(_field(validation, "fragments"))` 后立即校验：
  ```python
  if len(fragments) != 1:
      return None
  ```
- **权威性说明**：
  - `validation.fragments` 与 `LogicalTableGroup.fragments` 一一对应（`validator.py` 始终将整组 `fragments` 写入 `TableValidationReport`）；
  - 与 `resolve_table_value_column_review`（`table_value_column_review.py:263`）和 `validate_logical_table_groups`（`logical_table_group.py:564`）的 `len(group.fragments) != 1` 限制完全对齐；
  - `value_column_findings`、`unresolved_value_columns`、`source_spans` 以及整份报告级 `table_semantics_confirmation_required` / `table_semantics_findings_count` 均保持不变，确保审核员依然被准确告知存在跨页参数列歧义并须在批准前知情确认或在 Word 中人工修改。

### 3.2 前端只读态、导入拒绝与混合文档支持

1. **只读识别判定（`frontend/src/features/document-review/tableValueColumnReview.ts`）**：
   - 在 `TableValueFragmentDraft` 增加：
     ```ts
     sourceSpanCount: number;
     readOnlyReason: "multifragment_unsupported" | null;
     ```
   - 在 `buildInitialFragmentDrafts` 中：
     - 计算 `sourceSpanCount = table.source_spans?.length ?? 0`；
     - 当 `sourceSpanCount > 1 && !binding` 时，置 `readOnlyReason = "multifragment_unsupported"`（采用 `&& !binding` 可平滑兼容未来完整支持跨页核定时后端返回 binding 的演进，而不会误拦已绑定片段；同时不破坏现有 `source_spans: []` 的单片段未绑定单测）。
     - 对于 `readOnlyReason !== null` 的片段：所有生成的 `corrections` 默认 `enabled: false`（禁止被自动纳入提交）。
2. **提交校验与载荷构建（`validateAndBuildTableValueReviews`）**：
   - 遍历 `fragments` 时：
     - 若某片段 `readOnlyReason !== null`：
       - 若其任一 correction 被意外设为 `enabled: true`，记录明确校验错误（“该片段属于跨页多片段逻辑表，当前不支持自动重放核定”），绝不写入 `reviews`；
       - 若全部为未勾选，直接跳过，不对其校验 SHA256 / `json_pointer`，从而**不阻断同文档中其他单片段表的正常提交**。
     - 若全部待核定片段均不可编辑（`fragments.length > 0 && fragments.every((f) => f.readOnlyReason !== null)`）：
       - 返回 `{ valid: false, errors: ["当前待核定问题均位于跨页多片段逻辑表，暂不支持自动重放核定，请在生成的 Word 中人工修改。"], reviews: [] }`。
3. **JSON 导入原子拒绝（`applyProvenanceJsonToDrafts`）**：
   - 匹配到目标片段 `target` 后立即判断 `if (target.readOnlyReason !== null)`：直接整批原子拒绝并提示“第 N 项导入记录指向跨页多片段逻辑表片段（`fragmentId`），当前不支持自动重放核定，请在生成的 Word 中人工修改”。
4. **控制器与抽屉 UI（`useTableValueColumnReview.ts`、`TableValueColumnReviewDrawer.vue`、`ReviewContentPane.vue`）**：
   - `useTableValueColumnReview` 暴露 `hasEditableFragments = computed(() => fragments.value.some((f) => f.readOnlyReason === null))`，`hydrateSourcePdfSha256` 仅检查可编辑片段。
   - `TableValueColumnReviewDrawer.vue`：
     - 片段切换按钮为只读片段展示 `（只读）` 标识；
     - 选中只读片段时：
       - 顶部展示 `el-alert`（`type="warning"`）：“该问题位于跨页多片段逻辑表（共 N 个片段），当前不支持自动重放核定，请在生成的 Word 中人工修改。”
       - 仍保留上方原始表格参考图缩放/平移与下方问题清单只读浏览，便于对照排查；
       - 禁用复选框、候选列快捷按钮及全部格/列/哈希输入；隐藏或禁用来源指纹编辑与 JSON 导入框；
     - 当 `!controller.hasEditableFragments.value` 时，禁用核定原因输入框与“提交核定并重算新一代”按钮，避免误导用户以为补齐字段就能提交。
   - `ReviewContentPane.vue`：在表格语义发现与未解析值列区块中，若 `(tableItem.source_spans?.length ?? 0) > 1 && !(tableItem.value_column_review_bindings?.length)`，显示一行清晰说明提示该表为跨页逻辑表、请于生成的 Word 中人工修改。

---

## 4. P2 设计：`scripts/dev/run_corpus_audit.py` 基线写入保护与原子替换

### 4.1 统一门禁判定与基线写入策略

1. **新增 CLI 参数**：
   - `--force-write-failing-baseline`（`action="store_true"`）：显式允许在严格验收/回归门禁未通过时仍覆盖写入 `--write-baseline` 目标文件；若未同时提供 `--write-baseline`，`main()` 立即返回退出码 `1` 并输出错误提示。
2. **单一门禁求值（消除 `run_corpus_audit` 与 `main` 重复计算）**：
   - 在 `run_corpus_audit(...)` 新增参数 `force_write_failing_baseline: bool = False`；
   - 定义有效门禁标志：
     - `effective_strict = bool(strict or (write_baseline_path is not None))`（`--write-baseline` 隐式开启严格验收：禁止零样本、禁止 `persisted_failed > 0`，配合 `--baseline` 时同时禁止空交集、缺基线样本与指标退化）；
     - `gate_enabled = bool(effective_strict or fail_on_regression)`；
     - 仅在 `run_corpus_audit` 内统一调用一次 `evaluate_audit_gate(...)` 并将 `gate_failures`（`list[dict[str, Any]]`）同时写入 `summary_payload`（保持 `run_corpus_audit` 返回值三元组 `(summary, diff, report_md)` 向后兼容，并在 `summary_payload` 持久化到 `summary.json`；或另提供内部元数据字段/由 `main()` 读取同一规则：为保证外部直接调用 `run_corpus_audit(...)` 的兼容性，保留原 3 元组签名不变，并在 `main()` 中以完全相同的 `effective_strict = bool(args.strict or args.write_baseline)` 调用 `evaluate_audit_gate`）。
3. **基线写保护决策表**：

| `write_baseline_path` | `gate_failures` | `force_write_failing_baseline` | 是否写入基线 | `main()` 退出码 |
| --- | --- | --- | --- | --- |
| `None` | 任意 | `False` | 否 | 未开严格/回归门禁 `0`；否则有失败 `2` / 无失败 `0` |
| 指定路径 | 空（PASS） | 任意 | **是（原子替换）** | `0` |
| 指定路径 | 非空（FAIL） | `False`（默认） | **否（保护原基线不动）** | `2` |
| 指定路径 | 非空（FAIL） | `True`（显式强制） | **是（原子替换，并显式告警）** | `2` |

4. **产物与日志明确标注**：
   - 在 `summary.json` 中（当指定 `write_baseline_path` 时）增加可观测字段：`baseline_write: {"status": "written" | "skipped_gate_failed" | "forced_on_gate_failure"}`（不含本机绝对路径，遵守既有脱敏红线）；
   - 在 `report.md` 的“## 4. 严格验收门禁”小节中明确说明：
     - 若跳过写入：`基线写入：已跳过（严格门禁未通过，原基线文件未修改；如确需保存失败基线请显式传入 --force-write-failing-baseline）`；
     - 若强制写入：`基线写入：已按 --force-write-failing-baseline 强制覆写（注意：本次门禁未通过）`；
   - `main()` 在跳过基线写入时于 stderr 同步打印明确中文提示。

### 4.2 原子写入实现（`_atomic_write_text`）

```python
def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
```

确保写盘中断、磁盘异常或并发读取不会留下截断或损坏的 `baseline.json`。

---

## 5. 兼容、风险与回退边界

- **向后兼容**：
  - `DocumentReviewContentSnapshotResponse` 与 `DocumentReviewBlockItemResponse` 的新字段均带 `default=None` 与 `exclude_if=lambda value: value is None`，正常未降级任务的 JSON 序列化零变化；
  - 单片段原生表的 `value_column_review_bindings` 投影与单片段前端核定流程保持 100% 不变；
  - `run_corpus_audit.py` 未传 `--write-baseline`、`--strict`、`--fail-on-regression` 时退出码与输出完全向后兼容，`run_corpus_audit()` 返回签名保持 `(summary, diff, report_md)` 三元组不变。
- **风险与约束**：
  - P1-1 若降级前译文 IR 已被清理/过期，复核接口会失败关闭（409）而非伪造空译文，这与现有产物过期语义一致；
  - P1-2 为短期收敛方案，跨页多片段表的参数值列歧义需人工在 Word 中修改，不阻塞审批知情确认；
  - 无数据库迁移、无环境变量变更、无新依赖、无 CI 门禁变更；P1-1、P1-2、P2 三个子项相互解耦，可按阶段独立验证与回退。
