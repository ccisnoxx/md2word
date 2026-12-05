# Schema S2 合并后待办与远端 MySQL 8.4（V4）硬门禁验证手册

> **门禁状态**：`PENDING-HARD-GATE`（**上线前待执行硬门禁**）
> **合并基线**：PR `#100`（合并提交 `9ad81a23`），关联 S2 提交 `82f231b8`（Phase 1–3）、`d5e7176a`（Phase 4–5）、`eaa4a92a`（Trellis S2 归档与 Session 80）
> **硬性红线**：
> 1. **禁止在本机开发环境跑 MySQL 测试**：不得在本地开发机（本地 Docker Desktop、本地 Colima 或本地原生 MySQL）拉起或执行本清单；仅允许在**隔离的远端 Linux 测试节点 / 准生产测试主机**上拉起一次性隔离 MySQL 8.4 实例运行，且**严禁连接生产 MySQL 实例或任何既有业务库**。
> 2. **未通过禁切流**：未在真实 MySQL 8.4 实例上执行并全绿通过本清单前，**不得**开启 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true`，亦不得以 fake MySQL 或 `SkipTest` 替代真实引擎验证证据。

---

## 一、合并后后续待办（按执行依赖顺序）

| 优先级 | 编号 | 待办事项 | 前置依赖 | 完成与退出条件 |
| :--- | :--- | :--- | :--- | :--- |
| **P0（上线前阻断）** | `TODO-01` | **远端补跑 Schema S2 V4 真实 MySQL 8.4 硬门禁** | 具备隔离远端 Linux 测试节点 | 按本文第二、三节执行，全部 **5/5 `ok` 且 `skipped=0`**，完成第五节证据模板回填并确认容器/隧道已清理。 |
| **P1（上线执行）** | `TODO-02` | **生产/准生产 Phase 1（Expand）纯 DDL 升级** | `TODO-01` 通过 | 执行 `scripts/ops/migrate_mysql_schema.py --schema-only --ddl-timeout 600`；核验 `schema_migrations` 同时保留 `2026.12.05-v1` 与 `2026.12.05-v2`，且无 `v2:backfill_verified`。 |
| **P1（上线执行）** | `TODO-03` | **生产/准生产 Phase 2（Dual-Write）滚动升级** | `TODO-02` 完成 | 全量 API 与 Celery Worker 升级至含 `9ad81a23` 版本，保持 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=false`，确认旧 v1 实例全部下线。 |
| **P1（上线执行）** | `TODO-04` | **生产/准生产 Phase 3（Backfill & Verify）三表回填与零漂移校验** | `TODO-03` 完成且零旧实例 | 大表可先用 `--backfill-only --max-batches <N>` 限流分段回填，最后必须执行一轮**无 `--after-*` 偏移**的 `--backfill-only` 与只读 `--check-only --verify-backfill` 退出码 `0` 解锁 `2026.12.05-v2:backfill_verified`。 |
| **P1（上线执行）** | `TODO-05` | **生产/准生产 Phase 4（Switch）灰度切读与观察** | `TODO-04` 通过 | 灰度开启 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true`，观察启动门禁、慢查询与接口延迟；如遇异常立即置回 `false` 秒级回退旧读路径（原列与 `payload` 完好无损）。 |
| **P1（同窗可选）** | `TODO-06` | **准生产运行时预检与多 Worker 可靠性冒烟** | `TODO-03` 完成 | 按 `docs/runbooks/backend.md` 运行 `scripts/ops/check_release.py --runtime-url ... --golden-sample-preflight`，并按需在真实 Redis + Celery 环境复验 Batch 1–3B 租约与停机恢复路径。 |
| **P2（非阻塞清理）** | `TODO-07` | **历史基线单测维护（`tests/test_fastapi_jobs_backend.py`）** | 无（独立于 S1/S2） | 单独开任务处理与 S1/S2 无关的 5 项既有失败（4 项 Cookie/CSRF 夹具 + 1 项旧 `dispatched_task_id` 断言）。 |

---

## 二、远端 MySQL 8.4 硬门禁环境与执行步骤

### 1. 环境与隔离红线

连接与隔离守卫由 `tests/test_document_job_list_query_v2_mysql.py` 的 `_connection_options()` / `_temporary_schema()` 强制校验：

1. **真实引擎版本与镜像**：官方 **MySQL 8.4.x**（严格校验 `^8\.4\.\d+(?:[-.]|$)`，拒绝 MariaDB）；远端容器使用与 `docker/prod/docker-compose.yml` 一致的锁定镜像 `docker.io/library/mysql@sha256:c36050afdca850f23cef85703f84c7531a5ae155a11b5ee1c60acb09937c4084`。
2. **仅限执行机回环地址**：`MD2WORD_TEST_MYSQL_HOST` 仅接受 `127.0.0.1` 或 `::1`（远端直跑指远端自身回环；SSH 转发指隧道本地监听端点）。
3. **禁止指定既有库**：**严禁设置 `MD2WORD_TEST_MYSQL_DATABASE`**；测试为每个用例创建独立随机库 `md2word_query_test_<uuid>`（`utf8mb4` / `utf8mb4_unicode_ci`）并在 `finally` 中自动 `DROP DATABASE`。
4. **账号权限**：测试账号需具备 `CREATE DATABASE`、`DROP DATABASE` 及临时库全量 DDL/DML 权限（一次性隔离容器使用 `root`）。
5. **独立环境变量（不读取业务 `.env`）**：

| 环境变量 | 示例值 | 说明 |
| :--- | :--- | :--- |
| `MD2WORD_TEST_MYSQL` | `1` | 显式开启真实 MySQL 8.4 门禁，缺省自动 `SkipTest` |
| `MD2WORD_TEST_MYSQL_HOST` | `127.0.0.1` | 仅允许 loopback IP |
| `MD2WORD_TEST_MYSQL_PORT` | `13306` | 隔离高位端口，避免与宿主机 `3306` 或业务容器冲突 |
| `MD2WORD_TEST_MYSQL_USER` | `root` | 具备建/删临时库权限 |
| `MD2WORD_TEST_MYSQL_PASSWORD` | `<test-mysql-password>` | 一次性临时测试口令（运行时自行替换，严禁写入仓库） |

### 2. 方式 A（推荐）：登录远端隔离 Linux 节点直接执行

全部命令均在目标远端 Linux 测试节点执行，测试进程直接访问该节点自身的 `127.0.0.1:13306` 一次性隔离容器：

```bash
# 1) 在远端节点拉起一次性隔离 MySQL 8.4 容器（不挂载持久化卷）
export TEST_MYSQL_PW='<test-mysql-password>'
export TEST_MYSQL_IMAGE='docker.io/library/mysql@sha256:c36050afdca850f23cef85703f84c7531a5ae155a11b5ee1c60acb09937c4084'

