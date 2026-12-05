# Journal - 777 (Part 2)

> Continuation from `journal-1.md` (archived at ~2000 lines)
> Started: 2026-11-16

---



## Session 61: 参数表数值列归属检查

**Date**: 2026-11-16
**Task**: 参数表数值列归属检查
**Branch**: `main`

### Summary

Datasheet Q3 / AC4 子项已归档。质量报告定位数值跨列歧义，保留原生可编辑 DOCX，正式发布要求当前主件和报告的有效人工确认。

### Main Changes

- 按源 Grid 识别数值列跨越，报告源位置和值，复用现有审核与发布合同。

### Git Commits

| Hash | Message |
|------|---------|
| `f1fd5398c34881a56b1594e3496717436fed28a5` | (see git log) |

### Testing

- [OK] 复用既有三包回放：SN74AC244 首轮 v4 报 6 项、重传 v4 无命中，OPA228 第 7 页准确定位 ±5 µV 和 ±100 µV；核对可编辑 Word 网格及值。
- [OK] 复用 24 项定向测试、OpenAPI 校验及发布拒绝证据。
- [OK] 历史 mock 失败保留：test_review_cas_rejects_retry_replacement_blocker_and_none_result_races 读取旧 expected_result_file_id 触发 KeyError。

### Status

[OK] **Completed**


## Session 62: 集中 API 启动初始化并复用 Celery Worker Runtime

**Date**: 2026-11-16
**Task**: 集中 API 启动初始化并复用 Celery Worker Runtime
**Branch**: `main`

### Summary

完成并归档 11-16-api-bootstrap-worker-runtime。API 负责 schema 和 seed，Worker 等 API 健康后启动并按进程复用 Runtime，保留现有 MinerU 启动恢复。

### Git Commits

| Hash | Message |
|------|---------|
| `dab58d26` | (see git log) |

### Testing

- [OK] 复用已通过的 63 项定向测试、真实 fork 检查及 dev/prod Compose 配置检查。

### Status

[OK] **Completed**

### Next Steps

- 本次为本地收尾，未推送或部署生产。


## Session 63: 生产冷启动单一初始化

**Date**: 2026-11-16
**Task**: 生产冷启动单一初始化
**Branch**: `codex/production-cold-start-bootstrap`

### Summary

API 统一负责 SQL schema、内部账号导入和资源 seed。生产与开发 Compose 等待 API 健康后启动 Worker。16 项定向检查及空库一次启动、API 初始化失败拦截、保留数据分别重启三项隔离验收通过。验收报告已随任务归档，隔离资源已清理。

### Git Commits

| Hash | Message |
|------|---------|
| `374403859b74242daa327491c7d085fb619eeed2` | (see git log) |

### Status

[OK] **Completed**


## Session 64: 参数表未决数值列以警告交付

**Date**: 2026-11-17
**Task**: 参数表未决数值列以警告交付
**Branch**: `main`

### Summary

未决数值列以警告生成可下载的 DOCX。确认当前报告后可批准发布，无效人工核定保留上一代 DOCX。

### Main Changes

- 归档 [任务验收记录](../../tasks/archive/2026-11/11-17-table-value-column-warning-delivery/implement.md)。

### Git Commits

| Hash | Message |
|------|---------|
| `6fa8664` | (see git log) |

### Testing

- [OK] 复用已执行的主回归结果，75 项通过、2 项因缺少样本路径跳过。补充回归 16 项通过，其中 1 项为历史 v3 下载复验。OpenAPI、Trellis 上下文和差异检查已通过。

### Status

[OK] **Completed**


## Session 65: 坏表结构的可复核回退交付

**Date**: 2026-11-17
**Task**: 坏表结构的可复核回退交付
**Branch**: `main`

### Summary

普通 PDF 转 DOCX 可保留坏表 HTML、非法合并格和空表占位失败场景中的可靠来源，生成可下载的 DOCX 并记录警告与人工复核定位。

### Main Changes

- 依次采用可核验的原生表、参考图或原 PDF 裁图、原 PDF 整页图像；图像回退带不可编辑提示。
- 无可靠回退时明确失败；资产摘要与 Word 实物完整性门禁保留。归档已由 26262657 完成。

### Git Commits

| Hash | Message |
|------|---------|
| `e03815a3` | (see git log) |

### Testing

- [OK] 复用六项定向结果。原生表、参考图、单页原图三个场景复验通过，核对 warning、人工复核定位、HTTP 200 下载和主件字节。
- [OK] 复用首轮三个负例的通过结果，包括无可靠回退、参考图摘要不一致和 Word 漏表。未重跑测试。
- 局部裁图、跨页回退、v2 图表分支、非字符串坏 HTML 的占位证据和历史凭据兼容仅静态复核。生产部署、生产预览、Word/WPS 视觉及发布后最终件下载未验证。

### Status

[OK] **Completed**


## Session 66: 提高参数值列的行取证覆盖率

**Date**: 2026-11-17
**Task**: 提高参数值列的行取证覆盖率
**Branch**: `codex/table-value-row-evidence`

### Summary

完整 gs-008 的 23 项中 17 项通过自动取证和 Word 实物认证，覆盖率 73.91%，自动错修 0 项，6 项保留 warning，DOCX 下载返回 200。

### Main Changes

