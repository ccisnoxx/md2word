"""第一批零 DDL 可靠性加固专项测试：阶段租约执行围栏、翻译批次续租、恢复锁续租与 Lifespan 关闭保护。"""

from __future__ import annotations

import ast
from datetime import timedelta
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.runtime import AppRuntime
from app.core.coordination.distributed_lease import (
    DistributedLeaseAcquireAttempt,
    DistributedLeaseConflict,
    DistributedLeaseGuard,
    DistributedLeaseRecord,
    DistributedLeaseRepositoryProtocol,
)
from app.core.startup_guard import build_sanitized_startup_config_summary
from app.domains.document_jobs.models import (
    DocumentJobRecord,
    DocumentJobStageLease,
    DocumentJobTranslationBatchRecord,
)
from app.domains.document_jobs.recovery import (
    PERIODIC_RECOVERY_SWEEP_LOCK_NAME,
    STARTUP_RECOVERY_FULL_LOCK_NAME,
)
from app.domains.document_jobs.stage_lease import StageLeaseClaimResult, StageLeaseGuard
from app.domains.document_jobs.translation_execution.lease import TranslationBatchLeaseGuard
from app.domains.document_jobs.workflow import TranslationRootPlan
from app.domains.files.cleanup_lock import (
    FileRetentionCleanupLockConflict,
    FileRetentionCleanupLockRecord,
    FileRetentionCleanupLockRepositoryProtocol,
    LockAcquireAttempt,
)
from app.domains.files.models import DocumentFileRecord
from app.domains.resources.models import utc_now
from app.domains.translation.document_ir_translator import (
    DocumentIRTranslationService,
    TranslationLeaseLostError,
)
from app.domains.translation.models import TranslationProviderRequest, TranslationProviderResult, TranslationTextItem
from app.main import build_runtime, create_app
from app.services.document_ir.models import DocumentIR, DocumentIRBlock, DocumentIRMetadata, DocumentIRPage
from tests.test_fastapi_jobs_backend import build_auth_users_json


class _VirtualClock:
    """确定性虚拟单调时钟，避免依赖真实 sleep 验证租约过期与刷新间隔。"""

    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class _StubQueue:
    def __init__(self) -> None:
        self.enqueued: list[str] = []

    def enqueue(self, job_id: str, *, trace_id: str | None, run_inline: bool = True, task_id: str | None = None) -> str:
        self.enqueued.append(job_id)
        return task_id or f"task:{job_id}"


def _make_runtime(tmp_dir: str, **overrides):
    settings = Settings(
        data_dir=tmp_dir,
        jobs_repository_backend=overrides.pop("jobs_repository_backend", "database"),
        document_jobs_worker_backend=overrides.pop("document_jobs_worker_backend", "disabled"),
        startup_recovery_mode=overrides.pop("startup_recovery_mode", "disabled"),
        auth_jwt_secret_key=overrides.pop("auth_jwt_secret_key", "test-jwt-secret"),
        auth_internal_users_file="",
        auth_internal_users_json=overrides.pop("auth_internal_users_json", build_auth_users_json()),
        **overrides,
    )
    return build_runtime(settings, initialize=True)


def _make_job(
    job_id: str = "docjob_b1_01",
    *,
    status: str = "running",
    stage: str = "parsing",
    mode: str = "direct_pdf_to_word",
    source_file_id: str = "file_src_b1",
    source_document_ir_file_id: str | None = None,
    created_at=None,
    updated_at=None,
) -> DocumentJobRecord:
    now = utc_now()
    return DocumentJobRecord(
        id=job_id,
        tenant_id="tenant_default",
        company_id="company_default",
        created_by="user_1",
        source_file_id=source_file_id,
        mode=mode,
        document_language="en",
        status=status,
        stage=stage,
        retry_count=0,
        template_version_id="default@v1",
        term_version_id="en2zh@v1" if mode != "direct_pdf_to_word" else None,
        source_document_ir_file_id=source_document_ir_file_id,
        timeout_at=now + timedelta(minutes=30),
        created_at=created_at or now,
        updated_at=updated_at or now,
    )


