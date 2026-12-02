---
doc_type: lib-api-ref
entry: document-jobs
category: endpoint
status: current
source_files:
  - app/api/v1/router.py
  - app/domains/document_jobs/router.py
  - app/domains/document_jobs/schemas/jobs.py
  - app/domains/document_jobs/models.py
  - app/domains/document_jobs/use_cases/__init__.py
  - app/domains/document_jobs/execution.py
summary: Document Jobs API 提供 P0 PDF -> Word 任务创建、查询、事件、重试、clone、取消、归档、删除和下载入口。
tags: [document-jobs, api, pdf, word]
last_reviewed: 2026-10-22
doc_status: active
last_verified_commit: null
owner: null
verification_scope: >-
  此前治理记录：全文用途与当前 v1 挂载/声明入口的局部静态核对；未逐字段认证 schema、权限、副作用或真实请求。工作区内容身份及旧说明差异见 ../../.trellis/tasks/archive/2026-11/11-10-documentation-evidence-governance/research/b3-preparation.md。
  2026-11-22 仅静态核对并修正 D07-03、D07-04 所列章节/导航；逐条原文、源码入口及修改见 ../../.trellis/tasks/11-22-documentation-code-alignment/research/changes.md。未运行应用、示例命令或产品验收，未改变任务状态；其余历史结论保留原范围。
---

## 概述

本页维护正式文档任务的 API 参考。本批仅静态核对路由挂载与声明入口，未逐字段复核响应、权限、副作用或真实请求；示例和原验收声明仍按各自记录范围解释。 文末 Golden blocked 是保留的旧验收口径，不是本次环境结论；新运行见 [P0 联调说明](../testing/pdf-to-word-p0-integration-guide.md)，原发布批次见 [历史 Golden 报告](../testing/pdf-to-word-golden-sample-acceptance-report.md)。

Document Jobs API 挂在 `/api/v1/document-jobs` 下，是当前 P0 PDF -> Word 工作台和 Golden Sample 回归使用的主链路。

典型流程：

```text
POST /api/v1/files/upload-url
PUT /api/v1/files/{file_id}/content
POST /api/v1/document-jobs
GET /api/v1/document-jobs/{job_id}
GET /api/v1/document-jobs/{job_id}/events
GET /api/v1/document-jobs/{job_id}/translation-batches
GET /api/v1/document-jobs/{job_id}/translation-qa
PATCH /api/v1/document-jobs/{job_id}/translation-qa
GET /api/v1/document-jobs/config-summary
POST /api/v1/document-jobs/bulk-retry
POST /api/v1/document-jobs/{job_id}/clone
POST /api/v1/document-jobs/bulk-archive
POST /api/v1/document-jobs/bulk-cancel
POST /api/v1/document-jobs/{job_id}/unarchive
POST /api/v1/document-jobs/{job_id}/delete-preview
POST /api/v1/document-jobs/{job_id}/delete
GET /api/v1/document-jobs/{job_id}/download-url
GET /api/v1/document-jobs/{job_id}/download?token=...
```

## 错误响应

Document Jobs API 使用统一错误结构，同时保留 FastAPI 兼容的 `detail` 字段：

```json
{
  "detail": "错误说明",
  "error_code": "conflict",
  "error": {
    "code": "conflict",
    "message": "错误说明",
    "status_code": 409,
    "trace_id": "trace_123"
  }
}
```

前端应优先读取 `error.code` / `error.message` / `error.trace_id`，兼容旧调用方时可继续读取 `detail` 和顶层 `error_code`。

已明确分类的下载拒绝可 additive 返回 `error.reason_code`（如 `job_deleted`、`job_not_completed`、`result_file_missing`、`result_file_mismatch`、`result_file_not_uploaded`、`file_expired`、`file_not_current`）。原 HTTP/通用错误字段保持不变；权限拒绝不附加细分码。

## 枚举

### `mode`

| 值 | 含义 |
|---|---|
| `direct_pdf_to_word` | 原文 PDF 转可编辑 Word；保持原文语言和语义，不调用 AI。 |
| `en2zh_pdf_to_word` | 英译中；先翻译 DocumentIR 再生成 Word。 |
| `ru2zh_pdf_to_word` | 俄译中；先翻译 DocumentIR 再生成 Word。 |
| `zh2en_pdf_to_word` | 中译英；先翻译 DocumentIR 再生成 Word。 |
| `zh2ru_pdf_to_word` | 中译俄；先翻译 DocumentIR 再生成 Word。 |

### `stage` 与执行边界（CON-102 基线）

已验收的 CON-102 路径 A 基线采用 first-valid-receipt 控制自动恢复；原始验证与独立复核见 [receipt 验证](../../.trellis/tasks/archive/2026-10/10-15-con-102-document-job-stages/receipt-validation.md) 和 [receipt 复审](../../.trellis/tasks/archive/2026-10/10-15-con-102-document-job-stages/receipt-review.md)。本次整合验证见 TR-406 的依赖与质量报告。生产写者启用仍要求真实 MySQL 并发及部署文件系统锁语义专项通过，本轮未部署。

`status` 继续表示 `pending/queued/running/succeeded/failed/canceled`；`stage` 表示正在处理的工作，不能用于推断质量结论、复核或发布资格。

```text
direct：uploaded → parsing → parsed → ir_converting
        → rendering → quality_checking → uploading → completed
翻译： uploaded → parsing → parsed → ir_converting → translating
        → translation_validating → rendering → quality_checking → uploading → completed
```

- `translating`：创建和执行翻译批次，保持现有重试、拆批与调用预算；单批次的状态不等于主任务阶段。
- `translation_validating`：当前 generation 有效叶子批次全部成功（或没有可翻译单元）后，执行现有 ID 合并校验和回填。该阶段不代表已新增技术 Token、数字或术语检查算法。
- `quality_checking`：执行现有 DOCX evidence 和确定性内容完整性门禁。检查通过后才登记用户主 DOCX；完整性失败仍使用 `render_failed`，不会生成可下载的伪成功主件。
- 原文转换跳过两个翻译阶段，不加载 Provider、翻译 Prompt 或翻译术语。

三个新阶段均属于 `status=running`，支持取消、超时定位和恢复。失败终态仍为 `status=failed, stage=failed`，由 `failed_stage` 保存真正失败的位置。事件 `stage` 与实际工作一致，携带 generation、trace 和安全摘要；`duration_ms` 是本次可测调用的耗时，未知全阶段耗时保持空值。

旧阶段和历史记录保留。响应中的 `stage`/`failed_stage` 继续使用字符串，前端对未知阶段显示原值；事件和异常筛选只接受服务端支持的阶段。`available_actions` 仍是动作可用性的权威来源；响应增加只读的质量、复核、交付状态投影。发布提交入口为 `POST /api/v1/document-jobs/{job_id}/publish`，提交时完整核验。

