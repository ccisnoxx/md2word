from __future__ import annotations

# app/services/document_ir/models.py: 定义 DocumentIR v1/v2 的持久化数据结构。

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel, ConfigDict, Field, JsonValue, ValidationError, ValidatorFunctionWrapHandler, field_validator,
    model_validator,
)

from app.services.document_ir.artifact_validator import MinerUValidationReport
from app.services.document_ir.table_header_review import TableHeaderReview
from app.services.document_ir.table_placeholder import TablePlaceholderBinding, TableStructureReason
from app.services.document_ir.table_value_column_review import (
    LegacyValueColumnReplay, PdfValueColumnPageEquivalence, PdfValueColumnUnresolved, TableValueColumnReview,
)


DocumentIRBlockType = Literal["heading", "paragraph", "table", "image", "list", "formula"]
DocumentIRAssetKind = Literal["image"]
DocumentIRSchemaVersion = Literal["document-ir/v1", "document-ir/v2"]
DocumentIRBlockRole = Literal["body", "page_header", "page_footer", "page_number"]
DocumentIRColumnHint = Literal["left", "right", "wide"]
AnnotationTranslationScope = Literal["annotations-v1"]


class SourceSpan(BaseModel):
    """原始数组定位；与归一化后的 layout.source_index 分开保存。"""

    model_config = ConfigDict(extra="forbid")
    json_pointer: str
    source_index: int = Field(ge=0)
    source_index_in_page: int | None = Field(default=None, ge=0)
    source_type: str
    page_index: int | None = Field(default=None, ge=0)
    bbox: tuple[float, float, float, float] | None = None


class RepeatedHeaderHint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_row: Literal[0] = 0
    row_count: int = Field(gt=0)
    signature: str


_Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_TableFragmentId = Annotated[str, Field(pattern=r"^table-fragment:[0-9a-f]{64}$")]
_LayoutTablePointer = Annotated[str, Field(pattern=r"^/pdf_info/\d+/(?:preproc_blocks|para_blocks)/\d+$")]


class UpstreamTableCoverage(BaseModel):
    """同一 MinerU 包中次页片段已进入主表的可复核来源证据。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True,
                              revalidate_instances="always")
    schema_version: Literal[
        "mineru-premerged-table-coverage/v1",
        "mineru-premerged-table-coverage/v2",
    ] = "mineru-premerged-table-coverage/v1"
    package_sha256: _Sha256
    content_list_sha256: _Sha256
    layout_sha256: _Sha256
    primary_fragment_id: _TableFragmentId
    covered_fragment_id: _TableFragmentId
    primary_source_sha256: _Sha256
    covered_source_sha256: _Sha256
    primary_before_pointer: _LayoutTablePointer
    covered_before_pointer: _LayoutTablePointer
    primary_after_pointer: _LayoutTablePointer
    covered_after_pointer: _LayoutTablePointer
    primary_before_html_sha256: _Sha256
    covered_before_html_sha256: _Sha256
    primary_after_html_sha256: _Sha256
    primary_before_rows_sha256: _Sha256
    covered_before_rows_sha256: _Sha256
    repeated_prefix_rows: int = Field(ge=0)
    row_start: int = Field(gt=0)
    row_end: int = Field(gt=0)
    boundary_merged: bool = Field(default=False, exclude_if=lambda value: not value)


class TableFragment(BaseModel):
    """原始全文只保存于 raw_fragment；HTML 是定位到该全文的只读投影。"""

    model_config = ConfigDict(extra="forbid")
    fragment_id: str
    source_span: SourceSpan
    block_id: str | None
    render_owner_block_id: str
    raw_fragment: dict[str, JsonValue]
    raw_html_pointer: str | None = None
    html_state: Literal["missing", "empty", "present"]
    raw_html_sha256: str | None = None
    header_signature: str | None = None
    repeated_header_hint: RepeatedHeaderHint | None = None
    header_review: TableHeaderReview | None = Field(default=None, exclude_if=lambda value: value is None)
    value_column_review: TableValueColumnReview | None = Field(default=None, exclude_if=lambda value: value is None)
    upstream_coverage: UpstreamTableCoverage | None = Field(default=None, exclude_if=lambda value: value is None)
    normalization_rule_id: str | None = None
    normalization_reason: Literal["explicit_table_placeholder", "strict_empty_table_placeholder"] | None = None
    structure_recovery: TableStructureReason | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def needs_placeholder(self) -> bool:
        return (self.html_state in {"missing", "empty"} or self.structure_recovery is not None) and self.upstream_coverage is None

    @property
    def raw_html(self) -> str | None:
        if self.raw_html_pointer is None:
            return None
        value: Any = self.raw_fragment
        try:
            for token in self.raw_html_pointer.split("/")[1:]:
                token = token.replace("~1", "/").replace("~0", "~")
                value = value[int(token)] if isinstance(value, list) else value[token]
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise ValueError("逻辑表格来源合同无效：raw_html_pointer。") from error
        if not isinstance(value, str):
            raise ValueError("逻辑表格来源合同无效：raw_html_type。")
        return value


class ContinuationRelation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_fragment_id: str
    to_fragment_id: str
    kind: Literal["verified_continuation", "normalized_empty_placeholder"]
    rule_id: str
    evidence_codes: list[Literal["normalization_receipt", "adjacent_page_geometry", "same_table_number_continued",
                                 "matching_header_consecutive_ordinal"]]


class TableContinuationDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_fragment_id: str
    to_fragment_id: str
    reason: Literal["missing_geometry", "geometry_mismatch", "page_not_adjacent", "page_body_boundary",
                    "insufficient_evidence", "header_mismatch", "column_mismatch", "unreliable_columns"]


class LogicalTableGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    logical_group_id: str
    fragments: list[TableFragment]
    continuation_relations: list[ContinuationRelation] = Field(default_factory=list)
    diagnostics: list[TableContinuationDiagnostic] = Field(default_factory=list)


class TableReferenceFragment(BaseModel):
    """片段的源检查事实；文件后续是否可读由任务审核入口动态判断。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    fragment_id: str
    source_status: Literal["valid", "missing", "invalid"]
    asset_ref: str | None


class TableReferenceEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["table-reference/v1"]
    asset_role: Literal["table_reference"]
    fragments: list[TableReferenceFragment]


class TableReferenceProvenance(BaseModel):
    """审核引用绑定转换原尝试，允许后续翻译重试复用 source IR。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    mineru_raw_result_file_id: str = Field(min_length=1)
    mineru_raw_result_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    retry_count: int = Field(ge=0)


MissingAssetObjectKind = Literal["image", "table"]
MissingAssetNoticeReason = Literal[
    "missing_image_asset",
    "invalid_image_asset",
    "invalid_table_html",
    "invalid_table_merge",
    "empty_table_html",
    "render_failed",
]


class MissingAssetNotice(BaseModel):
    """无可用源图时以可见缺失提示保留的对象契约；强制阻断发布但不伪造内容。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    block_id: str = Field(min_length=1)
    object_kind: MissingAssetObjectKind
    source_pointer: str | None = Field(default=None, exclude_if=lambda value: value is None)
    page_index: int | None = Field(default=None, ge=0)
    reason: MissingAssetNoticeReason


class TableStructureReview(BaseModel):
    """同代保留方式及原始表格定位，不包含原文。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    source_pointer: str = Field(pattern=r"^/(?:content_list/)?\d+(?:/\d+)?$")
    page_index: int | None = Field(ge=0)
    block_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    reason: TableStructureReason
    preserved_as: Literal["native", "reference_image", "pdf_crop", "pdf_page", "editable_transcript", "missing_notice"]


class SourceItemLedgerScope(BaseModel):
    """声明新账本版本与必须具有注释账本的主块。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    version: Literal["source-item-ledger-scope/v1"]
    annotation_block_ids: tuple[Annotated[str, Field(min_length=1)], ...]


class DocumentIRMetadata(BaseModel):
    """文档追溯、解析信息及受控 Artifact 内的原始表格来源账本。"""

    job_id: str
    source_file_id: str
    document_language: str
    parser: str = "mineru"
    parser_version: str | None = None
    source_block_count: int | None = None
    source_type_counts: dict[str, int] = Field(default_factory=dict)
    mineru_validation: MinerUValidationReport | None = None
    mineru_validation_input: dict[str, Any] | None = None
    logical_table_groups_version: Literal["logical-table-groups/v1"] | None = None
    logical_table_groups: list[LogicalTableGroup] = Field(default_factory=list)
    logical_table_group_counts: dict[str, int] = Field(default_factory=dict)
    pdf_value_column_unresolved: tuple[PdfValueColumnUnresolved, ...] = Field(
        default=(), exclude_if=lambda value: not value,
    )
    legacy_value_column_replay: LegacyValueColumnReplay | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    pdf_value_column_page_equivalence: PdfValueColumnPageEquivalence | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    table_references_version: Literal["table-reference/v1"] | None = None
    table_placeholders_version: Literal["table-placeholder/v1"] | None = None
    table_placeholders: list[TablePlaceholderBinding] = Field(default_factory=list)
    table_structure_reviews: list[TableStructureReview] = Field(default_factory=list, exclude_if=lambda value: not value)
    # 无源图缺失对象的可见提示登记；为空时不序列化以保持既有 IR 身份一致。
    missing_asset_notices: list[MissingAssetNotice] = Field(default_factory=list, exclude_if=lambda value: not value)
    # 旧源件缺省即保留原批次抽取范围，不能从已存批次反推。
    translation_item_scope: AnnotationTranslationScope | None = Field(default=None, exclude_if=lambda value: value is None)
    translation_items_applied: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)
    # 第三批 C1：整页降级记录（页码、原因、问题指针、移除的源块计数与指针、页面图像资产、源 PDF sha256）。
    degraded_pages: list[dict[str, Any]] = Field(default_factory=list)
    source_item_ledger_scope: SourceItemLedgerScope | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("source_item_ledger_scope", mode="wrap")
    @classmethod
    def _validate_source_item_ledger_scope(
        cls, value: Any, handler: ValidatorFunctionWrapHandler,
    ) -> SourceItemLedgerScope | None:
        from app.services.document_ir.integrity import DocumentIntegrityError
        from app.services.document_ir.source_item_ledger import ANNOTATION_LEDGER_MISMATCH

        try:
            return handler(value)
        except ValidationError:
            raise DocumentIntegrityError("DocumentIR 来源账本", {
                "blocking_quality_flags": [ANNOTATION_LEDGER_MISMATCH],
            }) from None

    @field_validator("translation_items_applied", mode="before")
    @classmethod
    def _validate_translation_applied(cls, value: object) -> object:
        # 该标记影响源件与目标件的校验路径，持久化整数不能被当作布尔值。
        if value is not None and value is not True:
            raise ValueError("译后注释标记必须为 true。")
        return value


