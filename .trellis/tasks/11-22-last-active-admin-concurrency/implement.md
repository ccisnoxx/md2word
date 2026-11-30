# D08-12 实施与最小验证计划（已批准）

## 当前阶段与实施前条件

- [x] 创建独立修复任务，引用原审计 D08-12，不改变原审计状态。
- [x] 复核 API、错误/审计合同、全部五处生产写者和三种实际后端。
- [x] 形成 PRD、修复设计、研究记录和本计划。
- [x] 用户审核并明确批准本方案，包括 bootstrap 整批提交的恢复语义变化（2026-11-22）。
- [x] 取得批准后执行 `task.py start`；按下述边界实施并运行最小验证，真实 MySQL 仅使用隔离环境。

## 实施顺序

### 1. 用户仓储的集合写会话

- 在 `app/domains/users/repository.py` 增加窄写会话合同；现有五个操作签名及直接save保留，无额外调用前置条件。
- 分别实现file稳定旁路锁+局部集合一次replace、SQLite读前`BEGIN IMMEDIATE`、MySQL首条账号查询全体PRIMARY当前读锁定及同连接读写。
- 主仓储直接save进入一次会话，绑定writer不重新进锁或另开连接。不改变全局backend、其他领域仓储、DDL/payload或配置。
- 同步fake MySQL中与用户仓储直接相关的SQL/连接形状，不为让全仓历史测试变绿而扩展修复。

### 2. 五处写者接入

- `app/domains/users/service.py` 的创建、更新、重置密码、自改密码全部从会话中读取最新值，再按原业务语义保存。
- 私有读取和最后管理员检查显式接收绑定writer，不临时替换共享service.repository。
- `app/services/auth/service.py` 的空库导入在锁内重新判空、整批提交；保留非空库早退出、锁外配置IO、正常登录/鉴权只读。
- 保持字段provided语义、错误检查顺序、逐字段token_version、无变化不保存、原响应和提交后审计。

### 3. 专项验证与文档

- 新增专用测试模块，不把断言散入大型全仓回归；保留并运行现有两项用户生命周期和定向仓储合同。
- 按下方最小矩阵取得真实后端证据。若真实引擎否定候选锁顺序或基本竞争返回，停止并回到方案审核，不自动换锁表/重试/降级为仅fake证明。
- 仅在实际实现后更新 `.trellis/spec/backend/database-guidelines.md` 的用户集合原子边界和 `docs/api/users.md` 的对应说明；不改变公开请求/响应schema，不需要重导OpenAPI。
- 未来改动的函数注释、docstring及开发者输出按项目规则使用中文；协议字段、标识符和外部原文保留其形式。

## 最小验证矩阵

| 编号 | 决定性输入/交错 | 必须观察到的结果 | 证据层 |
|---|---|---|---|
| V1 原竞争 | 仅A/B两名有效管理员；两请求在首个提交前均已完成鉴权；双降级、双禁用、混合各一例 | 一成功、一`409 last_admin_conflict`；最终恰有一名有效管理员；拒绝方无本次字段/token/users成功审计写入；不能以401或未解释的死锁代替 | 真实file/SQLite竞争及MySQL8.4竞争；HTTP合同至少一组覆盖 |
| V2 旧快照旁路 | 围绕“B为operator时发起密码/重置/资料写，A晋升B并退出”控制先后顺序 | B先取得会话则A必须等待，或A先提交则B读取最新admin状态；两种合法序列均不能撤销B资格、组织更新或token_version递增 | 具体写者参数化调度；不强制新实现重演锁内读取后仍放行A的非法交错，不仅检查调用次数 |
| V3 保持合同 | 唯一管理员顺序拒绝、两个管理员正常退出、普通字段/无变化、缺用户、非法字段及密码、旧token | 原错误码、provided语义、逐字段版本递增、时间/审计前后态和脱敏保持；直接仓储save仍可用 | 现有用户生命周期+新增窄合同断言 |
| V4 集合写与释放 | file不同ID并发创建/更新；锁内业务异常、保存失败和子进程退出；SQLite独立连接失败 | 不能丢另一账号；提交前失败无更改、锁可再次取得；有效管理员不归零；不承诺机器掉电 | 真实临时file/SQLite，不用进程内假锁 |
| V5 bootstrap | 配置已在锁外读取后另一写者使仓库非空；或批次后项保存失败 | 锁内再判空后跳过，不覆盖已有账号；DB整体回滚/file替换前不留半批 | 三后端事务/持久化范围；空库MySQL可能明确失败，不强行两边成功 |
| V6 MySQL机制 | 8.4/InnoDB、独立连接、显式RR；首条当前读、真实等待、失败/关闭及后续写 | 取得最新集合、同连接提交或回滚、竞争后无残留锁；普通两管理员竞争应为业务409而非偶然死锁保住一人 | fake只证明形状；目标引擎证明排他、当前读及释放 |

