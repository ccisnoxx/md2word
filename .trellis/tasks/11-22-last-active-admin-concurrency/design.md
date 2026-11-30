# D08-12 修复设计（已批准）

## 1. 结论与责任边界

首选**用户仓储的集合写会话**：全部五处生产账号写者先进入同一受保护边界，再读取最新记录、执行业务判断、计算本次变化并保存。最后管理员规则仍归 `InternalUserManagementService`，连接、文件锁与提交归三种持久化 adapter。登录和 Bearer 验证继续只读。

不变量是：**一次受支持的账号变更开始前已有至少一名 `role=admin && status=active` 的用户，变更提交后不能因该操作变成零名。** 沿用当前全局用户集合，不新增租户分组规则，不修复既有零管理员库，也不强制配置至少两名管理员。

现状、全部写者、反例及官方依据见 [存储原子性研究](research/storage-atomicity.md)，HTTP 与验证范围见 [API/验证调查](research/api-and-validation.md)。2026-11-22 用户已批准本设计，实施与实测结果另记，不以批准代替验证。

## 2. 内部接口与兼容合同

在 `app/domains/users/repository.py` 增加窄 `write_session()`。使用两个协议表达主仓储与仅在会话内使用的绑定 writer，避免向业务层泄露连接或引入通用 UnitOfWork。绑定 writer 包含现有五个操作签名：

```python
class InternalUserWriteSessionProtocol(Protocol):
    def count_internal_users(self) -> int: ...
    def list_internal_users(
        self, *, role: InternalUserRole | None = None,
        status: InternalUserStatus | None = None,
    ) -> list[InternalUserRecord]: ...
    def get_internal_user(self, user_id: str) -> InternalUserRecord | None: ...
    def get_internal_user_by_username(
        self, normalized_username: str,
    ) -> InternalUserRecord | None: ...
    def save_internal_user(self, user: InternalUserRecord) -> InternalUserRecord: ...

class InternalUserRepositoryProtocol(InternalUserWriteSessionProtocol, Protocol):
    def write_session(
        self,
    ) -> AbstractContextManager[InternalUserWriteSessionProtocol]: ...
```

- 现有主仓储的 `save_internal_user(record)` **保留入口、参数、返回值与原调用条件**，既有夹具不必先开会话。其实现进入一次集合写会话，再委托绑定 writer 保存；不新增最后管理员领域校验。
- 低级 save 仍表示整记录持久化，不能把锁外旧模型自动理解为“只修改密码”。生产服务的保护靠五个写者全部迁入会话内最新读改写，不能只锁 save。
- 会话内部只调用绑定 writer，不重入公共 `repository.save_internal_user()`，不另开写连接，不复用已退出的 writer。
- 不临时替换共享 `service.repository`、`backend.connect`，不使用全局事务状态或 contextvars。每次调用拥有独立的绑定 writer。
- 仓储各自保留现有用户名查找、排序、序列化和唯一性语义，不用一份新 Python 索引悄悄替代 MySQL 的既有查询/排序规则。
- HTTP 路由、请求/响应 schema、鉴权依赖和错误码不变，不需要 OpenAPI 变更。现行低级 save 与读接口继续可用；新能力只增加写会话合同。

## 3. 三后端如何形成原子边界

| 后端 | 首次权威读取前 | 会话中的读取/保存 | 正常退出与异常 |
|---|---|---|---|
| file | 复用 `file/record_lock.py`，取得独立稳定 `internal_users.lock`，再读完整用户 JSON | 只改本会话局部用户集合；不直接写回共享文件 | 有变化才用既有 JSON 临时文件+replace 一次提交；提交前异常丢弃局部值，finally 释放锁 |
| SQLite | 在新的短连接上先 `BEGIN IMMEDIATE` | 同一连接读取最新账号集合并 upsert，禁止再开仓储连接 | 沿用既有 commit/rollback/close；不改全局隔离配置或 journal_mode |
| MySQL | 同一短事务第一条账号查询进行全体当前记录的锁定读 | 同连接复用 get/list/查重/insert/update；不得沿用锁外模型或旧一致读快照 | 沿用既有 commit/rollback/close；不加自动重试，不吞死锁/断连 |

MySQL 候选锁定语句：

```sql
SELECT user_id, payload
FROM internal_users FORCE INDEX (PRIMARY)
ORDER BY user_id
FOR UPDATE
```

完整消费锁定结果后才把 writer 交给服务。`PRIMARY` 是统一扫描入口；不能仅凭 `ORDER BY` 返回顺序就宣称物理锁顺序已实测。后续同连接普通读取必须发生在锁定读之后，不能先创建旧 RR 快照；读取也可采用当前读，但不能回到锁外连接。

目前没有账号 DELETE，所有正常写者又必须先走同一集合会话，因此非空用户集合提供现成的共同序列化面。新增账号也在该边界内，不借用模板单例，不新增锁表、伪账号、DDL、payload 字段或 backfill。

**代价明确：** MySQL 每次用户写扫描并锁住 N 个现存用户，复杂度 O(N)；所有账号写串行，SQLite仍是整库单写者，file仍处理完整用户 JSON。必要的当前密码验证可能占用集合锁。本方案优先保持实现简单，不承诺未经测量的吞吐量；登录/鉴权不持写锁。若实际规模或常规竞争实测否定此代价，先回到设计审核，不自行引入新表、命名锁或重试。

