from __future__ import annotations

# app/services/document_ir/mineru_converter.py: 将 MinerU 原始结果包转换为 DocumentIR v2。

import functools
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from app.conversion.docx_rules.mineru_content import (
    clean_text,
    classify_mineru_block,
    mineru_raw_text_preserving_lines,
    mineru_list_items,
    mineru_list_source_items,
    coerce_text_list,
    select_mineru_text_source,
    select_mineru_table_html,
    find_final_promotional_page,
)
from app.conversion.docx_rules.text_semantics import infer_source_heading_level
from app.services.document_ir.layout_signals import (
    build_block_layout,
    build_block_layout_metadata,
    build_pages,
    find_final_source_page_index,
    find_merged_paragraphs,
    merge_table_placeholder_continuations,
    NORMALIZED_BBOX_SPACE,
    parse_page_index,
    pdf_point_bbox,
    read_same_document_layout,
    role_for_source_type,
)
from app.services.document_ir.integrity import DocumentIntegrityError, build_source_integrity, ensure_integrity
from app.services.document_ir.caption_reconciler import extract_footnotes, reconcile_captions
from app.services.document_ir.logical_table_group import TableSourceLedger, attach_logical_table_groups, capture_table_sources
from app.services.document_ir.artifact_validator import (
    DEFERRABLE_ISSUE_CODES,
    MinerUArtifactValidator, MinerUArtifactValidationError, MinerUValidationReport, ValidatedImage, ValidatedTableReference,
)
from app.services.document_ir.mineru_package import (
    DEFAULT_IMAGE_RESOURCE_BUDGET, DEFAULT_POLICY, ImageResourceBudget, MinerUPackageError, MinerUValidationPolicy,
    extract_zip, find_content_list, package_sha256, read_json_payload,
)
from app.services.document_ir.models import (
    AnnotationTranslationScope,
    DocumentIR,
    DocumentIRAsset,
    DocumentIRBlock,
    DocumentIRBlockType,
    DocumentIRMetadata,
    DocumentIRPage,
    MissingAssetNotice,
    SourceItemLedgerScope,
)
from app.services.document_ir.page_degradation import (
    PAGE_RASTER_SOURCE_PATH, PageDegradationPolicy, degradation_closure, replace_degraded_pages,
)
from app.services.document_ir.source_item_ledger import (
    LEDGER_RECOVERED, AnnotationField, build_annotation_ledger, build_list_item_ledger,
)
from app.services.document_ir.table_annotations import freeze_table_annotation_sources, is_table_context_annotation
from app.services.document_ir.table_figure import (
    FIGURE_SECTION_ROLE, TABLE_FIGURE_FIELD, TableFigureBinding, caption_source_sha256, split_table_figure_caption,
)
from app.services.document_ir.table_header_review import TableHeaderReview, attach_table_header_reviews
from app.services.document_ir.table_value_column_review import (
    LegacyValueColumnReplay, PdfValueColumnPageEquivalence, PdfValueColumnPageLineage, TableValueColumnReview,
    TableValueColumnReviewError,
    attach_table_value_column_reviews,
)
from app.services.document_ir.table_reference_assets import RASTER_EXTENSIONS, TableReferenceAsset, attach_table_references
from app.services.document_ir.table_placeholder import (
    PdfCropRequest, PdfCropSource, PdfPageRasterizer, PdfTableCropProvider, PlaceholderAsset, TablePlaceholderError, checksum,
    prepare_placeholders, validate_geometry, validate_image,
)
from app.services.document_ir.table_upstream_coverage import attach_upstream_table_coverage
from app.services.document_ir.table_structure_recovery import preserve_table_structures

PDF_FALLBACK_SOURCE_PATH = "derived/pdf-region-crop.png"


@dataclass(frozen=True, slots=True)
class MinerUImageAsset:
    """从 MinerU 包中抽取出的图片资产。"""

    asset_id: str
    block_id: str
    source_path: str
    mime_type: str
    content: bytes
    normalized_from: tuple[str, str] | None = None
    # 入库受控缩放时保留源图格式、尺寸与源字节 sha256 溯源。
    downscaled_from: dict[str, Any] | None = None
    # P0-4：MinerU 图片不可用时由源 PDF 裁切；记录页码、原始 bbox、PDF 点框、frame 与源 PDF sha256。
    pdf_fallback: dict[str, Any] | None = None
    # 第三批 C1：整页降级的页面图像；记录页码、源 PDF sha256 与 DPI。
    page_raster: dict[str, Any] | None = None

    @property
    def stored_name(self) -> str:
        """规范化或重编码缩放后扩展名随实际格式，避免 PNG/JPEG 内容仍沿用旧扩展名。"""
        name = Path(self.source_path).name or f"{self.asset_id}.bin"
        if self.normalized_from is None and self.downscaled_from is None:
            return name
        ext = RASTER_EXTENSIONS.get(self.mime_type)
        return f"{Path(name).stem}.{ext}" if ext else name