- 纳入精确值反查、组合行签名、跨行一致性与唯一单调对齐，并更新 7 个 API 未决原因。
- 实际 Word 中 ±5 µV 只占 TYP，±100 µV 只占 MAX，两格均为 gridSpan=1。
- [归档验收记录](../../tasks/archive/2026-11/11-17-table-value-row-evidence/validation.md)

### Git Commits

| Hash | Message |
|------|---------|
| `0b1c688526e02e9d2647f396e15837d7577f4ca5` | (see git log) |

### Testing

- [OK] 复用已通过的 54 项定向测试、最后修复后 12 项复验以及 OpenAPI 快照检查。本次收尾未重跑测试。

### Status

[OK] **Completed**


## Session 67: PR #93 收口修复：译后降级复核一致、跨页表核定只读收敛与巡检基线写保护

**Date**: 2026-12-01
**Task**: PR #93 收口修复：译后降级复核一致、跨页表核定只读收敛与巡检基线写保护
**Branch**: `main`

### Summary

修复翻译表格对象级降级后 /review/blocks 返回 409（复核层多跳追溯降级前根译文 IR 并严格白名单核验差异，前端明示缺失提示与降级前译文）；跨页多片段逻辑表短期不投影 value_column_review_bindings 并在前端收敛为只读禁提交态；run_corpus_audit.py --write-baseline 隐式开启严格门禁、失败拒绝覆写基线并改为原子替换。

### Git Commits

| Hash | Message |
|------|---------|
| `17e8e1fa` | (see git log) |
| `48ca2ab6` | (see git log) |
| `8f63b02d` | (see git log) |

### Status

[OK] **Completed**


## Session 68: 第一批稳定化：产品契约与失败边界（P1-01~P1-04）

**Date**: 2026-12-01
**Task**: 第一批稳定化：产品契约与失败边界（P1-01~P1-04）
**Branch**: `main`

### Summary

完成第一批四项 P1 稳定化改造并定向验收：新增 strict_single_column/v1 默认策略与 OOXML 零双栏硬校验；建立可恢复渲染异常白名单并让内部缺陷与图片校验和篡改失败关闭；新增单遍只读对象预检单跳批量降级与写期动态有界兜底；拆分失败重试与人工新代配额（零 DDL 迁移、三后端历史账本一致水化）；同步 OpenAPI、前端类型/文案、接口文档与后端 Spec。

### Git Commits

| Hash | Message |
|------|---------|
| `43af7e85` | (see git log) |

### Status

[OK] **Completed**


## Session 69: 第二批 Word 原生排版增强实施完成并归档

**Date**: 2026-12-02
**Task**: 第二批 Word 原生排版增强实施完成并归档
**Branch**: `main`

### Summary

完成 P2-01~P2-05 与 B2-06（宽表横向单栏节、TableLayoutPolicy 冻结与三方验真、列宽/字号驱动行高分页、组图长图注分页解耦、图片双层资源预算、失败表可编辑逐格转录回退）及 OpenAPI/前端/文档/Spec 同步。

### Main Changes

- P2-01/P2-02/P2-03：strict_single_column/v1 宽表横向单栏节、TableLayoutPolicy 冻结与三方 XML 验真、列宽与字号驱动行高 cantSplit
- P2-04/P2-05：single_column_readable/v2 长图注组图解耦与单图 keepNext 释放、ImageResourceBudget 入库缩放与渲染期组级/流式/DOCX 媒体总量双层守卫
- B2-06：失败表 editable_transcript 可编辑逐格转录回退、blocker 门禁、译后 /review/blocks 追溯及前端/OpenAPI/Spec 同步

### Git Commits

| Hash | Message |
|------|---------|
| `92cca2a` | (see git log) |

### Testing

- [OK] compileall、export_openapi --check、test_openapi_export(10)、第二批后端11模块回归(120)、frontend format.test.ts(18) 与 vite build 全部通过

### Status

[OK] **Completed**

### Next Steps

- 规划第三批（P1-05/P1-06/P2-06/P2-07/P2-08）并输出可审阅的 prd.md/design.md/implement.md


## Session 70: 第三批实施：翻译超长单元安全拆分、表格上下文逐表回退与大文档复核直达

**Date**: 2026-12-02
**Task**: 第三批实施：翻译超长单元安全拆分、表格上下文逐表回退与大文档复核直达
**Branch**: `main`

### Summary

完成 P1-05、P2-06、P1-06、P2-07、P2-08 前后端全链路实施、OpenAPI 快照刷新、定向单测与文档 Spec 同步，并归档任务 12-02-batch3-translation-and-large-doc-review。

### Main Changes

- P1-05：新增 app/domains/translation/item_splitter.py，支持保护跨度与数学公式零劈裂拆分、整项二次复核、单 item 截断自适应缩片重试、split_or_preserve 原文保留及分片审计聚合。
- P2-06：表格翻译上下文升级为 off / best_effort（默认）/ strict 三态与文档级逐表回退，记录脱敏覆盖率摘要与非阻断告警 table_context_unavailable。
- P1-06：新增 ReviewManifestCache 强身份有界缓存、预览读路径 verify_page_images=False 降载、GET /review/blocks/locate 直达定位、超大表 >256 KiB 自动摘要折叠与 64 MiB 翻译日志局部降级。
- P2-07/P2-08：GET /quality/tables 新增服务端过滤与单表发现分页，GET /quality 与 report 分离可操作/只读语义计数，前端工作台与值列核定抽屉同步升级。

