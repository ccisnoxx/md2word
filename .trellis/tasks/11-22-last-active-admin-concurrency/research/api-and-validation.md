# API合同与最小验证调查

## 当前意图与调用链

- `docs/api/users.md:87–94、110–122`：PATCH 只供admin JWT；最后active admin不可禁用或降级，冲突为`409 last_admin_conflict`；角色、部门、状态变更使旧token失效。管理员集合按现有仓储过滤为全局集合，不新增tenant/company分组规则。
- `app/domains/users/router.py:82–121`：鉴权完成后调用`update_user`；根据`status_changed_to`选择`users.update`/`users.disable`/`users.enable`，仅服务正常返回后记录审计。
- `app/domains/users/service.py:113–143、187–204`：当前在锁外读取账号及其他管理员，再另行save。部门、角色、状态每项实际变化分别增加一次`token_version`；显示名不增加；无变化不保存、不刷新更新时间。新方案必须依据锁内最新值计算同样的变化与审计结果，不能改成每请求统一加一。
- `app/domains/users/schemas.py`：display_name显式null可清除；department_id由provided标志区分未传与显式空值；role/status的None保持原语义。不改变请求/响应schema。
- `app/core/errors.py:38–47、52–75、96–101`：领域使用`ApplicationError`，`last_admin_conflict`的category为`conflict`，中央映射409。不能把存储/锁错误伪装成最后管理员业务冲突。

## 现有测试能证明什么

- `tests/test_internal_user_management.py::InternalUserManagementTests`仅两项：空库首次导入，以及顺序HTTP生命周期、最后管理员拒绝、token失效、审计脱敏。现有最后管理员断言是顺序操作，不能证明两个已鉴权请求的竞争安全。
- `tests/test_database_job_repository.py:1466–1507`现有内部用户仓储合同覆盖file、SQLite和fake MySQL；可作为新增内部接口后不破坏旧save/list/get/唯一性合同的定向基线。
- 同文件`_FakeMysqlDatabase`明确只记录SQL和连接边界，不模拟真实回滚或InnoDB锁；不得把其成功当作MySQL并发验收。
- `tests/test_document_job_result_persistence.py:753–818`已有spawn双进程竞争、事件/队列同步、子进程退出与锁释放的模式；新测试复用这些标准库做法，不新增并发测试平台。
- `tests/test_table_value_rollout_mysql.py:88–112`已有真实SQL执行后持锁、另一连接等待的受控钩子；`tests/test_document_job_list_query_v2_mysql.py:23–76`已有显式opt-in、loopback、随机新schema、MySQL8.4检查与只删除本次创建schema的资源边界。

## 未来最小验证，应由实施授权后执行

1. **原竞争**：恰有A/B两个active admin，两个请求都先完成有效鉴权；控制第一个请求在事务内暂停，第二个请求进入用户写路径后再释放。覆盖双降级、双禁用以及降级/禁用混合，断言一成功一`409 last_admin_conflict`、最终恰有一个active admin，且失败方没有账号/token/审计变更。不要用第二个请求在重新鉴权时被401挡回代替本问题的验收。
2. **顺序与不变合同**：最后一人仍拒绝、两个管理员允许单人合法退出、operator及仅显示名/部门修改不误伤；检查响应脱敏、原错误码、逐字段token_version、updated_at/updated_by、changed_fields及审计动作。直接复用现有生命周期测试，不重跑整份大型FastAPI回归。
3. **旧快照旁路**：依据存储研究确认的密码重置/自改密码/普通资料更新/创建/bootstrap写者，构造会覆盖新晋管理员的真实交错，断言它们在同一写session读取最新记录，不用只检查函数被调用。
4. **实际本地后端**：file用两个进程/独立仓储实例，SQLite用独立连接/进程；锁内校验失败、提交前异常及进程退出后可再次更新，不能遗留锁死或半写。同步点使用事件/队列，有界等待及清理，不以固定sleep反复撞竞态，不在锁内等待第二个参与者抵达同一屏障。
5. **MySQL**：fake仅检查首条锁定当前读、同连接读写、提交/回滚及关闭形状。真实8.4/InnoDB用独立连接及受控持锁竞争证明原问题与释放行为，显式使用RR隔离，不拿其他测试的RC结果替代。本次不连接数据库；未来使用专用loopback测试实例和随机新schema，不读`.env`或使用业务库，不为此操作生产。
6. **bootstrap恢复变化**：若采用新方案的整批提交，注入后续账号保存失败，断言DB整批rollback，file在replace前失败不留下半批；已有非空仓库不再导入。空库多启动竞争可以显式失败并回滚，不能宣称无错误自动恢复，也不新增自动重试。

具体未来命令、拟新增测试模块、真实MySQL未就绪的接受边界由`implement.md`列出。本记录没有执行上述测试，也没有运行应用、数据库或示例操作。
