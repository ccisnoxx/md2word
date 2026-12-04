"""第二批 R4：JWT 与 MinerU 回调非 ASCII 500 修复、iss/aud/jti 声明及双密钥平滑轮换回归测试。"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import tempfile
import unittest

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.mineru_callback_guards import _verify_mineru_callback_checksum
from app.core.config import Settings
from app.core.errors import ApplicationError
from app.domains.document_jobs.use_cases.download_tokens import (
    PublicationDownloadClaims,
    build_file_download_token,
    build_publication_download_token,
    verify_file_download_token,
    verify_publication_download_token,
)
from app.domains.files.cleanup_history import (
    FileRetentionCleanupPlanValidationError,
    FileRetentionCleanupRunHistoryService,
    FileRetentionSignedCleanupPlan,
)
from app.main import build_runtime, create_app
from app.services.auth.service import AuthService, TokenValidationError
from tests import test_fastapi_jobs_backend as fixtures


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sign_raw_jwt(payload: dict[str, object], secret: str) -> str:
    header_seg = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    payload_seg = _b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing_input = f"{header_seg}.{payload_seg}"
    sig = hmac.new(secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(sig)}"


class JwtAndCallbackHardeningTests(unittest.TestCase):
    """验证非 ASCII 输入返回 401/403 而非 500、JWT 域声明与双密钥零停机轮换。"""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def _make_runtime(self, **overrides):
        kwargs = {
            "_env_file": None,
            "app_env": "test",
            "data_dir": str(self.root / "data"),
            "auth_jwt_secret_key": "PrimaryJwtSecretKeyForBatch2Testing123456",
            "auth_internal_users_json": fixtures.build_auth_users_json(),
        }
        kwargs.update(overrides)
        return build_runtime(Settings(**kwargs), initialize=True)

    def test_non_ascii_bearer_token_and_callback_checksum_never_throw_500(self) -> None:
        runtime = self._make_runtime()

        # 1. 非 ASCII Bearer Token（含中文头段、载荷段、签名段）在 AuthService 与 HTTP 层稳定返回 401 invalid_token
        for bad_token in ("头.载.签", "abc.def.中文签名", "abc.中文.def", "a.b.c.d"):
            with self.subTest(bad_token=bad_token):
                with self.assertRaises(TokenValidationError) as ctx:
                    runtime.auth_service.authenticate_bearer_token(bad_token)
                self.assertEqual(ctx.exception.code, "invalid_token")

        # 通过真实 TestClient 验证原始非 ASCII 字节 Authorization 头（ASGI 按 latin-1 解码）走通鉴权并返回 401 而非 500。
        with TestClient(create_app(runtime)) as client:
            resp = client.get(
                "/api/v1/auth/me",
                headers={b"authorization": b"Bearer hdr.pay.caf\xe9"},
            )
            self.assertEqual(resp.status_code, 401, resp.text)
            self.assertEqual(resp.json()["error_code"], "invalid_token")

        # 2. MinerU callback 非 ASCII 与 JSON 孤立代理码位 checksum 均稳定抛 HTTP 403；uid/content 含孤立代理码位稳定抛 HTTP 400
        for bad_checksum in ("非ASCII校验和🔥", "\ud800", "abc\udfff"):
            with self.subTest(bad_checksum=repr(bad_checksum)):
                with self.assertRaises(HTTPException) as cb_ctx:
                    _verify_mineru_callback_checksum(bad_checksum, "uid-1", '{"state":"done"}', "seed-1")
                self.assertEqual(cb_ctx.exception.status_code, 403)
        for bad_uid, bad_content in (("\ud800", '{"state":"done"}'), ("uid-1", '{"x":"\ud800"}')):
            with self.subTest(bad_uid=repr(bad_uid), bad_content=repr(bad_content)):
                with self.assertRaises(HTTPException) as bad_payload_ctx:
                    _verify_mineru_callback_checksum("a" * 64, bad_uid, bad_content, "seed-1")
                self.assertEqual(bad_payload_ctx.exception.status_code, 400)
                self.assertIn("非法字符", str(bad_payload_ctx.exception.detail))

        # 合法 checksum 仍正常通过
        content = '{"batch_id":"b1","data_id":"d1","state":"done"}'
        valid_checksum = hashlib.sha256(f"uid-1seed-1{content}".encode("utf-8")).hexdigest()
        _verify_mineru_callback_checksum(valid_checksum, "uid-1", content, "seed-1")

    def test_jwt_emits_iss_aud_jti_and_enforces_claims_with_transition_toggle(self) -> None:
        secret = "PrimaryJwtSecretKeyForBatch2Testing123456"
        runtime = self._make_runtime(
            auth_jwt_secret_key=secret,
            auth_jwt_issuer="md2word-issuer",
            auth_jwt_audience="md2word-audience",
            auth_jwt_require_iss_aud=False,
        )
        user = runtime.auth_service.authenticate("admin", "admin-pass")

        # 1. 新签发令牌包含 iss、aud 与唯一 jti
        t1 = runtime.auth_service.issue_access_token(user)
        t2 = runtime.auth_service.issue_access_token(user)
        payload1 = runtime.auth_service._decode_jwt(t1.access_token)
        payload2 = runtime.auth_service._decode_jwt(t2.access_token)
        self.assertEqual(payload1["iss"], "md2word-issuer")
        self.assertEqual(payload1["aud"], "md2word-audience")
        self.assertTrue(isinstance(payload1["jti"], str) and len(payload1["jti"]) == 32)
        self.assertNotEqual(payload1["jti"], payload2["jti"])

        # 2. 错误 iss / 错误 aud 无论开关状态一律拒绝
        exp = int((datetime.now(timezone.utc) + timedelta(minutes=30)).timestamp())
        base_claims = {
            "sub": user.id,
            "username": user.username,
            "role": user.role,
            "tenant_id": user.tenant_id,
            "company_id": user.company_id,
            "department_id": user.department_id,
            "token_version": user.token_version,
            "iat": exp - 60,
            "exp": exp,
        }
        wrong_iss = _sign_raw_jwt({**base_claims, "iss": "other-issuer", "aud": "md2word-audience"}, secret)
        wrong_aud = _sign_raw_jwt({**base_claims, "iss": "md2word-issuer", "aud": "other-audience"}, secret)
        for token in (wrong_iss, wrong_aud):
            with self.assertRaises(TokenValidationError) as ctx:
                runtime.auth_service.authenticate_bearer_token(token)
            self.assertEqual(ctx.exception.code, "invalid_token")

        # 3. 缺 iss/aud 的历史未到期旧令牌：require=False 兼容放行，require=True 拒绝
        legacy_token = _sign_raw_jwt(base_claims, secret)
        authed_legacy = runtime.auth_service.authenticate_bearer_token(legacy_token)
        self.assertEqual(authed_legacy.id, user.id)

        strict_settings = runtime.settings.model_copy(update={"auth_jwt_require_iss_aud": True})
        strict_auth = AuthService(strict_settings, runtime.internal_user_repository)
        with self.assertRaises(TokenValidationError) as strict_ctx:
            strict_auth.authenticate_bearer_token(legacy_token)
        self.assertEqual(strict_ctx.exception.code, "invalid_token")
        # 带合法 iss/aud 的新令牌在严格模式下正常通过
        self.assertEqual(strict_auth.authenticate_bearer_token(t1.access_token).id, user.id)

    def test_dual_key_rotation_verifies_previous_key_and_always_signs_with_primary(self) -> None:
        old_secret = "OldJwtSecretKeyBeforeRotationTesting123456"
        new_secret = "NewJwtSecretKeyAfterRotationTesting789012"

        # 旧密钥签发令牌
        old_runtime = self._make_runtime(auth_jwt_secret_key=old_secret)
        user = old_runtime.auth_service.authenticate("admin", "admin-pass")
        old_token = old_runtime.auth_service.issue_access_token(user).access_token

        # 切换到新主密钥 + 配置旧密钥：旧令牌平滑通过，新签发使用新主密钥
        rotated_runtime = self._make_runtime(
            auth_jwt_secret_key=new_secret,
            auth_jwt_previous_secret_key=old_secret,
        )
        self.assertEqual(rotated_runtime.auth_service.authenticate_bearer_token(old_token).id, user.id)

        new_token = rotated_runtime.auth_service.issue_access_token(user).access_token
        # 新签发令牌不能被仅含旧密钥的服务验签通过，证明确实使用了新主密钥
        with self.assertRaises(TokenValidationError):
            old_runtime.auth_service.authenticate_bearer_token(new_token)

        # 清空旧密钥后，旧令牌失效、新令牌继续有效
        final_runtime = self._make_runtime(
            auth_jwt_secret_key=new_secret,
            auth_jwt_previous_secret_key="",
        )
        with self.assertRaises(TokenValidationError):
            final_runtime.auth_service.authenticate_bearer_token(old_token)
        self.assertEqual(final_runtime.auth_service.authenticate_bearer_token(new_token).id, user.id)

    def test_download_tokens_and_cleanup_plan_support_rotation_and_reject_non_ascii_without_500(self) -> None:
        old_secret = "OldDownloadTokenSecretKeyForRotation123456"
        new_secret = "NewDownloadTokenSecretKeyForRotation789012"
        old_settings = Settings(_env_file=None, auth_jwt_secret_key=old_secret)
        rotated_settings = Settings(
            _env_file=None,
            auth_jwt_secret_key=new_secret,
            auth_jwt_previous_secret_key=old_secret,
        )
        final_settings = Settings(_env_file=None, auth_jwt_secret_key=new_secret)

        expires_at = datetime.now(timezone.utc) + timedelta(minutes=15)
        old_file_token = build_file_download_token(
            old_settings, job_id="job-1", file_id="file-1", expires_at=expires_at
        )
        self.assertEqual(
            verify_file_download_token(rotated_settings, job_id="job-1", token=old_file_token),
            "file-1",
        )
        with self.assertRaises(ApplicationError) as err_final:
            verify_file_download_token(final_settings, job_id="job-1", token=old_file_token)
        self.assertEqual(err_final.exception.code, "forbidden")

        # 非 ASCII / 孤立代理下载令牌返回 403 ApplicationError 而非 TypeError/UnicodeEncodeError 500
        for bad_dl in (f"file-1.{int(expires_at.timestamp())}.中文签名", f"file-1.{int(expires_at.timestamp())}.\ud800"):
            with self.assertRaises(ApplicationError) as bad_ctx:
                verify_file_download_token(rotated_settings, job_id="job-1", token=bad_dl)
            self.assertEqual(bad_ctx.exception.code, "forbidden")

        # 发布最终件下载令牌同样支持双密钥轮换与非 ASCII 拒绝
        claims = PublicationDownloadClaims(
            job_id="job-1",
            publication_id="pub-1",
            result_file_id="res-1",
            result_sha256="sha256:" + "a" * 64,
            expires_ts=int(expires_at.timestamp()),
        )
        old_pub_token = build_publication_download_token(old_settings, claims)
        verified_claims = verify_publication_download_token(
            rotated_settings, job_id="job-1", publication_id="pub-1", token=old_pub_token
        )
        self.assertEqual(verified_claims.result_file_id, "res-1")
        with self.assertRaises(ApplicationError):
            verify_publication_download_token(
                final_settings, job_id="job-1", publication_id="pub-1", token=old_pub_token
            )
        with self.assertRaises(ApplicationError):
            verify_publication_download_token(
                rotated_settings, job_id="job-1", publication_id="pub-1", token="abc.\ud800"
            )

        # cleanup signed plan 非 ASCII / 孤立代理签名返回受控校验错误而非 500
        now = datetime.now(timezone.utc)
        plan = FileRetentionSignedCleanupPlan(
            plan_id="plan-1",
            run_id="run-1",
            preview_hash="hash-1",
            requested_file_ids=["f1"],
            max_files=10,
            created_at=now,
            expires_at=now + timedelta(minutes=10),
            signature="a" * 64,
        )
        history_service = FileRetentionCleanupRunHistoryService(repository=None)  # type: ignore[arg-type]
        for bad_sig in ("中文签名", "\ud800"):
            with self.assertRaises(FileRetentionCleanupPlanValidationError) as plan_ctx:
                history_service._validate_plan_matches_request(
                    plan,
                    run_id="run-1",
                    file_ids=["f1"],
                    max_files=10,
                    preview_hash="hash-1",
                    plan_id="plan-1",
                    plan_signature=bad_sig,
                    now=now,
                )
            self.assertEqual(plan_ctx.exception.error_code, "cleanup_run_plan_signature_mismatch")


if __name__ == "__main__":
    unittest.main()
