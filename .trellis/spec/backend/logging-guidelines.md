# Logging Guidelines

The FastAPI backend uses Python standard `logging` configured in `app/core/logging.py`. `loguru` is present in `requirements.txt`, but it is not the FastAPI runtime logging convention.

Evidence:

- `app/core/logging.py`
- `app/main.py`
- `app/domains/document_jobs/execution.py`
- `app/workers/document_tasks.py`
- `app/clients/mineru_client.py`
- `docs/dev/runtime-observability-and-health.md`
- `docs/runbooks/backend.md`
- `tests/test_backend_logging.py`
- `tests/test_internal_user_management.py`

## Logger Channels

`configure_logging()` configures three named runtime loggers:

- `access` for HTTP request access logs.
- `business` for job, stage, worker, retry, cleanup, and other business-flow logs.
- `system` for unexpected exceptions, third-party libraries, startup/runtime infrastructure, and logs without business context.

`app/main.py` calls `configure_logging()` during `build_runtime()`. Use `logging.getLogger("business")`, `logging.getLogger("system")`, or the existing local logger channel instead of creating unrelated logger naming schemes for backend runtime behavior.

## Format And Levels

`Settings.log_format` accepts `text` or `json`.

Text format:

```text
{time} | {logger_name} | {level} | {message}
```

JSON format is a single JSON object per line with at least:

```json
{"time":"...","logger":"access","level":"INFO","message":"..."}
```

`configure_logging()` sets `DEBUG` for `dev`, `local`, and `test`; otherwise it sets `INFO`. It also lowers noisy third-party logger verbosity for `httpx`, `httpcore`, `asyncio`, `uvicorn`, and `python_multipart`.

当前未建立此约定：there is no per-domain log level map or structured logging library beyond `JsonLogFormatter`.

## Required Context Fields

Messages use stable key/value fragments inside the message string so they can be grepped in text logs and parsed from JSON `message`.

Access logs are emitted by `trace_logging_middleware` in `app/api/middleware.py`:

```text
[trace_id=... method=GET path=/api/v1/health/ready status_code=200 duration_ms=1.5]
```

Business stage logs should include the durable workflow identifiers available on that path:

- `trace_id`
- `job_id`
- `stage`
- `message_id`
- `status`
- `reason` or error summary when relevant

正式任务执行、回调与启动恢复日志由 `DocumentJobExecutionService` 和 `DocumentJobRecoveryService` 负责。旧 stage dispatcher/worker 已删除，不再产生旧 spool 日志或健康计数。

## What To Log

Log durable operational facts, not raw payloads:

- HTTP method/path/status/duration in access logs.
- Stage enqueue, replay, skip, success, and failure context in business logs.
- Worker loop startup and processed count in business logs.
- Unexpected request exceptions in system logs.
- External provider request summaries that do not reveal secret values, such as MinerU batch/file counts in `app/clients/mineru_client.py`.

For long-running job behavior, also record domain events through the owning service/repository. Logs are diagnostic output; `events` and audit records are the durable business history.

## What Not To Log

Do not log secrets, raw tokens, passwords, password hashes, full customer file contents, or full external payload bodies.

Evidence of this boundary:

- `tests/test_internal_user_management.py` asserts user-management responses/audit details do not contain passwords or `pbkdf2_sha256`.
- `docs/dev/runtime-observability-and-health.md` states `/health/metrics` must not expose token, payload, customer filename, or artifact local absolute path.
- `app/api/dependencies.py` raises stable auth errors without logging provided token values.

当前未建立此约定：there is no centralized redaction filter for arbitrary logger calls. Each caller must avoid passing sensitive values to logging or audit details.

## Health And Metrics

Health and metrics are part of observability but not log streams:

- `/api/v1/health/ready` reports readiness checks, backend selection, worker mode, artifact storage, resource versions, deployment identity, and P0 blockers/warnings.
- `/api/v1/health/metrics` returns JSON operational counts and is not Prometheus format.

Follow `docs/dev/runtime-observability-and-health.md` when adding readiness or metrics fields. Keep them non-sensitive and stable enough for scripts such as `scripts/ops/run_p2_online_gate.py`.

## DocumentJob 事件写入失败脱敏观测与告警（第二批 A）

- 零重依赖 `app/domains/document_jobs/event_telemetry.py` 统一负责事件写入失败的脱敏日志与进程内计数：
  - `record_job_event_write_failure()` 仅记录 `trace_id`、`job_id`、`stage`、`event_type` 与异常类名 `type(exc).__name__` 到 `system` logger，严禁写入 `str(exc)`、数据库连接串、凭据或事件 payload 正文；
  - `JobEventFailureTracker` 线程安全记录进程内 `failure_count`、`last_failed_at` 与 `last_error_code`，经 `build_document_pipeline()` 共享注入三套 `DocumentJobRepository`（通过 `bind_event_failure_tracker`）、执行/预览/恢复/用例层及 `HealthService`。
- `HealthService` 将 `"document_job_event_write_failures"` 加入 `READINESS_NON_BLOCKING_CHECKS`，在 `/api/v1/health/ready` 的 `dependency_checks` 单快照透出 `document_job_event_write_failures`、`document_job_event_write_last_error_code`、`document_job_event_write_last_failed_at`；当计数 `> 0` 时追加 `readiness_warnings` 项与 `/api/v1/health/ops-alerts` `warning` 告警 `document_job_event_write_failures_present`（前端 `frontend/src/utils/displayText.ts` 同步映射中文文案），不阻断 `/health/live` 或 `/health/ready`。
- **多进程边界**：在生产分离部署（`DOCUMENT_JOBS_WORKER_BACKEND=celery`）下，API 健康接口仅反映当前 API 进程内事件写入失败；独立 Celery Worker 子进程侧事件写入失败依赖脱敏 `system` 结构化日志采集告警。
