# Schema S2 V4 真实 MySQL 8.4 硬门禁补跑清单

> **门禁状态**：`PENDING-HARD-GATE`（**上线前待执行硬门禁**）
> **关联提交**：`82f231b8`（Phase 1–3）、`d5e7176a`（Phase 4–5）、`eaa4a92a`（Trellis S2 归档与 Session 80）
> **硬性红线**：
> 1. **禁止在本机开发环境跑 MySQL 测试**：不得在本地开发机（本地 Docker Desktop、本地 Colima 或本地原生 MySQL）拉起或执行本清单；仅允许在**隔离的远端 Linux 测试节点 / 准生产测试主机**上拉起一次性隔离 MySQL 8.4 实例运行，且**严禁连接生产 MySQL 实例或任何既有业务库**。
> 2. **未通过禁切流**：未在真实 MySQL 8.4 实例上执行并全绿通过本清单前，**不得**开启 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true`，亦不得以 fake MySQL 或 `SkipTest` 替代真实引擎验证证据。

---

## 一、前置环境与安全约束

连接与隔离守卫由 `tests/test_document_job_list_query_v2_mysql.py` 的 `_connection_options()` / `_temporary_schema()` 强制校验，必须同时满足：

1. **真实引擎版本与镜像**：官方 **MySQL 8.4.x**（严格校验 `^8\.4\.\d+(?:[-.]|$)`，拒绝 MariaDB 或其他版本）；远端容器优先使用与 `docker/prod/docker-compose.yml` 一致的锁定镜像 `docker.io/library/mysql@sha256:c36050afdca850f23cef85703f84c7531a5ae155a11b5ee1c60acb09937c4084`。
2. **仅限执行机回环地址**：`MD2WORD_TEST_MYSQL_HOST` 仅接受 `127.0.0.1` 或 `::1`（在远端 Linux 节点直跑时指该节点自身回环；如经 SSH 端口转发，则指转发到本地端口的隧道入口）。
3. **禁止指定既有库**：**严禁设置 `MD2WORD_TEST_MYSQL_DATABASE`**；测试会为每个用例创建独立随机库 `md2word_query_test_<uuid>`（字符集 `utf8mb4` / `utf8mb4_unicode_ci`），并在 `finally` 中自动 `DROP DATABASE`。
4. **账号权限**：测试账号需具备 `CREATE DATABASE`、`DROP DATABASE` 及临时库内全量 DDL/DML 权限（一次性隔离测试容器可直接使用 `root`）。
5. **独立环境变量（不读取业务 `.env`）**：

| 环境变量 | 示例值 | 说明 |
| :--- | :--- | :--- |
| `MD2WORD_TEST_MYSQL` | `1` | 显式开启真实 MySQL 8.4 门禁，缺省自动跳过 |
| `MD2WORD_TEST_MYSQL_HOST` | `127.0.0.1` | 仅允许 loopback IP（对应远端隔离容器端口或 SSH 隧道入口） |
| `MD2WORD_TEST_MYSQL_PORT` | `13306` | 使用隔离高位端口，避免与宿主机 `3306` 或业务容器冲突 |
| `MD2WORD_TEST_MYSQL_USER` | `root` | 具备创建/销毁临时库权限 |
| `MD2WORD_TEST_MYSQL_PASSWORD` | `<test-mysql-password>` | 一次性临时测试口令（运行时自行替换，勿写入仓库） |

---

## 二、执行步骤（仅限远端隔离 Linux 测试节点，禁止本机运行 MySQL）

### 方式 A（推荐）：登录远端隔离 Linux 节点直接执行

所有命令均在目标远端 Linux 测试节点上执行，测试进程直接访问该节点自身的 `127.0.0.1:13306` 一次性隔离容器，无需额外网络转发。

#### 1. 在远端节点拉起一次性隔离 MySQL 8.4 容器（不挂载持久化卷）

```bash
export TEST_MYSQL_PW='<test-mysql-password>'
export TEST_MYSQL_IMAGE='docker.io/library/mysql@sha256:c36050afdca850f23cef85703f84c7531a5ae155a11b5ee1c60acb09937c4084'

docker run -d --rm \
  --name md2word-s2-v4-mysql84 \
  -p 127.0.0.1:13306:3306 \
  -e "MYSQL_ROOT_PASSWORD=${TEST_MYSQL_PW}" \
  "${TEST_MYSQL_IMAGE}" \
  mysqld --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci
```

#### 2. 等待远端隔离容器就绪

```bash
until docker exec -e "MYSQL_PWD=${TEST_MYSQL_PW}" md2word-s2-v4-mysql84 \
  mysqladmin ping -h 127.0.0.1 -uroot --silent; do
  sleep 2
done
```

#### 3. 在远端仓库根目录运行 V4 硬门禁测试集

```bash
unset MD2WORD_TEST_MYSQL_DATABASE
MD2WORD_TEST_MYSQL=1 \
MD2WORD_TEST_MYSQL_HOST=127.0.0.1 \
MD2WORD_TEST_MYSQL_PORT=13306 \
MD2WORD_TEST_MYSQL_USER=root \
MD2WORD_TEST_MYSQL_PASSWORD="${TEST_MYSQL_PW}" \
.venv/bin/python -m unittest -v \
  tests/test_schema_s2_mysql_explain_and_concurrency.py \
  tests/test_document_file_read_session_mysql.py
```

#### 4. 测试完成后立即销毁远端一次性容器

```bash
docker stop md2word-s2-v4-mysql84
unset TEST_MYSQL_PW TEST_MYSQL_IMAGE
```

### 方式 B（备选）：远端节点仅起隔离容器 + SSH 端口转发隧道

若远端节点仅运行 Docker 而不部署 Python 测试环境，可先在远端节点按方式 A 第 1–2 步拉起仅监听远端 `127.0.0.1:13306` 的一次性 MySQL 8.4 容器，再建立一次性 SSH 隧道执行测试（本机仍不安装或启动任何 MySQL 实例）：

```bash
# 1. 建立隔离端口转发隧道（将 <remote-test-host> 替换为实际已授权的远端测试机 SSH 别名）
ssh -M -S /tmp/md2word-s2-v4-ssh.sock -fNT \
  -L 127.0.0.1:13306:127.0.0.1:13306 \
  <remote-test-host>

# 2. 按方式 A 第 3 步执行 V4 硬门禁测试集（连接隧道 127.0.0.1:13306）
# ...