### Git Commits

| Hash | Message |
|------|---------|
| `2ff11e9f` | (see git log) |

### Testing

- [OK] 后端定向测试：compileall 0 错误，Phase A 108/108、Phase B 31/31、Phase C 14/14、Phase D 8/8、OpenAPI 10/10 全部通过。
- [OK] 前端定向测试与构建：Vitest 4 文件 36/36 通过，vue-tsc --noEmit && vite build 通过。

### Status

[OK] **Completed**

### Next Steps

- 规划第四批（P1-07/P1-08/P1-09/P2-10/P2-11/P2-12）：删除状态机、历史产物全覆盖、S3 物理删除闭环、孤儿产物对账、外部取消传播与启动恢复就绪态。


## Session 71: 第四批：任务删除状态机、S3物理删除闭环、孤儿对账、取消结算与启动恢复就绪态

**Date**: 2026-12-02
**Task**: 第四批：任务删除状态机、S3物理删除闭环、孤儿对账、取消结算与启动恢复就绪态
**Branch**: `main`

### Summary

完成第四批（12-02-batch4-lifecycle-storage-and-readiness）全部 6 项问题（P1-07/P1-08/P1-09/P2-10/P2-11/P2-12）实施、定向验收、本地单笔提交与 Trellis 归档。

### Main Changes

- 实现任务删除状态机（active/deleting/delete_failed/deleted），支持失败重试、并发 409 保护与删除计划失败明细落库（P1-07）
- 扩展任务删除与孤儿产物对账服务（OrphanReconciliationService），覆盖全历史多代产物与非权威落盘清扫，并新增运维 CLI 与 API（P1-08/P2-10）
- 闭合 S3 物理删除链路（单对象、前缀列表/删除、陈旧分片上传清理）并移除 S3 物理删除拦截（P1-09）
- 实现任务取消主动传播与终态并发结算审计（cancellation_settlement），新增启动恢复就绪态追踪与 /health/ready、/ops/overview 暴露（P2-11/P2-12）
- 同步更新 OpenAPI 导出快照与前端任务详情/文件清理状态展示

### Git Commits

| Hash | Message |
|------|---------|
| `daff60c3` | (see git log) |
| `493cd092` | (see git log) |

### Testing

- [OK] 后端 compileall、34 项第四批专项单测、16 项存储/留存单测、7 项 FastAPI 集成测试与 10 项 OpenAPI 导出校验全部通过
- [OK] 前端 28 项 Vitest 单测与 npm run build 通过

### Status

[OK] **Completed**

### Next Steps

- 完成第五批（P2-09 语料巡检扩建与固定组合回归矩阵）Trellis 规划并等待确认


## Session 72: 第五批：多格式多模式离线语料巡检、9项DOCX实物校验与固定离线组合回归矩阵（P2-09）

**Date**: 2026-12-02
**Task**: 第五批：多格式多模式离线语料巡检、9项DOCX实物校验与固定离线组合回归矩阵（P2-09）
**Branch**: `main`

### Summary

完成第五批（12-02-batch5-corpus-audit-and-regression-matrix）全部 Phase A-D 实施、验收、跨批次回归修复、本地提交与 Trellis 归档；严格遵循 AGENTS.md 不配置 GitHub Actions/CI（显式排除 P1-10）。

### Main Changes

- 新增 scripts/dev/docx_physical_audit.py，统一实现 9 项 DOCX 实物 XML 自动校验（ZIP/库可打开、XML 良构、书签唯一配对、图片关系完整、tblGrid 一致、无丢块、严格单栏无双栏与断栏、宽表横向节纵向恢复、缺失提示/转录一致）
- 扩展 scripts/dev/formal_mineru_conversion.py 与 scripts/dev/run_corpus_audit.py，支持 legacy/v2/v2_premerged 多格式发现、离线五模式（direct+四翻译方向）与表格上下文模式巡检及向后兼容旧基线 Diff
- 新增 tests/test_combination_regression_matrix.py 与 tests/test_fault_injection_regression_matrix.py，固化审计第 8 节输入结构、长度档（1/20/100/200 页）、五模式及全部 11 类故障注入跨层回归矩阵
- 新增按需本地回归运行器 scripts/dev/run_regression_matrix.py（含 Git SHA 与未覆盖外部/人工验收声明），同步更新多品牌巡检文档与后端质量规范
- 修复回归矩阵首次运行捕获的跨批次缺陷：收敛 mineru_execution.py::_invoke_download_result_zip 仅对显式声明 should_cancel 的客户端透传参数

### Git Commits

| Hash | Message |
|------|---------|
| `efc30c9b` | (see git log) |
| `f994d9b1` | (see git log) |

### Testing

- [OK] tests.test_docx_physical_audit、tests.test_datasheet_semantics_and_corpus_audit（15/15）、tests.test_combination_regression_matrix、tests.test_fault_injection_regression_matrix（12/12）与 tests.test_regression_matrix_runner（4/4）全部通过
- [OK] scripts/dev/run_regression_matrix.py --profile quick 全项通过（4/4，含 17 组共 102 项第 1-5 批单测及 15 项 3 格式×5 模式合成语料严格巡检）且仓库卫生检查 0 违规

