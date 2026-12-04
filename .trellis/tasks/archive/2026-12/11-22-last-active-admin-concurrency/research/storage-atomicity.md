# Research: InternalUser 存储原子边界与全部写者

- Query: D08-12 的管理员集合检查应由哪个真实存储边界保护；哪些账号写者必须参与；能否复用现有机制而不新增 DDL。
- Scope: mixed（当前仓库静态源码、现行 Specs、原审计记录、MySQL 8.4 / SQLite / CPython 3.11 官方资料）。
- Date: 2026-11-22
- 阶段：仅规划研究，未改业务代码、测试、Specs、配置或旧任务，未运行测试、数据库实验、构建或生产操作。

## Findings

### 1. 结论：在用户仓储提供窄写会话，全部生产账号写者先进入同一个集合原子边界

首选不是再给 `update_user()` 补一次普通检查，而是新增**用户域专用、显式局部的 `write_session()`**：适配器先取得账号集合的跨进程序列化边界，业务服务再从该会话读取最新账号、检查其他有效管理员、计算字段及 token_version 变化，最后由同一会话提交。业务规则仍属于 users service，锁与连接属于 adapter。

三个真实后端均需支持：

- **file**：复用已有 `record_lock()`，为整个 `internal_users.json` 使用独立稳定旁路文件 `internal_users.lock`；锁内读取最新完整集合，成功退出时一次 JSON replace。不能复用随 replace 更换的 JSON inode，也不把账号写挂到无关的 publication lifecycle 锁。
- **SQLite**：复用已有短连接与 `BEGIN IMMEDIATE`，在任何账号读取前取得写事务；所有读取和写入在同一连接完成。
- **MySQL**：复用现有 InnoDB 行锁/短事务范式，事务首个账号读取锁定**全部现存账号行**，按 PRIMARY 顺序完整当前读；同连接完成判断和写入。不增加锁表、锚点账号、环境配置、自动重试或通用事务框架。

这是依据当前源码作出的设计判断，尚待真实引擎验证。代价是用户写入按集合串行，MySQL 每次用户写扫描并锁定 N 条用户记录，SQLite 沿用整库单写者，file 沿用整份用户 JSON；登录和 Bearer 验证继续只读。不能把这里的“写会话”复用为现有 `read_session()`：后者每次操作分别提交，并不形成长事务（`app/infrastructure/persistence/mysql/backend.py:85-102`）。

### 2. 真实装配、版本及文件清单

| 文件 | 作用与关键行 |
| --- | --- |
| `app/domains/users/repository.py:13-25` | 唯一用户仓储协议；4 个读取方法和整记录 `save_internal_user()`，现无原子会话/集合条件操作 |
| `app/domains/users/models.py:30-47` | 完整账号 payload，包括 role/status、密码、组织字段、token_version、时间戳和操作者 |
| `app/domains/users/service.py:65-167` | 创建、管理字段更新、重置密码、自改密码四个运行期写入口 |
| `app/services/auth/service.py:87-95,119-132,181-190` | 登录和 Bearer 验证只读；启动导入是另一真实写者 |
| `app/infrastructure/persistence/factory.py:122-175,178-239` | 三后端的唯一实际装配点；file、database（SQLite）、mysql 都装配 InternalUser adapter |
| `app/composition/platform.py:30-42` | AuthService 与 InternalUserManagementService 使用同一个已装配用户仓储 |
| `app/main.py:37-51,67` | runtime 持有仓储；仅 initialize 路径执行 startup bootstrap |
| `app/composition/startup.py:12-18` | API startup 显式调用账号空库导入；不是每次登录导入 |
| `app/infrastructure/persistence/file/internal_users.py:12-73` | 单 JSON 用户库，全量读、按 ID 替换、全量写，无锁 |
| `app/infrastructure/persistence/file/backend.py:58-70` | JSON 固定 `.tmp` 路径写入后 replace；不是读改写事务 |
| `app/infrastructure/persistence/file/record_lock.py:1-17` | 已有稳定旁路文件 + `fcntl.flock(LOCK_EX)` + finally 解锁 |
| `app/infrastructure/persistence/sqlite/internal_users.py:20-90` | 分操作连接；整记录 upsert，现未在读取前 BEGIN IMMEDIATE |
| `app/infrastructure/persistence/sqlite/backend.py:23-34` | 短连接；timeout=30；成功 commit，BaseException rollback，finally close |
| `app/infrastructure/persistence/mysql/internal_users.py:20-118` | 分操作连接；save 在事务外先 get，再另开连接 INSERT/UPDATE |
| `app/infrastructure/persistence/mysql/backend.py:50-83` | autocommit=False；正常 commit、Exception rollback、finally close |
| `app/infrastructure/persistence/{mysql,sqlite}/schema.py` | 用户表及普通 role/status 索引；无集合不变量约束，具体为 MySQL 326-336、SQLite 35-47 |
| `app/infrastructure/persistence/{file,sqlite,mysql}/document_jobs.py` | 可复用的局部锁/事务范式，详见第 5 节，不复用其业务锁对象 |
| `app/infrastructure/persistence/mysql/template_catalog.py:287-294` | 另一领域已有 singleton 行锁范式；不是账号领域可直接借用的稳定锚点 |
| `.trellis/tasks/11-22-documentation-code-alignment/research/adjudication.json` | 原审计 D08-12，已确认静态写偏斜，原记录也没有真实数据库并发证据 |

