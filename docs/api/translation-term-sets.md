---
doc_type: lib-api-ref
entry: translation-term-sets
category: endpoint
status: current
source_files:
  - app/api/v1/router.py
  - app/domains/translation/sets_router.py
  - app/api/dependencies.py
  - app/domains/audit/models.py
  - app/domains/audit/service.py
  - app/domains/translation/term_set_version_service.py
  - app/domains/translation/repository.py
  - app/domains/translation/schemas.py
summary: Translation Term Sets API 在 MySQL resource service 下提供翻译术语 CSV 导入、导出和版本化默认集管理。
tags: [translation, terminology, resource-versioning, api, audit]
last_reviewed: 2026-06-04
doc_status: active
last_verified_commit: null
owner: null
verification_scope: >-
  此前治理记录：全文用途与当前 v1 挂载/声明入口的局部静态核对；未逐字段认证 schema、权限、副作用或真实请求。工作区内容身份及旧说明差异见 ../../.trellis/tasks/archive/2026-11/11-10-documentation-evidence-governance/research/b3-preparation.md。
  2026-11-22 仅静态核对并修正 D08-07 所列章节/导航；逐条原文、源码入口及修改见 ../../.trellis/tasks/11-22-documentation-code-alignment/research/changes.md。未运行应用、示例命令或产品验收，未改变任务状态；其余历史结论保留原范围。
---

# Translation Term Sets API

本页维护翻译术语集版本的 API 参考。本批仅静态核对路由挂载与声明入口，未逐字段复核响应、权限、副作用或真实请求；示例和原验收声明仍按各自记录范围解释。

## 概述

`translation-term-sets` 统一挂在 `/api/v1/translation-term-sets` 下，用于查看翻译术语集、把翻译术语 CSV 导入 SQL draft/seed、从默认或历史版本导出 CSV，并管理 published version 的默认指针。

当前约束：

- 需要 `JOBS_REPOSITORY_BACKEND=mysql`，否则接口返回 `503`
- 第一版每个 `language_pair` 只有一个固定派生 set，例如 `translation-terms-en2zh`
- `translation_terms.csv` 是 seed、导入、导出和备份格式，不是 MySQL mode 运行时真源
- list/detail/draft/read 接口用于管理台展示；mutation 接口保持 admin-only
- 导入默认 `dedupe=reject`，重复 `normalized_source_term` 会拒绝
- admin 可显式使用 `dedupe=keep_first`，保留第一条并返回重复项报告
- CSV 字段或发布前校验失败时不会保存无效 draft
- 导出默认当前默认版本；admin 可传 `version` 导出历史版本
- 发布 draft 后清除 draft 指针；set-default 和 rollback 只切默认指针，不生成新版本
- 默认指针变化只影响后续使用默认配置的新 job；已创建 job 的 `resource_snapshot` 不会被改写
- import/export 成功后写 audit event
- diff、preflight 和 proposal compatibility 是 Admin-only read-only 治理接口，不发布、不修改 draft、不改变 proposal 状态
- draft 行级变更是 Admin-only mutation，只修改 `draft`；仍需发布后才会影响后续默认绑定的新 job

## API 参考

### `GET /api/v1/translation-term-sets`

- 用途：列出当前可管理的 Translation Term Set。
- 成功响应字段：

| 字段 | 说明 |
|---|---|
| `items[].set_id` | Translation Term Set ID |
| `items[].language_pair` | 语言方向 |
| `items[].default_version` | 当前默认 published version |
| `items[].draft_version` | 当前 draft 指针 |
| `items[].version_count` | published version 数量 |
| `items[].default_term_count` | 默认版本术语数 |
| `items[].draft_term_count` | draft 术语数 |
| `items[].snapshot_hash` | 默认版本 snapshot hash |

### `GET /api/v1/translation-term-sets/{set_id}`

- 用途：查看 set 默认指针、draft 指针和 published versions。
- 成功响应字段：

| 字段 | 说明 |
|---|---|
| `set_id` | Translation Term Set ID |
| `language_pair` | 语言方向 |
| `default_version` | 当前默认 published version |
| `draft_version` | 当前 draft 指针 |
| `versions[]` | published versions，不包含 draft |

`versions[]` 包含 `version`、`status`、`term_count`、`snapshot_hash`、`is_default`、`published_by`、`published_at`、`release_note`、`created_at` 和 `updated_at`。

### `GET /api/v1/translation-term-sets/{set_id}/draft`

- 用途：查看当前 draft entries 和发布前校验结果；没有 draft 时从默认版本复制生成。
- 成功响应字段：

| 字段 | 说明 |
|---|---|
| `set_id` | Translation Term Set ID |
| `language_pair` | 语言方向 |
| `version` | 固定为 `draft` |
| `base_version` | draft 基于的默认版本 |
| `term_count` | draft 术语数 |
| `snapshot_hash` | draft snapshot hash |
| `validation` | 发布前校验结果 |
| `entries[]` | draft 术语条目，只读展示 |

