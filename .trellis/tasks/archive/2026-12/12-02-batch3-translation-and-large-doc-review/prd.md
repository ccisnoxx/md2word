# 第三批 PRD：翻译超长单元拆分、表格上下文回退与大文档复核可用性（P1-05 / P1-06 / P2-06 / P2-07 / P2-08）

## 1. 背景与目标

前两批稳定化已收口产品契约、失败边界与 Word 原生排版质量（严格单栏、可恢复异常白名单、两阶段预检、代次配额拆分、宽表横向单栏节、表格策略冻结、长图注解耦、图片双层预算、失败表可编辑转录）。当前阻断用户完成大文档端到端翻译与人工复核的剩余 P1/P2 痛点集中在两类链路：

1. **翻译链路脆性（P1-05、P2-06）**：
   - 单个超长正文段落或长表格 HTML 单元格一旦编码后超出单次请求字符预算（`max_chars_per_request`），`build_translation_plan()` 直接抛出 `translation_request_budget_exceeded` 导致整份任务失败；单 item 批在 Provider 截断时也因 `len(batch.item_ids) == 1` 无法继续细分；
   - 开启表格翻译上下文后，单张异常/超宽表的上下文映射或超限会直接抛出 `translation_table_context_unmapped` / `translation_request_budget_exceeded` 拖垮整份文档，缺少逐表 `best_effort` 回退与覆盖率可观测性。
2. **大文档人工复核不可达、超限与误导（P1-06、P2-07、P2-08）**：
   - URL 深链接（`?block=<id>`）仅在首屏已加载的 50 个块内查找，命中后续游标块时静默退回第 1 块；源页筛选下拉框仅来自已加载块，后段页码无法直接选择；前后块导航到末尾不会自动续拉；每次翻页/切块都在后端重复读取并校验全量 IR、全量 AI 日志与全部预览 PNG；
   - `/review/blocks/{block_id}` 将整张大表的全量单元格网格塞入单个 `Part(kind="table")`，极易撞 `MAX_RESPONSE_BYTES = 1 MiB` 返回 `409 review_content_limit_exceeded`，导致越复杂的大表越打不开明细；同时全量 `ai_call_log` 累计超 `64 MiB` 会直接拖垮整篇文档的源/译文对照与预览；
   - 人工核定模式进入抽屉前顺序续拉全量 `/quality/tables`（最多 20 轮 × 100 条 ≈ 2000 张表），超限时直接阻断进入核定抽屉，且缺少服务端按待核定问题过滤；同时抽屉未按需拉取后段表格参考图；
   - 当文档全部表格数值列语义问题均来自不可在线重放的跨页多片段表时，顶栏按钮仍显示“表格值列核定模式”，点进后却没有任何可提交项。

本批目标：**在严守翻译技术完整性（TR-403）、来源项账本、`source_units == target_units`、权限隔离与零数据库 DDL 迁移红线的前提下，彻底打通超长单元翻译、表格上下文稳健回退以及百页/千表级大文档的可达、快速、无误导人工复核闭环。**

---

## 2. 需用户确认的 2 项策略点

1. **策略点 1（P1-05 不可安全拆分的单个极端超长受保护单元处理）**：
   - 可在安全边界（换行 → 句末 → 标点 → 空白 → 纯自然语言字符，绝不劈裂公式/技术 token）拆分的超长单元，统一内部拆片翻译并经整项级完整性复核无损重组。
   - 若遇到**单个受保护公式/巨型不可拆技术 token 本身编码后仍超出单次请求预算**（物理上无自然语言切点）：
     - **默认建议**：引入配置 `translation_oversized_item_policy: Literal["split_or_preserve", "strict"] = "split_or_preserve"`——默认对确实无法安全拆分的单条超限单元原样保留原文，并登记受控质量警告 `translation_oversized_item_preserved_source` 提醒人工复核（不拖垮整份文档）；显式切为 `"strict"` 时保留原 `translation_request_budget_exceeded` 失败关闭（供严格验收测试使用）。
     - **备选方案**：无论是否可拆，遇到单个超限不可拆 token 一律抛出 `translation_request_budget_exceeded` 失败关闭。
