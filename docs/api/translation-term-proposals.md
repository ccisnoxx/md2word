---
doc_type: lib-api-ref
entry: translation-term-proposals
category: endpoint
status: current
source_files:
  - app/api/v1/router.py
  - app/domains/translation/proposals_router.py
  - app/api/dependencies.py
  - app/domains/audit/models.py
  - app/domains/audit/service.py
  - app/domains/translation/proposals_service.py
  - app/domains/translation/term_set_version_service.py
  - app/domains/translation/repository.py
  - app/domains/translation/schemas.py
summary: Translation Term Proposals API 提供 operator 翻译术语建议提交、admin 审核、拒绝和一键审核发布。
tags: [translation, terminology, proposal, api, audit]
last_reviewed: 2026-06-02
doc_status: active
last_verified_commit: null
owner: null
verification_scope: >-
  此前治理记录：全文用途与当前 v1 挂载/声明入口的局部静态核对；未逐字段认证 schema、权限、副作用或真实请求。工作区内容身份及旧说明差异见 ../../.trellis/tasks/archive/2026-11/11-10-documentation-evidence-governance/research/b3-preparation.md。
  2026-11-22 仅静态核对并修正 D08-05、D08-06 所列章节/导航；逐条原文、源码入口及修改见 ../../.trellis/tasks/11-22-documentation-code-alignment/research/changes.md。未运行应用、示例命令或产品验收，未改变任务状态；其余历史结论保留原范围。
---

# Translation Term Proposals API

本页维护翻译术语提案的 API 参考。本批仅静态核对路由挂载与声明入口，未逐字段复核响应、权限、副作用或真实请求；示例和原验收声明仍按各自记录范围解释。

## 概述

`translation-term-proposals` 统一挂在 `/api/v1/translation-term-proposals` 下，用于从 job 结果提交翻译术语建议，并由 admin 审核合入 Translation Term Set draft 或一键发布为默认版本。

当前约束：

- 需要 `JOBS_REPOSITORY_BACKEND=mysql`，否则接口返回 `503`
- operator 只能创建 proposal 和查看自己提交的 proposal
- admin 可查看全部、审核、拒绝、批量审核、批量拒绝和 approve-and-publish
- proposal 支持批量 `add`、`update`、`delete` changes
- proposal 记录来源 `source_job_id/source_file_id` 和 observed Translation Term Set version
- approve 时合入当前 draft；approve-and-publish 合入后发布并设为默认版本
- 与当前 draft 冲突时返回结构化 `409`，不做 last-write-wins
- bulk approve/reject 允许 proposal 之间 partial success；单条失败不会阻断后续 proposal
- 成功 create/approve/reject/approve-and-publish 会写 audit event

## API 参考

### `POST /api/v1/translation-term-proposals`

- 用途：创建 pending 翻译术语 proposal。
- 认证：Bearer JWT；operator 和 admin 都可提交。
- 请求体字段：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `language_pair` | `en2zh` | 语言方向 |
| `source_job_id` | `null` | 来源 job ID |
| `source_file_id` | `null` | 来源 file ID |
| `observed_translation_term_set_id` | 当前语言方向默认 set | job 当时绑定的 set |
| `observed_translation_term_version` | 当前默认版本 | job 当时绑定的 version |
| `changes` | 无 | 一条或多条术语变更 |

`changes[]` 字段：

| 字段 | 说明 |
|---|---|
| `action` | `add`、`update` 或 `delete` |
| `source_term` | 原文术语 |
| `target_term` | 目标译文；`add` 必填，`update` 传入时修改，不传则保留现值 |
| `case_sensitive` | 是否大小写敏感 |
| `status` | 术语条目状态：`editing`、`publishable`、`deprecated`、`active`、`disabled`；新 `add` 未指定时为 `publishable`，不同于 proposal 自身状态 |
| `priority` | 同长度命中时的优先级 |
| `domain` / `category` | 元数据 |
| `note` | 审核说明或维护备注 |

### `GET /api/v1/translation-term-proposals`

- 用途：查询 proposal 列表。
- 认证：Bearer JWT。
- 查询参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `scope` | `my` | `my`、`pending` 或 `all`；非 admin 只能用 `my` |
| `status` | 无 | `pending`、`approved`、`rejected`、`published` |

### `GET /api/v1/translation-term-proposals/{proposal_id}`

- 用途：查看单条 proposal。
- 权限：operator 只能查看自己提交的 proposal；admin 可查看全部。

