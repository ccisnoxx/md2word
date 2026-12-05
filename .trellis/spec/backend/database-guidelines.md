# Database Guidelines

The backend currently uses explicit metadata adapters, not an ORM. Metadata can be stored in local files, sqlite, or MySQL; artifact binaries are configured separately.

Evidence:

- `app/core/config.py`
- `app/infrastructure/persistence/factory.py`
- `app/infrastructure/persistence/file/backend.py`
- `app/infrastructure/persistence/sqlite/backend.py`
- `app/infrastructure/persistence/sqlite/schema.py`
- `app/infrastructure/persistence/mysql/backend.py`
- `app/infrastructure/persistence/mysql/schema.py`
- `app/infrastructure/persistence/mysql/jobs.py`
- `app/infrastructure/persistence/sqlite/jobs.py`
- `app/infrastructure/persistence/file/jobs.py`
- `docs/runbooks/backend.md`
- `tests/test_database_job_repository.py`

## Metadata Backend Selection

`Settings.jobs_repository_backend` controls metadata storage:

- `file` is the code default and local development backend.
- `database` means sqlite, using `Settings.jobs_metadata_database_file`.
- `mysql` means MySQL through PyMySQL and `MysqlPersistenceConfig`.

`build_persistence_adapters()` in `app/infrastructure/persistence/factory.py` is the single wiring point for backend-specific repositories. Add new repository ports to `PersistenceAdapters`, then implement and wire each supported backend there.

产物二进制不写入 SQLite/MySQL 元数据表。正式 `FileUploadService` 继续由 `Settings.jobs_artifact_storage_backend` 选择 `local_file`、`local_object` 或 `s3`；旧 jobs artifact adapter 已移除。该配置与健康输出语义保持。

## Repository Ports And Adapters

Domain code should depend on narrow repository protocols in `app/domains/**/repository.py`. Examples:

- 正式任务端口位于 `app/domains/document_jobs/repository.py`（旧 `app/domains/jobs/repository.py` 已移除）。
- `app/infrastructure/persistence/factory.py` returns a concrete `PersistenceAdapters` object containing implementations for the selected backend.
- `app/main.py` builds the adapters, passes them to the `app/composition/*` assembly functions, and stores them on `AppRuntime`.

When adding persistence for a domain, keep the domain protocol in `app/domains/<domain>/repository.py`, and put backend implementations under `app/infrastructure/persistence/file`, `sqlite`, and/or `mysql`.

当前未建立此约定：resource versioning and several governance repositories are only wired for MySQL in `build_mysql_persistence_adapters()`. File and sqlite adapters often return `None` for those optional ports, so services must explicitly guard MySQL-only behavior instead of assuming every backend supports it.

## Schema And Migration State

当前未建立此约定：there is no Alembic or versioned migration directory.

Schema creation is bootstrap SQL in code:

- sqlite statements live in `app/infrastructure/persistence/sqlite/schema.py`.
- MySQL statements live in `app/infrastructure/persistence/mysql/schema.py`.
- `SqlitePersistenceBackend` 和 `MysqlPersistenceBackend` 在 `initialize=True` 时调用 `initialize_schema()`。服务入口由 API 工厂启用，Worker 和其他默认 Runtime 装配透传 `initialize=False`。直接使用后端的迁移工具按各自显式入口执行。

MySQL 的 `initialize_schema(connection)` 不止建表：按建表、maintenance SQL、补列、post-column SQL、删除旧索引、补索引的顺序执行。`_ensure_column()` / `_ensure_index()` 查询 `INFORMATION_SCHEMA` 后决定是否执行 ALTER；这是启动时 schema maintenance，不是有版本账本的 up/down migration。SQLite 在 CREATE TABLE/INDEX IF NOT EXISTS 后检查 DocumentJob 状态列并幂等补列；payload 回填仍由显式工具执行。旧 jobs shadow copy 工具已移除，不作为正式 DocumentJob 的迁移入口。

既有定向证据为 `tests/test_database_job_repository.py::PersistenceAdapterTests.test_mysql_schema_maintenance_adds_missing_translation_term_columns_without_if_not_exists`：fake MySQL 验证缺列维护及 SQL 兼容形状，不能据此宣称真实 DDL 原子回滚或并发初始化安全。首次持久化字段变更仍须在对应任务设计前滚、backfill、兼容窗口和回滚/不可逆处理；不能等发布阶段才补设计。BAS-001 的当前运行证据见 `docs/implementation/baseline-verification-2026-10-12.md`。

Do not add ORM migrations or PostgreSQL assumptions inside feature work unless the task explicitly establishes that new convention. `docs/dev/backend-local-setup-and-architecture.md` and `docs/runbooks/backend.md` both state the current production-oriented metadata backend is MySQL, while PostgreSQL is not present.

旧 `jobs`、`job_files`、`stage_messages` 的建表和仓储已移除。不得因此删除 `job_events`：SQLite/MySQL 的正式 DocumentJob 事件仍读写该表。既有生产旧表保持原状，另由 B08 治理，本任务不提供 DROP 或旧任务迁移。

## Storage Shape

The dominant adapter pattern stores Pydantic model payloads as JSON and keeps a small number of indexed columns for lookup/sorting/status:

- 正式主记录由 `document_jobs.py` 写入 `document_jobs.payload`，事件使用 `job_events.payload`（旧三种后端的 `jobs.py` 均已删除）。
- file 正式任务写 `document_jobs/<id>/job.json` 与 `events.jsonl`，正式文件由 `files.py` 写 `document_files/`。
- `file/backend.py` 通过临时文件与 `replace()` 写 JSON，通过追加 JSONL 写事件。

Pydantic 记录使用 `model_dump(mode="json")`、`model_dump_json()`、`model_validate_json()` 持久化；共享模型兼容逻辑保持在其现有所有者。

## Query And Transaction Patterns

Use parameterized SQL:

- MySQL adapters use `%s` bind markers with tuple parameters.
- sqlite adapters use `?` bind markers with tuple parameters.

Do not format user or request values directly into SQL strings.

连接上下文拥有事务收尾：

- `MysqlPersistenceBackend.connect()` 成功提交、异常回滚、退出关闭；与读取会话共用 `_transaction(connection)` 的原有规则。
- `SqlitePersistenceBackend.connect()` 成功退出时提交，随后关闭连接。
- 默认仍为每个仓储操作的短连接/短事务；下述用户集合写会话构成同领域原子写边界，异常列表读取会话只复用物理连接而不合并事务。没有通用查询构造器、ORM事务管理器或跨领域事务框架。

### 内部用户集合的原子写会话（D08-12）

- `InternalUserRepositoryProtocol.write_session()` 产出局部 `InternalUserWriteSessionProtocol`。创建、字段更新、管理员重置密码、自改密码、首次配置导入这五处生产写者必须先进入会话，再从绑定 writer 读取最新账号/管理员集合、执行业务判断和保存。最后有效管理员规则归 users service；登录、JWT 签发和 Bearer 验证保持只读。
- 集合沿用全局 `role=admin && status=active` 定义。已有有效管理员不能因合法账号变更耗尽；两个已鉴权的竞争请求串行判断，后继按原合同返回 `409 last_admin_conflict`。密码或资料更新也须锁内读改写，不能用旧整记录撤销已提交的角色、组织或 token_version 变化。
- file 在稳定 `internal_users.lock` 上复用跨进程锁，取得后才读 JSON；绑定 writer 只改局部集合，成功退出且有保存时一次 replace。不得锁被替换的 JSON inode或在线删除锁文件。SQLite 在首次账号读取前 `BEGIN IMMEDIATE`，同连接读取/保存。MySQL 同一短事务的首条账号查询完整锁定当前 PRIMARY 用户集合并消费结果，随后才进行同连接读取/保存；具体 SQL 以 `mysql/internal_users.py` 为准，不先建立旧 RR 一致读快照。
- 所有账号写入串行；MySQL 每次写锁定现存用户集合，代价随用户数增长。绑定 writer 不重入公共 save、不开第二写连接，不替换共享 service/backend 属性。字段 provided、逐字段版本递增、无变化不保存和提交后审计保持原合同；存储/提交失败显式传播，不转换成最后管理员冲突或自动重试。
- 主仓储的 `save_internal_user(record)` 保留原签名、返回及独立调用条件，内部进入一次写会话。它仍是低级整记录保存，不新增领域检查或自动合并锁外旧模型；领域安全依赖五处生产写者使用锁内最新值，不可只锁 save。
- 首次配置导入保留锁外配置 IO，锁内再次判空：非空跳过，仍空才整批保存并统一提交。提交前失败时 DB 回滚整批、file 不留下半批；不增加配置必须含管理员的要求。MySQL 空库并发启动仍可能显式死锁失败，不承诺全部成功。
- 不新增 DDL、payload 字段、依赖或运行配置。file replace 不扩张为掉电/任意共享文件系统保证；旧写者不遵守新边界，实际启用须排空旧请求并统一切换全部账号写实例，回退旧写者会重开竞争窗口。

