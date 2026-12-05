# 文件：app/domains/files/service.py
# 用途： 处理文件元数据登记、上传授权、代理写入和保留期物理删除。

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
from botocore.exceptions import ClientError
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import Any, Callable, Literal
from uuid import uuid4


from app.services.auth.models import AuthenticatedUser
from app.core.config import Settings
from app.core.errors import ApplicationError
from app.domains.files.result_registration import (
    is_preview_candidate,
    is_result_candidate,
    supports_keyword_argument,
    use_batch_protected_lookup,
)
from app.domains.files.models import DocumentFileRecord, DocumentFileStorageProvider, DocumentFileType, WORD_PREVIEW_FILE_TYPES
from app.domains.files.repository import DocumentFileRepositoryProtocol
from app.domains.files.s3_deletion import (
    S3_DELETE_REAL_CONTRACT_VERSION,
    S3DeleteMode,
    S3DeleteReceipt,
    S3ObjectDeleter,
)
from app.domains.files.validation import validate_pdf_metadata, validate_pdf_upload, validate_pdf_upload_path
from app.infrastructure.pdf_sandbox_client import RemotePdfSandboxClient, build_pdf_sandbox_client
from app.domains.resources.models import utc_now

RETENTION_DELETE_BATCH_LIMIT = 50
RETENTION_DELETE_CONFIRMATION_PHRASE = "DELETE EXPIRED FILES"
RETENTION_DELETE_SUPPORTED_LOCAL_PROVIDERS = {"local_file", "local_object"}
S3_DELETE_FAKE_CONTRACT_VERSION = "s3-delete-fake-v1"
logger = logging.getLogger(__name__)


class GeneratedArtifactWriteError(RuntimeError):
    """独立审核证据对象保存失败，只携带可公开的受控消息。"""


@dataclass(frozen=True, slots=True)
class FileContentMeasurement:
    """流式扫描 document_file 得到的真实体积、SHA-256 与受限前缀字节。"""

    size_bytes: int
    checksum_sha256: str
    prefix: bytes = b""


@dataclass(frozen=True, slots=True)
class FileRetentionS3DeleteContract:
    """描述 S3 删除适配器的精确目标、安全边界及可选真实回执摘要。"""

    contract_version: Literal["s3-delete-fake-v1", "s3-delete-v1"]
    adapter_mode: Literal["fake", "dry_run", "real"]
    bucket: str
    object_key: str
    version_id: str | None
    target_exact: bool
    missing_target_fields: list[str]
    expected_outcome: Literal[
        "fake_skipped",
        "dry_run_verified",
        "dry_run_missing",
        "deleted",
        "already_missing",
        "skipped_kill_switch",
        "failed",
    ]
    safety: dict[str, bool]
    delete_marker: bool | None = None
    provider_request_id: str | None = None
    verified_absent: bool | None = None
    error_code: str | None = None
    retryable: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        """转换为 API 响应和 cleanup hash 可复用的稳定字典。"""

        payload: dict[str, Any] = {
            "contract_version": self.contract_version,
            "adapter_mode": self.adapter_mode,
            "bucket": self.bucket,
            "object_key": self.object_key,
            "version_id": self.version_id,
            "target_exact": self.target_exact,
            "missing_target_fields": self.missing_target_fields,
            "expected_outcome": self.expected_outcome,
            "safety": self.safety,
        }
        if self.delete_marker is not None:
            payload["delete_marker"] = self.delete_marker
        if self.provider_request_id is not None:
            payload["provider_request_id"] = self.provider_request_id
        if self.verified_absent is not None:
            payload["verified_absent"] = self.verified_absent
        if self.error_code is not None:
            payload["error_code"] = self.error_code
        if self.retryable is not None:
            payload["retryable"] = self.retryable
        return payload


@dataclass(frozen=True, slots=True)
class FileUploadAuthorization:
    """上传授权结果；本地代理上传时 upload_url 由 API router 补齐。"""

    record: DocumentFileRecord
    upload_url: str | None
    method: Literal["PUT"]
    headers: dict[str, str]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class FileRetentionDeleteItem:
    """单个 document_file 物理删除预览或执行结果。"""

    file_id: str
    job_id: str | None
    file_type: str | None
    storage_provider: str | None
    status_before: str | None
    status_after: str | None
    object_key: str | None
    size_bytes: int | None
    outcome: str
    reason: str
    deleted: bool = False
    metadata_updated: bool = False
    s3_delete_contract: FileRetentionS3DeleteContract | None = None
    claim_id: str | None = None
    error_code: str | None = None
    s3_receipt: S3DeleteReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        """转换为 API schema 可直接校验的 dict。"""

        return {
            "file_id": self.file_id,
            "job_id": self.job_id,
            "file_type": self.file_type,
            "storage_provider": self.storage_provider,
            "status_before": self.status_before,
            "status_after": self.status_after,
            "object_key": self.object_key,
            "size_bytes": self.size_bytes,
            "outcome": self.outcome,
            "reason": self.reason,
            "deleted": self.deleted,
            "metadata_updated": self.metadata_updated,
            "s3_delete_contract": self.s3_delete_contract.to_dict() if self.s3_delete_contract is not None else None,
        }


@dataclass(frozen=True, slots=True)
class FileRetentionDeleteReport:
    """selected document_files 物理删除预览或执行汇总。"""

    generated_at: datetime
    action_mode: Literal["delete_preview", "delete_execute"]
    requested_file_ids: list[str]
    confirmation_phrase: str
    totals: dict[str, int]
    items: list[FileRetentionDeleteItem]