### Status

[OK] **Completed**

### Next Steps

- 五批系统化稳定化治理已全部在本地 main 完成提交与归档；待按需执行仓外真实语料 --profile full 跑批、在线环境联调与 Word/WPS 逐页视觉签收后再推送


## Session 73: 第四批安全与稳定性加固（Batch 4A + Batch 4B）合入、hostdzire 上线与端到端验收

**Date**: 2026-12-05
**Task**: 第四批安全与稳定性加固（Batch 4A + Batch 4B）合入、hostdzire 上线与端到端验收
**Branch**: `main`

### Summary

完成 PR #97（Batch 4A 边缘鉴权/HTTP 安全/前端同步与 Batch 4B 队列/在线索引/流式去重/出站 SSRF/有界解压/生产编排收口）合入、任务归档、hostdzire 统一编排迁移与公网浏览器端到端验收，并归档线上发布记录。

### Main Changes

- 合入 PR #97（657d66fc）：Batch 4A（7 路由与 /health/metrics 鉴权、CORS/Nginx/ASGI 安全头、422 剔除 input、前端跳转校验与多标签页 CSRF 修复）与 Batch 4B（Celery 单例保活、Redis 鉴权、MySQL/SQLite 2026.12.05-v1 索引列与精准查询、预览/发布流式去重、AI Provider/MinerU/Slack SSRF 防护、OOXML/预览有界解压与模板路径白名单），并归档两项任务目录
- 完成 hostdzire 线上迁移（Release 657d66fc-batch4-20261205T045537Z）：退役 12 层历史 override，收敛为 docker/prod/docker-compose.yml + hostdzire.override.yml（锁定存量 external 卷与 5.8 GiB 保守内存配额），显式迁移 MySQL 8.4.9 至 2026.12.05-v1，上线带密码 Redis（999:1000）与隔离 pdf-sandbox，切换新版 Nginx 与前端软链
- 更新 docs/deploy/hostdzire-dmit-md2word.md 归档本次上线变更、回滚锚点、验证结论与后续跟进事项（00db293c）

### Git Commits

| Hash | Message |
|------|---------|
| `657d66fc` | (see git log) |
| `00db293c` | (see git log) |

### Testing

- [OK] 本地定向单测与两轮独立只读审查全量通过（V1 78 + V2a 182 + V2b 27 + V2c 14 + V2d 12 + 收口复核 53 tests、Compose 渲染断言与仓储卫生 0 命中）
- [OK] hostdzire 生产镜像（openai==3.40.0 + httpx2==2.16.0）离线 pip check、SSRF 拦截与真实上游翻译冒烟 PASS；5 容器全绿（合计实占 ~661 MiB）、Celery ping pong、公网安全头与精确 CORS 校验 PASS
- [OK] 公网浏览器三项人工复核全部 PASS（零 CSP 报错、双标签页登出同步与 CSRF 通过、测试单 docjob_986f3fc639ce 经远端 pdf-sandbox/MinerU 回调/索引列写入并下载完整 OPA228_P1.docx 且下载安全头齐套，保留测试单）

### Status

[OK] **Completed**

### Next Steps

- 待一个完整 JWT 周期后将生产 AUTH_JWT_REQUIRE_ISS_AUD 切换为 true
- 后续发布以 657d66fc-batch4-20261205T045537Z 的 .env 与 hostdzire.override.yml 为基线；更新默认模板前先在 MySQL 登记新版本再解除 a1088a3 只读绑定


## Session 74: 第一批高优项：Callback 并发租约、启动恢复集群锁/停机安全与默认严格生产护栏

**Date**: 2026-12-05
**Task**: 第一批高优项：Callback 并发租约、启动恢复集群锁/停机安全与默认严格生产护栏
**Branch**: `main`

### Summary

完成静态审查第一批 R1-R3（零 DDL）：补齐三后端 Callback 原子租约与终态 CAS（含异常回写 failed 与取消对账保护）；以窄查询与原子化 file_retention_cleanup_locks 消除启动恢复全表扫与多实例重复投递（含 InnoDB 1062/1213 重试、30s 冷却与 API 停机线程协作 join）；将 production_strict_config_guard 默认改为 True 并纳入 MySQL 自动 DDL 禁令及逃生告警；同步 Spec、完成独立只读风险审查与 118 项定向测试及 34 文件仓库卫生检查。

### Git Commits

| Hash | Message |
|------|---------|
| `fb68218d` | (see git log) |

### Status

[OK] **Completed**


## Session 75: 完成 Batch 2A：DocumentJob 同事务 SAVEPOINT 事件写入与外围异常隔离

**Date**: 2026-12-05
**Task**: 完成 Batch 2A：DocumentJob 同事务 SAVEPOINT 事件写入与外围异常隔离
**Branch**: `main`

### Summary

落地 E1 零 DDL 同事务 SAVEPOINT 事件写入、全量关键跃迁接入、8 处反杀分支清理、零重依赖失败跟踪器与健康告警，并通过独立风险审查与定向回归验证。

### Main Changes

