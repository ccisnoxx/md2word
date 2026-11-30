---
doc_type: dev-guide
slug: backend-local-minimal-env-and-commands
component: backend-setup
status: current
summary: 当前后端最小 .env 模板和启动命令速查版。
tags: [backend, setup, quickstart, env]
last_reviewed: 2026-05-29
doc_status: active
last_verified_commit: null
owner: null
verification_scope: >-
  此前治理记录：全文用途、原字段与现有入口/命令参数声明的局部静态核对；原历史结果和执行条件保留，未运行命令或重新验收。输入身份及旧说明差异见 ../../.trellis/tasks/archive/2026-11/11-10-documentation-evidence-governance/research/b3-preparation.md。
  2026-11-22 仅静态核对并修正 D43-03、D43-04、D43-05、D43-06、D43-10 所列章节/导航；逐条原文、源码入口及修改见 ../../.trellis/tasks/11-22-documentation-code-alignment/research/changes.md。未运行应用、示例命令或产品验收，未改变任务状态；其余历史结论保留原范围。
---

## 最小 `.env`

本页继续作为本地配置速查，原示例包含遗留口径：根 `run_api.py` / `run_worker.py`、旧 StageWorker 和额外 callback token 段落不适用于当前正式链路。启动与 Worker 入口请按 [后端运行说明](../runbooks/backend.md)，回调请按 [MinerU callbacks](../api/mineru-callbacks.md) 的 checksum 合同；本批仅核对入口声明，未执行原命令。

当前仓库根目录 `.env` 最小只需要保证下面这些值：

仓库根目录同时提供 `.env.example`，作为单实例生产化样例；里面包含 MySQL metadata、artifact storage、worker、access token、callback、JSON logging 和翻译配置占位值，不包含真实 secret。

```env
APP_NAME=md2word_file
APP_ENV=dev
LOG_FORMAT=text
APP_CORS_ORIGINS=http://127.0.0.1:3000,http://localhost:3000
DATA_DIR=data
JOBS_REPOSITORY_BACKEND=file
JOBS_METADATA_DATABASE_PATH=data/metadata.sqlite3
JOBS_MYSQL_HOST=127.0.0.1
JOBS_MYSQL_PORT=3306
JOBS_MYSQL_USER=md2word
JOBS_MYSQL_PASSWORD=
JOBS_MYSQL_DATABASE=md2word
JOBS_MYSQL_CHARSET=utf8mb4
JOBS_MYSQL_CONNECT_TIMEOUT_SECONDS=10
JOBS_ARTIFACT_STORAGE_BACKEND=local_file
JOBS_ARTIFACT_OBJECT_STORE_PATH=data/object_artifacts
JOBS_ARTIFACT_S3_BUCKET=
JOBS_ARTIFACT_S3_ENDPOINT_URL=
JOBS_ARTIFACT_S3_REGION=us-east-1
JOBS_ARTIFACT_S3_ACCESS_KEY_ID=
JOBS_ARTIFACT_S3_SECRET_ACCESS_KEY=
JOBS_ARTIFACT_S3_KEY_PREFIX=
JOBS_ARTIFACT_S3_PUBLIC_BASE_URL=
JOBS_ARTIFACT_S3_DOWNLOAD_MODE=redirect
JOBS_ARTIFACT_S3_PRESIGN_EXPIRES_SECONDS=3600
JOBS_WORKER_MODE=in_process
JOBS_WORKER_POLL_INTERVAL_SECONDS=2
JOBS_WORKER_ID=md2word-worker
STAGE_MESSAGE_LEASE_SECONDS=900
JOBS_ACCESS_MODE=open
JOBS_ACCESS_TOKEN=
JOBS_OPS_ACCESS_MODE=admin
ADMIN_TOKEN=
DEFAULT_TRANSLATION_MODE=direct
MINERU_API_TOKEN=
MINERU_MODEL_VERSION=vlm
MINERU_LANGUAGE=en
MINERU_ENABLE_FORMULA=true
MINERU_ENABLE_TABLE=true
MINERU_CALLBACK_URL=
MINERU_UID=
MINERU_CALLBACK_TOKEN=
MINERU_CALLBACK_TOKEN_QUERY_NAME=callback_token
MINERU_RESULT_HOST_ALLOWLIST=mineru.net,cdn-mineru.openxlab.org.cn
PUBLIC_DEPLOYMENT_MODE=internal

OPENAI_BASE_URL=
OPENAI_API_KEY=
OPENAI_MODEL=deepseek-v4-flash
TRANSLATION_MAX_PAGES=20
TRANSLATION_MAX_CHARS=60000
DEFAULT_TEMPLATE_ID=default
TEMPLATES_MANIFEST_PATH=resources/template_configs/templates_manifest.yaml
TEMPLATES_STORAGE_PATH=data/config/templates
TEMPLATE_STATE_PATH=data/config/template_state.json
```