class StageLeaseExecutionFencingTests(unittest.TestCase):
    """覆盖 AC-1：StageLeaseGuard 本地单调时钟围栏、不可恢复失守与 MinerU 上传前 fail-closed 强校验。"""

    def test_stage_lease_non_recoverable_error_sets_lease_lost_and_sanitizes_log(self) -> None:
        now = utc_now()
        job = _make_job(stage="rendering")
        lease = DocumentJobStageLease(
            generation=0,
            stage="rendering",
            subphase="rendering",
            lease_owner="worker-a",
            lease_token="stl_tok_1",
            fencing_token=1,
            acquired_at=now,
            heartbeat_at=now,
            expires_at=now + timedelta(seconds=60),
        )
        claimed = StageLeaseClaimResult(acquired=True, job=job.model_copy(update={"stage_lease": lease}), lease=lease)

        for fatal_error in (
            RuntimeError("MySQL 连接池已关闭: mysql://secret_user:secret_pw@127.0.0.1/db"),
            FileNotFoundError("临时目录已销毁: secret_token_xyz"),
        ):
            with self.subTest(error=type(fatal_error).__name__):
                repo = Mock()
                repo.claim_document_job_stage_lease.return_value = claimed
                repo.renew_document_job_stage_lease.side_effect = fatal_error
                guard = StageLeaseGuard(
                    repo,
                    job,
                    allowed_stages={"rendering"},
                    subphase="rendering",
                    ttl_seconds=60,
                    renew_interval_seconds=0,
                    lease_owner="worker-a",
                    trace_id="trace-fatal",
                )
                with self.assertLogs("system", level="WARNING") as captured:
                    with guard:
                        with patch.object(guard._stop_event, "wait", side_effect=[False, False]):
                            guard._heartbeat_loop()
                        self.assertTrue(guard.lease_lost.is_set())
                        self.assertTrue(guard.should_abort())
                        self.assertFalse(guard.ensure_lease_active())
                self.assertEqual(repo.renew_document_job_stage_lease.call_count, 1)
                joined_logs = "\n".join(captured.output)
                self.assertNotIn("secret_pw", joined_logs)
                self.assertNotIn("secret_token_xyz", joined_logs)

    def test_stage_lease_transient_errors_past_local_deadline_trigger_lease_lost(self) -> None:
        clock = _VirtualClock(100.0)
        now = utc_now()
        job = _make_job(stage="parsing")
        lease = DocumentJobStageLease(
            generation=0,
            stage="parsing",
            subphase="mineru_upload",
            lease_owner="worker-a",
            lease_token="stl_tok_2",
            fencing_token=1,
            acquired_at=now,
            heartbeat_at=now,
            expires_at=now + timedelta(seconds=90),
        )
        claimed = StageLeaseClaimResult(acquired=True, job=job.model_copy(update={"stage_lease": lease}), lease=lease)
        repo = Mock()
        repo.claim_document_job_stage_lease.return_value = claimed
        repo.renew_document_job_stage_lease.side_effect = ConnectionError("transient db blip")

        guard = StageLeaseGuard(
            repo,
            job,
            allowed_stages={"parsing"},
            subphase="mineru_upload",
            ttl_seconds=90,
            renew_interval_seconds=0,
            lease_owner="worker-a",
            monotonic_fn=clock,
        )
        with guard:
            # 30s 时续租遇到可恢复异常：仍在本地安全截止线（85s）内，记录连续失败但尚未触发本地过期。
            clock.advance(30.0)
            with patch.object(guard._stop_event, "wait", side_effect=[False, True]):
                guard._heartbeat_loop()
            self.assertEqual(guard.consecutive_renew_failures, 1)
            self.assertFalse(guard.lease_lost.is_set())
            self.assertFalse(guard.should_abort())

            # 再推进 56s（总计 86s >= 85s 本地红线），即便心跳线程未再返回，should_abort() 立即判定失守。
            clock.advance(56.0)
            self.assertTrue(guard.should_abort())
            self.assertTrue(guard.lease_lost.is_set())
            self.assertFalse(guard.ensure_lease_active())

    def test_stage_lease_ensure_active_avoids_redundant_renew_and_recovers_after_transient_error(self) -> None:
        clock = _VirtualClock(200.0)
        now = utc_now()
        job = _make_job(stage="ir_converting")
        lease = DocumentJobStageLease(
            generation=0,
            stage="ir_converting",
            subphase="ir_converting",
            lease_owner="worker-b",
            lease_token="stl_tok_3",
            fencing_token=1,
            acquired_at=now,
            heartbeat_at=now,
            expires_at=now + timedelta(seconds=90),
        )
        claimed = StageLeaseClaimResult(acquired=True, job=job.model_copy(update={"stage_lease": lease}), lease=lease)
        repo = Mock()
        repo.claim_document_job_stage_lease.return_value = claimed
        repo.renew_document_job_stage_lease.side_effect = [ConnectionError("blip"), claimed.job]

        guard = StageLeaseGuard(
            repo,
            job,
            allowed_stages={"ir_converting"},
            subphase="ir_converting",
            ttl_seconds=90,
            renew_interval_seconds=30,
            lease_owner="worker-b",
            monotonic_fn=clock,
        )
        # 仅测同步检查路径：将 renew_interval 设 0 不启后台线程，阈值回退 ttl/3=30s。
        guard._renew_interval_seconds = 0
        with guard:
            # 刚获取租约后（elapsed=5s < 30s），ensure_lease_active(force_renew=False) 不触发额外 DB 续租。
            clock.advance(5.0)
            self.assertTrue(guard.ensure_lease_active(force_renew=False))
            self.assertEqual(repo.renew_document_job_stage_lease.call_count, 0)

            # 超过 30s 后首次同步续租遇短暂异常（尚未越红线），记录失败计数；随后下一次调用立即补续并恢复清零。
            clock.advance(30.0)
            self.assertTrue(guard.ensure_lease_active(force_renew=False))
            self.assertEqual(guard.consecutive_renew_failures, 1)
            self.assertTrue(guard.ensure_lease_active(force_renew=False))
            self.assertEqual(guard.consecutive_renew_failures, 0)
            self.assertEqual(repo.renew_document_job_stage_lease.call_count, 2)

    def test_mineru_upload_aborts_fail_closed_when_pre_upload_renew_fails_or_rejected(self) -> None:
        for scenario, renew_effect in (
            ("lease_rejected_none", lambda *args, **kwargs: None),
            ("db_connection_error", ConnectionError("db unreachable")),
        ):
            with self.subTest(scenario=scenario), TemporaryDirectory() as tmp:
                runtime = _make_runtime(
                    tmp,
                    document_job_stage_lease_seconds=90,
                    document_job_stage_lease_renew_interval_seconds=0,
                )
                try:
                    source_file = runtime.file_upload_service.register_generated_content(
                        tenant_id="tenant_default",
                        company_id="company_default",
                        job_id="docjob_mineru_fc",
                        created_by="user_1",
                        file_type="source_pdf",
                        filename="sample.pdf",
                        mime_type="application/pdf",
                        content=b"%PDF-1.4\n%fake\n",
                    )
                    job = runtime.document_job_repository.create_document_job(
                        _make_job(
                            job_id="docjob_mineru_fc",
                            status="running",
                            stage="parsing",
                            source_file_id=source_file.id,
                        )
                    )
                    fake_client = Mock()
                    runtime.document_job_execution_service.mineru.mineru_client_factory = lambda: fake_client

                    with patch.object(
                        runtime.document_job_repository,
                        "renew_document_job_stage_lease",
                        side_effect=renew_effect,
                    ):
                        result = runtime.document_job_execution_service.mineru.run_parse(job, trace_id="trace-fc")

                    fake_client.upload_files_batch.assert_not_called()
                    self.assertNotEqual(result.status, "failed")
                    latest = runtime.document_job_repository.get_document_job(job.id)
                    assert latest is not None
                    self.assertEqual(latest.status, "running")
                    self.assertIsNone(latest.mineru_batch_id)
                finally:
                    runtime.close()

    def test_ir_conversion_lease_abort_db_read_error_does_not_fail_job(self) -> None:
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                document_job_stage_lease_seconds=90,
                document_job_stage_lease_renew_interval_seconds=0,
            )
            try:
                raw_file = runtime.file_upload_service.register_generated_content(
                    tenant_id="tenant_default",
                    company_id="company_default",
                    job_id="docjob_ir_abort",
                    created_by="user_1",
                    file_type="mineru_raw_result",
                    filename="mineru_raw_result.zip",
                    mime_type="application/zip",
                    content=b"PK\x05\x06" + b"\x00" * 18,
                )
                job = runtime.document_job_repository.create_document_job(
                    _make_job(
                        job_id="docjob_ir_abort",
                        status="running",
                        stage="ir_converting",
                    ).model_copy(update={"mineru_raw_result_file_id": raw_file.id})
                )
                lease_expired = False
                db_down = False
                orig_get_job = runtime.document_job_repository.get_document_job

                def _flaky_get_job(job_id: str):
                    if db_down:
                        raise ConnectionError("db unavailable during abort")
                    return orig_get_job(job_id)

                fake_image = SimpleNamespace(
                    asset_id="img_1",
                    stored_name="fig1.png",
                    mime_type="image/png",
                    content=b"png-bytes",
                    source_path="images/fig1.png",
                    block_id="blk_1",
                    normalized_from=None,
                    pdf_fallback=None,
                    page_raster=None,
                )
                fake_doc = SimpleNamespace(
                    metadata=SimpleNamespace(
                        mineru_validation_input=None,
                        table_structure_reviews=[],
                        table_placeholders=[],
                    ),
                    assets=[],
                )
                fake_result = SimpleNamespace(
                    document=fake_doc,
                    validation_report=None,
                    image_assets=[fake_image],
                    table_reference_assets=[],
                    table_placeholder_assets=[],
                )

                def _convert_zip_and_drop_db(*args, **kwargs):
                    nonlocal lease_expired, db_down
                    # 模拟 convert_zip 结束后本地租约越过红线且 DB 断连，验证主动让出不会落入 fail_stage_attempt。
                    lease_expired = True
                    db_down = True
                    return fake_result

                exec_service = runtime.document_job_execution_service
                with (
                    patch.object(StageLeaseGuard, "_is_locally_expired", side_effect=lambda: lease_expired),
                    patch.object(exec_service.document_ir_service, "convert_zip", side_effect=_convert_zip_and_drop_db),
                    patch.object(runtime.document_job_repository, "get_document_job", side_effect=_flaky_get_job),
                    patch.object(exec_service.file_service, "register_generated_content") as mock_register,
                    patch.object(exec_service.lifecycle, "fail_stage_attempt") as mock_fail,
                ):
                    returned = exec_service.execute_job(job.id, trace_id="trace-ir-abort")

                mock_register.assert_not_called()
                mock_fail.assert_not_called()
                self.assertEqual(returned.status, "running")
                db_down = False
                persisted = runtime.document_job_repository.get_document_job(job.id)
                assert persisted is not None
                self.assertEqual(persisted.status, "running")
                self.assertEqual(persisted.stage, "ir_converting")
            finally:
                runtime.close()

    def test_ir_conversion_cas_miss_db_read_error_does_not_fail_job(self) -> None:
        """IR 转换写回 CAS 返回 None 且紧随的 get_document_job 遭遇 DB 断连时，不应误入 fail_stage_attempt。"""
        for mode in ("en2zh_pdf_to_word", "direct_pdf_to_word"):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                runtime = _make_runtime(
                    tmp,
                    document_job_stage_lease_seconds=90,
                    document_job_stage_lease_renew_interval_seconds=0,
                )
                try:
                    job_id = f"docjob_ir_cas_{mode}"
                    raw_file = runtime.file_upload_service.register_generated_content(
                        tenant_id="tenant_default",
                        company_id="company_default",
                        job_id=job_id,
                        created_by="user_1",
                        file_type="mineru_raw_result",
                        filename="mineru_raw_result.zip",
                        mime_type="application/zip",
                        content=b"PK\x05\x06" + b"\x00" * 18,
                    )
                    job = runtime.document_job_repository.create_document_job(
                        _make_job(
                            job_id=job_id,
                            status="running",
                            stage="ir_converting",
                            mode=mode,
                        ).model_copy(update={"mineru_raw_result_file_id": raw_file.id})
                    )
                    document_ir = DocumentIR(
                        metadata=DocumentIRMetadata(
                            job_id=job.id,
                            source_file_id=job.source_file_id,
                            document_language=job.document_language,
                        ),
                        pages=[DocumentIRPage(index=0, width=595.0, height=842.0)],
                        blocks=[
                            DocumentIRBlock(
                                id="b1",
                                type="paragraph",
                                order=0,
                                page_index=0,
                                text="cas miss probe",
                            )
                        ],
                    )
                    fake_result = SimpleNamespace(
                        document=document_ir,
                        validation_report=None,
                        image_assets=[],
                        table_reference_assets=[],
                        table_placeholder_assets=[],
                    )

                    db_down = False
                    db_error_hits = 0
                    orig_get_job = runtime.document_job_repository.get_document_job

                    def _flaky_get_job(target_job_id: str):
                        nonlocal db_error_hits
                        if db_down:
                            db_error_hits += 1
                            raise ConnectionError("db unavailable after cas miss")
                        return orig_get_job(target_job_id)

                    def _cas_miss_and_drop_db(*args, **kwargs):
                        nonlocal db_down
                        db_down = True
                        return None

                    exec_service = runtime.document_job_execution_service
                    cas_patch = (
                        patch.object(exec_service, "_register_source_ir_record", side_effect=_cas_miss_and_drop_db)
                        if mode == "en2zh_pdf_to_word"
                        else patch.object(
                            runtime.document_job_repository,
                            "update_document_job_if_current",
                            side_effect=_cas_miss_and_drop_db,
                        )
                    )
                    with (
                        patch.object(exec_service.document_ir_service, "convert_zip", return_value=fake_result),
                        patch.object(runtime.document_job_repository, "get_document_job", side_effect=_flaky_get_job),
                        patch.object(exec_service.lifecycle, "fail_stage_attempt") as mock_fail,
                        cas_patch,
                    ):
                        returned = exec_service.execute_job(job.id, trace_id=f"trace-cas-{mode}")

                    self.assertEqual(db_error_hits, 1)
                    mock_fail.assert_not_called()
                    self.assertEqual(returned.id, job.id)
                    self.assertEqual(returned.status, "running")
                    db_down = False
                    persisted = runtime.document_job_repository.get_document_job(job.id)
                    assert persisted is not None
                    self.assertEqual(persisted.status, "running")
                    self.assertEqual(persisted.stage, "ir_converting")
                finally:
                    runtime.close()

    def test_ir_conversion_fast_path_cas_miss_db_read_error_does_not_fail_job(self) -> None:
        """租约前与租约后快速路径 CAS 返回 None 且紧随的 get_document_job 遇 DB 断连时，不应误入 fail_stage_attempt。"""
        for path_kind in ("pre_lease", "post_lease"):
            with self.subTest(path_kind=path_kind), TemporaryDirectory() as tmp:
                runtime = _make_runtime(
                    tmp,
                    document_job_stage_lease_seconds=90,
                    document_job_stage_lease_renew_interval_seconds=0,
                )
                try:
                    job_id = f"docjob_ir_fast_{path_kind}"
                    initial_ir_id = "file_ir_existing" if path_kind == "pre_lease" else None
                    job = runtime.document_job_repository.create_document_job(
                        _make_job(
                            job_id=job_id,
                            status="running",
                            stage="ir_converting",
                            mode="direct_pdf_to_word",
                        ).model_copy(update={"document_ir_file_id": initial_ir_id})
                    )

                    db_down = False
                    db_error_hits = 0
                    orig_get_job = runtime.document_job_repository.get_document_job
                    orig_claim_lease = runtime.document_job_repository.claim_document_job_stage_lease

                    def _flaky_get_job(target_job_id: str):
                        nonlocal db_error_hits
                        if db_down:
                            db_error_hits += 1
                            raise ConnectionError("db unavailable after fast-path cas miss")
                        return orig_get_job(target_job_id)

                    def _claim_after_concurrent_ir_write(*args, **kwargs):
                        # 模拟并发 Worker 在租约获取前写入 document_ir_file_id，使本次命中租约后快速路径。
                        runtime.document_job_repository.update_document_job(
                            job.id,
                            document_ir_file_id="file_ir_concurrent",
                        )
                        return orig_claim_lease(*args, **kwargs)

                    def _cas_miss_and_drop_db(*args, **kwargs):
                        nonlocal db_down
                        db_down = True
                        return None

                    exec_service = runtime.document_job_execution_service
                    claim_patch = (
                        patch.object(
                            runtime.document_job_repository,
                            "claim_document_job_stage_lease",
                            side_effect=_claim_after_concurrent_ir_write,
                        )
                        if path_kind == "post_lease"
                        else patch.object(
                            runtime.document_job_repository,
                            "claim_document_job_stage_lease",
                            side_effect=AssertionError("租约前快速路径不应尝试获取阶段租约"),
                        )
                    )
                    with (
                        claim_patch,
                        patch.object(
                            runtime.document_job_repository,
                            "update_document_job_if_current",
                            side_effect=_cas_miss_and_drop_db,
                        ),
                        patch.object(runtime.document_job_repository, "get_document_job", side_effect=_flaky_get_job),
                        patch.object(exec_service.lifecycle, "fail_stage_attempt") as mock_fail,
                    ):
                        returned = exec_service.execute_job(job.id, trace_id=f"trace-fast-{path_kind}")

                    self.assertEqual(db_error_hits, 1)
                    mock_fail.assert_not_called()
                    assert returned is not None
                    self.assertEqual(returned.id, job.id)
                    self.assertEqual(returned.status, "running")
                    self.assertEqual(returned.stage, "ir_converting")
                    db_down = False
                    persisted = runtime.document_job_repository.get_document_job(job.id)
                    assert persisted is not None
                    self.assertEqual(persisted.status, "running")
                    self.assertEqual(persisted.stage, "ir_converting")
                finally:
                    runtime.close()

    def test_settings_validation_and_sanitized_summary_include_batch1_fields(self) -> None:
        with self.assertRaises(ValidationError):
            Settings(
                translation_provider_batch_lease_seconds=60,
                translation_provider_batch_lease_renew_interval_seconds=60,
            )
        valid = Settings(
            translation_provider_batch_lease_seconds=900,
            translation_provider_batch_lease_renew_interval_seconds=45,
            startup_recovery_max_jobs_per_run=250,
        )
        summary = build_sanitized_startup_config_summary(valid)
        self.assertEqual(summary["translation_provider_batch_lease_seconds"], 900)
        self.assertEqual(summary["translation_provider_batch_lease_renew_interval_seconds"], 45)
        self.assertEqual(summary["startup_recovery_max_jobs_per_run"], 250)


