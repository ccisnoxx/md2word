# D08-12 实现与离线验证记录

## 已落地的边界

- `app/domains/users/repository.py`：原五个读写操作保留，新增集合写会话协议。低级 `save_internal_user(record)` 仍可直接调用，不附加最后管理员规则或新的调用前置条件。
- `app/infrastructure/persistence/file/internal_users.py`：稳定 `internal_users.lock` 从首次读取持有至一次 JSON replace；会话缓冲多次保存，提交前异常丢弃局部集合，不在线删除锁文件。
- `app/infrastructure/persistence/sqlite/internal_users.py`：独立短连接在首次读取前 `BEGIN IMMEDIATE`；绑定 writer 的读/查重/upsert 共用该连接和提交/回滚。
- `app/infrastructure/persistence/mysql/internal_users.py`：第一条账号查询为全 PRIMARY 的 `FOR UPDATE` 当前读并完整消费；后续读/insert/update 绑定同一事务，不在锁前建立旧 RR 快照。
- `app/domains/users/service.py`：创建、字段更新、重置密码、自改密码均在会话内获取最新记录；原错误顺序、provided 字段、逐字段 token_version、无变化不保存与审计结果保持。
- `app/services/auth/service.py`：配置 IO/解析后在锁内重新判空，首次导入整批提交。登录、Bearer 验证继续只读。
- `tests/test_database_job_repository.py`：只补充全 PRIMARY 锁定读的 fake SQL 分支，不声称 fake 具备真实事务或锁。
- 两个新增专项测试模块覆盖本次竞争、旧快照旁路、兼容与失败恢复；没有新增 DDL、数据格式、依赖、公开 schema 或生产配置。

## 实际执行的最小检查

### 离线组合（真实 MySQL 未 opt-in）

```bash
.venv/bin/python -m unittest \
  tests.test_internal_user_write_session \
  tests.test_internal_user_write_session_mysql \
  tests.test_internal_user_management \
  tests.test_database_job_repository.PersistenceAdapterTests.test_internal_user_repository_contract_matches_all_backends
```

结果：`Ran 12 tests in 13.185s`，`OK (skipped=1)`，退出码 0。跳过的是尚未显式启用的真实 MySQL 类；不是 MySQL 通过证据。实际通过的十二项包括真实 file/SQLite 进程竞争、HTTP 竞争、四写者两种顺序、异常/子进程退出、bootstrap、字段合同、两项 fake SQL 形状、原生命周期及直接 save 合同。

随后补充实际 SQLite 唯一键存储失败，执行：

```bash
.venv/bin/python -m unittest tests.test_internal_user_write_session.InternalUserWriteSessionTests.test_sqlite_storage_error_rolls_back_prior_writes_and_releases_lock
```

结果：`Ran 1 test in 0.020s`、`OK`，退出码 0。验证同事务先前写回滚及后续可写；未重复已取得的未变检查。

实现时还对六个业务 Python 文件执行一次 `py_compile`，并执行本次七个跟踪改动文件的 `git diff --check`；均退出码 0。引用枚举显示五处生产保存都位于写会话内，没有新增锁外账号写入。

观察到现有 Starlette/httpx 及 HTTP 状态常量弃用警告，未涉及本次断言，不为此扩大依赖升级或修复范围。

### 实际本机版本

Python 3.11.15、SQLite 3.53.1、PyMySQL 1.2.0；不能将此记录说成锁文件 CPython 3.11.18/PyMySQL 1.2.3 的验证。file 证据来自本机临时目录与真实跨进程 flock，不覆盖任意共享文件系统或机器掉电。

## 真实 MySQL 专项交接

入口为 `tests.test_internal_user_write_session_mysql.InternalUserWriteSessionMysqlTests`，仅接受显式 opt-in、loopback 和独立测试连接参数；UUID 新库只使用维护源用户表 DDL，只有 CREATE 成功后才能 DROP 本次库。该模块不读取 `.env`，不允许指定既有数据库。

实现者未连接数据库；主会话随后已在专用隔离 MySQL8.4.9 执行真实类，五项通过，环境、结果与清理见 [implementation-validation.md](implementation-validation.md)。测试包括三种管理员竞争、四种迟到密码/资料写、真实等待图、物理连接关闭、真实唯一键失败及首次导入整批回滚。`performance_schema.data_lock_waits` 确认独立连接等待 `internal_users.PRIMARY RECORD`；普通两管理员竞争必须业务 `409 last_admin_conflict`，不是依赖死锁维持不变量。

## 文本与范围

新增/实质修改模块、类及方法的相关 docstring/必要注释已使用中文；移除原机械 File/Purpose 标头。没有修改未触及旧代码的注释，也没有新日志或生产输出。新增开发者可见错误使用中文，协议字段、标识符、错误码和 SQL 保持原形式。

没有提交、推送、归档、会话记账或生产操作。上线仍需排空旧账号写者并统一切换；回退旧写者会重新打开本竞争窗口，不能仅凭数据可读宣称安全回退。
