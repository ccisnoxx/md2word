---
doc_status: active
last_verified_commit: null
owner: null
verification_scope: >-
  仅核对产品/运行文档导航、目标与现状边界及历史验收入口；不认证 API、P1/P2 或运行结果。 依据与内容身份：.trellis/tasks/archive/2026-11/11-10-documentation-evidence-governance/research/b1-implementation.md。
---

# md2word

PDF 到 Word 转换与内部工作台项目。当前 P0 发布主链路是：

1. 上传 PDF：`POST /api/v1/files/upload-url` 后 `PUT /api/v1/files/{file_id}/content`
2. 创建任务：`POST /api/v1/document-jobs`，默认 `mode=direct_pdf_to_word`
3. 查询任务：`GET /api/v1/document-jobs/{job_id}` 和 `/events`
4. 下载结果：`GET /api/v1/document-jobs/{job_id}/download-url`

当前 P0 质量门槛聚焦技术 datasheet / 电子文档，不做泛 PDF。Golden Sample 阻塞验收套件是 `tests/fixtures/golden_samples/pdfs/` 下 4 个 OPA228 PDF：`OPA228_P1.pdf`、`OPA228_P2.pdf`、`OPA228_P6.pdf`、`OPA228_P7.pdf`。通过口径是接近原版排版并符合 Word 文档排版标准，最终由 admin 人工签字。

P1 beta 入口是 `mode=en2zh_pdf_to_word`，仍只面向技术 datasheet / 电子文档。P1 关注翻译 QA、术语治理、人工 review 和线上证据闭环，不重做 P0 Word 交付质量线。

P2 入口是内部单租户规模化与外部化：不扩展为 SaaS 或泛 PDF，而是补齐 hostdzire 部署追踪、线上门禁、运维可观测、任务治理和容量治理。P2 线上证据使用 `scripts/ops/run_p2_online_gate.py` 聚合 runtime readiness、metrics、ops alerts、release check、P0 preflight 和 P1 preflight。

## 产品、架构与实施文档

- [文档总入口](docs/README.md)与[文档清单及权威关系](DOCUMENTATION-MANIFEST.md)
- [文档状态与核验规则](docs/engineering/documentation-governance.md)：区分维护状态、实现事实、计划和历史验收。
- 产品范围：[PRD](docs/product/prd.md)、[冻结决策与非目标](docs/product/scope-and-decisions.md)
- 架构：[业务架构](docs/architecture/business-architecture.md)、[系统架构](docs/architecture/system-architecture.md)、[已接受 ADR](docs/decisions/architecture-decisions.md)
- 实施：[总实施计划](docs/implementation/implementation-plan.md)、[当前差距调查入口](docs/implementation/current-gap-analysis.md)
- 任务：[任务定义与依赖](docs/implementation/codex-task-backlog.md)、[执行状态清单](docs/implementation/codex-task-manifest.yaml)、[逐任务提示词](docs/implementation/codex-prompts/README.md)、[Codex/Trellis 执行指南](docs/implementation/codex-execution-guide.md)

PRD 与冻结决策定义产品目标，实施计划和任务清单定义交付步骤；这些文档不表示相关能力已经上线。当前 API 与运行事实仍查阅下方既有文档，代码执行约束遵循 `.trellis/spec/`。任务状态以执行状态清单为准，`review` 表示待人工验收。

文档的 `doc_status` 只表示用途与维护阶段。判断当前能力时，还需核对正文的版本、核验范围和证据；历史报告中的通过结论只适用于所记录的 release/run，不随导航或元数据迁移变成当前版本验收。

## 发布与联调入口

- 后端运行手册：[docs/runbooks/backend.md](docs/runbooks/backend.md)
- 线上优先验证流程：[docs/deploy/online-first-validation-workflow.md](docs/deploy/online-first-validation-workflow.md)
- 正式内部门户说明：[docs/runbooks/internal-portal.md](docs/runbooks/internal-portal.md)
- P0 内部联调步骤：[docs/testing/pdf-to-word-p0-integration-guide.md](docs/testing/pdf-to-word-p0-integration-guide.md)
- Golden Sample 历史验收（release `20d496e`）：[docs/testing/pdf-to-word-golden-sample-acceptance-report.md](docs/testing/pdf-to-word-golden-sample-acceptance-report.md)
- 本地 MinerU PyCharm 配置调试入口：[docs/dev/local-conversion-sandbox.md](docs/dev/local-conversion-sandbox.md)
- 本地电子元器件 direct/en2zh 调试计划：[docs/dev/local-component-pdf-debugging-implementation-plan.md](docs/dev/local-component-pdf-debugging-implementation-plan.md)
- 电子元器件样例回归治理：[docs/dev/component-pdf-regression-governance.md](docs/dev/component-pdf-regression-governance.md)
- API 清单：[docs/api/manifest.yaml](docs/api/manifest.yaml)
- OpenAPI 快照：[docs/api/openapi.json](docs/api/openapi.json)