class FileUploadService:
    """管理 document_files 元数据和上传写入，不把二进制放入 metadata store。"""

    def __init__(
        self,
        settings: Settings,
        repository: DocumentFileRepositoryProtocol,
        retention_days_resolver: Callable[[str], int] | None = None,
        pdf_sandbox_client: RemotePdfSandboxClient | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.retention_days_resolver = retention_days_resolver or (lambda _file_type: settings.oss_file_retention_days)
        self.pdf_sandbox_client = (
            pdf_sandbox_client if pdf_sandbox_client is not None else build_pdf_sandbox_client(settings)
        )
        self._s3_client_lock = Lock()
        self._s3_client_cache_key: tuple[int, str, str, str, str] | None = None
        self._s3_client_instance: Any = None
        self.s3_deleter = S3ObjectDeleter(settings, lambda: self._s3_client())

    def s3_deletion_mode(self) -> S3DeleteMode:
        """返回当前运行时 S3 物理删除安全模式（kill_switch/disabled/dry_run/real）。"""

        return self.s3_deleter.evaluate_mode()

    def create_upload_authorization(
        self,
        *,
        user: AuthenticatedUser,
        filename: str,
        mime_type: str,
        size_bytes: int,
        checksum_sha256: str | None,
        job_id: str | None,
    ) -> FileUploadAuthorization:
        """登记 source_pdf 元数据，统一授权后端代理上传以校验内容并收口状态。"""

        validate_pdf_metadata(
            filename=filename,
            content_type=mime_type,
            size_bytes=size_bytes,
            max_bytes=self.settings.jobs_upload_max_bytes,
        )
        if job_id is not None and job_id.strip():
            raise ApplicationError(
                "invalid_request",
                "source_pdf 上传授权不支持预绑定 job_id；请上传完成后通过 document_jobs 创建任务。",
            )
        file_id = f"file_{uuid4().hex[:12]}"
        provider = self._storage_provider()
        bucket = self._bucket_for(provider)
        if provider == "s3" and not bucket:
            raise ApplicationError("service_unavailable", "S3 bucket 未配置。")
        object_key = self._object_key_for(user.tenant_id, file_id, filename, provider)
        now = utc_now()
        expires_at = now + timedelta(days=self.retention_days_resolver("source_pdf"))
        record = DocumentFileRecord(
            id=file_id,
            tenant_id=user.tenant_id,
            company_id=user.company_id,
            job_id=None,
            file_type="source_pdf",
            storage_provider=provider,
            bucket=bucket,
            object_key=object_key,
            original_filename=Path(filename).name,
            mime_type=mime_type,
            size_bytes=size_bytes,
            checksum_sha256=checksum_sha256,
            status="pending_upload",
            expires_at=expires_at,
            created_by=user.id,
            created_at=now,
            updated_at=now,
        )
        self.repository.create_document_file(record)
        return FileUploadAuthorization(
            record=record,
            upload_url=None,
            method="PUT",
            headers={"Content-Type": record.mime_type},
            expires_at=now + timedelta(seconds=self.settings.oss_upload_presign_expires_seconds),
        )

    def get_document_file(self, file_id: str, *, user: AuthenticatedUser) -> DocumentFileRecord:
        """读取单个文件元数据，并做最小租户隔离。"""

        record = self.repository.get_document_file(file_id)
        if record is None:
            raise ApplicationError("not_found", f"文件不存在: {file_id}")
        self._ensure_visible(record, user)
        if record.file_type == "quality_report" or record.metadata.get("asset_role") in {"table_reference", "table_placeholder", "table_evidence"}:
            raise ApplicationError("forbidden", "表格证据不能通过通用文件元数据入口访问。")
        return record

    def ensure_upload_target_ready(
        self,
        *,
        file_id: str,
        user: AuthenticatedUser,
    ) -> DocumentFileRecord:
        """在落盘流式临时文件前先核对文件存在性、归属与 pending_upload 状态，防止无效请求消耗磁盘。"""

        record = self.get_document_file(file_id, user=user)
        if is_result_candidate(record) or is_preview_candidate(record):
            raise ApplicationError("conflict", "内部结果候选不允许代理上传。")
        if record.status != "pending_upload":
            raise ApplicationError("conflict", "文件当前状态不允许重复上传。")
        return record

    def upload_authorized_content(
        self,
        *,
        file_id: str,
        user: AuthenticatedUser,
        content: bytes | None = None,
        source_path: Path | None = None,
        content_type: str | None,
        precomputed_size_bytes: int | None = None,
        precomputed_sha256: str | None = None,
    ) -> DocumentFileRecord:
        """通过后端代理上传已授权文件内容，并回填 checksum / page_count；优先复用 source_path 流式写入。"""

        if (content is None) == (source_path is None):
            raise ValueError("content 与 source_path 必须且只能提供一个。")

        record = self.ensure_upload_target_ready(file_id=file_id, user=user)

        if source_path is not None:
            validation = validate_pdf_upload_path(
                filename=record.original_filename,
                content_type=content_type or record.mime_type,
                source_path=source_path,
                max_bytes=self.settings.jobs_upload_max_bytes,
                max_pages=self.settings.pdf_upload_max_pages,
                size_bytes=precomputed_size_bytes,
                max_memory_bytes=self.settings.poppler_linux_max_memory_bytes,
                page_count_reader=(
                    self.pdf_sandbox_client.read_page_count_from_path
                    if self.pdf_sandbox_client is not None
                    else None
                ),
            )
            if validation.size_bytes != record.size_bytes:
                raise ApplicationError("invalid_request", "上传内容大小与授权元数据不一致。")
            if precomputed_sha256 is not None:
                checksum_sha256 = precomputed_sha256
            else:
                _measured_size, checksum_sha256 = _hash_and_size_file(source_path)
            if record.checksum_sha256 and record.checksum_sha256 != checksum_sha256:
                raise ApplicationError("conflict", "上传内容 checksum 与授权元数据不一致。")
            etag = self._write_object_from_path(record, source_path, checksum=checksum_sha256)
        else:
            assert content is not None
            validation = validate_pdf_upload(
                filename=record.original_filename,
                content_type=content_type or record.mime_type,
                content=content,
                max_bytes=self.settings.jobs_upload_max_bytes,
                max_pages=self.settings.pdf_upload_max_pages,
                max_memory_bytes=self.settings.poppler_linux_max_memory_bytes,
                page_count_reader=(
                    self.pdf_sandbox_client.read_page_count_bytes
                    if self.pdf_sandbox_client is not None
                    else None
                ),
            )
            if validation.size_bytes != record.size_bytes:
                raise ApplicationError("invalid_request", "上传内容大小与授权元数据不一致。")

            checksum_sha256 = f"sha256:{hashlib.sha256(content).hexdigest()}"
            if record.checksum_sha256 and record.checksum_sha256 != checksum_sha256:
                raise ApplicationError("conflict", "上传内容 checksum 与授权元数据不一致。")

            etag = self._write_object(record, content)
        metadata = dict(record.metadata)
        metadata.update(
            {
                "page_count": validation.page_count,
                "uploaded_size_bytes": validation.size_bytes,
            }
        )
        current = self.repository.get_document_file(file_id)
        if (current is not None and current.status == "uploaded" and current.deletion_claim is None
                and current.checksum_sha256 == checksum_sha256 and current.size_bytes == validation.size_bytes):
            return current
        return self.repository.update_document_file(
            file_id,
            status="uploaded",
            size_bytes=validation.size_bytes,
            checksum_sha256=checksum_sha256,
            etag=etag,
            metadata=metadata,
            updated_at=utc_now(),
        )

    def resolve_local_object_path(self, object_key: str) -> Path:
        """把本地 object_key 解析到实际路径，供测试和本地调试验证。"""

        root = self._local_object_root().resolve()
        candidate = (root / object_key).resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError(f"object_key 越界: {object_key}")
        return candidate

    def read_file_content(self, record: DocumentFileRecord) -> bytes:
        """读取 document_file 二进制内容，供中小资产解析与校验使用。"""

        if record.deletion_claim is not None:
            raise ApplicationError("conflict", "文件已预留删除，不能读取。")
        if record.storage_provider == "s3":
            response = self._s3_client().get_object(Bucket=record.bucket, Key=record.object_key)
            body = response["Body"]
            try:
                return body.read()
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
        return self.resolve_file_object_path(record).read_bytes()

    @contextmanager
    def _open_file_chunk_stream(self, record: DocumentFileRecord) -> Iterator[Iterator[bytes]]:
        """按 1 MiB 分块流式打开本地或 S3 文件，确保 S3 响应流在退出时关闭。"""

        if record.deletion_claim is not None:
            raise ApplicationError("conflict", "文件已预留删除，不能读取。")
        if record.storage_provider == "s3":
            response = self._s3_client().get_object(Bucket=record.bucket, Key=record.object_key)
            body = response["Body"]

            def _s3_chunks() -> Iterator[bytes]:
                iter_chunks = getattr(body, "iter_chunks", None)
                if callable(iter_chunks):
                    for chunk in iter_chunks(chunk_size=_STREAM_CHUNK_BYTES):
                        if chunk:
                            yield chunk
                else:
                    while chunk := body.read(_STREAM_CHUNK_BYTES):
                        yield chunk

            try:
                yield _s3_chunks()
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
            return

        source_path = self.resolve_file_object_path(record)
        with source_path.open("rb") as src:
            def _local_chunks() -> Iterator[bytes]:
                while chunk := src.read(_STREAM_CHUNK_BYTES):
                    yield chunk

            yield _local_chunks()

    def measure_file_content(
        self,
        record: DocumentFileRecord,
        *,
        prefix_length: int = 0,
    ) -> FileContentMeasurement:
        """零落盘流式统计文件体积与 SHA-256，可选截取受限长度前缀字节。"""

        if type(prefix_length) is not int or prefix_length < 0 or prefix_length > _MAX_MEASURE_PREFIX_BYTES:
            raise ValueError(f"prefix_length 必须为 0..{_MAX_MEASURE_PREFIX_BYTES} 之间的整数。")
        digest = hashlib.sha256()
        size_bytes = 0
        prefix = bytearray()
        with self._open_file_chunk_stream(record) as chunks:
            for chunk in chunks:
                digest.update(chunk)
                size_bytes += len(chunk)
                if prefix_length > 0 and len(prefix) < prefix_length:
                    prefix.extend(chunk[: prefix_length - len(prefix)])
        return FileContentMeasurement(
            size_bytes=size_bytes,
            checksum_sha256=f"sha256:{digest.hexdigest()}",
            prefix=bytes(prefix),
        )

    def verify_result_candidate_object(self, record: DocumentFileRecord) -> str | None:
        """核验未选定结果候选的底层物理对象完整性并提取真实存储 ETag；任一条件不满足返回 None。"""

        now = utc_now()
        if record.deletion_claim is not None or record.expires_at is None:
            return None
        expires_at = record.expires_at if record.expires_at.tzinfo is not None else record.expires_at.replace(tzinfo=now.tzinfo)
        if expires_at <= now:
            return None
        try:
            if record.storage_provider == "s3":
                client = self._s3_client()
                response = client.get_object(Bucket=record.bucket, Key=record.object_key)
                body = response["Body"]
                digest = hashlib.sha256()
                size_bytes = 0
                try:
                    iter_chunks = getattr(body, "iter_chunks", None)
                    if callable(iter_chunks):
                        for chunk in iter_chunks(chunk_size=_STREAM_CHUNK_BYTES):
                            if chunk:
                                digest.update(chunk)
                                size_bytes += len(chunk)
                    else:
                        while chunk := body.read(_STREAM_CHUNK_BYTES):
                            digest.update(chunk)
                            size_bytes += len(chunk)
                finally:
                    close = getattr(body, "close", None)
                    if callable(close):
                        close()
                if size_bytes != record.size_bytes or f"sha256:{digest.hexdigest()}" != record.checksum_sha256:
                    return None
                raw_etag = response.get("ETag") if isinstance(response, dict) else None
                if not raw_etag:
                    head_object = getattr(client, "head_object", None)
                    if callable(head_object):
                        head_resp = head_object(Bucket=record.bucket, Key=record.object_key)
                        raw_etag = head_resp.get("ETag") if isinstance(head_resp, dict) else None
                normalized_etag = str(raw_etag).strip('"') if raw_etag else ""
                return normalized_etag or None

            measurement = self.measure_file_content(record)
            if measurement.size_bytes != record.size_bytes or measurement.checksum_sha256 != record.checksum_sha256:
                return None
            return measurement.checksum_sha256
        except Exception:
            return None

    def export_file_to_path(self, record: DocumentFileRecord, target_path: Path) -> tuple[int, str]:
        """按 1 MiB 分块将 document_file 流式导出到目标路径，并同步返回 (size_bytes, sha256)。"""

        if record.deletion_claim is not None:
            raise ApplicationError("conflict", "文件已预留删除，不能读取。")
        if target_path.is_symlink():
            raise ValueError("导出目标路径不能是符号链接。")
        digest = hashlib.sha256()
        size_bytes = 0
        opened_target = False
        try:
            with self._open_file_chunk_stream(record) as chunks:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                with target_path.open("wb") as dst:
                    opened_target = True
                    for chunk in chunks:
                        dst.write(chunk)
                        digest.update(chunk)
                        size_bytes += len(chunk)
        except BaseException:
            if opened_target:
                target_path.unlink(missing_ok=True)
            raise
        return size_bytes, f"sha256:{digest.hexdigest()}"

    def create_presigned_download_url(self, record: DocumentFileRecord, *, expires_seconds: int) -> str:
        """为 S3 文件生成临时下载 URL；本地存储由 API 路由签发本地 URL。"""

        if record.file_type == "quality_report" or record.metadata.get("asset_role") == "table_evidence":
            raise ApplicationError("forbidden", "表格报告必须通过受控任务查询读取。")
        if record.storage_provider != "s3":
            raise ValueError("本地文件下载不支持 S3 presigned URL。")
        if not record.bucket:
            raise ApplicationError("service_unavailable", "S3 bucket 未配置。")
        if record.file_type.startswith("word_preview_"):
            expires_seconds = self.preview_download_ttl(record, expires_seconds=expires_seconds)
        return self._s3_client().generate_presigned_url(
            "get_object",
            Params={"Bucket": record.bucket, "Key": record.object_key},
            ExpiresIn=expires_seconds,
        )

    def preview_download_ttl(self, record: DocumentFileRecord, *, expires_seconds: int) -> int:
        """预览直连 URL 的有效期同时受文件、主件和现有签发上限约束。"""
        source = self.repository.get_document_file(record.metadata.get("source_result_file_id", ""))
        if source is None or source.expires_at is None or record.expires_at is None:
            raise ApplicationError("conflict", "预览文件缺少有效主件保留期。")
        expiries = [file.expires_at for file in (source, record) if not self.is_publication_retained(file)]
        ttl = min(expires_seconds, self.settings.oss_download_presign_expires_seconds,
                  *(int((expiry - utc_now()).total_seconds()) for expiry in expiries))
        if ttl <= 0:
            raise ApplicationError("conflict", "预览文件或主件已过期。")
        return ttl

    def preview_retention_physical_delete(
        self,
        file_ids: list[str],
        *,
        now: datetime | None = None,
    ) -> FileRetentionDeleteReport:
        """预览 selected expired 文件的物理删除结果，不修改 metadata 或二进制。"""

        generated_at = self._normalize_datetime(now or utc_now())
        requested_file_ids = self._validate_retention_delete_file_ids(file_ids)
        items = [
            self._preview_retention_delete_item(file_id, now=generated_at)
            for file_id in requested_file_ids
        ]
        return self._build_retention_delete_report(
            generated_at=generated_at,
            action_mode="delete_preview",
            requested_file_ids=requested_file_ids,
            items=items,
        )

    def execute_retention_physical_delete(
        self,
        file_ids: list[str],
        *,
        reason: str,
        confirmation: str,
        now: datetime | None = None,
    ) -> FileRetentionDeleteReport:
        """执行 selected expired 文件的物理删除，并把成功项 metadata 标记为 deleted。"""

        normalized_reason = reason.strip()
        if not normalized_reason:
            raise ApplicationError("invalid_request", "reason 不能为空。")
        if confirmation != RETENTION_DELETE_CONFIRMATION_PHRASE:
            raise ApplicationError(
                "invalid_request",
                f"confirmation 必须为 {RETENTION_DELETE_CONFIRMATION_PHRASE}。",
            )
        generated_at = self._normalize_datetime(now or utc_now())
        requested_file_ids = self._validate_retention_delete_file_ids(file_ids)
        items = [
            self._execute_retention_delete_item(file_id, now=generated_at)
            for file_id in requested_file_ids
        ]
        return self._build_retention_delete_report(
            generated_at=generated_at,
            action_mode="delete_execute",
            requested_file_ids=requested_file_ids,
            items=items,
        )

    def preview_document_job_physical_delete(
        self,
        file_ids: list[str],
        *,
        now: datetime | None = None,
    ) -> FileRetentionDeleteReport:
        """预览任务删除需要清理的 document_file，不要求文件先进入 expired。"""

        generated_at = self._normalize_datetime(now or utc_now())
        requested_file_ids = self._validate_retention_delete_file_ids(file_ids)
        items = [
            self._preview_document_job_delete_item(file_id, now=generated_at)
            for file_id in requested_file_ids
        ]
        return self._build_retention_delete_report(
            generated_at=generated_at,
            action_mode="delete_preview",
            requested_file_ids=requested_file_ids,
            items=items,
        )

    def execute_document_job_physical_delete(
        self,
        file_ids: list[str],
        *,
        now: datetime | None = None,
        claim_ids_by_file_id: dict[str, str] | None = None,
        allow_pending_upload_file_ids: set[str] | None = None,
        allow_reclaim: bool = True,
        enforce_batch_limit: bool = False,
    ) -> FileRetentionDeleteReport:
        """执行任务删除需要清理的 document_file（支持分块、S3 真实删除与悬挂预留接管）。"""

        generated_at = self._normalize_datetime(now or utc_now())
        requested_file_ids = self._validate_retention_delete_file_ids(
            file_ids,
            enforce_batch_limit=enforce_batch_limit,
        )
        claim_map = claim_ids_by_file_id or {}
        pending_set = allow_pending_upload_file_ids or set()
        items = [
            self._execute_document_job_delete_item(
                file_id,
                now=generated_at,
                expected_claim_id=claim_map.get(file_id),
                allow_pending_upload=file_id in pending_set,
                allow_reclaim=allow_reclaim,
            )
            for file_id in requested_file_ids
        ]
        return self._build_retention_delete_report(
            generated_at=generated_at,
            action_mode="delete_execute",
            requested_file_ids=requested_file_ids,
            items=items,
        )

    def register_generated_content(
        self,
        *,
        tenant_id: str,
        company_id: str,
        job_id: str,
        created_by: str | None,
        file_type: DocumentFileType,
        filename: str,
        mime_type: str,
        content: bytes | None = None,
        source_path: Path | None = None,
        metadata: dict[str, Any] | None = None,
        expires_at: datetime | None = None,
        object_version: str | None = None,
    ) -> DocumentFileRecord:
        """登记 Worker 产物；支持内存字节或本地文件流式写入，避免大包整文件进内存。"""

        if (content is None) == (source_path is None):
            raise ValueError("content 与 source_path 必须且只能提供一个。")
        file_id = f"file_{uuid4().hex[:12]}"
        provider = self._storage_provider()
        bucket = self._bucket_for(provider)
        if provider == "s3" and not bucket:
            raise ApplicationError("service_unavailable", "S3 bucket 未配置。")
        preview = file_type in WORD_PREVIEW_FILE_TYPES
        object_key = self._generated_object_key_for(
            tenant_id=tenant_id,
            job_id=job_id,
            file_type=file_type,
            file_id=file_id,
            filename=filename,
            provider=provider,
            object_version=object_version,
        )
        now = utc_now()
        if source_path is not None:
            size_bytes, checksum_sha256 = _hash_and_size_file(source_path)
        else:
            assert content is not None
            size_bytes = len(content)
            checksum_sha256 = f"sha256:{hashlib.sha256(content).hexdigest()}"
        record = DocumentFileRecord(
            id=file_id,
            tenant_id=tenant_id,
            company_id=company_id,
            job_id=job_id,
            file_type=file_type,
            storage_provider=provider,
            bucket=bucket,
            object_key=object_key,
            original_filename=Path(filename).name,
            mime_type=mime_type,
            size_bytes=size_bytes,
            checksum_sha256=checksum_sha256,
            status="pending_upload" if preview else "uploaded",
            expires_at=expires_at or now + timedelta(days=self.retention_days_resolver(file_type)),
            metadata={**(metadata or {}), "word_preview_artifact_protocol": 1} if preview else (metadata or {}),
            created_by=created_by,
            created_at=now,
            updated_at=now,
        )
        written_object = False
        written_etag: str | None = None
        try:
            if preview:
                # 插入失败时尚无对象；对象或确认失败时保留 metadata 与独立 key 供恢复/清理。
                self.repository.create_document_file(record)
            if source_path is not None:
                written_etag = self._write_object_from_path(record, source_path, checksum=checksum_sha256)
            else:
                assert content is not None
                written_etag = self._write_object(record, content)
            written_object = True
            if preview:
                return self.repository.update_document_file(record.id, status="uploaded", etag=written_etag, updated_at=utc_now())
            stored = record.model_copy(update={"etag": written_etag, "updated_at": utc_now()})
            self.repository.create_document_file(stored)
        except Exception:
            if written_object and not preview:
                self._best_effort_cleanup_unregistered_object(record, expected_etag=written_etag)
            if object_version is None:
                raise
            # 存储/仓储异常可能含对象路径；本版审核证据失败不能进入公开错误或 traceback。
            raise GeneratedArtifactWriteError("审核证据文件保存失败，请重试或联系管理员。") from None
        return stored

    def _best_effort_cleanup_unregistered_object(
        self,
        record: DocumentFileRecord,
        *,
        expected_etag: str | None = None,
    ) -> str:
        """元数据入库失败时立即尝试回收本次新写的唯一物理对象，避免留下无主孤儿。"""

        rollback_outcome = "skipped"
        try:
            if record.storage_provider in RETENTION_DELETE_SUPPORTED_LOCAL_PROVIDERS:
                target_path = self.resolve_file_object_path(record)
                target_path.unlink(missing_ok=True)
                rollback_outcome = "deleted"
            elif record.storage_provider == "s3":
                if self.s3_deletion_mode() == "real":
                    receipt = self.s3_deleter.delete_object(
                        bucket=record.bucket,
                        object_key=record.object_key,
                        expected_etag=expected_etag,
                        dry_run=False,
                    )
                    rollback_outcome = receipt.outcome
                else:
                    rollback_outcome = f"deferred_s3_{self.s3_deletion_mode()}"
        except Exception as cleanup_exc:
            rollback_outcome = f"cleanup_error:{type(cleanup_exc).__name__}"
        logger.warning(
            "产物元数据登记失败，已触发新写物理对象回滚 file_id=%s job_id=%s file_type=%s storage_provider=%s rollback_outcome=%s",
            record.id,
            record.job_id or "",
            record.file_type,
            record.storage_provider,
            rollback_outcome,
        )
        return rollback_outcome

    def local_storage_roots(self) -> dict[DocumentFileStorageProvider, Path]:
        """返回两类本地存储根目录（用于孤儿对象扫描，不泄露到公开接口）。"""
        return {
            "local_object": self.settings.jobs_artifact_object_store_dir.resolve(),
            "local_file": (self.settings.data_path / "document_file_objects").resolve(),
        }

    def register_result_candidate(
        self, *, tenant_id: str, company_id: str, job_id: str, created_by: str,
        filename: str, content: bytes, metadata: dict[str, Any], expires_at: datetime | None = None,
    ) -> DocumentFileRecord:
        """先持久化可追踪的私有候选，再写独立对象；返回值只供任务选定凭据。"""

        file_id = f"file_{uuid4().hex}"
        provider = self._storage_provider()
        bucket = self._bucket_for(provider)
        if provider == "s3" and not bucket:
            raise ApplicationError("service_unavailable", "S3 bucket 未配置。")
        now = utc_now()
        pending = DocumentFileRecord(
            id=file_id, tenant_id=tenant_id, company_id=company_id, job_id=job_id,
            created_by=created_by, file_type="generated_word", storage_provider=provider, bucket=bucket,
            object_key=self._object_key_for(tenant_id, file_id, filename, provider),
            original_filename=Path(filename).name,
            mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            size_bytes=len(content), checksum_sha256=f"sha256:{hashlib.sha256(content).hexdigest()}",
            status="pending_upload", expires_at=expires_at if expires_at is not None else now + timedelta(days=self.retention_days_resolver("generated_word")),
            metadata={**metadata, "document_job_result_protocol": 1}, created_at=now, updated_at=now,
        )
        self.repository.create_document_file(pending)
        etag = self._write_object(pending, content)
        # 对象写入后的描述只进入 receipt，落选候选保持 pending，不能被扫描晋升。
        return pending.model_copy(update={"status": "uploaded", "etag": etag})

    def _validate_retention_delete_file_ids(
        self,
        file_ids: list[str],
        *,
        enforce_batch_limit: bool = True,
    ) -> list[str]:
        """校验物理删除批量 file_id，避免空值、重复和手工批超限。"""

        if not file_ids:
            raise ApplicationError("invalid_request", "file_ids 不能为空。")
        if enforce_batch_limit and len(file_ids) > RETENTION_DELETE_BATCH_LIMIT:
            raise ApplicationError(
                "invalid_request",
                f"单次最多允许处理 {RETENTION_DELETE_BATCH_LIMIT} 个文件。",
            )
        normalized = [file_id.strip() for file_id in file_ids]
        if any(not file_id for file_id in normalized):
            raise ApplicationError("invalid_request", "file_ids 不能包含空白项。")
        if len(set(normalized)) != len(normalized):
            raise ApplicationError("invalid_request", "file_ids 不能包含重复项。")
        return normalized

    def _preview_retention_delete_item(self, file_id: str, *, now: datetime) -> FileRetentionDeleteItem:
        """构建单个文件的物理删除预览结果。"""

        record = self.repository.get_document_file(file_id)
        if record is None:
            return FileRetentionDeleteItem(
                file_id=file_id,
                job_id=None,
                file_type=None,
                storage_provider=None,
                status_before=None,
                status_after=None,
                object_key=None,
                size_bytes=None,
                outcome="skipped_not_found",
                reason="文件 metadata 不存在。",
            )
        eligibility = self._retention_delete_eligibility(record, now=now)
        return self._build_retention_delete_item(
            record,
            outcome=eligibility[0],
            reason=eligibility[1],
            status_after=record.status,
        )

    def _execute_retention_delete_item(self, file_id: str, *, now: datetime) -> FileRetentionDeleteItem:
        """执行单个文件删除；不符合条件的文件只返回 skip outcome。"""

        record = self.repository.get_document_file(file_id)
        if record is None:
            return FileRetentionDeleteItem(
                file_id=file_id,
                job_id=None,
                file_type=None,
                storage_provider=None,
                status_before=None,
                status_after=None,
                object_key=None,
                size_bytes=None,
                outcome="skipped_not_found",
                reason="文件 metadata 不存在。",
            )
        outcome, reason = self._retention_delete_eligibility(record, now=now)
        if outcome != "deletable":
            return self._build_retention_delete_item(
                record,
                outcome=outcome,
                reason=reason,
                status_after=record.status,
            )
        return self._delete_retention_object(record, now=now)

    def _preview_document_job_delete_item(self, file_id: str, *, now: datetime) -> FileRetentionDeleteItem:
        """构建任务删除流程的单文件清理预览，不要求 retention 过期。"""

        record = self.repository.get_document_file(file_id)
        if record is None:
            return FileRetentionDeleteItem(
                file_id=file_id,
                job_id=None,
                file_type=None,
                storage_provider=None,
                status_before=None,
                status_after=None,
                object_key=None,
                size_bytes=None,
                outcome="skipped_not_found",
                reason="文件 metadata 不存在。",
            )
        outcome, reason = self._document_job_delete_eligibility(record, now=now)
        if outcome != "deletable":
            return self._build_retention_delete_item(
                record,
                outcome=outcome,
                reason=reason,
                status_after=record.status,
            )
        return self._build_retention_delete_item(
            record,
            outcome="deletable",
            reason="任务删除将清理该文件。",
            status_after=record.status,
        )

    def _execute_document_job_delete_item(
        self,
        file_id: str,
        *,
        now: datetime,
        expected_claim_id: str | None = None,
        allow_pending_upload: bool = False,
        allow_reclaim: bool = True,
    ) -> FileRetentionDeleteItem:
        """执行任务删除流程的单文件清理；底层删除逻辑与 retention 删除共用。"""

        record = self.repository.get_document_file(file_id)
        if record is None:
            return FileRetentionDeleteItem(
                file_id=file_id,
                job_id=None,
                file_type=None,
                storage_provider=None,
                status_before=None,
                status_after=None,
                object_key=None,
                size_bytes=None,
                outcome="skipped_not_found",
                reason="文件 metadata 不存在。",
            )
        outcome, reason = self._document_job_delete_eligibility(
            record,
            now=now,
            expected_claim_id=expected_claim_id,
            allow_pending_upload=allow_pending_upload,
            allow_reclaim=allow_reclaim,
        )
        if outcome != "deletable":
            return self._build_retention_delete_item(
                record,
                outcome=outcome,
                reason=reason,
                status_after=record.status,
            )
        return self._delete_retention_object(
            record,
            now=now,
            expected_claim_id=expected_claim_id,
            allow_reclaim=allow_reclaim,
            allow_pending_upload=allow_pending_upload,
        )

    def _is_deletion_claim_reclaimable(
        self,
        record: DocumentFileRecord,
        *,
        now: datetime,
        expected_claim_id: str | None = None,
    ) -> bool:
        """判断已有 deletion_claim 是否属于本次同 ID 重试或已超租约可接管。"""

        if record.deletion_claim is None:
            return True
        if expected_claim_id is not None and record.deletion_claim == expected_claim_id:
            return True
        updated = self._normalize_datetime(record.updated_at)
        now_utc = self._normalize_datetime(now)
        return (now_utc - updated).total_seconds() >= self.settings.file_deletion_claim_lease_seconds

    def _check_storage_delete_eligibility(self, record: DocumentFileRecord) -> tuple[str, str] | None:
        """统一校验本地与 S3 存储的删除前置条件与三层安全开关。"""

        if record.storage_provider in RETENTION_DELETE_SUPPORTED_LOCAL_PROVIDERS:
            if not record.object_key.strip():
                return "skipped_missing_object_key", "文件缺少 object_key，不能物理删除。"
            return None
        if record.storage_provider == "s3":
            mode = self.s3_deletion_mode()
            if mode == "kill_switch":
                return "skipped_s3_kill_switch", "S3 删除熔断开关（kill_switch）已启用，已跳过物理删除。"
            if mode == "disabled":
                return "skipped_unsupported_storage", f"暂不支持物理删除 storage_provider={record.storage_provider}。"
            if not record.bucket.strip() or not record.object_key.strip():
                return "skipped_missing_object_key", "S3 文件缺少 bucket 或 object_key，不能物理删除。"
            return None
        return "skipped_unsupported_storage", f"暂不支持物理删除 storage_provider={record.storage_provider}。"

    def _document_job_delete_eligibility(
        self,
        record: DocumentFileRecord,
        *,
        now: datetime | None = None,
        expected_claim_id: str | None = None,
        allow_pending_upload: bool = False,
        allow_reclaim: bool = False,
    ) -> tuple[str, str]:
        """判断任务删除流程是否可直接清理该文件，不要求 retention 过期。"""

        if self.is_publication_retained(record):
            return "skipped_publication_protected", "文件已被发布记录永久引用。"
        # deleted 只能由与预留匹配的收尾写入，故已删除记录即便仍带预留也属已完成删除；
        # 预留检查只拦截“已预留但未收尾且不可接管”的中间态。
        if record.status == "deleted":
            return "skipped_already_deleted", "文件 metadata 已是 deleted。"
        if record.deletion_claim is not None:
            if not (allow_reclaim and self._is_deletion_claim_reclaimable(
                record, now=now or utc_now(), expected_claim_id=expected_claim_id
            )):
                return "skipped_deletion_reserved", "文件已预留删除，需核对原删除结果。"
        if record.status == "pending_upload" and not allow_pending_upload:
            return "skipped_pending_upload", "文件仍处于 pending_upload，未执行物理删除。"
        storage_issue = self._check_storage_delete_eligibility(record)
        if storage_issue is not None:
            return storage_issue
        return "deletable", "eligible_document_job_file"

    def _retention_delete_eligibility(self, record: DocumentFileRecord, *, now: datetime) -> tuple[str, str]:
        """判断文件是否满足保留期物理删除条件。"""

        if self.is_publication_retained(record):
            return "skipped_publication_protected", "文件已被发布记录永久引用。"
        if record.status == "deleted":
            return "skipped_already_deleted", "文件 metadata 已是 deleted。"
        if record.deletion_claim is not None:
            return "skipped_deletion_reserved", "文件已预留删除，需核对原删除结果。"
        if record.status != "expired":
            return "skipped_not_expired_status", "文件必须先标记为 expired。"
        if record.expires_at is None:
            return "skipped_not_expired_time", "文件缺少 expires_at，不能物理删除。"
        expires_at = self._normalize_datetime(record.expires_at)
        if expires_at > now:
            return "skipped_not_expired_time", "文件尚未超过 expires_at。"
        storage_issue = self._check_storage_delete_eligibility(record)
        if storage_issue is not None:
            return storage_issue
        return "deletable", "eligible_expired_file"

    def _delete_retention_object(
        self,
        record: DocumentFileRecord,
        *,
        now: datetime,
        expected_claim_id: str | None = None,
        allow_reclaim: bool = False,
        allow_pending_upload: bool = False,
    ) -> FileRetentionDeleteItem:
        """统一分派本地与 S3 对象物理删除；仅验证删除成功后才标记 metadata 为 deleted。"""

        if record.storage_provider == "s3":
            return self._delete_retention_s3_object(
                record,
                now=now,
                expected_claim_id=expected_claim_id,
                allow_reclaim=allow_reclaim,
                allow_pending_upload=allow_pending_upload,
            )
        return self._delete_retention_local_object(
            record,
            now=now,
            expected_claim_id=expected_claim_id,
            allow_reclaim=allow_reclaim,
            allow_pending_upload=allow_pending_upload,
        )

    def _reserve_or_reclaim_deletion_claim(
        self,
        record: DocumentFileRecord,
        *,
        claim_id: str,
        now: datetime,
        expected_claim_id: str | None,
        allow_reclaim: bool,
        allow_pending_upload: bool,
    ) -> DocumentFileRecord:
        if allow_reclaim or allow_pending_upload:
            return self.repository.reclaim_document_file_deletion(
                record.id,
                new_claim_id=claim_id,
                now=now,
                expected_claim_id=expected_claim_id,
                lease_seconds=self.settings.file_deletion_claim_lease_seconds,
                allow_pending_upload=allow_pending_upload,
            )
        return self.repository.reserve_document_file_deletion(record.id, claim_id=claim_id, now=now)

    def _delete_retention_s3_object(
        self,
        record: DocumentFileRecord,
        *,
        now: datetime,
        expected_claim_id: str | None = None,
        allow_reclaim: bool = False,
        allow_pending_upload: bool = False,
    ) -> FileRetentionDeleteItem:
        """执行 S3 物理删除（支持 dry-run 只读核验与真实删除+二次 HeadObject 闭环）。"""

        mode = self.s3_deletion_mode()
        raw_version = record.metadata.get("s3_version_id")
        version_id = raw_version.strip() if isinstance(raw_version, str) and raw_version.strip() else None

        if mode == "dry_run":
            receipt = self.s3_deleter.delete_object_idempotent(
                bucket=record.bucket,
                object_key=record.object_key,
                version_id=version_id,
                expected_etag=record.etag,
            )
            reason = (
                "S3 dry-run 核验对象存在，未执行物理删除。"
                if receipt.outcome == "dry_run_verified"
                else "S3 dry-run 核验对象已不存在，未变更 metadata。"
                if receipt.outcome == "dry_run_missing"
                else f"S3 dry-run 预检失败: {receipt.error_code or 'unknown'}"
            )
            return self._build_retention_delete_item(
                record,
                outcome=receipt.outcome,
                reason=reason,
                status_after=record.status,
                deleted=False,
                metadata_updated=False,
                error_code=receipt.error_code,
                s3_receipt=receipt,
            )

        claimed = None
        claim_id = "deletion_" + uuid4().hex
        try:
            claimed = self._reserve_or_reclaim_deletion_claim(
                record,
                claim_id=claim_id,
                now=now,
                expected_claim_id=expected_claim_id,
                allow_reclaim=allow_reclaim,
                allow_pending_upload=allow_pending_upload,
            )
        except (OSError, ValueError) as exc:
            return self._build_retention_delete_item(
                record,
                outcome="failed",
                reason=f"S3 删除预留失败: {exc.__class__.__name__}",
                status_after=record.status,
                deleted=False,
                metadata_updated=False,
                error_code="file_deletion_reserve_failed",
            )

        receipt = self.s3_deleter.delete_object_idempotent(
            bucket=claimed.bucket,
            object_key=claimed.object_key,
            version_id=version_id,
            expected_etag=claimed.etag,
        )
        if receipt.outcome not in {"deleted", "already_missing"} or not receipt.verified_absent:
            return self._build_retention_delete_item(
                record,
                outcome="failed",
                reason=f"S3 物理删除未确认完成（{receipt.error_code or receipt.outcome}），已保留删除预留以支持重试。",
                status_after=claimed.status,
                deleted=False,
                metadata_updated=True,
                claim_id=claim_id,
                error_code=receipt.error_code or "s3_delete_failed",
                s3_receipt=receipt,
            )

        try:
            updated = self.repository.finish_document_file_deletion(
                record.id,
                claim_id=claim_id,
                now=now,
                metadata_patch={
                    "s3_delete_receipt": receipt.to_dict(),
                    "artifact_lifecycle": "deleted",
                },
            )
        except (OSError, ValueError) as exc:
            return self._build_retention_delete_item(
                record,
                outcome="failed",
                reason=f"S3 对象已确认清理，但 metadata 收尾失败，已保留删除预留: {exc.__class__.__name__}",
                status_after=claimed.status,
                deleted=receipt.outcome == "deleted",
                metadata_updated=True,
                claim_id=claim_id,
                error_code="file_deletion_finish_failed",
                s3_receipt=receipt,
            )
        return self._build_retention_delete_item(
            record,
            outcome=receipt.outcome,
            reason="S3 对象已删除并通过二次核验。" if receipt.outcome == "deleted" else "S3 对象已不存在，按幂等清理处理。",
            status_after=updated.status,
            deleted=receipt.outcome == "deleted",
            metadata_updated=True,
            claim_id=claim_id,
            s3_receipt=receipt,
        )

    def _delete_retention_local_object(
        self,
        record: DocumentFileRecord,
        *,
        now: datetime,
        expected_claim_id: str | None = None,
        allow_reclaim: bool = False,
        allow_pending_upload: bool = False,
    ) -> FileRetentionDeleteItem:
        """删除本地 document_file 二进制，并在成功或已缺失时保留 metadata 但标记 deleted。"""

        claimed = None
        deleted = False
        claim_id = "deletion_" + uuid4().hex
        try:
            claimed = self._reserve_or_reclaim_deletion_claim(
                record,
                claim_id=claim_id,
                now=now,
                expected_claim_id=expected_claim_id,
                allow_reclaim=allow_reclaim,
                allow_pending_upload=allow_pending_upload,
            )
            object_path = self.resolve_file_object_path(claimed)
            if object_path.exists():
                object_path.unlink()
                outcome = "deleted"
                reason = "本地文件已删除。"
                deleted = True
            else:
                outcome = "already_missing"
                reason = "本地文件已不存在，按幂等清理处理。"
                deleted = False
            updated = self.repository.finish_document_file_deletion(
                record.id,
                claim_id=claim_id,
                now=now,
                metadata_patch={"artifact_lifecycle": "deleted"},
            )
        except (OSError, ValueError) as exc:
            # 预留与 unlink 是分别已确认的事实，后续失败不能把它们报告为未发生。
            reason = (f"删除预留已保留，需核对本地对象及 metadata: {exc.__class__.__name__}"
                      if claimed is not None else f"删除预留或路径校验失败: {exc.__class__.__name__}")
            return self._build_retention_delete_item(
                record, outcome="failed", reason=reason,
                status_after=claimed.status if claimed is not None else record.status,
                deleted=deleted, metadata_updated=claimed is not None,
                claim_id=claim_id if claimed is not None else None,
                error_code="local_delete_failed" if claimed is not None else "file_deletion_reserve_failed",
            )
        return self._build_retention_delete_item(
            record,
            outcome=outcome,
            reason=reason,
            status_after=updated.status,
            deleted=deleted,
            metadata_updated=True,
            claim_id=claim_id,
        )

    def _build_retention_delete_item(
        self,
        record: DocumentFileRecord,
        *,
        outcome: str,
        reason: str,
        status_after: str,
        deleted: bool = False,
        metadata_updated: bool = False,
        claim_id: str | None = None,
        error_code: str | None = None,
        s3_receipt: S3DeleteReceipt | None = None,
    ) -> FileRetentionDeleteItem:
        """把 document_file metadata 和 outcome 组合为稳定删除结果项。"""

        return FileRetentionDeleteItem(
            file_id=record.id,
            job_id=record.job_id,
            file_type=record.file_type,
            storage_provider=record.storage_provider,
            status_before=record.status,
            status_after=status_after,
            object_key=record.object_key,
            size_bytes=record.size_bytes,
            outcome=outcome,
            reason=reason,
            deleted=deleted,
            metadata_updated=metadata_updated,
            s3_delete_contract=self._build_s3_delete_contract(record, receipt=s3_receipt),
            claim_id=claim_id,
            error_code=error_code,
            s3_receipt=s3_receipt,
        )

    def _build_s3_delete_contract(
        self,
        record: DocumentFileRecord,
        *,
        receipt: S3DeleteReceipt | None = None,
    ) -> FileRetentionS3DeleteContract | None:
        """为 S3 文件生成安全合同或真实回执摘要，不读取 secret。"""

        if record.storage_provider != "s3":
            return None
        bucket = record.bucket.strip()
        object_key = record.object_key.strip()
        missing_target_fields = []
        if not bucket:
            missing_target_fields.append("bucket")
        if not object_key:
            missing_target_fields.append("object_key")
        version_id = record.metadata.get("s3_version_id")
        normalized_version_id = version_id.strip() if isinstance(version_id, str) and version_id.strip() else None

        if receipt is not None:
            real_executed = receipt.adapter_mode == "real" and receipt.outcome in {"deleted", "already_missing"}
            return FileRetentionS3DeleteContract(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode=receipt.adapter_mode,
                bucket=receipt.bucket,
                object_key=receipt.object_key,
                version_id=receipt.version_id,
                target_exact=not missing_target_fields,
                missing_target_fields=missing_target_fields,
                expected_outcome=(
                    receipt.outcome if receipt.outcome != "skipped_disabled" else "fake_skipped"
                ),
                safety={
                    "real_s3_delete_executed": real_executed,
                    "fake_s3_delete_executed": receipt.adapter_mode == "fake",
                    "metadata_mutated": real_executed and receipt.verified_absent,
                    "audit_events_written": False,
                    "requires_future_real_adapter": False,
                },
                delete_marker=receipt.delete_marker,
                provider_request_id=receipt.provider_request_id,
                verified_absent=receipt.verified_absent,
                error_code=receipt.error_code,
                retryable=receipt.retryable,
            )

        mode = self.s3_deletion_mode()
        if mode == "disabled":
            return FileRetentionS3DeleteContract(
                contract_version=S3_DELETE_FAKE_CONTRACT_VERSION,
                adapter_mode="fake",
                bucket=bucket,
                object_key=object_key,
                version_id=normalized_version_id,
                target_exact=not missing_target_fields,
                missing_target_fields=missing_target_fields,
                expected_outcome="fake_skipped",
                safety={
                    "real_s3_delete_executed": False,
                    "fake_s3_delete_executed": True,
                    "metadata_mutated": False,
                    "audit_events_written": False,
                    "requires_future_real_adapter": False,
                },
            )
        if mode == "kill_switch":
            return FileRetentionS3DeleteContract(
                contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
                adapter_mode="real",
                bucket=bucket,
                object_key=object_key,
                version_id=normalized_version_id,
                target_exact=not missing_target_fields,
                missing_target_fields=missing_target_fields,
                expected_outcome="skipped_kill_switch",
                safety={
                    "real_s3_delete_executed": False,
                    "fake_s3_delete_executed": False,
                    "metadata_mutated": False,
                    "audit_events_written": False,
                    "requires_future_real_adapter": False,
                },
            )
        return FileRetentionS3DeleteContract(
            contract_version=S3_DELETE_REAL_CONTRACT_VERSION,
            adapter_mode="dry_run" if mode == "dry_run" else "real",
            bucket=bucket,
            object_key=object_key,
            version_id=normalized_version_id,
            target_exact=not missing_target_fields,
            missing_target_fields=missing_target_fields,
            expected_outcome="dry_run_verified" if mode == "dry_run" else "deleted",
            safety={
                "real_s3_delete_executed": False,
                "fake_s3_delete_executed": False,
                "metadata_mutated": False,
                "audit_events_written": False,
                "requires_future_real_adapter": False,
            },
        )

    def _build_retention_delete_report(
        self,
        *,
        generated_at: datetime,
        action_mode: Literal["delete_preview", "delete_execute"],
        requested_file_ids: list[str],
        items: list[FileRetentionDeleteItem],
    ) -> FileRetentionDeleteReport:
        """汇总删除预览或执行结果，供 API 和审计复用。"""

        totals = {
            "requested": len(requested_file_ids),
            "deletable": sum(1 for item in items if item.outcome == "deletable"),
            "deleted": sum(1 for item in items if item.outcome == "deleted"),
            "already_missing": sum(1 for item in items if item.outcome == "already_missing"),
            "skipped": sum(1 for item in items if item.outcome.startswith("skipped_")),
            "failed": sum(1 for item in items if item.outcome == "failed"),
            "metadata_updated": sum(1 for item in items if item.metadata_updated),
        }
        return FileRetentionDeleteReport(
            generated_at=generated_at,
            action_mode=action_mode,
            requested_file_ids=requested_file_ids,
            confirmation_phrase=RETENTION_DELETE_CONFIRMATION_PHRASE,
            totals=totals,
            items=items,
        )

    def resolve_file_object_path(self, record: DocumentFileRecord) -> Path:
        """按文件记录自身的 storage_provider 解析本地路径，避免运行时配置切换导致删错根目录。"""

        if record.storage_provider == "local_object":
            root = self.settings.jobs_artifact_object_store_dir.resolve()
        else:
            root = (self.settings.data_path / "document_file_objects").resolve()
        candidate = (root / record.object_key).resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError(f"object_key 越界: {record.object_key}")
        return candidate

    def _ensure_visible(self, record: DocumentFileRecord, user: AuthenticatedUser) -> None:
        if record.tenant_id != user.tenant_id or record.company_id != user.company_id:
            raise ApplicationError("forbidden", "无权限访问该文件。")
        if user.role == "admin":
            return
        if record.created_by == user.id:
            return
        raise ApplicationError("forbidden", "无权限访问该文件。")

    def _storage_provider(self) -> DocumentFileStorageProvider:
        if self.settings.jobs_artifact_storage_backend == "s3":
            return "s3"
        if self.settings.jobs_artifact_storage_backend == "local_object":
            return "local_object"
        return "local_file"

    def _bucket_for(self, provider: DocumentFileStorageProvider) -> str:
        if provider == "s3":
            return self.settings.jobs_artifact_s3_bucket
        if provider == "local_object":
            return "local-object"
        return "local-file"

    def _object_key_for(
        self,
        tenant_id: str,
        file_id: str,
        filename: str,
        provider: DocumentFileStorageProvider,
    ) -> str:
        safe_filename = _safe_object_filename(filename)
        logical_key = f"document-files/{_safe_path_part(tenant_id)}/{file_id}/{safe_filename}"
        if provider != "s3":
            return logical_key
        prefix = _normalize_key_prefix(self.settings.jobs_artifact_s3_key_prefix)
        if prefix:
            return f"{prefix}/{logical_key}"
        return logical_key

    def _generated_object_key_for(
        self,
        *,
        tenant_id: str,
        job_id: str,
        file_type: DocumentFileType,
        file_id: str,
        filename: str,
        provider: DocumentFileStorageProvider,
        object_version: str | None = None,
    ) -> str:
        """用本次登记身份隔离物理对象，避免同名重试覆盖已登记字节。"""

        safe_filename = _safe_object_filename(filename)
        if object_version is not None and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", object_version) is None:
            raise ValueError("生成文件的 object_version 必须是受控安全路径段。")
        version_segment = f"{object_version}/" if object_version is not None else ""
        logical_key = (
            f"document-jobs/{_safe_path_part(tenant_id)}/{_safe_path_part(job_id)}/"
            f"{_safe_path_part(file_type)}/{_safe_path_part(file_id)}/{version_segment}{safe_filename}"
        )
        if provider != "s3":
            return logical_key
        prefix = _normalize_key_prefix(self.settings.jobs_artifact_s3_key_prefix)
        if prefix:
            return f"{prefix}/{logical_key}"
        return logical_key

    def ensure_publication_physical_exclusive(self, records: tuple[DocumentFileRecord, ...]) -> None:
        """按实际存储 namespace 识别历史别名；不改写或迁移任何旧对象。"""
        from app.domains.document_jobs.publication import PublicationConflict, physical_identity

        def identity(file):
            if file.storage_provider == "s3":
                return ("s3", file.bucket, file.object_key)
            try:
                return ("local", str(self.resolve_file_object_path(file)))
            except (OSError, ValueError):
                raise PublicationConflict("publication_object_identity_unverified") from None

        # 仅全 S3 走 normalized_object_key 窄查；含任意本地存储文件时保留真实 .resolve() 全量防 symlink/双根别名校验。
        if records and all(record.storage_provider == "s3" for record in records):
            object_key_loader = getattr(self.repository, "list_document_files_by_normalized_object_keys", None)
            if callable(object_key_loader):
                keys = [record.object_key for record in records if record.object_key]
                if supports_keyword_argument(object_key_loader, "include_null_keys"):
                    inventory = object_key_loader(keys, include_null_keys=True)
                else:
                    inventory = object_key_loader(keys)
            else:
                inventory = self.repository.list_document_files()
        else:
            inventory = self.repository.list_document_files()
        identities = [(file.id, identity(file)) for file in inventory]
        for record in records:
            physical_identity(record)
            selected = identity(record)
            if any(file_id != record.id and locator == selected for file_id, locator in identities):
                raise PublicationConflict("publication_object_identity_unverified")

    def is_publication_retained(self, record: DocumentFileRecord) -> bool:
        """保留期只作为授权读取的例外，不修改原始 descriptor。"""
        return (record.status == "uploaded" and record.deletion_claim is None
                and self.repository.is_document_file_protected(record.id))

    def list_publication_retained_file_ids(self, records: Sequence[DocumentFileRecord]) -> set[str]:
        """批量判断给定文件集合中处于发布保留态的子集，避免任务删除循环逐条查库。"""

        eligible_ids = [
            record.id
            for record in records
            if record.status == "uploaded" and record.deletion_claim is None
        ]
        if not eligible_ids:
            return set()
        if use_batch_protected_lookup(self.repository):
            return set(self.repository.list_protected_file_ids(eligible_ids))
        return {file_id for file_id in eligible_ids if self.repository.is_document_file_protected(file_id)}

    def _write_object(self, record: DocumentFileRecord, content: bytes) -> str | None:
        """创建后永不覆盖；迟到上传只能只读复用相同实物。"""
        current = self.repository.get_document_file(record.id)
        if current is not None and (current.status in {"expired", "deleted"} or current.deletion_claim is not None
                or current.expires_at is not None and current.expires_at <= utc_now()):
            raise ApplicationError("conflict", "文件生命周期已失效，不能写入对象。")
        checksum = f"sha256:{hashlib.sha256(content).hexdigest()}"
        if record.storage_provider == "s3":
            try:
                response = self._s3_client().put_object(Bucket=record.bucket, Key=record.object_key,
                    Body=content, ContentType=record.mime_type, IfNoneMatch="*")
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") not in {"PreconditionFailed", "412"}:
                    raise
                if self.read_file_content(record) != content:
                    raise ApplicationError("conflict", "既有对象内容不同，不能覆盖。") from None
                return current.etag if current is not None else record.etag
            etag = response.get("ETag") if isinstance(response, dict) else None
            return str(etag).strip('"') if etag else None
        target_path = self.resolve_file_object_path(record)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=target_path.name + ".", suffix=".tmp", dir=target_path.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(content)
            try:
                os.link(temporary, target_path)
            except FileExistsError:
                if target_path.read_bytes() != content:
                    raise ApplicationError("conflict", "既有对象内容不同，不能覆盖。") from None
        finally:
            temporary.unlink(missing_ok=True)
        return checksum

    def _write_object_from_path(
        self,
        record: DocumentFileRecord,
        source_path: Path,
        *,
        checksum: str,
    ) -> str | None:
        """按分块流式写入本地文件对象，保持创建后永不覆盖与同内容幂等复用。"""
        current = self.repository.get_document_file(record.id)
        if current is not None and (current.status in {"expired", "deleted"} or current.deletion_claim is not None
                or current.expires_at is not None and current.expires_at <= utc_now()):
            raise ApplicationError("conflict", "文件生命周期已失效，不能写入对象。")
        if record.storage_provider == "s3":
            try:
                with source_path.open("rb") as handle:
                    response = self._s3_client().put_object(
                        Bucket=record.bucket,
                        Key=record.object_key,
                        Body=handle,
                        ContentType=record.mime_type,
                        IfNoneMatch="*",
                    )
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") not in {"PreconditionFailed", "412"}:
                    raise
                existing_body = self._s3_client().get_object(Bucket=record.bucket, Key=record.object_key)["Body"]
                try:
                    if not _stream_equals_file(existing_body, source_path):
                        raise ApplicationError("conflict", "既有对象内容不同，不能覆盖。") from None
                finally:
                    close = getattr(existing_body, "close", None)
                    if callable(close):
                        close()
                return current.etag if current is not None else record.etag
            etag = response.get("ETag") if isinstance(response, dict) else None
            return str(etag).strip('"') if etag else None
        target_path = self.resolve_file_object_path(record)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=target_path.name + ".", suffix=".tmp", dir=target_path.parent)
        temporary = Path(temporary_name)
        try:
            with source_path.open("rb") as src, os.fdopen(descriptor, "wb") as dst:
                while chunk := src.read(_STREAM_CHUNK_BYTES):
                    dst.write(chunk)
            try:
                os.link(temporary, target_path)
            except FileExistsError:
                if not _files_equal(target_path, source_path):
                    raise ApplicationError("conflict", "既有对象内容不同，不能覆盖。") from None
        finally:
            temporary.unlink(missing_ok=True)
        return checksum

    def _local_object_root(self) -> Path:
        if self.settings.jobs_artifact_storage_backend == "local_object":
            return self.settings.jobs_artifact_object_store_dir
        return self.settings.data_path / "document_file_objects"

    def _s3_client(self) -> Any:
        """在服务实例上按 (PID, S3 4 字段配置指纹) 加锁复用 boto3 client，避免每次重建连接池且保证 fork 安全。"""

        endpoint_url = self.settings.jobs_artifact_s3_endpoint_url or ""
        region_name = self.settings.jobs_artifact_s3_region or ""
        access_key_id = self.settings.jobs_artifact_s3_access_key_id or ""
        secret_access_key = self.settings.jobs_artifact_s3_secret_access_key or ""
        secret_digest = (
            hashlib.sha256(secret_access_key.encode("utf-8")).hexdigest()
            if secret_access_key
            else ""
        )
        cache_key = (os.getpid(), endpoint_url, region_name, access_key_id, secret_digest)
        with self._s3_client_lock:
            if self._s3_client_instance is not None and self._s3_client_cache_key == cache_key:
                return self._s3_client_instance
            try:
                import boto3
            except ModuleNotFoundError as exc:  # pragma: no cover - depends on deployment env
                raise ApplicationError("service_unavailable", "S3 上传需要安装 boto3。") from exc

            kwargs: dict[str, str] = {}
            if endpoint_url:
                kwargs["endpoint_url"] = endpoint_url
            if region_name:
                kwargs["region_name"] = region_name
            if access_key_id:
                kwargs["aws_access_key_id"] = access_key_id
            if secret_access_key:
                kwargs["aws_secret_access_key"] = secret_access_key
            client = boto3.client("s3", **kwargs)
            self._s3_client_cache_key = cache_key
            self._s3_client_instance = client
            return client

    def _normalize_datetime(self, value: datetime) -> datetime:
        """把 naive datetime 视为 UTC，避免和 aware datetime 比较时报错。"""

        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