class DocumentIRAsset(BaseModel):
    """DocumentIR 引用的外部资产，二进制由 document_files 追溯。"""

    id: str
    kind: DocumentIRAssetKind
    source_path: str
    file_id: str | None = None
    object_key: str | None = None
    mime_type: str | None = None
    checksum_sha256: str | None = None


class DocumentIRPage(BaseModel):
    """DocumentIR v2 页级布局事实；坐标单位保持 MinerU 原始空间。"""

    index: int
    width: float | None = None
    height: float | None = None
    coordinate_unit: Literal["mineru"] = "mineru"
    metadata: dict[str, Any] = Field(default_factory=dict)


class DocumentIRBlockLayout(BaseModel):
    """DocumentIR v2 块级布局事实；不包含 Word 样式决策。"""

    page_index: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    role: DocumentIRBlockRole = "body"
    source_index: int | None = None
    continuation_heights: list[float] = Field(default_factory=list)
    column_hint: DocumentIRColumnHint | None = None


class DocumentIRBlock(BaseModel):
    """DocumentIR 内容块；v2 可携带布局事实，v1 缺省为空。"""

    id: str
    type: DocumentIRBlockType
    order: int
    page_index: int | None = None
    text: str | None = None
    level: int | None = None
    html: str | None = None
    latex: str | None = None
    list_items: list[str] | None = None
    asset_ref: str | None = None
    layout: DocumentIRBlockLayout | None = None
    captions: list[str] = Field(default_factory=list)
    footnotes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def caption_text_alias_index(self) -> int | None:
        """返回转换器登记的派生题注位置，字段相等本身不构成来源证据。"""
        return self.metadata.get("caption_text_alias_index")


class DocumentIR(BaseModel):
    """DocumentIR 文档根对象；默认保持 v1，显式 schema_version 可启用 v2。"""

    schema_version: DocumentIRSchemaVersion = "document-ir/v1"
    metadata: DocumentIRMetadata
    pages: list[DocumentIRPage] = Field(default_factory=list)
    blocks: list[DocumentIRBlock] = Field(default_factory=list)
    assets: list[DocumentIRAsset] = Field(default_factory=list)
    quality_flags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_logical_tables(self) -> DocumentIR:
        # 同一 owner 校验首次构建和 Artifact 重读，避免损坏新合同被静默接受。
        from app.services.document_ir.logical_table_group import validate_logical_table_groups
        from app.services.document_ir.source_item_ledger import validate_source_item_ledgers
        from app.services.document_ir.table_annotations import (
            preserves_annotation_positions, validate_table_annotation_sources,
        )
        from app.services.document_ir.table_figure import validate_table_figure_bindings
        from app.services.document_ir.table_reference_assets import decode_table_references

        validate_source_item_ledgers(self)
        if self.metadata.translation_item_scope is None and self.metadata.translation_items_applied is not None:
            raise ValueError("译后注释缺少翻译范围。")
        position_annotations = preserves_annotation_positions(self)
        for block in self.blocks:
            if "caption_text_alias_index" in block.metadata:
                index = block.caption_text_alias_index
                supported_type = block.type in {"image", "table"} or (
                    self.metadata.source_item_ledger_scope is not None and block.type in {"paragraph", "heading"}
                )
                is_transcript = block.type == "table" and block.metadata.get("editable_table_transcript") is True
                if (not position_annotations or not supported_type
                        or type(index) is not int or not 0 <= index < len(block.captions)
                        or not block.captions[index].strip()
                        or (not is_transcript and block.text != block.captions[index])):
                    raise ValueError("派生题注位置与正文不一致。")
        validate_logical_table_groups(self)
        validate_table_annotation_sources(self)
        validate_table_figure_bindings(self)
        from app.services.document_ir.integrity import validate_missing_asset_notices
        validate_missing_asset_notices(self)
        decode_table_references(self)
        from app.services.document_ir.table_placeholder import decode_placeholders
        decode_placeholders(self)
        if self.metadata.table_structure_reviews or any(
            fragment.structure_recovery is not None
            for group in self.metadata.logical_table_groups for fragment in group.fragments
        ):
            from app.services.document_ir.table_structure_recovery import validate_structure_reviews
            validate_structure_reviews(self)
        return self