说明：

- 当前公开任务主链路是 Files + Document Jobs：
  - 上传授权：`POST /api/v1/files/upload-url`
  - 上传内容：`PUT /api/v1/files/{file_id}/content`
  - 创建任务：`POST /api/v1/document-jobs`
  - 查询/下载：`GET /api/v1/document-jobs/{job_id}`、`GET /api/v1/document-jobs/{job_id}/download-url`
  - legacy `/api/v1/jobs` endpoint family 已从 v1 router 移除，新联调不要使用。

- `MINERU_API_TOKEN` 为空时：
  - document_jobs 自动执行链路不可完整跑通
  - 开发环境只作为 readiness warning；生产或公开部署会成为 P0 blocker
- `PUBLIC_DEPLOYMENT_MODE=internal`
  - 本地联调 callback 最省事，不要求 callback token
- 若切到 `PUBLIC_DEPLOYMENT_MODE=single_tenant_public`
  - 需要同时配置 `MINERU_CALLBACK_TOKEN`
  - MinerU 回调时必须带 header 或 query token
- `OPENAI_API_KEY` 为空时：
  - `translation_mode=direct` 仍可用
  - `translation_mode=en2zh` 会被 health 标记为 unavailable，前端创建页会显示配置或 readiness 提示
- `LOG_FORMAT=text`
  - 默认输出便于本地阅读的文本日志
  - 容器或云日志采集环境可改为 `LOG_FORMAT=json`
- `JOBS_ACCESS_MODE=open`（以下为未挂载 legacy Jobs 的配置说明，不用于正式 Document Jobs 联调）
  - 只适合本地联调
  - 生产或可被外部访问的环境不要使用 `open`
  - 准生产和生产应改成 `token` 或 `admin`
  - `token` 模式需要同时配置 `JOBS_ACCESS_TOKEN`
  - artifact 下载成功会写 audit event；`open` 模式下 actor 固定为 `anonymous`，即使请求带 `X-Actor-Id` 也不会采信
- 正式 Document Jobs 的 `retry` / `cancel` 使用 Bearer JWT 与任务授权，审计 actor 来自认证用户；见 [Document Jobs API](../api/document-jobs.md)。旧 `JOBS_OPS_ACCESS_MODE`、`X-Admin-Token`、`X-Actor-Id` 用法不适用于这些正式写入口。
- `TEMPLATES_STORAGE_PATH`
  - API 新增或替换模板时保存 DOCX 版本文件的目录
  - 由 `Settings.templates_storage_dir` 解析；代码默认在 `var/config/templates`，本页 `DATA_DIR=data` 示例对应 `data/config/templates`
- `DATA_DIR`
  - 代码默认是仓库内 `var/`；本页示例显式选择 `DATA_DIR=data`
- `JOBS_REPOSITORY_BACKEND=file`
  - 是代码默认值，适合本地开发和最小联调
  - sqlite 准生产可在完成 integrity check 和 metadata shadow copy 后显式改为 `database`
  - MySQL 生产化 metadata store 可显式改为 `mysql`
- `JOBS_METADATA_DATABASE_PATH=data/metadata.sqlite3`
  - 仅 `JOBS_REPOSITORY_BACKEND=database` 时使用
  - SQLite metadata 的当前装配同样以 `app/infrastructure/persistence/factory.py` 为准；不包含旧 stage messages 链路，也不保存 artifact 二进制文件
- `JOBS_REPOSITORY_BACKEND=mysql`
  - MySQL metadata 的当前装配以 `app/infrastructure/persistence/factory.py` 为准，包含正式任务、文件、事件、callback 与翻译批次等端口，不再装配旧 stage messages 链路
  - 需要安装 `PyMySQL`，并配置 `JOBS_MYSQL_HOST/PORT/USER/PASSWORD/DATABASE`
  - artifact 二进制由 `JOBS_ARTIFACT_STORAGE_BACKEND` 与 Files 的 provider/object_key 合同控制；共享 `jobs/{job_id}/resources` 仍是资源快照目录，不是正式文件对象根
  - 启动后 `/health/ready` 的 dependency checks 应显示 `configured_repository_backend=mysql`、`effective_repository_backend=mysql`；正式任务观察字段见 [Health API](../api/health.md)
  - 旧 file metadata 到 MySQL 的 shadow copy 运维脚本已随 B05 移除。
