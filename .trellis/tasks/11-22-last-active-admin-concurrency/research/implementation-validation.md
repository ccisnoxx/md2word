# D08-12 实施验证记录

## 授权与边界

2026-11-22 用户批准按设计实施，接受账号写入串行化和首次配置导入整批提交。保留 API、错误码和低级 save 兼容。仅做相关最小检查，真实 MySQL 使用本任务专用隔离环境；不操作生产、不提交、不推送。

## 初始检查点

实施前保存既有跟踪差异、index差异和270个相关/既有变更文件的字节副本至系统临时目录，仅用于范围复核和恢复定位。不重置、不暂存已有变更。此前文档审计记录不改写。

## 实际验证

### 已取得的离线证据

实现者执行的命令与完整范围见 [implementation.md](implementation.md)：

- 计划组合命令：`Ran 12 tests in 13.185s`，`OK (skipped=1)`，退出码0。真实 MySQL 类未 opt-in 的 skip 不是引擎验收。
- 随后新增 SQLite 唯一键失败回归单项：`Ran 1 test in 0.020s`，`OK`；已覆盖此前写回滚和边界释放，不重复未变检查。
- 六个业务 Python 文件编译、七个源/替身文件的定向 `git diff --check` 通过。根对同一候选及两份合同文档定向 diffcheck 也通过。
- 任务上下文 `task.py validate` 通过：implement/check 各6条，无警告。

### 隔离环境与真实 MySQL 验证

仅新建 `md2word-d08-12` Colima profile（2 CPU、3 GiB RAM、12 GiB数据盘），不启动任何旧profile，不激活为默认Docker context，不挂载项目目录。该daemon为Docker29.5.2，registry mirrors为空，相关HTTP/HTTPS代理未配置。

使用仓库 compose 固定的官方 image `docker.io/library/mysql@sha256:c36050afdca850f23cef85703f84c7531a5ae155a11b5ee1c60acb09937c4084`，平台 `linux/amd64`（aarch64 VM内仿真）。正常 Docker Hub pull 成功，未改 registry 或替换版本。MySQL只绑定loopback临时端口，数据在本任务容器tmpfs；随机生成一次性测试凭据，不写入仓库或打印，不读取`.env`或连接既有数据库。

通过临时进程环境显式设置 `MD2WORD_TEST_MYSQL=1` 和专用 `HOST/PORT/USER/PASSWORD`，执行实际入口：

```bash
.venv/bin/python -m unittest tests.test_internal_user_write_session_mysql.InternalUserWriteSessionMysqlTests
```

结果：`Ran 5 tests in 2.031s`，`OK`，退出码0，无skip。实际环境为 MySQL8.4.9 / InnoDB / `REPEATABLE-READ` / autocommit=0、Python3.11.15 / PyMySQL1.2.0；本地SQLite为3.53.1。此次不是仓库锁文件 CPython3.11.18/PyMySQL1.2.3 整栈验收。

- 三种已鉴权管理员竞争均一成功、一业务 `409 last_admin_conflict`，最终一名有效管理员，拒绝账号内容/版本不变。
- 四种密码/资料迟到写读取最新晋升后的账号，未回退管理员身份或版本。
- 八次实际观察 `performance_schema.data_lock_waits`：独立连接等待 `internal_users.PRIMARY RECORD`，没有用401或偶然死锁替代本次保护。
- 物理连接关闭、业务异常和真实唯一键失败后回滚，后继可写；配置后项失败整批回滚，随后重新导入成功。

### 资源清理与范围核对

真实测试只创建UUID新schema，清理检查剩余本任务schema为0。已移除本任务容器、tmpfs、一次性凭据、VM/profile、专用虚拟磁盘及Docker context；仅保留源码检查点与不含凭据的本地测试输出。默认Docker context仍为`default`，四个既有profile仍为Stopped，没有启动或修改其容器/数据。

实施检查点中本次范围外252项字节/缺失状态保持，index差异保持，未发现额外变更。原文档审计及更早任务记录未被本次实施改写。

### 接受范围

证据覆盖本机file双进程/SQLite独立连接及上述隔离MySQL组合，不覆盖生产部署、任意共享文件系统或机器掉电；没有运行全仓回归、构建或完整发布流程。实际启用仍需排空旧账号写请求并统一切换全部写实例；回退旧写者会重新打开D08-12。

## 最终独立复核

未参与调查/设计/实施的 `trellis-check` agent 按最后只读边界复核了全部本次候选、API/Spec delta及最终任务记录；未发现确证缺陷或新文档—代码不一致，没有修改业务候选。详见 [final-review.md](final-review.md)。复核复用已取得证据，没有重跑应用测试；定向diffcheck和复核记录单文件卫生通过。

根的22个本次源/测试/文档/任务文件卫生检查通过；随后新增的独立复核记录已由复核者单独检查通过。最终结论回填仅改变本记录和task notes，再对这两份文本做卫生核对。仓库没有适用的独立lint/typecheck入口，未新增工具或扩大验证。

实现和上述本地验收已完成，没有新增待用户裁决的问题。按当前“不提交、不推送”边界不归档任务或运行会话记账；任务状态保留in_progress，notes明确实际完成结果，后续提交/部署另行授权。
