# DocumentJob 模式与 direct 资源合同

## 1. 范围与触发

修改任务模式、创建 schema、资源绑定、重试/克隆或任务配置 UI 时适用。后端模式 owner 是 `app/domains/translation/modes.py`，前端名称/能力 owner 是 `frontend/src/utils/format.ts`；避免在入口各自复制模式表。

## 2. 接口

- `POST /api/v1/document-jobs`：`mode` 或 `translation_mode` 选择模式。
- `POST /api/v1/document-jobs/{id}/retry`：保持模式与 generation 合同。
- `POST /api/v1/document-jobs/{id}/clone`：保持源任务模式，新任务 ID；不是模式切换接口。
- `GET /api/v1/document-jobs/config-summary`：只读资源摘要，包含四方向元数据，不执行翻译。

## 3. 请求、响应与展示

规范值为 `direct/en2zh/ru2zh/zh2en/zh2ru`，分别对应既有五种 `*_pdf_to_word` mode。用户名称为“原文 PDF 转可编辑 Word”、英译中、俄译中、中译英、中译俄。

- 历史 `zh2zh`、`zh_to_zh` 仅在服务端输入归一为 direct。请求 schema 在 Literal 前处理明确 alias；OpenAPI/前端枚举保持五值，响应/snapshot/event 保存规范值。
- direct 使用模板、MinerU、符号与排版规则，不调用翻译术语服务、Profile payload/Prompt 解析、Provider 或翻译批次服务。符号规则 `term_rule_set` 不属于翻译术语。
- PDF 任务在 `request_snapshot.resources.mineru.language` 绑定 MinerU v4 语言包。无版本化资源快照时，绑定在 `request_snapshot.mineru_language`。Worker 提交 `/api/v4/file-urls/batch` 时用绑定值作为顶层 `language`。中译英和中译俄使用 `ch`，俄译中使用 `east_slavic`，英译中使用 `en`。
- 新建 direct 任务和重选配置的 direct 克隆按 `document_language` 绑定语言，`zh`、`en`、`ru` 分别使用 `ch`、`en`、`east_slavic`。`auto` 使用任务创建时的 `MINERU_LANGUAGE`，应用同样的别名映射，其它已配置语言包原样传递。
- 克隆省略 `document_language` 时沿用源任务文种。`keep_source_snapshot` 要求文种与源任务一致，并继承源任务绑定的 MinerU 语言。`use_current_defaults` 和 `select_published_versions` 允许在既有模式的文种准入范围内修改文种，按新建任务的规则冻结语言。
- direct 的新请求不接受非空 `term_version_id`、`translation_term_set_id/version`、`translation_profile_id/version`。校验必须在翻译加载与 mutation 前，但仍保留权限/状态检查优先级。
- 历史 direct 快照可读；默认 retry、keep-source clone 的惰性字段不重新加载或回写清理，源任务与审计保留。
- 新建和 clone 在写任务和投递前检查最终绑定的模板版本。缺 YAML 或会读取外部页眉 Logo 的历史绑定为 `legacy_internal_only`。保留源快照的 clone 仍创建新任务，必须认证原绑定并通过新任务准入。版本化入口的默认资源失败不得降级为无快照任务。
- 旧任务的同一代恢复及重试沿用历史绑定。普通 DOCX 下载保持 `internal_only`。任务详情、开始新代和正式发布共享内部专用原因，发布同时复核旧的冻结来源。已有正式发布记录及最终件保留其原有冻结证据。
- direct UI 隐藏翻译资源、Prompt/模型、Provider/AI 调试区，折叠快照也使用只读投影。不能改响应原对象或用隐藏代替后端授权。
- 克隆追溯中的 `clone.source_term_version_id` 也属于翻译字段，direct 展示副本仅移除该字段，保留来源任务、模板和策略；翻译任务仍完整展示。
- 只过滤已知翻译资源 warning；未知 warning、P0 blockers、模板/符号规则错误保留。翻译方向缺资源继续禁用。
- 页面动作消费后端 `available_actions`；模式能力不用于推断发布资格，不增加前端状态机。

## 4. 验证与错误矩阵