- 新增 app/domains/document_jobs/event_telemetry.py，三后端仓储接入 pending_events（MySQL/SQLite 同事务 SAVEPOINT 隔离、File 锁内顺序隔离）
- 全量关键跃迁接入同事务事件并清理 8 处事件反杀 fail_stage_attempt 分支，外围 record_event 统一异常隔离返回 bool
- HealthService 与 frontend displayText 补齐非阻断告警映射，同步更新 3 份后端 Spec 与契约测试

### Git Commits

| Hash | Message |
|------|---------|
| `d4b75e9` | (see git log) |

### Testing

- [OK] V1/V2/V3 定向单测全过（test_document_job_event_consistency 9/9、V1 28/28、V2a 50/50、V2b 61/61、test_openapi_export 10/10）与 33 项文件卫生检查 0 命中

### Status

[OK] **Completed**

### Next Steps

- 按计划启动 Batch 2B（12-05-document-job-stage-lease-idempotency-batch2b）实施与验证


## Session 76: Batch 2B: DocumentJob 零 DDL 阶段执行租约、防饿死续投与候选 6 步核验复用

**Date**: 2026-12-05
**Task**: Batch 2B: DocumentJob 零 DDL 阶段执行租约、防饿死续投与候选 6 步核验复用
**Branch**: `main`

### Summary

完成 Batch 2B（Q3=P1 零 DDL + 决策 2B-1）：补齐主任务四阶段执行租约与单调 Fencing、Callback 防毒化释放原语、Celery 防饿死续投与超时主动收口、R3 候选产物 6 步核验复用及三份后端 Spec，并通过独立只读风险审查与 V1/V2/V3 分层验证。

### Main Changes

- 零 DDL 内嵌 stage_lease 与单调 stage_lease_sequence，新增 stage_lease.py 纯状态机与 StageLeaseGuard；MySQL/SQLite/File 原地仅更新 payload 两键完整保留 _generation_requests_v1 账本与 list_query_v2 投影。
- 接入 mineru_upload / mineru_download / ir_converting / rendering 阶段租约与全链路失败 Fencing，新增 release_callback_message_lease 防止回调毒化为终态 ignored，并支持 Celery 防饿死续投、代次核对超时主动收口及 recovery 联动。
- 按决策 2B-1 演进 CON-102 point=object：新增 verify_result_candidate_object 与 build_result_artifact_identity_key 6 步核验复用，失败/临期 fail-closed 回退重渲染；render_result legacy 扫描切为单任务窄查询。
- 修复独立只读审查确认的 1 High（Callback 失锁回退 pending 防 ignored 毒化）、3 Medium（ir_converting 二次检查先释锁再 start_generation、R3 复用 prepare 临期回退、轮询查询异常防误杀活跃下载）及 5 Low 边界细节，并更新 3 份后端 Spec。

### Git Commits

| Hash | Message |
|------|---------|
| `17d89a95` | (see git log) |

### Testing

- [OK] tests.test_document_job_stage_lease: 26/26 OK
- [OK] V1 (stage_lease/database_job_repository/list_query_v2_writers/result_persistence/callback_message_lease_concurrency): 88/89 通过；唯一失败为历史基线测试 MysqlV2WriterShapeTests.test_schema_adds_missing_keys_without_rewriting_job_or_file_data（由历史提交 e7aaa747 的 mysql/schema.py:554 引起，未触碰并按规则保留记录）
- [OK] V2 (execution_stages/generated_artifact_identity/worker_template_bootstrap/startup_recovery_readiness/fault_injection_regression_matrix/translation_integrity_execution/delivery_state_api/startup_config_guard): 88/88 OK
- [OK] V3: tests.test_openapi_export 10/10 OK；check_repository_hygiene.py 27/27 文件 0 命中

### Status

[OK] **Completed**

### Next Steps

- 上线前在隔离环境补充真实 MySQL 8.4 InnoDB 行锁并发及真实 Redis + Celery 多 Worker SIGKILL 防饿死压测。
- 按需另立任务决定是否同步维护历史测试 test_schema_adds_missing_keys_without_rewriting_job_or_file_data。


## Session 77: Batch 3A：翻译批次防卡死、Worker优雅停机、低频扫尾与文件治理并发锁

**Date**: 2026-12-05
**Task**: Batch 3A：翻译批次防卡死、Worker优雅停机、低频扫尾与文件治理并发锁
**Branch**: `main`

### Summary

完成 Batch 3A（12-05-document-job-async-resilience-sweeper-batch3a）全量实施、独立只读风险审查 12 项整改及 V1/V2/V3 验收（零 DDL）。

### Main Changes

- R-P0-1：翻译批次投递失败回退与 queued 超时 ABA CAS 回收（三端适配器补齐 expected_dispatched_task_id 与 require_updated_before）。
- R-P0-2/R-P0-3：Preview busy 按 job.timeout_at 封顶延迟重试；Celery prefork 跨进程停机标志文件、SoftTimeLimitExceeded 闭环与全 6 处投递 task_id 唯一化。
- 集群锁低频 Periodic Sweeper（-sweep-epoch 节流不改 updated_at、活跃租约防饿死）与 R-P1-2a 保留清理/孤儿对账分布式锁。

### Git Commits

| Hash | Message |
|------|---------|
| `f77a6e2d` | (see git log) |

### Testing

- [OK] V1 核心单测 133/133 PASS；V2 域级回归 70/70 PASS；V3 OpenAPI 10/10 PASS、recovery 导入隔离 PASS、仓库卫生 42 文件 0 命中 PASS。