必要验证覆盖真实 file 双进程、SQLite 独立连接、原两管理员三种竞争、旧快照写者、失败释放、bootstrap 整批回滚和低级 save 兼容。fake MySQL 仅验证 SQL/事务形状；真实 MySQL 8.4 的独立连接、RR 等待/当前读与失败释放证据另行取得。实际执行范围和结果见[任务验证记录](../../tasks/11-22-last-active-admin-concurrency/research/implementation-validation.md)，不以默认 skip 代替真实引擎证据。

### 异常列表的局部读取会话

**1. 范围与触发。** 线上分类逐条文件/保护读取反复建连是已测瓶颈。仅异常列表的首次有效复核与分类采用请求级会话；参数校验、起始时钟和搜索归一化先完成，分类结束立即关闭，页内动作仍复用 `observed_result_view`。详情、诊断、下载和POST默认路径不加入会话。

**2. 签名。** `DocumentFileReaderProtocol` 只提供 `get_document_file(file_id) -> DocumentFileRecord | None` 与 `is_document_file_protected(file_id) -> bool`；`DocumentFileRepositoryProtocol.read_session() -> AbstractContextManager[DocumentFileReaderProtocol]`。
`MysqlPersistenceBackend.read_session()` 产出 `Callable[[], AbstractContextManager[Any]]` 作为逐操作连接上下文；`MysqlDocumentFileRepository(..., read_connect=None)` 的局部实例仅让上述两方法使用它。请求级接线在 `app/domains/document_jobs/incidents.py`，读取责任链在 `use_cases/queries.py`、`read_model.py` 和 `access.py`；相关方法显式传递可选 `file_reader`，缺省仍用原仓储。

**3. 合同。** MySQL第一次读取才建物理连接，零读取不建连；每次原操作独立提交/回滚，下一次取得新的事务观察，绝不把会话改成长RR快照。会话退出关闭连接，不自动重连、重试、缓存或跳过读取。局部仓储与显式reader不修改共享service/backend的连接模式。file/SQLite会话无状态，复用原仓储行为。没有新增HTTP字段、数据库列或环境配置；写方法及锁定读取继续使用原 `backend.connect()`。

**4. 校验与错误矩阵。**

| 条件 | 必须保持的结果 |
| --- | --- |
| 文件缺件 | 原None和调用者原有ApplicationError/禁用动作处理 |
| get返回坏JSON、模型或不匹配ID | 原事务已提交后校验并抛出；不变成None，不挪进事务 |
| 保护关系JSON解析失败或SQL失败 | 当前操作回滚并传播；退出会话关闭连接 |
| 可达naive/aware、质量或descriptor错误 | 保留原前缀与时钟，不能为了提速跳过正常任务的检查 |
| 建连、提交、回滚或现有连接失败 | 沿既有错误处理传播、最终释放；不增加自动恢复 |
| 多请求共享应用service | 每请求持有独立reader/连接，不替换singleton字段 |

物理connect/close从多次变为一次，连接层故障机会和关闭时点必然变化；保留业务校验及事务错误顺序，不宣称逐连接运输故障完全等价。

**5. 正常、缺省、错误场景。** 正常：同一reader两次get共享物理连接，但第一次提交后外部更新可被第二次读取观察。缺省：未传file_reader的详情/下载照常逐次建连。错误：保护关系坏JSON回滚并使本请求失败，不能返回未保护或空异常列表。

**6. 必要验证。** fake记录单次建连、逐次提交/错误回滚、零读/异常关闭，以及get校验在commit后而保护解析在事务内。真实MySQL显式确认RR，用第二连接提交文件/保护关系变化，证明下一操作见到新值；fake不能替代。直接回归保护两阶段有效复核、分类前/后到期、页内观察复用、完整响应/summary/动作差分，以及并发reader隔离；具体执行证据见[当前任务](../../tasks/11-06-list-loading-performance/research/incident-session-implementation.md)。

**7. 错误与正确做法。** 错误：在会话末尾统一commit、给共享service临时换仓储，或过滤掉“正常”任务来少读文件。正确：显式传递局部reader并保留原两阶段顺序，每次原读取都结束自己的事务，例如：

```python
with file_repository.read_session() as reader:
    first = reader.get_document_file(file_id)  # 本次读取已结束事务。
    second = reader.get_document_file(file_id)  # 新事务观察，不缓存 first。
```

## 正式回调消息持久化

旧 stage spool 已移除。正式 `DocumentJobCallbackMessageStoreProtocol` 的三种后端共享纯领域状态机 `app/domains/document_jobs/callback_state.py`，零 DDL 新增 `DocumentJobCallbackMessage.lease_token: str | None = None`（仅存内部 JSON payload，不进公开响应）：

- **原子抢占与终态不可覆盖**：MySQL 在单连接短事务内先 `SELECT payload ... WHERE message_id = %s FOR UPDATE`，SQLite 先 `BEGIN IMMEDIATE`，File 使用独立稳定旁路锁 `<message_id>.lock`（`put_or_get_callback_message` 使用 `_dedupe.lock`）；MySQL/SQLite 写回使用带状态条件的 `UPDATE ... WHERE message_id = %s AND status = %s` 并校验 `rowcount == 1`。
- **租约规则**：仅 `pending` 或租约已过期（`lease_expires_at is None` 或 `lease_expires_at <= now`）的 `running` 允许抢占，锁内单调递增 `attempts` 并颁发新 `lease_token`；终态（`processed`/`failed`/`ignored`）一经落库永久不可覆盖。`mineru_execution.py` 使用实例级 `lease_owner`（优先 `JOBS_WORKER_ID`，否则 `worker:<hostname>:<pid>`）与单次尝试唯一 `lease_token`，终态提交必带 `expected_lease_owner`/`expected_lease_token`/`expected_attempts` 与 `allowed_statuses={"running"}`，CAS 失配记脱敏告警且不写重复业务事件。非 Worker 忽略路径（`enqueue_mineru_callback`、`recovery.execute_replay`）须传 `require_expired_lease_if_running=True`，不得覆写活跃未过期租约。
- **验证边界**：`tests/test_callback_message_lease_concurrency.py` 与 `tests/test_database_job_repository.py` 覆盖 File/SQLite 真实并发抢占、过期接管、终态不可覆盖与 fake MySQL `FOR UPDATE`/条件 `UPDATE`/回滚形状；真实 MySQL 8.4 InnoDB 行锁等待与断连释放仍须在隔离/上线前环境另行核验。

## 集群协调与清理锁原子持久化（零 DDL 复用 `file_retention_cleanup_locks`）