# 3. 务必关闭 SSH 隧道并销毁远端一次性容器，严禁遗留后台隧道或容器
ssh -S /tmp/md2word-s2-v4-ssh.sock -O exit <remote-test-host>
ssh <remote-test-host> 'docker stop md2word-s2-v4-mysql84'
```

---

## 三、逐项验收标准

### 1. 总体执行结果
- 进程退出码为 `0`，以下全部 **5 个测试方法**均报告 `ok`，且 **`skipped=0`、`failures=0`、`errors=0`**：
  - `tests/test_schema_s2_mysql_explain_and_concurrency.py`（3 项）
  - `tests/test_document_file_read_session_mysql.py`（2 项）
- 日志首部 `MySQL v2 专项环境` 确认运行在真实 `8.4.x` 实例且会话隔离级别为 `REPEATABLE-READ`。

### 2. 6 条无 `FORCE INDEX` 的 `EXPLAIN` 索引计划（`test_all_six_explain_plans_and_bin_ci_collation_isolation`）
在每表注入 400+ 高选择性噪声行并执行 `ANALYZE TABLE` 后，所有目标查询不得出现 `type=ALL`：

| 序号 | 对应热路径查询 | 期望 `type` | 期望 `key` | 期望 `Extra` |
| :--- | :--- | :--- | :--- | :--- |
| 1 | 单条发布保护查（`document_job_publication_protected_files`） | `ref` | `PRIMARY` | 含 `Using index` |
| 2 | 批量发布保护查（`IN` >= 2 ID） | `range` | `PRIMARY` | 含 `Using index` |
| 3 | `sum_active_document_file_bytes()` 活跃字节聚合 | `range` 或 `index` | `idx_document_files_status_size` | 含 `Using index` |
| 4 | `list_expired_document_file_candidates()` 已到期候选 | `range` | `idx_document_files_status_expires` | — |
| 5 | `find_shared_document_file_ids()` Step B 共享源批查 | `range` | `idx_document_jobs_source_file_id` | — |
| 6A | `list_active_or_unsettled_document_jobs()` 活跃任务段 | `range` | `idx_document_jobs_archived_status` | — |
| 6B | `list_active_or_unsettled_document_jobs()` 待结算取消段 | `ref` | `idx_document_jobs_cancel_settlement` | — |

### 3. 真实 `_bin` / `_ci` Collation 隔离（同上用例）
- `document_job_publication_protected_files`（`utf8mb4_bin`）与 `document_files`（默认 `_ci`）联动全程**无 MySQL 1267 collation 冲突**。
- 受保护 `"File_Bin_Case"` 不误判小写 `"file_bin_case"`；保留期汇总精确满足 `files_seen=506`、`already_deleted_files=400`、`files_with_expires_at=106`，且 `"file_bin_case"` 正常进入过期候选。

### 4. 多线程发布 / 保护 / 过期 / 删除并发门禁（`test_concurrent_publish_protection_expiration_and_deletion_no_deadlock`）
- 多线程并发执行同锁序发布双写与 `is_document_file_protected` / `list_protected_file_ids` / `find_shared_document_file_ids` / `mark_expired` / `reserve_document_file_deletion`：**零 InnoDB 死锁（1213）、零锁等待超时（1205）、零连接池自死锁**。
- 所有已提交发布文件终态满足 `is_document_file_protected == True`、`status == "uploaded"` 且 `deletion_claim is None`。

### 5. 端到端 v1 → v2 四阶段在线升级演练（`test_end_to_end_v1_to_v2_four_phase_rollout`）
- **Phase 1（`--schema-only`）**：`schema_migrations` 精确包含 `{"2026.12.05-v1", "2026.12.05-v2"}`（保留旧 `v1` 行、未写入 `backfill_verified`）。
- **Phase 2（Dual-Write）**：`JOBS_MYSQL_INDEXED_READS_V2_ENABLED=false` 时 API 与 Worker 均正常启动且双写生效；开关为 `true` 时 API（`initialize=True`）与 Worker（`initialize=False`）均被启动门禁拦截。
- **Phase 3（`--backfill-only` + `--check-only --verify-backfill`）**：在 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true` 的配置下执行脚本绝不自锁；三表回填归零且零漂移校验通过后，`schema_migrations` 精确为 `{"2026.12.05-v1", "2026.12.05-v2", "2026.12.05-v2:backfill_verified"}`。
- **Phase 4（Switch）**：开启读开关后 API 与 Worker 均正常启动，且新旧读路径在保护判断、活跃字节、保留期计划（`totals` 与 `candidates`）及活跃/待结算任务列表上 **100% 等价**。

### 6. 真实 RR 读取会话双模式（`tests/test_document_file_read_session_mysql.py`）
- `indexed_reads_v2_enabled=False` 与 `True` 两种模式下，同一物理连接的逐操作提交均可立即观察到外部连接提交的文件更新与发布保护映射。
- 旧模式下损坏 `protected_file_ids` JSON 抛出 `json.JSONDecodeError` 并回滚关闭连接；v2 模式下映射表 SQL 异常抛出 `pymysql.MySQLError` 并严格回滚后关闭连接。

---

## 四、补跑通过后的上线放行步骤

1. 将实际补跑结果（远端测试节点标识、MySQL `8.4.x` 精确版本号、执行时间、`5/5 OK, skipped=0` 摘要及临时容器/SSH 隧道已清理确认）回填至变更单或 `.trellis/workspace/777/journal-2.md`；若出现任意 `EXPLAIN` 偏离或并发异常，立即暂停切流，修复并重跑全绿后再放行。
2. 严格按 `.trellis/spec/backend/database-guidelines.md` 中 **Schema S2 四阶段在线升级 Runbook** 执行：
   1. **Phase 1（Expand）**：`scripts/ops/migrate_mysql_schema.py --schema-only --ddl-timeout 600`
   2. **Phase 2（Dual-Write）**：全量 API + Celery Worker 滚动升级至 S2 代码，保持 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=false`
   3. **Phase 3（Backfill & Verify）**：确认无旧 v1 实例在跑后，执行无偏移 `scripts/ops/migrate_mysql_schema.py --backfill-only` 与只读 `--check-only --verify-backfill`
   4. **Phase 4（Switch / Rollback）**：灰度开启 `JOBS_MYSQL_INDEXED_READS_V2_ENABLED=true`；如遇异常将开关置回 `false` 即可秒级回退旧读路径。