### Status

[OK] **Completed**

### Next Steps

- 启动 Batch 3B（12-05-hotpath-scan-lock-oom-optimization-batch3b）热路径全表扫、只读锁降级、写放大与 OOM 流式收敛实施。


## Session 78: Batch 3B：热路径全表扫治理、只读快照去写锁、单次读合并与大对象流式收敛

**Date**: 2026-12-05
**Task**: Batch 3B：热路径全表扫治理、只读快照去写锁、单次读合并与大对象流式收敛
**Branch**: `main`

### Summary

完成 Batch 3B（12-05-hotpath-scan-lock-oom-optimization-batch3b）全量实施、独立只读风险审查 2 Medium + 2 Low 整改及 V1/V2/V3 验收（零 DDL）。

### Main Changes

- R-P0-4：配额热路径短路与三端 sum_active_document_file_bytes 聚合；S3 发布预检与 publish_document_job 锁内双索引 prior/含 NULL 窄查（保留本地 .resolve() 防线）；ESCAPE '!' 发布保护与批量 list_protected_file_ids；两步法 find_shared_document_file_ids；list_active_or_unsettled_document_jobs 补齐 archived IN (0, 1) 联合索引前导列。
- R-P0-5 & R-P1-3：MySQL get_translation_batch_snapshot 切换为 REPEATABLE READ + READ ONLY 一致快照去 FOR UPDATE、_locate_batch_job_id 列直查；上传内容切至按 file_id 引用计数锁池；MySQL/SQLite _write_job 单次读整字典合并保留私有账本与未知键。
- R-P1-1：_register_image_assets_archive 落盘临时 ZIP 流式登记（受管前缀纳入清理白名单）；preview.py 提前释放 output 并在登记与完成两处改走流式摘要校验；FileUploadService._s3_client 实例级 fork-safe 缓存与 read_file_content finally 关闭 Body。

### Git Commits

| Hash | Message |
|------|---------|
| `b809fd89` | (see git log) |

### Testing

- [OK] V1 76/76 PASS（1 skipped 实库）；V2 洁净域级 57/57 PASS；V2b+V2c Writers 与 FastAPI 配额/上传/保留 23/23 PASS；V3 OpenAPI 10/10 PASS、仓库卫生 24 文件 0 命中 PASS；SQLite EXPLAIN QUERY PLAN 验证走 idx_document_jobs_archived_status。

### Status

[OK] **Completed**

### Next Steps

- Batch 3A 与 Batch 3B 均已完成本地归档；历史基线测试失败（mysql/schema.py:554 等）留待后续 Schema 专项统一处理。


## Session 79: Schema S1：迁移脚本缺列修复、初始化回填解耦与历史基线清零

**Date**: 2026-12-05
**Task**: Schema S1：迁移脚本缺列修复、初始化回填解耦与历史基线清零
**Branch**: `main`

### Summary

修复 migrate_document_job_state 缺失 4B 索引列缺陷，按方案 A 将 document_jobs/document_files 历史回填从 mysql/schema.py::initialize_schema() 解耦为 scripts/ops/migrate_mysql_schema.py 无锁游标分批回填与归零实查门禁，清零 6 个测试文件共 15 项历史基线失败并通过独立风险审查复核；Schema S2 规划保持 planning 待后续启动。

### Main Changes

- RC-1：scripts/ops/migrate_document_job_state.py 纳入 DOCUMENT_JOB_INDEX_COLUMNS 并补齐索引列漂移与 archived 严格类型校验
- RC-2 方案 A：app/infrastructure/persistence/mysql/schema.py 与 backend.py 保持 initialize_schema 纯结构化并透传 register_version；scripts/ops/migrate_mysql_schema.py 实现无锁游标分批回填、CAS 守卫、PAD SPACE 严检、脱敏异常 MysqlIndexBackfillError 与归零实查版本门禁
- RC-3/RC-4/RC-5：同步对齐 test_document_job_delivery_state.py、test_s3_file_upload.py（补测 403 csrf_failed 与流式 Body 校验）及 test_worker_streaming_and_temp_cleanup.py（对齐 StageLeaseGuard 脱敏收口），并更新 .trellis/spec/backend/database-guidelines.md

### Git Commits

| Hash | Message |
|------|---------|
| `004da59e` | (see git log) |

### Testing

- [OK] V1（6 个历史失败文件）：75/75 PASS（15 项历史基线失败清零）；V2（Schema Gate/4B/仓储）：44/44 PASS；V3（Batch 3B & 异步上传）：18/18 PASS；V4（py_compile & S2 隔离守卫）：PASS
- [OK] 独立只读风险审查检出 1 项 Medium（探针异常封装与冗余探针清理）与 2 项 Low（bool/float 校验与边界单测补强），修复后复核 0 残余缺陷；test_fastapi_jobs_backend.py 5 项无关历史夹具失败分开记录保留；未跑真实 MySQL 8.4（留待 S2 门禁）

### Status

[OK] **Completed**

### Next Steps

- 确认后启动 Schema S2（12-05-schema-indexed-scaleout-ddl-s2）高频热路径纯索引化 DDL 升级与真实 MySQL 8.4 EXPLAIN 门禁


## Session 80: Schema S2 索引化扩容实施、独立审查修复与归档（V4 真实 MySQL 8.4 硬门禁待执行）