2. **策略点 2（P2-06 表格翻译上下文默认策略）**：
   - **默认建议**：新增三态配置 `TRANSLATION_TABLE_CONTEXT_MODE`（`off` / `best_effort` / `strict`），默认设为 **`best_effort`**（兼容旧布尔环境变量 `TRANSLATION_TABLE_CONTEXT_ENABLED`：显式设 `false` 映射 `off`、`true` 映射 `best_effort`）；单表映射失败或超表级/单格上下文预算时仅跳过该表/该项上下文，记录非阻断警告 `table_context_unavailable` 与覆盖率计数，不阻断整份翻译。
   - **备选方案**：默认保持 `off`，仅在运维显式配置 `TRANSLATION_TABLE_CONTEXT_MODE=best_effort` 时启用。

---

## 3. 范围与需求明细

### R1：超长翻译单元内部安全拆分与审计聚合（P1-05）

1. **保持外部逻辑单元与树/账本零漂移**：
   - `extract_translation_items(document_ir)`、`TranslationRootPlan.item_ids`、`batch.item_ids`、`source_item_ledger`、`/review/blocks` 的 `source_units`/`target_units` 仍以原逻辑 `item_id` 为唯一真相，不依赖运行时预算动态变更逻辑 ID。
2. **确定性安全分片器（`app/domains/translation/item_splitter.py`）**：
   - 基于 `ProtectedTokenCodec` 跨度与共享数学扫描 `scan_math_spans(..., standalone_footnote_markers=True)` 构造不可分割原子区间，绝不在公式、数字/单位、型号、占位符内部切分；
   - 按优先级 `换行 → 句子边界 → 标点边界 → 空白边界 → 纯自然语言字符边界` 将单条超预算文本（正文段落、列表项、HTML 单元格文本节点、题注/附注）拆分为有序 `TranslationItemChunk`（记录 `parent_item_id`、`segment_index`、`segment_count`、`leading_ws`、`text`、`trailing_ws`），每片编码后严格满足 `<= effective_chunk_max_chars` 且 `chunk.text.strip()` 非空；
   - 受单单元最大分片数硬上限保护（`translation_max_chunks_per_item`，默认 `32`，与整代调用预算联动防失控）；
   - 单 item 批在建计划阶段不再因编码超单次预算直接失败，而是单独成批执行内部逐片翻译；同时若单个长 item 在 Provider 侧触发 `suspected_truncation`（`finish_reason="length"`），允许在重试时按更小 chunk 预算自适应细分后重试。
3. **无损拼接、双层完整性认证与审计/复核闭环**：
   - 各 chunk 独立 `encode` / `validate` / `decode` 完成后，按原序与原前后空白无损拼接回完整逻辑 `item_id` 译文；
   - 拼接后对完整 `(source_item, restored_item)` 执行**整项级完整性复核**（验证逐项技术 token inventory 与未拆原文 100% 一致，防止拼接边界意外引入或改变技术值），产出绑定的批次 `TranslationIntegrityEvidence` 写入 `translation_batch_result.json`；
   - 术语匹配在完整原 `item.text` 上执行并投影到各 chunk 的 glossary，保留原始 `segment_id = parent_item_id` 与真实字符偏移；
   - 每次真实 Provider chunk 调用独立记录 1 条 `ai_call_log`（携带可选脱敏 `chunk_execution` 元数据），同步升级 `review_content.py::_log_evidence` 与 `translation_qa.py::_read_debug_archive_texts` 支持同一 `batch_id + attempt` 下分片调用日志与调试归档的完整聚合校验；
   - 无法安全拆分的极端不可拆单元按 `translation_oversized_item_policy` 处理（默认原样保留原文并登记受控警告 `translation_oversized_item_preserved_source`）；顺带补齐 `translation_execution/failure.py:66` 缺失的 `_failure_policy` 导入隐患。

### R2：表格翻译上下文三态策略与逐表 `best_effort` 回退（P2-06）

