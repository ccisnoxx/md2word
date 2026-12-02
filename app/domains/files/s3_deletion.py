"""幂等 S3 物理删除适配器与未完成 Multipart Upload 清理。

本模块是 S3 对象物理删除的唯一所有权边界，统一服务于任务删除、保留期清理与孤儿对账：
1. 严格遵守 kill_switch / enabled / dry_run 三层门控；
2. 真实删除执行 HeadObject 预检 -> DeleteObject(VersionId) -> 二次 HeadObject 缺失核验；
3. 仅当 verified_absent=True 时允许调用方将文件元数据收尾为 deleted；
4. 所有回执与错误码均脱敏，不输出密钥、签名 URL 或原始异常正文。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Callable, Literal

from botocore.exceptions import BotoCoreError, ClientError

from app.core.config import Settings

S3_DELETE_REAL_CONTRACT_VERSION = "s3-delete-v1"

S3DeleteMode = Literal["kill_switch", "disabled", "dry_run", "real"]
S3DeleteOutcome = Literal[
    "deleted",
    "already_missing",
    "dry_run_verified",
    "dry_run_missing",
    "skipped_kill_switch",
    "skipped_disabled",
    "failed",
]


@dataclass(frozen=True, slots=True)
class S3DeleteReceipt:
    """脱敏 S3 删除回执；可安全落入文件 metadata、删除计划与审计记录。"""

    contract_version: str
    adapter_mode: Literal["fake", "dry_run", "real"]
    bucket: str
    object_key: str
    version_id: str | None
    etag: str | None
    delete_marker: bool
    provider_request_id: str | None
    verified_absent: bool
    outcome: S3DeleteOutcome
    error_code: str | None = None
    retryable: bool = False

    def to_dict(self) -> dict[str, Any]:
        """转为 JSON-safe 稳定字典，不含任何凭据或预签名链接。"""

        return {
            "contract_version": self.contract_version,
            "adapter_mode": self.adapter_mode,
            "bucket": self.bucket,
            "object_key": self.object_key,
            "version_id": self.version_id,
            "etag": self.etag,
            "delete_marker": self.delete_marker,
            "provider_request_id": self.provider_request_id,
            "verified_absent": self.verified_absent,
            "outcome": self.outcome,
            "error_code": self.error_code,
            "retryable": self.retryable,
        }


@dataclass(frozen=True, slots=True)
class S3MultipartUploadItem:
    """单个未完成 S3 Multipart Upload 的脱敏摘要。"""

    bucket: str
    object_key: str
    upload_id: str
    initiated_at: datetime | None
    outcome: Literal["detected", "dry_run", "aborted", "skipped_kill_switch", "failed"]
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "object_key": self.object_key,
            "upload_id": self.upload_id,
            "initiated_at": self.initiated_at.isoformat() if self.initiated_at is not None else None,
            "outcome": self.outcome,
            "error_code": self.error_code,
        }


class S3ObjectDeleter:
    """执行受三层安全开关约束的幂等 S3 物理删除与分片上传中止。"""

    def __init__(self, settings: Settings, client_factory: Callable[[], Any]) -> None:
        self.settings = settings
        self.client_factory = client_factory

    def evaluate_mode(self) -> S3DeleteMode:
        """按安全优先级解析当前 S3 删除运行模式。"""

        if self.settings.integration_s3_deletion_kill_switch:
            return "kill_switch"
        if not self.settings.integration_s3_deletion_enabled:
            return "disabled"
        if self.settings.integration_s3_deletion_dry_run:
            return "dry_run"
        return "real"

    def delete_object_idempotent(
        self,
        *,
        bucket: str,
        object_key: str,
        version_id: str | None = None,
        expected_etag: str | None = None,
    ) -> S3DeleteReceipt:
        """执行幂等 S3 删除并二次核验对象已不可达。"""

        normalized_bucket = bucket.strip()
        normalized_key = object_key.strip()
        normalized_version = version_id.strip() if isinstance(version_id, str) and version_id.strip() else None
        normalized_etag = _normalize_etag(expected_etag)
        mode = self.evaluate_mode()

        if mode == "kill_switch":
            return S3DeleteReceipt(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="real",
                bucket=normalized_bucket,
                object_key=normalized_key,
                version_id=normalized_version,
                etag=normalized_etag,
                delete_marker=False,
                provider_request_id=None,
                verified_absent=False,
                outcome="skipped_kill_switch",
                error_code="s3_deletion_kill_switch_active",
                retryable=True,
            )
        if mode == "disabled":
            return S3DeleteReceipt(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="fake",
                bucket=normalized_bucket,
                object_key=normalized_key,
                version_id=normalized_version,
                etag=normalized_etag,
                delete_marker=False,
                provider_request_id=None,
                verified_absent=False,
                outcome="skipped_disabled",
                error_code="integration_s3_deletion_disabled",
                retryable=False,
            )
        if not normalized_bucket or not normalized_key or not _is_safe_s3_object_key(normalized_key):
            return S3DeleteReceipt(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="dry_run" if mode == "dry_run" else "real",
                bucket=normalized_bucket,
                object_key=normalized_key,
                version_id=normalized_version,
                etag=normalized_etag,
                delete_marker=False,
                provider_request_id=None,
                verified_absent=False,
                outcome="failed",
                error_code="s3_invalid_target",
                retryable=False,
            )

        try:
            client = self.client_factory()
        except Exception as exc:
            error_code, retryable = _classify_s3_error(exc)
            return S3DeleteReceipt(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="dry_run" if mode == "dry_run" else "real",
                bucket=normalized_bucket,
                object_key=normalized_key,
                version_id=normalized_version,
                etag=normalized_etag,
                delete_marker=False,
                provider_request_id=None,
                verified_absent=False,
                outcome="failed",
                error_code=error_code,
                retryable=retryable,
            )

        target_kwargs: dict[str, Any] = {"Bucket": normalized_bucket, "Key": normalized_key}
        if normalized_version is not None:
            target_kwargs["VersionId"] = normalized_version

        # 阶段 1：HeadObject 预检（404/NoSuchKey 走幂等缺失；ETag 不符拒绝误删）。
        try:
            head_resp = client.head_object(**target_kwargs)
        except Exception as exc:
            if _is_s3_not_found(exc):
                return S3DeleteReceipt(
                    contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                    adapter_mode="dry_run" if mode == "dry_run" else "real",
                    bucket=normalized_bucket,
                    object_key=normalized_key,
                    version_id=normalized_version,
                    etag=normalized_etag,
                    delete_marker=False,
                    provider_request_id=_extract_request_id(exc),
                    verified_absent=True,
                    outcome="dry_run_missing" if mode == "dry_run" else "already_missing",
                    error_code=None,
                    retryable=False,
                )
            error_code, retryable = _classify_s3_error(exc)
            return S3DeleteReceipt(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="dry_run" if mode == "dry_run" else "real",
                bucket=normalized_bucket,
                object_key=normalized_key,
                version_id=normalized_version,
                etag=normalized_etag,
                delete_marker=False,
                provider_request_id=_extract_request_id(exc),
                verified_absent=False,
                outcome="failed",
                error_code=error_code,
                retryable=retryable,
            )

        observed_etag = _normalize_etag(head_resp.get("ETag") if isinstance(head_resp, dict) else None)
        observed_version = (
            str(head_resp.get("VersionId")).strip()
            if isinstance(head_resp, dict) and head_resp.get("VersionId")
            else normalized_version
        )
        if normalized_etag and observed_etag and normalized_etag != observed_etag:
            return S3DeleteReceipt(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="dry_run" if mode == "dry_run" else "real",
                bucket=normalized_bucket,
                object_key=normalized_key,
                version_id=observed_version,
                etag=observed_etag,
                delete_marker=False,
                provider_request_id=_extract_request_id(head_resp),
                verified_absent=False,
                outcome="failed",
                error_code="s3_etag_mismatch",
                retryable=False,
            )

        if mode == "dry_run":
            return S3DeleteReceipt(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="dry_run",
                bucket=normalized_bucket,
                object_key=normalized_key,
                version_id=observed_version,
                etag=observed_etag,
                delete_marker=False,
                provider_request_id=_extract_request_id(head_resp),
                verified_absent=False,
                outcome="dry_run_verified",
                error_code=None,
                retryable=False,
            )

        # 阶段 2：执行精确 DeleteObject（带可选 VersionId）。
        delete_kwargs: dict[str, Any] = {"Bucket": normalized_bucket, "Key": normalized_key}
        if normalized_version is not None:
            delete_kwargs["VersionId"] = normalized_version
        try:
            delete_resp = client.delete_object(**delete_kwargs)
        except Exception as exc:
            error_code, retryable = _classify_s3_error(exc)
            return S3DeleteReceipt(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="real",
                bucket=normalized_bucket,
                object_key=normalized_key,
                version_id=observed_version,
                etag=observed_etag,
                delete_marker=False,
                provider_request_id=_extract_request_id(exc),
                verified_absent=False,
                outcome="failed",
                error_code=error_code,
                retryable=retryable,
            )

        delete_marker = bool(delete_resp.get("DeleteMarker")) if isinstance(delete_resp, dict) else False
        deleted_version = (
            str(delete_resp.get("VersionId")).strip()
            if isinstance(delete_resp, dict) and delete_resp.get("VersionId")
            else observed_version
        )
        request_id = _extract_request_id(delete_resp)

        # 阶段 3：二次 HeadObject 强核验对象/目标版本已不可达；未确认缺席时禁止标为 deleted。
        try:
            client.head_object(**target_kwargs)
        except Exception as exc:
            if _is_s3_not_found(exc) or _is_s3_delete_marker_response(exc):
                return S3DeleteReceipt(
                    contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                    adapter_mode="real",
                    bucket=normalized_bucket,
                    object_key=normalized_key,
                    version_id=deleted_version,
                    etag=observed_etag,
                    delete_marker=delete_marker,
                    provider_request_id=request_id,
                    verified_absent=True,
                    outcome="deleted",
                    error_code=None,
                    retryable=False,
                )
            error_code, retryable = _classify_s3_error(exc)
            return S3DeleteReceipt(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="real",
                bucket=normalized_bucket,
                object_key=normalized_key,
                version_id=deleted_version,
                etag=observed_etag,
                delete_marker=delete_marker,
                provider_request_id=request_id,
                verified_absent=False,
                outcome="failed",
                error_code=error_code,
                retryable=retryable,
            )

        return S3DeleteReceipt(
            contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
            adapter_mode="real",
            bucket=normalized_bucket,
            object_key=normalized_key,
            version_id=deleted_version,
            etag=observed_etag,
            delete_marker=delete_marker,
            provider_request_id=request_id,
            verified_absent=False,
            outcome="failed",
            error_code="s3_delete_verification_failed",
            retryable=True,
        )

    def list_and_abort_stale_multipart_uploads(
        self,
        *,
        bucket: str,
        prefix: str,
        older_than: datetime,
        dry_run: bool = True,
        limit: int = 100,
    ) -> list[S3MultipartUploadItem]:
        """扫描并按需中止超过宽限期的 S3 未完成分片上传，同样受 kill_switch 与 dry_run 约束。"""

        normalized_bucket = bucket.strip()
        if not normalized_bucket:
            return []
        mode = self.evaluate_mode()
        cutoff = _normalize_utc(older_than)
        client = self.client_factory()
        list_kwargs: dict[str, Any] = {"Bucket": normalized_bucket, "MaxUploads": max(1, min(limit, 1000))}
        if prefix.strip():
            list_kwargs["Prefix"] = prefix.strip().strip("/")
        response = client.list_multipart_uploads(**list_kwargs)
        uploads = response.get("Uploads") if isinstance(response, dict) else None
        if not isinstance(uploads, list):
            return []
        results: list[S3MultipartUploadItem] = []
        for entry in uploads:
            if len(results) >= limit or not isinstance(entry, dict):
                break
            key = str(entry.get("Key") or "").strip()
            upload_id = str(entry.get("UploadId") or "").strip()
            initiated = entry.get("Initiated")
            initiated_at = _normalize_utc(initiated) if isinstance(initiated, datetime) else None
            if not key or not upload_id:
                continue
            if initiated_at is not None and initiated_at > cutoff:
                continue
            if dry_run or mode in {"disabled", "dry_run"}:
                results.append(
                    S3MultipartUploadItem(
                        bucket=normalized_bucket,
                        object_key=key,
                        upload_id=upload_id,
                        initiated_at=initiated_at,
                        outcome="dry_run",
                    )
                )
                continue
            if mode == "kill_switch":
                results.append(
                    S3MultipartUploadItem(
                        bucket=normalized_bucket,
                        object_key=key,
                        upload_id=upload_id,
                        initiated_at=initiated_at,
                        outcome="skipped_kill_switch",
                        error_code="s3_deletion_kill_switch_active",
                    )
                )
                continue
            try:
                client.abort_multipart_upload(Bucket=normalized_bucket, Key=key, UploadId=upload_id)
            except Exception as exc:
                error_code, _ = _classify_s3_error(exc)
                results.append(
                    S3MultipartUploadItem(
                        bucket=normalized_bucket,
                        object_key=key,
                        upload_id=upload_id,
                        initiated_at=initiated_at,
                        outcome="failed",
                        error_code=error_code,
                    )
                )
                continue
            results.append(
                S3MultipartUploadItem(
                    bucket=normalized_bucket,
                    object_key=key,
                    upload_id=upload_id,
                    initiated_at=initiated_at,
                    outcome="aborted",
                )
            )
        return results


def _normalize_etag(etag: str | None) -> str | None:
    if not isinstance(etag, str):
        return None
    cleaned = etag.strip().strip('"').strip()
    return cleaned or None


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_safe_s3_object_key(key: str) -> bool:
    posix = PurePosixPath(key)
    return bool(posix.parts) and not posix.is_absolute() and ".." not in posix.parts


def _extract_request_id(source: Any) -> str | None:
    payload = source.response if isinstance(source, ClientError) and isinstance(source.response, dict) else source
    if not isinstance(payload, dict):
        return None
    meta = payload.get("ResponseMetadata")
    if not isinstance(meta, dict):
        return None
    req_id = meta.get("RequestId")
    return str(req_id).strip() if isinstance(req_id, str) and req_id.strip() else None


def _is_s3_not_found(exc: Exception) -> bool:
    if not isinstance(exc, ClientError):
        return False
    response = exc.response if isinstance(exc.response, dict) else {}
    code = str(response.get("Error", {}).get("Code") or "")
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in {"404", "NoSuchKey", "NotFound", "NoSuchVersion"} or status == 404


def _is_s3_delete_marker_response(exc: Exception) -> bool:
    if not isinstance(exc, ClientError):
        return False
    response = exc.response if isinstance(exc.response, dict) else {}
    headers = response.get("ResponseMetadata", {}).get("HTTPHeaders") or {}
    marker_header = str(headers.get("x-amz-delete-marker", "")).lower()
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return marker_header == "true" and status in {404, 405}


def _classify_s3_error(exc: Exception) -> tuple[str, bool]:
    """把 S3/网络异常映射为脱敏固定错误码与可重试标记。"""

    if isinstance(exc, ClientError):
        response = exc.response if isinstance(exc.response, dict) else {}
        code = str(response.get("Error", {}).get("Code") or "")
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in {"AccessDenied", "403", "Forbidden"} or status == 403:
            return "s3_access_denied", False
        if code in {"NoSuchBucket", "InvalidBucketName"}:
            return "s3_bucket_invalid", False
        if code in {"SlowDown", "Throttling", "ThrottlingException", "RequestLimitExceeded"} or status == 429:
            return "s3_throttled", True
        if isinstance(status, int) and status >= 500:
            return "s3_service_error", True
        return "s3_client_error", True
    if isinstance(exc, (BotoCoreError, OSError, TimeoutError)):
        return "s3_network_error", True
    return "s3_unexpected_error", True