**装配覆盖。** `Settings.jobs_repository_backend` 精确支持 `file` / `database` / `mysql`，代码缺省 file（`app/core/config.py:42-50`）；factory 的 database 分支明确构造 SQLite，MySQL 分支构造 MysqlPersistenceConfig，剩余 file（`factory.py:220-239`）。三种用户存储都是已用能力，不能只修 MySQL。

**版本证据。** `docker/prod/docker-compose.yml:79-91` 与 `docker/dev/docker-compose.yml:78-90` 使用同一固定 MySQL 制品；`docs/deploy/p0-docker-deployment.md:66-70` 将其标为 **MySQL 8.4.9**。这证明仓库目标版本，不证明线上当前运行版本。`docker/prod/Dockerfile:2,15-18` 使用 CPython **3.11.18** 和锁文件；`requirements/locks/cp311-linux-amd64.txt:74` 锁 PyMySQL **1.2.3**，`requirements.txt:11` 是范围声明。本地 `.venv/lib/python3.11/site-packages/pymysql-1.2.0.dist-info/METADATA:1-3` 为 **1.2.0**，不能混作发布驱动版本。没有连接任何数据库；实际 SQLite 引擎版本、journal_mode、实际 MySQL 隔离级别未现场读取。

### 3. 全部账号写者：不显式改 role/status 也可能破坏最后管理员

| 写者 | 当前读取与写入 | 对 D08-12 的关系 | 计划必须覆盖的边界 |
| --- | --- | --- | --- |
| 管理员更新账号 | `users/service.py:113-143,187-204`：读目标、查询其他 active admin，再整条保存 | 直接产生两管理员写偏斜；仅改显示名/部门也可能回写旧 role/status | 目标首次权威读取、集合检查、changes/token_version/时间戳计算、save 全部在同一个会话 |
| 创建账号 | `users/service.py:78-97`：用户名查重、生成新 ID、整条保存 | SQL 新 ID 的纯 INSERT 本身不会移除管理员；file 的全文件覆盖可丢掉并发更新；又与 bootstrap 空库判断共享用户集合 | 查重与持久化参与集合会话；不能只给改 role/status 加锁而留下 file 创建写旁路 |
| 管理员重置密码 | `users/service.py:148-154`：读整条、改密码及 token_version，再整条保存 | 没有主动降权，仍会回写旧 role/status、旧组织字段及旧 token_version | 读目标、更新、save 同会话，不能只锁 save |
| 当前用户改密码 | `users/service.py:159-167`：读整条、检查 active/校验当前密码、改密码及 token_version、整条保存 | 同上；先前是 operator 的账号可在被晋升后被旧快照恢复为 operator | 当前账号读取、密码状态判断、版本递增、save 同会话 |
| AuthService 空库启动导入 | `auth/service.py:181-190,200-228`：锁外 count=0 后逐条 save 配置记录 | 启动请求可能先看到空库、长时间后才覆盖另一启动进程或 API 写入；不是运行期定时配置同步 | 锁内再次检查仓储仍空，再在同一会话导入；已有用户必须整体跳过配置导入 |

**无写者的路径。** `AuthService.authenticate()`（87-95）、`issue_access_token()`（97-117）、`authenticate_bearer_token()`（119-132）、`_ensure_auth_configured()`（134-139）均没有用户 save，不写 last_login/token_version。它们不必持有用户写锁；已通过鉴权的请求仍须在业务写入时遵守集合原子边界。健康服务只调用 count，不是写者（`app/services/health_service.py:344-346`）。当前 `scripts/` 未找到用户库写入入口；导出 OpenAPI 只清空配置入口，不写用户仓储。

#### 已证实的静态交错 A：原始两管理员竞争

1. 初态 A、B 均 admin/active，两次请求已经完成鉴权。
2. A、B 分别读取各自记录；A 的集合查询见 B，B 的集合查询见 A，两次 `_ensure_not_last_active_admin()` 都通过。
3. A 将 A 降级并提交；B 随后将 B 降级并提交。
4. MySQL `_update()` 仅按 user_id，无集合重检（`mysql/internal_users.py:99-118`）；SQLite upsert 同样无集合条件（`sqlite/internal_users.py:68-90`）。两个目标行不同，单行写锁不会拒绝任一操作，结果无 active admin。

