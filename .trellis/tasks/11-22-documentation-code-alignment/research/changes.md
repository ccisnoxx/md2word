# 文档修正记录

## 已完成116条，保留2处基线历史证据缺口

本阶段按 `repair-plan.json` 修正 **116/116** 条 `action=repair`，涉及 **64 份原说明 + 1 份直接依赖合并阅读版**，没有 deferred。逐条准确原文、查找/举证身份、实际移除文本、替代维护入口和当前行号保存在 [changes.json](changes.json)。代码偏离、待定与剔除条目未转为修文；39条非 repair 原引文逐字保留。

## 删除与替代的重点

- 删除失效的单体 service/schema/evidence 私有路径、重复 MySQL 目录项、旧 trace JSON 字段示例、无效 tag/子命令和本项目可误执行的上游 rsync --delete 示例；导航转到真实 use_cases、schema/view 包、renderer 证据 owner 或 CLI 接口。
- 修正健康字段、有效配置来源、callback/轮询与事件、术语五态/作用域、正式文件根和翻译阶段等已举证细节。保留 admin、安全、CAS、失败关闭、真实环境门与历史 IR 兼容要求。
- 历史报告只补勘误/最终决定导航或修真实相对链接；初始运行文字、日期、版本、文件身份与原任务状态保留。字体专项的原要求保留，已定位覆盖和未定位覆盖分别写明。
- 更新36份原说明和合并阅读版的当前 `verification_scope`，将旧“仅追加治理/正文未改”范围标为此前记录；当前只声明本次实际覆盖的章节，不刷新 owner、旧核验提交、原报告日期或产品完成状态。

## 逐条修正映射