调度沿用 `Event/Queue` 和已有真实SQL暂停钩子模式：先让第一写者持有集合边界，再启动第二请求并确认其已进入写路径，然后释放。等待有界并确保子进程/连接收尾；不用固定sleep反复碰撞，不在锁内设置要求两个参与者同时到达的屏障。断言持久化结果和对外错误，不以“调用了write_session”作为成功标准。

## 最小执行命令

拟新增的两个模块为 `tests/test_internal_user_write_session.py`（file/SQLite竞争、故障与服务合同）及 `tests/test_internal_user_write_session_mysql.py`（fake事务形状及真实MySQL专项，真实部分默认明确skip，不能算通过）。实施时可按职责落单个类，不能扩展为通用测试平台。

```bash
.venv/bin/python -m unittest \
  tests.test_internal_user_write_session \
  tests.test_internal_user_write_session_mysql \
  tests.test_internal_user_management \
  tests.test_database_job_repository.PersistenceAdapterTests.test_internal_user_repository_contract_matches_all_backends

# 不显式授权/提供隔离环境时，只能报告真实专项未运行，不能将skip当通过。
MD2WORD_TEST_MYSQL=1 .venv/bin/python -m unittest \
  tests.test_internal_user_write_session_mysql.InternalUserWriteSessionMysqlTests
```

上面的MySQL类名是计划新建的真实专项入口；第一组先跑其离线fake合同，真实类缺少显式opt-in时须记为未运行。第二组只执行真实类，复用此前未变的fake结果。

真实专项沿用现有明确环境输入：`MD2WORD_TEST_MYSQL_HOST/PORT/USER/PASSWORD`，仅专用loopback实例、随机新schema；不允许指定既有业务库，不读`.env`。只删除本次成功创建的schema，建库失败不能执行DROP。复用现有安全配置校验模式，用户表DDL从真实维护源取，不抄一份会漂移的表结构。不得为验证连接生产或修改线上账号。

测试记录实际Python/驱动、MySQL版本、InnoDB、隔离级别及本地SQLite/文件系统范围。仓库目标为MySQL8.4.9，锁文件PyMySQL1.2.3，本机venv为1.2.0；不改项目依赖；实施阶段允许准备专用隔离数据库。后续实施者先核对可用验证环境，结果只覆盖实际组合，不能把fake、其他驱动或RC样本说成发布目标已验证。用户已授权隔离环境真实验证；仅创建本任务专用资源，不启动旧环境，不操作生产。额外安装或权限仍须遵守实际授权。

## 实际修改范围与回退点

预期业务改动集中在用户repository协议、三份`internal_users.py` adapter、users service与auth bootstrap；测试/文档仅覆盖同一合同。不改前端、JWT格式、权限策略、用户payload、数据库schema、依赖、生产配置或其余审计问题。

新旧读数据兼容，但旧写者不安全。后续上线需要统一账号写者并排空旧请求；真实MySQL与实际文件锁证据是启用前条件，不是现在执行生产操作的理由。退回旧代码会恢复原竞争窗口；不自动删锁文件、删账号数据或回写旧快照。

规划阶段检查见 `research/planning-validation.md`。实施阶段实际检查与剩余范围见 `research/implementation-validation.md`；不提交、不推送。

## 执行结果

- [x] 窄会话及三后端实现，直接save兼容；五个生产写者接入。
- [x] 最小离线组合与新增SQLite失败释放单项通过，复用未变证据。
- [x] 专用隔离MySQL8.4.9五项通过，资源清理完毕。
- [x] API与数据库Spec同步本次原子边界/整批导入/启用限制。

实际命令、环境、证据边界及独立复核位置见 [implementation-validation.md](research/implementation-validation.md)。任务不归档，不执行提交/推送或生产操作。