质量、复核和交付状态（CON-103）分别为 `pending/passed/warning/blocked`、`unreviewed/approved/needs_fix/blocked`、`internal_draft/ready_to_publish/published`，摘要默认 `{}`。旧 QA 原值保留但未绑定当前结果时只作历史记录，不自动成为批准证据。合法成功主件可内部下载，`approved` 不授予发布资格；retry 新代、clone 或结果换件使旧证据失效。

新建和克隆任务必须使用有有效 YAML 绑定的模板版本。配置摘要过滤仅供内部使用的历史版本。缺少 YAML 或会读取外部页眉 Logo 的历史绑定返回 `legacy_internal_only`，不能创建新任务、新代或正式发布文档。历史任务仍按原状态和权限恢复及内部下载，下载分类继续使用 `internal_only`。已发布的最终件继续使用原发布记录。

#### 质量、审核与正式交付的证据绑定

| 对象 | 写入边界与可追溯性 |
| --- | --- |
| 质量结论 | 各质量生产者提交当前代次的归属贡献。后端按 `blocked > pending > warning > passed` 聚合。执行成功可以同时存在质量阻断，合法主件仍按内部草稿权限签发。 |
| 审核记录 | 审核端口追加 `document-review/v1`，保存代次、主件、回执身份及审核时质量快照。结果或有效绑定变化时重新计算当前审核，已追加的记录仍保留。 |
| 发布提交 | 内部 Admin 用户 JWT 提交 `request_id`、`note` 和 `expected_source`。新发布要求本代成功、质量 `passed/warning`、有效批准及确认过的预览、产物和配置证据。仓储原子保存 `document-publication/v1`、发布指针和文件保护。首次成功返回 `201`，同一请求与载荷重放返回原记录及 `200`。同一请求 ID 改载荷或对已发布结果发起新发布返回 `409`。 |
| 交付投影 | `ready_to_publish` 表示按当前读入口观察到的发布资格。列表执行轻量检查，发布提交以实时证据为准。只有原子发布提交可设置 `published`。发布后归档只更新归档元数据，主件、快照和历史记录继续绑定原版本。 |
| 最终下载 | `GET /api/v1/document-jobs/{job_id}/publications/{publication_id}/download-url` 按任务访问权限签发，最终下载再次验证当前发布指针、文件保护、对象身份、文件长度和 SHA-256。验证失败返回对应的错误，历史发布记录保持原值。 |

#### 参数表数值列复核

1. 读取 `GET /api/v1/document-jobs/{job_id}/quality` 与 `GET /api/v1/document-jobs/{job_id}/quality/tables` 的报告摘要与分页表格项。`GET /quality` 返回整份报告级的 `table_semantics_confirmation_required`（布尔）、可选 `required_table_semantics_report_sha256`（存在待确认疑似项时提供 64 位小写 hex；主件证据摘要损坏时仍置 `true` 并省略摘要，阻止直接批准），以及可选分账统计 `table_semantics_findings_count`、`table_semantics_actionable_findings_count`（单片段可在线核定数）与 `table_semantics_readonly_findings_count`（跨页多片段仅只读数）；`GET /quality/tables` 在分页切片前计算整份报告的 `report.table_semantics_confirmation_required`、`report.table_semantics_findings_count`、`report.table_semantics_actionable_findings_count` 与 `report.table_semantics_readonly_findings_count`，支持服务端可选过滤与发现分页参数 `actionable`、`finding_code`（支持短码 `value_column_span_ambiguous` 或完整码 `table_semantics:value_column_span_ambiguous`）、`table_id`、`include_cell_grid`（默认 `true`，抽屉核定传 `false` 省略 `outputs[*].rows` 提速）、`findings_limit`、`findings_cursor`（响应对应返回可选 `findings_next_cursor`），非默认过滤会绑定游标 `filter_sha256` 防跨条件篡改；前端可通过 `next_cursor` 续拉剩余分页。新版报告的 `value_column_findings` 列出源页、表格内源行、单元格、值、单位和跨越的数值列，并标记 `manual_review_required: true`。页、行、列使用零基索引，`end_column` 为排他边界。空数组表示已检查且无此类疑似项。v1 历史报告省略该字段。
2. 对照源 PDF 核查所有分页中的 `table_semantics:value_column_span_ambiguous`。当前 DOCX 可接受时，使用既有 `PATCH /api/v1/document-jobs/{job_id}/review` 提交 `status: "approved"` 和当前 `expected_source`，并将本次读取的 `report.report_sha256` 传给 `acknowledged_table_semantics_report_sha256`。发现确有错列时提交 `needs_fix`。内部下载仍可取得可编辑的 Word 草稿。
3. 需要确认但未提交时，批准返回 `409`，原因码为 `table_semantics_confirmation_required`。确认摘要与当前报告不一致时返回 `table_semantics_confirmation_stale`。当前声明的证据无法验证时返回 `table_semantics_evidence_invalid`。确认当前报告后可以批准 `warning` 结果，满足其他发布条件即可正式发布。主件、代次或报告变化后须重新核查。

#### 参数值列同包核定

取证功能开启且任务归属在配置名单内时，正式原排版可核对同源 PDF。实物认证通过后，仅移除对应的活动 flag，报告保留修正证据。证据不足时保留源单元格跨度，生成可下载的内部 DOCX，并保留 `warning`。表格详情的可选 `unresolved_value_columns` 记录仍有效的 finding、原格位置、受控原因及 `manual_review_required: true`。对存在活动待核定数值列发现或未解析项的**单片段**原生表，`GET /api/v1/document-jobs/{job_id}/quality/tables` 同时在同一已认证快照下返回可选 `value_column_review_bindings`（按片段携带 `report_sha256`、`generation`、`table_id`、`fragment_id`、`page_index`、`json_pointer`、`raw_html_sha256`、`content_list_sha256`、`source_pdf_sha256` 与逐格 `finding_id`/`cell_id`/`source_row_index`/`source_cell_index`/`content_sha256`/`original_column_range`，无原始 HTML 或正文，全核定后省略），供人工核定工作台将展示表格、参考图与提交载荷锁定为同一目标并阻止跨表错绑；对跨页多片段逻辑表（`len(source_spans) > 1`），短期安全收敛为不投影可操作 binding（保留 `value_column_findings`、`unresolved_value_columns` 与整份报告级 `table_semantics_confirmation_required`），前端以只读提示引导用户在生成的 Word 中人工修改。

#### 译后对象级降级与复核内容接口（`/review/blocks`）