本地变更阶段只做不依赖真实服务的检查，不在本机启动前端、后端、MySQL、Redis/Celery 或 Playwright smoke：

```bash
.venv/bin/python scripts/ops/check_release.py
```

准生产/生产发布按线上优先验证流程执行：先把本地变更同步到 hostdzire，再对运行中的 API 执行 `check_release.py --runtime-url <api-base-url> --golden-sample-preflight`，随后运行 Golden Sample 真实回归并由 admin 签字。

P1 翻译 beta 在线验证使用独立脚本，不混入 P0 Golden Sample：

```bash
P1_TRANSLATION_BASE_URL="http://127.0.0.1:${MD2WORD_API_BIND_PORT:-18000}" \
P1_TRANSLATION_USERNAME=admin \
P1_TRANSLATION_PASSWORD='<admin-password>' \
.venv/bin/python scripts/ops/run_p1_translation_regression.py --preflight
```

P2 内部单租户线上门禁在 hostdzire 执行：

```bash
P2_ONLINE_BASE_URL="http://127.0.0.1:${MD2WORD_API_BIND_PORT:-18000}" \
P2_ONLINE_PUBLIC_URL="https://md2word.962850.xyz" \
P2_ONLINE_ADMIN_TOKEN="${ADMIN_TOKEN}" \
.venv/bin/python scripts/ops/run_p2_online_gate.py --sync-acceptance
```

`--sync-acceptance` 会把本次 P2 gate 摘要写入 Acceptance Center 的
`acceptance_p2_online_gate_current`，只保存报告路径、blockers、warnings 和运行摘要。

前端工作台位于 `frontend/`。需要单独开发前端时可启动本地 dev server，但它不作为当前 P0 发布验收步骤：

```bash
cd frontend
npm run dev
```

如果是前端本地 UI 任务，需要运行 Playwright smoke 做页面回归，当前项目在 Codex/受限终端环境里应使用**非沙箱方式**启动本机默认浏览器，而不是依赖受限环境内的浏览器启动。推荐命令：

```bash
cd frontend
PW_CHROME_EXECUTABLE_PATH="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
npm run test:smoke -- --grep "operations redesign renders verified desktop, tablet, and mobile screenshots"
```

补充约束：

- 多 viewport 截图 smoke 已按 `60s` 预算设计；不要再把该用例压回 `30s`，否则增加 `1024px` 等额外 viewport 后容易超时。
- 这类本地 smoke 只用于前端改动回归，不作为 P0 发布证据；P0 发布仍按线上优先验证流程在 hostdzire 收集正式证据。

## 本地工作区缓存清理

日常运行单测、回归矩阵或 Playwright smoke 后，可用标准库脚本一键清理本地测试临时文件与缓存：

```bash
# 预览命中项与预计释放空间（不执行删除）
./scripts/dev/clean_workspace_cache.py --dry-run

# 一键清理本地测试临时文件与缓存
./scripts/dev/clean_workspace_cache.py
```

该脚本仅按白名单清理 `tests/tmp` 内容（保留目录与 `.gitkeep`）、`frontend/test-results`、`frontend/playwright-report`、`frontend/coverage`、根目录工具缓存（`.pytest_cache` / `.mypy_cache` / `.ruff_cache`）以及仓库内 `__pycache__`。它不执行任何修改 Git 的命令，严格跳过 `.git`、`stash`、`.venv`、`frontend/node_modules`、`frontend/dist`、`mineru_result`、`var`、`data`、符号链接以及任何受 Git 跟踪/暂存的文件。完整安全边界、退出码及与运维临时目录清理脚本的分工见 [docs/dev/repository-hygiene.md](docs/dev/repository-hygiene.md)。