1. **配置三态化与向后兼容**：
   - `Settings` 新增 `translation_table_context_mode: Literal["off", "best_effort", "strict"] = "best_effort"` 与单表上下文字符上限 `translation_table_context_max_table_chars: int = 64_000`；向后兼容既有 `translation_table_context_enabled`（布尔显式覆盖）。
2. **计划与执行完全同构的逐表回退**：
   - `TableContextBuilder.build()` 仅依赖整份 `document_ir` 与固定预算阈值做表级判定（绝不依赖局部 `batch_items` 切片，确保计划期与执行期 100% 确定性一致）：
     - `off`：不构建任何表格上下文；
     - `strict`：保留原单表映射错误/预算超限即失败关闭行为；
     - `best_effort`：单表触发网格构建、表头复核、DOM↔Grid 映射不一致或整表上下文超 `max_table_context_chars` 时，仅跳过该表上下文、该表退回普通 HTML 文本节点翻译，同批及其他表继续正常享受上下文；单格/表注释最小上下文骨架自身超出剩余 `max_chars` 时跳过该项上下文，不拖垮正文。
3. **可观测覆盖率与非阻断警告**：
   - `TableContextBuildResult` 汇总脱敏覆盖率指标：`context_tables_total`、`context_tables_applied`、`context_tables_fallback`、`fallback_reason_counts`（固定原因码，不含 HTML 或正文）；
   - 不修改 `TranslationIntegrityEvidence` 结构；将脱敏覆盖摘要写入 `ai-call-log/v1` 顶层 `table_context` 字段与批次事件，并在存在表回退时记录非阻断受控警告码 `table_context_unavailable`（不阻断发布）。

### R3：大文档复核可达性、Review Manifest 索引与超大表格明细解阻（P1-06）

1. **直接定位与文档级源页/问题统计**：
   - `GET /api/v1/document-jobs/{job_id}/review/blocks` 响应新增向后兼容可选字段 `available_source_pages: list[int]` 与 `problem_counts`，并新增可选过滤参数 `table_id` 与 `q`（纳入游标 `filter_sha256` 强绑定）；
   - 新增 `GET /api/v1/document-jobs/{job_id}/review/blocks/locate`（接收 `block_id` / `table_id` / `source_page_index` + 同组筛选参数），直接返回命中块、在当前筛选集合中的序号、目标所在分页窗口的 `page_cursor` / `window_items` / `next_cursor`、`prev_block_id`、`next_block_id` 与 `available_source_pages`。
2. **不可变强绑定 Review Manifest 缓存与预览读路径降载**：
   - 引入进程内有界不可变 `ReviewManifest`（`app/domains/document_jobs/review_manifest.py`），以强身份复合键（`job_id`、代次、IR/结果文件 ID 与 SHA-256、降级链哈希、批次身份哈希、预览运行 ID 与修订号）缓存已验证的 `block_index`、`available_source_pages`、`problem_facets`、块列表投影与表格索引；每次请求仍执行轻量权限校验与 `live_files` 状态/过期/TOCTOU 复核，任何文件变更即时失效；
   - 优化 `/review/blocks` 与 `/review/blocks/{block_id}` 的预览证据读取路径：对同一已认证预览运行仅认证 manifest/mapping 与元数据，不在每次翻块/翻页时重读并哈希全部 100–200 张预览 PNG 二进制（PNG 完整字节仍由 `/preview/pages/{n}` 与发布质量门禁强校验）。
3. **解除超大表格明细 409 与翻译日志超限连带失效**：
   - `/review/blocks/{block_id}` 对超单 Part 安全预算（默认 `256 KiB`）的 `Part(kind="table")` 自动执行轻量摘要投影：省略/截断巨型 `outputs[*].rows[*].cells` 网格与超多发现列表，保留结构摘要（`source_grid`、表头行、合并计数、`flags`、`render_state`、`status`）、首批关键发现与参考图，并附向后兼容可选字段 `detail_truncated`、`omitted_output_row_count`、`omitted_findings_count`（同时支持通过 `GET /quality/tables?table_id=...&include_cell_grid=false` 与发现分页继续查看完整发现）；
   - `review_content.py::_translation()` 中 `ai_call_log` 累计超过 `MAX_LOG_TOTAL_BYTES`（64 MiB）时，仅将 `translation` 批次日志组件局部降级为 `unavailable / review_content_limit_exceeded`，不再清空 `source_content`/`target_content`/`tables`/`preview`。