_STREAM_CHUNK_BYTES = 1024 * 1024
_MAX_MEASURE_PREFIX_BYTES = 64 * 1024


def _hash_and_size_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size_bytes = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_STREAM_CHUNK_BYTES):
            size_bytes += len(chunk)
            digest.update(chunk)
    return size_bytes, f"sha256:{digest.hexdigest()}"


def _files_equal(first: Path, second: Path) -> bool:
    if first.stat().st_size != second.stat().st_size:
        return False
    with first.open("rb") as left, second.open("rb") as right:
        while True:
            left_chunk = left.read(_STREAM_CHUNK_BYTES)
            right_chunk = right.read(_STREAM_CHUNK_BYTES)
            if left_chunk != right_chunk:
                return False
            if not left_chunk:
                return True


def _stream_equals_file(stream: Any, path: Path) -> bool:
    with path.open("rb") as handle:
        while expected := handle.read(_STREAM_CHUNK_BYTES):
            actual = _read_exact(stream, len(expected))
            if actual != expected:
                return False
        return not stream.read(1)


def _read_exact(stream: Any, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _safe_object_filename(filename: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name).strip("._")
    return safe or "upload.pdf"


def _safe_path_part(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_")
    return safe or "default"


def _normalize_key_prefix(key_prefix: str) -> str:
    stripped = key_prefix.strip().strip("/")
    if not stripped:
        return ""
    prefix = PurePosixPath(stripped)
    if prefix.is_absolute() or any(part in {"", ".", ".."} for part in prefix.parts):
        raise ApplicationError("invalid_request", f"S3 object_key prefix 非法: {key_prefix}")
    return prefix.as_posix()