docker run -d --rm \
  --name md2word-s2-v4-mysql84 \
  -p 127.0.0.1:13306:3306 \
  -e "MYSQL_ROOT_PASSWORD=${TEST_MYSQL_PW}" \
  "${TEST_MYSQL_IMAGE}" \
  mysqld --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci

# 2) 等待远端隔离容器就绪
until docker exec -e "MYSQL_PWD=${TEST_MYSQL_PW}" md2word-s2-v4-mysql84 \
  mysqladmin ping -h 127.0.0.1 -uroot --silent; do
  sleep 2
done

# 3) 在远端仓库根目录运行 V4 硬门禁测试集
unset MD2WORD_TEST_MYSQL_DATABASE
MD2WORD_TEST_MYSQL=1 \
MD2WORD_TEST_MYSQL_HOST=127.0.0.1 \
MD2WORD_TEST_MYSQL_PORT=13306 \
MD2WORD_TEST_MYSQL_USER=root \
MD2WORD_TEST_MYSQL_PASSWORD="${TEST_MYSQL_PW}" \
.venv/bin/python -m unittest -v \
  tests/test_schema_s2_mysql_explain_and_concurrency.py \
  tests/test_document_file_read_session_mysql.py

# 4) 测试完成后立即销毁远端一次性容器并清理环境变量
docker stop md2word-s2-v4-mysql84
docker ps -a --filter 'name=md2word-s2-v4-mysql84'
unset TEST_MYSQL_PW TEST_MYSQL_IMAGE
```

### 3. 方式 B（备选）：远端节点仅起隔离容器 + SSH 端口转发隧道

若远端节点仅部署 Docker 而未部署 Python 测试环境，先在远端节点按方式 A 第 1–2 步启动仅监听远端 `127.0.0.1:13306` 的一次性容器，再通过一次性 SSH 隧道执行（本机仍不安装或启动任何 MySQL 实例）：

```bash
# 1) 建立隔离端口转发隧道（<remote-test-host> 替换为已授权的远端测试机 SSH 别名）
ssh -M -S /tmp/md2word-s2-v4-ssh.sock -fNT \
  -L 127.0.0.1:13306:127.0.0.1:13306 \
  <remote-test-host>