### `POST /api/v1/translation-term-sets/{set_id}/draft/changes`

- 用途：对当前 Translation Term Set draft 应用行级 `add`、`update` 或 `delete` 变更。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 行为：
  - 只修改当前 draft，不修改任何 published version。
  - 需要携带 `expected_snapshot_hash`；若服务端当前 draft hash 已变化，返回 `409`，draft 不会保存。
  - `delete` 只从 draft 中移除术语，不做历史版本物理删除。
  - 禁用术语使用 `update` + `status=disabled`，不会从 draft 删除。
  - 更新后可继续通过 `diff`、`preflight` 和 `publish` 进入现有治理流程。

请求体字段：

| 字段 | 说明 |
|---|---|
| `expected_snapshot_hash` | 客户端读取 draft 时拿到的 `snapshot_hash`，用于并发保护。 |
| `reason` | 可选操作原因，写入 audit。 |
| `changes[]` | 非空变更数组。 |
| `changes[].action` | `add`、`update` 或 `delete`。 |
| `changes[].source_term` | 术语唯一键来源；`update` 不支持重命名，重命名需 `delete + add`。 |
| `changes[].target_term` | `add` 必填；`update` 传入时覆盖，不传则保持原值。 |
| `changes[].case_sensitive` | 可选大小写敏感开关。 |
| `changes[].status` | 可选，`editing`、`publishable`、`deprecated`、`active`、`disabled`；行级 `add` 默认 `publishable`，CSV 导入默认仍为 `active`。 |
| `changes[].priority` | 可选优先级。 |
| `changes[].domain` / `category` / `note` | 可选维护元数据。 |

成功响应复用 `TranslationTermSetDraftResponse`，返回更新后的 draft。

失败语义：

- 非 admin 返回 `403`。
- set 不存在返回 `404`。
- 非 MySQL resource service 返回 `503`。
- `expected_snapshot_hash` 过期返回 `409`，响应 `detail.code=draft_snapshot_conflict`，并带有 `expected_snapshot_hash` 和 `actual_snapshot_hash`。
- 重复新增、更新/删除不存在术语、空 `source_term`、空 `target_term` 或非法 `status` 返回 `400`，draft 不保存。

### `GET /api/v1/translation-term-sets/{set_id}/diff`

- 用途：读取 Translation Term Set 两个版本之间的 read-only diff。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 查询参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `base_version` | 当前默认版本 | 对比基准版本。 |
| `target_version` | `draft` | 对比目标版本；没有持久 draft 时使用默认版本的内存视图，不创建 draft。 |

- 响应：`TranslationTermSetDiffResponse`。
- 行为：
  - 不修改 draft。
  - 不发布版本。
  - 不切换默认指针。
  - 不改变 proposal 状态。

关键字段：

| 字段 | 说明 |
|---|---|
| `summary.added` | target 相对 base 新增的 normalized source term 数。 |
| `summary.removed` | target 相对 base 移除的 normalized source term 数。 |
| `summary.changed` | normalized source term 相同但字段变化的术语数。 |
| `summary.unchanged` | 完全未变化的术语数。 |
| `items[].kind` | `added`、`removed`、`changed` 或 `unchanged`。 |
| `items[].changed_fields` | 字段级变化列表，例如 `target_term`、`status`、`note`。 |
| `items[].before` | base 侧术语 payload；新增项为 `null`。 |
| `items[].after` | target 侧术语 payload；移除项为 `null`。 |

### `GET /api/v1/translation-term-sets/{set_id}/preflight`

- 用途：发布前 read-only 预检，汇总 validation、阻断原因和 diff summary。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 查询参数同 `diff`。
- 响应：`TranslationTermSetPreflightResponse`。

关键字段：

| 字段 | 说明 |
|---|---|
| `publish_blocked` | 当前 target 是否因 validation errors 阻断发布。 |
| `blocking_reasons[]` | 阻断发布的人类可读原因。 |
| `validation` | 与 draft validation 同一语义；errors 阻断，warnings 提醒。 |
| `diff_summary` | 与 `diff.summary` 相同的聚合计数。 |

### `GET /api/v1/translation-term-sets/{set_id}/proposal-compatibility`

- 用途：预览 pending Translation Term Proposals 与当前 draft/default 上下文的兼容性。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 查询参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `status` | `pending` | 第一版仅支持 `pending`。 |

- 响应：`TranslationTermProposalCompatibilityResponse`。
- 行为：
  - 不 approve proposal。
  - 不 reject proposal。
  - 不 publish draft。
  - 不修改 draft entries。

关键字段：

