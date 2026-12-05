# Implement：第四批 B 实施与验证计划

## 实施步骤

- **Step 1（R1 + R6）**：修改 `app/core/config.py`、`app/core/startup_guard.py`、`app/workers/celery_app.py`、`app/domains/document_jobs/execution.py`、`app/core/runtime.py`、`app/main.py`、`app/sandbox/pdf_server.py`、`docker/prod/docker-compose.yml`、`.env.example`，并适配严格护栏测试夹具。
- **Step 2（R2）**：修改 `app/infrastructure/persistence/mysql/schema.py`、`app/infrastructure/persistence/sqlite/schema.py` 及 MySQL / SQLite / File 仓储 adapter（`document_jobs.py`、`files.py`、`audit.py`）与端口协议；改造 `mineru_execution.py`、`health_service.py`、`access.py`、`render_placeholders.py`、`publication_evidence.py` 的全表扫与写探针缓存。
- **Step 3（R3）**：优化 `preview_evidence.py`、`publication_evidence.py`、`http_responses.py`、`read_model.py`，落地流式度量、请求级复用上下文与任务详情轻检查策略，并核对/同步既有发布预检测试。
- **Step 4（R4 + R5）**：落地翻译 Provider SSRF / 改 URL 禁沿用旧密钥 / `httpx` 连接池与响应上限，补齐 `mineru_client.py`、`mineru_callback_guards.py`、`real_alert_delivery.py` 三项加固，以及 `ooxml_package.py`、`preview/models.py`、`block_evidence.py`、`templates/read_service.py` 防护。
- **Step 5（测试、Spec 与独立只读审查）**：新增 `tests/test_db_queue_oom_ssrf_batch4b.py`，更新 `.trellis/spec/backend/database-guidelines.md` 与 `runtime-configuration.md`，运行定向验证与仓库卫生检查，随后派发独立只读审查员完成闭环。

## 验证清单

- **V1（核心新增与受影响安全/基础设施测试）**：
  - `.venv/bin/python -m unittest tests.test_db_queue_oom_ssrf_batch4b tests.test_startup_config_guard tests.test_pdf_sandbox tests.test_mysql_pool_and_schema_gate tests.test_database_job_repository tests.test_document_worker_entrypoint tests.test_edge_auth_and_http_security_batch4a`
- **V2（受影响业务回归）**：
  - `.venv/bin/python -m unittest tests.test_large_file_streaming_batch3c tests.test_document_job_list_publish_light_check tests.test_document_job_incident_publish_light_check tests.test_mineru_config tests.test_jwt_and_callback_hardening`
  - 视改动面加跑翻译配置/Provider、预览、发布、模板、OOXML 既有专项单测。
- **V3（仓库卫生检查）**：
  - `.venv/bin/python scripts/ops/check_repository_hygiene.py --files <本次新增与修改文件>`