## 4. 五处写者、业务规则与失败矩阵

| 写者 | 会话必须覆盖的操作 |
|---|---|
| `create_user` | 用户名查重、构造/保存当前集合中的新账号；不丢其他账号的并发更新 |
| `update_user` | 读取目标、判断其他有效管理员、应用提供字段、计算 changed_fields/token_version/时间戳、保存 |
| `reset_password` | 读取最新目标、更新密码及版本/时间戳、保存，不能回写旧 role/status |
| `change_password` | 读取最新目标、验证当前状态/密码、更新密码和版本/时间戳、保存 |
| `AuthService.bootstrap_repository_from_config_if_empty` | 锁内二次判空，以及完整配置账号集合的导入 |

无关状态的检查和配置读取可在锁外；保留现有错误检查顺序，不为提前归一化改变 404/409/400 的优先关系。当前密码必须对锁内最新值验证。不得把一次字段变化统一简化成“每请求 token_version 加一”：原来部门、角色、状态逐项实际变化时分别递增，显示名不递增，无变化不保存或改时间戳。

结果在提交成功后返回，原路由再按已提交前后态记录 `users.update/disable/enable/reset_password`。不把审计纳入账号事务，不新增 outbox；原审计失败传播语义保持。

| 条件 | 预期结果 |
|---|---|
| 恰有两名有效管理员，并发禁用/降级不同目标 | 先提交者正常成功；后继读取新集合后返回 `409 last_admin_conflict`，最终仍有一名有效管理员 |
| 仅剩一名有效管理员，尝试使其失去资格 | 原 `ApplicationError`，category=`conflict`；不写字段、token_version 或本次 users 成功审计 |
| 多名管理员中合法退出一名 | 保持原成功合同；不扩大为所有管理员都不能退出 |
| 无变化、显示名变更、operator 普通变更 | 保留原字段、时间、token_version 和审计语义，不误拒绝 |
| 用户不存在、字段/密码非法、用户名重复 | 原 `404 not_found`、`400 invalid_request`、`409 user_conflict` 及对外形状保持 |
| 锁、数据库、文件、commit 失败 | 沿原存储错误显式传播，按现有上下文收尾；不伪造 409 或成功，不自动重放 |
| commit/replace 已发生但随后断连/清理失败 | 不能把失败响应解释为一定没提交；需要独立读取确认，不新增幂等机制 |

## 5. 必须随方案审核的恢复语义变化

**首次配置导入从逐条提交，改为整批提交。** 可保留锁外 count 的快速早退出及配置读取/解析；真正写入前必须在会话内再次判空，非空就跳过，仍为空才保存整批。

旧实现导入中途失败可能留下半批账号。新方案的 DB 事务整体回滚；file 在最终 replace 前失败不写半批。这是阻止迟到 bootstrap 覆盖已变化账号所直接涉及的恢复变化，本方案明确采用，用户已批准此项变化；不保留旧的半批提交效果。

空库没有共同实记录。MySQL RR 下两个空库锁定读再插入可能死锁并显式失败，不能保证两个并发启动都平滑成功；失败事务回滚，不新增自动重试。当前任务只保护已有有效管理员不被合法账号变更耗尽，不新增空库“必须全部成功”的可用性承诺。也不增加配置必须含管理员或修复既有零管理员数据的要求。

文件侧沿用已有原子 replace 边界，不承诺机器掉电耐久性或任意 NFS/SMB 锁语义。稳定锁文件不能在运行中删除或替换。

## 6. 验证、兼容启用与回退

最小测试层次和具体未来命令见 [implement.md](implement.md)：原竞争、旧快照旁路、旧顺序合同、异常释放及 bootstrap 恢复。fake MySQL只保护SQL/事务调用形状；真实 MySQL8.4、实际file双进程和SQLite独立连接证据不可互相替代。规划阶段没有执行这些测试；实施阶段的实际命令与结果见 `research/implementation-validation.md`。

数据结构不变，读者无需迁移；但旧写者不遵守新边界。未来启用必须排空旧账号写请求，确保五类写入的全部运行实例统一切换或暂停写入，不把“滚动换掉一个实例”当成已具备完整保护。退回旧写者会重开 D08-12，即使数据仍可读；不自动 DROP 或恢复账号数据。本任务不新增停写开关，不执行部署或生产操作，实际启用另获授权。

## 7. 不选的修复与主路径

不选进程内锁、每用户锁、只锁save、只给目标行做CAS：它们不能同时保护跨用户集合及旧快照写者。不选通用锁表、命名锁、模板域单例或全库事务框架：当前有无DDL的现成边界，额外复杂度未被证明必要。不删除旧低级save入口来强迫夹具迁移，兼容入口和生产意图分别明确。

错误主路径是“锁外读取目标/管理员列表 → 构造旧整记录 → save”。正确主路径是：

```text
进入用户集合写会话
  → 从绑定 writer 读取最新目标和管理员集合
  → 执行原业务规则
  → 按本次字段意图更新最新记录及审计前后态
  → 由绑定 writer 保存
成功退出并提交
  → 返回结果，路由按原合同写审计
```

具体 SQL、文件锁及 SQLite 行为的官方来源与已核对版本见研究记录，不把本方案文字当成真实引擎已通过。
