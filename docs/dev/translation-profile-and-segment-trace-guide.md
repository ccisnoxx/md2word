---
doc_type: dev-guide
slug: translation-profile-and-segment-trace-guide
component: translation-profile-and-segment-trace
status: current
summary: 面向集成方说明如何通过 Translation Profile API 管理翻译配置，并在正式翻译任务中读取 QA 证据。
tags: [backend, translation, resource-versioning, jobs, audit]
last_reviewed: 2026-07-23
doc_status: active
last_verified_commit: null
owner: null
verification_scope: >-
  此前治理记录：全文用途、原字段与现有入口/命令参数声明的局部静态核对；原历史结果和执行条件保留，未运行命令或重新验收。输入身份及旧说明差异见 ../../.trellis/tasks/archive/2026-11/11-10-documentation-evidence-governance/research/b3-preparation.md。
  2026-11-22 仅静态核对并修正 D44-04、D44-05 所列章节/导航；逐条原文、源码入口及修改见 ../../.trellis/tasks/11-22-documentation-code-alignment/research/changes.md。未运行应用、示例命令或产品验收，未改变任务状态；其余历史结论保留原范围。
---

# Translation Profile 与 Segment Trace 指南

本页维护翻译配置版本和片段证据的集成程序，应与 [Translation Profiles API](../api/translation-profiles.md) 及 [Document Jobs API](../api/document-jobs.md) 配合阅读。本批仅核对入口，未逐项验证 trace 内容、各翻译方向或真实模型执行。

## 概述

Translation Profile 把翻译配置从 settings-only 升级为“先改 draft，再发布 immutable version，最后通过默认指针影响后续翻译任务”。MySQL resource mode 下，job 创建会按 `language_pair` 绑定不可变 Translation Profile 版本快照；正式任务通过翻译 QA 接口读取片段、术语与调用摘要；原文/初译对照受调试归档可用性及采用调用绑定限制。旧 Jobs 的 `translation_trace` JSON 不属于正式下载合同。

适用场景：

- 后台管理脚本维护默认翻译模型、命名 Prompt 方案和分批阈值
- 前端管理页接入翻译配置发布流程
- 集成方排查某个 job 的翻译输入、AI 输出和最终渲染文本

## 前置依赖

- 后端需要启用 `JOBS_REPOSITORY_BACKEND=mysql`
- 写接口需要 `X-Admin-Token`
- 写接口可选 `X-Actor-Id`，只作为已通过 admin token 请求的审计操作者标签
- 当前默认 profile ID 按语言对区分：`electronics-en2zh`、`electronics-ru2zh`、`electronics-zh2en`、`electronics-zh2ru`
- 翻译任务仍需要翻译运行时配置可用：`OPENAI_API_KEY` 和 OpenAI SDK。MySQL resource mode 从任务绑定的不可变 profile 读取 Prompt Markdown；`resources/prompts/translation_*.md` 只作为内置 seed 和旧 profile/file/sqlite 兼容来源。
- 测试和本地验证使用 `.venv/bin/python`

file / sqlite backend 下，`/api/v1/translation-profiles` 返回 `503`；未显式选择 profile 的翻译 job 继续使用 settings / `.env` 兼容路径。MySQL resource mode 下，每个翻译 `language_pair` 都需要默认 published profile，或显式传入同语言对的 published profile 版本。

## 快速上手

1. 查看当前 Translation Profile：

```bash
curl -sS http://127.0.0.1:8000/api/v1/translation-profiles \
  -H "Authorization: Bearer ${TOKEN}"
```

2. 更新 draft：

```bash
curl -sS -X PUT \
  http://127.0.0.1:8000/api/v1/translation-profiles/electronics-en2zh/draft \
  -H 'Content-Type: application/json' \
  -H 'X-Admin-Token: <admin-token>' \
  -d '{
    "language_pair": "en2zh",
    "target_language": "zh-CN",
    "domain": "electronics engineering technical document",
    "model": "deepseek-v4-flash",
    "max_pages_per_batch": 20,
    "max_chars_per_batch": 60000,
    "expected_snapshot_hash": "<GET draft 返回的 snapshot_hash>"
  }'
```