4. **前端大文档复核体验**：
   - 深链接（`?block=` / `?table=` / `?page=`）未命中首屏已加载块时，自动调用 `/review/blocks/locate` 载入目标块所在窗口并高亮选中、联动预览，并响应同页路由 query 变化；
   - 源页下拉框直接绑定后端 `available_source_pages` 覆盖全文档页码，新增块/关键字快速定位与页码直达；`J/K` 及“下一块”导航到达已加载末尾且 `hasMoreBlocks` 时自动续拉下一页；
   - 显式识别 `review_content_limit_exceeded` 给出中文引导与降级操作；对超大表格 `contentPairs` / `value_column_findings` / `unresolved_value_columns` 增加默认折叠/分页渲染。

### R4：人工核定模式服务端过滤与按需参考图（P2-07）

1. **后端 `GET /api/v1/document-jobs/{job_id}/quality/tables` 增强**：
   - 新增向后兼容可选查询参数：`actionable: bool = False`、`finding_code: str | None = None`、`table_id: str | None = None`、`include_cell_grid: bool = True`、`findings_limit: int | None`、`findings_cursor: str | None`；
   - 过滤参数纳入 `TableCursor.filter_sha256`（默认无过滤时省略以保持历史游标 100% 兼容）；`report` 始终保持整份报告级权威统计。
2. **前端人工核定抽屉改造**：
   - 打开核定抽屉时直接通过服务端过滤接口（`finding_code=value_column_span_ambiguous&include_cell_grid=false`）独立拉取真正有数值列语义问题的表格，彻底解除“最多自动加载约 2000 张全量表即阻断”限制；
   - 存在更多分页问题表时提供显式“继续加载剩余问题表”交互而非静默报错阻断；打开抽屉或切换片段时按需拉取当前片段参考截图（修复未曾点选后段块时参考图缺失问题）。

### R5：可操作与只读表格语义问题分离统计与入口文案分流（P2-08）

1. **后端报告统计增强**：
   - 在 `DocumentQualityTableReportResponse` 与 `DocumentJobQualityResponse`（`GET /quality`）新增向后兼容可选整份报告级字段：
     - `table_semantics_actionable_findings_count: int = 0`（具备合法可提交 `value_column_review_bindings` 的单片段表待核定发现数）；
     - `table_semantics_readonly_findings_count: int = 0`（跨页多片段等只读待复核发现数）；
   - 保留既有 `table_semantics_findings_count` 与 `table_semantics_confirmation_required` 合同不变。
2. **前端入口按钮精准分流**：
   - `DocumentReviewPage.vue` 依据 `tableSemanticsActionableFindingsCount`（兼容旧响应缺字段时按已加载 `tables` 回退计算）：
     - `> 0`：展示可编辑入口 `进入表格值列核定 (可核定 M)`（或同时提示只读数）；
     - `== 0` 且 `tableSemanticsFindingsCount > 0`（全部为跨页多片段只读问题）：按钮切换为只读语义 `查看表格语义问题（仅只读，N）`（非主操作/只读样式），点开后直接呈现只读问题清单与参考图，不误导用户进入“值列核定模式”。

---

## 4. 验收标准

- [ ] **AC1 → R1（P1-05 超长翻译单元安全拆分）**：
  - 构造超过 `max_chars` 的超长正文段落与超长 HTML 表格单元格（内含公式、电压/电流单位、型号、占位符），在同步与 eager Worker 翻译模式下自动内部安全拆分并无损重组回填，技术 token / 公式 100% 保留、HTML DOM 骨架不变、通过 `TranslationIntegrityValidator`、`source_item_ledger`、`/review/blocks`（200 OK 且可追溯分片日志）与 `translation_qa` 校验；
  - 单 item 批在模拟 `finish_reason="length"` 截断时自动缩小 chunk 预算重试成功；
  - 无法安全拆分的单个超限受保护单元在默认 `split_or_preserve` 下原样保留原文并记录 `translation_oversized_item_preserved_source` warning，在 `strict` 模式下仍按 `translation_request_budget_exceeded` 失败关闭；
  - 既有翻译完整性、批次树与账本回归测试全部通过。