| 条件 | 结果 |
|---|---|
| alias 单字段/与 direct mode 相符 | canonical direct；正常权限和源文件验证。 |
| 规范化后双字段冲突 | 400 `invalid_request`。 |
| 未知、空串、非法类型 | 422 `validation_error`，不静默变 direct。 |
| 有权限的 direct 新请求显式翻译资源 | 400 `invalid_request`，零加载/绑定/投递副作用。 |
| 无资源重选权限 | 保留现有 403。 |
| Operator debug true / Admin direct debug true | 403 `role_forbidden` / 400 `invalid_request`。 |
| 必需 P0 执行链未就绪 | 503 `document_jobs_not_ready`。 |
| 已提交批次或已登记结果包 | 恢复既有批次或结果，不因语言映射变化重新上传。 |
| 未提交的历史任务缺少 MinerU 语言快照 | 按任务模式和现有 `MINERU_LANGUAGE` 回退，应用同一映射。 |
| `keep_source_snapshot` 指定不同的 `document_language` | 409 `conflict`，`error.reason_code=clone_document_language_conflicts_with_snapshot`，在创建任务和投递前拒绝。 |
| 新建或重选配置的 direct 克隆显式选择原文语言，配置另一语言 | 两种快照均绑定显式文种对应的 MinerU 值，后续环境配置变更不会改变请求。 |

## 5. 正常、缺省与非法场景

- 正常：direct 绑定 published 模板和符号规则，生成一份主 DOCX，零 AI/批次/翻译 Artifact。
- 缺省：未给 mode/translation_mode 使用 direct；翻译默认资源缺失不构成 direct 的翻译依赖。
- 非法：direct 传显式翻译术语，不能先加载后丢弃；未知模式不能回退 direct。
- 历史快照可保留 `zh`、`ru`。再次上传时在请求边界转换旧值，默认重试保留历史记录。重绑术语时沿用已有 MinerU 语言，复用解析结果时保持语言证据。继承旧快照的克隆在新任务副本绑定规范语言包。源任务缺少绑定时，克隆在创建时冻结按模式和配置得到的回退值。

## 6. 必要测试

- `tests.test_document_job_modes`：真实请求 schema alias、双字段与非法输入、direct 零翻译加载/单 DOCX、拒绝无 mutation、历史 retry/clone。
- `tests.test_document_job_modes` 的 MinerU 语言回归覆盖五种模式的快照与序列化请求、两种快照下新建和重选配置的 direct 克隆的 `zh/en/ru/auto` 及配置漂移、保留快照时的文种校验和继承、历史任务缺字段及术语重绑重试。
- `tests.test_fastapi_jobs_backend`：复用四方向资源、语言匹配、debug/owner 权限和正式 Worker 回归。
- `frontend/src/utils/format.test.ts`、`documentJobConfig.test.ts`：模式能力、精确 warning 过滤、投影不修改输入。
- mock API UI smoke：两角色 direct 创建/详情、翻译切 direct payload、展开快照隐藏、长文案宽度与键盘。
- OpenAPI 由 `scripts/ops/export_openapi.py` 生成，`check_release.py` 检查；不得手改生成 JSON 或放宽断言。

## 7. 错误与正确做法

错误：schema 先以五值 Literal 拒绝历史 alias，只在 service 内做归一；或 direct 先调用翻译术语服务，再把结果设为 None。

正确：输入 alias 在 schema 类型检查前归一；应用层 direct 在进入翻译依赖前结束该分支。

```python
# 原文转换只解析普通转换资源，历史被动字段不能激活翻译加载。
if not spec_for_document_job_mode(mode).is_translation:
    return None
```

UI 同样先按共享模式能力判断是否展示，再构造展示副本；不能用删除后端 snapshot 字段来隐藏配置。

新建任务和克隆共用快照构建器解析和写入 MinerU 语言。例如指定 `use_current_defaults` 的 direct 克隆在 `document_language=zh`、`MINERU_LANGUAGE=en` 时绑定 `ch`。Worker 使用快照，以保证入队后的语言选择稳定。

## 8. 执行阶段与恢复合同（CON-102）