class TranslationBatchLeaseRenewalTests(unittest.TestCase):
    """覆盖 AC-2：长分片续租、分片间租约失守静默让出与非分片写产物前失守拦截。"""

    def _prepare_single_item_translation_job(self, runtime, *, text: str):
        source_ir = DocumentIR(
            metadata=DocumentIRMetadata(
                job_id="docjob_trans_lease",
                source_file_id="file_src_b1",
                source_filename="demo.pdf",
                document_language="en",
            ),
            pages=[
                DocumentIRPage(
                    index=0,
                    width=595.0,
                    height=842.0,
                )
            ],
            blocks=[
                DocumentIRBlock(
                    id="blk_long_1",
                    type="paragraph",
                    order=0,
                    page_index=0,
                    text=text,
                )
            ],
        )
        ir_bytes = source_ir.model_dump_json().encode("utf-8")
        ir_file = runtime.file_upload_service.register_generated_content(
            tenant_id="tenant_default",
            company_id="company_default",
            job_id="docjob_trans_lease",
            created_by="user_1",
            file_type="document_ir",
            filename="source_document_ir.json",
            mime_type="application/json",
            content=ir_bytes,
            metadata={"translation": {"role": "source", "applied": False}, "retry_count": 0},
        )
        job = runtime.document_job_repository.create_document_job(
            _make_job(
                job_id="docjob_trans_lease",
                status="running",
                stage="translating",
                mode="en2zh_pdf_to_word",
                source_document_ir_file_id=ir_file.id,
            )
        )
        runner = runtime.document_job_execution_service.translation_batches.runner
        expected_plans = runner.planner.build_expected_plans(job, source_ir)
        roots = runtime.document_job_translation_batch_repository.ensure_translation_batch_roots(
            job.id, generation=0, expected_plans=expected_plans
        )
        self.assertEqual(len(roots), 1)
        return job, roots[0], expected_plans

    def test_chunked_translation_renews_lease_across_chunks_and_completes(self) -> None:
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                translation_provider_batch_lease_seconds=120,
                translation_provider_batch_lease_renew_interval_seconds=0,
            )
            try:
                long_text = "\n\n".join(f"Paragraph {idx}: High precision amplifier specification text." for idx in range(12))
                job, root_batch, _plans = self._prepare_single_item_translation_job(runtime, text=long_text)
                translation_service = runtime.document_job_execution_service.translation_batches.deps.document_ir_translation_service
                runner = runtime.document_job_execution_service.translation_batches.runner
                runner.planner.profile_batch_limits = lambda _profile: (20, 180)  # type: ignore[method-assign]

                calls: list[str] = []

                class _ChunkEchoProvider:
                    def translate(self, request: TranslationProviderRequest) -> TranslationProviderResult:
                        calls.append(request.items[0].id)
                        return TranslationProviderResult(
                            items=tuple(TranslationTextItem(id=item.id, text=f"译文:{item.text}") for item in request.items),
                            finish_reason="stop",
                            usage={"total_tokens": 10},
                        )

                translation_service.provider = _ChunkEchoProvider()
                renew_count = 0
                orig_renew = runtime.document_job_translation_batch_repository.renew_translation_batch_lease

                def _counting_renew(*args, **kwargs):
                    nonlocal renew_count
                    renew_count += 1
                    return orig_renew(*args, **kwargs)

                with patch.object(
                    runtime.document_job_translation_batch_repository,
                    "renew_translation_batch_lease",
                    side_effect=_counting_renew,
                ):
                    result = runner.run(root_batch.id, trace_id="trace-chunk-renew")

                self.assertIsNotNone(result)
                assert result is not None
                self.assertEqual(result.status, "succeeded")
                self.assertEqual(result.attempt_count, 1)
                self.assertGreaterEqual(len(calls), 2)
                self.assertGreaterEqual(renew_count, len(calls))
            finally:
                runtime.close()

    def test_chunked_translation_lease_lost_midway_aborts_without_clobbering_new_owner(self) -> None:
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                translation_provider_batch_lease_seconds=120,
                translation_provider_batch_lease_renew_interval_seconds=0,
            )
            try:
                long_text = "\n\n".join(f"Paragraph {idx}: High precision amplifier specification text." for idx in range(12))
                job, root_batch, _plans = self._prepare_single_item_translation_job(runtime, text=long_text)
                translation_service = runtime.document_job_execution_service.translation_batches.deps.document_ir_translation_service
                runner = runtime.document_job_execution_service.translation_batches.runner
                runner.planner.profile_batch_limits = lambda _profile: (20, 180)  # type: ignore[method-assign]

                calls: list[str] = []

                class _HijackingProvider:
                    def translate(self, request: TranslationProviderRequest) -> TranslationProviderResult:
                        calls.append(request.items[0].id)
                        if len(calls) == 1:
                            # 模拟第一片执行期间租约过期并已被新 Worker 接管。
                            runtime.document_job_translation_batch_repository.update_translation_batch(
                                root_batch.id,
                                lease_owner="worker-new-owner",
                                attempt_count=2,
                                lease_expires_at=utc_now() + timedelta(seconds=600),
                            )
                        return TranslationProviderResult(
                            items=tuple(TranslationTextItem(id=item.id, text=f"译文:{item.text}") for item in request.items),
                            finish_reason="stop",
                            usage={"total_tokens": 10},
                        )

                translation_service.provider = _HijackingProvider()

                with (
                    patch.object(runner.failures, "handle_failure") as mock_handle_failure,
                    patch.object(runner.artifacts, "register_batch_result") as mock_register_result,
                ):
                    result = runner.run(root_batch.id, trace_id="trace-chunk-lost")

                # 仅调用了第 1 片，后续分片立即中止，不写结果也不覆写新持有者租约。
                self.assertEqual(len(calls), 1)
                mock_handle_failure.assert_not_called()
                mock_register_result.assert_not_called()
                persisted = runtime.document_job_translation_batch_repository.get_translation_batch(root_batch.id)
                assert persisted is not None
                self.assertEqual(persisted.status, "running")
                self.assertEqual(persisted.lease_owner, "worker-new-owner")
                self.assertEqual(persisted.attempt_count, 2)
                self.assertIsNotNone(result)
            finally:
                runtime.close()

    def test_non_chunked_translation_aborts_before_artifact_write_when_lease_lost(self) -> None:
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                translation_provider_batch_lease_seconds=120,
                translation_provider_batch_lease_renew_interval_seconds=0,
            )
            try:
                job, root_batch, _plans = self._prepare_single_item_translation_job(runtime, text="Short text.")
                translation_service = runtime.document_job_execution_service.translation_batches.deps.document_ir_translation_service
                runner = runtime.document_job_execution_service.translation_batches.runner

                class _HijackAfterTranslateProvider:
                    def translate(self, request: TranslationProviderRequest) -> TranslationProviderResult:
                        runtime.document_job_translation_batch_repository.update_translation_batch(
                            root_batch.id,
                            lease_owner="worker-takeover",
                            attempt_count=2,
                            lease_expires_at=utc_now() + timedelta(seconds=600),
                        )
                        return TranslationProviderResult(
                            items=tuple(TranslationTextItem(id=item.id, text="短文本。") for item in request.items),
                            finish_reason="stop",
                            usage={"total_tokens": 5},
                        )

                translation_service.provider = _HijackAfterTranslateProvider()
                with (
                    patch.object(runner.failures, "handle_failure") as mock_handle_failure,
                    patch.object(runner.artifacts, "register_batch_result") as mock_register_result,
                ):
                    runner.run(root_batch.id, trace_id="trace-single-lost")

                mock_handle_failure.assert_not_called()
                mock_register_result.assert_not_called()
                persisted = runtime.document_job_translation_batch_repository.get_translation_batch(root_batch.id)
                assert persisted is not None
                self.assertEqual(persisted.status, "running")
                self.assertEqual(persisted.lease_owner, "worker-takeover")
            finally:
                runtime.close()

    def test_translation_batch_lease_guard_falls_back_for_minimal_fake_repo(self) -> None:
        clock = _VirtualClock(500.0)
        batch = DocumentJobTranslationBatchRecord(
            id="tbatch_fallback",
            job_id="docjob_fallback",
            root_batch_id="tbatch_fallback",
            status="running",
            attempt_count=1,
            source_document_ir_file_id="ir_1",
            language_pair="en2zh",
            lease_owner="worker-fb",
            leased_at=utc_now(),
            lease_expires_at=utc_now() + timedelta(seconds=120),
        )

        class _MinimalRepo:
            def __init__(self) -> None:
                self.updated = 0

            def update_translation_batch_if_current(self, *args, **kwargs):
                self.updated += 1
                return batch

        repo = _MinimalRepo()
        with TranslationBatchLeaseGuard(
            repo,
            batch,
            ttl_seconds=120,
            renew_interval_seconds=0,
            monotonic_fn=clock,
        ) as guard:
            self.assertTrue(guard.ensure_active(force_renew=True))
            self.assertEqual(repo.updated, 1)


