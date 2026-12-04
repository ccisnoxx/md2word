"""在接纳锁外核对同包重放的当前实物、同源原件和累计人工记录。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from app.core.errors import ApplicationError
from app.domains.document_jobs.models import DocumentJobRecord
from app.domains.document_jobs.new_generation import NewGenerationConflict, TableValueColumnReplay
from app.domains.document_jobs.repository import DocumentJobRepositoryProtocol
from app.domains.document_jobs.table_value_column_sources import (
    export_table_value_mineru_result_to_path,
    table_value_page_lineage,
)
from app.domains.document_jobs.table_evidence import VerifiedTableEvidence, verify_report
from app.domains.files.models import DocumentFileRecord
from app.domains.files.repository import DocumentFileRepositoryProtocol
from app.domains.files.service import FileUploadService
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.mineru_package import MinerUPackageError
from app.services.document_ir.models import TableReferenceProvenance
from app.services.document_ir.pdf_value_column_review_flow import verify_table_value_package_origin_path
from app.services.document_ir.table_placeholder import PdfCropSource
from app.services.document_ir.table_value_column_review import (
    TableValueColumnReview,
    TableValueColumnReviewError,
    resolve_table_value_column_review,
)
from app.services.tables.evidence import TableEvidenceError, legacy_value_column_replay_for_report
from app.services.tables.models import make_cell_id
from app.services.tables.quality import LegacyValueColumnReplay


def _verified_reviews(
    verified: VerifiedTableEvidence,
    submitted: tuple[TableValueColumnReview, ...],
    *,
    pdf_sha256: str,
    content_list_sha256: str,
    legacy_value_column_replay: LegacyValueColumnReplay | None = None,
) -> tuple[TableValueColumnReview, ...]:
    tables = verified.envelope.report.tables
    native_reports = {table.logical_group_id: table.validation for table in tables if table.render_state == "native"}
    targets = {fragment.source_span.json_pointer: (group, fragment)
        for group in verified.document.metadata.logical_table_groups if group.logical_group_id in native_reports
        for fragment in group.fragments}
    pending = verified.unresolved_value_columns
    reviews: dict[str, TableValueColumnReview] = {}
    for review in submitted:
        pointer = review.json_pointer
        if (pointer not in targets or pointer in reviews or review.source_pdf_sha256 != pdf_sha256
                or any("pdf_binding" in item.model_fields_set for item in review.corrections)):
            raise NewGenerationConflict(TableValueColumnReviewError.code)
        group, _ = targets[pointer]
        validation = native_reports[group.logical_group_id]
        try:
            _, findings = resolve_table_value_column_review(
                review, group, source_content_sha256=content_list_sha256, policy=validation.policy,
                validator_version=validation.validator_version, legacy_value_column_replay=legacy_value_column_replay,
            )
        except TableValueColumnReviewError:
            raise NewGenerationConflict(TableValueColumnReviewError.code) from None
        if any(finding.finding_id not in pending or pending[finding.finding_id][1] != finding for finding in findings):
            raise NewGenerationConflict(TableValueColumnReviewError.code)
        reviews[pointer] = review

    certified_manual = {(item.review_sha256, item.source_cell_id, item.target_column)
        for table in tables for item in table.value_column_corrections or () if item.pdf_binding_sha256 is None}
    for pointer, (_, fragment) in targets.items():
        prior = fragment.value_column_review
        if prior is None:
            continue
        prior_sha256 = prior.review_sha256
        carried = tuple(item for item in prior.corrections if item.pdf_binding is None and (
            prior_sha256, make_cell_id(fragment.fragment_id, item.source_row_index, item.source_cell_index),
            item.target_column,
        ) in certified_manual)
        if carried:
            if prior.source_pdf_sha256 != pdf_sha256 or prior.content_list_sha256 != content_list_sha256:
                raise NewGenerationConflict("table_value_column_source_unverified")
            new_review = reviews.get(pointer)
            reviews[pointer] = prior.model_copy(update={
                "corrections": carried + (new_review.corrections if new_review is not None else ()),
            })
    return tuple(reviews[pointer] for pointer in sorted(reviews))


@dataclass(frozen=True, slots=True)
class VerifiedPdfSource:
    """已流式校验完整性的源 PDF 身份与魔数描述（不持有整包字节）。"""

    file_id: str
    checksum_sha256: str
    has_pdf_header: bool


def prepare_table_value_column_replay(
    job: DocumentJobRecord,
    result: DocumentFileRecord | None,
    source: PdfCropSource | VerifiedPdfSource,
    submitted: tuple[TableValueColumnReview, ...],
    *,
    job_repository: DocumentJobRepositoryProtocol,
    file_repository: DocumentFileRepositoryProtocol,
    file_service: FileUploadService,
) -> tuple[TableValueColumnReplay, tuple[DocumentFileRecord, ...]]:
    """冻结已认证的实物描述及复用指纹，交给新代事务复核。"""
    if result is None or result.status != "uploaded":
        raise NewGenerationConflict("quality_evidence_conflict")
    try:
        verified = verify_report(job, result, job_repository=job_repository,
            file_repository=file_repository, file_service=file_service)
    except (TableEvidenceError, DocumentIntegrityError, FileNotFoundError):
        raise NewGenerationConflict("quality_evidence_conflict") from None
    except RuntimeError:
        raise ApplicationError("service_unavailable", "表格证据存储暂不可用。",
            reason_code="new_generation_storage_unavailable") from None
    if verified is None:
        raise NewGenerationConflict("quality_evidence_conflict")
    if not verified.unresolved_value_columns:
        raise NewGenerationConflict(TableValueColumnReviewError.code)
    raw = file_repository.get_document_file(job.mineru_raw_result_file_id) if job.mineru_raw_result_file_id else None
    metadata = verified.document.metadata
    report = metadata.mineru_validation
    page_equivalence = metadata.pdf_value_column_page_equivalence
    try:
        provenance = TableReferenceProvenance.model_validate(metadata.mineru_validation_input)
    except ValidationError:
        raise NewGenerationConflict("table_value_column_source_unverified") from None
    has_pdf_header = (
        source.has_pdf_header
        if isinstance(source, VerifiedPdfSource)
        else source.content.startswith(b"%PDF-")
    )
    if (raw is None or report is None or provenance.mineru_raw_result_file_id != raw.id
            or provenance.mineru_raw_result_sha256 != raw.checksum_sha256 or provenance.retry_count > job.retry_count
            or (page_equivalence is not None and page_equivalence.lineage.parse_generation > provenance.retry_count)
            or report.package_sha256 != raw.checksum_sha256.removeprefix("sha256:")
            or not has_pdf_header):
        raise NewGenerationConflict("table_value_column_source_unverified")
    try:
        with TemporaryDirectory(prefix="table_value_replay_zip_") as directory:
            zip_path = Path(directory) / "input.zip"
            qualified = export_table_value_mineru_result_to_path(
                job, raw, target_path=zip_path, job_repository=job_repository,
                file_repository=file_repository, file_service=file_service,
            )
            lineage = (table_value_page_lineage(job, raw, frozen=page_equivalence.lineage)
                       if qualified and page_equivalence is not None else None)
            sandbox_client = getattr(file_service, "pdf_sandbox_client", None)
            content_sha256 = verify_table_value_package_origin_path(
                zip_path, source.checksum_sha256, raw_sha256=raw.checksum_sha256,
                page_lineage=lineage, frozen_page_equivalence=page_equivalence,
                page_comparator=sandbox_client.compare_pages if sandbox_client is not None else None,
            ) if qualified else None
    except (DocumentIntegrityError, MinerUPackageError, FileNotFoundError):
        raise NewGenerationConflict("table_value_column_source_unverified") from None
    if content_sha256 is None or content_sha256 != report.content_list_sha256:
        raise NewGenerationConflict("table_value_column_source_unverified")
    legacy_replay = legacy_value_column_replay_for_report(verified.envelope.report)
    cumulative = _verified_reviews(verified, submitted, pdf_sha256=source.checksum_sha256.removeprefix("sha256:"),
        content_list_sha256=content_sha256, legacy_value_column_replay=legacy_replay)
    replay = TableValueColumnReplay(source_file_id=source.file_id, source_file_sha256=source.checksum_sha256,
        raw_file_id=raw.id, raw_sha256=raw.checksum_sha256, reviews=cumulative, page_equivalence=page_equivalence,
        legacy_value_column_replay=legacy_replay)
    return replay, (*verified.files, raw.model_copy(deep=True))