# 2) 按方式 A 第 3 步运行 V4 硬门禁测试集（通过隧道访问远端隔离容器 127.0.0.1:13306）
# ...

# 3) 务必关闭 SSH 隧道并销毁远端一次性容器，严禁遗留后台隧道或容器
ssh -S /tmp/md2word-s2-v4-ssh.sock -O exit <remote-test-host>
ssh <remote-test-host> "docker stop md2word-s2-v4-mysql84 && docker ps -a --filter 'name=md2word-s2-v4-mysql84'"
```

---

## 三、V4 硬门禁逐项验收清单

执行完成后，须逐项核对以下检查点（全部打勾方可视为通过）：

### 1. 执行完整性
- [ ] 测试命令退出码为 `0`，全部 **5 个用例**显示 `ok` 且 **`skipped=0`、`failures=0`、`errors=0`**。
- [ ] 输出首部 `MySQL v2 专项环境` 证实目标版本为官方 `8.4.x`（非 MariaDB），会话隔离级别为 `REPEATABLE-READ`。
- [ ] 确认本次测试完全在隔离远端 MySQL 8.4 容器上运行，未触碰本机环境及生产实例。

### 2. 6 条无 `FORCE INDEX` 的 `EXPLAIN` 索引计划（`test_all_six_explain_plans_and_bin_ci_collation_isolation`）
高选择性噪声行 + `ANALYZE TABLE` 后，所有计划均无 `type=ALL`：

| 验收项 | 序号 | 对应热路径查询 | 期望 `type` | 期望 `key` | 期望 `Extra` |
| :---: | :---: | :--- | :--- | :--- | :--- |
| [ ] | 1 | 单条发布保护查（`document_job_publication_protected_files`） | `ref` | `PRIMARY` | 含 `Using index` |
| [ ] | 2 | 批量发布保护查（`IN` >= 2 ID） | `range` | `PRIMARY` | 含 `Using index` |
| [ ] | 3 | `sum_active_document_file_bytes()` 活跃字节聚合 | `range` 或 `index` | `idx_document_files_status_size` | 含 `Using index` |
| [ ] | 4 | `list_expired_document_file_candidates()` 已到期候选 | `range` | `idx_document_files_status_expires` | — |
| [ ] | 5 | `find_shared_document_file_ids()` Step B 共享源批查 | `range` | `idx_document_jobs_source_file_id` | — |
| [ ] | 6A | `list_active_or_unsettled_document_jobs()` 活跃任务段 | `range` | `idx_document_jobs_archived_status` | — |
| [ ] | 6B | `list_active_or_unsettled_document_jobs()` 待结算取消段 | `ref` | `idx_document_jobs_cancel_settlement` | — |

### 3. Collation、并发、四阶段演练与读取会话
- [ ] **真实 `_bin` / `_ci` 隔离**：`document_job_publication_protected_files`（`utf8mb4_bin`）与 `document_files`（`_ci`）联动全程零 MySQL `1267` 错误；受保护 `"File_Bin_Case"` 不误判小写 `"file_bin_case"`，保留期汇总精确满足 `files_seen=506`、`already_deleted_files=400`、`files_with_expires_at=106`。
- [ ] **多线程并发无死锁**（`test_concurrent_publish_protection_expiration_and_deletion_no_deadlock`）：发布双写与保护/共享/过期/删除预留并发执行零死锁（`1213`）、零锁等待超时（`1205`）、零连接池自死锁；已发布文件终态满足 `is_document_file_protected == True`、`status == "uploaded"`、`deletion_claim is None`。
- [ ] **端到端 v1 → v2 四阶段演练**（`test_end_to_end_v1_to_v2_four_phase_rollout`）：
  - [ ] Phase 1 `--schema-only` 后 `schema_migrations` 精确为 `{"2026.12.05-v1", "2026.12.05-v2"}`（保留 `v1`，无 `backfill_verified`）；
  - [ ] Phase 2 Dual-Write 下开关关闭时 API/Worker 放行，开关开启时 API 与 Worker 均被门禁阻断；
  - [ ] Phase 3 在开关开启配置下执行 `--backfill-only` 不自锁，解锁 `2026.12.05-v2:backfill_verified` 且 `--check-only --verify-backfill` 通过；
  - [ ] Phase 4 开启读开关后新旧读路径全部查询结果 100% 等价。
- [ ] **真实 RR 读取会话双模式**（`tests/test_document_file_read_session_mysql.py`）：`indexed_reads_v2_enabled=False/True` 下逐操作提交立即可见外部提交；旧模式坏 JSON 回滚关闭，v2 模式映射表 SQL 异常触发 `pymysql.MySQLError` 并严格回滚关闭。
- [ ] **环境清理核验**：一次性容器 `md2word-s2-v4-mysql84` 已销毁、`docker ps -a` 无残留；如使用方式 B，SSH 隧道已关闭且控制 socket 已退出。

---

## 四、补跑通过后的生产放行路径

1. 完成第五节证据模板填写并归档至变更单或 `.trellis/workspace/777/journal-2.md`（若任一项失败或 `EXPLAIN` 偏离，暂停切流并先修复复跑）。
2. 严格按 `.trellis/spec/backend/database-guidelines.md` 中 **Schema S2 四阶段在线升级 Runbook** 顺序执行 `TODO-02` → `TODO-03` → `TODO-04` → `TODO-05`。

---

## 五、远端验证证据回填模板

> **脱敏要求**：填写并入库前严禁包含真实数据库口令、SSH 私钥/公网/RFC1918 私网 IP、本机个人目录绝对路径或未脱敏业务 `payload`。

```markdown
### Schema S2 V4 真实 MySQL 8.4 硬门禁验证记录

