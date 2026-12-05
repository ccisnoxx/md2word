# 文件：app/core/config.py
# 用途： 定义 FastAPI 后端运行配置、集成开关和路径派生规则。

from __future__ import annotations

from pathlib import Path
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit
from pydantic import Field, StringConstraints, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domains.templates.manifest import (
    BUNDLED_TEMPLATE_MANIFEST,
    BundledTemplateSeed,
    resolve_bundled_template_seed,
)


REPO_ROOT = Path(__file__).resolve().parents[2]


NON_PRODUCTION_ENVS = {"dev", "local", "test"}
_TableValueScopeId = Annotated[str, StringConstraints(pattern=r"^\S+$")]
_COOKIE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_COOKIE_DOMAIN_PATTERN = re.compile(
    r"^\.?[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


class Settings(BaseSettings):
    """集中定义环境变量驱动的运行配置和派生路径。"""

    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "md2word_file"
    app_env: str = "dev"
    app_version: str = "dev"
    deployment_id: str = ""
    log_format: Literal["text", "json"] = "text"
    app_cors_origins: str = "http://127.0.0.1:3000,http://localhost:3000"
    # 生产环境默认关闭 Swagger/OpenAPI 文档端点，None 表示自动跟随 not production_like。
    app_enable_api_docs: bool | None = None
    # 非文件上传路由的全局请求体上限（默认 2 MiB）；MinerU 回调单独限制（默认 1 MiB）。
    app_max_request_body_bytes: int = Field(default=2 * 1024 * 1024, ge=65_536, le=67_108_864)
    mineru_callback_max_body_bytes: int = Field(default=1 * 1024 * 1024, ge=16_384, le=16_777_216)
    data_dir: str = "var"
    # file 保持本地开发默认值；database 表示 sqlite，mysql 需显式配置。
    jobs_repository_backend: Literal["file", "database", "mysql"] = "file"
    jobs_metadata_database_path: str = "var/metadata.sqlite3"
    jobs_mysql_host: str = "127.0.0.1"
    jobs_mysql_port: int = 3306
    jobs_mysql_user: str = "md2word"
    jobs_mysql_password: str = ""
    jobs_mysql_database: str = "md2word"
    jobs_mysql_charset: str = "utf8mb4"
    jobs_mysql_connect_timeout_seconds: int = Field(default=10, ge=1, le=300)
    jobs_mysql_read_timeout_seconds: int = Field(default=30, ge=1, le=600)
    jobs_mysql_write_timeout_seconds: int = Field(default=30, ge=1, le=600)
    # 轻量有界 MySQL 连接池参数；设为 0 可立即回退逐次直连。
    jobs_mysql_pool_size: int = Field(default=8, ge=0, le=128)
    jobs_mysql_pool_max_overflow: int = Field(default=8, ge=0, le=128)
    jobs_mysql_pool_recycle_seconds: int = Field(default=1800, ge=30, le=86_400)
    jobs_mysql_pool_timeout_seconds: float = Field(default=10.0, gt=0.0, le=300.0)
    jobs_mysql_ssl_enabled: bool = False
    jobs_mysql_ssl_ca_path: str = ""
    jobs_mysql_ssl_verify_cert: bool = True
    # API 启动时是否自动执行建表与 schema 维护；设为 false 时仅只读核对 schema_migrations 版本。
    jobs_mysql_auto_schema_init: bool = True
    # Schema S2 纯索引读路径切读开关：默认 false（Fail-Safe），全量双写并完成回填校验后再显式开启。
    jobs_mysql_indexed_reads_v2_enabled: bool = False
    jobs_artifact_storage_backend: Literal["local_file", "local_object", "s3"] = "local_file"
    jobs_artifact_object_store_path: str = "var/object_artifacts"
    jobs_artifact_s3_bucket: str = ""
    jobs_artifact_s3_endpoint_url: str = ""
    jobs_artifact_s3_region: str = "us-east-1"
    jobs_artifact_s3_access_key_id: str = ""
    jobs_artifact_s3_secret_access_key: str = ""
    jobs_artifact_s3_key_prefix: str = ""
    jobs_artifact_s3_public_base_url: str = ""
    jobs_artifact_s3_download_mode: Literal["redirect", "stream"] = "redirect"
    jobs_artifact_s3_presign_expires_seconds: int = 3600
    jobs_worker_mode: Literal["in_process", "external"] = "in_process"
    stage_message_lease_seconds: int = 900
    jobs_upload_max_bytes: int = 52_428_800
    oss_upload_presign_expires_seconds: int = 600
    oss_download_presign_expires_seconds: int = 600
    oss_file_retention_days: int = 90
    pdf_upload_max_pages: int = 200
    # Linux 环境下通过 prlimit 施加给 Poppler 子进程的虚拟地址空间上限（字节）；0 表示不限制 --as。
    poppler_linux_max_memory_bytes: int = Field(default=2 * 1024 * 1024 * 1024, ge=0, le=16 * 1024 * 1024 * 1024)
    # 独立无密 PDF 转换沙箱开关：默认 local 保零破坏兼容，生产可切换 remote 将全部 Poppler 隔离至 pdf-sandbox 容器。
    pdf_sandbox_backend: Literal["local", "remote"] = "local"
    pdf_sandbox_url: str = ""
    pdf_sandbox_token: str = ""
    pdf_sandbox_connect_timeout_seconds: float = Field(default=3.0, ge=0.5, le=30.0)
    pdf_sandbox_request_timeout_seconds: float = Field(default=60.0, ge=2.0, le=180.0)
    pdf_sandbox_max_request_bytes: int = Field(default=134_217_728, ge=1_048_576, le=268_435_456)
    pdf_sandbox_max_concurrency: int = Field(default=4, ge=1, le=32)
    p0_document_job_timeout_seconds: int = 1200
    # 同一人工代次内的技术失败重试次数上限（与人工新代配额解耦）。
    p0_document_job_max_retries: int = 2
    # 单任务人工新代（含表格值列核定同包重放）配额上限。
    document_job_max_manual_generations: int = Field(default=5, ge=0, le=20)
    # 单任务总代次（retry_count）绝对安全上限，防止重试与人工新代叠加失控。
    document_job_max_total_generations: int = Field(default=20, ge=1, le=50)
    page_degradation_max_ratio: float = Field(default=0.5, gt=0, le=1)
    page_degradation_allow_single_page: bool = False
    # 每轮都要完整重渲染，上限防止耗尽 Worker 时限；0 表示关闭全部渲染阶段降级，同时限制页级降级轮数。
    render_degradation_max_attempts: int = Field(default=5, ge=0, le=20)
    # 单栏对象级写期兜底硬上限（与复核降级链跳数上限 32 对齐）；预检阶段可单跳批量收敛任意多坏对象。
    render_object_degradation_max_rounds: int = Field(default=32, ge=1, le=32)
    # 渲染阶段对象预检与降级重渲染总耗时预算（秒），避免异常大文档耗尽 Worker 时限。
    render_degradation_time_budget_seconds: float = Field(default=120.0, ge=1.0, le=600.0)
    # 新任务默认采用严格纵向单栏流；可通过环境变量切回 single_column_flow/v1 或 legacy_source_layout/v1。
    default_render_layout_strategy: Literal[
        "legacy_source_layout/v1",
        "single_column_flow/v1",
        "strict_single_column/v1",
    ] = "strict_single_column/v1"
    # 仅在 strict_single_column/v1 下生效：超宽原生表超出纵向最小可读宽度时自动切入单表横向单栏节。
    render_wide_table_landscape_enabled: bool = True
    # 图片双层资源预算：入库受控缩放与渲染期组级/累计媒体守卫共用同一套阈值。
    image_max_pixels: int = Field(default=25_000_000, ge=100_000, le=100_000_000)
    image_max_width: int = Field(default=12_000, ge=256, le=32_768)
    image_max_height: int = Field(default=12_000, ge=256, le=32_768)
    image_max_decoded_bytes: int = Field(default=64 * 1024 * 1024, ge=1 * 1024 * 1024, le=512 * 1024 * 1024)
    image_max_group_bytes: int = Field(default=32 * 1024 * 1024, ge=1 * 1024 * 1024, le=256 * 1024 * 1024)
    docx_max_media_bytes: int = Field(default=128 * 1024 * 1024, ge=4 * 1024 * 1024, le=512 * 1024 * 1024)
    document_jobs_worker_backend: Literal["disabled", "celery", "eager"] = "disabled"
    document_table_value_pdf_binding_enabled: bool = False
    document_table_value_pdf_binding_company_allowlist: frozenset[
        tuple[_TableValueScopeId, _TableValueScopeId]
    ] = frozenset()
    document_publication_enabled: bool = False
    word_preview_backend: Literal["disabled", "sandboxed"] = "disabled"
    word_preview_required: bool = False
    word_preview_profile_id: str = "unconfigured"
    word_preview_profile_sha256: str = "sha256:" + "0" * 64
    word_preview_launcher: str = ""
    word_preview_profile_path: str = ""
    word_preview_render_pages: bool = False
    word_preview_timeout_seconds: float = Field(default=60, gt=0, le=300)
    word_preview_deadline_seconds: float = Field(default=125, gt=0, le=900)
    word_preview_max_attempts: int = Field(default=2, ge=1, le=5)
    word_preview_max_runs_per_result: int = Field(default=16, ge=1, le=100)
    word_preview_max_input_bytes: int = Field(default=52_428_800, gt=0)
    word_preview_max_output_bytes: int = Field(default=104_857_600, gt=0)
    word_preview_max_pages: int = Field(default=200, gt=0, le=10000)
    word_preview_max_page_pixels: int = Field(default=20_000_000, gt=0)
    word_preview_max_temp_bytes: int = Field(default=536_870_912, gt=0)
    word_preview_max_cpu_seconds: int = Field(default=60, gt=0)
    word_preview_max_memory_bytes: int = Field(default=536_870_912, gt=0)
    word_preview_max_processes: int = Field(default=16, gt=0, le=128)
    page_quality_policy_json: str = "{}"
    # B1 兼容构建可停写；该开关不改变任务中已冻结的 enabled 策略或旧贡献。
    page_quality_observation_enabled: bool = True
    document_jobs_celery_broker_url: str = "redis://127.0.0.1:6379/0"
    document_jobs_celery_result_backend: str = ""
    document_jobs_celery_queue: str = "document-jobs"
    document_jobs_translation_batch_celery_queue: str = "document-translation-batches"
    document_jobs_celery_worker_prefetch_multiplier: int = Field(default=1, ge=1, le=16)
    document_jobs_celery_worker_concurrency: int = Field(default=2, ge=1, le=32)
    document_jobs_celery_worker_max_tasks_per_child: int = Field(default=50, ge=0, le=10_000)
    document_jobs_celery_worker_max_memory_per_child_kb: int = Field(default=1_048_576, ge=0, le=16_777_216)
    document_jobs_celery_socket_timeout_seconds: float = Field(default=10.0, gt=0, le=300.0)
    document_jobs_celery_socket_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60.0)
    document_jobs_celery_health_check_interval_seconds: int = Field(default=30, ge=0, le=300)
    health_write_probe_cache_ttl_seconds: float = Field(default=5.0, ge=0.0, le=60.0)
    translation_provider_batch_max_concurrency_per_job: int = 4
    translation_provider_batch_lease_seconds: int = 900
    # 翻译批次执行租约后台心跳续租间隔（秒）；0 表示关闭后台心跳线程（便于确定性单测）。
    translation_provider_batch_lease_renew_interval_seconds: int = Field(default=60, ge=0, le=600)
    translation_provider_batch_max_attempts: int = 2
    # 翻译批次停留在 queued 且超过该阈值（秒）未进入 running 时自动回收回 pending；0 表示关闭。
    translation_batch_queued_stale_seconds: int = Field(default=120, ge=0, le=86_400)
    jobs_access_mode: Literal["open", "token", "admin"] = "open"
    jobs_access_token: str = ""
    jobs_ops_access_mode: Literal["jobs", "admin"] = "admin"
    admin_token: str = ""
    ops_alert_destinations_json: str = "[]"
    integration_alert_delivery_enabled: bool = False
    integration_alert_delivery_dry_run: bool = True
    integration_alert_delivery_kill_switch: bool = False
    integration_provider_cancellation_enabled: bool = False
    integration_provider_cancellation_dry_run: bool = True
    integration_provider_cancellation_kill_switch: bool = False
    integration_s3_deletion_enabled: bool = False
    integration_s3_deletion_dry_run: bool = True
    integration_s3_deletion_kill_switch: bool = False
    integration_cleanup_scheduler_execute_enabled: bool = False
    integration_cleanup_scheduler_execute_dry_run: bool = True
    integration_cleanup_scheduler_execute_kill_switch: bool = False
    files_quota_policy_enabled: bool = False
    files_quota_policy_dry_run: bool = True
    files_quota_policy_kill_switch: bool = False
    files_quota_bytes: int = 0
    files_quota_warning_threshold_ratio: float = 0.8
    files_quota_block_threshold_ratio: float = 1.0
    auth_jwt_secret_key: str = ""
    # 平滑轮换密钥时配置旧主密钥；新签发始终使用主密钥，验签依次尝试主密钥与旧密钥。
    auth_jwt_previous_secret_key: str = ""
    auth_jwt_algorithm: Literal["HS256"] = "HS256"
    auth_jwt_issuer: str = "md2word"
    auth_jwt_audience: str = "md2word-api"
    # 默认 false 兼容未到期旧令牌；待一个令牌周期后可置 true 强制校验 iss/aud 声明存在。
    auth_jwt_require_iss_aud: bool = False
    auth_access_token_expire_minutes: int = 10080
    # 浏览器端 HttpOnly Cookie 会话配置（零 DDL 无状态刷新；设为 false 可一键回退纯 Bearer）。
    auth_cookie_enabled: bool = True
    auth_access_cookie_name: str = "md2word_access_token"
    auth_refresh_cookie_name: str = "md2word_refresh_token"
    auth_csrf_cookie_name: str = "md2word_csrf_token"
    auth_cookie_access_token_expire_minutes: int = Field(default=30, ge=5, le=1440)
    auth_refresh_token_expire_minutes: int = Field(default=10080, ge=30, le=43200)
    # None 表示自动跟随 production_like（生产自动启用 Secure，本地 HTTP 开发/测试为 False）。
    auth_cookie_secure: bool | None = None
    auth_cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    auth_cookie_domain: str = ""
    auth_login_rate_limit_enabled: bool = True
    auth_login_rate_limit_window_seconds: int = Field(default=300, ge=10, le=3600)
    auth_login_rate_limit_max_attempts_per_ip: int = Field(default=30, ge=1, le=1000)
    auth_login_rate_limit_max_attempts_per_account: int = Field(default=10, ge=1, le=500)
    auth_login_trusted_proxies: str = ""
    auth_internal_users_file: str = ""
    auth_internal_users_json: str = ""
    default_translation_mode: Literal["direct", "en2zh", "ru2zh", "zh2en", "zh2ru"] = "direct"
    mineru_api_token: str = ""
    mineru_model_version: str = "vlm"
    mineru_language: str = "en"
    mineru_enable_formula: bool = True
    mineru_enable_table: bool = True
    mineru_callback_url: str = ""
    mineru_poll_interval_seconds: int = Field(default=10, ge=5, le=300)
    mineru_uid: str = ""
    mineru_result_host_allowlist: str = "mineru.net,cdn-mineru.openxlab.org.cn"
    mineru_upload_host_allowlist: str = "mineru.net,cdn-mineru.openxlab.org.cn,aliyuncs.com"
    mineru_upload_trust_env: bool = False
    mineru_result_max_bytes: int = Field(default=268_435_456, gt=0)
    mineru_result_download_total_timeout_seconds: float = Field(default=600.0, gt=0, le=3600.0)
    public_deployment_mode: Literal["internal", "single_tenant_public"] = "internal"
    # 生产/公开部署严格启动护栏开关：默认 true（production_like 下自动生效），显式设 false 作为受审计逃生开关。
    production_strict_config_guard: bool = True
    openai_base_url: str = ""
    openai_api_key: str = ""
    openai_model: str = "deepseek-v4-flash"
    translation_provider_backend: Literal["disabled", "openai_compatible"] = "disabled"
    translation_provider_timeout_seconds: float = 120.0
    translation_provider_max_output_tokens: int = 12000
    # 仅由只读运维环境变量显式放行内网/私有模型主机（逗号分隔主机名或 IP），Web UI 不可绕过 SSRF 护栏。
    translation_provider_allowed_private_hosts: str = ""
    # 限制单次翻译 Provider 响应体字节上限（默认 8 MiB），防止恶意/异常上游撑爆 Worker 内存。
    translation_provider_max_response_bytes: int = Field(default=8_388_608, ge=65_536, le=67_108_864)
    # 表格翻译上下文三态策略：默认 best_effort（单表异常/超预算仅跳过该表上下文，不拖垮整份文档）。
    translation_table_context_mode: Literal["off", "best_effort", "strict"] = "best_effort"
    # 兼容旧布尔环境变量：仅当未显式设置 translation_table_context_mode 时生效（true -> best_effort, false -> off）。
    translation_table_context_enabled: bool | None = None
    # 单张表格上下文总字符估算上限，超限时在 best_effort 模式下仅跳过该表上下文。
    translation_table_context_max_table_chars: int = Field(default=64_000, ge=1024, le=2_000_000)
    # 进程内大文档复核不可变 ReviewManifest 有界 LRU 缓存容量；设为 0 时立即旁路缓存。
    review_manifest_cache_size: int = Field(default=16, ge=0, le=128)
    # 单文件删除预留（deletion_claim）租约时长（秒），超期后允许接管续删以恢复中断删除。
    file_deletion_claim_lease_seconds: int = Field(default=300, ge=10, le=86_400)
    # 任务级 deleting 状态租约时长（秒），超期后允许管理员经原接口接管续删。
    document_job_deletion_lease_seconds: int = Field(default=300, ge=10, le=86_400)
    # 孤儿产物扫描与对账最小宽限期（秒），避免误伤正在上传或执行中的活跃对象。
    orphan_reconciliation_grace_seconds: int = Field(default=3600, ge=0, le=2_592_000)
    # 已取消任务外部工作未对账完成（pending_settlement）的告警阈值（秒）。
    cancellation_settlement_alert_after_seconds: int = Field(default=600, ge=30, le=86_400)
    # API 进程启动恢复执行模式：background（默认后台追踪）、blocking（监听前同步完成）、disabled（禁用）。
    startup_recovery_mode: Literal["background", "blocking", "disabled"] = "background"
    # 是否将启动恢复未就绪纳入 /health/ready 阻断项（默认关闭，按部署显式开启）。
    startup_recovery_gate_ready: bool = False
    # 启动恢复集群协调租约超时时长（秒），获锁实例崩溃后超期自动允许接管。
    startup_recovery_lock_ttl_seconds: int = Field(default=120, ge=10, le=3600)
    # 启动恢复成功后的短冷却窗口（秒）；0 表示关闭冷却，避免滚动发布短时间内重复投递。
    startup_recovery_cooldown_seconds: int = Field(default=30, ge=0, le=600)
    # API 停机等待后台启动恢复线程协作退出的最大宽限期（秒）。
    startup_recovery_shutdown_timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)
    # 单轮启动恢复最多扫描处理的任务数上限；0 表示不限制，超出部分交由周期扫尾持续接管。
    startup_recovery_max_jobs_per_run: int = Field(default=500, ge=0, le=10_000)
    # 集群锁保护的低频周期扫尾开关与参数；仅在 celery 模式且未禁用启动恢复时启后台线程。
    periodic_recovery_sweep_enabled: bool = True
    periodic_recovery_sweep_interval_seconds: int = Field(default=60, ge=0, le=3600)
    periodic_recovery_sweep_lock_ttl_seconds: int = Field(default=120, ge=30, le=3600)
    periodic_recovery_sweep_cooldown_seconds: int = Field(default=45, ge=0, le=3600)
    periodic_recovery_sweep_queued_grace_seconds: int = Field(default=60, ge=10, le=86_400)
    periodic_recovery_sweep_max_jobs_per_run: int = Field(default=100, ge=1, le=2000)
    # 主任务单阶段执行租约时长（秒），阻止多 Worker 并发执行上传/下载/IR 转换/渲染。
    document_job_stage_lease_seconds: int = Field(default=90, ge=15, le=900)
    # 阶段执行租约后台心跳续租间隔（秒）；0 表示关闭后台心跳线程（便于确定性单测）。
    document_job_stage_lease_renew_interval_seconds: int = Field(default=30, ge=0, le=300)
    # Celery 命中活跃阶段租约让出后的最大延时续投间隔（秒）。
    document_job_stage_lease_retry_max_delay_seconds: int = Field(default=30, ge=5, le=300)
    # 物理上不可安全拆分的单个超限受保护翻译单元策略：默认原样保留并记录非阻断警告，strict 则失败关闭。
    translation_oversized_item_policy: Literal["split_or_preserve", "strict"] = "split_or_preserve"
    # 单个超长翻译单元允许内部拆分的最大分片数硬上限。
    translation_max_chunks_per_item: int = Field(default=32, ge=2, le=256)
    ai_provider_config_path: str = "var/config/ai_provider_config.json"
    translation_debug_archive_enabled: bool = False
    translation_debug_archive_retention_days: int = 1
    translation_max_pages: int = 20
    translation_max_chars: int = 60_000
    translation_terms_path: str = "resources/term_rules/translation_terms.csv"
    default_translation_term_version_id: str = "en2zh@v1"
    default_template_id: str = "default"
    templates_manifest_path: str = BUNDLED_TEMPLATE_MANIFEST
    templates_storage_path: str = "var/config/templates"
    template_state_path: str = "var/config/template_state.json"
    term_rules_seed_path: str = "resources/term_rules/term_rules.v2.yaml"
    term_rules_store_path: str = "var/config/term_rules_store.json"
    term_rules_runtime_yaml_path: str = "var/config/runtime_subscripts_dictionary.yaml"

    def allows_table_value_pdf_binding(self, tenant_id: str, company_id: str) -> bool:
        """使用任务的持久化归属限定自动绑定和新同包核定。"""
        return (
            self.document_table_value_pdf_binding_enabled
            and (tenant_id, company_id) in self.document_table_value_pdf_binding_company_allowlist
        )

    def word_preview_policy(self):
        """只把非敏感策略固化进新任务；部署路径及 launcher 指纹不进入快照。"""
        from app.services.preview.models import PreviewPolicy
        return PreviewPolicy(**{name: getattr(self, "word_preview_" + name)
                                for name in PreviewPolicy.model_fields if name != "schema_version"})

    def page_quality_policy(self):
        """校验服务端页面策略及同次预览预算，再冻结到新任务快照。"""
        from app.services.preview.page_quality import PageQualityPolicy
        policy = PageQualityPolicy.model_validate_json(self.page_quality_policy_json)
        preview = self.word_preview_policy()
        if policy.enabled:
            if (policy.profile_id, policy.profile_sha256) != (preview.profile_id, preview.profile_sha256):
                raise ValueError("页面观测与预览必须使用相同 profile。")
            budget = policy.render_budget_seconds + policy.observe_budget_seconds + policy.registration_budget_seconds
            if budget > preview.timeout_seconds:
                raise ValueError("页面观测预算总和不能超过原预览 attempt 超时。")
        return policy

    @property
    def root_dir(self) -> Path:
        return REPO_ROOT

    @property
    def production_like(self) -> bool:
        """生产或公开部署；启动护栏、就绪门禁和 Worker 依赖检查共用此判断。"""
        return (self.app_env.strip().lower() not in NON_PRODUCTION_ENVS
                or self.public_deployment_mode == "single_tenant_public")

    @property
    def data_path(self) -> Path:
        return (self.root_dir / self.data_dir).resolve()

    @property
    def jobs_dir(self) -> Path:
        return self.data_path / "jobs"

    @property
    def tmp_dir(self) -> Path:
        return self.data_path / "tmp"

    @property
    def jobs_metadata_database_file(self) -> Path:
        return self._resolve_runtime_data_path(self.jobs_metadata_database_path, "metadata.sqlite3")

    @property
    def jobs_artifact_object_store_dir(self) -> Path:
        return self._resolve_runtime_data_path(self.jobs_artifact_object_store_path, "object_artifacts")

    def _resolve_config_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path)
        if candidate.is_absolute():
            return candidate
        return (self.root_dir / candidate).resolve()

    @property
    def jobs_mysql_ssl_ca_file_path(self) -> Path | None:
        """返回 MySQL TLS CA 证书绝对路径；未配置时返回 None。"""

        raw_path = self.jobs_mysql_ssl_ca_path.strip()
        if not raw_path:
            return None
        return self._resolve_config_path(raw_path)

    @property
    def auth_internal_users_file_path(self) -> Path | None:
        """返回内部账号配置文件绝对路径；未配置文件入口时返回 None。"""

        raw_path = self.auth_internal_users_file.strip()
        if not raw_path:
            return None
        return self._resolve_config_path(raw_path)

    @property
    def auth_internal_users_source_label(self) -> str:
        """返回当前内部账号配置来源名称，用于错误信息。"""

        if self.auth_internal_users_file.strip():
            return "AUTH_INTERNAL_USERS_FILE"
        return "AUTH_INTERNAL_USERS_JSON"

    def read_auth_internal_users_json(self) -> str:
        """读取内部账号配置；优先读取文件，兼容旧的 JSON 环境变量。"""

        file_path = self.auth_internal_users_file_path
        if file_path is None:
            return self.auth_internal_users_json
        return file_path.read_text(encoding="utf-8")

    def _resolve_runtime_data_path(self, raw_path: str, fallback_relative_to_data: str) -> Path:
        candidate = Path(raw_path)
        if candidate.is_absolute():
            return candidate
        raw_text = raw_path.strip()
        if raw_text.startswith("var/"):
            suffix = raw_text[len("var/"):]
            return (self.data_path / suffix).resolve()
        return (self.data_path / fallback_relative_to_data).resolve()

    @property
    def cors_origins(self) -> list[str]:
        origins: list[str] = []
        for raw_item in self.app_cors_origins.split(","):
            item = raw_item.strip()
            if not item:
                continue
            parsed = urlsplit(item)
            normalized = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
            if normalized not in origins:
                origins.append(normalized)
        return origins

    @property
    def effective_api_docs_enabled(self) -> bool:
        """生产或公开部署默认关闭 /docs、/redoc 与 /openapi.json，本地 dev/test 默认开启。"""
        if self.app_enable_api_docs is not None:
            return self.app_enable_api_docs
        return not self.production_like

    @property
    def parsed_translation_provider_allowed_private_hosts(self) -> tuple[str, ...]:
        """解析运维显式放行的私有翻译模型主机白名单（去重小写）。"""

        hosts: list[str] = []
        for raw_item in self.translation_provider_allowed_private_hosts.split(","):
            normalized = raw_item.strip().lower().strip("[]").rstrip(".")
            if normalized and normalized not in hosts:
                hosts.append(normalized)
        return tuple(hosts)

    @property
    def bundled_template_seed(self) -> BundledTemplateSeed | None:
        """读取仓库内置默认绑定。部署自定义清单由模板服务处理。"""

        try:
            return resolve_bundled_template_seed(self.root_dir)
        except FileNotFoundError:
            return None

    @property
    def template_candidates(self) -> tuple[Path, ...]:
        seed = self.bundled_template_seed
        return (seed.template_path,) if seed is not None else ()

    @property
    def layout_config_candidates(self) -> tuple[Path, ...]:
        seed = self.bundled_template_seed
        return (seed.layout_config_path,) if seed is not None else ()

    @property
    def subscript_config_candidates(self) -> tuple[Path, ...]:
        return (
            self.term_rules_runtime_yaml_file,
            self.root_dir / "resources" / "term_rules" / "subscripts_dictionary.yaml",
        )

    @property
    def templates_manifest_file(self) -> Path:
        return self._resolve_config_path(self.templates_manifest_path)

    @property
    def templates_storage_dir(self) -> Path:
        return self._resolve_runtime_data_path(self.templates_storage_path, "config/templates")

    @property
    def template_state_file(self) -> Path:
        return self._resolve_runtime_data_path(self.template_state_path, "config/template_state.json")

    @property
    def term_rules_seed_file(self) -> Path:
        return self._resolve_config_path(self.term_rules_seed_path)

    @property
    def term_rules_store_file(self) -> Path:
        return self._resolve_runtime_data_path(self.term_rules_store_path, "config/term_rules_store.json")

    @property
    def term_rules_runtime_yaml_file(self) -> Path:
        return self._resolve_runtime_data_path(self.term_rules_runtime_yaml_path, "config/runtime_subscripts_dictionary.yaml")

    @property
    def translation_terms_file(self) -> Path:
        return self._resolve_config_path(self.translation_terms_path)

    @property
    def ai_provider_config_file(self) -> Path:
        return self._resolve_runtime_data_path(self.ai_provider_config_path, "config/ai_provider_config.json")

    @property
    def mineru_config_file(self) -> Path:
        """返回 API 与 Worker 共享的 MinerU 运行时配置文件。"""

        return self.data_path / "config" / "mineru_config.json"

    @property
    def default_template_path(self) -> Path | None:
        for candidate in self.template_candidates:
            if candidate.is_file():
                return candidate.resolve()
        return None

    @property
    def layout_config_path(self) -> Path | None:
        for candidate in self.layout_config_candidates:
            if candidate.is_file():
                return candidate.resolve()
        return None

    @property
    def subscript_config_path(self) -> Path | None:
        for candidate in self.subscript_config_candidates:
            if candidate.exists():
                return candidate.resolve()
        return None

    @field_validator("poppler_linux_max_memory_bytes")
    @classmethod
    def _validate_poppler_linux_max_memory_bytes(cls, value: int) -> int:
        min_bytes = 64 * 1024 * 1024
        if 0 < value < min_bytes:
            raise ValueError(
                f"POPPLER_LINUX_MAX_MEMORY_BYTES 必须为 0（关闭）或至少 {min_bytes} bytes（64 MiB）。"
            )
        return value

    @property
    def effective_auth_cookie_secure(self) -> bool:
        """解析认证 Cookie 是否启用 Secure 属性：显式配置优先，默认在近生产部署强制启用。"""

        if self.auth_cookie_secure is not None:
            return self.auth_cookie_secure
        return self.production_like

    @field_validator("auth_cookie_secure", mode="before")
    @classmethod
    def _normalize_optional_cookie_secure(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("auth_access_cookie_name", "auth_refresh_cookie_name", "auth_csrf_cookie_name")
    @classmethod
    def _validate_auth_cookie_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not _COOKIE_NAME_PATTERN.fullmatch(cleaned):
            raise ValueError("认证 Cookie 名称必须为 1..64 位 ASCII 字母、数字或 ._- 字符。")
        return cleaned

    @field_validator("auth_cookie_domain")
    @classmethod
    def _validate_auth_cookie_domain(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if (
            len(cleaned) > 253
            or not cleaned.isascii()
            or not _COOKIE_DOMAIN_PATTERN.fullmatch(cleaned)
        ):
            raise ValueError("AUTH_COOKIE_DOMAIN 必须为空（Host-Only）或合法 ASCII 域名（不含协议、端口、分号或空白）。")
        return cleaned.lower()

    @field_validator("pdf_sandbox_url")
    @classmethod
    def _validate_pdf_sandbox_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not cleaned:
            return ""
        if not cleaned.isascii() or any(ch.isspace() for ch in cleaned):
            raise ValueError("PDF_SANDBOX_URL 必须为合法 ASCII HTTP(S) 基址，不能包含空白字符。")
        parsed = urlsplit(cleaned)
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("PDF_SANDBOX_URL 包含非法端口号。") from exc
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("PDF_SANDBOX_URL 必须使用 http:// 或 https:// 协议并包含有效主机名。")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("PDF_SANDBOX_URL 禁止内嵌认证凭据（userinfo），请使用 PDF_SANDBOX_TOKEN。")
        if parsed.query or parsed.fragment:
            raise ValueError("PDF_SANDBOX_URL 禁止包含 query 或 fragment。")
        if "\\" in parsed.path or ".." in parsed.path.split("/"):
            raise ValueError("PDF_SANDBOX_URL 路径非法。")
        return cleaned

    @field_validator("pdf_sandbox_token")
    @classmethod
    def _validate_pdf_sandbox_token(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        if (
            len(cleaned) < 16
            or len(cleaned) > 256
            or not cleaned.isascii()
            or any(ord(ch) < 33 or ord(ch) > 126 for ch in cleaned)
        ):
            raise ValueError("PDF_SANDBOX_TOKEN 非空时必须为 16..256 位可见 ASCII 字符（不含空白或控制字符）。")
        return cleaned

    @model_validator(mode="after")
    def _validate_pdf_sandbox_settings(self) -> "Settings":
        if self.pdf_sandbox_backend == "remote" and not self.pdf_sandbox_url:
            raise ValueError("PDF_SANDBOX_BACKEND=remote 时必须配置 PDF_SANDBOX_URL。")
        return self

    @model_validator(mode="after")
    def _validate_auth_cookie_settings(self) -> "Settings":
        names = {
            self.auth_access_cookie_name,
            self.auth_refresh_cookie_name,
            self.auth_csrf_cookie_name,
        }
        if len(names) != 3:
            raise ValueError("AUTH_ACCESS_COOKIE_NAME、AUTH_REFRESH_COOKIE_NAME 与 AUTH_CSRF_COOKIE_NAME 必须互不相同。")
        if self.auth_cookie_samesite == "none" and not self.effective_auth_cookie_secure:
            raise ValueError("AUTH_COOKIE_SAMESITE=none 时必须启用 Secure（AUTH_COOKIE_SECURE=true）。")
        if self.auth_refresh_token_expire_minutes < self.auth_cookie_access_token_expire_minutes:
            raise ValueError("AUTH_REFRESH_TOKEN_EXPIRE_MINUTES 不能小于 AUTH_COOKIE_ACCESS_TOKEN_EXPIRE_MINUTES。")
        return self

    @field_validator("app_cors_origins")
    @classmethod
    def _validate_app_cors_origins(cls, value: str) -> str:
        for raw_item in value.split(","):
            item = raw_item.strip()
            if not item:
                continue
            if "*" in item:
                raise ValueError(
                    "APP_CORS_ORIGINS 不允许包含通配符 *（服务已启用 allow_credentials=True）。"
                )
            if any(ch.isspace() for ch in item):
                raise ValueError(f"APP_CORS_ORIGINS 包含空白字符：{item!r}。")
            parsed = urlsplit(item)
            try:
                _ = parsed.port
            except ValueError as exc:
                raise ValueError(f"APP_CORS_ORIGINS 包含非法端口：{item!r}。") from exc
            if (
                parsed.scheme.lower() not in {"http", "https"}
                or not parsed.netloc
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path != ""
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(f"APP_CORS_ORIGINS 包含非法 Origin（不可含路径、尾斜杠或查询参数）：{item!r}。")
        return value

    @field_validator("auth_jwt_issuer", "auth_jwt_audience")
    @classmethod
    def _validate_jwt_claim_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("AUTH_JWT_ISSUER 与 AUTH_JWT_AUDIENCE 不能为空白。")
        return cleaned

    @field_validator("auth_login_trusted_proxies")
    @classmethod
    def _validate_auth_login_trusted_proxies(cls, value: str) -> str:
        from app.services.auth.rate_limit import parse_trusted_proxy_networks

        parse_trusted_proxy_networks(value)
        return value

    @property
    def parsed_auth_login_trusted_proxies(self):
        from app.services.auth.rate_limit import parse_trusted_proxy_networks

        return parse_trusted_proxy_networks(self.auth_login_trusted_proxies)

    @property
    def allowed_mineru_result_hosts(self) -> tuple[str, ...]:
        return self._parse_host_allowlist(self.mineru_result_host_allowlist)

    @property
    def allowed_mineru_upload_hosts(self) -> tuple[str, ...]:
        return self._parse_host_allowlist(self.mineru_upload_host_allowlist)

    @staticmethod
    def _parse_host_allowlist(raw_allowlist: str) -> tuple[str, ...]:
        hosts: list[str] = []
        for item in raw_allowlist.split(","):
            host = item.strip().lower()
            if host and host not in hosts:
                hosts.append(host)
        return tuple(hosts)

    @property
    def effective_translation_table_context_mode(self) -> Literal["off", "best_effort", "strict"]:
        """解析生效的表格翻译上下文三态策略，兼容旧布尔开关。"""
        if "translation_table_context_mode" in self.model_fields_set:
            return self.translation_table_context_mode
        if self.translation_table_context_enabled is not None:
            return "best_effort" if self.translation_table_context_enabled else "off"
        return self.translation_table_context_mode

    @model_validator(mode="after")
    def _validate_stage_lease_config(self) -> "Settings":
        if (
            self.document_job_stage_lease_renew_interval_seconds > 0
            and self.document_job_stage_lease_renew_interval_seconds >= self.document_job_stage_lease_seconds
        ):
            raise ValueError(
                "DOCUMENT_JOB_STAGE_LEASE_RENEW_INTERVAL_SECONDS 必须小于 DOCUMENT_JOB_STAGE_LEASE_SECONDS。"
            )
        if (
            self.translation_provider_batch_lease_renew_interval_seconds > 0
            and self.translation_provider_batch_lease_renew_interval_seconds
            >= self.translation_provider_batch_lease_seconds
        ):
            raise ValueError(
                "TRANSLATION_PROVIDER_BATCH_LEASE_RENEW_INTERVAL_SECONDS 必须小于 "
                "TRANSLATION_PROVIDER_BATCH_LEASE_SECONDS。"
            )
        if 0 < self.translation_batch_queued_stale_seconds < 30:
            raise ValueError("TRANSLATION_BATCH_QUEUED_STALE_SECONDS 必须为 0（关闭）或不小于 30 秒。")
        if 0 < self.periodic_recovery_sweep_interval_seconds < 15:
            raise ValueError("PERIODIC_RECOVERY_SWEEP_INTERVAL_SECONDS 必须为 0（关闭）或不小于 15 秒。")
        return self

    def image_resource_budget(self):
        """构造入库与渲染共用的不可变图片资源预算。"""
        from app.services.document_ir.mineru_package import ImageResourceBudget

        return ImageResourceBudget(
            max_image_pixels=self.image_max_pixels,
            max_image_width=self.image_max_width,
            max_image_height=self.image_max_height,
            max_image_decoded_bytes=self.image_max_decoded_bytes,
            max_image_group_bytes=self.image_max_group_bytes,
            max_docx_media_bytes=self.docx_max_media_bytes,
        )