CON-102路径A已获规划审核，候选按first-valid-receipt实现；实际定向证据和独立复核见当前任务receipt-validation.md/receipt-review.md。真实MySQL及部署文件系统锁语义的启用门未完成前，不得据本节直接启用生产写者。

### 8.1 范围与触发

修改 DocumentJobStage、执行/批次推进、失败定位、取消/恢复、事件或前端阶段消费者时适用。模型 owner 为 `document_jobs/models.py`，推进和事件 owner 为 `execution_support.py::DocumentJobLifecycle`，`execution.py` 负责宿主编排并向协作者传递同一生命周期实例；批次状态与主任务 stage 是不同合同。不得为拆阶段重写 Renderer/Provider 算法或提前增加质量/复核/交付状态。

### 8.2 接口与存储

- `DocumentJobRecord.stage/failed_stage`、`DocumentJobEventRecord.stage` 使用同一后端阶段类型；三个新增值为 `translating/translation_validating/quality_checking`，只与主任务 `status=running` 配对。
- GET detail/events/incidents 与 saved views 消费该合同。响应的 stage/failed_stage 仍为字符串，前端类型同步并保留未知值原文展示，筛选未知值仍拒绝。
- file/sqlite/MySQL继续保存JSON payload，内部新增prepared_result（旧记录None），文件候选复用pending_upload与协议metadata；无表列/DDL/backfill、计时字段或状态开关。OpenAPI只能通过现有生成器维护。局部原子写入的唯一规范见[Database Guidelines](./database-guidelines.md#documentjob-结果登记的局部原子合同con-102)。

### 8.3 推进与事件合同

- direct 从 ir_converting 直接进入 rendering，再经 quality_checking、uploading 完成；不得进入翻译依赖。
- 翻译在 source IR 保存后、批次投递前进入 translating；仅当前代有效叶子批次全成功或零单元空计划才能进入 translation_validating。
- translation_validating 承载现有 ID 合并和回填，不表示已具备 ProtectedToken/数字/术语算法。最终 IR 通过后才进入 rendering。
- quality_checking 承载现有 evidence/ensure，必须早于 generated_word 登记；确定性丢失的门禁与 QUALITY-004 不变。
- 新阶段事件保持 generation、trace、安全摘要与真实阶段。duration_ms 只填本次实际可测耗时；进程重启后的未知总耗时不猜值。
- 恢复入口须主动收敛已成功批次，不只依赖末批回调；旧 ir_converting 在途翻译和历史记录可继续读取/恢复。

### 8.4 验证与错误矩阵

| 条件 | 必须行为 |
|---|---|
| 新stage与queued/succeeded等错误status配对 | 模型拒绝，不静默归一。 |
| Provider/单批次校验最终失败 | failed_stage=translating，保留translation_failed与原批次预算/审计。 |
| 全量missing/extra ID；重复ID/回填错误 | failed_stage=translation_validating；分别保留translation_fan_in_mismatch或translation_failed。 |
| 翻译结果文件读取/最终IR存储失败 | 保留存储错误oss_failed，failed_stage准确，不伪装为Provider失败。 |
| DOCX evidence/完整性失败 | failed_stage=quality_checking、error_code=render_failed，主件不登记。 |
| 旧generation、取消或终态回流 | 拒绝推进，不复活任务或污染当前代。 |
| quality_checking或uploading空结果槽位且缺少可复用主件/内存bytes | 原子要求本代/最终IR及receipt仍空，记录来源后回rendering重建重验；不重复MinerU/Provider，不降低进度。 |
| uploading已有receipt | 所有调用仅物化同一file_id并按receipt完成，不再回rendering、选件或写对象；物化冲突/到期删除按uploading/oss_failed关闭。 |
| 迟到候选失败或旧快照回退 | receipt为空的原子条件拒绝其修改；不能按另一调用的current.stage误写失败。 |
| 自动发现旧代、缺代数或不同最终IR的主件 | 保留历史，但不晋升为当前结果；不能把缺失代数猜成0。 |

### 8.5 正常、旧记录与失败场景

- 正常：四方向翻译共享阶段序列，批次queued/running/split/succeeded不来回改变主任务stage；direct无翻译事件或Provider调用。
- 旧记录：保留全部旧stage和事件；明确result_file_id按既有重试语义验证所属任务、类型和可用状态后复用；扫描发现只能选择同代/同最终IR主件。
- 失败：新阶段的取消/超时/终态保护与主入口guard必须同时覆盖；不能仅加Literal而使任务滞留，也不能放宽guard跳过质量门禁。
- 并发：允许私有pending候选重复计算/写入，每个候选独立key，首次有效receipt原子选定唯一身份。receipt前的阶段/回退/候选失败要求空槽；之后只允许匹配receipt收尾。取消/timeout可胜出，retry原子换代清槽，旧调用不复活任务。不承诺整条转换exactly-once；batch仓储的既有并发边界不因此升级。
- 部署：全部读者先支持新stage并保留receipt、具备原子写入/候选可见性；旧API写者和Worker均退出后才启新写者。回滚先停止消费/相关写入、收敛或保留在途，只回上述兼容版本；兼容读者保留HEAD旧执行器时暂停全部DocumentJob消费/内联执行，不将该候选作为活跃Worker回退版本；不清洗字段/审计/文件。

### 8.6 必要测试

- 后端真实应用服务配合fake外部端：五种模式序列、零单元、split/fan-in、失败分类、取消/超时/重投/旧代、主件恢复与质量先于登记。
- repository合同：新旧record/event/failed_stage/receipt往返、空槽/receipt/IR条件、原子双retry与取消/timeout；file双进程/SQLite真实连接竞争及锁释放；fake MySQL只核SQL形状，真实InnoDB专项为写者启用门。
- 前端：阶段文案/URL guard单测，定向mock API smoke实际显示新值和未知值、执行阶段筛选、保留URL与后端动作禁用。
- first-valid-receipt定向证明A上传/B恢复及迟到失败、选定后禁止回退、四点中断、候选独立key/字节checksum/evidence、列表/按ID/技术Token隐藏候选、物化与保留期不复活；legacy仅唯一可核验同代/IR件，矛盾不猜最新。
- 稳定候选执行既定release；未变的前端unit/build/smoke和Renderer component证据可复用。线上/Word证据另行明确，不冒用离线结果。

### 8.7 错误与正确做法

错误：只把三个值加到Literal；批次仍只接受ir_converting，质量仍在rendering，恢复扫描取任意历史主件。

正确：同时更新模型、推进guard、失败/取消/超时、恢复及真实消费者；自动恢复严格检查来源，重新生成的字节必须重走quality_checking后才能登记。

```python
# 阶段变化必须核对当前代和执行状态，旧回流不能覆盖新的执行尝试。
if job.retry_count != generation or job.status != "running":
    return job
```


### 8.8 结果候选与下载可见性

质量检查通过后，先登记带`document_job_result_protocol=1`的pending候选，再写含file_id的唯一对象key。文件服务拥有对象和descriptor，DocumentJob仓储拥有当前generation/最终IR的结果槽位；选定后的所有恢复者只能物化该receipt，最后才绑定result_file_id并完成。候选/receipt均不新增公开API字段或前端状态机。

新协议generated_word必须是合法完成任务的当前result_file_id才可出现在任务files及下载签发/Token消费；receipt存在时不能通过同代fallback暴露其他generated_word。未绑定或取消后的候选即使已物化也不可成为用户主件。明确历史result_file_id合法复用保留；普通/files/{id}仍只提供原权限内metadata读取，Admin库存观察不能代替任务交付资格。旧文件/快照/审计不删除，不覆盖不可变发布件。

### 8.9 取消主动传播与外部在途工作对账（P2-11）

- `cancel_job` 在 CAS 置 `canceled` 后必须同步执行三层动作：对任务队列发送软撤回（`terminate=False`）、原子取消本代全部 `pending`/`queued` 翻译批次并撤回其队列任务、诚实识别在途 `running` 翻译批次与 MinerU `parsing` 批次（依 `provider_cancellation_semantics.py` 遵守 MinerU 不支持远端取消的事实，不伪造上游 cancel 调用）。
- 无在途外部工作时立即落盘 `cancellation_settlement.state="settled"` 并写 `job_cancellation_settled`；存在在途外部工作时落盘 `state="pending_settlement"` / `external_work_may_continue=true` 并写 `job_cancel_external_work_may_continue` 告警。
- 当 MinerU 轮询检查、流式下载分块中断、迟到回调被忽略，或全部在途翻译批次在分片检查点/返回后收敛为非 `running` 终态时，统一经 `DocumentJobLifecycle.settle_cancellation_if_ready` 自动推进为 `settled`。测试：`tests/test_document_job_cancellation_settlement.py`。

### 8.10 阶段执行互斥租约、Celery 防饿死与 CON-102 `point="object"` 演进合同（第二批 B / 决策 2B-1）

- **四阶段有界互斥与全链路 Fencing**：
  - `mineru_upload`（仅覆盖无 `mineru_batch_id` 时的导出与批量提交；抢锁失败立即返回，严禁跌落轮询；写回 `batch_id` 原子清租约，远端等待解析期间零持锁）、`mineru_download`（轮询下载与回调下载共享互斥；下载流 `should_cancel` 并入 `guard.lease_lost.is_set()`；回调遇活跃租约让出时经 `release_callback_message_lease` 回退 `pending` 且 `execute_job` 不跌落 `run_parse`）、`ir_converting`（翻译分支在提交 `source_document_ir_file_id` 并清空租约、**退出 `StageLeaseGuard` 之后**再同步调用 `start_generation` 杜绝重入死锁）与 `rendering`（覆盖 `rendering -> quality_checking -> uploading` 至 `prepare_document_job_result` 原子清租约；最终 `finish_prepared_result` 在退出 `StageLeaseGuard` 后幂等执行）。
  - 全部租约内状态推进、对象/页级降级写回、`prepare_document_job_result` 及 `mark_failed` / `fail_stage_attempt` 异常收口均校验 `expected_stage_lease_token`，确保租约过期被新 Worker 接管后僵尸 Worker 绝不可误杀新持有者；控制面 `mark_timed_out` / `cancel` 不传 token 保持抢占。
- **Celery 崩溃防饿死续投与恢复联动**：
  - `app/workers/document_tasks.py::stage_lease_retry_countdown()` 在任务因活跃阶段租约让出时返回有界 `countdown` 触发 `_task.retry(countdown=...)`（不递增业务 `retry_count`）；租约刚过期（`expires_at <= now`）返回 `1s` 立即接管；`timeout_at is None` 受有界重试上限保护；`run_document_job` 观察到 `running` 且 `timeout_at <= now` 时主动调用 `mark_job_timed_out()` 收口终态。
  - `recovery.py::_is_stale_active_job()` 联动 `stage_lease`：活跃未过期租约不判 stale，已过期租约立即判 stale 加速接管。
- **CON-102 `point="object"` 授权演进（决策 2B-1：R3 候选产物 6 步核验复用）**：
  - `render_execution.py::build_result_artifact_identity_key()` 基于代次、最终 `ir_file`（降级替换 IR 后重算）、实际物化 `template_docx` / `layout_config` / `symbol_rules` / `logo` 字节哈希、`layout_strategy`、`wide_table_landscape_enabled`、`image_budget`、`resources_publishable`、`legacy_internal_only` 与 `renderer_implementation_sha256` 计算 `metadata["artifact_identity_key"]` 写入候选元数据。
  - 在 `StageLeaseGuard` 内、资源解析之后且 `recovery_from` 回退之前，按 `list_document_files_for_job(job.id, file_types=("generated_word",))` 检查同代未物化候选，严格执行 6 步核验：（1）`FileUploadService.verify_result_candidate_object()` 校验未过期/无 `deletion_claim`/完整字节摘要并提取真实存储 `ETag`（S3 优先同次 `get_object` 响应，缺时试 `head_object`，缺失返回 `None`）；（2）核对 `template_version_id` 与质量证据字段；（3）`ensure_renderer_integrity()`；（4）`verify_report(...)` 必须返回非 `None`；（5）`read_private_provenance()` 核对 `publication-render/v1`、IR 与 `renderer` 实现一致；（6）`validate_candidate_binding()`。
  - 6 步全通过则跳过重渲染且不发虚假 `recovery_from` 回退事件，直接 `prepare_document_job_result` → 退出租约后 `finish_prepared_result` 物化完成；任一步失败安全回退正常重渲染并生成新 `file_id`。`point="pending"`（无物理对象）、CON-102 落选候选不可见/下载 409 与独立对象路径字节隔离不变式均保持不变。测试：`tests/test_document_job_stage_lease.py`、`tests/test_document_job_result_persistence.py`。

### 8.11 异步防卡死、跨进程停机、软超时闭环与集群低频周期扫尾（第三批 A）

- **翻译批次 `queued` 永滞消除与软超时/停机收口（R-P0-1）**：
  - `TranslationGenerationCoordinator.enqueue_runnable()` 先生成唯一 `task_id` 写入 `queued` 并刷新 `updated_at`，调用队列投递若抛异常则原子 CAS 回退 `queued -> pending`（不递增 `attempt_count`）、记 warning 后直接 `return`（严禁上抛破坏 `installation.py` / `provider_call.py`）。
  - `reset_expired_leases()` 统一 `to_utc()` 比较，除回收过期 `running` 租约外，额外将滞留超 `TRANSLATION_BATCH_QUEUED_STALE_SECONDS`（默认 `120s`，`0` 禁用）的 `queued` 批次安全回退为 `pending`（不耗 `attempt_count`）。
  - `provider_call.py` 与 `document_ir_translator.py` 放行并捕获 `SoftTimeLimitExceeded`（映射 `translation_batch_timeout` 并经 `failures.handle_failure` 释租）；Worker 优雅停机通过独立 `TranslationWorkerShutdownError` 分支处理，未调用 Provider 前回退 `attempt_count` 释租回 `pending`，绝不混入取消分支误标 `canceled`。
- **预览 `busy` 续投闭环（R-P0-2）**：
  - `app/workers/document_tasks.py::preview_busy_retry_countdown()` 覆盖 `running`（含 `artifact_stage="registering"`）与 `pending`/`failed + next_retry_at > now` 两类 `busy` 态，在 `run_document_job` 经 `_task.retry(countdown=...)` 续投（以 `job.timeout_at` 为绝对上限，不设小固定 `max_retries`，不递增 `job.retry_count`）。
- **Celery `prefork` 跨进程停机、全链路软超时与唯一 `task_id`（R-P0-3）**：
  - `worker_init` 在 MainProcess fork 前预设 `MD2WORD_WORKER_SHUTDOWN_FLAG_PATH`，`worker_shutting_down` 同时置位内存 Event 与落盘标记文件，`worker_shutdown` 清理；`StageLeaseGuard.should_abort()` 联动停续并释租，`mineru_execution.py` 下载让出严格与用户取消分支隔离。
  - `DocumentJobLifecycle.mark_timed_out(..., expected_stage_lease_token=...)` 支持租约令牌防僵尸误杀，`render_execution.py`、`render_result.py`、`preview.py` 与 `_failure_policy.py` 全链路准确归类 `SoftTimeLimitExceeded` 为 `document_job_timeout`。
  - 全仓 6 处入队点经 `enqueue_with_task_id` 按次生成唯一 `task_id`（兼容旧测试桩），`recovery.py` 移除未使用的 `fastapi` 导入。
- **集群锁保护的低频周期扫尾**：
  - `DocumentJobRecoveryService.run_periodic_recovery_sweep()` 复用 `document_job_periodic_recovery:sweep` 锁，注入可选 `translation_batch_repository`，通过 Sweeper 专用判定（不改动手动 `/replay` 的 600s 契约）自愈 `<600s` 滞留翻译批次、过期预览租约、`timeout_at` 超时与超宽限 `pending`/`queued` 任务，并 CAS 刷新 `updated_at` 与 `-sweep-` 标记任务 ID 杜绝跨副本重复补投风暴。测试：`tests/test_document_job_async_resilience_batch3a.py`。