当翻译任务在单栏渲染阶段触发对象级局部降级（将出错表格块 `block.html` 清空，若存在可读单元格文本则优先保留为 `|` 分隔的可编辑逐行文本转录 `editable_transcript`，空表或坏图则转为可见缺失提示 `missing_notice`）后，`GET /api/v1/document-jobs/{job_id}/review/blocks` 与 `GET /api/v1/document-jobs/{job_id}/review/blocks/{block_id}` 沿最终 IR 元数据中的 `degraded_from_document_ir_file_id` 链（支持多跳、有环与跳数上限保护）核验并读取降级前根译文 IR：
- 严格核对同租户/公司/任务、同源 PDF、同代次、同翻译批次与 AI 调用日志元数据，且两份 IR 差异必须严格限定在已登记 `missing_asset_notices` 对应的对象级降级白名单字段内（含 `editable_table_transcript` 确定性转录正文核验；任何未登记篡改或异常链继续返回 `409` / 越权 `403`）；
- 使用已验证的降级前根译文 IR 核验 `source_units == target_units` 与 AI 调用日志 `restored_sha256` 并向详情接口提供 `target` 侧表格译文对照，同时仍以最终 IR 反映真实 Word 渲染态与阻塞标记；
- 仅在发生此类降级时，响应输出两个向后兼容可选字段：`content_snapshot.degraded_target_source_ir_file_id`（降级前根译文 IR 文件 ID）与降级块上的 `render_degradation: "missing_notice" | "editable_transcript"`（未降级块与正常任务均省略）；表格证据 `render_state` 与结构复核 `preserved_as` 同步扩展 `"editable_transcript"`，并强制记入阻断码 `table_editable_transcript_fallback`（`quality_status="blocked"`、`delivery_status="internal_draft"`）。
- 同步新增非阻断质量警告码：`table_wide_exceeds_landscape`（极宽原生表切至横向单栏节后仍超推荐可读宽度，已启用最小字号与 `40 dxa` 窄边距）、`image_asset_downscaled`（源图像素/解码内存超预算，已在入库阶段确定性等比缩放并保留原图 SHA-256 溯源）、`translation_oversized_item_preserved_source`（超长且不可安全拆分的受保护翻译片段按默认策略 `split_or_preserve` 原样保留，未翻译并记受控告警）与 `table_context_unavailable`（默认 `best_effort` 模式下部分复杂或超预算表格上下文已逐表回退为无上下文翻译，其余表格不受影响）。
- 大文档复核直达定位与超大表解阻：
  - `GET /api/v1/document-jobs/{job_id}/review/blocks` 新增可选查询参数 `table_id`、`q`（均绑定游标 `filter_sha256`），响应新增向后兼容可选字段 `available_source_pages`（全文档有序源页列表）、`problem_counts`（`flagged`/`blocker`/`warning`/`info`）与 `review_manifest_sha256`；
  - 新增 `GET /api/v1/document-jobs/{job_id}/review/blocks/locate`，支持按 `block_id` / `table_id` / `source_page_index` / `q` 配合同组筛选条件直达文档任意位置，返回目标块、`index_in_filtered`、`window_start`、`page_cursor`、`next_cursor`、`prev_block_id`、`next_block_id`、`available_source_pages` 与所在窗口 `window_items`（窗口游标可直接衔接后续 `/review/blocks?cursor=...` 分页）；未命中时返回 `404 review_block_not_found`；
  - 单张超大表 `Part(kind="table")` 序列化体积超过 `256 KiB` 时，自动触发两级摘要瘦身（先折叠 `outputs[*].rows`、再按需截断前 50 条发现），并输出向后兼容可选字段 `detail_truncated`、`omitted_output_row_count`、`omitted_findings_count`，避免撞击 `1 MiB` 响应上限导致 `409 review_content_limit_exceeded`；前端可通过 `GET /quality/tables?table_id=...&include_cell_grid=false&findings_limit=...&findings_cursor=...` 按需分页查看剩余发现；
  - 当翻译任务累计 `ai_call_log` 超过 `64 MiB` 安全读取上限时，仅将 `content_snapshot.translation` 局部降级为 `unavailable / review_content_limit_exceeded`，保留源文、最终译文、表格证据与预览正常返回；`/review/blocks*` 读路径通过 `verify_page_images=False` 跳过全量预览 PNG 逐张哈希读盘，并经进程内强身份有界 LRU `ReviewManifestCache` 加速同快照翻页与切块（每次命中仍执行租户权限与 `live_files` 实时过期/状态 TOCTOU 复核）。

内部管理员可向 `POST /api/v1/document-jobs/{job_id}/new-generation` 提交 `action: "replay_table_value_columns"`、`table_value_column_reviews`、`request_id`、`note` 和当前 `expected_source`。同包核定要求当前任务在试点名单中，并且当前报告、主件、原 PDF 和 MinerU 存档通过身份核对。无效核定在新代接纳前拒绝，当前代 DOCX 继续可下载。首次接受返回 `202`。同一请求重放返回 `200`，可用 `GET /api/v1/document-jobs/{job_id}/generation-requests/{request_id}` 对账。新代需重新生成 Word 并经过实物认证及既有审批流程。普通新代沿用原解析路径。人工新代使用独立的 `document_job_max_manual_generations` 配额（默认 `5`）及总代次安全上限 `document_job_max_total_generations`（默认 `20`），接纳后 `manual_generation_count` 与 `retry_count` 各 `+1` 并将 `current_generation_retry_count` 归零，不受此前技术失败重试次数消耗影响；超限时返回 `409 / new_generation_budget_exhausted`。

恢复保留最终IR和资源快照，不重复已完成的解析或翻译。`quality_checking` 或尚未选定结果的 `uploading` 在现有replay触发时，可条件回到 `rendering` 重建丢失的字节并重新检查；恢复事件记录来源阶段，进度不下降。质量通过后，每次尝试先登记内部pending候选，再写独立对象路径；仓储原子选定第一份有效结果凭据，所有恢复者只登记其同一个文件并完成任务。已有凭据时不再重渲染、换件或重写对象。此机制不增加持续扫描器、租约或公开状态字段。

候选不是用户主件。任务文件列表、按文件ID签发和技术Token消费均只允许合法完成任务的当前结果指针；pending、落选或取消后未绑定的候选不能下载。既有租户/公司/owner、Token签名/过期和文件有效期校验保持。自动发现legacy主件必须是唯一可核验的当前generation/最终IR文件；无generation、旧代、不同IR或矛盾多件不自动晋升。明确绑定的 `result_file_id` 按既有重试语义验证和复用，历史文件/审计保留。

部署时先升级能读取并保留新阶段/内部结果凭据、具备局部原子写入和候选可见性的兼容版本；全部旧API写者和Worker退出后才启用新写者。回滚先停止消费/投递和相关写入，由支持凭据的新执行器收敛或保留在途，再回兼容版本；兼容读者保留HEAD旧执行器时，所有DocumentJob消费/内联执行均维持暂停，不仅暂停新阶段/凭据任务；该候选不作为活跃Worker回退版本。仅扩stage的旧兼容补丁不足以安全回退，不能删除字段、文件或审计伪装兼容。

### 失败诊断字段

失败任务会在详情中返回：

- `failed_stage`
- `error_code`
- `error_message`

前端和联调脚本应优先用这三个字段定位上传、解析、IR、翻译、翻译合并校验、渲染、质量检查或对象存储问题。

### `translation_qa_status`