| 字段 | 说明 |
|---|---|
| `summary.compatible` | 可安全进入人工审核的 proposal 数。 |
| `summary.warning` | 有 warning 但未发现冲突的 proposal 数。 |
| `summary.conflict` | 当前 draft 下存在结构化冲突的 proposal 数。 |
| `items[].compatibility` | `compatible`、`warning` 或 `conflict`。 |
| `items[].conflicts[]` | 结构化冲突，包含 `code`、`message`、`normalized_source_term`、`action`、`current_entry`、`observed_entry`。 |
| `items[].warnings[]` | 结构化 warning，例如 `stale_observed_version`。 |

### `POST /api/v1/translation-term-sets/{set_id}/import`

- 用途：导入 Translation Term Set CSV 到 draft，或在缺少默认版本时做 seed 初始化。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 请求体字段：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `csv_text` | 无 | CSV 正文 |
| `target` | `draft` | `draft` 或 `seed` |
| `dedupe` | `reject` | `reject` 或 `keep_first` |

CSV 支持基础 seed 四列：

```csv
language_pair,source_term,target_term,version
en2zh,ADC,模数转换器,v1
```

也支持扩展列：

```csv
language_pair,source_term,target_term,version,case_sensitive,status,priority,domain,category,note
en2zh,FPGA,现场可编程门阵列,draft,false,active,5,electronics,chip,first
```

成功响应字段：

| 字段 | 说明 |
|---|---|
| `target` | 导入目标 |
| `set_id` | Translation Term Set ID |
| `language_pair` | 语言方向 |
| `version` | `draft` 或 seed 发布版本 |
| `term_count` | 导入后的术语数 |
| `snapshot_hash` | draft/seed 快照 hash |
| `validation` | 发布前校验结果 |
| `import_report` | 去重报告 |

`import_report.duplicates[]` 会列出被 `keep_first` 丢弃的重复行，包含 `row_number`、`kept_row_number`、`source_term` 和 `normalized_source_term`。

失败语义：

- `dedupe=reject` 发现重复 `normalized_source_term` 时返回 `400`，不会保存 draft。
- CSV 缺少必填列、字段为空、布尔/整数/status 字段非法，或 `language_pair` 与目标 set 不匹配时返回 `400`，不会保存 draft。
- `dedupe=keep_first` 成功时只导入第一条重复项，并通过 `import_report.duplicates[]` 告知被丢弃行，供前端展示和人工复核。

### `GET /api/v1/translation-term-sets/{set_id}/export`

- 用途：导出当前默认或指定历史版本为 CSV。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 查询参数：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `version` | 当前默认版本 | 指定要导出的 published version |

成功响应：

```json
{
  "manifest": {
    "set_id": "translation-terms-en2zh",
    "language_pair": "en2zh",
    "version": "v1",
    "format": "csv",
    "exported_at": "2026-06-02T00:00:00Z",
    "exported_by": "admin"
  },
  "csv_text": "language_pair,source_term,target_term,version,..."
}
```

manifest 作为旁路元信息返回，不写入 CSV 正文，避免破坏现有 CSV 读取器。

### `POST /api/v1/translation-term-sets/{set_id}/publish`

- 用途：发布当前 draft。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 请求体字段：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `make_default` | `true` | 发布后是否设为默认版本 |
| `release_note` | `null` | 发布说明 |

成功响应为单个 `TranslationTermSetVersionResponse`。

### `POST /api/v1/translation-term-sets/{set_id}/versions/{version}/set-default`

- 用途：把指定 published version 设为默认版本。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 成功响应为单个 `TranslationTermSetVersionResponse`。
- 语义边界：只更新 Translation Term Set 默认指针；不修改、删除或重写任何 published version，也不改变已创建 job 的 `resource_snapshot.translation_term_set`。

### `POST /api/v1/translation-term-sets/{set_id}/rollback`

- 用途：rollback 默认指针到指定 published version；不生成新版本。
- 认证：Bearer admin JWT；兼容 legacy `X-Admin-Token`
- 请求体字段：

| 字段 | 说明 |
|---|---|
| `version` | 要回滚到的 published version |

成功响应为单个 `TranslationTermSetVersionResponse`。

rollback 是运维语义更强的 set-default：它只把默认指针切回指定 published version，不生成补丁版本，不归档历史版本，不删除 CSV 或条目，也不改变已创建 job 的 `resource_snapshot.translation_term_set`。

## 常见状态

- `400`：CSV 字段缺失、字段值非法、重复项未显式去重、`set_id` 与 `language_pair` 不匹配、seed 初始化条件不满足、proposal compatibility 不支持的 status，或 set-default/rollback 指向非 published 版本
- `403`：admin-only 接口缺少或未通过 Bearer admin JWT / legacy `X-Admin-Token`
- `404`：Translation Term Set、指定版本或 diff/preflight base/target 版本不存在
- `503`：未启用 MySQL resource service

## 相关条目

- [translation-term-proposals.md](translation-term-proposals.md)
- [translation-profiles.md](translation-profiles.md)
- [jobs.md](jobs.md)
