---
doc_type: dev-guide
slug: backend-dev-docs-index
component: backend-docs
status: current
summary: 当前 md2word 后端开发文档索引，区分可直接依赖的现行文档与仅保留占位的 deferred 主题。
tags: [backend, docs, onboarding, index]
last_reviewed: 2026-06-30
doc_status: active
last_verified_commit: null
owner: null
verification_scope: >-
  全文用途、原字段与现有入口/命令参数声明的局部静态核对；原历史结果和执行条件保留，未运行命令或重新验收。输入身份及旧说明差异见 ../../.trellis/tasks/archive/2026-11/11-10-documentation-evidence-governance/research/b3-preparation.md。
---

# 后端开发文档索引

本页是后端开发资料导航；阅读具体页面时，以其 `doc_status`、用途和适用范围为准，原推荐次序不赋予草稿或占位页现行合同效力。文档维护规则见 [文档治理说明](../engineering/documentation-governance.md)。

## 推荐阅读顺序

1. [backend-local-setup-and-architecture.md](./backend-local-setup-and-architecture.md)
2. [backend-local-minimal-env-and-commands.md](./backend-local-minimal-env-and-commands.md)
3. [runtime-observability-and-health.md](./runtime-observability-and-health.md)
4. [term-rule-set-versioning-guide.md](./term-rule-set-versioning-guide.md)
5. [translation-profile-and-segment-trace-guide.md](./translation-profile-and-segment-trace-guide.md)
6. [document-ir-v2.md](./document-ir-v2.md)
7. [local-conversion-sandbox.md](./local-conversion-sandbox.md)
8. [local-component-pdf-debugging-implementation-plan.md](./local-component-pdf-debugging-implementation-plan.md)
9. [component-pdf-regression-governance.md](./component-pdf-regression-governance.md)
10. [backend.md](../runbooks/backend.md)
11. API 细节查 [document-jobs.md](../api/document-jobs.md)、[files.md](../api/files.md)、[mineru-callbacks.md](../api/mineru-callbacks.md)、[health.md](../api/health.md)、[templates.md](../api/templates.md)、[term-rule-sets.md](../api/term-rule-sets.md) 和 [translation-profiles.md](../api/translation-profiles.md)。

## 文档分工

| 文档 | 适合什么时候看 | 解决什么问题 |
|---|---|---|
| [backend-local-setup-and-architecture.md](./backend-local-setup-and-architecture.md) | 第一次接手仓库 | 当前 FastAPI 后端结构是什么、主链路怎么走 |
| [backend-local-minimal-env-and-commands.md](./backend-local-minimal-env-and-commands.md) | 只想先跑起来 | 最小 `.env`、启动命令、健康检查怎么打 |
| [runtime-observability-and-health.md](./runtime-observability-and-health.md) | 遇到链路卡住或要排障 | 日志分层、health 字段、metrics、后台 stage 怎么观察 |
| [term-rule-set-versioning-guide.md](./term-rule-set-versioning-guide.md) | 要接入术语规则草稿、发布、设默认或回滚 | Term Rule Set versioned API 的使用步骤、核心概念和 legacy 写保护 |
| [translation-profile-and-segment-trace-guide.md](./translation-profile-and-segment-trace-guide.md) | 要接入翻译配置草稿、发布、设默认、回滚或读取翻译 trace | Translation Profile API 的使用步骤、核心概念和 `translation_trace` 产物读取方式 |
| [document-ir-v2.md](./document-ir-v2.md) | 要迁移或排查 DocumentIR 布局字段 | v2 页面、bbox、role、caption/footnote 布局合同 |
| [local-conversion-sandbox.md](./local-conversion-sandbox.md) | 要用本地 MinerU 结果包调试 Word 转换 | 正式项目作为唯一转换代码源、PyCharm 配置入口、sandbox 审计和样例资产盘点 |
| [local-component-pdf-debugging-implementation-plan.md](./local-component-pdf-debugging-implementation-plan.md) | 要按 direct/en2zh 建立本地电子元器件 PDF 调试闭环 | 本地 `mineru_result` staging、PyCharm preset、direct/en2zh 配置、验收矩阵和后续扩展路线 |
| [component-pdf-regression-governance.md](./component-pdf-regression-governance.md) | 要沉淀电子元器件品牌/分类样例并跑本地回归 | `component_pdf_samples` manifest、MinerU 样例添加、DOCX 回归和人工验收记录 |
| [backend.md](../runbooks/backend.md) | 日常联调或本地运维 | 真实上传、重试、取消、清理本地文件 |
| [document-jobs.md](../api/document-jobs.md) | 联调前端或脚本调用方 | 当前 P0 Files + Document Jobs 主任务合同、下载入口和任务动作 |
| [mineru-callbacks.md](../api/mineru-callbacks.md) | 联调 MinerU callback | callback 鉴权、checksum、allowlist 和状态推进 |
| [health.md](../api/health.md) | 看实例是否 ready | health/live、health/ready、health/metrics 的精确定义 |
| [templates.md](../api/templates.md) | 需要读取默认模板和绑定配置 | 默认模板、layout YAML、subscript YAML 的只读元数据 |
| [term-rule-sets.md](../api/term-rule-sets.md) | 联调术语规则版本管理 | Term Rule Set draft、publish、set-default 和 rollback 合同 |
| [translation-profiles.md](../api/translation-profiles.md) | 联调翻译配置版本管理 | Translation Profile draft、publish、set-default 和 rollback 合同 |

## Deferred 占位主题

下列文档目前只保留“主题占位 + 当前替代入口”，不要把它们当成现行实现规范：

- [term-assets-sql-versioning-tasks.md](./term-assets-sql-versioning-tasks.md)

其余已替代的旧占位页与早期草稿已移除；如需恢复对应主题，须先补齐真实代码/流程依据。
