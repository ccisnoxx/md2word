"""孤儿与临时产物（Provisional Artifact）扫描及双阶段受控对账服务（P2-10）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Literal
from uuid import uuid4

from botocore.exceptions import ClientError

from app.core.config import Settings
from app.core.errors import ApplicationError
from app.domains.document_jobs.models import DocumentJobRecord
from app.domains.document_jobs.preview_state import current_preview_ids
from app.domains.document_jobs.repository import DocumentJobRepositoryProtocol
from app.domains.files.models import DocumentFileRecord, DocumentFileStorageProvider
from app.domains.files.repository import DocumentFileRepositoryProtocol
from app.domains.files.result_registration import supports_keyword_argument
from app.domains.files.service import FileUploadService, RETENTION_DELETE_SUPPORTED_LOCAL_PROVIDERS
from app.domains.resources.models import utc_now

OrphanCategory = Literal[
    "storage_object_without_metadata",
    "metadata_without_storage_object",
    "stale_pending_upload",
    "stale_deletion_claim",
    "non_authoritative_obsolete",
    "stale_multipart_uploads",
]

ALL_ORPHAN_CATEGORIES: tuple[OrphanCategory, ...] = (
    "storage_object_without_metadata",
    "metadata_without_storage_object",
    "stale_pending_upload",
    "stale_deletion_claim",
    "non_authoritative_obsolete",
    "stale_multipart_uploads",
)

# 策略点 2：non_authoritative_obsolete 默认仅上报不自动执行，必须由调用方在 categories 中显式勾选。
DEFAULT_ACTIONABLE_ORPHAN_CATEGORIES: tuple[OrphanCategory, ...] = (
    "storage_object_without_metadata",
    "metadata_without_storage_object",
    "stale_pending_upload",
    "stale_deletion_claim",
    "stale_multipart_uploads",
)

ORPHAN_RECONCILE_CONFIRMATION_PHRASE = "RECONCILE ORPHAN ARTIFACTS"
_MANAGED_LOCAL_PREFIXES = ("document-files/", "document-jobs/")
_TERMINAL_JOB_STATUSES = frozenset({"succeeded", "failed", "canceled"})


def _normalize_dt(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _key_fingerprint(storage_provider: str, bucket: str, object_key: str) -> str:
    raw = f"{storage_provider}:{bucket}:{object_key}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class OrphanCandidate:
    """单条孤儿/非权威产物候选项（不含本地绝对文件系统路径）。"""

    category: OrphanCategory
    candidate_id: str
    storage_provider: DocumentFileStorageProvider
    file_id: str | None = None
    job_id: str | None = None
    file_type: str | None = None
    status: str | None = None
    object_key_fingerprint: str | None = None
    object_key: str | None = None
    bucket: str | None = None
    upload_id: str | None = None
    size_bytes: int | None = None
    observed_at: datetime | None = None
    age_seconds: int = 0
    actionable_by_default: bool = True
    reason: str = ""


@dataclass(frozen=True, slots=True)
class OrphanScanReport:
    """只读孤儿扫描结果。"""

    generated_at: datetime
    grace_seconds: int
    include_s3: bool
    categories: list[OrphanCategory]
    limit_per_category: int
    preview_hash: str
    confirmation_phrase: str
    counts_by_category: dict[str, int]
    truncated_categories: list[OrphanCategory]
    candidates: list[OrphanCandidate]
    safety: dict[str, bool] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OrphanReconcileItem:
    """单条孤儿对账处理结果。"""

    category: OrphanCategory
    candidate_id: str
    file_id: str | None
    storage_provider: DocumentFileStorageProvider
    outcome: str
    reason: str
    deleted: bool = False
    metadata_updated: bool = False
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class OrphanReconcileReport:
    """孤儿对账（dry-run 或 execute）汇总报告。"""

    generated_at: datetime
    dry_run: bool
    grace_seconds: int
    include_s3: bool
    categories: list[OrphanCategory]
    preview_hash: str
    confirmation_phrase: str
    totals: dict[str, int]
    items: list[OrphanReconcileItem]
    safety: dict[str, bool]


class OrphanReconciliationService:
    """扫描并对账 6 类存储/元数据孤儿与非权威历史产物。"""

    def __init__(
        self,
        *,
        settings: Settings,
        file_repository: DocumentFileRepositoryProtocol,
        job_repository: DocumentJobRepositoryProtocol,
        file_service: FileUploadService,
    ) -> None:
        self.settings = settings
        self.file_repository = file_repository
        self.job_repository = job_repository
        self.file_service = file_service

    def scan(
        self,
        *,
        categories: Iterable[OrphanCategory] | None = None,
        grace_seconds: int | None = None,
        limit_per_category: int = 200,
        include_s3: bool = False,
        now: datetime | None = None,
    ) -> OrphanScanReport:
        """只读扫描指定类别的孤儿产物，并生成确定性 preview_hash。"""

        generated_at = _normalize_dt(now or utc_now())
        resolved_grace = self._resolve_grace_seconds(grace_seconds)
        resolved_limit = self._resolve_limit(limit_per_category)
        selected_categories = self._normalize_categories(categories, default=ALL_ORPHAN_CATEGORIES)
        cutoff = generated_at - timedelta(seconds=resolved_grace)

        files = self.file_repository.list_document_files()
        jobs = self.job_repository.list_document_jobs()
        jobs_by_id = {job.id: job for job in jobs}
        authoritative_ids, shared_ids = self._build_job_reference_sets(jobs)

        candidates: list[OrphanCandidate] = []
        counts_by_category: dict[str, int] = {category: 0 for category in selected_categories}
        truncated_categories: list[OrphanCategory] = []

        for category in selected_categories:
            found, truncated = self._scan_category(
                category,
                files=files,
                jobs_by_id=jobs_by_id,
                authoritative_ids=authoritative_ids,
                shared_ids=shared_ids,
                now=generated_at,
                cutoff=cutoff,
                grace_seconds=resolved_grace,
                limit=resolved_limit,
                include_s3=include_s3,
            )
            candidates.extend(found)
            counts_by_category[category] = len(found)
            if truncated:
                truncated_categories.append(category)

        preview_hash = self._compute_preview_hash(
            categories=selected_categories,
            grace_seconds=resolved_grace,
            include_s3=include_s3,
            candidates=candidates,
        )
        return OrphanScanReport(
            generated_at=generated_at,
            grace_seconds=resolved_grace,
            include_s3=include_s3,
            categories=selected_categories,
            limit_per_category=resolved_limit,
            preview_hash=preview_hash,
            confirmation_phrase=ORPHAN_RECONCILE_CONFIRMATION_PHRASE,
            counts_by_category=counts_by_category,
            truncated_categories=truncated_categories,
            candidates=candidates,
            safety={
                "read_only": True,
                "physical_delete_executed": False,
                "metadata_mutated": False,
                "s3_delete_mode_real": self.file_service.s3_deletion_mode() == "real",
                "non_authoritative_requires_explicit_category": True,
            },
        )

    def reconcile(
        self,
        *,
        dry_run: bool = True,
        categories: Iterable[OrphanCategory] | None = None,
        grace_seconds: int | None = None,
        limit_per_category: int = 200,
        max_items: int = 50,
        include_s3: bool = False,
        preview_hash: str | None = None,
        reason: str | None = None,
        confirmation: str | None = None,
        now: datetime | None = None,
    ) -> OrphanReconcileReport:
        """双阶段孤儿对账：默认 dry_run=True；execute 需核对 preview_hash、reason 与确认短语。"""

        generated_at = _normalize_dt(now or utc_now())
        resolved_grace = self._resolve_grace_seconds(grace_seconds)
        resolved_limit = self._resolve_limit(limit_per_category)
        if max_items < 1 or max_items > 500:
            raise ApplicationError("invalid_request", "max_items 必须在 1..500 之间。")
        explicit_categories = categories is not None
        selected_categories = self._normalize_categories(
            categories,
            default=DEFAULT_ACTIONABLE_ORPHAN_CATEGORIES,
        )

        scan_report = self.scan(
            categories=selected_categories,
            grace_seconds=resolved_grace,
            limit_per_category=resolved_limit,
            include_s3=include_s3,
            now=generated_at,
        )

        if not dry_run:
            normalized_reason = (reason or "").strip()
            if not normalized_reason:
                raise ApplicationError("invalid_request", "执行孤儿对账必须提供 reason。")
            if (confirmation or "").strip() != ORPHAN_RECONCILE_CONFIRMATION_PHRASE:
                raise ApplicationError(
                    "invalid_request",
                    f"执行孤儿对账必须精确确认短语：{ORPHAN_RECONCILE_CONFIRMATION_PHRASE}",
                )
            normalized_hash = (preview_hash or "").strip()
            if not normalized_hash or normalized_hash != scan_report.preview_hash:
                raise ApplicationError(
                    "conflict",
                    "孤儿扫描快照 preview_hash 已过期或不匹配，请重新执行扫描后再对账。",
                    reason_code="orphan_reconcile_preview_stale",
                )

        items: list[OrphanReconcileItem] = []
        processed = 0
        for candidate in scan_report.candidates:
            if candidate.category == "non_authoritative_obsolete" and not explicit_categories:
                items.append(
                    OrphanReconcileItem(
                        category=candidate.category,
                        candidate_id=candidate.candidate_id,
                        file_id=candidate.file_id,
                        storage_provider=candidate.storage_provider,
                        outcome="skipped_report_only",
                        reason="non_authoritative_obsolete 默认仅上报，须在 categories 中显式选择才允许清理。",
                    )
                )
                continue
            if processed >= max_items:
                items.append(
                    OrphanReconcileItem(
                        category=candidate.category,
                        candidate_id=candidate.candidate_id,
                        file_id=candidate.file_id,
                        storage_provider=candidate.storage_provider,
                        outcome="skipped_max_items_limit",
                        reason=f"已达到单次对账上限 max_items={max_items}。",
                    )
                )
                continue
            processed += 1
            if dry_run:
                items.append(
                    OrphanReconcileItem(
                        category=candidate.category,
                        candidate_id=candidate.candidate_id,
                        file_id=candidate.file_id,
                        storage_provider=candidate.storage_provider,
                        outcome="would_reconcile",
                        reason=candidate.reason,
                    )
                )
                continue
            items.append(self._reconcile_candidate(candidate, now=generated_at, grace_seconds=resolved_grace))

        totals = {
            "candidates": len(scan_report.candidates),
            "processed": len(items),
            "reconciled": sum(1 for item in items if item.outcome in {"deleted", "already_missing", "aborted", "metadata_marked_deleted"}),
            "would_reconcile": sum(1 for item in items if item.outcome == "would_reconcile"),
            "skipped": sum(1 for item in items if item.outcome.startswith("skipped_")),
            "failed": sum(1 for item in items if item.outcome == "failed"),
            "deleted": sum(1 for item in items if item.deleted),
            "metadata_updated": sum(1 for item in items if item.metadata_updated),
        }
        return OrphanReconcileReport(
            generated_at=generated_at,
            dry_run=dry_run,
            grace_seconds=resolved_grace,
            include_s3=include_s3,
            categories=selected_categories,
            preview_hash=scan_report.preview_hash,
            confirmation_phrase=ORPHAN_RECONCILE_CONFIRMATION_PHRASE,
            totals=totals,
            items=items,
            safety={
                "dry_run": dry_run,
                "physical_delete_executed": any(item.deleted for item in items),
                "metadata_mutated": any(item.metadata_updated for item in items),
                "s3_delete_executed": any(
                    item.storage_provider == "s3" and (item.deleted or item.outcome == "aborted")
                    for item in items
                ),
                "non_authoritative_selected": "non_authoritative_obsolete" in selected_categories and explicit_categories,
            },
        )

    def _scan_category(
        self,
        category: OrphanCategory,
        *,
        files: list[DocumentFileRecord],
        jobs_by_id: dict[str, DocumentJobRecord],
        authoritative_ids: set[str],
        shared_ids: set[str],
        now: datetime,
        cutoff: datetime,
        grace_seconds: int,
        limit: int,
        include_s3: bool,
    ) -> tuple[list[OrphanCandidate], bool]:
        if category == "storage_object_without_metadata":
            return self._scan_storage_objects_without_metadata(
                files=files, now=now, cutoff=cutoff, limit=limit, include_s3=include_s3
            )
        if category == "metadata_without_storage_object":
            return self._scan_metadata_without_storage_object(
                files=files, jobs_by_id=jobs_by_id, now=now, cutoff=cutoff, limit=limit, include_s3=include_s3
            )
        if category == "stale_pending_upload":
            return self._scan_stale_pending_uploads(
                files=files, jobs_by_id=jobs_by_id, now=now, cutoff=cutoff, limit=limit
            )
        if category == "stale_deletion_claim":
            return self._scan_stale_deletion_claims(
                files=files, now=now, cutoff=cutoff, limit=limit
            )
        if category == "non_authoritative_obsolete":
            return self._scan_non_authoritative_obsolete(
                files=files,
                jobs_by_id=jobs_by_id,
                authoritative_ids=authoritative_ids,
                shared_ids=shared_ids,
                now=now,
                cutoff=cutoff,
                limit=limit,
            )
        if category == "stale_multipart_uploads":
            return self._scan_stale_multipart_uploads(
                now=now, grace_seconds=grace_seconds, limit=limit, include_s3=include_s3
            )
        return [], False

    def _scan_storage_objects_without_metadata(
        self,
        *,
        files: list[DocumentFileRecord],
        now: datetime,
        cutoff: datetime,
        limit: int,
        include_s3: bool,
    ) -> tuple[list[OrphanCandidate], bool]:
        known_local: set[tuple[str, str]] = {
            (record.storage_provider, record.object_key)
            for record in files
            if record.storage_provider in RETENTION_DELETE_SUPPORTED_LOCAL_PROVIDERS and record.object_key
        }
        known_s3: set[tuple[str, str]] = {
            (record.bucket, record.object_key)
            for record in files
            if record.storage_provider == "s3" and record.bucket and record.object_key
        }

        results: list[OrphanCandidate] = []
        truncated = False
        roots = self.file_service.local_storage_roots()
        for provider, root in sorted(roots.items(), key=lambda pair: pair[0]):
            if not root.exists():
                continue
            for path in sorted(root.rglob("*")):
                if not path.is_file():
                    continue
                rel_key = path.relative_to(root).as_posix()
                if not rel_key.startswith(_MANAGED_LOCAL_PREFIXES):
                    continue
                if (provider, rel_key) in known_local:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
                if mtime > cutoff:
                    continue
                if len(results) >= limit:
                    truncated = True
                    return results, truncated
                bucket = "local-object" if provider == "local_object" else "local-file"
                fp = _key_fingerprint(provider, bucket, rel_key)
                results.append(
                    OrphanCandidate(
                        category="storage_object_without_metadata",
                        candidate_id=f"orphan_obj_{fp}",
                        storage_provider=provider,
                        object_key=rel_key,
                        object_key_fingerprint=fp,
                        bucket=bucket,
                        size_bytes=stat.st_size,
                        observed_at=mtime,
                        age_seconds=max(0, int((now - mtime).total_seconds())),
                        reason="存储层存在无对应 document_files 元数据记录且超过宽限期的对象。",
                    )
                )

        if include_s3 and self.settings.jobs_artifact_s3_bucket:
            bucket = self.settings.jobs_artifact_s3_bucket
            prefix_base = self.settings.jobs_artifact_s3_key_prefix.strip("/")
            prefixes = [f"{prefix_base}/{p}" if prefix_base else p for p in _MANAGED_LOCAL_PREFIXES]
            client = self.file_service._s3_client()
            for prefix in prefixes:
                token: str | None = None
                while True:
                    kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 1000}
                    if token:
                        kwargs["ContinuationToken"] = token
                    try:
                        resp = client.list_objects_v2(**kwargs)
                    except ClientError:
                        break
                    for obj in resp.get("Contents", []) or []:
                        key = str(obj.get("Key") or "")
                        last_mod = obj.get("LastModified")
                        if not key or not isinstance(last_mod, datetime):
                            continue
                        if (bucket, key) in known_s3:
                            continue
                        last_mod_utc = _normalize_dt(last_mod)
                        if last_mod_utc > cutoff:
                            continue
                        if len(results) >= limit:
                            truncated = True
                            return results, truncated
                        fp = _key_fingerprint("s3", bucket, key)
                        results.append(
                            OrphanCandidate(
                                category="storage_object_without_metadata",
                                candidate_id=f"orphan_s3obj_{fp}",
                                storage_provider="s3",
                                object_key=key,
                                object_key_fingerprint=fp,
                                bucket=bucket,
                                size_bytes=int(obj.get("Size") or 0),
                                observed_at=last_mod_utc,
                                age_seconds=max(0, int((now - last_mod_utc).total_seconds())),
                                reason="S3 存储中存在无元数据记录且超过宽限期的对象。",
                            )
                        )
                    if not resp.get("IsTruncated"):
                        break
                    token = resp.get("NextContinuationToken")
                    if not token:
                        break

        return results, truncated

    def _scan_metadata_without_storage_object(
        self,
        *,
        files: list[DocumentFileRecord],
        jobs_by_id: dict[str, DocumentJobRecord],
        now: datetime,
        cutoff: datetime,
        limit: int,
        include_s3: bool,
    ) -> tuple[list[OrphanCandidate], bool]:
        results: list[OrphanCandidate] = []
        truncated = False
        for record in sorted(files, key=lambda item: (item.created_at, item.id)):
            if record.status not in {"uploaded", "expired"} or record.deletion_claim is not None:
                continue
            updated = _normalize_dt(record.updated_at)
            if updated > cutoff:
                continue
            if self.file_repository.is_document_file_protected(record.id):
                continue
            missing = False
            if record.storage_provider in RETENTION_DELETE_SUPPORTED_LOCAL_PROVIDERS:
                try:
                    missing = not self.file_service.resolve_file_object_path(record).exists()
                except ValueError:
                    missing = True
            elif record.storage_provider == "s3" and include_s3 and record.bucket and record.object_key:
                try:
                    self.file_service._s3_client().head_object(Bucket=record.bucket, Key=record.object_key)
                except ClientError as exc:
                    code = str(exc.response.get("Error", {}).get("Code") or "")
                    status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                    if code in {"NoSuchKey", "NotFound", "404"} or status_code == 404:
                        missing = True
            if not missing:
                continue
            owning_job = jobs_by_id.get(record.job_id) if record.job_id else None
            if owning_job is not None and owning_job.status in {"queued", "running"} and not owning_job.is_deleting_or_deleted:
                continue
            if len(results) >= limit:
                truncated = True
                break
            fp = _key_fingerprint(record.storage_provider, record.bucket, record.object_key)
            results.append(
                OrphanCandidate(
                    category="metadata_without_storage_object",
                    candidate_id=f"orphan_meta_{record.id}",
                    storage_provider=record.storage_provider,
                    file_id=record.id,
                    job_id=record.job_id,
                    file_type=record.file_type,
                    status=record.status,
                    object_key=record.object_key,
                    object_key_fingerprint=fp,
                    bucket=record.bucket,
                    size_bytes=record.size_bytes,
                    observed_at=updated,
                    age_seconds=max(0, int((now - updated).total_seconds())),
                    reason="元数据记录存在，但对应存储物理对象已缺失且超过宽限期。",
                )
            )
        return results, truncated

    def _scan_stale_pending_uploads(
        self,
        *,
        files: list[DocumentFileRecord],
        jobs_by_id: dict[str, DocumentJobRecord],
        now: datetime,
        cutoff: datetime,
        limit: int,
    ) -> tuple[list[OrphanCandidate], bool]:
        results: list[OrphanCandidate] = []
        truncated = False
        for record in sorted(files, key=lambda item: (item.created_at, item.id)):
            if record.status != "pending_upload" or record.deletion_claim is not None:
                continue
            updated = _normalize_dt(record.updated_at)
            if updated > cutoff:
                continue
            if self.file_repository.is_document_file_protected(record.id):
                continue
            owning_job = jobs_by_id.get(record.job_id) if record.job_id else None
            if owning_job is not None and owning_job.status in {"queued", "running"} and not owning_job.is_deleting_or_deleted:
                continue
            if len(results) >= limit:
                truncated = True
                break
            fp = _key_fingerprint(record.storage_provider, record.bucket, record.object_key)
            results.append(
                OrphanCandidate(
                    category="stale_pending_upload",
                    candidate_id=f"orphan_pending_{record.id}",
                    storage_provider=record.storage_provider,
                    file_id=record.id,
                    job_id=record.job_id,
                    file_type=record.file_type,
                    status=record.status,
                    object_key=record.object_key,
                    object_key_fingerprint=fp,
                    bucket=record.bucket,
                    size_bytes=record.size_bytes,
                    observed_at=updated,
                    age_seconds=max(0, int((now - updated).total_seconds())),
                    reason="超过宽限期仍停留 pending_upload 的未完成上传或落选候选产物。",
                )
            )
        return results, truncated

    def _scan_stale_deletion_claims(
        self,
        *,
        files: list[DocumentFileRecord],
        now: datetime,
        cutoff: datetime,
        limit: int,
    ) -> tuple[list[OrphanCandidate], bool]:
        results: list[OrphanCandidate] = []
        truncated = False
        lease_seconds = self.settings.file_deletion_claim_lease_seconds
        for record in sorted(files, key=lambda item: (item.created_at, item.id)):
            if record.deletion_claim is None or record.status == "deleted":
                continue
            if self.file_repository.is_document_file_protected(record.id):
                continue
            updated = _normalize_dt(record.updated_at)
            age_seconds = max(0, int((now - updated).total_seconds()))
            if updated > cutoff or age_seconds < lease_seconds:
                continue
            if len(results) >= limit:
                truncated = True
                break
            fp = _key_fingerprint(record.storage_provider, record.bucket, record.object_key)
            results.append(
                OrphanCandidate(
                    category="stale_deletion_claim",
                    candidate_id=f"orphan_claim_{record.id}",
                    storage_provider=record.storage_provider,
                    file_id=record.id,
                    job_id=record.job_id,
                    file_type=record.file_type,
                    status=record.status,
                    object_key=record.object_key,
                    object_key_fingerprint=fp,
                    bucket=record.bucket,
                    size_bytes=record.size_bytes,
                    observed_at=updated,
                    age_seconds=age_seconds,
                    reason="文件删除预留 deletion_claim 已超租约且尚未完成收尾。",
                )
            )
        return results, truncated

    def _scan_non_authoritative_obsolete(
        self,
        *,
        files: list[DocumentFileRecord],
        jobs_by_id: dict[str, DocumentJobRecord],
        authoritative_ids: set[str],
        shared_ids: set[str],
        now: datetime,
        cutoff: datetime,
        limit: int,
    ) -> tuple[list[OrphanCandidate], bool]:
        results: list[OrphanCandidate] = []
        truncated = False
        for record in sorted(files, key=lambda item: (item.created_at, item.id)):
            if record.status not in {"uploaded", "expired"} or record.deletion_claim is not None:
                continue
            if not record.job_id:
                continue
            owning_job = jobs_by_id.get(record.job_id)
            if owning_job is None:
                continue
            if owning_job.status not in _TERMINAL_JOB_STATUSES and not owning_job.is_deleting_or_deleted:
                continue
            if record.id in authoritative_ids or record.id in shared_ids:
                continue
            if self.file_repository.is_document_file_protected(record.id):
                continue
            updated = _normalize_dt(record.updated_at)
            if updated > cutoff:
                continue
            # 物理对象已缺失的元数据归属 metadata_without_storage_object，避免重复归类为非权威历史产物。
            if record.storage_provider in RETENTION_DELETE_SUPPORTED_LOCAL_PROVIDERS:
                try:
                    if not self.file_service.resolve_file_object_path(record).exists():
                        continue
                except ValueError:
                    continue
            if len(results) >= limit:
                truncated = True
                break
            fp = _key_fingerprint(record.storage_provider, record.bucket, record.object_key)
            results.append(
                OrphanCandidate(
                    category="non_authoritative_obsolete",
                    candidate_id=f"orphan_obsolete_{record.id}",
                    storage_provider=record.storage_provider,
                    file_id=record.id,
                    job_id=record.job_id,
                    file_type=record.file_type,
                    status=record.status,
                    object_key=record.object_key,
                    object_key_fingerprint=fp,
                    bucket=record.bucket,
                    size_bytes=record.size_bytes,
                    observed_at=updated,
                    age_seconds=max(0, int((now - updated).total_seconds())),
                    actionable_by_default=False,
                    reason="终态任务下不再被当前权威指针、发布记录或共享关系引用的历史非权威产物（默认仅上报）。",
                )
            )
        return results, truncated

    def _scan_stale_multipart_uploads(
        self,
        *,
        now: datetime,
        grace_seconds: int,
        limit: int,
        include_s3: bool,
    ) -> tuple[list[OrphanCandidate], bool]:
        if not include_s3 or not self.settings.jobs_artifact_s3_bucket:
            return [], False
        bucket = self.settings.jobs_artifact_s3_bucket
        prefix = self.settings.jobs_artifact_s3_key_prefix.strip("/")
        uploads = self.file_service.s3_deleter.list_and_abort_stale_multipart_uploads(
            bucket=bucket,
            prefix=prefix,
            older_than=now - timedelta(seconds=grace_seconds),
            dry_run=True,
            limit=limit,
        )
        results: list[OrphanCandidate] = []
        for item in uploads:
            fp = _key_fingerprint("s3", bucket, item.object_key)
            initiated = _normalize_dt(item.initiated_at) if item.initiated_at else now
            results.append(
                OrphanCandidate(
                    category="stale_multipart_uploads",
                    candidate_id=f"orphan_mpu_{fp}_{item.upload_id[:8]}",
                    storage_provider="s3",
                    object_key=item.object_key,
                    object_key_fingerprint=fp,
                    bucket=bucket,
                    upload_id=item.upload_id,
                    observed_at=initiated,
                    age_seconds=max(0, int((now - initiated).total_seconds())),
                    reason="超过宽限期未完成的 S3 Multipart Upload 分片上传会话。",
                )
            )
        return results, len(uploads) >= limit

    def _reconcile_candidate(
        self,
        candidate: OrphanCandidate,
        *,
        now: datetime,
        grace_seconds: int,
    ) -> OrphanReconcileItem:
        if candidate.category == "storage_object_without_metadata":
            return self._reconcile_storage_object_without_metadata(candidate, now=now, grace_seconds=grace_seconds)
        if candidate.category == "metadata_without_storage_object":
            return self._reconcile_metadata_without_storage_object(candidate, now=now)
        if candidate.category in {"stale_pending_upload", "stale_deletion_claim", "non_authoritative_obsolete"}:
            return self._reconcile_file_record(candidate)
        if candidate.category == "stale_multipart_uploads":
            return self._reconcile_stale_multipart_upload(candidate, now=now, grace_seconds=grace_seconds)
        return OrphanReconcileItem(
            category=candidate.category,
            candidate_id=candidate.candidate_id,
            file_id=candidate.file_id,
            storage_provider=candidate.storage_provider,
            outcome="skipped_unsupported_category",
            reason="不支持的孤儿对账类别。",
        )

    def _reconcile_storage_object_without_metadata(
        self,
        candidate: OrphanCandidate,
        *,
        now: datetime,
        grace_seconds: int,
    ) -> OrphanReconcileItem:
        object_key = candidate.object_key or ""
        # 执行前再次确认仍无元数据引用，防止竞态误删刚写入的对象；优先走 normalized_object_key 索引窄查。
        object_key_loader = getattr(self.file_repository, "list_document_files_by_normalized_object_keys", None)
        if callable(object_key_loader):
            if supports_keyword_argument(object_key_loader, "include_null_keys"):
                candidate_records = object_key_loader([object_key], include_null_keys=True)
            else:
                candidate_records = object_key_loader([object_key])
        else:
            candidate_records = self.file_repository.list_document_files()
        for record in candidate_records:
            if record.storage_provider == candidate.storage_provider and record.object_key == object_key:
                if candidate.storage_provider != "s3" or record.bucket == (candidate.bucket or ""):
                    return OrphanReconcileItem(
                        category=candidate.category,
                        candidate_id=candidate.candidate_id,
                        file_id=record.id,
                        storage_provider=candidate.storage_provider,
                        outcome="skipped_metadata_appeared",
                        reason="对象已被新元数据引用，已取消孤儿删除。",
                    )
        if candidate.storage_provider in RETENTION_DELETE_SUPPORTED_LOCAL_PROVIDERS:
            root = self.file_service.local_storage_roots()[candidate.storage_provider]
            target = (root / object_key).resolve()
            if target != root and root not in target.parents:
                return OrphanReconcileItem(
                    category=candidate.category,
                    candidate_id=candidate.candidate_id,
                    file_id=None,
                    storage_provider=candidate.storage_provider,
                    outcome="failed",
                    reason="孤儿对象键越界，已拒绝删除。",
                    error_code="invalid_object_key",
                )
            if not target.exists():
                return OrphanReconcileItem(
                    category=candidate.category,
                    candidate_id=candidate.candidate_id,
                    file_id=None,
                    storage_provider=candidate.storage_provider,
                    outcome="already_missing",
                    reason="孤儿对象已不存在。",
                )
            mtime = datetime.fromtimestamp(target.stat().st_mtime, tz=timezone.utc)
            if (now - mtime).total_seconds() < grace_seconds:
                return OrphanReconcileItem(
                    category=candidate.category,
                    candidate_id=candidate.candidate_id,
                    file_id=None,
                    storage_provider=candidate.storage_provider,
                    outcome="skipped_grace_period",
                    reason="对象最近有写入，仍在宽限期内。",
                )
            try:
                target.unlink(missing_ok=True)
            except OSError:
                return OrphanReconcileItem(
                    category=candidate.category,
                    candidate_id=candidate.candidate_id,
                    file_id=None,
                    storage_provider=candidate.storage_provider,
                    outcome="failed",
                    reason="删除本地孤儿对象失败。",
                    error_code="local_delete_os_error",
                )
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=None,
                storage_provider=candidate.storage_provider,
                outcome="deleted",
                reason="本地无主孤儿对象已删除。",
                deleted=True,
            )

        if candidate.storage_provider == "s3":
            mode = self.file_service.s3_deletion_mode()
            if mode == "kill_switch":
                return OrphanReconcileItem(
                    category=candidate.category,
                    candidate_id=candidate.candidate_id,
                    file_id=None,
                    storage_provider="s3",
                    outcome="skipped_s3_kill_switch",
                    reason="S3 删除熔断开关已启用，已跳过。",
                )
            if mode != "real":
                return OrphanReconcileItem(
                    category=candidate.category,
                    candidate_id=candidate.candidate_id,
                    file_id=None,
                    storage_provider="s3",
                    outcome="skipped_s3_gate_closed",
                    reason=f"S3 真实物理删除未开启（当前模式：{mode}）。",
                )
            receipt = self.file_service.s3_deleter.delete_object(
                bucket=candidate.bucket or "",
                object_key=object_key,
                dry_run=False,
            )
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=None,
                storage_provider="s3",
                outcome=receipt.outcome if receipt.outcome in {"deleted", "already_missing"} else "failed",
                reason="S3 无主孤儿对象已删除并完成二次核验。" if receipt.outcome in {"deleted", "already_missing"} else "S3 孤儿对象删除失败。",
                deleted=receipt.outcome == "deleted",
                error_code=receipt.error_code,
            )
        return OrphanReconcileItem(
            category=candidate.category,
            candidate_id=candidate.candidate_id,
            file_id=None,
            storage_provider=candidate.storage_provider,
            outcome="skipped_unsupported_storage",
            reason="不支持的存储类型。",
        )

    def _reconcile_metadata_without_storage_object(
        self,
        candidate: OrphanCandidate,
        *,
        now: datetime,
    ) -> OrphanReconcileItem:
        assert candidate.file_id is not None
        record = self.file_repository.get_document_file(candidate.file_id)
        if record is None:
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=candidate.file_id,
                storage_provider=candidate.storage_provider,
                outcome="skipped_not_found",
                reason="元数据记录已不存在。",
            )
        if record.status == "deleted":
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=record.id,
                storage_provider=record.storage_provider,
                outcome="already_missing",
                reason="元数据已是 deleted。",
            )
        if self.file_repository.is_document_file_protected(record.id):
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=record.id,
                storage_provider=record.storage_provider,
                outcome="skipped_publication_protected",
                reason="文件受发布记录保护，已跳过。",
            )
        if record.job_id:
            owning_job = self.job_repository.get_document_job(record.job_id)
            if owning_job is not None and owning_job.status in {"queued", "running"} and not owning_job.is_deleting_or_deleted:
                return OrphanReconcileItem(
                    category=candidate.category,
                    candidate_id=candidate.candidate_id,
                    file_id=record.id,
                    storage_provider=record.storage_provider,
                    outcome="skipped_active_job_reference",
                    reason="所属任务仍在运行中，已跳过元数据收敛。",
                )
        claim_id = f"orphan_meta_{uuid4().hex[:12]}"
        try:
            self.file_repository.reclaim_document_file_deletion(
                record.id,
                new_claim_id=claim_id,
                now=now,
                lease_seconds=self.settings.file_deletion_claim_lease_seconds,
                allow_pending_upload=record.status == "pending_upload",
            )
            self.file_repository.finish_document_file_deletion(
                record.id,
                claim_id=claim_id,
                now=now,
                metadata_patch={
                    "orphan_reconciliation": {
                        "category": candidate.category,
                        "reconciled_at": now.isoformat(),
                    }
                },
            )
        except (KeyError, ValueError):
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=record.id,
                storage_provider=record.storage_provider,
                outcome="failed",
                reason="元数据收敛为 deleted 时发生状态冲突。",
                error_code="metadata_reconcile_conflict",
            )
        return OrphanReconcileItem(
            category=candidate.category,
            candidate_id=candidate.candidate_id,
            file_id=record.id,
            storage_provider=record.storage_provider,
            outcome="metadata_marked_deleted",
            reason="物理对象已缺失，元数据已收敛为 deleted。",
            metadata_updated=True,
        )

    def _reconcile_file_record(self, candidate: OrphanCandidate) -> OrphanReconcileItem:
        assert candidate.file_id is not None
        record = self.file_repository.get_document_file(candidate.file_id)
        if record is None:
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=candidate.file_id,
                storage_provider=candidate.storage_provider,
                outcome="skipped_not_found",
                reason="文件元数据已不存在。",
            )
        if self.file_repository.is_document_file_protected(record.id):
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=record.id,
                storage_provider=record.storage_provider,
                outcome="skipped_publication_protected",
                reason="文件受发布记录保护，已跳过。",
            )
        allow_pending = {record.id} if record.status == "pending_upload" else set()
        allow_reclaim = candidate.category in {"stale_deletion_claim", "stale_pending_upload"}
        report = self.file_service.execute_document_job_physical_delete(
            [record.id],
            allow_pending_upload_file_ids=allow_pending,
            allow_reclaim=allow_reclaim,
            enforce_batch_limit=False,
        )
        result = report.items[0]
        return OrphanReconcileItem(
            category=candidate.category,
            candidate_id=candidate.candidate_id,
            file_id=record.id,
            storage_provider=record.storage_provider,
            outcome=result.outcome,
            reason=result.reason,
            deleted=result.deleted,
            metadata_updated=result.metadata_updated,
            error_code=(result.s3_delete_contract.error_code if result.s3_delete_contract else None)
            or ("physical_delete_failed" if result.outcome == "failed" else None),
        )

    def _reconcile_stale_multipart_upload(
        self,
        candidate: OrphanCandidate,
        *,
        now: datetime,
        grace_seconds: int,
    ) -> OrphanReconcileItem:
        mode = self.file_service.s3_deletion_mode()
        if mode == "kill_switch":
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=None,
                storage_provider="s3",
                outcome="skipped_s3_kill_switch",
                reason="S3 删除熔断开关已启用，已跳过 Multipart 中止。",
            )
        if mode != "real":
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=None,
                storage_provider="s3",
                outcome="skipped_s3_gate_closed",
                reason=f"S3 真实物理删除未开启（当前模式：{mode}），已跳过 Multipart 中止。",
            )
        aborted_list = self.file_service.s3_deleter.list_and_abort_stale_multipart_uploads(
            bucket=candidate.bucket or "",
            prefix=candidate.object_key or "",
            older_than=now - timedelta(seconds=grace_seconds),
            dry_run=False,
            limit=50,
        )
        matched = next(
            (item for item in aborted_list if item.upload_id == candidate.upload_id and item.object_key == candidate.object_key),
            None,
        )
        if matched is None:
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=None,
                storage_provider="s3",
                outcome="already_missing",
                reason="Multipart Upload 会话已不存在或已完成。",
            )
        if matched.outcome == "aborted":
            return OrphanReconcileItem(
                category=candidate.category,
                candidate_id=candidate.candidate_id,
                file_id=None,
                storage_provider="s3",
                outcome="aborted",
                reason="超期未完成 S3 Multipart Upload 已中止。",
                deleted=True,
            )
        return OrphanReconcileItem(
            category=candidate.category,
            candidate_id=candidate.candidate_id,
            file_id=None,
            storage_provider="s3",
            outcome="failed" if matched.outcome == "failed" else matched.outcome,
            reason="中止 S3 Multipart Upload 未完成。",
            error_code=matched.error_code,
        )

    def _build_job_reference_sets(self, jobs: list[DocumentJobRecord]) -> tuple[set[str], set[str]]:
        authoritative_ids: set[str] = set()
        ref_counts: dict[str, int] = {}

        def _mark_auth(file_id: str | None) -> None:
            if isinstance(file_id, str) and file_id:
                authoritative_ids.add(file_id)

        for job in jobs:
            job_refs: set[str] = set()
            for fid in (
                job.source_file_id,
                job.result_file_id,
                job.mineru_raw_result_file_id,
                job.source_document_ir_file_id,
                job.document_ir_file_id,
            ):
                if fid:
                    _mark_auth(fid)
                    job_refs.add(fid)
            for fid in job.image_asset_file_ids:
                _mark_auth(fid)
                job_refs.add(fid)
            if job.prepared_result is not None:
                _mark_auth(job.prepared_result.file.id)
                job_refs.add(job.prepared_result.file.id)
            for fid in current_preview_ids(job):
                _mark_auth(fid)
                job_refs.add(fid)
            if job.word_preview_state is not None and job.word_preview_state.runs_by_request_key:
                manifest_id = job.word_preview_state.current_run.manifest_file_id
                if manifest_id:
                    _mark_auth(manifest_id)
                    job_refs.add(manifest_id)
            # 保留当前质检证据报告文件引用，避免误报为非权威历史产物。
            table_ev = job.quality_summary.get("table_evidence")
            if isinstance(table_ev, dict) and isinstance(table_ev.get("report_file_id"), str):
                _mark_auth(table_ev["report_file_id"])
                job_refs.add(table_ev["report_file_id"])
            checks = job.quality_summary.get("checks_v1")
            if isinstance(checks, dict):
                for section in checks.values():
                    if not isinstance(section, dict):
                        continue
                    for key in ("report_file_id", "manifest_file_id", "pdf_file_id"):
                        val = section.get(key)
                        if isinstance(val, str) and val:
                            _mark_auth(val)
                            job_refs.add(val)
                    page_ids = section.get("page_file_ids")
                    if isinstance(page_ids, list):
                        for pid in page_ids:
                            if isinstance(pid, str) and pid:
                                _mark_auth(pid)
                                job_refs.add(pid)
            for fid in job_refs:
                ref_counts[fid] = ref_counts.get(fid, 0) + 1

        shared_ids = {fid for fid, count in ref_counts.items() if count > 1}
        return authoritative_ids, shared_ids

    def _resolve_grace_seconds(self, value: int | None) -> int:
        resolved = self.settings.orphan_reconciliation_grace_seconds if value is None else value
        if resolved < 0 or resolved > 31_536_000:
            raise ApplicationError("invalid_request", "grace_seconds 必须在 0..31536000 之间。")
        return resolved

    @staticmethod
    def _resolve_limit(limit: int) -> int:
        if limit < 1 or limit > 1000:
            raise ApplicationError("invalid_request", "limit_per_category 必须在 1..1000 之间。")
        return limit

    @staticmethod
    def _normalize_categories(
        categories: Iterable[OrphanCategory] | None,
        *,
        default: tuple[OrphanCategory, ...],
    ) -> list[OrphanCategory]:
        if categories is None:
            return list(default)
        seen: list[OrphanCategory] = []
        valid = set(ALL_ORPHAN_CATEGORIES)
        for cat in categories:
            if cat not in valid:
                raise ApplicationError("invalid_request", f"不支持的孤儿扫描类别: {cat}")
            if cat not in seen:
                seen.append(cat)
        if not seen:
            raise ApplicationError("invalid_request", "categories 不能为空。")
        return seen

    @staticmethod
    def _compute_preview_hash(
        *,
        categories: list[OrphanCategory],
        grace_seconds: int,
        include_s3: bool,
        candidates: list[OrphanCandidate],
    ) -> str:
        payload = {
            "categories": categories,
            "grace_seconds": grace_seconds,
            "include_s3": include_s3,
            "candidates": sorted(
                (
                    item.category,
                    item.candidate_id,
                    item.file_id or "",
                    item.storage_provider,
                    item.object_key_fingerprint or "",
                    item.upload_id or "",
                    item.status or "",
                )
                for item in candidates
            ),
        }
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