| ID | 实际文件与当前行号 | 修正内容 |
|---|---|---|
| D07-03 | [docs/api/document-jobs.md](../../../../docs/api/document-jobs.md) · 11 | source_files 改为正式用例装配入口。 |
| D07-04 | [docs/api/document-jobs.md](../../../../docs/api/document-jobs.md) · 465 | 仅修正 delete-preview 的 HTTP 准入错误码，保留权限与终态约束。 |
| D07-05 | [docs/api/files.md](../../../../docs/api/files.md) · 57 | 明确上传不支持预绑定。 |
| D07-06 | [docs/api/health.md](../../../../docs/api/health.md) · 220, 235, 259 | 修正 Prompt 聚合存在性及同段解释。 |
| D07-07 | [docs/api/health.md](../../../../docs/api/health.md) · 228–231, 257 | 改为有效 Provider 配置语义，不再回显环境变量。 |
| D07-08 | [docs/api/health.md](../../../../docs/api/health.md) · 264 | 删除已不存在的 callback URL 告警与错误因果。 |
| D07-09 | [docs/api/health.md](../../../../docs/api/health.md) · 266 | UID 排障改为共享有效绑定。 |
| D07-10 | [docs/api/mineru-callbacks.md](../../../../docs/api/mineru-callbacks.md) · 116, 118, 173 | 修正 checksum 的 UID 来源及错误表，保留算法、checksum 与 seed 约束。 |
| D07-11 | [docs/api/mineru-callbacks.md](../../../../docs/api/mineru-callbacks.md) · 160, 167 | 移除正式 DocumentJob 对 legacy 状态字段的更新承诺。 |
| D07-12 | [docs/api/mineru-callbacks.md](../../../../docs/api/mineru-callbacks.md) · 162 | 改为实际异步失败事件及条件。 |
| D07-13 | [docs/api/ops.md](../../../../docs/api/ops.md) · 60–61 | 只纠正 Slack pilot 已实现；保留 B05 和其他能力阻断。 |
| D07-14 | [docs/api/templates.md](../../../../docs/api/templates.md) · 285–286 | 改用正式模板字段并保留无版本服务限制。 |
| D08-01 | [docs/api/term-rules.md](../../../../docs/api/term-rules.md) · 46, 339–340 | 区分正式 global CRUD 与 legacy import/sync-files，保留 admin 和版本治理。 |
| D08-02 | [docs/api/term-rules.md](../../../../docs/api/term-rules.md) · 339–340 | 按实际 active/scope/规范化键描述唯一性。 |
| D08-03 | [docs/api/term-rules.md](../../../../docs/api/term-rules.md) · 268 | 补齐查询与响应的 published，不改变专用 scope。 |
| D08-05 | [docs/api/translation-term-proposals.md](../../../../docs/api/translation-term-proposals.md) · 70 | update 译文改为真实可选语义。 |
| D08-06 | [docs/api/translation-term-proposals.md](../../../../docs/api/translation-term-proposals.md) · 72 | 补全变更条目的五态及 add 默认。 |
| D08-07 | [docs/api/translation-term-sets.md](../../../../docs/api/translation-term-sets.md) · 121 | 补全行级五态并区分 CSV 默认。 |
| D08-08 | [docs/api/translation-profiles.md](../../../../docs/api/translation-profiles.md) · 92 | 区分发布后显式绑定与默认指针。 |
| D37-01 | [.agents/skills/trellis-break-loop/SKILL.md](../../../../.agents/skills/trellis-break-loop/SKILL.md) · 184 | 移除用户项目无条件上游同步要求，保留项目 Spec 更新。 |
| D37-02 | [.agents/skills/trellis-channel/SKILL.md](../../../../.agents/skills/trellis-channel/SKILL.md) · 51 | 保留系统完成事件等待，删除已移除 tag 参数与保留标签解释。 |
| D37-03 | [.agents/skills/trellis-channel/SKILL.md](../../../../.agents/skills/trellis-channel/SKILL.md) · 49 | 删除不必要且错误的内部桶名，保留 scope 用法。 |
| D37-04 | [.agents/skills/trellis-channel/references/progress-debugging.md](../../../../.agents/skills/trellis-channel/references/progress-debugging.md) · 136 | 删除无效中断等待示例，不杜撰替代完成信号。 |
| D37-05 | [.agents/skills/trellis-channel/references/progress-debugging.md](../../../../.agents/skills/trellis-channel/references/progress-debugging.md) · 151 | 从 messages 筛选器列表移除 --tag。 |
| D37-06 | [.agents/skills/trellis-channel/references/progress-debugging.md](../../../../.agents/skills/trellis-channel/references/progress-debugging.md) · 175 | 修正 forum 查看语法。 |
| D37-07 | [.agents/skills/trellis-channel/references/progress-debugging.md](../../../../.agents/skills/trellis-channel/references/progress-debugging.md) · 178 | 修正 thread 查看语法。 |
| D37-08 | [.agents/skills/trellis-channel/references/progress-debugging.md](../../../../.agents/skills/trellis-channel/references/progress-debugging.md) · 157, 183–184 | 更正 context 为频道/线程持久上下文，不再声称待收 inbox。 |
| D37-09 | [.agents/skills/trellis-channel/references/workers.md](../../../../.agents/skills/trellis-channel/references/workers.md) · 156, 161 | 普通消息示例移除 --tag question。 |
| D37-10 | [.agents/skills/trellis-channel/references/workers.md](../../../../.agents/skills/trellis-channel/references/workers.md) · 131–134, 150–153, 250 | 同步三处 interrupt 事件说明，区分请求与运行时结果。 |
| D37-11 | [.agents/skills/trellis-channel/references/workflows.md](../../../../.agents/skills/trellis-channel/references/workflows.md) · 67 | 结果读取去掉无效 final_answer tag。 |
| D37-12 | [.agents/skills/trellis-channel/references/command-reference.md](../../../../.agents/skills/trellis-channel/references/command-reference.md) · 202–206 | 纠正中断命令输出事件和异步 supervisor 职责。 |
| D37-13 | [.agents/skills/trellis-channel/references/command-reference.md](../../../../.agents/skills/trellis-channel/references/command-reference.md) · 430–431 | title 改为 channel 事件的 action。 |
| D37-16 | [.agents/skills/trellis-channel/references/workers.md](../../../../.agents/skills/trellis-channel/references/workers.md) · 89 | 补全已接受的受信根边界，不变更任何信任配置。 |
| D37-17 | [.agents/skills/trellis-meta/references/customize-local/change-skills-or-commands.md](../../../../.agents/skills/trellis-meta/references/customize-local/change-skills-or-commands.md) · 8–9, 11, 19, 52, 54, 56–60 | ownership 分类补齐受托管单文件 workflow/command-as-skill，不按四个名字排他判断。 |
| D37-18 | [.agents/skills/trellis-meta/SKILL.md](../../../../.agents/skills/trellis-meta/SKILL.md) · 67 | 更正标准 dispatch 值与兼容别名。 |
| D37-19 | [.agents/skills/trellis-meta/references/local-architecture/bundled-skills.md](../../../../.agents/skills/trellis-meta/references/local-architecture/bundled-skills.md) · 112 | 删除不支持的小写占位符示例。 |
| D37-20 | [.agents/skills/trellis-meta/references/customize-local/change-task-lifecycle.md](../../../../.agents/skills/trellis-meta/references/customize-local/change-task-lifecycle.md) · 76 | 不存在的本地 CLI Spec 改为实际 writer 源码。 |
| D37-21 | [.agents/skills/trellis-channel/references/workers.md](../../../../.agents/skills/trellis-channel/references/workers.md) · 199–201 | idle TTL 改为连续 idle 时间，不按最后活动年龄。 |
| D36-01 | [.trellis/workspace/index.md](../../../workspace/index.md) · 18 | 移除个人 workspace 内的任务树，说明根任务目录与归档路径。 |
| D36-02 | [.trellis/workspace/index.md](../../../workspace/index.md) · 27 | 删除 none yet 占位，不再复制易漂移计数和日期。 |
| D38-01 | [.agents/skills/trellis-session-insight/references/triggering-patterns.md](../../../../.agents/skills/trellis-session-insight/references/triggering-patterns.md) · 44, 83 | 移除两处不被消费的 --task，说明项目过滤不等于任务关联。 |
| D38-02 | [.agents/skills/trellis-session-insight/references/cli-quick-reference.md](../../../../.agents/skills/trellis-session-insight/references/cli-quick-reference.md) · 19 | 枚举对齐当前已安装 0.6.15，不声称实际恢复通过。 |
| D38-06 | [.codex/skills/ui-ux-pro-max/SKILL.md](../../../../.codex/skills/ui-ux-pro-max/SKILL.md) · 53, 64, 72, 81, 97, 115, 168, 177, 180, 186, 199, 202 | 修正仓库根运行的12处 UI Skill 示例入口。 |
| D38-07 | [.codex/skills/ui-ux-pro-max/SKILL.md](../../../../.codex/skills/ui-ux-pro-max/SKILL.md) · 75–77, 85, 88, 90 | 持久化输出与后续读取均补项目 slug，保留页面覆盖层级。 |
| D38-08 | [.codex/skills/ui-ux-pro-max/SKILL.md](../../../../.codex/skills/ui-ux-pro-max/SKILL.md) · 137 | 删除不接受的 prompt 搜索域，不改 CLI。 |
| D38-09 | [.trellis/spec/backend/database-guidelines.md](../../../spec/backend/database-guidelines.md) · 93 | 删除已拆除 service 的私有 helper 清单，保留读取会话保证。 |
| D38-10 | [.trellis/spec/backend/database-guidelines.md](../../../spec/backend/database-guidelines.md) · 188 | 明确摘要列映射，不改变 payload、同步写入、CAS 与回填合同。 |
| D38-11 | [.trellis/spec/backend/directory-structure.md](../../../spec/backend/directory-structure.md) · 122 | 改为共用 renderer 核心与证据门，不强制旧 bytes 包装入口。 |
| D38-12 | [.trellis/spec/backend/document-job-mode-contract.md](../../../spec/backend/document-job-mode-contract.md) · 86 | 修正阶段推进集中 owner，保留状态和恢复合同。 |
| D41-01 | [.trellis/workflow.md](../../../workflow.md) · 70 | 移除未注册 create-pr 命令；不新增 PR 流程。 |
| D41-03 | [.trellis/workflow.md](../../../workflow.md) · 683, 687, 689–692 | 生命周期 hook 示例改为真实项目 YAML 入口，保留四事件和 finish 语义。 |
| D41-04 | [.trellis/workflow.md](../../../workflow.md) · 138, 699, 701–702 | 移除两处不存在的 CLI Spec 指针，改为本地实际计算入口。 |
| D41-05 | [.trellis/workflow.md](../../../workflow.md) · 701–702 | 修正 breadcrumb parser 实际路径，不改 hook。 |
| D41-06 | [.trellis/spec/guides/code-reuse-thinking-guide.md](../../../spec/guides/code-reuse-thinking-guide.md) · 410 | 给模板同步限定上游源码范围，删除本项目可误执行的 --delete 示例。 |
| D39-01 | [.trellis/spec/backend/error-handling.md](../../../spec/backend/error-handling.md) · 67, 73 | 移除残留 ApiError 业务层推荐，与本篇中央分层合同一致。 |
| D39-02 | [.trellis/spec/backend/error-handling.md](../../../spec/backend/error-handling.md) · 79 | 区分类别状态映射、正式用例具体码与 API fallback。 |
| D39-03 | [.trellis/spec/backend/error-handling.md](../../../spec/backend/error-handling.md) · 90 | 仅修正 MinerU 默认工厂名，不变更结果 URL 安全要求。 |
| D39-04 | [.trellis/spec/backend/error-handling.md](../../../spec/backend/error-handling.md) · 237–244 | 示意批次改用 build_translation_plan（含 batch_id_prefix）及 item_ids 映射；保留实际编码预算、共享准备/校验与全批成功后回填。 |
| D39-05 | [.trellis/spec/backend/quality-guidelines.md](../../../spec/backend/quality-guidelines.md) · 57 | 区分 Poppler 开发告警与生产阻断。 |
| D39-06 | [.trellis/spec/backend/template-layout-configuration.md](../../../spec/backend/template-layout-configuration.md) · 160–161 | 纠正字体测试责任路径并如实标注未证实的完整四槽位覆盖。 |
| D39-07 | [.trellis/spec/backend/template-layout-configuration.md](../../../spec/backend/template-layout-configuration.md) · 160–161 | 移除术语测试的错误字体归属，保留语言 override 要求及证据缺口。 |
| D40-01 | [.trellis/spec/backend/word-generation-rules.md](../../../spec/backend/word-generation-rules.md) · 113 | 删除 converter 失效私有方法，保留保真规则。 |
| D40-02 | [.trellis/spec/backend/word-generation-rules.md](../../../spec/backend/word-generation-rules.md) · 142 | 以 read_same_document_layout(content_list_path, *, policy) 读取唯一同文档布局，再以 find_merged_paragraphs(payload) 计算证明；保留唯一绑定和完整性要求。 |
| D40-03 | [.trellis/spec/backend/word-generation-rules.md](../../../spec/backend/word-generation-rules.md) · 217 | 修正横向节方向判据，不允许宽表自行横向。 |
| D40-04 | [.trellis/spec/backend/word-generation-rules.md](../../../spec/backend/word-generation-rules.md) · 356 | 自动列表责任改为策略计划与 writer。 |
| D40-05 | [.trellis/spec/backend/word-generation-rules.md](../../../spec/backend/word-generation-rules.md) · 404 | 移除不存在拆注释函数，区分原生与兼容 writer。 |
| D40-06 | [.trellis/spec/backend/word-generation-rules.md](../../../spec/backend/word-generation-rules.md) · 418 | 补宽表额外缩字的配置前提。 |
| D40-07 | [.trellis/spec/backend/word-generation-rules.md](../../../spec/backend/word-generation-rules.md) · 697 | 改为逻辑表计划单元对账，保留源片段唯一与缺失阻断。 |
| D40-09 | [.trellis/spec/backend/word-generation-rules.md](../../../spec/backend/word-generation-rules.md) · 785 | 只修正 basename 资产风险断言，保留前半句布局绑定缺口。 |
| D40-10 | [.trellis/spec/backend/word-generation-rules.md](../../../spec/backend/word-generation-rules.md) · 791 | 撤销对全部新翻译的旧注释缺口，保留历史源件差异。 |
| D43-01 | [docs/dev/backend-local-setup-and-architecture.md](../../../../docs/dev/backend-local-setup-and-architecture.md) · 37–38 | 修正 API 组合层 schema 所有者。 |
| D43-02 | [docs/dev/backend-local-setup-and-architecture.md](../../../../docs/dev/backend-local-setup-and-architecture.md) · 84 | 移除 app/core 下不存在的模型文件清单。 |
| D43-03 | [docs/dev/backend-local-minimal-env-and-commands.md](../../../../docs/dev/backend-local-minimal-env-and-commands.md) · 78 | 修正最小环境的内置模板清单路径。 |
| D43-04 | [docs/dev/backend-local-minimal-env-and-commands.md](../../../../docs/dev/backend-local-minimal-env-and-commands.md) · 115, 117 | 区分本页自选 data 与代码默认 var。 |
| D43-05 | [docs/dev/backend-local-minimal-env-and-commands.md](../../../../docs/dev/backend-local-minimal-env-and-commands.md) · 126, 128–129 | 删除旧 stage store 的 readiness 期待及相邻装配误导。 |
| D43-06 | [docs/dev/backend-local-minimal-env-and-commands.md](../../../../docs/dev/backend-local-minimal-env-and-commands.md) · 106, 112 | 替换旧 ops 认证建议，邻近 legacy 配置明确身份。 |
| D43-07 | [docs/deploy/p0-docker-deployment.md](../../../../docs/deploy/p0-docker-deployment.md) · 204 | 登录错误改为 JWT 与受管用户条件，保留空库导入要求。 |
| D43-08 | [docs/deploy/p0-docker-deployment.md](../../../../docs/deploy/p0-docker-deployment.md) · 207–208 | 分离 readiness 与 payload 验签阶段，并同步轮询模式说明。 |
| D43-09 | [docs/dev/document-ir-v2.md](../../../../docs/dev/document-ir-v2.md) · 89–95 | 区分可翻译注释文本与结构不变量，保留无 scope 历史源件合同。 |
| D43-10 | [docs/dev/backend-local-minimal-env-and-commands.md](../../../../docs/dev/backend-local-minimal-env-and-commands.md) · 128–129, 132 | 正式 local_file 根改为 Files owner，保留资源快照目录。 |
| D44-01 | [docs/dev/repository-hygiene.md](../../../../docs/dev/repository-hygiene.md) · 27 | 精确区分工作树读取失败与输入/Git 扫描错误。 |
| D44-02 | [docs/dev/term-rule-set-versioning-guide.md](../../../../docs/dev/term-rule-set-versioning-guide.md) · 48–49 | 为规则集读取 curl 补 JWT。 |
| D44-03 | [docs/dev/term-rule-set-versioning-guide.md](../../../../docs/dev/term-rule-set-versioning-guide.md) · 92 | 删除固定 data 路径，指向 Settings。 |
| D44-04 | [docs/dev/translation-profile-and-segment-trace-guide.md](../../../../docs/dev/translation-profile-and-segment-trace-guide.md) · 6, 23, 127, 182, 184, 186, 209–210, 212 | 移除旧 trace JSON/虚构字段的当前合同表述，改指 QA owner 和证据可用性。 |
| D44-05 | [docs/dev/translation-profile-and-segment-trace-guide.md](../../../../docs/dev/translation-profile-and-segment-trace-guide.md) · 209–210 | 修正正式任务资源快照位置，保留旧件不回填。 |
| D44-06 | [docs/dev/runtime-observability-and-health.md](../../../../docs/dev/runtime-observability-and-health.md) · 189 | 用正式阶段与批次事件排障。 |
| D44-07 | [docs/runbooks/backend.md](../../../../docs/runbooks/backend.md) · 277, 299 | 同步新任务阶段及旧在途兼容边界。 |
| D44-08 | [docs/runbooks/backend.md](../../../../docs/runbooks/backend.md) · 222 | 为联合预检显式绑定同一 Golden/runtime URL。 |
| D44-10 | [docs/testing/pdf-to-word-p0-integration-guide.md](../../../../docs/testing/pdf-to-word-p0-integration-guide.md) · 135 | 预检和真实回归均显式继承 API_BASE_URL。 |
| D44-11 | [tests/fixtures/golden_samples/README.md](../../../../tests/fixtures/golden_samples/README.md) · 14 | 回归输出与夹具源资产分离，明确默认和覆盖。 |
| D44-13 | [tests/fixtures/component_pdf_samples/README.md](../../../../tests/fixtures/component_pdf_samples/README.md) · 54 | 清除本地闭环残留的 conversion-only 指令。 |
| D12-01 | [.trellis/tasks/archive/2026-08/08-18-fix-layout-formula-image-caption/research/sc2167-analysis.md](../../archive/2026-08/08-18-fix-layout-formula-image-caption/research/sc2167-analysis.md) · 75 | 保留初次历史原文，补明确后续撤回结论的入口。 |
| D18-01 | [.trellis/tasks/archive/2026-11/11-02-partial-success-page-degradation/prd.md](../../archive/2026-11/11-02-partial-success-page-degradation/prd.md) · 48 | 标明初始 AC4 已被 D2' 取代，不重写历史决定。 |
| D18-02 | [.trellis/tasks/archive/2026-11/11-06-table-placeholder-failure-diagnostics/research/word-generation-rules-excerpt.md](../../archive/2026-11/11-06-table-placeholder-failure-diagnostics/research/word-generation-rules-excerpt.md) · 11 | 仅修复历史节选的规范导航。 |
| D23-01 | [.trellis/tasks/archive/2026-11/11-14-rnd-504-word-preview-compat-runbook/design.md](../../archive/2026-11/11-14-rnd-504-word-preview-compat-runbook/design.md) · 17 | 仅修复 B1 合同相对路径，不提升兼容或恢复资格。 |
| D24-01 | [.trellis/tasks/archive/2026-11/11-15-template-yaml-publication-contract/prd.md](../../archive/2026-11/11-15-template-yaml-publication-contract/prd.md) · 13, 20, 27 | 修复六处归档源码相对链接，删除易漂移的旧行号锚点，保留历史正文。 |
| D24-02 | [.trellis/tasks/archive/2026-11/11-15-template-yaml-publication-contract/prd.md](../../archive/2026-11/11-15-template-yaml-publication-contract/prd.md) · 13 | 修正归档 PRD 同级任务链接，不变更验收结论。 |
| D28-01 | [docs/design/docx-rendering-template-design.md](../../../../docs/design/docx-rendering-template-design.md) · 34–35 | 当前模块树改为维护中的聚合证据与完整性门。 |
| D28-02 | [docs/design/docx-rendering-template-design.md](../../../../docs/design/docx-rendering-template-design.md) · 92 | 区分当前原生计划与旧展开产物认证，保留公式不丢失。 |
| D29-01 | [docs/implementation/codex-prompts/CON-101.md](../../../../docs/implementation/codex-prompts/CON-101.md) · 87, 209；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D29-02 | [docs/implementation/codex-prompts/CON-102.md](../../../../docs/implementation/codex-prompts/CON-102.md) · 89–90, 211–212；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D29-03 | [docs/implementation/codex-prompts/CON-102.md](../../../../docs/implementation/codex-prompts/CON-102.md) · 89–90, 211–212；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D29-04 | [docs/implementation/codex-prompts/CON-103.md](../../../../docs/implementation/codex-prompts/CON-103.md) · 88, 210；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D29-05 | [docs/implementation/codex-prompts/CON-103.md](../../../../docs/implementation/codex-prompts/CON-103.md) · 90, 212；同步合并副本 | 删除不存在且已被相邻 persistence/** 覆盖的重复导航。 |
| D29-06 | [docs/implementation/codex-prompts/CON-104.md](../../../../docs/implementation/codex-prompts/CON-104.md) · 86, 207；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D29-07 | [docs/implementation/codex-prompts/CON-104.md](../../../../docs/implementation/codex-prompts/CON-104.md) · 88, 209；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D30-01 | [docs/implementation/codex-prompts/QA-602.md](../../../../docs/implementation/codex-prompts/QA-602.md) · 89, 210；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D30-02 | [docs/implementation/codex-prompts/QA-604.md](../../../../docs/implementation/codex-prompts/QA-604.md) · 89, 208；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D31-01 | [docs/implementation/codex-prompts/QA-607.md](../../../../docs/implementation/codex-prompts/QA-607.md) · 87, 207；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D31-02 | [docs/implementation/codex-prompts/REL-704.md](../../../../docs/implementation/codex-prompts/REL-704.md) · 91, 214；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D31-03 | [docs/implementation/codex-prompts/RND-501.md](../../../../docs/implementation/codex-prompts/RND-501.md) · 87, 206；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D32-01 | [docs/implementation/codex-prompts/RND-505.md](../../../../docs/implementation/codex-prompts/RND-505.md) · 86, 204；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D32-02 | [docs/implementation/codex-prompts/TAB-307.md](../../../../docs/implementation/codex-prompts/TAB-307.md) · 86, 205；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D33-03 | [docs/implementation/codex-prompts/TR-406.md](../../../../docs/implementation/codex-prompts/TR-406.md) · 88, 208；同步合并副本 | 更新两阶段提示词中的当前源码调查入口；原目标、AC、状态和依赖保持。 |
| D33-04 | [docs/implementation/current-gap-analysis.md](../../../../docs/implementation/current-gap-analysis.md) · 81 | 修复历史调查源码入口并明示原单文件名，保留原核验范围。 |

| D30-03 | [docs/implementation/codex-prompts/QA-602.md](../../../../docs/implementation/codex-prompts/QA-602.md) · 88, 209；同步合并副本 | 补修 QA-602 调查/实施两处退役 service.py 导航为 quality_review.py 与共享 review_writer.py；同步合并版，目标、AC、原依赖不变。 |

## 合并副本与原依赖边界

12份维护源的16个修正条目同步到 `docs/implementation/codex-task-prompts-all-in-one.md`。按照 D27 方法去除各维护源 frontmatter/治理导语，保留 README 的46个导航重定位和34→30空格箭头缩进例外。全部47块逐字一致，另外35块保持原内容。TR-406旧依赖及 D33-01/02 原文保持；没有借导航修正重写依赖或完成状态。

## 实际文本与结构检查

以下原检查在115条修正阶段执行；D30-03补修只追加相关文本/合并/记录检查。其余输入未变，直接复用原结果。

- **git diff -- `<实际修改的65份说明路径>`（分组完整审读；合并副本对照维护源）**：已审读实际 diff，保留全部设计、历史与未修候选的原文；自检发现的同步文案问题已在冻结前局部修正。
- **git diff --check -- `<repair-plan.allowed_repair_paths + allowed_dependent_paths>`**：通过，无空白错误。
- **.venv/bin/python /tmp/md2word_doc_checks.py**：115/115 repair 唯一映射；65份实际修改说明均在允许列表；41份 frontmatter 严格解析（无重复键、原 owner/核验提交未改变）；39条非 repair 原引文逐字保留；197处可见 Markdown 链接检查，25处新增/改目标链接全部有效；2处 Git 基线既有历史资料断链，详见 gaps；代码围栏闭合状态未引入变化。
- **Python 内联按 discovery-D27.json 的47区块边界同步12份维护源，并按当前围栏外H1重分块逐字比较**：47/47 完全一致。维护源去除 frontmatter 与治理用途导语；README 46个相对链接按目录重定位、blocked箭头缩进34→30空格。未变更35个其他区块；保留TR-406原旧依赖边界。
- **.venv/bin/python ${DEVELOPER_HOME}/.codex/skills/.system/skill-creator/scripts/quick_validate.py `<skill-directory>`**：4/4 返回 Skill is valid!；只检查技能说明结构，不执行工作流或CLI示例。
- **git status --short；Python 直接比较 baseline.protected_snapshot_dir 的原字节与当前四条受保护路径**：实际跟踪差异为65份本次说明+4条原有脏文件；三份原有文件逐字节未变，原删除 task.json 仍不存在，无代码/配置/运行输入或私密文件新增改动。
- **git cat-file -e HEAD:`<两条历史 receipt 解析目标>`**：两目标均不存在（非零）；确认是基线已有历史资料缺口，不算本次新引入，也不据此产生代码矛盾结论。

- **最终交付记录核对**：`changes.json` 可解析、115个 repair ID 唯一且完整，`changes.md` 的116个相对链接均有效；HEAD 仍为基线。D12-01/D18-01 原引文保留，未记为删除。

自检过程中的两项校验器问题已定位并修正：README 箭头缩进例外必须使用 D27 原字 `↘`；Markdown 锚点须去除 Unicode 标点。以上最终结果基于修正后的比较/解析方法，不把初次误报当产品问题。

## D30-03 已举证增补

- 查找：`discovery_d30` 的单点增补；独立举证：`evidence_e08` 的增补。原115条结论不变。
- 仅补修 QA-602 的两处 `service.py` 导航为 `use_cases/quality_review.py` 与 `use_cases/review_writer.py`，并同步合并阅读版同一块。当前原文行号为 88, 209；合并版为 11759, 11880。
- 变化的QA-602块按D27规则逐字比较通过；其余46块字节未变，复用原证据。QA-602 frontmatter及全文差异检查确认只有导航和scope ID变化，目标、AC、原依赖保持。
- 当前总数 **116/116**，文件范围仍65份；原两个历史receipt链接缺口及其他未验证范围不变。追加核对记录与检查结果见 `changes.json` 的 `D30-03_addendum`。

## 已有资料缺口：不补造历史验收

- `docs/api/document-jobs.md:88`：原 href 为 `../../.trellis/tasks/archive/2026-10/10-15-con-102-document-job-stages/receipt-validation.md`，实际解析目标为 `.trellis/tasks/archive/2026-10/10-15-con-102-document-job-stages/receipt-validation.md`。原文链接和目标缺失均存在于 Git 基线 `8d28a60ce6f30b257272c6c9569a09f3825d17ed`；原文与 Git 基线均为该链接、目标资料在基线中也缺失；不是已确认代码矛盾。本轮仅修独立举证的 repair，不补造或猜测历史 receipt 验收资料。
- `docs/api/document-jobs.md:88`：原 href 为 `../../.trellis/tasks/archive/2026-10/10-15-con-102-document-job-stages/receipt-review.md`，实际解析目标为 `.trellis/tasks/archive/2026-10/10-15-con-102-document-job-stages/receipt-review.md`。原文链接和目标缺失均存在于 Git 基线 `8d28a60ce6f30b257272c6c9569a09f3825d17ed`；原文与 Git 基线均为该链接、目标资料在基线中也缺失；不是已确认代码矛盾。本轮仅修独立举证的 repair，不补造或猜测历史 receipt 验收资料。

## 实际修改文件（65份）

- `.agents/skills/trellis-break-loop/SKILL.md`
- `.agents/skills/trellis-channel/SKILL.md`
- `.agents/skills/trellis-channel/references/command-reference.md`
- `.agents/skills/trellis-channel/references/progress-debugging.md`
- `.agents/skills/trellis-channel/references/workers.md`
- `.agents/skills/trellis-channel/references/workflows.md`
- `.agents/skills/trellis-meta/SKILL.md`
- `.agents/skills/trellis-meta/references/customize-local/change-skills-or-commands.md`
- `.agents/skills/trellis-meta/references/customize-local/change-task-lifecycle.md`
- `.agents/skills/trellis-meta/references/local-architecture/bundled-skills.md`
- `.agents/skills/trellis-session-insight/references/cli-quick-reference.md`
- `.agents/skills/trellis-session-insight/references/triggering-patterns.md`
- `.codex/skills/ui-ux-pro-max/SKILL.md`
- `.trellis/spec/backend/database-guidelines.md`
- `.trellis/spec/backend/directory-structure.md`
- `.trellis/spec/backend/document-job-mode-contract.md`
- `.trellis/spec/backend/error-handling.md`
- `.trellis/spec/backend/quality-guidelines.md`
- `.trellis/spec/backend/template-layout-configuration.md`
- `.trellis/spec/backend/word-generation-rules.md`
- `.trellis/spec/guides/code-reuse-thinking-guide.md`
- `.trellis/tasks/archive/2026-08/08-18-fix-layout-formula-image-caption/research/sc2167-analysis.md`
- `.trellis/tasks/archive/2026-11/11-02-partial-success-page-degradation/prd.md`
- `.trellis/tasks/archive/2026-11/11-06-table-placeholder-failure-diagnostics/research/word-generation-rules-excerpt.md`
- `.trellis/tasks/archive/2026-11/11-14-rnd-504-word-preview-compat-runbook/design.md`
- `.trellis/tasks/archive/2026-11/11-15-template-yaml-publication-contract/prd.md`
- `.trellis/workflow.md`
- `.trellis/workspace/index.md`
- `docs/api/document-jobs.md`
- `docs/api/files.md`
- `docs/api/health.md`
- `docs/api/mineru-callbacks.md`
- `docs/api/ops.md`
- `docs/api/templates.md`
- `docs/api/term-rules.md`
- `docs/api/translation-profiles.md`
- `docs/api/translation-term-proposals.md`
- `docs/api/translation-term-sets.md`
- `docs/deploy/p0-docker-deployment.md`
- `docs/design/docx-rendering-template-design.md`
- `docs/dev/backend-local-minimal-env-and-commands.md`
- `docs/dev/backend-local-setup-and-architecture.md`
- `docs/dev/document-ir-v2.md`
- `docs/dev/repository-hygiene.md`
- `docs/dev/runtime-observability-and-health.md`
- `docs/dev/term-rule-set-versioning-guide.md`
- `docs/dev/translation-profile-and-segment-trace-guide.md`
- `docs/implementation/codex-prompts/CON-101.md`
- `docs/implementation/codex-prompts/CON-102.md`
- `docs/implementation/codex-prompts/CON-103.md`
- `docs/implementation/codex-prompts/CON-104.md`
- `docs/implementation/codex-prompts/QA-602.md`
- `docs/implementation/codex-prompts/QA-604.md`
- `docs/implementation/codex-prompts/QA-607.md`
- `docs/implementation/codex-prompts/REL-704.md`
- `docs/implementation/codex-prompts/RND-501.md`
- `docs/implementation/codex-prompts/RND-505.md`
- `docs/implementation/codex-prompts/TAB-307.md`
- `docs/implementation/codex-prompts/TR-406.md`
- `docs/implementation/codex-task-prompts-all-in-one.md`
- `docs/implementation/current-gap-analysis.md`
- `docs/runbooks/backend.md`
- `docs/testing/pdf-to-word-p0-integration-guide.md`
- `tests/fixtures/component_pdf_samples/README.md`
- `tests/fixtures/golden_samples/README.md`

## 尚未验证与交接

- 只做文档文字/导航/frontmatter/合并关系核对；未运行应用测试、构建、Playwright、发布脚本、线上检查或示例命令。
- 无产品源码、脚本实现、运行配置、运行时Prompt、OpenAPI快照、任务Manifest状态或管理哈希改动。
- 没有提交、推送、合并、归档、add_session或全局安装/缓存修改；本次托管说明本地差异可能在 trellis update 时要求选择保留。
- D39-06/D39-07 的完整显式空字体OOXML与语言override直接专项回归仍未证实；仅修正文档指针，未补或运行测试。
- 最终独立只读复核尚未开始，由主会话整合/冻结后另行安排。