| 值 | 含义 |
|---|---|
| `unreviewed` | 未复核。 |
| `approved` | 已通过。 |
| `needs_fix` | 需要修正或跟进。 |
| `blocked` | 阻塞或无法判断。 |

该字段是 `review_status` 的兼容投影。历史未绑定当前结果的 QA 原值不自动成为有效批准，新模型为 `unreviewed` 时响应清空旧 issue/note/reviewer/time；列表筛选和 summary 使用当前复核状态，direct 不推导 approved。

## API 参考

### `POST /api/v1/document-jobs`

- 用途：用已上传 PDF 创建转换任务。
- 请求体：JSON。

| 字段 | 必填 | 说明 |
|---|---|---|
| `source_file_id` | 是 | 来自 Files API 的 source PDF file id。 |
| `mode` | 否 | 默认 `direct_pdf_to_word`；翻译模式还包括 `en2zh_pdf_to_word` / `ru2zh_pdf_to_word` / `zh2en_pdf_to_word` / `zh2ru_pdf_to_word`，新调用优先传 `translation_mode`。 |
| `translation_mode` | 否 | `direct` / `en2zh` / `ru2zh` / `zh2en` / `zh2ru`。 |
| `document_language` | 否 | `auto` / `zh` / `en` / `ru`，默认 `auto`。 |
| `template_version_id` | 否 | 模板版本选择；创建任务时普通用户和 Admin 都可以绑定 published 版本。 |
| `term_version_id` | 否 | 旧翻译术语版本字段，仅跨语言任务可显式指定。 |
| `term_rule_set_id` | 否 | 符号与排版规则集，原文转换和翻译任务均可使用。 |
| `term_rule_set_version` | 否 | 符号与排版规则集版本。 |
| `translation_term_set_id` | 否 | 仅跨语言任务使用的翻译术语集。 |
| `translation_term_version` | 否 | 仅跨语言任务使用的翻译术语集版本。 |
| `translation_profile_id` | 否 | 仅跨语言任务使用的翻译配置 ID，可显式选择 published 版本。 |
| `translation_profile_version` | 否 | 仅跨语言任务使用的翻译配置版本。 |
| `debug_full_text` | 否 | 是否保留全文调试信息。仅翻译任务支持，且只有 admin 可以开启；默认关闭。 |

- 响应：`201 Created`，包含 `job_id`、`status`、`stage`、`progress` 和完整 `job`。
- 成功动作写入 `document_job.create` audit event。
- Readiness gate：当 `p0_document_jobs_required=true` 且 `p0_document_jobs_ready=false` 时，返回 `503 document_jobs_not_ready`，不会创建 job，也不会把 source file 绑定到 job。
- 权限：已登录创建用户可以在创建任务时绑定 published 资源版本；配置维护、发布、设默认仍走各资源管理接口权限。`debug_full_text` 只有 admin 可以开启。

原文转换请求示例：

```json
{
  "source_file_id": "file_uploaded_pdf",
  "translation_mode": "direct",
  "document_language": "auto"
}
```

原文转换不加载翻译术语、Translation Profile、翻译 Prompt 或 AI Provider；模板与符号规则仍可绑定。服务端保留历史输入归一化，新调用只使用表中的规范值，响应与新任务快照只记录规范模式。

- 规范化后 `mode` 与 `translation_mode` 不一致：`400 invalid_request`。
- 未知模式、空串或字段类型错误：`422 validation_error`。
- direct 显式指定任一非空翻译资源字段（包括旧 `term_version_id`）：`400 invalid_request`，拒绝发生在资源加载、任务创建、源文件绑定和队列投递前。
- direct 请求 `debug_full_text=true`：Operator 保持 `403 role_forbidden`；Admin 返回 `400 invalid_request`。

该 direct 约束针对新写入意图；历史任务的惰性资源字段仍可读取，不清理历史快照或审计。

### `GET /api/v1/document-jobs/config-summary`

- 用途：读取创建/重试任务所需的配置摘要。
- 认证：Bearer JWT；兼容 legacy `X-Admin-Token`，用于 P1/P2 只读预检脚本在没有内部账号密码时读取 runtime readiness。
- 响应：
  - `role`
  - `resource_mode`：`legacy` / `versioned`
  - `defaults`：默认 Template、Term Rule Set、legacy `en2zh` Translation Term Set、legacy `en2zh` Translation Profile 摘要
  - `translation_defaults`：按 `language_pair` 返回 `en2zh` / `ru2zh` / `zh2en` / `zh2ru` 的默认 Translation Term Set 与 Translation Profile
  - `options`：创建任务可绑定的 published 版本
  - `readiness`：创建任务前的只读配置状态
    - `en2zh_available`：默认翻译术语集和翻译配置是否可用。
    - `ru2zh_available`：默认俄译中翻译术语集和翻译配置是否可用。
    - `translation_modes`：按四种 `language_pair` 返回可用状态；`zh2en` / `zh2ru` 缺失时应视为不可用，不得复用旧专用布尔字段。
    - `p0_document_jobs_required`：当前环境是否要求 P0 document_jobs 自动执行链路通过门禁。
    - `p0_document_jobs_ready`：P0 document_jobs 自动执行链路是否通过门禁。
    - `document_jobs_worker_backend`：`disabled` / `celery` / `eager`。
    - `document_jobs_automatic_execution_enabled`：当前 worker backend 是否会自动执行任务。
    - `blockers`：P0 门禁阻断项，上传页应在 required 且 not ready 时阻止创建任务。
    - `warnings`：非阻塞 warning。
- 语义：只读聚合接口，不修改默认指针、不导入导出术语、不触发任务处理。
- 该摘要包含所有模式的资源元数据；direct 页面只展示模板与符号规则，隐藏翻译资源配置细节。翻译资源缺失不阻止 direct 创建，但 P0 执行 blockers 和其他配置错误仍有效。

### `GET /api/v1/document-jobs`

- 用途：分页查询任务列表。
- 查询参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `page` | `1` | 从 `1` 开始。 |
| `page_size` | `20` | 当前限制 `1-100`。 |
| `status` | 无 | 按任务状态过滤。 |
| `status_group` | 无 | 状态组过滤；OpenAPI 枚举当前仅允许 `active`，等价于 `pending` / `queued` / `running`。不能与 `status` 同时使用。 |
| `translation_qa_status` | 无 | 按当前文件、绑定、质量和单次观察时刻计算的有效复核状态过滤；OpenAPI 枚举允许 `unreviewed` / `approved` / `needs_fix` / `blocked` / `all`，传 `all` 时返回全部翻译模式 QA 任务。 |
| `q` | 无 | 对任务 ID、源文件 ID、任务快照中的源文件名、错误码和错误信息逐字段进行 Unicode casefold 字面子串搜索；去除首尾空白，`%`、`_`、反斜线不作为通配符。 |
| `sort` | `created_at_desc` | `created_at_desc` / `created_at_asc` / `updated_at_desc` / `updated_at_asc`。 |
| `include_archived` | `false` | 是否包含已归档任务；已删除任务始终不进入列表。 |
| `created_from` | 无 | 按创建时间下界过滤，ISO datetime，包含边界。 |
| `created_to` | 无 | 按创建时间上界过滤，ISO datetime，包含边界。 |