- `app/domains/files/cleanup_lock.py` 为唯一纯判定 owner（`evaluate_lock_acquire` / `evaluate_lock_refresh` / `evaluate_lock_release`），扩展 `FileRetentionCleanupLockRepositoryProtocol` 新增原子 `try_acquire_lock`、`refresh_lock`、`release_lock`（`FileRetentionCleanupLockService` 委托至原子端口，异常码保持不变）。
- MySQL 单连接事务按固定字典序 `SELECT lock_name, payload FROM file_retention_cleanup_locks WHERE lock_name IN (...) ORDER BY lock_name FOR UPDATE`，冷表首次并发抢锁遇主键冲突（`1062`）或 InnoDB 间隙锁死锁（`1213`）回滚重入（最多 3 轮，不吞 `1205` 超时或连接故障），更新行带 `WHERE lock_name = %s AND fencing_token = %s` 校验 `rowcount == 1`（`refresh_lock` 无变更时跳过无意义 `UPDATE` 以兼容 PyMySQL 默认未启 `CLIENT_FOUND_ROWS`）；SQLite 使用 `BEGIN IMMEDIATE`；File 使用稳定旁路锁 `config/file_retention_cleanup_locks.lock`。
- 启动恢复以独立命名空间复用同表（零 DDL）：API 全量恢复使用 `document_job_startup_recovery:full`，Worker 轮询恢复使用 `document_job_startup_recovery:worker_polling` 且受 `full` 活跃持有或成功冷却单向抑制；仅 `failed_jobs == 0` 且未中止时写入 `metadata["last_succeeded_at"]`，失败/降级/停机中止立即释放且不写冷却。测试：`tests/test_startup_recovery_readiness.py`、`tests/test_callback_message_lease_concurrency.py`。

## DocumentJob 翻译批次持久化

`DocumentJobTranslationBatchRepositoryProtocol` 由 file/sqlite/MySQL 同时实现。完整根集合安装、一致快照、enqueue/claim、attempt/lease 条件提交、回收和 split 的唯一具体合同见 [翻译批次生命周期与原子边界](translation-batch-lifecycle.md)；不能把 status/generation 的普通读后写当作 CAS。

- 所有运行期写与 CON-102 主记录共享同 job 序列化点；同代旧 attempt/lease、旧 generation、取消或终态停止不能污染胜出账本和结果。
- file 在 `document_job_translation_batches/` 保存每批一个 JSON；sqlite/MySQL 仍沿 payload 加 batch_id/job_id/generation/status/时间索引，不为 TR-406 增加持久化字段。
- 根计划从锁外权威 source/config 计算，一次完整安装；已有 ID 不覆盖可变现态。数据库回滚完整集合，file 残缺恢复明确失败，不引入事务日志或安装标记。
- 改字段或状态迁移时同步三 adapter、fake MySQL 与真实 file/sqlite 合同测试；仅事务语义变化不要求新增 DDL。CON-103 原有状态 schema bootstrap 属已验收依赖基线。


## DocumentJob 结果登记的局部原子合同（CON-102）

