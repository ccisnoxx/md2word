---
doc_type: deploy-guide
slug: hostdzire-dmit-md2word
component: pdf-to-word-backend
status: current
summary: md2word 在 dmit + WireGuard + hostdzire 结构下的实际部署和线上验证记录。
tags: [deploy, nginx, docker, wireguard, hostdzire, dmit]
last_reviewed: 2026-11-09
doc_status: active
last_verified_commit: null
owner: null
verification_scope: >-
  仅核对仓库 Compose 与分层 override 记录的适用边界及维护入口；2026-11-06/09 线上观察保留为原记录，本次未读取线上配置或复核部署结果。 依据与内容身份：.trellis/tasks/archive/2026-11/11-10-documentation-evidence-governance/research/b1-implementation.md。
---

# md2word 线上部署记录

本文继续维护部署入口，并保留带日期的线上观察。2026-11-06 分层 override、2026-11-09 上线及验证结果均为原记录，本次仅核对仓库配置与文字边界，未登录主机或复核当前生效设置。部署时先读取实际 Compose 文件清单、镜像和配置来源；镜像输入按 [P0 部署说明](./p0-docker-deployment.md#依赖锁与构建输入)，既有生产切换按下文[分层 override 上线](#分层-override-上线当前生产方式)。

## 拓扑

- `dmit`：公网入口，`nginx stream` 按 `80` 和 `443 SNI` 把流量透传到 `hostdzire`
- `hostdzire`：项目实际部署机，跑 `docker compose`、本机 `nginx`、MySQL、Redis
- `WireGuard`：`dmit=10.0.0.1`，`hostdzire=10.0.0.2`

当前 `dmit` 的 `nginx` 已经把绝大多数域名默认透传到 `10.0.0.2:443`，HTTP `80` 也默认透传到 `10.0.0.2:80`。因此这个项目上线时通常不需要改 `dmit`，只需要在 `hostdzire` 新增站点。

## 本次约定

- API 域名：`md2word.962850.xyz`
- Release 根目录：`/root/md2word-releases`
- 当前普通上线目录：`/root/md2word-releases/<short-sha>`
- Compose 文件：`/root/md2word-releases/<short-sha>/docker/prod/docker-compose.yml`
- 运行环境变量：`/root/md2word-releases/<short-sha>/.env`
- 内部账号 JSON：`/root/md2word-releases/<short-sha>/deploy/auth_internal_users.json`
- Docker Compose 项目名：`md2word-p0`
- Docker API 回源端口：`127.0.0.1:18000`
- 宿主机 nginx 站点文件：`/etc/nginx/sites-enabled/md2word-api.962850.xyz.conf`（历史文件名；实际 `server_name` 是 `md2word.962850.xyz`）
- MinerU 回调基础地址：`https://md2word.962850.xyz/api/v1/mineru-callbacks/result`

`md2word-api.962850.xyz` 是早期错误域名，不作为线上入口使用。当前公开入口、CORS origin 和 MinerU callback URL 都应使用 `md2word.962850.xyz`。

`/root/md2word` 是历史工作树，可能包含早期 rsync 或人工操作留下的本地修改；普通上线不要把它作为默认 `git pull` 目标，也不要为了上线直接在该目录执行 `git reset --hard`。当前实际发布路径以 `/root/md2word-releases/<short-sha>` 为准，每个 release 从 GitHub archive 导出运行包，复用上一版 release 的 `.env` 和内部账号 JSON。release 目录不保留 `.git`，也不包含 `.idea`、`.codex`、`.agents`、`.trellis`、`.run` 等开发目录。

## 标准迭代流程

后续代码和文档迭代遵循 [线上优先验证流程](online-first-validation-workflow.md)：

1. 在本地完成代码或文档改写，跑不依赖真实服务的检查并提交。
2. 推送 `main` 到 GitHub，确认 `git ls-remote origin refs/heads/main` 返回目标 commit。
3. 用私密 VPS 登录信息 SSH 到 `hostdzire`；不要把 `${DEVELOPER_HOME}/work_file/bak_file/VPS.txt` 的内容写入仓库、任务记录或对话。
4. 在 `hostdzire` 新建 `${RELEASE_DIR}`，从 GitHub bare 源缓存 fetch 目标 commit，再用 `git archive` 导出运行包；按 [依赖锁与构建输入](./p0-docker-deployment.md#依赖锁与构建输入) 的来源记录核对 57 个运行 wheel 的文件名、平台与 SHA-256，补齐 `${RELEASE_DIR}/requirements/wheels/`，不含 pip 工具。
5. 从当前运行 release 复制 `.env` 和 `deploy/auth_internal_users.json`，更新非敏感的 `APP_VERSION` / `DEPLOYMENT_ID`，并为本次产物设置独立的版本化 `MD2WORD_IMAGE`。
6. 在新 release 内执行 Docker Compose `build api`，再 `up -d --no-build`；API/Worker 共用该产物并核对实际 image ID，随后检查 API、Worker、MySQL、Redis/Celery。
7. 先跑 `/health/ready` 和 `check_release.py --runtime-url`，再按需求决定是否跑 Golden Sample 预检和真实 4 样本回归。

普通代码更新只动 `hostdzire`。只有域名、证书、WireGuard 或前置转发异常时才排查 `dmit`。

> **编排收敛说明（2026-12-05 核实）**：自 PR #97（`657d66fc`）上线起，`hostdzire` 已退役此前 12 层历史 `compose.override.yaml` 与 `/root/md2word/docker-compose.p0.yml` 分叉启动方式，收敛为新 release 目录下的 `docker/prod/docker-compose.yml` 叠加单份 `hostdzire.override.yml`（显式 `external: true` 绑定存量 `md2word-p0_md2word-{var,redis,mysql}` 卷与 `md2word-p0_default` 网络、保留 MySQL 低内存参数及 `a1088a3` 历史模板只读绑定）。下节“分层 override 上线”保留作历史回滚参考。

> **2026-11-06 历史记录**：彼时生产 api/worker 并非由仓库 `docker/prod/docker-compose.yml` 启动，而是由一个冻结的基础 compose 叠加多层 override 运行，MySQL/Redis 来自另一份历史 compose。直接在新 release 内执行下文 `build`/`up -d --no-build` 会丢失 override 中的环境变量与模板绑定挂载，并连带重建 MySQL/Redis。

## 分层 override 上线（当前生产方式）

现状（只记录结构，不记录变量值）：

- api/worker：Compose 项目 `md2word-p0`，工作目录 `/root/md2word-releases/template-compat-c1f7e8a1468f-20261029`。基础文件为该目录的 `compose.yaml`（`env_file: ./.env`、`127.0.0.1:18000`、外部 volume `md2word-p0_md2word-var`、外部网络 `md2word-p0_default`、账号 JSON 与 `a1088a3` release 中 `datasheet_template.docx/.yaml` 的只读绑定挂载），之后按顺序叠加各次上线的 `compose.override.yaml`；每层 override 只替换 api/worker 的 `image` 以及 `APP_VERSION`/`DEPLOYMENT_ID`。
- mysql/redis：同一项目名，但来自 `/root/md2word/docker-compose.p0.yml`；上线时不得重建。
- 每次上线把完整 `-f` 文件清单写入新 release 的 `compose-files.txt`，下一次上线以最近一次成功 release 的清单为基础。

包含 API 启动初始化的新版本按以下顺序发布：

1. 按“快速上线命令骨架”导出 release、补齐并核对 57 个 wheel（可从上一个 release 的 `requirements/wheels/` 复制后重新对锁核对哈希），用 `docker/prod/Dockerfile` 构建版本化镜像，并用 `--network none --read-only` 的临时容器做 `pip check` 与 `import app.main, app.workers.celery_app` 冒烟。
2. 在新 release 写一层 override，更新镜像与发布标识：

```yaml
services:
  api:
    image: md2word-p0:<short-sha>-<release-id>
    environment:
      APP_VERSION: <short-sha>
      DEPLOYMENT_ID: hostdzire-<release-id>-<short-sha>
  worker:
    image: md2word-p0:<short-sha>-<release-id>
    environment:
      APP_VERSION: <short-sha>
      DEPLOYMENT_ID: hostdzire-<release-id>-<short-sha>
```

3. 在基础工作目录下使用“上一次成功清单 + 新 override”。核对实际生效的 API 命令使用 `app.main:create_app --factory`。基础 Compose 若覆盖镜像 CMD，应在本次 override 更新启动入口并保留原监听、代理参数。待在途任务完成后停止旧 Worker，先只更新 API。

```bash
cd /root/md2word-releases/template-compat-c1f7e8a1468f-20261029
BASE="$(cat "${PREVIOUS_RELEASE_DIR:?}/compose-files.txt")"   # 首次按现状清单手工组装
FILES="${BASE} -f ${RELEASE_DIR}/compose.override.yaml"
echo "${FILES}" > "${RELEASE_DIR}/compose-files.txt"
docker compose -p md2word-p0 ${FILES} config --quiet &&
  docker compose -p md2word-p0 ${FILES} stop worker &&
  docker compose -p md2word-p0 ${FILES} up -d --no-deps --no-build api
```

4. 核对新 API 容器的 `.Image` 和本次发布镜像一致。`--no-deps` 跳过 Compose 的依赖等待，以下命令显式等待 API 完成初始化。探针失败时保持 Worker 停止，检查 API 日志并按回滚步骤处理。

```bash
curl -fsS --connect-timeout 3 --max-time 5 --retry 30 --retry-delay 2 \
  --retry-connrefused --retry-max-time 120 http://127.0.0.1:18000/api/v1/health/live &&
  docker compose -p md2word-p0 ${FILES} up -d --no-deps --no-build worker
```

5. 核对 `/health/ready` 的部署标识与业务门禁、公网入口、api/worker 共用的 `.Image`、启动日志和 Celery ready 状态。任一项失败立即回滚。
6. 回滚使用上一次成功清单和本机保留的上一版镜像，按停止 Worker、恢复 API 并等待 `/api/v1/health/live` 成功、恢复同镜像 Worker 的顺序操作。

### 仅改运行配置（不发新镜像）

只调整 `.env` 中的运行配置、代码与镜像不变时，不新建 release 目录，也不新增 override 层：

1. api/worker 的 `env_file` 均指向基础工作目录的 `./.env`（`/root/md2word-releases/template-compat-c1f7e8a1468f-20261029/.env`）；先只读核对目标键在 `.env`、容器 `printenv` 及全部 `-f` 文件中的实际来源，确认没有 override 覆盖。
2. 备份为 `.env.bak-<UTC 时间>-<用途>`，用精确匹配的 `sed` 只替换目标行；不打印其他配置。
3. 以最近一次成功 release 的 `compose-files.txt` 执行 `config --quiet`，再按配置实际影响的服务执行 `up -d --no-deps --no-build --force-recreate <服务>`。两者都需重建时，按上面的顺序等待新 API 健康后再重建 Worker。镜像 ID 应保持不变且与另一服务一致。`compose-files.txt` 不变，下一次上线仍以该清单为基础。
4. 回滚：恢复备份 `.env`，用同一清单重建同一服务。

已知陷阱：模板 `default@2` 在库中登记于受管目录 `var/config/templates/default/v2/`，内容与绑定挂载的 seed 相同；早于 PR #28 的 11-01 后版本会在启动时误判 seed 冲突并全部返回 500（2026-11-06 首次部署 cc6d4dc 时触发并已回滚）。

## 快速上线命令骨架

本节命令里的 `<hostdzire-ssh>` 是本机根据私密 VPS 文件临时组装的 SSH 目标，不要把真实地址、密钥或端口写入仓库。

### Codex SSH profile 约定

本机私密文件 `${DEVELOPER_HOME}/work_file/bak_file/VPS.txt` 使用 `CODEX_SSH_PROFILE` 块保存 SSH 信息，避免 Codex 依赖“hostdzire 标签附近 N 行”这种不稳定截断解析。仓库文档只记录格式，不记录真实值。

```text
--- CODEX_SSH_PROFILE_BEGIN ---
name: hostdzire
role: md2word-runtime
host: <private-host-or-ip>
port: <private-port>
user: <private-user>
md2word_release_root: /root/md2word-releases
md2word_current_api_container: md2word-p0-api-1
md2word_current_worker_container: md2word-p0-worker-1
md2word_compose_project: md2word-p0
md2word_internal_api_base_url: http://127.0.0.1:18000
codex_probe: test -d /root/md2word-releases && docker inspect md2word-p0-api-1 >/dev/null 2>&1
private_key: |
  -----BEGIN ... PRIVATE KEY-----
  <private-key-body>
  -----END ... PRIVATE KEY-----
--- CODEX_SSH_PROFILE_END ---
```

Codex/自动化脚本应按以下规则连接：

- 只解析 `--- CODEX_SSH_PROFILE_BEGIN ---` 到 `--- CODEX_SSH_PROFILE_END ---` 之间的块，按 `name: hostdzire` 精确选择 profile。
- 不再按标签前后固定字符数截断；私钥必须从 `private_key: |` 读取到完整 `-----END ... PRIVATE KEY-----`。
- 把私钥写入 `/private/tmp` 下的临时文件并 `chmod 600`，命令结束后删除。
- 远端 probe 或部署脚本通过 `ssh ... bash -s` 的 stdin 传入，避免 `bash -lc <long command>` 因 Go template、管道或引号被拆坏。
- 先执行 `codex_probe`，确认这是 md2word 的 hostdzire runtime，再执行 release 创建、build/up 和 preflight。

本地：

```bash
git status --short --branch
git push origin main
git ls-remote origin refs/heads/main
```

注意：`.gitattributes` 里的 `export-ignore` 规则必须已经随目标 commit 提交并推送到 GitHub，hostdzire 对该目标 commit 执行 `git archive` 时才会排除 `.git`、`.idea`、`.codex`、`.agents`、`.trellis`、`.run` 等开发目录。如果目标 commit 早于这次规则变更，导出的 release 包仍可能包含这些已被 Git 跟踪的开发文件。

hostdzire：

```bash
set -euo pipefail

FULL_SHA="<target-full-sha>"
SHORT_SHA="${FULL_SHA:0:7}"
RELEASE_DIR="/root/md2word-releases/${SHORT_SHA}"
SOURCE_REPO="/root/md2word-release-source.git"
REPO_URL="git@github.com:ccisnoxx/md2word.git"

CURRENT_ENV="$(docker inspect md2word-p0-api-1 \
  --format '{{ index .Config.Labels "com.docker.compose.project.environment_file" }}')"
CURRENT_RELEASE="$(dirname "${CURRENT_ENV}")"

if [ -e "${RELEASE_DIR}" ]; then
  echo "release dir already exists: ${RELEASE_DIR}" >&2
  exit 1
fi
if [ ! -d "${SOURCE_REPO}" ]; then
  git clone --bare "${REPO_URL}" "${SOURCE_REPO}"
fi
git --git-dir="${SOURCE_REPO}" fetch --prune --tags origin \
  "+refs/heads/main:refs/heads/main"
git --git-dir="${SOURCE_REPO}" cat-file -e "${FULL_SHA}^{commit}"
mkdir -p "${RELEASE_DIR}"
git --git-dir="${SOURCE_REPO}" archive --format=tar "${FULL_SHA}" | \
  tar --no-same-owner -x -C "${RELEASE_DIR}"
for path in .git .idea .codex .agents .trellis .run; do
  test ! -e "${RELEASE_DIR}/${path}"
done

cp "${CURRENT_RELEASE}/.env" "${RELEASE_DIR}/.env"
cp "${CURRENT_RELEASE}/deploy/auth_internal_users.json" \
  "${RELEASE_DIR}/deploy/auth_internal_users.json"

RELEASE_ID="$(date -u +%Y%m%dT%H%M%SZ)"
sed -i "s/^APP_VERSION=.*/APP_VERSION=${SHORT_SHA}/" "${RELEASE_DIR}/.env"
sed -i "s/^DEPLOYMENT_ID=.*/DEPLOYMENT_ID=hostdzire-${RELEASE_ID}-${SHORT_SHA}/" \
  "${RELEASE_DIR}/.env"

cd "${RELEASE_DIR}"
# 先按来源记录准备并核对 57 个运行 wheel；Git archive 不包含这些制品。
test -d "${RELEASE_DIR}/requirements/wheels"
export MD2WORD_IMAGE="md2word-p0:${SHORT_SHA}-${RELEASE_ID}"
docker compose --env-file .env -f docker/prod/docker-compose.yml build api
docker compose --env-file .env -f docker/prod/docker-compose.yml up -d --no-build
docker compose --env-file .env -f docker/prod/docker-compose.yml ps
docker compose --env-file .env -f docker/prod/docker-compose.yml logs --tail=120 api worker
```

如果 `.env` 里还没有 `APP_VERSION` 或 `DEPLOYMENT_ID`，先追加这两个字段，再执行 `up -d --no-build --force-recreate api worker` 让 API/Worker 读取新的发布标识。MySQL、Redis 和 Docker volumes 不随 release 目录切换而删除。

回滚时使用已保留的上一版本化镜像身份，并核对它对应的 image ID。以下命令适用于消费 `MD2WORD_IMAGE` 的 release；`PREVIOUS_MD2WORD_IMAGE` 必须来自上一版保留记录：

```bash
cd "${PREVIOUS_RELEASE_DIR:?请设置上一版发布目录}"
export MD2WORD_IMAGE="${PREVIOUS_MD2WORD_IMAGE:?请设置已保留的上一版镜像引用}"
docker compose --env-file .env -f docker/prod/docker-compose.yml up -d --no-build --force-recreate api worker
```

新旧 release 使用各自的版本化镜像，回滚复用已保留的旧产物，不重建或复用新标签冒充旧产物。没有旧产物时，须按对应旧版配方单独准备；B02 之前的编排还需按其镜像引用规则处理，不能假设设置 `MD2WORD_IMAGE` 即可覆盖。回滚不执行 `down -v`，MySQL、Redis 和 Docker volumes 保持不变。

## 证书和入口

- 复用现有 `/etc/nginx/snippets/cert-962850.xyz.conf`
- 证书文件在 `/etc/nginx/ssl/962850.xyz/`
- HTTP ACME 验证路径复用 `/etc/nginx/snippets/acme-challenge.conf`
- HSTS 由 `/etc/nginx/snippets/962850-hsts-host.conf` 提供，并配合 `add_header_inherit merge;` 让 location 内的 `add_header` 不丢失 server 级响应头。
- `index.html` 使用 `expires -1`（`Cache-Control: no-cache`），发布切换后浏览器能立即取得引用新 hash chunk 的入口页；`/assets/` 仍缓存 7 天。

仓库中的 [deploy/nginx/md2word-api.962850.xyz.conf](../../deploy/nginx/md2word-api.962850.xyz.conf) 已于 2026-11-09 与线上 `/etc/nginx/sites-enabled/md2word-api.962850.xyz.conf` 逐字节对齐。修改线上站点前仍须先 diff 线上文件与仓库版本：存在未入库差异时只在线上文件上追加本次改动并回写仓库，不直接覆盖；备份放在 `/root/nginx-backups/`，`nginx -t` 通过后再 reload。

本机如果启用 `mosdns` + `sing-box` fakeip 分流，`md2word.962850.xyz` 可能解析成 `28.0.*`。这是本机代理接管国外域名的预期行为，不代表公网 DNS 或线上入口异常；排查公网入口时可用公共 DNS 查询或 `curl --resolve md2word.962850.xyz:443:<dmit-public-ip> ...` 强制验证 dmit 入口。真实公网 IP 只从私密 VPS 文件读取，不写入仓库文档。

## 秘钥和账号

真实部署密钥、JWT secret、内部账号密码和 `MINERU_API_TOKEN` 只写入忽略提交的根目录 `.env`；内部账号原始 JSON 单独放在忽略提交的 `deploy/auth_internal_users.json`，不写入跟踪文档。

内部账号通过 `.env` 中的 `AUTH_INTERNAL_USERS_FILE=deploy/auth_internal_users.json` 读取，不再把账号 JSON 塞进环境变量。这样 PBKDF2 hash 里的 `$` 不会被 Compose 或 shell 展开。

MinerU 公开回调当前按下面约定配置：

- `PUBLIC_DEPLOYMENT_MODE=single_tenant_public`
- `MINERU_CALLBACK_URL=https://md2word.962850.xyz/api/v1/mineru-callbacks/result`
- `MINERU_UID` 写入 `.env`，按 MinerU 官方文档用于 `uid + seed + content` checksum 验签

不要给 callback URL 追加自定义 token 或 query 参数；服务端提交任务时会生成随机 `seed`，收到 callback 后按官方 checksum 规则验签。

需要恢复时：

- 看本机忽略文件 [.env](../../.env)
- 如需重置内部账号密码，用 [app/services/auth/service.py](../../app/services/auth/service.py) 里的 `hash_password()`

## 翻译能力边界

当前部署默认：

- `DEFAULT_TRANSLATION_MODE=direct`
- `OPENAI_BASE_URL` / `OPENAI_API_KEY` 已由 `.env` 管理，不写入文档
- ready health 显示 `translation_provider_backend=openai_compatible` 且 `translation_available=true` 时，`en2zh_pdf_to_word` 可用于线上实验

即使翻译可用，默认任务模式仍保持 `direct`，避免普通 PDF 转 Word 请求默认消耗翻译额度。

## 上线记录

### 2026-12-05 第四批安全与稳定性加固上线与端到端验收（PR #97，Batch 4A + Batch 4B）

代码：PR #97，合并提交 `657d66fc`（含 Batch 4A 4 笔、Batch 4B 6 笔与 2 笔任务归档提交）。本次完成 `hostdzire` 5 容器统一编排收敛、MySQL 8.4.9 在线升级至 `2026.12.05-v1`、Redis 密码与非 root 隔离、独立 `pdf-sandbox` 上线、Nginx 安全头/精确 CORS 切换、前端发布以及公网浏览器端到端验收。

| 项目 | 变更 | 回滚点 |
|---|---|---|
| 后端 Release 与镜像 | `/root/md2word-releases/657d66fc-batch4-20261205T045537Z`，共享镜像 `md2word-p0:657d66fc-batch4-20261205T045537Z`（按 `requirements/locks/cp311-linux-amd64.txt` 离线强哈希校验，含 `openai==3.40.0 + httpx2==2.16.0`）；收敛为 `docker/prod/docker-compose.yml` + `hostdzire.override.yml`（绑定存量外部卷与网络、保留 MySQL 低内存参数及 `a1088a3` 历史模板只读绑定） | 旧镜像 `md2word-p0:8034ead5-table-values-closed-20261115`；容器与 12 层清单快照 `/root/md2word-backups/pre-batch4-20261205T045537Z/containers-snapshot.txt`；旧编排 `/root/md2word-backups/pre-batch4-20261205T045537Z/docker-compose.p0.yml` |
| 运行配置（`.env`） | 启用 `APP_ENV=prod`、`APP_CORS_ORIGINS=https://md2word.962850.xyz`、`APP_ENABLE_API_DOCS=false`、`PRODUCTION_STRICT_CONFIG_GUARD=true`、`JOBS_MYSQL_AUTO_SCHEMA_INIT=false`、`PDF_SANDBOX_BACKEND=remote` + `PDF_SANDBOX_REQUIRE_TOKEN=true`、Redis 强密码与防驱逐（`128mb noeviction`）、反代可信来源（本机回环 + `md2word-p0_default` 网桥网关）及 5.8 GiB 宿主机保守内存配额（`api 512m` / `worker 1280m, concurrency=1` / `pdf-sandbox 1g, concurrency=1, Poppler 512m` / `mysql 512m` / `redis 192m`） | `/root/md2word-backups/pre-batch4-20261205T045537Z/old-api.env`（`600`）与 `auth_internal_users.json` |
| MySQL 8.4.9 迁移 | 停写旧 `worker`/`api` 后静默备份，显式运行 `scripts/ops/migrate_mysql_schema.py` 升级至 `2026.12.05-v1`；122 条 `document_jobs` 与 1983 条 `document_files` 零空值回填，建立 5 个新索引（`idx_document_jobs_archived_status`、`idx_document_jobs_mineru_data_id`、`idx_document_jobs_mineru_batch_id`、`idx_document_files_job_id`、`idx_document_files_norm_object_key`） | 停写静默快照 `/root/md2word-backups/pre-batch4-20261205T045537Z/mysql-md2word-quiesced.sql.gz`（7.3 MiB）与阶段 0 全库快照 `mysql-md2word.sql.gz` |
| Redis 与 `pdf-sandbox` | `redis` 以 `user: "999:1000"` + `cap_drop: [ALL]` + `--requirepass` + `REDISCLI_AUTH` 探活启动（存量卷原属主即为 `999:1000`）；新增独立无密 `pdf-sandbox`（仅连 `pdf-sandbox-internal` 内部网络，零 `.env`/零卷/零端口暴露）；全 5 服务统一启用 `json-file` 日志轮转（`20m × 5`） | Redis 卷备份 `/root/md2word-backups/pre-batch4-20261205T045537Z/redis-data.tar.gz`（2.3 MiB）与 `var-config.tar.gz`（180 KiB） |
| Nginx 与前端 | 站点配置同步仓库 `deploy/nginx/md2word-api.962850.xyz.conf`（宿主机 `nginx/1.29.8` 原生支持 `add_header_inherit`，移除 `cors-open.conf`，补齐 SPA CSP 与分路径 `client_max_body_size`），`nginx -t` 通过后重载；前端软链 `current` → `/var/www/md2word-frontend/releases/frontend-657d66fc-batch4-20261205T045537Z` | Nginx 备份 `/root/nginx-backups/md2word-api.962850.xyz.conf.20261205T045537Z`；旧前端 `/var/www/md2word-frontend/releases/frontend-6d25b99-links-login-ttl` |

验证结果（全部通过）：
- **Linux `httpx2` 翻译出站与 SSRF 冒烟**：离线 `pip check` 零冲突，`_resolve_openai_http_module` 实测解析为 `httpx2 2.16.0`；5 类 SSRF/混淆 IPv4/非 HTTPS 探针全部阻断；真实上游 `deepseek-v4-flash` 短文本翻译冒烟返回有效中文译文。
- **容器健康与安全隔离**：5 个容器全部 `healthy`（实占内存合计 ~661 MiB，宿主机可用内存 2.5 GiB）；`redis` 匿名 `PING` 返回 `NOAUTH`；`pdf-sandbox` 无 token `/health/ready` 返回 `401`；`worker` 无 `auth_internal_users.json` 挂载，经带密码 Redis 执行 `celery inspect ping` 返回 `pong`。
- **服务端安全基线与公网 HTTPS 入口**：`/api/v1/health/ready` 返回 `status=ok`、`jobs_dir="var/jobs"`（零宿主机路径泄露）、`pdf_sandbox_ready=true`、`translation_available=true`、`readiness_blockers=[]`；`/docs`/`/redoc`/`/openapi.json` 均返回 `404`；业务只读路由匿名 `403` / `/health/metrics` 匿名 `401`，管理员凭证均返回 `200`（`/health/metrics` 走索引返回 `audit_events: 884`）；`422` 响应剔除 `input` 且零敏感值回显；公网 `/` 具备完整 CSP/HSTS/XFO/XCTO/Referrer-Policy，`/api/` 非法 `Origin` 不回显 `Access-Control-Allow-Origin` 且无重复安全头，合法 `Origin` 精准回显。
- **公网浏览器端到端人工复核**：
  1. **页面与 CSP**：登录前 `/login` 及登录后双标签页访问 `/cockpit`、`/jobs`、`/settings/templates`、`/jobs/new`、任务详情页均正常渲染，Console **零 CSP 报错**与脚本错误。
  2. **双标签页登出同步与 CSRF**：多标签页态下提交写请求 CSRF 校验通过（`201`）；Tab A 点击退出（`POST /api/v1/auth/logout` `200`）后，Tab B 自动同步登出并跳转 `/login?redirect=/cockpit`，无残留态或异常 `403`。
  3. **真实 PDF 全链路与下载安全头**：上传单页测试 PDF `OPA228_P1.pdf` 创建任务 **`docjob_986f3fc639ce`**（保留未删），经远端 `pdf-sandbox`（`POST /v1/pdf/page-count` `200`）、MinerU 回调（`processed=1`）与 Word 渲染完成 `succeeded`（MySQL 核查 `document_jobs` 新索引列与 `document_files` 10 条产物索引列全部正确写入）；详情与发布预检面板（`GET /publications` `200`）正常；下载成品 `OPA228_P1.docx`（`218,104` 字节，`zipfile.testzip()` 校验完整）返回 `200` 且响应头含 `Cache-Control: private, no-store`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Strict-Transport-Security`。

未验证与后续待跟进项：
- 线上保留测试任务 `docjob_986f3fc639ce`（状态 `succeeded`），未执行在线删除或真实 S3 物理删除对账；
- 生产 `.env` 中 `AUTH_JWT_REQUIRE_ISS_AUD` 维持 `false` 平滑兼容过渡期，待一个完整令牌周期后可切换为 `true`；
- 后续上线以 `/root/md2word-releases/657d66fc-batch4-20261205T045537Z` 的 `.env`、`deploy/auth_internal_users.json` 与 `hostdzire.override.yml` 为新基线，不再沿用旧 12 层 `compose-files.txt`；若切换默认模板至新版仓库字节前，须先按模板发布流程在 MySQL 登记新版本后再解除 `a1088a3` 历史模板只读绑定。

### 2026-11-09 前端链接修复与登录有效期 7 天（PR #36）

代码：PR #36，合并提交 `0189a465`，含 `2f274109`（登录有效期默认 7 天）、`6d25b99f`（页面 chunk 加载失败自动刷新、下载窗口拦截误报）、`5c36d334`（nginx 配置与线上对齐）。后端镜像未重建，api/worker 仍为 `b8b2779a-list-loading` 层镜像。

| 项目 | 变更 | 回滚点 |
|---|---|---|
| 前端 | 本地从 `6d25b99` 干净工作树构建，入口 `index-BU1O_VRb.js`；`current` → `/var/www/md2word-frontend/releases/frontend-6d25b99-links-login-ttl` | `releases/frontend-28cacd8a-table-diagnostics` |
| nginx | 在线上文件上追加 `location = /index.html { expires -1; }`，`nginx -t` 后 reload | `/root/nginx-backups/md2word-api.962850.xyz.conf.20261109T133007Z` |
| 登录有效期 | 基础工作目录 `.env`：`AUTH_ACCESS_TOKEN_EXPIRE_MINUTES` 120 → 10080；按 `b8b2779a-list-loading/compose-files.txt` 仅 `--force-recreate api` | 同目录 `.env.bak-20261109T131445Z-token-ttl` |

验证：公网 `/`、深链接、新入口 chunk 返回 200；入口页 `cache-control: no-cache` 且 HSTS 保留，`/assets/` 为 `max-age=604800`；api 镜像未变且与 worker 一致，容器 `printenv` 与应用 `Settings` 均为 10080，内外网 `live`/`ready` 200，重建后日志无 Traceback/ERROR。

未验证：未用真实账号登录核对 `expires_in`（应为 604800）。已签发的旧 token 仍按 120 分钟过期；切换时仍运行旧前端代码的标签页可能再出现一次“页面加载失败”，手动刷新即可，此后的发布由新前端自动刷新处理。

对后续上线的影响：最近成功清单仍为 `b8b2779a-list-loading/compose-files.txt`；基础工作目录 `.env` 已含 10080，后续复制 `.env` 时会继承该值。