**Date**: 2026-12-06
**Task**: Schema S2 索引化扩容实施、独立审查修复与归档（V4 真实 MySQL 8.4 硬门禁待执行）
**Branch**: `main`

### Summary

完成 Schema S2（12-05-schema-indexed-scaleout-ddl-s2）Phase 1–5 实施、V1/V2/V3/V5 本地全量回归、独立只读风险审查 5 项缺陷闭环修复、Spec 更新与本地归档；明确标注 V4 真实 MySQL 8.4 硬门禁为上线前待执行门禁（未推送）。

### Main Changes

- Phase 1-2（82f231b）：升级 MYSQL_SCHEMA_VERSION=2026.12.05-v2 与回填校验里程碑 2026.12.05-v2:backfill_verified（保留旧 v1 行），新增默认 False 灰度读开关 JOBS_MYSQL_INDEXED_READS_V2_ENABLED 与 API/Worker 双入口启动门禁，MySQL/SQLite 对称新增 utf8mb4_bin 发布保护映射表、6 索引列与 4 索引并全链路双写。
- Phase 3（82f231b）：实现 document_jobs/document_files 两段定向索引游标回填与 document_job_publications 映射表回填、O(batch_size) 一致快照零漂移校验 verify_mysql_backfill_zero_drift()、--ddl-timeout 与防自锁/防偏移解锁 CLI 状态机。
- Phase 4-5（d5e7176）：MySQL（受开关控制）与 SQLite 切换至纯索引读与一致快照保留期覆盖计数（零跨 _bin/_ci JOIN、Python 保序与时区显示保真），新增三后端等价测试与真实 MySQL 8.4 EXPLAIN/并发/四阶段演练门禁测试，更新 database-guidelines.md，并闭环修复独立风险审查 2 High / 1 Medium / 2 Low 缺陷。

### Git Commits

| Hash | Message |
|------|---------|
| `82f231b` | (see git log) |
| `d5e7176` | (see git log) |

### Testing

- [OK] [OK] V1 核心单测（test_schema_s2_indexed_queries / test_mysql_pool_and_schema_gate / test_document_file_read_session）：29/29 PASS
- [OK] [OK] V2 仓储/迁移/批处理回归（7 个测试文件）：111/111 PASS
- [OK] [OK] V3 保留/结果/恢复回归（3 个测试文件）：36/36 PASS
- [OK] [OK] V5 语法编译（27 个触及 Python 文件）+ V4 跳过守卫（skipped=4）+ git diff --check 零问题
- [OK] [PENDING-HARD-GATE] V4 真实 MySQL 8.4 硬门禁（tests/test_schema_s2_mysql_explain_and_concurrency.py 与 tests/test_document_file_read_session_mysql.py）：因当前环境 DOCKER_NOT_RUNNING 且未配置 MD2WORD_TEST_MYSQL_* 尚未连库执行，列为上线前硬门禁（不以 fake/skip 替代）。

### Status

[OK] **Completed**

### Next Steps

- 上线前硬门禁（V4）：在真实 MySQL 8.4 环境显式配置 MD2WORD_TEST_MYSQL=1 及 loopback 临时连接参数运行 tests/test_schema_s2_mysql_explain_and_concurrency.py 与 tests/test_document_file_read_session_mysql.py，确认 6 条 EXPLAIN 计划、并发无死锁与 v1->v2 四阶段演练全绿。
- 按四阶段在线发布 Runbook 推进生产：Phase 1 --schema-only -> Phase 2 Dual-Write（开关关）-> Phase 3 无偏移 --backfill-only + --check-only --verify-backfill -> Phase 4 灰度开启 JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true。


## Session 81: 第一批零 DDL 租约执行围栏、恢复锁续租与停机竞态修复

**Date**: 2026-12-06
**Task**: 第一批零 DDL 租约执行围栏、恢复锁续租与停机竞态修复
**Branch**: `main`

### Summary

完成静态复审第一批 4 项零 DDL 可靠性加固：1) StageLeaseGuard 引入单调时钟本地过期红线、锁分离、不可恢复异常即置 lease_lost 及外部副作用前 ensure_lease_active 校验（MinerU 上传前 fail-closed）；2) 三端持久化新增 renew_translation_batch_lease（MySQL 严守 job->batch 锁序），引入 TranslationBatchLeaseGuard 与 TranslationLeaseLostError 实现长分片片间续租与失守静默让出；3) 抽离 app/core/coordination/distributed_lease.py 解耦 document_jobs 与 files.cleanup_lock，启动/周期恢复主循环接入 refresh_lock 续租与失守即停，新增启动恢复单轮上限；4) 修复 app/main.py lifespan 关闭共享总超时并在仍有存活后台线程时跳过销毁共享 runtime。128 项定向单测、依赖/OpenAPI 门禁与仓库卫生全绿；真实 MySQL 8.4/Redis/Celery/远端外调留待远端准生产验收。

### Git Commits

| Hash | Message |
|------|---------|
| `a3e8dfe6` | (see git log) |

### Status

[OK] **Completed**


## Session 82: 补齐 IR 转换租约让出时 get_document_job 异常兜底（零 DDL）

**Date**: 2026-12-06
**Task**: 补齐 IR 转换租约让出时 get_document_job 异常兜底（零 DDL）
**Branch**: `main`