- **执行时间（UTC+8）**：YYYY-MM-DD HH:MM
- **执行人**：<name>
- **代码提交（HEAD）**：<commit-sha>
- **远端隔离节点标识**：<remote-test-node-label>（非本机开发机、非生产实例）
- **执行方式**：[ ] 方式 A（远端直跑） / [ ] 方式 B（远端隔离容器 + SSH 隧道）
- **MySQL 镜像摘要**：`docker.io/library/mysql@sha256:c36050afdca850f23cef85703f84c7531a5ae155a11b5ee1c60acb09937c4084`
- **实测 MySQL 版本与隔离级别**：`version=<8.4.x>`, `collation=<utf8mb4_unicode_ci>`, `isolation=REPEATABLE-READ`

#### 1. 测试执行摘要

- **命令**：`.venv/bin/python -m unittest -v tests/test_schema_s2_mysql_explain_and_concurrency.py tests/test_document_file_read_session_mysql.py`
- **结果**：`Ran 5 tests in <X.XXX>s` / `OK` / `skipped=0` / 退出码 `0`

| 测试用例 | 结果 | 备注 |
| :--- | :--- | :--- |
| `test_all_six_explain_plans_and_bin_ci_collation_isolation` | [ ] PASS / [ ] FAIL | 6 条 EXPLAIN 与 `_bin`/`_ci` 核对 |
| `test_concurrent_publish_protection_expiration_and_deletion_no_deadlock` | [ ] PASS / [ ] FAIL | 多线程并发零死锁/零超时 |
| `test_end_to_end_v1_to_v2_four_phase_rollout` | [ ] PASS / [ ] FAIL | Phase 1–4 门禁、无自锁回填与双模式等价 |
| `test_each_read_starts_new_snapshot_after_external_writer_commit` | [ ] PASS / [ ] FAIL | RR 逐操作外部提交可见（v2 关/开） |
| `test_corrupt_file_commits_but_protection_parse_error_rolls_back` | [ ] PASS / [ ] FAIL | 旧模式坏 JSON 与 v2 映射表 SQL 异常回滚 |

#### 2. 6 条 EXPLAIN 实测核验（可选摘录）

| 序号 | 实测 `type` | 实测 `key` | 实测 `Extra` | 是否达标 |
| :---: | :--- | :--- | :--- | :---: |
| 1 | `ref` | `PRIMARY` | `Using index` | [ ] |
| 2 | `range` | `PRIMARY` | `Using index` | [ ] |
| 3 | `range` / `index` | `idx_document_files_status_size` | `Using index` | [ ] |
| 4 | `range` | `idx_document_files_status_expires` | — | [ ] |
| 5 | `range` | `idx_document_jobs_source_file_id` | — | [ ] |
| 6A | `range` | `idx_document_jobs_archived_status` | — | [ ] |
| 6B | `ref` | `idx_document_jobs_cancel_settlement` | — | [ ] |

#### 3. 清理与放行结论

- [ ] 随机临时 schema 已在测试 `finally` 自动 `DROP DATABASE`
- [ ] 远端一次性容器 `md2word-s2-v4-mysql84` 已 `docker stop` 并确认 `docker ps -a` 无残留
- [ ] （方式 B 适用）SSH 转发隧道已 `-O exit` 关闭且无残留进程
- **放行结论**：[ ] **允许按四阶段 Runbook 推进 S2 上线** / [ ] **阻断（附故障与修复跟踪）**
```