3. 发布并设为默认：

```bash
curl -sS -X POST \
  http://127.0.0.1:8000/api/v1/translation-profiles/electronics-en2zh/publish \
  -H 'Content-Type: application/json' \
  -H 'X-Admin-Token: <admin-token>' \
  -d '{"make_default":true}'
```

4. 提交 `en2zh` document job：

```bash
curl -sS -X POST \
  http://127.0.0.1:8000/api/v1/document-jobs \
  -H "Authorization: Bearer ${TOKEN}" \
  -H 'Content-Type: application/json' \
  -d '{
    "source_file_id": "file_uploaded_pdf",
    "mode": "en2zh_pdf_to_word",
    "document_language": "en",
    "translation_profile_id": "electronics-en2zh",
    "translation_profile_version": "2026.05.29-1"
  }'
```

不传 `translation_profile_id` / `translation_profile_version` 时，MySQL resource mode 会绑定当前默认 published profile。

提交其他语言方向时使用对应规范值和 profile。俄译中示例：

```json
{
  "source_file_id": "file_uploaded_pdf",
  "translation_mode": "ru2zh",
  "document_language": "auto",
  "translation_profile_id": "electronics-ru2zh",
  "translation_profile_version": "seed"
}
```

中译英使用 `translation_mode=zh2en`、`document_language=zh`、`electronics-zh2en`；中译俄使用 `translation_mode=zh2ru`、`document_language=zh`、`electronics-zh2ru`。

5. 查看翻译 QA 证据：

```bash
curl -sS \
  http://127.0.0.1:8000/api/v1/document-jobs/<job-id>/translation-qa \
  -H "Authorization: Bearer ${TOKEN}"
```

## 核心概念

| 概念 | 说明 |
|---|---|
| Translation Profile | 一组可发布的翻译配置资源，当前按四个 `language_pair` 分别使用 `electronics-en2zh`、`electronics-ru2zh`、`electronics-zh2en`、`electronics-zh2ru` |
| draft | 可变草稿，更新后不影响已发布版本 |
| published version | 不可变发布版本，写入 `resource_type=translation_profile` |
| default version | 当前默认 published version，翻译 job 创建时会按 `language_pair` 绑定它 |
| 翻译 QA 证据 | 正式接口组装 DocumentIR、AI call log 与可用的 debug archive，不是单件 `translation_trace` artifact |

Translation Profile payload 保存模型、目标语言、领域、分批阈值及多个命名 Prompt 的 Markdown；`prompt_version` 是唯一当前 Prompt ID 指针。payload 不保存 `OPENAI_API_KEY` 或 secret header。

## 接口参考

完整端点参考见 [translation-profiles.md](../api/translation-profiles.md)。

常用端点：

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/api/v1/translation-profiles` | 查看 profile 摘要 |
| `GET` | `/api/v1/translation-profiles/{profile_id}` | 查看 published versions 和默认指针 |
| `GET` | `/api/v1/translation-profiles/{profile_id}/draft` | 查看或初始化 draft |
| `PUT` | `/api/v1/translation-profiles/{profile_id}/draft` | 更新 draft payload |
| `POST` | `/api/v1/translation-profiles/{profile_id}/draft/prompts` | 复制并新建命名 Prompt |
| `PUT` | `/api/v1/translation-profiles/{profile_id}/draft/prompts/{prompt_id}` | 保存 Prompt 名称和 Markdown |
| `POST` | `/api/v1/translation-profiles/{profile_id}/draft/prompts/{prompt_id}/activate` | 设为草稿当前 Prompt |
| `DELETE` | `/api/v1/translation-profiles/{profile_id}/draft/prompts/{prompt_id}` | 受控删除未发布自定义 Prompt |
| `POST` | `/api/v1/translation-profiles/{profile_id}/publish` | 发布 draft |
| `POST` | `/api/v1/translation-profiles/{profile_id}/versions/{version}/set-default` | 切默认版本 |
| `POST` | `/api/v1/translation-profiles/{profile_id}/rollback` | 回滚默认版本 |

legacy `/api/v1/jobs` 曾提供 `translation_trace` 下载入口；当前新联调不要使用它。Document Jobs 工作台通过翻译 QA 证据接口读取可展示的片段、术语 trace 和 AI call 摘要：

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/api/v1/document-jobs/{job_id}/translation-qa` | 查看 P1 beta 翻译 QA 证据摘要 |
| `PATCH` | `/api/v1/document-jobs/{job_id}/translation-qa` | 保存 QA 状态、问题类型和备注 |