- 响应：`items`、分页信息、`summary`、`filtered_summary` 和 `translation_qa_summary`。
    - `summary`：当前用户可见任务在归档过滤后的全局状态计数，保留旧语义。
    - `filtered_summary`：应用 `status`/`status_group`、`translation_qa_status`、搜索、日期等筛选后的状态计数，不受分页影响。
    - `translation_qa_summary`：应用非 QA 状态筛选、搜索、日期和归档过滤后的有效复核状态计数，不受所选 QA 选项影响；只统计翻译模式，键为 `unreviewed`、`approved`、`needs_fix`、`blocked`。
    - 前端应兼容旧响应或局部 mock 未返回新增 summary 字段的情况，缺省按空对象处理。

- 可见性同时限定租户和公司；Admin 可查看该范围全部任务，其他角色只查看本人创建的任务。全部计数与列表使用相同的权限边界。
- 时间相同时按任务 ID 排序，方向与主排序一致；`total` 和汇总均不受分页影响。QA 汇总只统计翻译模式，固定四键补零，状态汇总仅返回实际出现的状态键。
- SQLite/MySQL 使用同一读快照完成筛选、汇总与分页。数据库查询投影尚未回填或版本不兼容时返回 `503 service_unavailable`，不会以缺失任务的成功结果代替；GET 不执行回填。启用步骤见后端运维手册。
- 列表 `available_actions.publish` 仅按既有状态条件决定 `enabled` 和禁用原因，包括 Admin、结果可下载、质量 passed/warning、有效复核 approved、未发布、发布写入开启、未归档未删除。列表不读取发布证据正文，内部 `publication_evidence` 检查保持 `not_checked`，不增加响应字段；按钮可用后仍可能在提交时因证据异常被拒绝；此时列表沿用既有规则将 `delivery_status` 投影为 `ready_to_publish`，可能与详情不同，不写回持久化状态。详情、发布前检查及发布 POST 继续完整实时核验，其他动作和非管理员语义保持。

### `GET /api/v1/document-job-incidents`

- 用途：按原可见性边界筛选、排序和分页查询异常任务；`total` 与 `summary` 仍基于全部匹配异常任务，不限于当前页。
- 筛选前只计算必要的状态和文件元数据：有效复核、重试资格、停滞、降级页及原搜索摘要。完整 `available_actions` 仅为当前页构建，筛选与页内动作均不读取发布证据正文。
- 页内 `publish` 与任务列表一致，仅按状态准入，内部 `publication_evidence` 为 `not_checked`；其他动作、分类和各项计数保持。列表可点仍可能在提交时被拒，`ready_to_publish` 只作既有返回投影，不写回状态。
- 异常诊断、批量操作、任务详情、发布前检查和发布 POST 保持原有核验；响应 schema 不变。

### `GET /api/v1/document-jobs/{job_id}`

- 用途：读取任务详情。
- 响应：`DocumentJobResponse`，包括状态、阶段、进度、中间产物 file id、失败诊断字段、`retry_count`（全仓单调递增总代次号）、只读分账计数 `failure_retry_count`（累计技术失败重试次数）/`current_generation_retry_count`（当前人工代次内技术失败重试次数）/`manual_generation_count`（人工新代次数）、`source_job_id`、取消对账 `cancellation_settlement`、删除元数据 `deleted_at` / `deleted_by` / `delete_reason` / `deletion_state` / `deletion_summary`（不含 `object_key`）、request snapshot 和 `available_actions`。
- 已删除任务仍可通过详情读取 metadata、事件和审计证据，但所有任务动作都会被禁用；默认列表不会返回已删除任务。
- `available_actions` 是服务端对当前用户和任务状态的操作可用性判断，键包括原有七项以及 additive 的 `publish`。每个 action 返回：

| 字段 | 说明 |
|---|---|
| `enabled` | 当前用户能否执行该动作。 |
| `disabled_reason` | 禁用原因；`enabled=true` 时为 `null`。 |
| `retryable` | 仅用于 `retry` 动作，表示失败是否属于可重试失败；其他动作固定为 `false`。 |

CON-104 为 `download`/`publish` 增加只读 `disabled_reason_code`；下载成功时主 DOCX 返回 `classification=internal_only` 及适用 warning，普通 Artifact 不套用主件分类。`publish.eligible` 只表达核心资格，不能代替 `enabled`；详情的 `publish.enabled` 包含发布证据核验，禁用时保留有序 `disabled_reasons`。列表的 `publish.enabled` 仅代表状态准入，发布 POST 始终独立完整核验。

### `GET /api/v1/document-jobs/{job_id}/events`

- 用途：读取任务事件。
- 响应：事件列表，包含 `stage`、`level`、`event_type`、`message`、`payload`、`duration_ms` 和 `trace_id`。

### `GET /api/v1/document-jobs/{job_id}/files`

- 用途：读取任务详情页可展示和可签发下载链接的文件摘要。
- 响应使用安全摘要：包含 `id`、`file_type`、`storage_provider`、`original_filename`、`mime_type`、`size_bytes`、`status`、`expires_at`、创建信息和 `quality_evidence`。
- 不返回 `bucket`、`object_key`、`checksum_sha256`、`etag`、raw `metadata`、本地路径、文件内容或签名 URL。
- `quality_evidence` 只对白名单质量字段开放，用于详情页和 Golden Sample 人工复核定位问题。

### `generated_word.metadata.docx_quality`

成功任务登记 `generated_word` 文件时，会在文件 metadata 中写入轻量 DOCX 结构证据；任务详情和下载签发响应只通过 `quality_evidence` 暴露白名单摘要。该字段是机器线索，不替代 admin 对最终 Word 排版质量的签字。

`generated_word.metadata.quality_flags` 会从 `docx_quality` 派生明确风险项，例如 `docx_quality_unavailable`、`docx_analysis_error`、`docx_no_editable_content`、`docx_image_only_suspected`、`docx_latex_residue:{count}`、`docx_manual_list_markers:{count}`、`docx_plain_toc_entries:{count}` 和 `docx_unstyled_heading_candidates:{count}`。`wide_table_count` 和 `landscape_sections` 仍作为结构证据暴露；portrait 源页上的宽表应保持 editable table 并适配 portrait 页面，不再因为没有 landscape section 而生成风险 flag。这些 flag 只用于让详情页进入“带自动标记的人工复核”状态，不会绕过或替代 admin manual sign-off。

常用字段：