- [ ] **AC2 → R2（P2-06 表格翻译上下文三态与逐表回退）**：
  - `best_effort` 模式下，同一文档中含“正常表 + DOM 映射异常表 + 超表级上下文预算大表 + 最小骨架超剩余预算格”时，异常/超限表自动回退普通文本节点翻译、正常表继续携带上下文，整份翻译成功，`ai_call_log` 与事件记录 `context_tables_total / applied / fallback` 与 `table_context_unavailable`，`TranslationIntegrityEvidence` 结构零漂移；
  - `strict` 模式下继续对映射异常/超限失败关闭；`off` 模式下零表上下文注入；旧 `TRANSLATION_TABLE_CONTEXT_ENABLED` 环境变量平滑兼容；
  - 跨批大表在计划期与执行期回退决策 100% 一致，不触发 `translation_batch_tree_invalid`。
- [ ] **AC3 → R3（P1-06 大文档复核可达性、Manifest 与超大表解阻）**：
  - >150 块大文档：访问 `?block=<第120块>` 直接定位并选中目标块，不退回第 1 块；源页筛选下拉框首屏即可选择全文档任意源页；按 `J` / “下一块”跨游标页边界自动续拉下一页；
  - 连续翻页/切块命中强身份绑定 `ReviewManifest`，文件指针或 SHA-256 变化后缓存立即失效，且跨租户/过期文件仍严格返回 `403`/`409`；
  - 构造序列化体积 >1 MiB 的超大表格（大量行列单元格与数百条发现）：`/review/blocks/{block_id}` 返回 `200`（不再 `409 review_content_limit_exceeded`），完整返回表格摘要、首批发现、截断标志与参考图，且可通过 `/quality/tables?table_id=...` 查看完整发现；
  - 模拟 `ai_call_log` 累计超 `MAX_LOG_TOTAL_BYTES` 时，`/review/blocks` 局部降级 `translation` 组件但仍保留原文/译文块、表格与预览可用。
- [ ] **AC4 → R4（P2-07 服务端过滤与 2000+ 表突破）**：
  - 构造 >2200 张表且第 2150 张表含 `value_column_span_ambiguous` 发现的文档：`/quality/tables?finding_code=value_column_span_ambiguous&include_cell_grid=false` 单页精准命中该表；前端打开人工核定抽屉不再受 2000 表上限阻断，可直接核定并按需加载该表参考图。
- [ ] **AC5 → R5（P2-08 可操作与只读语义问题分流）**：
  - 全部待核定问题均来自跨页多片段表时，`report.table_semantics_findings_count > 0` 且 `table_semantics_actionable_findings_count == 0`、`table_semantics_readonly_findings_count == N`，前端按钮文案切换为“查看表格语义问题（仅只读，N）”；存在可提交单片段表时按钮正常显示可核定入口。
- [ ] **AC6（契约、文档与定向回归）**：
  - `export_openapi.py --check`、`tests.test_openapi_export`、第三批新增与关联后端 `unittest` 套件、前端定向 `vitest` 单测与 `npm --prefix frontend run build` 全部通过；`docs/api/document-jobs.md` 与相关 `.trellis/spec/` 同步更新。

---

## 5. 不在本任务范围内

- **第四批（生命周期、存储与孤儿产物治理）**：P1-07 删除状态机、P1-08 全 job 文件清单、P1-09 S3 物理删除、P2-10 provisional artifact 与孤儿对账、P2-11 外部任务取消对账、P2-12 启动恢复就绪态。
- **第五批及治理排除项**：P2-09 语料巡检与回归矩阵扩建；**不新增 `.github/workflows`、GitHub Actions、分支保护或自动 CI 门禁**。
- **数据库 DDL**：本批不新增或修改 SQLite / MySQL 表结构。
