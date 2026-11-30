# D08-12 最终独立只读复核

## 结论

2026-11-22，未参与本次调查、设计或实现的 Trellis check agent 对冻结候选、直接依赖、API/Spec 本次差异及最终任务记录进行复核。**未发现需要交用户裁决的确证缺陷，也未发现本次改动引入新的文档—代码不一致。** 没有修改源码、测试、现行文档或既有任务记录；本文件是唯一新增复核记录。

## Findings（fixed）

无。遵守最终只读复核边界，未自行修正。

## Findings（not fixed）

无确证问题。下列接受范围和启用条件已在设计/验证记录中明确，不作为新增缺陷：低级 save 仍是整记录保存；MySQL 空库并发启动可能显式失败；旧写者混用或回退会重新打开竞争窗口。

## 已核对的实际边界

- 阅读六个业务 Python 文件、现有用户模型/路由/schema及文件锁、数据库连接收尾；完整枚举 `app/`、`scripts/` 的 `save_internal_user(` 引用，确认创建、字段更新、重置密码、自改密码和 bootstrap 五处生产保存都使用绑定 writer。领域规则没有迁入低级 save，也没有新增锁外生产写者。
- file 的稳定旁路锁覆盖最新读取至一次 replace，异常不会提交局部集合；SQLite 在读取前 `BEGIN IMMEDIATE`，MySQL 首条账号查询完整消费全 PRIMARY 锁定当前读，随后使用同连接读写。没有提前建立旧 RR 快照、替换共享仓储或新增跨域事务。
- 对照实施前字节副本核对旧直接 save 的入口、参数、返回、整记录语义及各后端查询/排序/唯一性逻辑；锁会话只为新增用途增加边界，不要求既有低级调用者预先开会话。
- users service 保留检查顺序、provided 字段、逐字段 token_version、no-op 时间戳及审计变化；路由和公开 schema 未改，成功审计仍在提交返回后，拒绝/存储失败没有变为成功或伪造业务冲突。
- bootstrap 配置 IO 保留锁外，锁内二次判空与整批提交符合已批准的恢复语义；不增加配置必须含管理员、自动重试或既有零管理员数据修复。
- 完整阅读两个新增专项模块及 fake 用户 SQL 分支；HTTP 屏障位于依赖鉴权之后，原竞争不依靠401。真实 MySQL 用等待图确认独立连接等待 PRIMARY RECORD，而非仅检查调用形状。
- 本次 `docs/api/users.md` 和 `database-guidelines.md` 差异与实际实现对应：并发最后管理员保护、整批首次导入、串行代价及统一切换条件明确。只比较本次差异，没有把前序文档审计的脏变更纳入本次。
- 已读取最终 `prd.md`、`design.md`、`implement.md`、`task.json`、`research/implementation.md` 和 `research/implementation-validation.md`；批准、实施、离线 skip 和后续真实验证的阶段表述相容，没有将隔离验证写成生产验收。

## Verification

复用同一冻结候选的已有有效证据，没有重跑应用测试或扩展验证范围：

- 离线计划组合：`Ran 12 tests in 13.185s`，`OK (skipped=1)`；skip 是尚未 opt-in 的真实 MySQL 类，不计作引擎验证。随后新增 SQLite 唯一键失败单项 `Ran 1 test in 0.020s`，`OK`。
- 主会话隔离真实 MySQL 类：`Ran 5 tests in 2.031s`，`OK`、退出码0、无skip。MySQL8.4.9 / InnoDB / RR / autocommit=0；八次等待图观测，三种管理员竞争均 success + 业务409，另覆盖四种迟到写、断连、唯一键/业务失败释放与 bootstrap 整批回滚。
- 编译：实现者六个业务文件 `py_compile` 通过。Lint/TypeCheck：仓库未提供适用的独立 lint/type-check 入口，未另造全仓检查，不将编译等同于类型检查。
- 本复核对七个跟踪源/替身文件及两份合同文档执行定向 `git diff --check`，通过。
- 主会话已完成本次22个文件卫生检查、任务上下文6+6校验和范围外252项/index保护检查；本文件新增后的单文件卫生结果由本复核补查。

## 保留的实际接受范围

本机 Python3.11.15 / SQLite3.53.1 / PyMySQL1.2.0，真实 MySQL 为固定官方镜像 linux/amd64、在aarch64隔离VM中仿真。证据不覆盖锁文件 CPython3.11.18/PyMySQL1.2.3 的完整发布栈、生产部署、任意共享文件系统或机器掉电。

隔离验证资源已由主会话清理，生产未操作。启用仍需排空旧账号写请求并统一切换全部账号写实例；任务不提交、不推送、不归档。