SQLite 只有一个同时写事务不等于本流程已安全：它当前把 SELECT 和 save 分成不同连接/事务，所以两次检查仍能都先完成，再顺序写入。file 同理，而且额外有全文件覆盖交错。

#### 已证实的静态交错 B：密码或仅显示名的旧快照撤销“救援管理员”

1. 初态 A=admin/active，B=operator/active。
2. B 的改密码请求已通过身份验证，并在 service 读取了 B 的 operator 快照，但尚未 save。
3. A 把 B 晋升为 admin/active；随后 A 把自己降级，检查因 B 当前是管理员而合法通过。此时 B 是唯一管理员。
4. 迟到的密码 save 按 ID 回写 B 的完整旧记录，恢复 B.role=operator，系统变为零管理员。仅更新 B.display_name 或重置密码也有相同路径。

这不是为一般认证问题扩展范围，而是“仅保护 `update_user()` 仍不闭合最后管理员不变量”的具体反例。只在 save 内重新取锁，也无法让已构造的旧整记录自动变成“只改密码”：必须锁内重读并应用本次字段意图。token_version 必须基于锁内最新值累加；不能让迟到 save 把晋升/密码变更产生的递增回退。

#### file 额外的集合丢写

`file/internal_users.py:43-55` 的 save 会读完整 records，再写完整 records。两个写者即使目标 ID 不同，也可能以第二份旧列表覆盖另一写者对管理员的晋升或新建；固定 `.tmp` 路径并发使用还可能产生 replace 失败。每用户锁不能保护同一个 `internal_users.json`。集合锁直接覆盖这个已存在的读改写边界，不为 file 另造事务日志。

### 4. 完整搜索范围与排除范围

发现候选先使用项目范围 FSearch 的 `InternalUserRepository`、`save_internal_user`、`internal_users` 及锁关键字，再用以下精确搜索核对完整当前实现；没有把索引零命中当作不存在的证据：

```sh
rg -n --hidden -g '!*.jsonl' -g '!.git/**' -g '!.venv/**' -g '!node_modules/**' -g '!var/**' -g '!data/**' -g '!vendor/**' -g '!package-lock.json' -g '!pnpm-lock.yaml' '(save_internal_user|InternalUserRecord\(|INSERT INTO internal_users|UPDATE internal_users|DELETE FROM internal_users|_upsert\([^\n]*user|internal_users\.json)' app scripts tests .trellis/spec requirements.txt docs
rg -n 'internal_user_repository|InternalUserManagementService|AuthService|bootstrap_repository_from_config_if_empty' app scripts -g '*.py'
rg -n -i 'internal.?user|users_repository|user_repository' scripts -g '*.py'
rg -n '\binternal_users\b|save_internal_user|InternalUserRecord\(' app scripts -g '*.py'
rg -n 'password_hash\s*=|token_version\s*\+?=|\.role\s*=|\.status\s*=' app/domains/users app/services/auth
rg -n 'FOR UPDATE|GET_LOCK|RELEASE_LOCK|BEGIN IMMEDIATE|publication_lifecycle|LOCK TABLE|SET TRANSACTION|transaction_isolation|isolation_level' app/infrastructure/persistence -g '*.py'
```

结果：`app/` 中 `save_internal_user` 调用恰为 users service 的 4 处和 auth bootstrap 的 1 处；实际 DML 恰在三个 adapter（file 全文件写，SQLite upsert，MySQL insert/update）。`app/`、`scripts/` 没有账号 DELETE、用户名更改接口或其他直接写 `internal_users` 的脚本。没有用户删除操作意味着“非空库中的共同现存账号集合不会被正常删除”是当前方案可用的已查明条件；未来新增 DELETE 必须重新审视集合锁、读到消失记录和空库语义。

`tests/test_database_job_repository.py:1497-1500` 有直接 save 夹具调用；保留低级 save 及原调用条件后，既有夹具可继续直接使用，不新增会话前置要求。本研究未评估测试设计或运行测试。其他测试入口和最小验证计划由主会话负责。未搜索 `.env`、`var/`、`data/`、真实账号 JSON 或线上数据；本研究的完整性范围是维护中的应用/脚本源码，而不是任意外部直接 SQL 管理员。

### 5. 复用哪些现成机制，哪些不能直接搬

#### file：稳定旁路锁，保护整个用户文件

已有模式：`file/document_jobs.py:92-104` 在 job.lock 内读取最新 JSON；`file/record_lock.py:9-17` 使用独立打开的锁文件及 finally 解锁。账号 store 应使用 `backend.data_dir / "internal_users.lock"`，从首次 `_read_all()` 至最终 `_write_all()` 都持锁。JSON 文件名、payload 和排序规则不变。会话中的多次 save 只更新局部待提交集合，正常退出后一次 `_write_all()`；无变化不重写。