触发：修改DocumentJob主记录写入、prepared_result、结果候选的创建/物化/保留期或retry换代。流程与下载规则由[任务模式与阶段合同](./document-job-mode-contract.md#8-执行阶段与恢复合同con-102)定义；本节只拥有持久化保证，不将 batch 仓储改造成全局 CAS。

- `DocumentJobRecord.prepared_result`是内部JSON payload，旧记录缺省None；公开response不增加字段，无DDL/backfill。首次原子选定receipt决定同代/最终IR唯一结果身份，之后不得换件。
- `document_jobs/result_state.py`共用纯条件/更新规则；序列化由adapter负责。所有同job主记录创建/patch/if_current/prepare/retry必须在同一记录序列化点读最新值、检查、验证并写回。create不以upsert覆盖已有ID；非状态patch保留已有receipt。
- `if_current`的generation/最终IR、receipt为空或匹配file ID条件在锁内判断；retry检查当前failed/代数/预算并清槽换代。receipt为空和匹配ID条件互斥；正常竞争拒绝返回None，真实存储/描述冲突不能吞成lost-race。
- file在独立稳定`.lock`文件使用跨进程advisory lock；不能锁随后被replace的JSON inode，不在线删除锁文件，不退化为进程内锁。JSON replace只承诺本任务进程中断恢复，不额外声明机器掉电或任意共享文件系统耐久性。
- SQLite写方法在读取前BEGIN IMMEDIATE，使用同一短连接判断/写入；异常rollback/连接关闭释放锁。MySQL现有InnoDB行在短事务内SELECT FOR UPDATE，同连接读/判断/写；创建使用唯一键insert冲突，沿用commit/rollback。
- `files/result_registration.py`拥有文件不可变descriptor与生命周期条件；同file的create/物化/过期删除写入共享其adapter序列化点。结果candidate先insert pending metadata再写独立key；物化只补etag/uploaded，不再次写对象、延长expires_at或覆盖evidence。expired/deleted不得被迟到写者复活。
- 新协议pending候选按原generated_word保留期设置expiry，仅该类pending允许到期原子标expired；普通pending源上传语义保持。物理删除仍由原受控清理链处理，S3 fake边界不升级为真实删除；保留key/墓碑，不以此宣称任意迟到网络写已物理回收。
- 锁/事务内不得做渲染、质量检查、对象/网络IO或跨仓储开另一写连接；无job/file跨域事务。receipt加幂等物化覆盖二者之间的中断窗口。

验证需要真实file双进程、SQLite独立连接竞争与中断/锁释放，以及模型和条件合同。fake MySQL只保护SQL形状/commit/rollback调用，不证明数据库并发；真实InnoDB竞争/断连与部署文件系统锁语义是启用新写者前门禁。新协议只能回退到认识并保留receipt、具备原子写入与候选可见性的兼容版本，旧stage-only patch不是安全下限；兼容读者候选保留HEAD旧执行器时，必须暂停全部DocumentJob消费/内联执行，不能作为活跃Worker回退版本。

## 场景：生成件物理身份与历史对象读取

### 1. 范围与触发

修改 `FileUploadService.register_generated_content`、生成件路径或异步结果登记时适用。记录级 CAS 负责选取结果，不能阻止登记前的文件写入覆盖共享对象。

### 2. 接口

外部 `register_generated_content(..., filename, content, metadata=None)` 保持不变；内部 `_generated_object_key_for(*, tenant_id, job_id, file_type, file_id, filename, provider) -> str` 必须使用本次登记已经分配的 `file_id`。

### 3. 合同

- 新生成件 key 为 `document-jobs/<safe tenant>/<safe job>/<safe type>/<safe file_id>/<safe filename>`；S3 继续追加既有安全 prefix。共享方法的所有新生成件都采用此规则，不按翻译类型保留覆盖旁路。
- 同一 generation/attempt 的再次登记也分配独立物理身份；代次、尝试和来源归属仍由现有记录及 evidence 校验，路径不能替代这些检查。
- `original_filename`、源 PDF 上传布局、bucket/backend、权限和保留策略不变。文件写入/登记失败不能当成成功；CAS 拒绝只能留下自身未选中的新对象。
- 读取、下载和清理始终使用记录保存的 `object_key`，不从当前模板重建历史路径。新旧布局共存，不 backfill、不搬迁历史件、不修改 DB/schema/repository 协议。

### 4. 验证与错误

沿用现有安全片段及 prefix 检查；危险 prefix 在写入前显式拒绝，不能降级换路径。每次成功登记的 checksum/size 必须对应自身对象实际字节。文件身份隔离不扩大既有 CAS/lease 的并发保证。

### 5. 正常、缺省与非法场景

正常为同一业务 filename 重复登记后，所有记录分别读回自身字节；历史固定 key 记录继续可读。缺省继续使用既有后端配置。非法为分配新 `file_id` 却仍复用 type/filename 路径，或在 CAS 失败后删除/重写胜出及历史对象。

### 6. 必要测试

`tests.test_generated_artifact_identity` 通过真实 service、文件仓储、本地临时目录及 fake S3 put/get，覆盖 source IR、batch result、目标 IR、DOCX 和审计的重复登记、实际字节/checksum、原下载名、历史固定 key、源上传布局及路径安全。翻译接线测试另覆盖新代/新 attempt 胜出后迟到写且 CAS 拒绝的真实字节保真；fake 不能冒充真实 S3/MySQL 并发证据。

### 7. 错误与正确做法

错误：只断言新记录 ID 不同或旧 CAS 失败，就宣称 Artifact 不可变。

正确：共享文件服务按本次 `file_id` 分配新 key，CAS 选择结果记录；测试在迟到写完成后实际读回胜出及历史对象，断言字节和 checksum 均未变。

## CON-103 状态投影与回填

`DocumentJob` 的 `quality_status`、`review_status`、`delivery_status`、`quality_summary` 由 payload 权威保存；SQLite/MySQL 的投影列必须与同一连接写入同步：三个状态列同名，`quality_summary` 映射为 `quality_summary_json`（编码 owner 为 `delivery_state.document_job_state_columns`），file backend 复用既有 job lock。复核只允许通过 `update_document_job_review_if_current` 比较当前 generation 和 result ID；`backfill_document_job_state_if_missing` 只补缺键，保留旧 QA、时间戳和未知 raw 键。SQLite/MySQL schema maintenance 或显式迁移失败时不降级写入，fake MySQL 仅证明 SQL/回滚调用形状，真实 InnoDB 与部署文件系统仍是线上启用门。

## DocumentJob 列表查询下推

有效复核与双表合同见[任务列表有效复核 v2](./document-job-list-query-v2.md)；下列搜索、时间和排序约束由v1继承，仍适用于当前实现。旧单表回填和raw review分类不再适用。

- `document_jobs.list_query_json` 存储版本3与 `document_files.review_query_json` 存储版本2保存各自的小字段静态事实；完整 key 分别存入 job 的 `list_descriptor_key/list_receipt_key/list_table_snapshot_key` 和 file 的 `review_descriptor_key/review_receipt_key`。SQLite TEXT/MySQL LONGTEXT nullable，NULL 表示未回填，合法不适用值为空串；payload保持权威，有效复核按单次 `as_of` 关联当前文件计算。
- SQLite/MySQL在同一只读快照完成权限、全部筛选、三类汇总、排序和分页；包含动作构建的完整任务payload解码量不超过页条数，实时表格guard读取窄事实。
- 权限同时精确比较tenant/company，Admin可查看范围内全部任务，其他角色限定created_by；MySQL不得依赖不区分大小写或重音的默认collation。
- q先strip，再对id、source_file_id、任务快照original_filename、error_code、error_message五字段分别Python casefold并做字面子串匹配；快照文件名仅dict中的str参与。不串接、不做Unicode normalization，`%`、`_`、反斜线不是通配符；使用INSTR/binary LOCATE，不用LOWER/LIKE替代。
- 时间键使用精确signed整数微秒，区分naive/aware，不用浮点或本机时区转换。日期下界先比较，再比较通过者的上界，之后应用翻译模式；单行也须满足边界类型兼容。只对完整筛选域检查实际排序列，ID与主排序同向。
- job/file共享writer及直接SQL迁移旁路均须同行维护投影；缺失或不兼容事实必须明确失败，不允许GET修复或全量Python回退；事实与payload一致性由全量verify检查，不能仅以非NULL证明未陈旧。
- 列表就绪检查合入同快照既有查询，覆盖 V 统计域任务及其关联文件；可见性字段损坏也须失败关闭，不以坏字段或 NULL 静默排除。不再每请求独立全表 shape COUNT，也不缓存跨请求有效性；完整范围和回归合同见[列表 v2 Spec](./document-job-list-query-v2.md)。
- `scripts/ops/migrate_document_job_list_keys.py` 与原 `migrate_document_job_list_query.py` 共用当前拆列回填实现：同行更新小 JSON 和完整 key，apply先文件后任务，分别使用 `--after-file-id` / `--after-job-id` 续跑；verify须从空游标在同一只读快照全量核对两表所有派生列，不能分页续跑verify。CLI必须显式指定backend及连接目标，不读取.env；dry-run不DDL/DML，apply仅对不一致行UPDATE，其他表禁止写入。
- 旧writer恢复后两表必须从头重建；停写、备份恢复及切换程序见[后端运维手册](../../../docs/runbooks/backend.md#documentjob-列表查询投影)。真实引擎验证使用 `tests.test_document_job_list_query_v2_mysql` 的明确隔离环境，不读.env、不复用业务库；fake与skip不算真实MySQL证据。

## 删除状态机、悬挂预留接管与孤儿产物持久化合同（第四批 P1-07 / P1-08 / P1-09 / P2-10）

- **零 DDL 持久化演进**：`DocumentJobRecord.deletion_state`、`deletion_plan`（含内部 `object_key`/`expected_checksum`/`version_id`/`claim_id`，仅落库不透出公开响应）与 `cancellation_settlement` 均存于现有 JSON `payload`，不新增 SQLite/MySQL 表或列；历史缺字段记录由 `effective_deletion_state` 自动推导（`deleted_at is not None -> "deleted"`，否则 `"active"`）。`list_query.py` 与 SQL 列表投影的 `deleted` 标志统一绑定 `job.is_deleting_or_deleted`，确保 `deleting` / `delete_failed` / `deleted` 立即从默认列表隔离。
- **文件删除预留租约接管**：三持久化后端均实现 `reclaim_document_file_deletion(file_id, *, new_claim_id, now, expected_claim_id=None, lease_seconds=300, allow_pending_upload=False)` 与 `finish_document_file_deletion(..., metadata_patch=None)`，严格维持锁内零对象/网络 I/O；仅同 `claim_id` 重试或超 `file_deletion_claim_lease_seconds` 租约的悬挂预留允许接管，受发布保护或 `status == "deleted"` 仍拒绝变更。
- **S3 二次缺失核验硬红线**：`app/domains/files/s3_deletion.py::S3ObjectDeleter` 为 S3 物理删除与未完成 Multipart 中止唯一 owner；真实删除必须通过 `HeadObject → DeleteObject(VersionId) → HeadObject` 确认 `verified_absent=True` 后，才允许调用 `finish_document_file_deletion` 将元数据收尾为 `deleted` 并写入脱敏 `s3_delete_receipt`。
- **写路径止血与孤儿对账**：`FileUploadService.register_generated_content` 在非预览产物写物理对象成功但元数据入库失败时，立即 best-effort 清理本次新写唯一对象并记脱敏告警日志；`app/domains/files/orphan_reconciliation.py::OrphanReconciliationService` 受宽限期、`preview_hash` 与发布/共享保护红线约束，且 `non_authoritative_obsolete` 默认仅上报不自动清理。测试：`tests/test_s3_physical_deletion.py`、`tests/test_document_job_deletion_state_machine.py`、`tests/test_orphan_artifact_reconciliation.py`。

## 第二批 MySQL 连接池、受控 Schema 门禁与大文件流式导出合同

- **MySQL 轻量有界连接池、超时与 TLS（`app/infrastructure/persistence/mysql/backend.py`）**：
  - `MysqlPersistenceConfig` 扩展 `read_timeout_seconds`（默认 `30`）、`write_timeout_seconds`（默认 `30`）、`pool_size`（dataclass 默认 `0` 以保持既有直连单测与独立调用语义，运行时由 `factory.py::build_persistence_adapters()` 注入 `Settings.jobs_mysql_pool_size=8`）、`pool_max_overflow`（默认 `8`）、`pool_recycle_seconds`（默认 `1800`）、`pool_timeout_seconds`（默认 `10.0`）、`ssl_enabled`、`ssl_ca_path`、`ssl_verify_cert` 与 `auto_schema_init`；
  - `pool_size > 0` 时启用基于标准库 `threading.Condition` 的有界 `_MysqlConnectionPool`：借出前检查连接存活期与无自动重连 `ping(reconnect=False)` 探活，异常/回滚路径立即销毁物理连接不放回池，并发超上限按 `pool_timeout_seconds` 抛 `TimeoutError`（锁内重检 `_closed`/`_idle`/容量防止边界丢唤醒）；连接工厂独立于 backend 实例消除引用环，并按 `os.getpid()` 做 fork 隔离（子进程丢弃继承引用而不误关父进程 socket）。`PersistenceAdapters.close()` 委托 `MysqlPersistenceBackend.close()`，在 `create_app()` 自建运行时退出、`build_runtime()` 启动失败、Celery `worker_ready` 轮询恢复完成及 `worker_process_shutdown` 时释放空闲连接；`JOBS_MYSQL_SSL_CA_PATH` 支持相对仓库根目录解析。设为 `JOBS_MYSQL_POOL_SIZE=0` 可零代码回退逐次直连。
- **MySQL Schema 版本登记、迁移锁与启动 DDL 门禁（`app/infrastructure/persistence/mysql/schema.py`）**：
  - 定义 `MYSQL_SCHEMA_VERSION`、`schema_migrations` 表与按库名隔离的 `GET_LOCK` / `RELEASE_LOCK` 迁移锁（`mysql_schema_migration_lock_name(database)`，满足 ≤64 字符上限）；未获锁立即失败关闭、不执行任何 DDL；迁移完成先 `commit()` 提交 DML 再 `RELEASE_LOCK`，正常路径下若 `RELEASE_LOCK` 失败或返回非 `1` 则显式抛错促使连接池销毁物理连接；
  - `JOBS_MYSQL_AUTO_SCHEMA_INIT` 默认 `true` 保持兼容；设为 `false` 时，API 启动不执行任何 DDL，仅只读执行 `verify_schema_version()`，版本缺失或表不存在时启动立即失败关闭并提示运行独立迁移 CLI `scripts/ops/migrate_mysql_schema.py`（支持 `--check-only` 只读检查与显式迁移）。
- **Worker 大文件流式导出与持久化临时目录清理**：
  - `FileUploadService.export_file_to_path(record, target_path) -> tuple[int, str]` 拒绝符号链接目标，按 1 MiB 分块支持本地与 S3（`iter_chunks`/分块 `read`）流式导出并同步计算体积与 SHA-256，异常时清理半成品；`mineru_execution.py`（源 PDF 上传，先规范化单文件名防路径穿越）、`execution.py`（普通 IR 转换）与 `table_value_column_sources.py::export_table_value_mineru_result_to_path()`（值列绑定分支）均已切换为流式导出；
  - `app/domains/files/temp_cleanup.py::StaleTempFileCleaner` 与 `scripts/ops/cleanup_stale_temp_files.py` 独立负责持久化卷 `var/tmp` 与 `upload_spools` 的受管前缀白名单（含 `word-preview-`/`word-page-observe-`）陈旧清理（默认 `--dry-run`，优先识别悬空符号链接并跳过所有符号链接与 `template_*.docx` 等非受管文件，目录按整棵子树最新 `mtime` 核对宽限期），不改动既有 6 类 `OrphanCategory` 公开 API。测试：`tests/test_worker_streaming_and_temp_cleanup.py`、`tests/test_mysql_pool_and_schema_gate.py`。

## 第三批 C 零缓冲流式文件度量与剩余大文件热点流式校验合同

- **零缓冲流式度量原语（`app/domains/files/service.py`）**：
  - `FileUploadService.measure_file_content(record, *, prefix_length=0) -> FileContentMeasurement` 与 `export_file_to_path()` 共享内部 `_open_file_chunk_stream()`（统一校验 `deletion_claim`、本地与 S3 1 MiB 分块读取及 `finally` 关闭 S3 响应流），零落盘统计真实体积、`"sha256:..."` 摘要与受限长度前缀字节（硬限制 `0 <= prefix_length <= 64 KiB` 且拒绝 `bool`）。
- **剩余 4 处大文件读内存热点**：
  - `app/services/document_ir/pdf_value_column_review_flow.py::verify_table_value_package_origin_path()` 支持直接从已落盘 ZIP 与源 PDF 摘要核验重放来源（原 `verify_table_value_package_origin()` 保留签名向后兼容）；`app/domains/document_jobs/use_cases/table_value_generation.py::prepare_table_value_column_replay()` 新增 `VerifiedPdfSource` 值对象（避免向 `PdfCropSource.content` 塞入截断字节），在独占 `TemporaryDirectory` 中复用 `export_table_value_mineru_result_to_path()` 与路径校验替代 256 MiB ZIP 整包入内存。
  - `app/domains/document_jobs/render_placeholders.py::RenderPlaceholderSource.verify_dependencies()` 通过 `_verify_current_file()` / `_verify_asset()` 走 `measure_file_content()` 零内存核验源 PDF 与占位图资产，并保持读前/读后及尾部全量 `ensure_file_current()` TOCTOU 对账（`load_source()` 与 `build_image_loader()` 保持原有语义）。
  - `app/domains/document_jobs/use_cases/publication.py` 的 `_verify_new_generation_source()`（源 PDF 完整性 + 5 字节 `%PDF-` 魔数头）与 `_verify_publication_result()`（最终发布 DOCX 完整性）均已切换至 `measure_file_content()`，对外错误码与 `reason_code` 契约不变。测试：`tests/test_large_file_streaming_batch3c.py`。

## 第四批 B：MySQL/SQLite 在线索引列维护、精准仓储查询与预览/发布流式去重合同

- **在线索引列演进（`MYSQL_SCHEMA_VERSION = "2026.12.05-v1"`）**：`document_jobs` 新增并同步维护索引列 `status`、`archived`、`mineru_data_id`、`mineru_batch_id`（索引 `idx_document_jobs_archived_status`、`idx_document_jobs_mineru_data_id`、`idx_document_jobs_mineru_batch_id`）；`document_files` 新增并同步维护索引列 `job_id`、`file_type`、`normalized_object_key VARCHAR(768)`（上限 `MAX_INDEXED_OBJECT_KEY_LENGTH = 768`，索引 `idx_document_files_job_id`、`idx_document_files_norm_object_key`）。MySQL 表结构维护走 `initialize_schema()` 命名锁保护（Schema S1 起已将 `document_jobs`/`document_files` 历史数据回填解耦至 `scripts/ops/migrate_mysql_schema.py` 无锁游标分批执行），SQLite 在 `initialize_schema()` 同步补列、回填与建索引；`payload` 保持唯一权威。
- **精准查询替换全表扫**：三套持久化 adapter（MySQL/SQLite/File）补齐 `find_document_job_by_mineru_reference`、`count_unarchived_document_jobs_by_status`、`list_active_or_unsettled_document_jobs`、`count_audit_events`、`list_document_files_for_job`、`list_document_files_by_normalized_object_keys`，替换 MinerU 回调验签前、`/health/ready` 与 `/health/metrics`、单任务文件列举、占位图加载及发布对象查重的全表扫；`HealthService._is_writable()` 启用短 TTL 缓存（默认 5 秒）。
- **预览/发布取证流式度量与请求级去重**：`preview_evidence.py` 主件校验与下载/列表预览核验改用 `measure_file_content()` 流式摘要校验（保留 `render_pages`/`max_output_bytes`/`provider_id`/`provider_version` 核验与主件先验序），`include_render`/`include_mapping` 共用单次已读主 DOCX；`publication_evidence.py` 通过单次预检生命周期的 `_PublicationFileServiceProxy`（按完整物理身份字段缓存并在存在 `deletion_claim` 时旁路）复用已测摘要与已读字节；`GET /api/v1/document-jobs/{job_id}` 默认 `check_publication_evidence=False`（保留轻量 `check_legacy_template_binding=True`），完整发布预检由 `GET /document-jobs/{id}/publications` 与 `POST /publish` 承载。测试：`tests/test_db_queue_oom_ssrf_batch4b.py`。

## 第二批 A：DocumentJob 关键状态与事件同事务 `SAVEPOINT` 直写及外围异常隔离（E1）

- **零 DDL 同事务事件直写（`app/domains/document_jobs/repository.py` & `{mysql,sqlite,file}/document_jobs.py`）**：
  - `document_jobs` 为任务状态唯一真源，`job_events` 为观测时间线投影；不新增 `job_event_outbox` 表、不改 `job_events` DDL、不引入异步 Relay 进程。
  - `update_document_job_if_current(...)` 与 `update_document_job(...)` 支持 keyword-only `pending_events: PendingJobEvents = ()`（纯内存事件序列或接收 `updated: DocumentJobRecord` 的回调；严禁在锁内执行外部 I/O 或数据库查询；CAS 失配返回 `None` 时零调用零写入）。
  - **MySQL / SQLite**：在 `_locked_job` 同一短事务内 `_write_job` 之后使用 `SAVEPOINT sp_job_events` 执行 `INSERT INTO job_events` 并 `RELEASE SAVEPOINT sp_job_events`。正常执行与进程崩溃/OOM/`SIGKILL` 场景下主状态与关键事件严格同事务原子共提交（零崩溃窗口丢事件）；仅 `job_events` 单表插入失败且事务仍健康时，`ROLLBACK TO SAVEPOINT sp_job_events` + `RELEASE SAVEPOINT sp_job_events` 保留主状态正常提交并上报 `JobEventFailureTracker` 与脱敏 `system` 日志（绝不反杀成品或阻塞 `mark_failed()`）；若连接中断或 InnoDB 1213 死锁致保存点回滚亦失败，则向上抛出原错由 `backend.connect()` 整笔回滚并标记连接池 `broken=True`。
  - **File**：在 `job.lock` 内 `job.json` 原子替换成功后，于释放锁前异常隔离逐条追加 `events.jsonl` 并上报 `JobEventFailureTracker`，不回滚已落盘主状态。
- **关键跃迁全接入与零反杀**：`execution_support`（`mark_succeeded`/`mark_failed`/`settle_cancellation_if_ready`）、`execution`、`mineru_execution`、`translation_execution/{installation,provider_call,generation,artifacts}`、`render_execution`、`render_result`（与宽泛 `oss_failed` `try` 块解耦）与 `use_cases/dispatcher` 全部经 `pending_events` 提交，彻底移除既有 8 处事件失败反杀 `fail_stage_attempt` 分支。测试：`tests/test_document_job_event_consistency.py`。

## 第二批 B：主任务阶段执行租约（P1 零 DDL）、Callback 释放原语与账本保真合同

- **零 DDL 内嵌阶段租约（`app/domains/document_jobs/models.py` & `stage_lease.py`）**：
  - `DocumentJobRecord` 新增仅内部持久化的 `stage_lease: DocumentJobStageLease | None = None` 与单调计数 `stage_lease_sequence: int = Field(default=0, ge=0)`（不进公开响应、不增表或列）；模型不变式强制 `stage_lease` 仅允许伴随 `status == "running"`、`generation == retry_count` 且 `fencing_token <= stage_lease_sequence`。
  - 纯状态机 `claim_stage_lease` / `renew_stage_lease` / `release_stage_lease` 与受控心跳上下文 `StageLeaseGuard` 统一封装抢占、跨阶段续期（按 `allowed_stages` 校验，支持 `renew_interval_seconds=0` 且遇连接池关闭/`FileNotFoundError` 立即退出循环）、`lease_lost` 信号与退出释放。
- **三后端原地改 `payload` 保真私有账本与 `list_query_v2` 零漂移**：
  - `DocumentJobRepositoryProtocol` 新增 `claim_document_job_stage_lease`、`renew_document_job_stage_lease`、`release_document_job_stage_lease`；MySQL（`SELECT payload ... FOR UPDATE` + `UPDATE document_jobs SET payload = %s WHERE job_id = %s`）、SQLite（`BEGIN IMMEDIATE` + `UPDATE document_jobs SET payload = ? WHERE job_id = ?`）与 File（`job.lock`）统一通过 `_locked_payload(job_id)` 与 `merge_stage_lease_payload()` **仅原地更新 `"stage_lease"` 与 `"stage_lease_sequence"` 两键**，完整保留 `_generation_requests_v1` 私有账本与未知历史键，且不修改 `updated_at`、索引列、`list_query_json` 及 3 个 key 列。
  - `update_document_job_if_current` 与 `prepare_document_job_result` 新增 `expected_stage_lease_token` 与 `keep_stage_lease`（与 `pending_events` 正交）：同阶段省略 `stage` 不误清租约；跨阶段须显式 `keep_stage_lease=True` 才保留并同步 `stage_lease.stage`；进入终态、`prepare_document_job_result`、`retry_job` 与 `accept_new_generation` 原子清空 `stage_lease = None` 并保持 `stage_lease_sequence` 单调递增；控制面 `mark_timed_out`/`cancel` 不传 token 保持可抢占。
- **Callback 释放原语与窄查询收口**：
  - `DocumentJobCallbackMessageStoreProtocol` 新增 `release_callback_message_lease(...)`（纯规则位于 `callback_state.py::release_callback_message_lease_state`），按 `(expected_lease_owner, expected_lease_token, expected_attempts)` CAS 将因活跃阶段租约让出的 `running` 回调退回 `pending` 并清空回调租约，严禁误标终态 `ignored` 或覆写已终态消息。
  - `render_result.py::get_existing_result_file` 与 `render_execution.py` 候选扫描统一走 `list_document_files_for_job(job.id, file_types=("generated_word",))`，消除全表扫描。
- **验证边界**：`tests/test_document_job_stage_lease.py`、`tests/test_document_job_list_query_v2_writers.py` 与 `tests/test_document_job_result_persistence.py` 覆盖真实 File `.lock` / SQLite 双独立连接互斥、僵尸 Worker Fencing、账本与投影保真及 fake MySQL SQL/事务形状；真实 MySQL 8.4 InnoDB 行锁并发及真实 Redis + Celery 多 Worker `SIGKILL` 压测仍为上线前门禁。

## 第三批 A：零 DDL 唯一 `dispatched_task_id`、翻译批次 `queued` 时间戳与集群锁命名空间

- **零 DDL `dispatched_task_id` 与翻译批次 `updated_at` 刷新**：
  - `DocumentJobRecord` 与 `DocumentJobTranslationBatchRecord` 新增仅内部持久化的可选字段 `dispatched_task_id: str | None = None`（默认 `None`，写入现有 JSON `payload`，零 DDL，不暴露于公开响应）。
  - 三端（`file` / `sqlite` / `mysql`）`enqueue_translation_batch(...)` 新增可选参数 `dispatched_task_id: str | None = None`，并在切换为 `status="queued"` 时强制刷新 `updated_at=utc_now()`，防止高排队延迟后刚入队的正常批次被 `reset_expired_leases()` 误判为滞留 `queued` 回收。
  - 换代/重试入口（`new_generation.py::accept_new_generation`、`result_state.py::retry_job`）均显式清零旧代 `dispatched_task_id=None`；取消撤回优先使用 `dispatched_task_id`，为 `None` 时回退历史静态 ID 保持升级过渡兼容。
  - 三端 `update_translation_batch_if_current(...)` 支持可选 `expected_dispatched_task_id` 与 `require_updated_before`，消除滞留 `queued` 回收与入队失败回退的 ABA 竞态。
- **集群协调锁复用命名空间（`file_retention_cleanup_locks`，零 DDL）**：
  - `document_job_periodic_recovery:sweep`：API 低频周期扫尾集群单活锁（`suppress_if_active_or_recent_lock_names=("document_job_startup_recovery:full",)`）。
  - `file_retention_cleanup:execute`：`POST /files/retention/mark-expired`、`POST /files/retention/delete-expired` 与 `POST /files/retention/cleanup-runs/execute` 共享的清理执行互斥锁；抢锁冲突直接返回 HTTP 409 且绝不覆写并发 `run_id` 历史。
  - `file_orphan_reconciliation:execute`：`POST /files/orphans/reconcile`（`dry_run=False`）与 CLI `scripts/ops/reconcile_orphan_artifacts.py --execute` 共享的孤儿对账执行锁；`dry_run=True` 保持只读无锁。测试：`tests/test_document_job_async_resilience_batch3a.py`。

## 第三批 B：热路径全表扫治理、只读快照去写锁、单次读合并与大对象流式收敛（零 DDL）

- **配额热路径短路、数据库端聚合与按 `file_id` 并发锁**：
  - `FileQuotaPolicyDryRunService.evaluate_upload_authorization()` 在 `policy.status != "ready"` 或 `files_quota_policy_kill_switch=True` 时前置短路零查库（`dry_run()` 与 `ops_summary()` 保持真实用量统计不变）；三端 `DocumentFileRepository` 新增 `sum_active_document_file_bytes() -> int`（数据库端直接聚合 `status != 'deleted'` 活跃字节，严格对齐含 `expired`/`pending_upload`/`deletion_claim` 全局口径）。
  - `app/domains/files/router.py` 以按 `file_id` 引用计数锁池 `_KeyedLockPool`（`_upload_content_locks`）替换全局 `_upload_content_lock`，同 `file_id` 串行、不同 `file_id` 并行且引用归零即回收。
- **发布预检、保护关系、任务删除、恢复列表与孤儿对账窄查询（零 DDL）**：
  - 三端 `list_document_files_by_normalized_object_keys(..., include_null_keys=False)` 支持 `OR normalized_object_key IS NULL` 兜底历史未回填行；`FileUploadService.ensure_publication_physical_exclusive()` 仅在全 S3 记录时走索引窄查，含任意本地存储时保留全量真实 `.resolve()` 防 symlink/双根别名安全防线；`publication_evidence.py` 与 `orphan_reconciliation.py` 同步走 `include_null_keys=True` 窄查；`execution.py::_get_mineru_raw_result_file()` 改用 `list_document_files_for_job(..., file_types=("mineru_raw_result",))`。
  - MySQL/SQLite `publish_document_job` 锁内 `prior` 拆为两条稳定走唯一索引的等值查询（`WHERE job_id = ?` 与 `WHERE result_file_id = ?`）按 `publication_id` 去重，`all_files` 窄查 `normalized_object_key IN (...) OR normalized_object_key IS NULL`。
  - MySQL/SQLite `is_document_file_protected` 与三端新增批量 `list_protected_file_ids(file_ids)` 统一使用跨库安全单字符 `ESCAPE '!'` + `json.dumps`（同时覆盖 `ensure_ascii=True/False`）预筛，且对所有命中行始终执行 `json.loads` 精确校验，保持损坏 JSON 必抛 `JSONDecodeError` 回滚契约。
  - 三端 `DocumentJobRepository` 新增两步法 `find_shared_document_file_ids(files, exclude_job_id=...)`（非本任务 `file.job_id` 主键直查 + `ESCAPE '!'` 预筛 `source_file_id`），配合 `list_document_files_for_job` 与批量 `list_protected_file_ids` 消除任务删除与保留期计划中的 `O(F×J)` / `O(F×P)` 扫描。
  - 三端 `list_active_or_unsettled_document_jobs()` 严格保留未归档 `pending`/`queued`/`running` 及所有 `canceled(pending_settlement)`（含已归档），剔除历史已结算 `canceled`，与 `recovery.py` 及 `HealthService` 对齐。
- **只读快照去 `FOR UPDATE`、`_locate_batch_job_id` 列直查与 `_write_job` 单次读**：
  - `MysqlDocumentJobTranslationBatchRepository.get_translation_batch_snapshot` 先执行 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ` 再执行 `START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY` 并走无锁读取（彻底移除 `FOR UPDATE`）；`_locate_batch_job_id` 改为 `SELECT job_id` 列直查；`get_document_job_generation_request` 与 `get_document_job_table_value_column_replay` 保持既有 `FOR UPDATE` 写序列化契约不动。
  - MySQL/SQLite `_locked_job_with_payload` 透传锁内 `raw_payload` 给 `_write_job(..., raw_payload=...)` 执行整字典合并 `{**raw_payload, **record.model_dump(mode="json")}`（完整保留 `_generation_requests_v1` 等全部私有/未知顶层键），消除事务内二次 `SELECT payload` 与重复 JSON 解析。
- **剩余 OOM 流式收敛与 S3 客户端复用**：
  - `execution.py::_register_image_assets_archive` 优先在 `settings.tmp_dir` 创建 `md2word-img-archive-*` 临时目录（已纳入 `temp_cleanup.py::MANAGED_TEMP_DIR_PREFIXES`）落盘构建 ZIP 并经 `register_generated_content(source_path=...)` 流式登记；
  - `preview.py` 在对象登记后立即释放 `output`，并仅在登记后 `artifact_evidence` 与完成后 `observe_current_preview` 切换为 `verify_page_images=False, verify_artifact_digests=True`；
  - `FileUploadService._s3_client()` 在实例上按 `(os.getpid(), endpoint_url, region_name, access_key_id, sha256(secret_access_key))` 加锁缓存，且 `read_file_content()` 用 `try/finally: body.close()` 保证连接归还。测试：`tests/test_hotpath_scan_lock_oom_batch3b.py`、`tests/test_file_upload_async.py`。

## Schema S1：迁移脚本列对齐、`initialize_schema` 纯结构化与显式游标分批回填合同

- **`initialize_schema()` 严格纯结构化边界（`app/infrastructure/persistence/mysql/schema.py` & `backend.py`）**：
  - `initialize_schema(..., register_version: bool = True)`（及 `MysqlPersistenceBackend.initialize_schema(..., register_version: bool = True)` 透传）在 `GET_LOCK` 保护下仅执行 DDL、小配置表 `term_rules` 维护与可选 `schema_migrations` 登记，**严禁对 `document_jobs` 或 `document_files` 执行任何业务行 `UPDATE`/`INSERT`**（由 `tests/test_document_job_list_query_v2_writers.py::test_schema_adds_missing_keys_without_rewriting_job_or_file_data` 持续守卫）。
  - 存量生产库仍强制 `JOBS_MYSQL_AUTO_SCHEMA_INIT=false`，统一经 `scripts/ops/migrate_mysql_schema.py` 完成升级；新建空库/开发测试环境 `auto_schema_init=true` 保持默认 `register_version=True` 兼容。
- **无锁游标分批回填与延迟版本登记门禁（`scripts/ops/migrate_mysql_schema.py`）**：
  - `backfill_mysql_index_columns()` 全程不持 `GET_LOCK`，按主键游标（初始空游标省略 `>` 条件，严禁对主键包 `CAST(... AS BINARY)` 导致索引失效）每批独立提交；`document_jobs` 带 `archived IN (0, 1)` 命中复合索引，`document_files` 先以覆盖窄索引探针 `SELECT file_id ... LIMIT 1` 判空；所有更新强制带 CAS 守卫（`AND status = ''` / `AND file_type = ''`）防止覆盖线上并发新写。
  - 严检 PAD SPACE 纯空白串、非法枚举、`archived_at=""`、超长字段与 `normalized_object_key > 768`，遇坏数据立即回滚当批并抛脱敏异常 `MysqlIndexBackfillError`（携带断点游标与失败 ID，绝不回显原始 `payload`）；`--json` 模式下 `ok`/`partial`/`error` 统一输出至 `stdout`，非 `--json` 错误输出至 `stderr`。
  - 在 v1 无读开关阶段，默认模式与 `--schema-only` 均传 `register_version=False`；默认模式与 `--backfill-only`（前置 `verify_index_columns_exist()`）仅在游标结束（`has_more=False`）且实查 `count_unbackfilled_mysql_index_rows()` 两表均归零后才调用 `record_schema_version()`；`--check-only --verify-backfill` 与 `--verify-backfill` 提供只读发布门禁。
- **防 Migration A 缺列漂移铁律（`scripts/ops/migrate_document_job_state.py`）**：
  - `SCHEMA_COLUMNS` 必须持续包含 `DOCUMENT_JOB_STATE_COLUMNS` + `DOCUMENT_JOB_LIST_QUERY_COLUMNS` + `DOCUMENT_JOB_INDEX_COLUMNS`（保持 `STATE_COLUMNS` 在前不改变 `quality_status`/`review_status` 序），并同步在 `_payload_and_differences()` 校验索引列漂移（`archived` 严格用 `isinstance(actual, int) and int(actual) == value`）。后续 Schema S2 新增 `document_jobs` 索引列时须沿用此单一真相源自动同步。测试：`tests/test_document_job_delivery_state_migration.py`、`tests/test_document_job_list_query_migration.py`、`tests/test_mysql_pool_and_schema_gate.py`。

## Schema S2：索引化扩容（发布保护映射表、文件/任务索引列、灰度切读门禁与四阶段在线发布）

- **结构版本与双里程碑门禁（`app/infrastructure/persistence/mysql/schema.py` & `backend.py` & `factory.py`）**：
  - 结构版本升级至 `MYSQL_SCHEMA_VERSION = "2026.12.05-v2"`，并引入回填零漂移验证里程碑 `MYSQL_SCHEMA_BACKFILL_VERSION = "2026.12.05-v2:backfill_verified"`；`schema_migrations` 仅幂等追加，**绝不删除旧 `2026.12.05-v1` 行**，以支持滚动发布期间旧实例兼容与秒级回滚。
  - 新增显式灰度读开关 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED`（默认 `False` Fail-Safe，仅控制 MySQL 读路径；SQLite 直接走新索引读，启动摘要通过 `startup_guard.py` 暴露 `mysql_indexed_reads_v2_enabled`）。
  - `MysqlPersistenceBackend.__init__` 新增 `verify_indexed_reads_gate: bool = False`，由 `factory.py::build_persistence_adapters()` 统一传 `True`：当 `auto_schema_init=False` 且 `indexed_reads_v2_enabled=True` 时，**无论是 API（`initialize=True`）还是 Celery Worker（`initialize=False`）启动均强制执行 `verify_schema_version(require_backfill_verified=True)`**，杜绝 Worker 绕过门禁读取空映射表/空索引列；直接单测构造 `MysqlPersistenceBackend(..., initialize=False)` 不触发 DB 查询；`scripts/ops/migrate_mysql_schema.py` 显式固定 `indexed_reads_v2_enabled=False` 且将 backend 构造纳入 `try:`，杜绝容器开启读开关时脚本自锁。
- **DDL-1 / DDL-2 / DDL-3 结构与共享投影 owner**：
  - **DDL-1 发布保护映射表**：MySQL 与 SQLite 对称新增 `document_job_publication_protected_files (file_id, publication_id)`（联合主键 `(file_id, publication_id)` + 二级索引 `idx_pub_protected_files_publication_id (publication_id)`）。MySQL 端两列强制 `VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL`（与 Python 精确大小写语义对齐）。**严禁跨 `_bin` 映射表与默认 `_ci` 业务表直接做 SQL `JOIN` / `NOT EXISTS`**（避免 MySQL 1267 collation 冲突或索引退化），跨表联动统一分批 `IN (...)` 独立查询 + Python 精确大小写比对。发布写路径 `_insert_publication` 校验 `0 < len(id) <= 128` 后同事务使用 `ON DUPLICATE KEY UPDATE file_id = file_id`（严禁 `INSERT IGNORE` 静默吞错；SQLite 用 `ON CONFLICT(file_id, publication_id) DO NOTHING`）双写映射表；批量 `list_protected_file_ids` 批上限保持 `100`（严格低于 MySQL 8.4 默认 `eq_range_index_dive_limit = 200`）。
  - **DDL-2 `document_files` 索引列**：新增 `status`、`size_bytes`、`expires_at_utc_us`（`BIGINT NULL`，UTC epoch 整数微秒，由 `result_registration.py::normalize_expires_at_utc_us()` 精确整除计算，支持 `Z`/`z`/时区偏移/首尾空白/naive 视作 UTC）、`has_deletion_claim` 4 列（排在 `normalized_object_key` 后、`review_query_json` 前），以及覆盖索引 `idx_document_files_status_size (status, size_bytes)` 与 `idx_document_files_status_expires (status, has_deletion_claim, expires_at_utc_us, file_id)`；`document_file_index_columns()` 扩展为 7 元组；`models.py` 导出闭合常量 `ACTIVE_DOCUMENT_FILE_STATUSES = ("pending_upload", "uploaded", "expired")`。
  - **保留期计划零全表扫与保序契约（`retention.py` & 三端仓储）**：三端对称实现 `summarize_document_file_retention_counts()`（MySQL 显式 `REPEATABLE READ` + `START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY`、SQLite `BEGIN` 单一快照内走覆盖索引 + 每批 `500` 主键窄查叠加 Python 精确大小写扣除，零 `payload` 读）与 `list_expired_document_file_candidates(*, now_utc_us)`（SQL 不写 `ORDER BY created_at`，由 `build_plan()` 在 Python 侧按 `(created_at, id)` 升序排序并沿用 `record.expires_at` 保留原时区偏移显示）；自定义桩或 MySQL 开关关闭时安全回退 `list_document_files()`。
  - **DDL-3 `document_jobs` 索引列**：新增 `source_file_id`、`cancellation_settlement_state` 2 列（排在 `mineru_batch_id` 后、`quality_status` 前，经 `DOCUMENT_JOB_INDEX_COLUMNS` 自动同步至 `scripts/ops/migrate_document_job_state.py`）与索引 `idx_document_jobs_source_file_id (source_file_id, job_id)`、`idx_document_jobs_cancel_settlement (status, cancellation_settlement_state, created_at, job_id)`；`document_job_index_columns()` 扩展为 6 元组。切流后 `find_shared_document_file_ids` Step B 走每批 `100` 的 `source_file_id IN (...) AND job_id != ?`；`list_active_or_unsettled_document_jobs()` 在一致读快照内拆分为两条独立索引查询（消除跨索引 `OR`），去重后统一按 `(to_utc(job.created_at), job.id)` 升序排序。
- **三表分批回填、零漂移校验与在线四阶段 Runbook（`scripts/ops/migrate_mysql_schema.py`）**：
  - 新增 `--ddl-timeout`（默认 `600` 秒）覆盖 DDL 阶段读写超时，新增 `--after-publication-id`。`document_jobs`（段 A `archived IN (0, 1) AND status = ''` → 段 B `source_file_id IS NULL`）与 `document_files`（段 A `status = ''` → 段 B `file_type = ''`）采用两段定向索引扫描 + 统一 CAS（`status = '' OR source_file_id IS NULL` / `file_type = '' OR status = ''`）；段 A 真正清零切段 B 时重置游标为 `""`（耗尽 `--max-batches` 时输出 `last_*_id=""` + `next_segment="segment_b"`），若调用方用 `--after-*` 跳过未清零坏行则段 B 沿用偏移避免撞坏行。`document_files` 历史缺 `"status"` 键归一化为 `"pending_upload"`，显式空串/纯空白直接阻断；`document_job_publications` 损坏 JSON 立即阻断回填与校验。
  - **在线四阶段升级流程**：
    1. **Phase 1（Expand）**：执行 `scripts/ops/migrate_mysql_schema.py --schema-only --ddl-timeout 600`（纯 DDL 并登记 `v2`，保留 `v1`，绝不写 `v2:backfill_verified`）；
    2. **Phase 2（Dual-Write）**：全量 API + Celery Worker 滚动升级至 S2 代码，保持 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=false`（双写新列与映射表，读路径沿用旧查询）；
    3. **Phase 3（Backfill & Verify）**：待所有旧实例下线后，执行 `scripts/ops/migrate_mysql_schema.py --backfill-only`（可分批限流 `--max-batches`，最终必须以无 `--after-*` 偏移跑完一轮全表零漂移校验 `verify_mysql_backfill_zero_drift()`：4 项单索引计数归零 + 全量 `canceled` 结算状态核对 + 恒定 `O(batch_size)` 内存的 `REPEATABLE READ` 双向映射表一致快照校验）解锁 `v2:backfill_verified`；发布前可用只读 `--check-only --verify-backfill` 复验；
    4. **Phase 4（Switch / Rollback）**：灰度开启 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true` 切入纯索引读；若需紧急回滚，将开关置回 `false`（或回退至 Dual-Write/v1）即可秒级恢复旧读路径，所有原列与 `payload` 完好无损。
  - **验证门禁**：本地单测 `tests/test_schema_s2_indexed_queries.py`、`tests/test_mysql_pool_and_schema_gate.py`、`tests/test_document_file_read_session.py`；上线前真实 MySQL 8.4 硬门禁 `tests/test_schema_s2_mysql_explain_and_concurrency.py`（6 条无 `FORCE INDEX` `EXPLAIN` 计划、真实 `_bin`/`_ci` 隔离、多线程并发与 v1→v2 四阶段演练）与 `tests/test_document_file_read_session_mysql.py`（需显式 `MD2WORD_TEST_MYSQL=1` 对 loopback 临时库运行；fake/skip 不得代替真实 MySQL 8.4 证据）。