## 常见场景

### 只预发布，不影响默认翻译配置

发布时传 `make_default=false`：

```json
{
  "make_default": false
}
```

此时会生成 published version，但默认指针不变。确认后再调用 `set-default`。

### 切换默认 Translation Profile 版本

```bash
curl -sS -X POST \
  http://127.0.0.1:8000/api/v1/translation-profiles/electronics-en2zh/versions/2026.05.29-2/set-default \
  -H 'X-Admin-Token: <admin-token>'
```

后续同 `language_pair` 的翻译 job 会在创建时绑定新的默认版本。已经创建或完成的 job 不会被回写 profile 快照。

### 查看正式翻译 QA 证据

正式接口从 `document_ir`、`ai_call_log` 和 `ai_debug_archive` 组装 QA，不提供单件 `translation_trace` 下载。责任入口为 `app/domains/document_jobs/use_cases/translation_qa.py`，字段合同见 [Document Jobs API](../api/document-jobs.md)。原文/初译对照取决于匹配的调试归档及已采用调用；归档缺失、过期或未绑定时，不能据摘要推断全文证据可用。

旧 Jobs 的 trace JSON 及 `model_input_text` 等字段示例不作为正式接口合同；本地脚本自己的 trace 文件仍按其输出格式读取。

### legacy backend 下保持兼容路径

如果使用 file / sqlite backend，翻译 job 会继续使用 settings / `.env` 的 `OPENAI_MODEL`、`OPENAI_BASE_URL`、`OPENAI_API_KEY` 和翻译分批配置。MySQL resource mode 不走这个 fallback；缺少对应 `language_pair` 的默认 profile 且没有显式版本选择时，job 创建会失败。

### 审计与 actor

以下成功动作会写入 audit event：

| 动作 | audit action | target |
|---|---|---|
| 新建/保存/启用/删除 Prompt | `translation_profile.prompt_*` | `{profile_id}/{prompt_id}` |
| 发布 draft | `translation_profile.publish` | `{profile_id}@{version}` |
| 切默认版本 | `translation_profile.set_default` | `{profile_id}@{version}` |
| 回滚默认指针 | `translation_profile.rollback` | `{profile_id}@{version}` |

审计 actor 来自 `X-Admin-Token` 通过后的 `ActorContext`，可用 `X-Actor-Id` 标记操作者。audit event 不保存 secret、完整 prompt 或 profile payload。

## 已知限制与注意事项

- MySQL resource mode 下，job 创建已接收 `translation_profile_id` / `translation_profile_version`；`direct` 任务传 profile 会返回 `400`。
- file / sqlite backend 下，显式传 `translation_profile_id` 或 `translation_profile_version` 会返回 `503`，未显式选择时继续 settings / `.env` 兼容路径。
- 正式 `DocumentJobRecord` 将不可变资源快照保存在 `request_snapshot.resources`；旧 `JobRecord.resource_snapshot` 仅为兼容/适配模型，不是正式任务的持久化字段。旧任务不会被回填资源快照。
- `translation_mode=direct` 不执行翻译，也不解析默认 Translation Profile。
- 一个 profile draft 可包含多个命名 Prompt，但 `prompt_version` 始终只指向一个当前方案；Prompt 修改只在发布后影响后续任务。
- 正式 job response、普通日志和 debug archive 不保存 system Prompt Markdown；正文保留在不可变 published profile payload 中。
- 当前支持 `en2zh` / `ru2zh` / `zh2en` / `zh2ru` 四种真实翻译路径。

## 相关文档

- [translation-profiles.md](../api/translation-profiles.md)
- [term-rule-set-versioning-guide.md](term-rule-set-versioning-guide.md)
- [backend-local-setup-and-architecture.md](backend-local-setup-and-architecture.md)