### `POST /api/v1/translation-term-proposals/{proposal_id}/approve`

- 用途：admin 审核通过 proposal，并把 changes 合入当前 draft。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 请求体字段：
  - `review_note`：可选审核备注
- 冲突：返回 `409`，`detail.code=translation_term_proposal_conflict`，`detail.conflicts[]` 描述冲突原因。

冲突响应字段：

| 字段 | 说明 |
|---|---|
| `detail.code` | 固定为 `translation_term_proposal_conflict` |
| `detail.message` | 面向审核人的冲突摘要 |
| `detail.conflicts[]` | compatibility-style 结构化 finding |

`detail.conflicts[]` 核心字段：

| 字段 | 说明 |
|---|---|
| `severity` | 固定为 `conflict` |
| `code` | 如 `add_existing_term`、`missing_target_term`、`stale_target_term` |
| `message` | 单条冲突说明 |
| `normalized_source_term` | 标准化后的原文术语 |
| `action` | proposal change action |
| `current_entry` | 当前 draft 中对应 entry 的 payload |
| `observed_entry` | proposal 证据版本中的 entry payload |

### `POST /api/v1/translation-term-proposals/bulk-approve`

- 用途：admin 批量审核通过 proposal，并逐条把 changes 合入当前 draft。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 请求体字段：
  - `proposal_ids`：proposal ID 数组，最多 50 条，不能为空、不能重复
  - `review_note`：可选审核备注
- 语义：
  - 逐条复用单条 `approve` 语义
  - 不做 proposal 内部 partial merge；任意 change 冲突时整条 proposal 失败
  - 允许 proposal 之间 partial success
  - 不触发 publish，也不替代治理页发布流程

### `POST /api/v1/translation-term-proposals/bulk-reject`

- 用途：admin 批量拒绝 proposal。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 请求体字段：
  - `proposal_ids`：proposal ID 数组，最多 50 条，不能为空、不能重复
  - `review_note`：必填拒绝原因
- 语义：
  - 逐条复用单条 `reject` 语义
  - 允许 proposal 之间 partial success

### `POST /api/v1/translation-term-proposals/{proposal_id}/approve-and-publish`

- 用途：admin 审核通过 proposal，发布当前 draft，并把新版本设为默认版本。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 请求体字段：
  - `review_note`：可选审核备注
  - `release_note`：可选发布说明
- 成功后 proposal 状态为 `published`，并回填 `published_translation_term_set_id/version` 和 `published_at`。

### `POST /api/v1/translation-term-proposals/{proposal_id}/reject`

- 用途：admin 拒绝 proposal。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 请求体字段：
  - `review_note`：必填拒绝原因

## 响应模型

`TranslationTermProposalResponse` 核心字段：

| 字段 | 说明 |
|---|---|
| `id` | proposal ID |
| `status` | `pending`、`approved`、`rejected` 或 `published` |
| `submitted_by` | 提交人 |
| `source_job_id/source_file_id` | 来源证据 |
| `observed_translation_term_set_id/version` | 来源 job 绑定版本 |
| `reviewed_by/reviewed_at/review_note` | 审核信息 |
| `published_translation_term_set_id/version` | 发布结果 |
| `changes[]` | 本次 proposal 的变更项 |

`TranslationTermProposalBulkResponse` 核心字段：

| 字段 | 说明 |
|---|---|
| `action` | `approve` 或 `reject` |
| `total` | 请求 proposal 总数 |
| `succeeded` | 成功数量 |
| `failed` | 失败数量 |
| `items[]` | 逐条结果，顺序与请求一致 |

`items[]` 字段：

| 字段 | 说明 |
|---|---|
| `proposal_id` | proposal ID |
| `ok` | 单条是否成功 |
| `status_code` | 单条语义状态码 |
| `error_code` | 失败错误码；成功时为空 |
| `detail` | 失败详情；conflict 时为结构化 conflict payload |
| `proposal` | 成功时返回最新 proposal |

## 常见状态

- `400`：payload 无效、action 不支持、proposal 状态不可审核、缺少拒绝原因，或发布校验失败
- `403`：当前角色无权限查看、审核或发布
- `404`：proposal 或 Translation Term Set 不存在
- `409`：proposal 与当前 draft 冲突
- `503`：未启用 MySQL resource service

## 相关条目

- [translation-term-sets.md](translation-term-sets.md)
- [jobs.md](jobs.md)
- [term-rules.md](term-rules.md)