| 字段 | 说明 |
|---|---|
| `editable_content_available` | 是否存在可编辑文本或 Word table 证据。 |
| `image_only_suspected` | 是否疑似只包含图片而缺少可编辑内容。 |
| `heading_paragraphs` | 通过 paragraph style 或 styles.xml 识别出的 Word heading 段落数。 |
| `heading_like_paragraphs` / `heading_like_unstyled_paragraphs` | 非表格正文段落中疑似标题的数量，以及其中未使用 Word heading 样式的数量。 |
| `numbering_paragraphs` | 使用 Word numbering 的段落数。 |
| `manual_list_marker_paragraphs` | 非表格正文段落中仍以字符 bullet/dash 呈现的列表项数量。 |
| `toc_tab_leader_paragraphs` | 带点线 leader 制表位的目录式段落数。 |
| `plain_toc_entry_paragraphs` | 疑似目录项但仍是普通点线/页码文本的段落数量。 |
| `table_count` / `table_shapes` | Word table 数量和行列形状。 |
| `wide_table_count` | 6 列及以上 Word table 数量，用于提示 datasheet 宽表版面风险。 |
| `table_header_rows` | 设置为重复表头的行数。 |
| `table_no_split_rows` | 设置防跨页断行的表格行数。 |
| `table_cell_zero_spacing_paragraphs` | 表格单元格内零段前后距段落数。 |
| `landscape_sections` | 横向 section 数量。 |
| `latex_residue_count` / `latex_residue_examples` | 可见文本中的疑似 LaTeX 残留计数和示例。 |

### `GET /api/v1/document-jobs/{job_id}/translation-batches`

- 用途：读取单个 document job 的 translation provider batch 只读诊断摘要，用于任务详情和运维排障。
- 响应：`DocumentJobTranslationBatchListResponse`，包含 `job_id`、同一授权快照中的当前 `generation`、batch `items` 和 nullable `execution`。direct 模式的 `execution=null`，不加载翻译资源。
- 常用 batch 字段包括 `batch_id`、`status`、`page_start` / `page_end`、`item_count`、`char_count`、`attempt_count` / `max_attempts`、`split_level`、`parent_batch_id`、`root_batch_id`、`finish_reason`、`error_code`、`error_message`、`retryable`、`truncation_retry`、`result_file_id`、`ai_call_log_file_ids` 和 `updated_at`。
- 每行另含 `is_effective_leaf` 和 `failure_disposition`（`none/retrying/terminal/stopped/superseded`）。split 父项为 superseded，不计为有效失败叶子；本代停止后的非终态兄弟显示 stopped，不改写为用户取消。`result_file_id` 仅表示内部中间证据，不授予下载权限。
- 该接口只返回摘要和文件 ID，不返回完整 prompt、provider response、source text、translated text、debug archive 内容、对象存储定位或签名 URL。
- 该接口不提供批次级 retry、cancel、requeue 或 fan-in 写操作；任务级操作仍以 `available_actions` 和现有 document job action endpoint 为准。

`execution` 字段：

| 字段 | 合同 |
|---|---|
| `outcome` | `not_started/running/retrying/validating/failed/completed/canceled`；任务终态优先，第二 attempt 在途或待自动恢复的可重试叶子为 retrying。 |
| `leaf_count` / `succeeded_leaf_count` | 有效叶子总数与成功数，不把 split 父项算作失败或成功覆盖。 |
| `active_leaf_count` / `retryable_failed_leaf_count` / `terminal_failed_leaf_count` | 当前代批次的活动、可重试失败及终态失败计数。 |
| `failure_batch_id` / `reason_code` / `reason_message` | nullable 的失败批次身份、稳定机器原因和固定安全中文说明；不含外部异常正文。 |
| `partial_artifacts_debug_only` | 标记部分结果仅供受控内部诊断，不能视为主 DOCX、目标 IR 或发布来源。 |

该扩展为 additive；旧客户端可忽略新字段。面对旧 API 缺少 execution 的情况，页面显示“详细结论不可用”，不自行推断终态或发布资格。页面仅接受与当前 job.retry_count 一致的响应 generation，并阻止旧 job/旧请求响应覆盖新视图。

### `GET /api/v1/document-jobs/{job_id}/translation-qa`

- 用途：读取翻译结果 QA 证据摘要和任务级复核状态。
- 支持范围：`en2zh_pdf_to_word` / `ru2zh_pdf_to_word` / `zh2en_pdf_to_word` / `zh2ru_pdf_to_word` 任务具备翻译 QA 证据；其他模式返回 `available=false` 和 `availability_reason=unsupported_mode`。
- 查询参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `limit` | `200` | 返回最终文本片段数量，限制 `1-500`。 |

- 响应包含：
  - `qa`：任务级复核状态、问题归因、备注、复核人和复核时间。
  - `artifacts`：`document_ir`、`ai_call_log`、`ai_debug_archive` 文件 ID 摘要，以及 latest debug archive 的过期时间、是否过期、是否包含全文。
  - `summary`：最终片段数、返回片段数、quality flags、AI call 数、术语 trace 数、`debug_full_text_enabled` 和源文对照可用性。
  - `segments`：从 `document_ir` 读取的最终文本片段；只有 debug archive 存在且未过期时才带源文/AI 译文对照。
  - `term_traces`：从 `ai_call_log` 读取的脱敏术语命中摘要。
  - `ai_calls`：metadata-only AI 调用摘要，不包含完整 prompt、response、正文或密钥。
- 证据读取只消费已登记文件，不触发 PDF 解析、翻译 provider 调用或 Word 生成。

### `PATCH /api/v1/document-jobs/{job_id}/translation-qa`

- 用途：保存任务级翻译 QA 复核结论。
- 支持范围：四种翻译任务模式；其他模式返回 `409 conflict`。
- 请求体：

| 字段 | 必填 | 说明 |
|---|---|---|
| `status` | 是 | `unreviewed` / `approved` / `needs_fix` / `blocked`。 |
| `issue_type` | 否 | `translation` / `terminology` / `layout` / `source_quality` / `artifact_missing` / `other`。 |
| `note` | 否 | 备注，最多 1000 字符。 |

- 返回：`job_id`、最新 `qa` 和最新 `job`。
- 事件：成功保存会写入 `translation_qa_updated` 任务事件，payload 只包含状态、问题归因、复核人和备注长度，不写入全文正文、prompt、response 或密钥。

### `POST /api/v1/document-jobs/{job_id}/retry`

- 用途：对失败任务重试。
- 请求体可包含 `reason`、`use_latest_term_assets` 和术语资产选择字段。
- 成功动作写入 `document_job.retry` audit event。
- 权限：Operator 只能提交原因并沿用原配置；Admin 可选择使用最新默认术语资产或指定 published 术语资产。Retry 当前不重新绑定模板或翻译配置。
- 边界：Retry 只用于失败任务原地重试，不创建新任务，不等同于 clone。
- 翻译失败的用户 Retry 原子增加 retry_count/generation，从已验证的权威不可变 source IR 重建全部新代批次，默认沿用原配置快照；不会重新包装或复用旧代成功译文。同代自动恢复才只重试失败叶子。
- 失败重试仅检查 `current_generation_retry_count < p0_document_job_max_retries` 与 `retry_count < document_job_max_total_generations`，成功时原子递增 `retry_count`、`failure_retry_count` 与 `current_generation_retry_count`，不消耗人工新代配额；人工新代接纳后会重置 `current_generation_retry_count` 为 `0`。
- direct 只能重选符号与排版规则，显式选择翻译术语被拒绝；沿用历史快照时不重新加载惰性的翻译字段。