- `JOBS_ARTIFACT_STORAGE_BACKEND=local_file`
  - 是代码默认值；正式 Files 二进制以 `Settings.data_path / "document_file_objects"` 为根，再追加文件记录的 `object_key`，由 `FileUploadService.resolve_file_object_path` 解析
  - 可显式切到 `local_object` 或 `s3`
- `JOBS_ARTIFACT_STORAGE_BACKEND=s3`
  - 需要配置 `JOBS_ARTIFACT_S3_BUCKET`
  - `JOBS_ARTIFACT_S3_DOWNLOAD_MODE=redirect` 返回临时签名 URL，`stream` 由后端流式返回对象内容
- `JOBS_WORKER_MODE=in_process`
  - 是代码默认值，API 请求返回后仍由 FastAPI `BackgroundTasks` 同进程推进 stage
  - 若改为 `external`，API 只写入 stage message，不执行转换；必须另起 `run_worker.py`
- `JOBS_WORKER_POLL_INTERVAL_SECONDS=2`
  - 独立 worker 轮询 replayable stage message 的间隔
- `STAGE_MESSAGE_LEASE_SECONDS=900`
  - running message 超过该时间后会在 readiness 中记为 stale

## 最小启动命令

优先使用当前 attention.md 里约定的 conda 环境：

```bash
.venv/bin/python run_api.py
```

或者：

```bash
.venv/bin/python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000
```

如果使用独立 worker 模式，`.env` 里设置：

```env
JOBS_WORKER_MODE=external
```

然后分别启动 API 和 worker：

```bash
.venv/bin/python run_api.py
.venv/bin/python run_worker.py
```

## 第一条检查命令

```bash
curl http://127.0.0.1:8000/api/v1/health/ready
curl http://127.0.0.1:8000/api/v1/health/metrics
```

重点看：

- `deployment_init_ready`
- `readiness_blockers`
- `readiness_warnings`
- `jobs_dir_writable`
- `template_docx_exists`
- `layout_config_exists`
- `subscript_config_exists`
- `translation_available`
- `pdf_submission_available`
- `artifact_root_writable`
- `artifact_disk_free_bytes`
- `default_template_version`
- `default_term_rule_version`
- `default_translation_profile_version`

其中 `readiness_blockers` 是最小 `direct` 链路或默认运行模式必须处理的问题；
`readiness_warnings` 是非阻塞能力提示，例如 MinerU token 未配置、翻译不可用、
stage spool 中有待 replay 或需要人工关注的消息。

`/health/metrics` 返回 JSON 运维计数，包括 jobs 状态计数、stage message 状态计数、资源版本计数和 audit event 总数；它不是 Prometheus 格式。

## 最小联调命令

```bash
curl -sS -X POST "http://127.0.0.1:8000/api/v1/files/upload-url" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"filename":"source.pdf","mime_type":"application/pdf","size_bytes":12345,"file_type":"source_pdf"}'
```

拿到 `file_id` 和 `upload_url` 后，按响应里的 `upload_url` 上传 PDF 内容：

```bash
curl -X PUT "http://127.0.0.1:8000/api/v1/files/{file_id}/content" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/pdf" \
  --data-binary "@/path/to/source.pdf"
```

创建 document job：

```bash
curl -sS -X POST "http://127.0.0.1:8000/api/v1/document-jobs" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"source_file_id":"{file_id}","mode":"direct_pdf_to_word","document_language":"auto"}'
```

拿到 `job_id` 后：

```bash
curl -sS "http://127.0.0.1:8000/api/v1/document-jobs/{job_id}" \
  -H "Authorization: Bearer ${TOKEN}"

curl -sS "http://127.0.0.1:8000/api/v1/document-jobs/{job_id}/download-url" \
  -H "Authorization: Bearer ${TOKEN}"
```

如果要本地验证 callback ingress：

```bash
curl -X POST "http://127.0.0.1:8000/api/v1/mineru-callbacks/result" \
  -H "Content-Type: application/json" \
  -d '{"batch_id":"batch_123","content":"{\"batch_id\":\"batch_123\",\"extract_result\":[{\"data_id\":\"job_123\",\"state\":\"done\",\"full_zip_url\":\"https://mineru.net/result.zip\"}]}"}'
```