这新增一个锁文件，但不是新锁机制或新配置。旁路文件必须稳定存在，不在运行中删除或 replace；JSON 的 replace 会改变 inode，锁 JSON 本身不成立。`FilePersistenceBackend.publication_lifecycle_lock()`（40-44）属于发布/文件写锁序，借用会产生无关领域的排队及耦合，不采用。

`fcntl` 的 Unix 限定见 [CPython 3.11 fcntl 文档](https://docs.python.org/3.11/library/fcntl.html#fcntl.flock)。Linux 文件锁跟随 open file description，显式解锁或相关 FD 全部关闭后释放；不同 open 得到独立锁身份，同进程的重入也可能阻塞。网络文件系统行为依挂载/协议不同，不能把本地双进程证据外推到任意 NFS/SMB。见 [Linux flock(2)](https://man7.org/linux/man-pages/man2/flock.2.html)。因此会话内不要再次调用会自行取同锁的公共 save，也不要跨进程 fork 后持有同一 FD 来假装两个独立竞争者。

持久化边界沿用现有临时文件 + replace，只承诺进程中断下完整旧/新 JSON 与锁释放，不新增 fsync、机器掉电耐久性或多文件事务承诺。写临时文件失败不提交，replace/解锁失败显式传播；不能因错误返回空列表或假成功。

#### SQLite：读取前 BEGIN IMMEDIATE，同连接判断与写入

现成模式：`sqlite/document_jobs.py:96-103` 与 `sqlite/files.py:29-38` 均在读取前 `BEGIN IMMEDIATE`，连接管理归 `sqlite/backend.py:23-34`。账号会话直接复用，不改 backend 的全局隔离模式。

[SQLite Transaction](https://www.sqlite.org/lang_transaction.html) 明确同一数据库只允许一个写事务，IMMEDIATE 在读取前开始写事务；DEFERRED 的读事务升级可能失败为 BUSY，BEGIN 不可嵌套。成功 BEGIN IMMEDIATE 后再读当前集合，后继写者必须先等待或报错，不能带着锁外旧快照继续写。[SQLite Isolation](https://www.sqlite.org/isolation.html) 也区分回滚日志与 WAL 的快照行为；不需要为本任务切换 journal_mode。

[CPython 3.11 sqlite3 事务控制](https://docs.python.org/3.11/library/sqlite3.html#transaction-control) 的默认 DEFERRED 只在 DML 前隐式开事务，不能把当前 `with backend.connect(): SELECT` 误认为锁住了其后另一个 save。沿用 timeout=30；BEGIN/commit 失败向外抛，backend rollback/close，不能自行重试、降级无锁保存或吞 BUSY。

#### MySQL：当前全集合行锁优先于新锚点/命名锁

现成模式：`mysql/document_jobs.py:96-104` 的同连接 SELECT FOR UPDATE + 读/判断/写；`mysql/backend.py:50-83` 的 autocommit=False、commit/rollback/close。

建议写会话第一条账号语句为：

```sql
SELECT user_id, payload
FROM internal_users FORCE INDEX (PRIMARY)
ORDER BY user_id
FOR UPDATE
```

这是行/索引范围锁，不是 `LOCK TABLES`。完整消费结果后才能向 service 交付 writer；不要先按被改账号行取锁，也不要按 role/status 过滤。PRIMARY 固定扫描入口减少不同写者用不同索引顺序争锁；完整集合的公共实记录才是非空库的现成序列化面。SQL 形状须在实际目标引擎确认，不能把 ORDER BY 的返回排序单独当作物理锁顺序证据。

- 锁定读会等待前一事务，并读取最新可用记录；commit/rollback 释放事务锁。普通 SELECT 则是快照，不会因为“放进事务”自动变成当前读。见 [MySQL 8.4 Locking Reads](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html)。
- RR 普通读取沿用本事务首个一致读建立的快照。若先普通 get/list，再等待集合锁，后面继续复用旧模型/旧一致读，仍可能做错检查；writer 应直接使用首次 FOR UPDATE 结果或同连接当前读，并同步本会话的修改，不能从锁外读值开始计算。见 [MySQL 8.4 Consistent Nonlocking Reads](https://dev.mysql.com/doc/refman/8.4/en/innodb-consistent-read.html)。
- 默认 RR 范围扫描会设置 next-key/gap 锁，RC 不承诺同样的插入阻塞；不把真实服务器隔离级别当作已知现场事实。见 [MySQL 8.4 Isolation Levels](https://dev.mysql.com/doc/refman/8.4/en/innodb-transaction-isolation-levels.html) 与 [Locks Set by Statements](https://dev.mysql.com/doc/refman/8.4/en/innodb-locks-set.html)。首选方案对“非空库已有管理员不能被两个正常写者耗尽”的论证依赖共同现存记录被排他锁定，不依赖凭空存在的 singleton，不声称空集也有相同排队保证。
- 无账号删除入口、所有写者必须先全量锁定，使非空库的不同账号更新不能并行穿过检查。INSERT 也纳入同会话，避免 file 旁路并闭合 bootstrap；新建用户并非减少管理员集合的操作。不能借此保证任意旧版本或直接 SQL 写者遵守规则。
- MySQL session 的查询不能继续调用当前公开 get/save 去另开连接；当前 save 的 `existing = self.get_internal_user(user.id)` 位于另一事务（`mysql/internal_users.py:71-78`），必须改为会话内状态/同连接判断。

**空库/新建的确切代价。** 两个 RR 会话都对空表做 FOR UPDATE 时，gap 锁可能兼容；后续 INSERT 可能死锁，而不是按正常非空账号写那样依次成功。这是根据 [MySQL 8.4 InnoDB Locking](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking.html) 中 gap 锁可共存、supremum 及插入意向锁行为推导的具体失败路径，未做现场实验。失败者应整事务回滚，启动失败向外显式传播，不加自动重试。初始无管理员的空库不属于“移除已有最后管理员”，所以不能以这个边界为由自动引入 DDL。若实际产品另要求“并发空库 API 启动也必须两边成功且后者平滑跳过”，则此首选不满足该额外可用性要求，需要另行明确后再评估稳定锚点或命名锁。

### 6. 可实施的内部接口草案

下面仅列合同草案，不是本轮实现。新增能力必须保留现有低级整记录保存入口及其原调用条件；新 last-admin 保护的范围是全部 5 个已查明生产写者都转为会话内最新读改写，而不是删除旧端口来代替这项证明。

```python
class InternalUserReaderProtocol(Protocol):
    # 保留现有四个读取签名：count、list、get、get_by_username。
    ...

class InternalUserWriteSessionProtocol(InternalUserReaderProtocol, Protocol):
    def save_internal_user(self, user: InternalUserRecord) -> InternalUserRecord: ...

class InternalUserRepositoryProtocol(InternalUserReaderProtocol, Protocol):
    def save_internal_user(self, user: InternalUserRecord) -> InternalUserRecord: ...
    def write_session(self) -> AbstractContextManager[InternalUserWriteSessionProtocol]: ...
```

**保留的低级保存合同。** 主仓储 `save_internal_user(record)` 仍是整记录持久化入口，原夹具与显式存储调用可继续直接使用，不要求调用者事先打开 write-session。其实现可自行进入同一个集合会话，再委托绑定 writer 的 `save_internal_user(record)` 一次；会话内部不得回调公共 save，以免再次取锁或另开连接。该入口保持原整记录保存的含义，不承诺替锁外旧快照执行字段意图合并、last-admin 判断或 token_version 累加，也不因此增加二次领域校验、自动重试或猜测性 fallback。

**新保护的生产调用范围。** 已枚举的用户创建、管理员更新、重置密码、自改密码及 bootstrap 必须全部先进入 write-session，再用绑定 writer 读取最新状态、执行业务判断并保存。本次保护不允许这 5 个写者继续把锁外旧整记录交给公共低级 save；但这不把新前置条件施加给现有低级存储调用者。直接 save 自己取锁只能序列化物理存储，不能把旧 B.operator 快照自动解释成“仅改密码”，因此交错 B 的修复证据必须落在生产写者迁移上。

服务使用形状：

```python
with self.repository.write_session() as users:
    record = users.get_internal_user(user_id)
    # 在最新 record 与 users.list_internal_users() 上执行既有业务判断。
    # 本次字段变化、token_version 累加、updated_at/updated_by 都基于该值。
    saved = users.save_internal_user(record)
# 正常退出且提交成功后才对外返回并触发原路由审计。
```

- 不临时替换 `self.repository`、`backend.connect` 或共享 singleton 字段。每请求 writer 只持有自己的连接/文件快照，退出后不可复用。现有 `mysql/files.py:24-32` 已有“显式局部 adapter，不改变共享仓储”的 read_session 形状，可借鉴局部依赖所有权，不能继承其逐操作提交语义。
- 无需泛型 UnitOfWork、跨域事务上下文、contextvars 事务传播、锁超时配置或自动重试。
- 现有 public API、有效管理员定义与错误合同不变。last-admin 规则由 service 对 writer 最新读取执行，adapter 只拥有锁、连接及物理提交；三个 adapter 不复制领域规则，低级 save 不新增领域校验。
- `update_user()` 的 changed_fields/status_changed_to 必须描述真正锁内前态与提交后态；无变化不写，不额外修改 token_version/时间戳；密码变更也不能丢并发提交的版本递增。HTTP/audit/错误映射的具体合同由主会话独立核查。
- 与当前状态无关的输入归一化、可安全预计算的新密码 hash 可留锁外；当前密码校验和状态检查必须针对锁内权威记录。若不另增 compare-and-recheck 协议，当前密码校验的 PBKDF2 CPU 工作会占用集合锁，这是简单方案的实在代价。没有测量锁持有耗时，不作吞吐量承诺，也不为它加入乐观重试。
- **不选删除低级 save：** 删除入口或要求所有旧调用者先持会话，会改变现有仓储合同和夹具调用条件；没有必要用这种兼容性破坏换取生产写者范围的证明。未知未来业务写者仍需按其真实意图选择正确入口，不为尚不存在的调用者引入自动合并或通用策略。

### 7. bootstrap、失败边界、兼容与回滚

**启动导入需要锁内二次判空。** 可保留现有锁外 count 的早退出，以避免已有库仍去读取配置；配置 IO/解析留锁外。配置解析完后进入用户 write_session，重新 count；非空即跳过，仍空才导入完整配置集合。仅在最初 count=0 就承诺后续全部 upsert，会让迟到启动者覆盖当前账号。

**整批导入的恢复语义需显式采用。** 当前导入逐个 save、逐个提交，失败可留半批（`auth/service.py:184-190`）。单会话 DB 事务与 file 延迟一次 replace 将改成“整批提交；提交前失败不留半批”，这是与闭合空库边界直接相关但确实存在的行为变化。主设计必须明示，不能写成完全保持原逐条恢复语义。没有新增“配置必须至少一名管理员”、重复配置 ID 修复或密码格式治理；这些不是本次正常账号变更的 D08-12 范围。

**业务异常/存储失败。** last-admin 拒绝及其他业务异常不得提交任何字段变化。MySQL 死锁整事务回滚；默认锁等待超时与重复键通常只回滚语句，已有 backend 在异常离开时再显式 rollback 整个事务并 close，不能捕获后继续提交残留更改。见 [MySQL 8.4 InnoDB Error Handling](https://dev.mysql.com/doc/refman/8.4/en/innodb-error-handling.html)。这也解释为什么本任务不把所有数据库错误转成 last_admin_conflict：死锁/断连不是“最后管理员”判定结果。

**提交结果未知。** 断连发生在 commit 前后可能让调用者不知是否提交；保持原有异常传播、不自动重放，也不能把失败响应当作事务必未生效。后续通过独立读取确定实际状态；不因此另建请求幂等协议。server 在 autocommit 关闭的会话结束时回滚未提交事务，commit/rollback 释放事务锁；见 [MySQL 8.4 Commit and Rollback](https://dev.mysql.com/doc/refman/8.4/en/innodb-autocommit-commit-rollback.html)。file 也不得因 replace 后的清理错误假定写入从未发生。

**兼容与上线边界。** 首选无 schema/payload/backfill 迁移，新增 file 稳定锁文件而已；但旧写者不会遵守新边界。新旧 API 进程并行写仍可绕过保护，尤其旧服务已持有的旧整记录在新事务结束后还能普通 UPDATE。部署/回滚必须确保所有账号写者同批切换或暂停账号写入；只滚动替换一个 API 实例不构成该不变量的完整上线。旧版本可读新数据不等于旧版本可安全继续写；回退到旧程序会重新开放 D08-12，不能把“无DDL”误作并发安全向后兼容。具体线上操作另需用户授权，本轮不执行。

### 8. 不选的方案及具体反例/成本

| 方案 | 具体问题或代价 |
| --- | --- |
| 进程内 Lock/RLock、asyncio.Lock、前端串行 | 不同 API 进程互不共享锁，两个已鉴权请求仍可分别检查并更新 A/B |
| 只锁被修改账号、给每用户一把锁 | A 请求持 A 锁，B 请求持 B 锁，仍各见另一个管理员；file 的物理写入还共享同一 JSON |
| 同一事务中先普通 SELECT 再 save；只提高 RR | RR 一致读快照不是集合互斥；两事务仍能按不同 user_id 写偏斜。加锁前旧快照也不能沿用 |
| 只在 `save_internal_user()` 内加锁 | 锁外构造的旧 B.operator 快照仍可在晋升/交接后覆盖 B.admin；见交错 B |
| 只保护有 role/status 参数的 PATCH | 重置密码、自改密码、仅显示名/部门变更仍携带旧角色与状态；不是有效隔离写意图 |
| 只锁本次查到的“其他管理员” | A 锁 B、B 锁 A，再分别更新自己，容易形成反向锁序死锁；若提前在锁外判断还留窗口。能设计更精细的统一 admin 集合锁，但必须处理目标行、晋升和旧快照写者，当前没有比全用户短会话更简单的闭合合同 |
| 只给目标行 token_version/updated_at 做 CAS | A、B 不同目标各自 CAS 都会成功，不能保护集合不变量；它可处理同账号冲突但不是本任务的充分修复 |
| 改成条件 UPDATE，子查询只 COUNT active admin | 未证明 COUNT 的读取与其他事务锁相互约束，不能凭单 SQL 外形断言跨行不变量成立；还要处理 MySQL 同表子查询、隔离级别和错误返回，不是现成模式 |
| MySQL `SKIP LOCKED` / NOWAIT | SKIP LOCKED 返回不完整管理员集合，可能误拒绝或错误判断；NOWAIT 把正常两请求竞争改成锁错误，不是期望的“等待胜者提交后判定 last_admin_conflict” |
| 锁 `MIN(user_id)` 或“最早管理员”一行 | 该身份会随新增更小 ID、角色/状态变更而变；当前没有不可删除/不可更换的账号锚点合同。依赖特定 RR gap 锁可另证，但不如全现存集合直观且不需新角色约束 |
| 借用 `template_catalog_defaults(singleton_id=1)` | 当前仅模板领域维护/锁定（`mysql/template_catalog.py:287-294`）；用户写和模板默认切换无领域联系，复用会制造跨域依赖与无关排队 |
| MySQL `GET_LOCK()` | 能作为集合互斥，但新增会话级命名/命名空间、超时返回值处理和释放协议，commit/rollback 不释放；现有仓库无使用。官方说明是 server-wide、会话结束或 RELEASE_LOCK 释放，与 InnoDB 事务生命周期不同。见 [MySQL 8.4 Locking Functions](https://dev.mysql.com/doc/refman/8.4/en/locking-functions.html)。当前已有非空用户表可锁，不优先引入它 |
| `LOCK TABLES internal_users WRITE` | 更重并涉及不同事务/释放约定及权限，不必为当前低频用户写引入；不能在现有 connect 内随意夹入并假定它等价于普通行锁 |
| 新建用户域 singleton / 通用锁表 | 可以缩小 MySQL 的扫描范围并提供空库稳定实记录，但当前没有证明必须为此承担 DDL；详见下方成本 |

**若额外需求迫使新增稳定锚点：** 应是用户域所有者的独立 singleton，不是伪造一名 admin 或占用真实账号 ID。需要启动 schema maintenance 建表、幂等 seed singleton、缺失时失败而不是退回无锁、所有新写者锁该行、确认 `initialize=False` 的运行入口只能使用已准备 schema；混合旧写者仍须停写切换。MySQL 新 DDL 会引入隐式提交及不能按普通业务事务回滚的边界，见 [MySQL 8.4 Implicit Commit](https://dev.mysql.com/doc/refman/8.4/en/implicit-commit.html)；现仓库没有版本化 migration 账本（database Spec）；回退应保留附加表，不自动 DROP。fake schema 测试只保护 SQL 形状，真实旧库升级与初始化竞争另需证据。没有当前规模/竞争测量证明 O(N) 用户写不可接受，也没有“并发空库两启动必须都成功”的已授权需求，所以本轮不把该成本列为必需方案。

### 9. 外部参考与后续真实存储证据需求

已在本轮读取的官方资料及适用性：

1. [MySQL 8.4 Locking Reads](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html)：当前读、等待与事务锁释放；不代表已验证本仓库 SQL 执行计划。
2. [MySQL 8.4 Consistent Nonlocking Reads](https://dev.mysql.com/doc/refman/8.4/en/innodb-consistent-read.html)：RR 快照建立及普通 SELECT 不加锁。
3. [MySQL 8.4 Isolation Levels](https://dev.mysql.com/doc/refman/8.4/en/innodb-transaction-isolation-levels.html)、[Locks Set by Statements](https://dev.mysql.com/doc/refman/8.4/en/innodb-locks-set.html)、[InnoDB Locking](https://dev.mysql.com/doc/refman/8.4/en/innodb-locking.html)：RR/RC 的 record、gap/next-key 差别；本轮未设置或查询真实隔离级别。
4. [MySQL 8.4 Error Handling](https://dev.mysql.com/doc/refman/8.4/en/innodb-error-handling.html)、[Commit and Rollback](https://dev.mysql.com/doc/refman/8.4/en/innodb-autocommit-commit-rollback.html)：死锁与超时的回滚范围、事务结束与锁释放。
5. [MySQL 8.4 Deadlock Handling](https://dev.mysql.com/doc/refman/8.4/en/innodb-deadlocks-handling.html)：短事务、统一访问次序及独立 semaphore 表的替代思路；本轮不采用自动重试或新表。
6. [MySQL 8.4 Locking Functions](https://dev.mysql.com/doc/refman/8.4/en/locking-functions.html)、[Implicit Commit](https://dev.mysql.com/doc/refman/8.4/en/implicit-commit.html)：命名锁生命周期与新 DDL 的提交/回滚成本，排除其作为默认最小方案。
7. [SQLite Transaction](https://www.sqlite.org/lang_transaction.html)、[SQLite Isolation](https://www.sqlite.org/isolation.html)、[CPython 3.11 sqlite3](https://docs.python.org/3.11/library/sqlite3.html#transaction-control)：IMMEDIATE、单写者、错误边界及 Python 3.11 默认事务行为。
8. [CPython 3.11 fcntl](https://docs.python.org/3.11/library/fcntl.html#fcntl.flock)、[Linux flock(2)](https://man7.org/linux/man-pages/man2/flock.2.html)：现有文件锁的 Unix/FD/文件系统边界。

供主会话纳入**最小验证计划**的存储证明义务（不是已执行的检查）：

- file 用真正独立进程、同一临时数据目录及不同 adapter，证明第二写者等待第一，检查读取第一提交后的集合；异常退出释放同一个稳定锁，失败不破坏旧 JSON；相关密码/创建写不能绕过。锁 inode 不能在运行中被替换或删掉。
- SQLite 用独立连接/进程同库，证明 BEGIN 在读取前生效、第二写者在第一提交后读到新状态；拒绝/存储异常 rollback 后可以再次写入。记录实际 SQLite 版本及 journal_mode，只验证运行环境实际采用的模式。
- MySQL 用明确隔离、无真实业务数据的 **8.4 目标实例**与独立连接，记录版本、InnoDB、隔离级别和 driver；确认全量 PRIMARY 锁定读的执行计划/争锁顺序，原两管理员竞争在一个提交后另一个重新读取并业务拒绝，而非靠未解释的死锁碰巧保住一个；覆盖密码迟到交错、异常/断连后的锁释放与实际提交状态。空库并发导入另记录可能的死锁/回滚结果，不将它混作非空库交接通过。
- fake MySQL 可以证明一连接、SQL 顺序、commit/rollback/close 和无调用锁外 get；不能证明锁的真实排他性、等待后当前读、空表 gap 行为或断连释放。
- 无实测记录不能宣布“所有 MySQL 隔离级别已支持”“部署文件系统已验证”或“线上竞态已修复”。选择实际目标环境的决定性证据即可，不为本任务扩展全仓、全隔离级别或全认证回归。

### 10. 相关 Specs 与已交主会话采用的规划取舍

已阅读：

- `.trellis/workflow.md`：任务规划阶段、研究持久化、无授权不进入执行。
- `.trellis/spec/backend/index.md`：按数据库/目录 owner 加载规范。
- `.trellis/spec/backend/directory-structure.md:15-24,43-52,81-88`：composition、domain port/service、基础设施 adapter 责任边界。
- `.trellis/spec/backend/database-guidelines.md:17-53,73-106,128-148`：三后端装配、短连接事务、局部 session 不改 singleton，以及 file 稳定锁 / SQLite BEGIN IMMEDIATE / MySQL FOR UPDATE 的现有原子化范式。
- `.trellis/spec/guides/index.md`、`cross-layer-thinking-guide.md`：沿 API/service/repository 边界追踪合同，不把字段快照误作已提交事实。

主会话已选定以下候选方向，仍待用户审核；最终设计需要明确：

1. 采用集合写串行/O(N) 用户扫描，换取无需 DDL、共同账号边界和最少锁策略；正常登录保持无写锁。
2. 5 处生产 save 全部转入会话内最新读改写，不能只保护有 role/status 的 PATCH；保留主仓储低级 `save_internal_user(record)` 及原调用条件，原夹具和显式存储调用无新增会话前置要求。低级 save 自行进入集合会话并委托 writer 保存，不提供锁外旧快照的 last-admin 语义；保护证明来自全部生产写者迁移，不能靠删除旧接口替代。
3. 空库配置导入改成锁内二次判空及整批提交/回滚，明确其与旧逐条提交的恢复差异。
4. 并发空库初始化允许暴露原生存储失败，不自动重试；若用户要求两启动都平滑完成，需要另立具体可用性要求再选择稳定锚点，不能先偷偷加 DDL。
5. 正式启用前真实 MySQL 8.4 与实际 file/SQLite 边界的验证由后续获批实施承担；本轮仅列依赖。混合旧写者和回退旧写者不能视作仍具保护。

## Caveats / Not Found

- 当前结论是源码静态反例与已核对官方行为推导，没有运行原竞争、任何应用测试或数据库实验，没有访问线上/本地业务库。
- 未读取私密 `.env`、真实账号配置或数据。仓库制品版本不是线上现状；本地驱动与发布锁不一致已单列，不以本地 fake 代替发布目标。
- 用户仓储没有既成的集合原子端口、账号集合 singleton、用户 DELETE 或现成命名锁；不得把模板 singleton 或 DocumentJob 的特定实体锁当成现成用户锚点。
- 未提出密码强度、JWT、管理员授权、配置用户格式等其他认证修复；只纳入会覆盖最后管理员状态的真实写者。
- API/领域错误合同、审计细节和测试清单由主会话负责；本文件仅提供所需存储前提与写者范围。
- 规划文件只用仓库相对路径；本轮没有 Git 操作、task.py start、提交、推送、安装或普通文件摘要计算。