### `POST /api/v1/document-jobs/{job_id}/clone`

- 用途：基于已有任务源 PDF 创建一个新的 document job，语义是 “rerun as new job”。
- 行为：不会修改源任务，不增加源任务 `retry_count`，不会把源文件归属改到新任务；新任务的 `source_job_id` 指向源任务。
- 请求体：

| 字段 | 必填 | 说明 |
|---|---|---|
| `reason` | 否 | 操作原因。 |
| `config_strategy` | 否 | `keep_source_snapshot` / `use_current_defaults` / `select_published_versions`，默认 `keep_source_snapshot`。 |
| `document_language` | 否 | 覆盖新任务文档语言；未传则沿用源任务。 |
| `template_version_id` | 否 | 仅 `select_published_versions` 下可传，Admin-only。 |
| `term_rule_set_id` / `term_rule_set_version` | 否 | 仅 `select_published_versions` 下可传，Admin-only。 |
| `translation_term_set_id` / `translation_term_version` | 否 | 仅跨语言任务的 `select_published_versions` 下可传，Admin-only。 |
| `translation_profile_id` / `translation_profile_version` | 否 | 仅跨语言任务的 `select_published_versions` 下可传，Admin-only。 |
| `debug_full_text` | 否 | 覆盖新任务 debug 全文开关。 |

`debug_full_text=true` 只允许 admin 使用。Operator clone 已开启全文归档的源任务时，若使用 `keep_source_snapshot` 继承该开关，也会被拒绝；应由 admin 创建 P1 QA 样本任务或 clone 任务。

direct clone 不绑定翻译资源：新显式选择被拒绝；`keep_source_snapshot` 保留历史惰性字段以追溯，但不加载它们、不改源任务；`use_current_defaults` 只解析普通转换资源。任务详情隐藏 direct 的翻译资源和 AI 调试展示项，仅对展示快照做投影，不改变后端快照和权限。

- 成功：`201 Created`，返回 `source_job_id`、新 `job_id` 和完整新 `job`，并写入 `job_cloned` 任务事件和 `document_job.clone` audit event。
- 失败：源 PDF 不存在、不可见、过期或不是 uploaded source PDF 时返回 404/403/409；Operator 传显式资源版本返回 403。

### `POST /api/v1/document-jobs/bulk-retry`

- 用途：批量重试失败任务。
- 请求体：`job_ids` 加单任务 retry 的现有选项字段。
- 行为：逐个复用单任务 retry 语义，支持部分成功；不会因为某个任务失败而阻断后续任务。
- 成功项写入 `document_job.retry` audit event。
- 响应：`action=retry`、`total`、`succeeded`、`failed`、`items`。

单个 `items` 元素：

| 字段 | 说明 |
|---|---|
| `job_id` | 本次处理的任务 ID。 |
| `ok` | 单项是否成功。 |
| `status_code` | 成功为 `200`，失败为单任务接口对应 HTTP 状态。 |
| `error_code` | 失败时返回稳定错误码，成功为 `null`。 |
| `detail` | 失败原因，成功为 `null`。 |
| `job` | 成功时返回最新任务摘要，失败为 `null`。 |

### `POST /api/v1/document-jobs/{job_id}/cancel`

- 用途：取消可取消任务并向队列与翻译批次主动传播取消。
- 行为：
  - CAS 置 `status=canceled` / `stage=canceled` 后，自动软撤回队列任务（`terminate=False`）并取消本代尚未启动的 `pending`/`queued` 翻译批次。
  - 若无在途外部工作，立即落盘 `cancellation_settlement.state="settled"`（`external_work_may_continue=false`）并写 `job_cancellation_settled` 事件；
  - 若存在在途 MinerU 解析（MinerU 公开接口不支持远端取消，不伪造上游 cancel）或 `running` 翻译批次，落盘 `cancellation_settlement.state="pending_settlement"`（`external_work_may_continue=true`）并写 `job_cancel_external_work_may_continue` 告警事件；后续 MinerU 轮询、流式下载分块、超长单单元分片翻译或迟到回调到达时将协作中止/忽略结果并自动收敛至 `settled`。
  - 超期未收敛（`CANCELLATION_SETTLEMENT_ALERT_AFTER_SECONDS`，默认 600s）会在 `GET /api/v1/health/ops-alerts` 中暴露 `canceled_job_external_work_unsettled` 告警。
- 成功动作写入 `document_job.cancel` audit event。

### `POST /api/v1/document-jobs/bulk-cancel`

- 用途：批量取消 pending / queued / running 任务。
- 请求体：`job_ids`。
- 行为：逐个复用单任务 cancel 语义；取消只标记任务为 `canceled` 并停止后续处理，不承诺强制中断已进入外部服务的长任务。
- 成功项写入 `document_job.cancel` audit event。
- 响应结构同 `bulk-retry`，`action=cancel`。

### `DELETE /api/v1/document-jobs/{job_id}`

- 用途：归档任务。
- 成功动作写入 `document_job.archive` audit event。
- 边界：归档不是删除，不删除源文件、结果文件、debug/log 文件或事件。

### `POST /api/v1/document-jobs/{job_id}/unarchive`

- 用途：取消归档，让任务重新出现在默认列表中。
- 行为：清空 `archived_at` / `archived_by`，保留所有文件和事件；未归档任务调用该接口是幂等 no-op。
- 成功动作写入 `document_job.unarchive` audit event，并写入 `job_unarchived` 任务事件。

### `POST /api/v1/document-jobs/bulk-archive`

- 用途：批量归档 succeeded / failed / canceled 终态任务。
- 请求体：`job_ids`。
- 行为：逐个复用单任务 archive 语义；归档只从默认列表隐藏任务，不删除源文件、结果文件、debug/log 文件或事件。
- 成功项写入 `document_job.archive` audit event。
- 响应结构同 `bulk-retry`，`action=archive`。

### `POST /api/v1/document-jobs/{job_id}/delete-preview`