class RecoveryDistributedLeaseAndShutdownTests(unittest.TestCase):
    """覆盖 AC-3 与 AC-4：分布式租约协议解耦、恢复锁续租/失守即停、启动恢复上限及 Lifespan 关闭保护。"""

    def test_recovery_module_decoupled_from_files_cleanup_lock_and_aliases_preserved(self) -> None:
        source = Path("app/domains/document_jobs/recovery.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn("files.cleanup_lock", node.module)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("files.cleanup_lock", alias.name)

        # cleanup_lock 既有别名保持与 app.core.coordination.distributed_lease 同一对象
        self.assertIs(FileRetentionCleanupLockRecord, DistributedLeaseRecord)
        self.assertIs(FileRetentionCleanupLockConflict, DistributedLeaseConflict)
        self.assertIs(LockAcquireAttempt, DistributedLeaseAcquireAttempt)
        self.assertIs(FileRetentionCleanupLockRepositoryProtocol, DistributedLeaseRepositoryProtocol)

    def test_startup_and_periodic_recovery_refresh_lock_and_abort_on_lease_lost(self) -> None:
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                document_jobs_worker_backend="celery",
                startup_recovery_mode="background",
                startup_recovery_lock_ttl_seconds=90,
                startup_recovery_cooldown_seconds=30,
                periodic_recovery_sweep_lock_ttl_seconds=90,
                periodic_recovery_sweep_cooldown_seconds=45,
                periodic_recovery_sweep_queued_grace_seconds=10,
            )
            try:
                queue = _StubQueue()
                recovery = runtime.document_job_recovery_service
                recovery.task_queue = queue
                stale_time = utc_now() - timedelta(minutes=20)
                for idx in range(3):
                    runtime.document_job_repository.create_document_job(
                        _make_job(
                            job_id=f"docjob_rec_{idx:02d}",
                            status="queued",
                            stage="uploaded",
                            created_at=stale_time + timedelta(seconds=idx),
                            updated_at=stale_time + timedelta(seconds=idx),
                        )
                    )

                # 1) 正常长循环推进虚拟时钟超过刷新间隔（30s），验证 refresh_lock 被调用且全部投递成功。
                clock = _VirtualClock(1000.0)
                orig_refresh = runtime.file_retention_cleanup_lock_repository.refresh_lock
                refresh_tokens: list[int] = []

                def _recording_refresh(*args, **kwargs):
                    refresh_tokens.append(int(kwargs["fencing_token"]))
                    return orig_refresh(*args, **kwargs)

                orig_execute = recovery.execute_replay

                def _slow_execute(job_id: str, **kwargs):
                    clock.advance(35.0)
                    return orig_execute(job_id, **kwargs)

                with (
                    patch("app.core.coordination.distributed_lease.time.monotonic", side_effect=clock),
                    patch.object(
                        runtime.file_retention_cleanup_lock_repository,
                        "refresh_lock",
                        side_effect=_recording_refresh,
                    ),
                    patch.object(recovery, "execute_replay", side_effect=_slow_execute),
                ):
                    startup_ok = recovery.run_startup_recovery(trace_id="trace-refresh-ok")

                self.assertIsNone(startup_ok.skipped_reason)
                self.assertEqual(startup_ok.queued_jobs, 3)
                self.assertGreaterEqual(len(refresh_tokens), 2)
                self.assertEqual(set(refresh_tokens), {1})

                # 2) 启动恢复中途续租返回 None（被他实例接管）：立即停止剩余投递、返回 aborted_lease_lost、不写 last_succeeded_at。
                queue.enqueued.clear()
                runtime.file_retention_cleanup_lock_repository.save_lock(
                    DistributedLeaseRecord(
                        lock_name=STARTUP_RECOVERY_FULL_LOCK_NAME,
                        owner_id="old-owner",
                        fencing_token=1,
                        status="released",
                        expires_at=utc_now() - timedelta(minutes=5),
                        released_at=utc_now() - timedelta(minutes=5),
                        metadata={},
                    )
                )
                clock_lost = _VirtualClock(2000.0)

                def _slow_then_lose(job_id: str, **kwargs):
                    clock_lost.advance(35.0)
                    return orig_execute(job_id, **kwargs)

                with (
                    patch("app.core.coordination.distributed_lease.time.monotonic", side_effect=clock_lost),
                    patch.object(
                        runtime.file_retention_cleanup_lock_repository,
                        "refresh_lock",
                        return_value=None,
                    ),
                    patch.object(recovery, "execute_replay", side_effect=_slow_then_lose),
                ):
                    startup_lost = recovery.run_startup_recovery(trace_id="trace-startup-lost")

                self.assertEqual(startup_lost.skipped_reason, "startup_recovery_aborted_lease_lost")
                self.assertEqual(startup_lost.queued_jobs, 1)
                self.assertEqual(len(queue.enqueued), 1)
                lock_after_startup = runtime.file_retention_cleanup_lock_repository.get_lock(STARTUP_RECOVERY_FULL_LOCK_NAME)
                assert lock_after_startup is not None
                self.assertNotIn("last_succeeded_at", lock_after_startup.metadata)
                self.assertEqual(lock_after_startup.status, "active")

                # 3) 周期扫尾中途续租返回 None：立即停止剩余投递、返回 periodic_recovery_aborted_lease_lost、不写 last_succeeded_at。
                queue.enqueued.clear()
                # 清空 startup 锁以免抑制周期扫尾。
                runtime.file_retention_cleanup_lock_repository.save_lock(
                    DistributedLeaseRecord(
                        lock_name=STARTUP_RECOVERY_FULL_LOCK_NAME,
                        owner_id="old-owner",
                        fencing_token=2,
                        status="released",
                        expires_at=utc_now() - timedelta(minutes=10),
                        released_at=utc_now() - timedelta(minutes=10),
                        metadata={},
                    )
                )
                for idx in range(3):
                    runtime.document_job_repository.update_document_job(
                        f"docjob_rec_{idx:02d}",
                        dispatched_task_id=None,
                        updated_at=stale_time + timedelta(seconds=idx),
                    )
                clock_periodic = _VirtualClock(3000.0)
                orig_dispatch = recovery._dispatch_periodic_sweep_job

                def _slow_dispatch(*args, **kwargs):
                    clock_periodic.advance(35.0)
                    return orig_dispatch(*args, **kwargs)

                with (
                    patch("app.core.coordination.distributed_lease.time.monotonic", side_effect=clock_periodic),
                    patch.object(
                        runtime.file_retention_cleanup_lock_repository,
                        "refresh_lock",
                        return_value=None,
                    ),
                    patch.object(recovery, "_dispatch_periodic_sweep_job", side_effect=_slow_dispatch),
                ):
                    periodic_lost = recovery.run_periodic_recovery_sweep(trace_id="trace-periodic-lost")

                self.assertEqual(periodic_lost.skipped_reason, "periodic_recovery_aborted_lease_lost")
                self.assertEqual(periodic_lost.queued_jobs, 1)
                self.assertEqual(len(queue.enqueued), 1)
                lock_after_periodic = runtime.file_retention_cleanup_lock_repository.get_lock(
                    PERIODIC_RECOVERY_SWEEP_LOCK_NAME
                )
                assert lock_after_periodic is not None
                self.assertNotIn("last_succeeded_at", lock_after_periodic.metadata)
            finally:
                runtime.close()

    def test_startup_recovery_max_jobs_per_run_limit_and_unlimited_zero(self) -> None:
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                document_jobs_worker_backend="celery",
                startup_recovery_mode="background",
                startup_recovery_cooldown_seconds=0,
                startup_recovery_max_jobs_per_run=2,
            )
            try:
                queue = _StubQueue()
                recovery = runtime.document_job_recovery_service
                recovery.task_queue = queue
                base_time = utc_now() - timedelta(minutes=20)
                for idx in range(4):
                    runtime.document_job_repository.create_document_job(
                        _make_job(
                            job_id=f"docjob_lim_{idx:02d}",
                            status="queued",
                            stage="uploaded",
                            created_at=base_time + timedelta(seconds=idx),
                            updated_at=base_time + timedelta(seconds=idx),
                        )
                    )

                limited = recovery.run_startup_recovery(trace_id="trace-limit-2")
                self.assertEqual(limited.scanned_jobs, 2)
                self.assertEqual(limited.queued_jobs, 2)
                self.assertEqual(queue.enqueued, ["docjob_lim_00", "docjob_lim_01"])

                queue.enqueued.clear()
                runtime.settings.startup_recovery_max_jobs_per_run = 0
                unlimited = recovery.run_startup_recovery(trace_id="trace-limit-0")
                self.assertEqual(unlimited.scanned_jobs, 4)
                self.assertEqual(unlimited.queued_jobs, 4)
            finally:
                runtime.close()

    def test_lifespan_shutdown_skips_runtime_close_when_recovery_thread_lingers(self) -> None:
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                document_jobs_worker_backend="celery",
                startup_recovery_mode="background",
                startup_recovery_shutdown_timeout_seconds=1.0,
                periodic_recovery_sweep_enabled=False,
            )
            entered = Event()
            release_blocker = Event()

            def _blocking_recovery(*args, **kwargs):
                entered.set()
                # 故意忽略 stop_event 模拟卡死在慢 I/O 的恢复线程，直到测试清理放行。
                release_blocker.wait(timeout=5.0)

            close_calls: list[AppRuntime] = []
            orig_close = AppRuntime.close

            def _recording_close(self_runtime: AppRuntime) -> None:
                close_calls.append(self_runtime)
                orig_close(self_runtime)

            try:
                with (
                    patch("app.main.build_runtime", return_value=runtime),
                    patch.object(runtime.document_job_recovery_service, "run_startup_recovery", side_effect=_blocking_recovery),
                    patch.object(AppRuntime, "close", autospec=True, side_effect=_recording_close),
                    self.assertLogs("system", level="WARNING") as captured,
                ):
                    with TestClient(create_app()) as client:
                        self.assertTrue(entered.wait(timeout=2.0))
                        self.assertEqual(client.get("/api/v1/health/live").status_code, 200)
                self.assertEqual(close_calls, [])
                joined = "\n".join(captured.output)
                self.assertIn("lingering_threads=startup_recovery", joined)
            finally:
                release_blocker.set()
                runtime.close()

    def test_lifespan_shutdown_shared_deadline_and_closes_runtime_when_threads_exit(self) -> None:
        with TemporaryDirectory() as tmp:
            runtime = _make_runtime(
                tmp,
                document_jobs_worker_backend="celery",
                startup_recovery_mode="background",
                startup_recovery_shutdown_timeout_seconds=2.0,
                periodic_recovery_sweep_enabled=True,
                periodic_recovery_sweep_interval_seconds=60,
            )
            entered = Event()
            close_calls: list[AppRuntime] = []
            orig_close = AppRuntime.close

            def _recording_close(self_runtime: AppRuntime) -> None:
                close_calls.append(self_runtime)
                orig_close(self_runtime)

            def _cooperative_recovery(*, trace_id=None, stop_event=None, **kwargs):
                entered.set()
                if stop_event is not None:
                    stop_event.wait(timeout=2.0)

            with (
                patch("app.main.build_runtime", return_value=runtime),
                patch.object(runtime.document_job_recovery_service, "run_startup_recovery", side_effect=_cooperative_recovery),
                patch.object(AppRuntime, "close", autospec=True, side_effect=_recording_close),
            ):
                started_close = 0.0
                with TestClient(create_app()) as client:
                    self.assertTrue(entered.wait(timeout=2.0))
                    self.assertEqual(client.get("/api/v1/health/live").status_code, 200)
                    started_close = time.monotonic()
                elapsed = time.monotonic() - started_close
                self.assertLess(elapsed, 2.0)
                self.assertEqual(len(close_calls), 1)


if __name__ == "__main__":
    unittest.main()