### Summary

根据 diff 审查意见补齐 app/domains/document_jobs/execution.py 中 IR 转换阶段 5 处 ensure_lease_active() 与相邻 1 处 should_abort() 让出分支的 get_document_job() 异常兜底（复用局部 _latest_job_after_abort），防止 DB 断连二次异常落入 fail_stage_attempt 误标任务失败；补充定向回归单测 test_ir_conversion_lease_abort_db_read_error_does_not_fail_job。独立定向回归 15+26 项与仓库卫生检查全部通过（零 DDL）。验证中顺带实证发现一处无关既有缺陷：app/services/renderer/resource_identity.py 使用 marshal.dumps(fn.__code__) 在 CPython 3.11 中会随 document_ir_hash 首次执行改变字节码对象哈希，留待单独评估修复。

### Git Commits

| Hash | Message |
|------|---------|
| `1c05a747` | (see git log) |

### Status

[OK] **Completed**


## Session 83: 修复 resource_identity.py 渲染器指纹不稳定问题

**Date**: 2026-12-06
**Task**: 修复 resource_identity.py 渲染器指纹不稳定问题
**Branch**: `main`

### Summary

将 renderer_implementation_identity 从受 CPython marshal v4 FLAG_REF 引用计数、PYTHONHASHSEED（frozenset 顺序）和 co_filename 影响的哈希改为基于规范化 CodeType 结构的确定性 SHA-256，并在首次计算前预加载 app.services.renderer 与 app.conversion.docx_rules 全部子模块消除冷/热进程漂移；补充 tests/test_renderer_resource_identity.py（3/3 通过），同进程联合验证 test_lease_fencing_and_shutdown_hardening_batch1.py + test_document_job_stage_lease.py（41/41 通过）及发布/渲染证据测试（11/11 通过），不涉及 DDL，未 push。

### Git Commits

| Hash | Message |
|------|---------|
| `4d4693bd` | (see git log) |

### Status

[OK] **Completed**


## Session 84: 统一 execution.py 两处 CAS 未命中后的安全回读

**Date**: 2026-12-06
**Task**: 统一 execution.py 两处 CAS 未命中后的安全回读
**Branch**: `main`

### Summary

将 app/domains/document_jobs/execution.py 中 _convert_and_save_document_ir 的翻译分支与直转分支 CAS 返回 None 后的两处 get_document_job 回读统一改为 _latest_job_after_abort()，避免 DB 断连二次异常误入 fail_stage_attempt；在 tests/test_lease_fencing_and_shutdown_hardening_batch1.py 补充两条路径的回归测试，验证 test_lease_fencing_and_shutdown_hardening_batch1.py + test_document_job_stage_lease.py（42/42 通过）及仓规校验通过，不涉及 DDL，未 push。

### Git Commits

| Hash | Message |
|------|---------|
| `b4b71138` | (see git log) |

### Status

[OK] **Completed**


## Session 85: 统一 execution.py 快速路径两处 CAS 未命中回读

**Date**: 2026-12-06
**Task**: 统一 execution.py 快速路径两处 CAS 未命中回读
**Branch**: `main`

### Summary

将 app/domains/document_jobs/execution.py 中 _convert_and_save_document_ir 的 _latest_job_after_abort() 提升至方法顶部，统一覆盖租约前与租约后两处 document_ir_file_id 快速路径 CAS 返回 None 后的回读，避免 DB 断连二次异常误入外层 fail_stage_attempt（保留向 start_generation 正向移交的读取语义）；在 tests/test_lease_fencing_and_shutdown_hardening_batch1.py 补充两条快速路径回归测试，联合验证 43/43 通过且仓规校验 0 命中，不涉及 DDL，未 push。

### Git Commits

| Hash | Message |
|------|---------|
| `5ec6e6aa` | (see git log) |

### Status

[OK] **Completed**


## Session 86: 修复全仓测试 9 项既有失败并更新 PR #101

**Date**: 2026-12-06
**Task**: 修复全仓测试 9 项既有失败并更新 PR #101
**Branch**: `main`

### Summary

修复全仓 unittest 9 项既有失败/报错（零 DDL）：1) app/domains/files/result_registration.py::normalize_expires_at_utc_us 改用 utcoffset 差值避免跨 MINYEAR/MAXYEAR 时区触发 OverflowError，并补充边界回归测试；2) app/core/errors.py 补齐 ApplicationErrorCode 缺失的 csrf_failed 并同步 test_application_errors.py 契约断言；3) tests/test_acceptance_center_api.py 与 tests/test_fastapi_jobs_backend.py 共 6 处在纯匿名/X-Admin-Token 请求前清理登录留存的 HttpOnly Cookie（保留 build_auth_header 与 test_s3_file_upload 的 CSRF 行为）；4) 同步 test_fastapi_jobs_backend.py:4240/4254 断言为代次唯一 document-job-*-g*-* 任务 ID。定向验证 22 项（跳过 2 项真 MySQL 用例）+ 16 项 Cookie/CSRF/S3 用例 + 仓规检查全部通过，并推送更新 fix/lease-fencing-batch1（PR #101）。

### Git Commits

| Hash | Message |
|------|---------|
| `f0ffd626` | (see git log) |

### Status

[OK] **Completed**