- 用途：Admin-only 预览删除任务会影响哪些文件。
- 行为：只读，不修改任务、文件、事件或审计。
- 限制：仅 `admin` 可调用，且仅 `succeeded` / `failed` / `canceled` 终态任务允许删除；`pending` / `queued` / `running` 返回 `409 conflict`。Operator 返回 `403 role_forbidden`，前端应隐藏任务级删除入口。
- 响应：
  - `deletion_state`：任务删除状态机当前态（`active` / `delete_requested` / `deleting` / `delete_failed` / `deleted`）。
  - `confirmation_phrase`：兼容旧前端的确认短语，例如 `DELETE docjob_xxx`；当前 admin UI 不再要求输入该短语。
  - `preview_hash`：执行删除时必须提交，任务或文件状态变化后会失效。
  - `totals`：文件总数、将删除数、保留数、已删除数、跳过数、失败数等。
  - `files`：覆盖同 `tenant_id + company_id` 下全部 16 类 `DocumentFileType` 的历史关联文件（含多代旧 IR、降级 IR、图片、质检报告、翻译批次结果、预览历史、AI 日志/调试包及终态内部 `pending_upload` 候选），按 `keep_category` 前置区分 `publication_protected` / `shared_resource` / `already_deleted` 等保留项；响应不包含 `object_key` 或本地绝对路径。
  - `safety`：预览阶段 `physical_delete_executed=false`、`metadata_mutated=false`、`audit_events_written=false`。

### `POST /api/v1/document-jobs/{job_id}/delete`

- 用途：Admin-only 按可恢复状态机执行任务删除；这是显式删除端点，不复用 `DELETE /api/v1/document-jobs/{job_id}` 的归档语义。
- 前端约束：operator 不展示该入口；admin 必须先完成 preview 并在确认弹窗中确认删除，执行请求必须携带最新 `preview_hash`。`reason` 和 `confirmation` 仅为兼容旧客户端保留。
- 请求体：

| 字段 | 必填 | 说明 |
|---|---|---|
| `reason` | 否 | 删除原因；为空时使用默认审计原因 `admin_preview_confirm_delete`。 |
| `confirmation` | 否 | 旧客户端可继续提交，提交时必须等于预览返回的 `confirmation_phrase`。 |
| `preview_hash` | 是 | 必须等于最新预览返回的 `preview_hash`。 |

- 行为：
  - 状态机先原子进入 `deletion_state="deleting"`（此时 `deleted_at=null`，但立即对默认列表及下载/重试/克隆/归档/发布/新代隔离），再以 50 文件分块执行全历史关联产物物理删除（不受手工 retention 50 条批限拦截）。
  - **部分失败可恢复**：若任一文件物理删除或 S3 二次 `HeadObject` 缺席核验失败，任务落盘 `deletion_state="delete_failed"`（保持 `deleted_at=null`）、写 `job_delete_failed` 事件并返回 HTTP `200` 及逐文件脱敏 `error_code` 与 `totals.failed`；Admin 排查后可继续复用原 `delete-preview` → `delete` 断点续删并自动接管同 `claim_id` 或超租约悬挂 `deletion_claim`。
  - **全部收敛终态**：所有 `action=delete` 项均收敛为 `deleted`/`already_missing` 后，才置 `deletion_state="deleted"` 并写入 `deleted_at` / `deleted_by` / `delete_reason` 及 `job_deleted` 事件。
  - **S3 真实物理删除门控**：默认保持 `INTEGRATION_S3_DELETION_ENABLED=false`、`INTEGRATION_S3_DELETION_DRY_RUN=true`、`INTEGRATION_S3_DELETION_KILL_SWITCH=false` 安全关闭；仅在显式开启真实模式时执行幂等 `HeadObject → DeleteObject(VersionId) → HeadObject` 缺失核验并留存脱敏 `s3_delete_receipt`。
  - 受发布保护（`publication_protected`）或被其他任务共享（`shared_resource`）的文件始终保留；任务 metadata、事件和 audit evidence 始终保留。
- 每次执行写入 `document_job.delete` audit event（含 `deletion_state` 摘要）。
- 进入 `deleting`/`delete_failed`/`deleted` 的任务不能再下载、重试、clone、取消、归档、取消归档或发布；已收敛 `deleted` 后再次删除返回 `409 conflict`。

### 孤儿产物对账与启动恢复就绪态（运维接口）

- `POST /api/v1/files/orphans/scan`（Admin-only）：只读扫描 6 类孤儿产物（`storage_object_without_metadata`、`metadata_without_storage_object`、`stale_pending_upload`、`stale_deletion_claim`、`non_authoritative_obsolete`、`stale_multipart_uploads`），受 `ORPHAN_RECONCILIATION_GRACE_SECONDS`（默认 3600s）宽限期保护并返回确定性 `preview_hash`。
- `POST /api/v1/files/orphans/reconcile`（Admin-only）：双阶段受控对账，默认 `dry_run=true`；真实执行（`dry_run=false`）须核对 `preview_hash`、`reason` 与确认短语 `RECONCILE ORPHAN ARTIFACTS` 并写 `file_orphan.reconcile` 审计；`non_authoritative_obsolete` 默认仅上报，仅在 `categories` 中显式指定且满足终态/非保护/非共享红线时才清理。CLI 入口：`scripts/ops/reconcile_orphan_artifacts.py`。
- `GET /api/v1/health/ready` 与 `GET /api/v1/health/ops-alerts`：透出 `startup_recovery_mode` / `startup_recovery_status` / `startup_recovery_ready` / `startup_recovery_gate_ready` 与 `startup_recovery` 脱敏摘要；`degraded`/`failed` 在告警接口可见；当 `STARTUP_RECOVERY_GATE_READY=true` 时，未就绪或失败会进入 `readiness_blockers` / `p0_document_jobs_blockers` 并在 `p0_document_jobs_required=true` 下阻断 `POST /document-jobs`（503）。`GET /api/v1/health/live` 恒返回 200。

### 批量请求校验

三个批量接口都会对请求整体做校验：

- `job_ids` 为空：`400 invalid_request`。
- `job_ids` 超过 50 个：`400 invalid_request`。
- `job_ids` 包含重复或空白项：`400 invalid_request`。

通过整体校验后，单个任务的 `404`、`403`、`409` 等错误进入对应 item，不改变批量响应的 `200 OK`。

### `GET /api/v1/document-jobs/{job_id}/download-url`

- 用途：为任务允许的文件生成临时下载链接；默认签发成功完成任务的当前主 DOCX。
- 响应包含 `download_url`、`method=GET`、`expires_at`、文件安全摘要，以及 additive 的 `classification`、`warning_code`、`warning_message`。
- 默认结果文件和显式 `file_id` 下载都会校验文件状态、归属和 `expires_at`；过期文件返回 `409 conflict`。
- blocked/unreviewed/needs_fix 的合法成功主件仍可内部下载；分类与 warning 以当次签发响应为准。签发事件与审计只记录 generation、file_id、classification、warning_code，不记录 token、正文或对象定位。

### `GET /api/v1/document-jobs/{job_id}/download`

- 用途：使用 `download-url` 返回的短期 token 下载 Word。
- 本地文件缺失返回 404，token 无效或过期返回 403。

## 当前边界

- `direct_pdf_to_word` 是 P0 默认发布路径。
- `en2zh_pdf_to_word` 仍按实验能力处理，不阻塞 P0 direct 发布。
- Golden Sample 当前仍 blocked：正式规模已收敛为 4 个 OPA228 canonical 样本；主链路曾 4/4 通过，但仍等待 admin 人工 Word 质量验收 4/4 通过。