@dataclass(frozen=True, slots=True)
class MinerUToDocumentIRResult:
    document: DocumentIR
    image_assets: list[MinerUImageAsset]
    validation_report: MinerUValidationReport | None = None
    table_reference_assets: list[TableReferenceAsset] = field(default_factory=list)
    table_placeholder_assets: list[PlaceholderAsset] = field(default_factory=list)


class MinerUToDocumentIRService:
    """P0 MinerU -> DocumentIR v2 转换器，优先保留块顺序和资产引用。"""

    def __init__(self, *, policy: MinerUValidationPolicy = DEFAULT_POLICY,
                 image_budget: ImageResourceBudget = DEFAULT_IMAGE_RESOURCE_BUDGET,
                 pdf_crop_provider: PdfTableCropProvider | None = None,
                 page_rasterizer: PdfPageRasterizer | None = None,
                 pdf_value_column_observer: Callable[..., Any] | None = None,
                 pdf_page_comparator: Callable[..., Any] | None = None,
                 degradation_policy: PageDegradationPolicy = PageDegradationPolicy()) -> None:
        self.policy = policy
        self.image_budget = image_budget
        self.pdf_crop_provider = pdf_crop_provider
        self.page_rasterizer = page_rasterizer
        self.pdf_value_column_observer = pdf_value_column_observer
        self.pdf_page_comparator = pdf_page_comparator
        self.degradation_policy = degradation_policy

    def convert_zip(
        self,
        zip_path: Path,
        *,
        job_id: str,
        source_file_id: str,
        document_language: str,
        placeholder_source_loader: Callable[[], PdfCropSource] | None = None,
        table_header_reviews: tuple[TableHeaderReview, ...] = (),
        translation_item_scope: AnnotationTranslationScope | None = None,
        reviewable_table_structure: bool = False,
        table_structure_source_loader: Callable[[], PdfCropSource] | None = None,
        table_value_column_reviews: tuple[TableValueColumnReview, ...] = (),
        legacy_value_column_replay: LegacyValueColumnReplay | None = None,
        auto_table_value_columns: bool = False,
        value_column_source_pair_eligible: bool = True,
        value_column_observation_deadline: float | None = None,
        value_column_page_lineage: PdfValueColumnPageLineage | None = None,
        value_column_frozen_page_equivalence: PdfValueColumnPageEquivalence | None = None,
        allow_missing_asset_notices: bool = False,
    ) -> MinerUToDocumentIRResult:
        """读取 MinerU 结果 zip，生成 DocumentIR v2 和待登记图片资产。"""

        report = MinerUValidationReport(package_sha256=package_sha256(zip_path), policy_version=self.policy.version)
        if legacy_value_column_replay is not None and not table_value_column_reviews:
            raise TableValueColumnReviewError("invalid_input")
        if value_column_page_lineage is not None and value_column_page_lineage.raw_sha256 != "sha256:" + report.package_sha256:
            raise TableValueColumnReviewError("source_binding")
        validator = MinerUArtifactValidator(report, policy=self.policy, image_budget=self.image_budget)
        with tempfile.TemporaryDirectory(prefix="document_ir_mineru_") as temp_dir:
            package_root = Path(temp_dir).resolve()
            try:
                extract_zip(zip_path, package_root, policy=self.policy)
                content_list_path = find_content_list(package_root)
                report.content_list_path = content_list_path.relative_to(package_root).as_posix()
                report.content_list_sha256 = package_sha256(content_list_path)
                validator.check_report_limits()
                payload, _checksum = read_json_payload(content_list_path, policy=self.policy)
                same_document_layout = read_same_document_layout(content_list_path, policy=self.policy)
                validated = validator.validate(payload, package_root=package_root, content_list_path=content_list_path,
                                               reviewable_table_structure=reviewable_table_structure,
                                               merged_paragraphs=find_merged_paragraphs(
                                                   same_document_layout[0] if same_document_layout is not None else None))
                table_sources = capture_table_sources(payload, validated.blocks, checksum=report.content_list_sha256)
                return self._convert_blocks(
                    validated.blocks,
                    package_root=package_root,
                    content_list_path=content_list_path,
                    job_id=job_id,
                    source_file_id=source_file_id,
                    document_language=document_language,
                    validator=validator,
                    table_sources=table_sources,
                    table_references=validated.table_references,
                    placeholder_source_loader=placeholder_source_loader,
                    table_header_reviews=table_header_reviews,
                    table_value_column_reviews=table_value_column_reviews,
                    legacy_value_column_replay=legacy_value_column_replay,
                    auto_table_value_columns=auto_table_value_columns,
                    value_column_source_pair_eligible=value_column_source_pair_eligible,
                    value_column_observation_deadline=value_column_observation_deadline,
                    value_column_page_lineage=value_column_page_lineage,
                    value_column_frozen_page_equivalence=value_column_frozen_page_equivalence,
                    same_document_layout=same_document_layout,
                    translation_item_scope=translation_item_scope,
                    reviewable_table_structure=reviewable_table_structure,
                    table_structure_source_loader=table_structure_source_loader,
                    allow_missing_asset_notices=allow_missing_asset_notices,
                )
            except MinerUPackageError as error:
                validator.add_package_error(error)
                raise MinerUArtifactValidationError(report) from error
            except DocumentIntegrityError as error:
                raise DocumentIntegrityError(error.boundary, {
                    **error.evidence, "mineru_validation": report.model_dump(mode="json"),
                }) from error

    def _convert_blocks(
        self,
        raw_blocks: list[dict[str, Any]],
        *,
        package_root: Path,
        content_list_path: Path,
        job_id: str,
        source_file_id: str,
        document_language: str,
        validator: MinerUArtifactValidator,
        table_sources: TableSourceLedger,
        table_references: dict[str, ValidatedTableReference],
        placeholder_source_loader: Callable[[], PdfCropSource] | None,
        table_header_reviews: tuple[TableHeaderReview, ...],
        table_value_column_reviews: tuple[TableValueColumnReview, ...],
        legacy_value_column_replay: LegacyValueColumnReplay | None,
        auto_table_value_columns: bool,
        value_column_source_pair_eligible: bool,
        value_column_observation_deadline: float | None,
        value_column_page_lineage: PdfValueColumnPageLineage | None,
        value_column_frozen_page_equivalence: PdfValueColumnPageEquivalence | None,
        same_document_layout: tuple[Any, str] | None,
        translation_item_scope: AnnotationTranslationScope | None,
        reviewable_table_structure: bool,
        table_structure_source_loader: Callable[[], PdfCropSource] | None,
        allow_missing_asset_notices: bool = False,
    ) -> MinerUToDocumentIRResult:
        """执行既有归一化与映射，归一化证据仍由当前 validator 统一限额。"""
        validation_report = validator.report
        blocks: list[DocumentIRBlock] = []
        annotation_block_ids: list[str] = []
        image_missing_notices: list[MissingAssetNotice] = []
        image_assets: list[MinerUImageAsset] = []
        ir_assets: list[DocumentIRAsset] = []
        quality_flags: list[str] = []
        ledger_recovered = False
        unsupported_types: set[str] = set()
        filtered_page_index = find_final_promotional_page(
            raw_blocks,
            final_page_index=find_final_source_page_index(raw_blocks, package_root, policy=self.policy),
        )
        before_filter_count = len(raw_blocks)
        filtered_sources: list[dict[str, Any]] = []
        if filtered_page_index is not None:
            filtered_sources = [
                {**block["_mineru_source"], "rule_id": "final_promotional_page/v1", "reason": "final_promotional_page"}
                for block in raw_blocks if parse_page_index(block) == filtered_page_index
            ]
            raw_blocks = [block for block in raw_blocks if parse_page_index(block) != filtered_page_index]
            quality_flags.append(f"final_promotional_page_filtered:{filtered_page_index}")
        before_merge = raw_blocks
        merge_evidence: list[dict[str, Any]] = []
        raw_blocks = merge_table_placeholder_continuations(raw_blocks, evidence=merge_evidence)
        validator.record_normalization(before_merge, raw_blocks, filtered_page_index=filtered_page_index,
                                       filtered_block_count=before_filter_count - len(before_merge),
                                       merge_evidence=merge_evidence, filtered_sources=filtered_sources)
        validator.complete_validation(raw_blocks, package_root=package_root, content_list_path=content_list_path,
                                      reviewable_table_structure=reviewable_table_structure)
        recoverable_table_pointers = {
            issue.json_pointer for issue in validation_report.blockers
            if reviewable_table_structure and issue.code == "invalid_table_html" and not issue.stops_conversion
        }
        legacy_degradation_blocks = [
            block for block in raw_blocks if block.get("_mineru_degradable") not in recoverable_table_pointers
        ]
        reconciled = (
            reconcile_captions(raw_blocks, allow_inline_caption_split=True)
            if allow_missing_asset_notices
            else reconcile_captions(raw_blocks)
        )
        if any(result.evidence and result.evidence["status"] == "uncertain" for result in reconciled):
            quality_flags.append("caption_binding_uncertain")
        source_type_counts = Counter(block["_mineru_source"]["source_type"] for block in raw_blocks)
        pages = build_pages(
            raw_blocks,
            package_root,
            quality_flags,
            excluded_page_indices={filtered_page_index} if filtered_page_index is not None else None,
            policy=self.policy,
        )
        page_width_by_index = {page.index: page.width for page in pages}
        # 图片回退与表格占位共用同一次源 PDF 加载。
        source_loader = functools.cache(placeholder_source_loader) if placeholder_source_loader is not None else None
        fallback_crops = self._crop_image_fallbacks(
            raw_blocks, pages, validator, source_loader,
            source_file_id=source_file_id, allow_missing_asset_notices=allow_missing_asset_notices,
        )
        degradable_pages = {parse_page_index(block) for block in legacy_degradation_blocks if block.get("_mineru_degradable")}
        if degradable_pages and (None in degradable_pages or self.page_rasterizer is None or source_loader is None
                                 or not self.degradation_policy.allows(len(degradable_pages), len(pages))):
            # 降级前提不满足时在构建 IR 之前中止，不产生半合法 IR。
            self._abort_deferred(legacy_degradation_blocks, validator)

        inserted_sections = 0
        for index, raw_block in enumerate(raw_blocks):
            block_id = f"block_{index + 1:04d}"
            order = index + inserted_sections
            source_type = str(raw_block.get("type") or raw_block.get("block_type") or "text").strip().lower()
            block_type = classify_mineru_block(raw_block, source_type)
            block_role = role_for_source_type(source_type)
            if block_type == "paragraph" and block_role == "body" and source_type not in {"", "text", "paragraph", "para", "page_footnote"}:
                unsupported_types.add(raw_block["_mineru_source"]["source_type"])
            page_index = parse_page_index(raw_block)
            page_width = page_width_by_index.get(page_index)
            layout = build_block_layout(
                raw_block,
                source_type=source_type,
                source_index=index,
                quality_flags=quality_flags,
                block_id=block_id,
                page_width=page_width,
            )
            metadata = self._metadata_from_raw(raw_block)
            metadata.update(build_block_layout_metadata(layout, page_width=page_width))
            list_items: list[str] = []
            if block_type == "list":
                selected_field, mode, sources = mineru_list_source_items(raw_block)
                metadata["list_item_ledger"] = build_list_item_ledger(selected_field, mode, sources)
                frozen = [text for _, outputs in sources for text in outputs]
                list_items = mineru_list_items(raw_block)
                if list_items != frozen:
                    list_items = frozen
                    ledger_recovered = True
            caption_result = reconciled[index]
            if caption_result.captions != [item[2] for item in caption_result.source_items]:
                ledger_recovered = True
            if caption_result.evidence is not None:
                caption_evidence = caption_result.evidence
                for receipt in [*caption_evidence["bindings"], *caption_evidence.get("candidates", [])]:
                    receipt["donor_block_id"] = f"block_{receipt.pop('donor_index') + 1:04d}"
                    receipt["target_block_id"] = f"block_{receipt.pop('target_index') + 1:04d}"
                if "members" in caption_evidence:
                    caption_evidence["members"] = [f"block_{member + 1:04d}" for member in caption_evidence["members"]]
                metadata["caption_reconciliation"] = caption_evidence
            table_contexts: list[str] = []
            caption_sources: list[tuple[str, AnnotationField, int, str]] = []
            for donor, source_index, caption in caption_result.source_items:
                if block_type == "table" and is_table_context_annotation(caption):
                    table_contexts.append(caption)
                else:
                    caption_sources.append((f"block_{donor + 1:04d}", "captions", source_index, caption))
            captions = [item[3] for item in caption_sources]
            figure_from_table = raw_block.get("_mineru_table_figure") is True
            footnotes = extract_footnotes(raw_block, "table" if figure_from_table else source_type)
            if table_contexts:
                quality_flags.append(f"layout_table_context_binding:{block_id}")
            if captions:
                quality_flags.append(f"layout_caption_binding:{block_id}")
            if footnotes:
                quality_flags.append(f"layout_footnote_binding:{block_id}")
            asset_ref = None
            if block_type == "image":
                asset_id = f"asset_{block_id}"
                asset_ref = asset_id
                fallback_pointer = raw_block.get("_mineru_image_fallback")
                missing_notice_pointer = raw_block.get("_mineru_image_missing_notice")
                if missing_notice_pointer is not None:
                    # 单栏对象级容错：源图缺失且无法裁图时保留可见缺失提示与全部题注，不降级整页。
                    asset_ref = None
                    metadata["missing_asset_notice"] = True
                    issue = next(
                        (
                            item for item in validation_report.blockers
                            if item.json_pointer == missing_notice_pointer
                            and item.code in {"missing_image_asset", "invalid_image_asset"}
                        ),
                        None,
                    )
                    reason = issue.code if issue is not None else "missing_image_asset"
                    image_missing_notices.append(
                        MissingAssetNotice(
                            block_id=block_id,
                            object_kind="image",
                            source_pointer=missing_notice_pointer,
                            page_index=page_index,
                            reason=reason,
                        )
                    )
                elif raw_block.get("_mineru_degradable") is not None:
                    # 回退失败但可整页降级：该页随后整体替换为页面图像，此处不登记资产。
                    asset_ref = None
                elif fallback_pointer is not None:
                    content, fallback = fallback_crops[fallback_pointer]
                    image_assets.append(MinerUImageAsset(
                        asset_id=asset_id, block_id=block_id, source_path=PDF_FALLBACK_SOURCE_PATH,
                        mime_type="image/png", content=content, pdf_fallback=fallback,
                    ))
                    ir_assets.append(DocumentIRAsset(id=asset_id, kind="image", source_path=PDF_FALLBACK_SOURCE_PATH))
                else:
                    image = raw_block.get("_mineru_validated_asset")
                    if not isinstance(image, ValidatedImage):
                        raise ValueError("MinerU 图片缺少已验证资产。")
                    asset_checksum = None
                    if figure_from_table:
                        asset_checksum = checksum(image.content)
                        raw_caption = raw_block["content"]["table_caption"]
                        sections, _caption = split_table_figure_caption(raw_caption)
                        metadata[TABLE_FIGURE_FIELD] = TableFigureBinding(
                            source_pointer=raw_block["_mineru_source"]["json_pointer"],
                            content_list_sha256=validation_report.content_list_sha256,
                            caption_index=len(sections),
                            caption_source_sha256=caption_source_sha256(raw_caption),
                            asset_sha256=asset_checksum.removeprefix("sha256:"),
                        ).model_dump(mode="json")
                        for section_index, section in enumerate(sections):
                            blocks.append(DocumentIRBlock(
                                id=f"{block_id}_section_{section_index + 1:04d}", type="heading",
                                order=order, page_index=page_index, text=section,
                                level=infer_source_heading_level(section, source_level=1),
                                layout=layout.model_copy(update={"bbox": None, "column_hint": "wide"}),
                                metadata={"source_block_id": block_id, "annotation_role": FIGURE_SECTION_ROLE},
                            ))
                            order += 1
                        inserted_sections += len(sections)
                    image_assets.append(MinerUImageAsset(
                        asset_id=asset_id, block_id=block_id, source_path=image.source_path,
                        mime_type=image.mime_type, content=image.content, normalized_from=image.normalized_from,
                        downscaled_from=image.downscaled_from,
                    ))
                    ir_assets.append(DocumentIRAsset(
                        id=asset_id, kind="image", source_path=image.source_path, checksum_sha256=asset_checksum,
                    ))
            for context_index, context_text in enumerate(table_contexts):
                context_metadata = dict(metadata)
                context_metadata.pop("caption_reconciliation", None)
                context_metadata.update(
                    {
                        "source_type": "table_caption_context",
                        "annotation_role": "table_context",
                        "source_block_id": block_id,
                    }
                )
                blocks.append(
                    DocumentIRBlock(
                        id=f"{block_id}_context_{context_index + 1:04d}",
                        type="paragraph",
                        order=order,
                        page_index=page_index,
                        text=context_text,
                        layout=layout,
                        metadata=context_metadata,
                    )
                )
            text, caption_alias_index = self._text_for_block(
                raw_block, block_type, captions=captions, footnotes=footnotes, list_items=list_items,
                preserve_line_breaks=block_type == "paragraph" and block_role == "body",
            )
            if caption_alias_index is not None:
                metadata["caption_text_alias_index"] = caption_alias_index
            if captions or footnotes:
                metadata["annotation_ledger"] = build_annotation_ledger([
                    *caption_sources,
                    *((block_id, "footnotes", position, note) for position, note in enumerate(footnotes)),
                ])
                annotation_block_ids.append(block_id)
            blocks.append(
                DocumentIRBlock(
                    id=block_id,
                    type=block_type,
                    order=order,
                    page_index=page_index,
                    text=text,
                    level=(
                        infer_source_heading_level(text or "", source_level=self._heading_level(raw_block))
                        if block_type == "heading" else None
                    ),
                    html=select_mineru_table_html(raw_block) if block_type == "table" else None,
                    latex=self._formula_text(raw_block) if block_type == "formula" else None,
                    list_items=list_items or None,
                    asset_ref=asset_ref,
                    layout=layout,
                    captions=captions,
                    footnotes=footnotes,
                    metadata=metadata,
                )
            )

        if not blocks:
            quality_flags.append("empty_content_list")
        if ledger_recovered:
            quality_flags.append(LEDGER_RECOVERED)
        for source_type in sorted(unsupported_types):
            quality_flags.append(f"unsupported_block_type:{source_type}")

        document = DocumentIR(
            schema_version="document-ir/v2",
            metadata=DocumentIRMetadata(
                job_id=job_id,
                source_file_id=source_file_id,
                document_language=document_language,
                source_block_count=len(raw_blocks),
                source_type_counts=dict(sorted(source_type_counts.items())),
                mineru_validation=validation_report,
                missing_asset_notices=image_missing_notices,
                source_item_ledger_scope=SourceItemLedgerScope(
                    version="source-item-ledger-scope/v1", annotation_block_ids=tuple(annotation_block_ids),
                ),
            ),
            pages=pages,
            blocks=blocks,
            assets=ir_assets,
            quality_flags=quality_flags,
        )
        table_sources = self._degrade_pages(document, legacy_degradation_blocks, table_sources, validator, source_loader,
                                            image_assets, source_file_id=source_file_id)
        # 在来源账本/ref owner 上准备事实，再一次验证最终模型与源清单；不输出半合法 IR。
        attach_logical_table_groups(document, table_sources)
        document.metadata.legacy_value_column_replay = legacy_value_column_replay
        if table_header_reviews:
            attach_table_header_reviews(document, table_header_reviews, table_sources.checksum, source_loader)
        if same_document_layout is not None and content_list_path.name.endswith("content_list_v2.json"):
            attach_upstream_table_coverage(
                document, *same_document_layout, allow_flexible=allow_missing_asset_notices,
            )
        if reviewable_table_structure:
            reference_assets = attach_table_references(document, table_references)
            structure_source = functools.cache(table_structure_source_loader) if table_structure_source_loader else source_loader
            try:
                placeholder_assets, removed, preserved_pages = preserve_table_structures(
                    document, table_references, invalid_html_pointers=recoverable_table_pointers,
                    source_loader=structure_source, crop_provider=self.pdf_crop_provider, page_rasterizer=self.page_rasterizer,
                    allow_missing_notice=allow_missing_asset_notices,
                    prefer_native_merge_repair=allow_missing_asset_notices,
                )
                image_assets[:] = [item for item in image_assets if item.block_id not in removed]
                image_assets.extend(MinerUImageAsset(
                    asset_id=item.asset_id, block_id=item.block_id, source_path=PAGE_RASTER_SOURCE_PATH,
                    mime_type="image/png", content=item.content, page_raster=item.page_raster,
                ) for item in preserved_pages)
                asset_ids = {asset.id for asset in document.assets}
                reference_assets = [item for item in reference_assets if item.asset_id in asset_ids]
                for review in document.metadata.table_structure_reviews:
                    if review.preserved_as in {"missing_notice", "editable_transcript"}:
                        validator.mark_missing_notice_table(review.source_pointer, review.reason, page_index=review.page_index)
                    else:
                        validator.mark_preserved_table(review.source_pointer, review.reason, page_index=review.page_index)
                validation_report.sort_details()
            except TablePlaceholderError as error:
                error.mineru_validation_report = validation_report
                raise
        if auto_table_value_columns:
            from app.services.document_ir.pdf_value_column_review_flow import attach_automatic_table_value_column_reviews

            attach_automatic_table_value_column_reviews(
                document, table_value_column_reviews, table_sources.checksum, source_loader,
                content_list_path=content_list_path, same_document_layout=same_document_layout,
                source_pair_eligible=value_column_source_pair_eligible,
                observation_deadline=value_column_observation_deadline,
                page_lineage=value_column_page_lineage,
                frozen_page_equivalence=value_column_frozen_page_equivalence,
                page_observer=self.pdf_value_column_observer,
                page_comparator=self.pdf_page_comparator,
            )
        elif table_value_column_reviews:
            attach_table_value_column_reviews(document, table_value_column_reviews, table_sources.checksum, source_loader)
        if not reviewable_table_structure:
            reference_assets = attach_table_references(document, table_references)
            try:
                placeholder_assets = prepare_placeholders(document, table_references,
                    source_loader=source_loader, crop_provider=self.pdf_crop_provider)
            except TablePlaceholderError as error:
                error.mineru_validation_report = validation_report
                raise
        # 布局筛选完成后，只登记仍有效的表格注释位置和代表。
        document.metadata.translation_item_scope = translation_item_scope
        freeze_table_annotation_sources(document)
        document = DocumentIR.model_validate_json(document.model_dump_json())
        evidence = build_source_integrity(document)
        ensure_integrity("MinerU→DocumentIR", evidence)
        return MinerUToDocumentIRResult(document=document, image_assets=image_assets,
            validation_report=validation_report, table_reference_assets=reference_assets,
            table_placeholder_assets=placeholder_assets)

    def _crop_image_fallbacks(self, raw_blocks: list[dict[str, Any]], pages: list[DocumentIRPage],
                              validator: MinerUArtifactValidator, source_loader: Callable[[], PdfCropSource] | None,
                              *, source_file_id: str,
                              allow_missing_asset_notices: bool = False) -> dict[str, tuple[bytes, dict[str, Any]]]:
        """逐块尝试源 PDF 裁切；允许缺失提示时记录单图缺失，否则回落到整页降级或中止。"""
        pages_by_index = {page.index: page for page in pages}
        crops: dict[str, tuple[bytes, dict[str, Any]]] = {}
        failed: list[str] = []
        for raw_block in raw_blocks:
            pointer = raw_block.get("_mineru_image_fallback")
            if pointer is None:
                continue
            try:
                crops[pointer] = self._crop_from_source_pdf(
                    raw_block, pages_by_index.get(parse_page_index(raw_block)), source_loader, source_file_id=source_file_id)
            except TablePlaceholderError:
                failed.append(pointer)
        for pointer in crops:
            validator.resolve_image_fallback(pointer, recovered=True)
        failed_blocks = [block for block in raw_blocks if block.get("_mineru_image_fallback") in set(failed)]
        if allow_missing_asset_notices:
            for block in failed_blocks:
                # 保留源校验中的非中止 blocker 以阻断发布，但不触发整页栅格或中止草稿生成。
                block["_mineru_image_missing_notice"] = block["_mineru_image_fallback"]
            return crops
        if any(parse_page_index(block) is None for block in failed_blocks):
            self._abort_deferred(raw_blocks, validator, extra=failed)
        for block in failed_blocks:
            # 回退失败的图片留待整页降级结算；降级不可行时由 _degrade_pages 恢复中止。
            block["_mineru_degradable"] = block["_mineru_image_fallback"]
        return crops

    @staticmethod
    def _abort_deferred(raw_blocks: list[dict[str, Any]], validator: MinerUArtifactValidator,
                        *, extra: list[str] = ()) -> None:
        """降级或回退不可行：所有仍推迟的问题恢复为中止后抛出，报告与这些功能引入前一致。"""
        pointers = {block["_mineru_degradable"] for block in raw_blocks if block.get("_mineru_degradable")}
        for pointer in sorted(pointers | set(extra)):
            validator.restore_deferred_fatal(pointer)
        raise MinerUArtifactValidationError(validator.report)

    def _degrade_pages(self, document: DocumentIR, raw_blocks: list[dict[str, Any]], table_sources: TableSourceLedger,
                       validator: MinerUArtifactValidator, source_loader: Callable[[], PdfCropSource] | None,
                       image_assets: list[MinerUImageAsset], *, source_file_id: str) -> TableSourceLedger:
        """第三批 C1+C2：可降级问题所在页及其表格依赖页替换为提示 + 整页图像；任一前提不满足即整体中止。"""
        degradable = [block for block in raw_blocks if block.get("_mineru_degradable")]
        if not degradable:
            return table_sources
        candidate_pages = {parse_page_index(block) for block in degradable}
        if None in candidate_pages or self.page_rasterizer is None or source_loader is None:
            self._abort_deferred(raw_blocks, validator)
        degraded = self._degradation_closure(document, table_sources, candidate_pages)
        if degraded is None or not self.degradation_policy.allows(len(degraded), len(document.pages)):
            self._abort_deferred(raw_blocks, validator)
        source = source_loader()
        if source.file_id != source_file_id or checksum(source.content) != source.checksum_sha256:
            self._abort_deferred(raw_blocks, validator)
        rasters: dict[int, bytes] = {}
        for page_index in sorted(degraded):
            try:
                rasters[page_index] = self.page_rasterizer.rasterize(source, page_index)
            except TablePlaceholderError:
                self._abort_deferred(raw_blocks, validator)
        reasons: dict[int, dict[str, list[str]]] = {}
        for block in degradable:
            pointer = block["_mineru_degradable"]
            issue = next(item for item in validator.report.blockers if item.json_pointer == pointer
                         and item.code in DEFERRABLE_ISSUE_CODES and not item.stops_conversion)
            entry = reasons.setdefault(parse_page_index(block), {"reason_codes": [], "issue_pointers": []})
            entry["reason_codes"].append(issue.code)
            entry["issue_pointers"].append(pointer)
        removed_ids, pending = replace_degraded_pages(
            document, rasters, reasons, source_pdf_sha256=source.checksum_sha256,
            dpi=getattr(self.page_rasterizer, "DPI", None), trigger="validation")
        image_assets[:] = [asset for asset in image_assets if asset.block_id not in removed_ids]
        image_assets.extend(MinerUImageAsset(
            asset_id=item.asset_id, block_id=item.block_id, source_path=PAGE_RASTER_SOURCE_PATH, mime_type="image/png",
            content=item.content, page_raster=item.page_raster) for item in pending)
        return TableSourceLedger(
            table_sources.checksum,
            tuple(item for item in table_sources.tables if item.span.page_index not in degraded),
            tuple(item for item in table_sources.body_order if item[1] not in degraded),
        )

    @staticmethod
    def _degradation_closure(document: DocumentIR, table_sources: TableSourceLedger,
                             candidate_pages: set[int]) -> set[int] | None:
        """在副本上试算逻辑表格组：跨越降级页的组整体纳入；组含合并回执或无页码片段时返回 None（放弃降级）。"""
        trial = document.model_copy(deep=True)
        try:
            attach_logical_table_groups(trial, table_sources)
        except ValueError:
            return None
        return degradation_closure(trial.metadata.logical_table_groups, candidate_pages)

    def _crop_from_source_pdf(self, raw_block: dict[str, Any], page: DocumentIRPage | None,
                              source_loader: Callable[[], PdfCropSource] | None,
                              *, source_file_id: str) -> tuple[bytes, dict[str, Any]]:
        """复用表格占位的来源校验与 Poppler 裁切；坐标只经 pdf_point_bbox 换算，无法确认时失败关闭。"""
        if source_loader is None or self.pdf_crop_provider is None or page is None:
            raise TablePlaceholderError("table_placeholder_source_unavailable")
        # 新回退只接受已确认的归一化坐标页；旧推导页即便尺寸巧合等于 PDF 页，也可能把归一化值误当 PDF 点。
        if page.metadata.get("bbox_coordinate_space") != NORMALIZED_BBOX_SPACE:
            raise TablePlaceholderError("table_placeholder_geometry_invalid")
        source = source_loader()
        if source.file_id != source_file_id or checksum(source.content) != source.checksum_sha256:
            raise TablePlaceholderError("table_placeholder_integrity_failed")
        raw_size = page.metadata.get("pdf_page_size")
        frame = (tuple(raw_size) if page.metadata.get("page_size_source") and isinstance(raw_size, list)
                 and len(raw_size) == 2 else None)
        crop_box = pdf_point_bbox(raw_block.get("bbox"), page)
        validate_geometry(page.index, crop_box, frame)
        result = self.pdf_crop_provider.crop(PdfCropRequest(
            source, page.index, crop_box, frame, from_normalized_bbox=True,
        ))
        if result.frame != frame:
            raise TablePlaceholderError("table_placeholder_geometry_invalid")
        validate_image(result.content)
        return result.content, {
            "page_index": page.index, "bbox": list(raw_block["bbox"]), "pdf_box": [round(value, 3) for value in crop_box],
            "frame": list(frame), "source_pdf_sha256": source.checksum_sha256, "provider": result.provider,
        }

    def _metadata_from_raw(self, raw_block: dict[str, Any]) -> dict[str, Any]:
        metadata: dict[str, Any] = {"source_type": raw_block["_mineru_source"]["source_type"]}
        for key in ("bbox", "page_idx", "page_index", "text_level"):
            if key in raw_block:
                metadata[key] = raw_block[key]
        if "_mineru_source" in raw_block:
            metadata["mineru_source"] = raw_block["_mineru_source"]
        image = raw_block.get("_mineru_validated_asset")
        if raw_block.get("_mineru_image_fallback") is not None:
            metadata["mineru_asset_origin"] = "pdf_region_crop"
        if isinstance(image, ValidatedImage):
            metadata["mineru_asset_resolution"] = image.resolution
            if image.normalized_from is not None:
                metadata["mineru_asset_normalized_from"] = image.normalized_from[0]
            if image.downscaled_from is not None:
                metadata["mineru_asset_downscaled_from"] = dict(image.downscaled_from)
        return metadata

    def _heading_level(self, raw_block: dict[str, Any]) -> int:
        raw_level = raw_block.get("text_level", raw_block.get("level", 1))
        try:
            level = int(raw_level)
        except (TypeError, ValueError):
            level = 1
        return min(max(level, 1), 6)

    def _text_for_block(
        self,
        raw_block: dict[str, Any],
        block_type: str,
        *,
        captions: list[str],
        footnotes: list[str],
        list_items: list[str],
        preserve_line_breaks: bool = False,
    ) -> tuple[str | None, int | None]:
        """返回块正文及正文确实从题注派生时使用的原始下标。"""
        if block_type == "table":
            text = self._first_text_from_keys(raw_block, ("text",))
            if not select_mineru_table_html(raw_block):
                # 只消费明确正文叶字段/typed runs，不把 table_type 等 schema 标签当上下文。
                excluded = {*captions, *footnotes}
                contexts = []
                containers = [raw_block]
                if isinstance(raw_block.get("content"), dict):
                    containers.append(raw_block["content"])
                for container in containers:
                    for field in ("text", "description", "alt", "title_content", "paragraph_content"):
                        contexts.extend(coerce_text_list(container.get(field)))
                selected = select_mineru_text_source(raw_block)
                if selected is not None and selected[2] in {"string", "runs"}:
                    contexts.append(self._raw_text(raw_block) or "")
                contexts = [item for item in self._unique_texts(contexts) if item not in excluded]
                if contexts:
                    return "\n".join(contexts), None
            return (captions[0], 0) if captions else (text, None)
        if block_type == "image":
            return (captions[0], 0) if captions else (self._first_text_from_keys(raw_block, ("text",)), None)
        if block_type == "formula":
            return self._formula_text(raw_block), None
        if block_type == "list":
            return ("\n".join(list_items) if list_items else self._raw_text(raw_block)), None
        text = self._raw_text(raw_block, preserve_line_breaks=preserve_line_breaks)
        if text is None:
            fallback = self._first_text_from_keys(raw_block, ("caption",))
            if fallback and captions:
                # 旧正文回退只读取题注。用第一个真实位置作为派生值，其余位置各自保留。
                return captions[0], 0
            return fallback, None
        content = raw_block.get("content")
        if captions and isinstance(content, dict) and set(content) in ({"caption"}, {"captions"}):
            selected = select_mineru_text_source(raw_block)
            if selected is not None and selected[0] == "content" and selected[2] == "texts":
                # legacy 拍平内容容器时也可能只有题注，没有独立正文。
                return captions[0], 0
        return text, None

    def _formula_text(self, raw_block: dict[str, Any]) -> str | None:
        content = raw_block.get("content")
        if isinstance(content, dict) and any(key in content for key in ("math_content", "math_type", "image_source")):
            math_content = content.get("math_content")
            if not isinstance(math_content, str):
                return None
            return math_content.strip() or None
        return self._first_text_from_keys(raw_block, ("latex", "math_content", "equation_content", "text", "content"))

    def _raw_text(self, raw_block: dict[str, Any], *, preserve_line_breaks: bool = False) -> str | None:
        text = clean_text(
            mineru_raw_text_preserving_lines(raw_block, preserve_line_breaks=preserve_line_breaks),
            preserve_line_breaks=preserve_line_breaks,
        )
        return text or None

    def _first_text_from_keys(self, raw_block: dict[str, Any], keys: tuple[str, ...]) -> str | None:
        for key in keys:
            texts = coerce_text_list(raw_block.get(key))
            if texts:
                return clean_text(" ".join(texts))
            raw_value = raw_block.get(key)
            if isinstance(raw_value, str):
                text = clean_text(raw_value)
                if text:
                    return text
        return None

    def _unique_texts(self, values: list[str]) -> list[str]:
        seen: set[str] = set()
        texts: list[str] = []
        for value in values:
            text = clean_text(value)
            if text and text not in seen:
                seen.add(text)
                texts.append(text)
        return texts
