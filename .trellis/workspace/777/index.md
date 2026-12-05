# Workspace Index - 777

> Journal tracking for AI development sessions.

---

## Current Status

<!-- @@@auto:current-status -->
- **Active File**: `journal-2.md`
- **Total Sessions**: 86
- **Last Active**: 2026-12-06
<!-- @@@/auto:current-status -->

---

## Active Documents

<!-- @@@auto:active-documents -->
| File | Lines | Status |
|------|-------|--------|
| `journal-2.md` | ~782 | Active |
| `journal-1.md` | ~1989 | Archived |
<!-- @@@/auto:active-documents -->

---

## Session History

<!-- @@@auto:session-history -->
| # | Date | Title | Commits | Branch |
|---|------|-------|---------|--------|
| 86 | 2026-12-06 | 修复全仓测试 9 项既有失败并更新 PR #101 | `f0ffd626` | `main` |
| 85 | 2026-12-06 | 统一 execution.py 快速路径两处 CAS 未命中回读 | `5ec6e6aa` | `main` |
| 84 | 2026-12-06 | 统一 execution.py 两处 CAS 未命中后的安全回读 | `b4b71138` | `main` |
| 83 | 2026-12-06 | 修复 resource_identity.py 渲染器指纹不稳定问题 | `4d4693bd` | `main` |
| 82 | 2026-12-06 | 补齐 IR 转换租约让出时 get_document_job 异常兜底（零 DDL） | `1c05a747` | `main` |
| 81 | 2026-12-06 | 第一批零 DDL 租约执行围栏、恢复锁续租与停机竞态修复 | `a3e8dfe6` | `main` |
| 80 | 2026-12-06 | Schema S2 索引化扩容实施、独立审查修复与归档（V4 真实 MySQL 8.4 硬门禁待执行） | `82f231b`, `d5e7176` | `main` |
| 79 | 2026-12-05 | Schema S1：迁移脚本缺列修复、初始化回填解耦与历史基线清零 | `004da59e` | `main` |
| 78 | 2026-12-05 | Batch 3B：热路径全表扫治理、只读快照去写锁、单次读合并与大对象流式收敛 | `b809fd89` | `main` |
| 77 | 2026-12-05 | Batch 3A：翻译批次防卡死、Worker优雅停机、低频扫尾与文件治理并发锁 | `f77a6e2d` | `main` |
| 76 | 2026-12-05 | Batch 2B: DocumentJob 零 DDL 阶段执行租约、防饿死续投与候选 6 步核验复用 | `17d89a95` | `main` |
| 75 | 2026-12-05 | 完成 Batch 2A：DocumentJob 同事务 SAVEPOINT 事件写入与外围异常隔离 | `d4b75e9` | `main` |
| 74 | 2026-12-05 | 第一批高优项：Callback 并发租约、启动恢复集群锁/停机安全与默认严格生产护栏 | `fb68218d` | `main` |
| 73 | 2026-12-05 | 第四批安全与稳定性加固（Batch 4A + Batch 4B）合入、hostdzire 上线与端到端验收 | `657d66fc`, `00db293c` | `main` |
| 72 | 2026-12-02 | 第五批：多格式多模式离线语料巡检、9项DOCX实物校验与固定离线组合回归矩阵（P2-09） | `efc30c9b`, `f994d9b1` | `main` |
| 71 | 2026-12-02 | 第四批：任务删除状态机、S3物理删除闭环、孤儿对账、取消结算与启动恢复就绪态 | `daff60c3`, `493cd092` | `main` |
| 70 | 2026-12-02 | 第三批实施：翻译超长单元安全拆分、表格上下文逐表回退与大文档复核直达 | `2ff11e9f` | `main` |
| 69 | 2026-12-02 | 第二批 Word 原生排版增强实施完成并归档 | `92cca2a` | `main` |
| 68 | 2026-12-01 | 第一批稳定化：产品契约与失败边界（P1-01~P1-04） | `43af7e85` | `main` |
| 67 | 2026-12-01 | PR #93 收口修复：译后降级复核一致、跨页表核定只读收敛与巡检基线写保护 | `17e8e1fa`, `48ca2ab6`, `8f63b02d` | `main` |
| 66 | 2026-11-17 | 提高参数值列的行取证覆盖率 | `0b1c688526e02e9d2647f396e15837d7577f4ca5` | `codex/table-value-row-evidence` |
| 65 | 2026-11-17 | 坏表结构的可复核回退交付 | `e03815a3` | `main` |
| 64 | 2026-11-17 | 参数表未决数值列以警告交付 | `6fa8664` | `main` |
| 63 | 2026-11-16 | 生产冷启动单一初始化 | `374403859b74242daa327491c7d085fb619eeed2` | `codex/production-cold-start-bootstrap` |
| 62 | 2026-11-16 | 集中 API 启动初始化并复用 Celery Worker Runtime | `dab58d26` | `main` |
| 61 | 2026-11-16 | 参数表数值列归属检查 | `f1fd5398c34881a56b1594e3496717436fed28a5` | `main` |
| 60 | 2026-11-16 | MinerU v4 语言映射和接入评估收尾 | `6d006e389cf31cf8bc9c807e27ebab6597787ecf` | `codex/mineru-v4-language-mapping` |
| 59 | 2026-11-16 | 模板 YAML 绑定与正式页眉约束 | `7b64dd3` | `main` |
| 58 | 2026-11-15 | 收尾 Datasheet 题注脚注翻译与 Word 上标 | `06650bd415e5675893d62519b90dc73801c4afde` | `main` |
| 57 | 2026-11-14 | RND-503 旧图片报告 IR 绑定兼容 | `c588c46a`, `c2e93202` | `main` |
| 56 | 2026-11-14 | B1 页级质量报告读回兼容 | `68046e87` | `main` |
| 55 | 2026-11-14 | B1 回退候选与历史产物离线验证 | `46cb4948` | `main` |
| 54 | 2026-11-14 | RND-504 Word 预览兼容回归与运行说明 | `a7beacb0` | `main` |
| 53 | 2026-11-14 | RND-505 页映射合同与兼容回归 | `1b981e97` | `main` |
| 52 | 2026-11-13 | 生产动态模板目录迁入 MySQL | `094b405f` | `codex/production-template-catalog` |
| 51 | 2026-11-13 | 归档 P1 默认模板版本切换完整性修复 | `a3d74d74` | `main` |
| 50 | 2026-11-12 | 模板与渲染资源完整性收尾 | `2a6a4cb03e93be398f20990b4bf695847c8d42d6` | `codex/template-render-integrity` |
| 49 | 2026-11-09 | 前端链接修复与登录有效期 7 天上线 | `2f274109`, `6d25b99f`, `5c36d334`, `94088455` | `fix/frontend-links-and-login-ttl` |
| 48 | 2026-11-06 | 表格占位失败诊断上线与真实任务验收 | `af33c940`, `fdd12f91` | `codex/table-placeholder-deploy-record` |
| 47 | 2026-11-06 | Word 转换失败诊断展示上线 | `1a346905` | `codex/word-failure-deploy-record` |
| 46 | 2026-11-02 | 第三批 C4：降级页展示与翻译适配（第三批完成） | `8d103e13`, `5dfebb03` | `codex/partial-success-20261102` |
| 45 | 2026-11-02 | 第三批 C3：渲染阶段整页降级 | `cd9f98d9`, `d2d532e2` | `codex/partial-success-20261102` |
| 44 | 2026-11-02 | 第三批 C1+C2：验证阶段整页降级与依赖闭包 | `57d4041e`, `038501d6` | `codex/partial-success-20261102` |
| 43 | 2026-11-02 | 收紧 Worker 失败消息并重新生成 OpenAPI 快照 | `61dfe4c8`, `057c3512`, `08795d4a` | `codex/safe-error-message-20261102` |
| 42 | 2026-11-02 | P0-6 渲染失败的页与块定位 | `c6162d9f`, `52e93d8d` | `codex/failure-context-20261102` |
| 41 | 2026-11-02 | 双栏分流单一实现与栏距核实（方案 5.1/5.2） | `12f05bfe`, `d1cfe224` | `codex/layout-columns-20261102` |
| 40 | 2026-11-02 | P0-4 正文图片从源 PDF 回退裁切 | `ae1755b0`, `614f17fa` | `codex/image-pdf-fallback-20261102` |
| 39 | 2026-11-02 | MinerU 归一化 bbox 坐标空间修复 | `87b19341`, `f51972c0` | `codex/bbox-normalized-coords-20261102` |
| 38 | 2026-11-02 | 核实 MinerU bbox 坐标空间 | `3e8fad46` | `codex/bbox-coordinate-audit-20261102` |
| 37 | 2026-11-02 | P0c Word 不兼容图片的最小规范化 | `b53e32e5`, `ce384f70` | `codex/p0c-image-normalization-20261101` |
| 36 | 2026-11-01 | P0b 运行时依赖声明与 Poppler 部署 | `5d61e38c`, `39ff1fe8` | `codex/p0b-runtime-deps-20261101` |
| 35 | 2026-11-01 | P0a 转换失败页码与原因诊断展示 | `16ec7101`, `493e2dce` | `codex/p0a-conversion-diagnostics-20261101` |
| 34 | 2026-10-23 | RND-503 人工验收、两次工作提交与归档 | `e1f5079b695047d95912a541fc00d40e505dfc60`, `67bc26db2586c264ca038f6f24e2d37714982c71` | `md2word/RND-503` |
| 33 | 2026-10-23 | RND-502 人工验收、提交与归档 | `136802cb273c85e94ff65d41aca5aa15c8c70459` | `md2word/RND-502` |
| 32 | 2026-10-22 | TR-406 人工验收、两笔业务提交与归档 | `0946326b0f457ef4b4f60895f17feb915d657c14`, `6d89c7e012a5086114a739a9dfd1b067556237ce` | `codex/tr-406-partial-batch-failure-semantics` |
| 31 | 2026-10-21 | TR-403 人工验收、提交与归档 | `f46a3bcf148e6abc16a0011b6e7079d7f723130b` | `md2word/TR-403` |
| 30 | 2026-10-21 | TR-402 人工验收、提交与归档 | `24ed6a717ca86cf5ed086f2eda58030e4af66810` | `md2word/TR-402` |
| 28 | 2026-10-12 | CON-101 人工验收、提交与归档 | `e2f7243dca64ed2996b794b2e6e56e5608df0f93` | `md2word/CON-101` |
| 27 | 2026-10-12 | BAS-001 人工验收、提交与归档 | `107624d7e87f8287c83020d9c751e9d54d23d855` | `md2word/BAS-001` |
| 26 | 2026-08-20 | 修复 MinerU 空表占位符并完成线上重试验证 | `d8b81963`, `38903e84` | `main` |
| 25 | 2026-08-19 | 取消 Word 原生公式默认斜体 | `bb11f02` | `main` |
| 24 | 2026-08-19 | 修复正式 Word 链路结构性回退 | `13111fcb` | `main` |
| 23 | 2026-08-18 | 固化 Word 生成规则 | `ffc0404e`, `e2e46183` | `main` |
| 22 | 2026-08-18 | 修复 MinerU 布局、分页与公式转换 | `674ce937` | `main` |
| 21 | 2026-08-18 | 完成 Word 原生化与 MinerU 清洗 | `5d4a02d`, `69e0f6e` | `codex/frontend-v2-publication-workspace-core` |
| 20 | 2026-07-23 | 扩展翻译模式与 Prompt 编辑工作区并部署生产 | `6399ee1d` | `main` |
| 19 | 2026-07-22 | 整合多文种字体并部署 default@2 | `08068324`, `13b6a65b`, `d6c2cea2` | `main` |
| 18 | 2026-07-22 | 完善页面格式多文种字体配置 | `b249790d`, `231d42ae` | `main` |
| 17 | 2026-07-11 | 上线 Word 模板样式配置管理 | `cc5896f0` | `codex/word-template-style-management` |
| 16 | 2026-07-10 | 前端页面细节优化 | `9e59b6cd` | `codex/frontend-detail-polish` |
| 15 | 2026-07-10 | MinerU 账号与密钥运行时配置 | `43651774`, `504b080c` | `main` |
| 14 | 2026-06-30 | Deploy b167e61 to hostdzire | `b167e614` | `main` |
| 13 | 2026-06-30 | Next-stage release and beta closure | `9955fe6c`, `3c96d9d` | `main` |
| 12 | 2026-06-30 | Long-tail admin page convergence | `35eebe92` | `main` |
| 11 | 2026-06-30 | Governance and configuration workbench template | `fff7e5a3` | `main` |
| 10 | 2026-06-30 | Dashboard and system workbench template | `beed7aa9` | `main` |
| 9 | 2026-06-30 | Accessibility and responsive regression gate | `4f24b15` | `main` |
| 8 | 2026-06-30 | Diagnostic detail and drawer template | `3c804713` | `main` |
| 7 | 2026-06-30 | Core list workbench template unification | `96059313` | `main` |
| 6 | 2026-06-30 | Frontend shell token unification | `17c2676e`, `7b4adc55` | `main` |
| 5 | 2026-06-30 | Acceptance Center final evidence sync closure | `9546c8b1` | `main` |
| 4 | 2026-06-30 | P2 online gate and ops token deployment | `82e64373`, `a2bf3e1d`, `33e04f4c` | `main` |
| 3 | 2026-06-26 | Formal local MinerU debug entrypoint | `9ca73971` | `main` |
| 2 | 2026-06-26 | Translation batch diagnostics UI | `ae7fb5e9` | `main` |
| 1 | 2026-06-26 | Translation provider batch recovery Phase 1 | `e6adfd696fc81bade8ee0a44e392bb37536f79db` | `main` |
<!-- @@@/auto:session-history -->

---

## Notes

- Sessions are appended to journal files
- New journal file created when current exceeds 2000 lines
- Use `add_session.py` to record sessions