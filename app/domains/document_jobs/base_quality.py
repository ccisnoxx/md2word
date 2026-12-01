"""获胜结果的基础质量贡献；只派生原 owner 已认证的内容证据，不执行 I/O。"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.services.document_ir.artifact_validator import MinerUValidationReport
from app.services.document_ir.mineru_package import DEFAULT_POLICY
from app.services.document_ir.source_item_ledger import LEDGER_RECOVERED
from app.services.document_ir.table_placeholder import TableStructureReason
from app.services.renderer.docx_quality import validate_formula_report
from app.services.renderer.render_evidence_validation import ensure_renderer_integrity
from app.services.tables.evidence import ISSUE_CODES, read_table_evidence
from app.services.tables.models import canonical_sha256
from app.services.tables.quality import BINDING_VALIDATOR_VERSION, REVIEWABLE_VALUE_COLUMN_RULES

if TYPE_CHECKING:
    from app.services.renderer.block_evidence import BlockRenderEvidence
    from app.services.renderer.render_plan import RenderPlan


VERSION = "document-base-quality/v1"
SCOPE_VERSION = "scope/v1"
Reason = Literal["not_ready", "base_evidence_incomplete", "base_risk_unclassified", "base_checks_complete"]
Count = Annotated[int, Field(ge=0)]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class BaseQualityCounts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    count: Count = 0
    formula_count: Count = 0
    fallback_count: Count = 0
    image_count: Count = 0
    table_count: Count = 0
    blocker_count: Count = 0
    warning_count: Count = 0
    unknown_flag_count: Count = 0


class DegradedPageSummary(BaseModel):
    """第三批整页降级的公开摘要：页码、触发阶段与受控原因码，不含正文或源指针。"""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    page_number: Annotated[int, Field(ge=1)]
    trigger: Literal["validation", "render"]
    reason_codes: list[Literal["invalid_table_html", "invalid_table_merge", "empty_table_html",
                               "missing_image_asset", "invalid_image_asset", "render_failed"]]


class TableStructureReviewSummary(BaseModel):
    """本代已保留表格的人工复核定位，页码从一开始。"""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    source_pointer: Annotated[str, Field(max_length=160, pattern=r"^/(?:content_list/)?[0-9]+(?:/[0-9]+)?$")]
    page_number: Annotated[int, Field(ge=1)] | None
    reason: TableStructureReason
    preserved_as: Literal["native", "reference_image", "pdf_crop", "pdf_page", "editable_transcript", "missing_notice"]
    severity: Literal["warning", "blocker"] = "warning"
    manual_review_required: Literal[True] = True


class SourcePageCounts(BaseModel):
    """源 PDF 页统计；converted + degraded + filtered 等于总页数。"""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    source_page_count: Count
    converted_page_count: Count
    degraded_page_count: Count
    filtered_page_count: Count
    page_count_basis: Literal["mineru_layout", "content_blocks"]


class BaseQualityContribution(BaseModel):
    """有界安全摘要；任意正文、路径、配置及私有报告只能留在原 receipt。"""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal["document-base-quality/v1"] = VERSION
    scope_version: Literal["scope/v1"] = SCOPE_VERSION
    generation: Count
    evaluation_state: Literal["complete", "incomplete"] = "incomplete"
    quality_status: Literal["pending", "passed", "warning", "blocked"] = "pending"
    reason_code: Reason = "not_ready"
    report_sha256: Hash | None = None
    receipt_sha256: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")] | None = None
    counts: BaseQualityCounts = Field(default_factory=BaseQualityCounts)
    warning_codes: list[str] = Field(default_factory=list)
    # 只在确有降级页时序列化，未降级任务的持久形状与公开投影保持不变。
    degraded_pages: list[DegradedPageSummary] = Field(default_factory=list, exclude_if=lambda value: not value)
    # 旧结果没有统计时不序列化，不伪造页数。
    page_counts: SourcePageCounts | None = Field(default=None, exclude_if=lambda value: value is None)
    table_structure_reviews: list[TableStructureReviewSummary] = Field(
        default_factory=list, exclude_if=lambda value: not value)


def fresh_quality_summary(generation: int) -> dict:
    """仅 create/clone/合法 failed retry 调用；legacy 默认和普通换件不获得 fresh 身份。"""
    return {"checks_v1": {"document_base": BaseQualityContribution(generation=generation).model_dump(mode="json")}}


def _read_base_quality(value: Any, *, generation: int | None = None) -> BaseQualityContribution | None:
    """持久槽必须显式声明身份，再由唯一模型校验完整结构；不借默认值追认 fresh。"""
    if not isinstance(value, dict) or not {"schema_version", "scope_version", "generation"} <= value.keys():
        return None
    try:
        contribution = BaseQualityContribution.model_validate(value)
    except ValidationError:
        return None
    return contribution if generation is None or contribution.generation == generation else None


def current_base(job: Any) -> BaseQualityContribution | None:
    """非法贡献结构沿原 owner 受控拒绝，不抢抛属性错误或误认 legacy。"""
    from app.domains.document_jobs.quality_state import _checks
    return _read_base_quality(_checks(job.quality_summary).get("document_base"), generation=job.retry_count)


def unknown_base_status(value: Any, *, generation: int | None = None) -> str | None:
    """未知身份或完整结构非法均保持未完成；保留 blocker，不授予 passed 资格。"""
    if _read_base_quality(value, generation=generation) is not None:
        return None
    return "blocked" if isinstance(value, dict) and value.get("quality_status") == "blocked" else "pending"


def project_base_quality(value: Any, *, generation: int | None = None) -> dict:
    """详情与有效状态共用同一完整校验，不公开私有键、路径或自由风险字符串。"""
    contribution = _read_base_quality(value, generation=generation)
    if contribution is None:
        return {"quality_status": "blocked" if isinstance(value, dict) and value.get("quality_status") == "blocked" else "pending",
                "evaluation_state": "incomplete"}
    public = contribution.model_dump(mode="json")
    recovery_codes = {review.reason for review in contribution.table_structure_reviews}
    notice_codes = {
        "table_missing_source_notice",
        "table_editable_transcript_fallback",
        "image_missing_source_notice",
    }
    public["warning_codes"] = [code for code in contribution.warning_codes
        if code in ISSUE_CODES or code in {"formula_text_fallback", LEDGER_RECOVERED}
        or code in recovery_codes or code in notice_codes]
    return public


def _verified_layout_hints(plan: RenderPlan, trace: BlockRenderEvidence, table_blocks: set[str]) -> set[str]:
    """以已认证的 Word 处置结果对账源几何与表格条件提示。"""
    records = {(item.block_id, item.decision_id): item for item in trace.block_render_map}
    hints: set[str] = set()
    table_contexts: dict[str, list[bool]] = defaultdict(list)
    for decision in plan.decisions:
        block_id = decision.block_id
        record = records.get((block_id, decision.decision_id))
        paragraphs = [
            target for target in record.targets
            if target.part == "word/document.xml" and target.element_kind == "paragraph" and target.role == "body"
        ] if record is not None and record.disposition == "rendered" else []
        # 首节的计划可继承模板栏数，须使用目标在实际 Word 中的栏数。
        sections = paragraphs[0].actual.get("sections") if len(paragraphs) == 1 else None
        if (
            decision.mode == "decoration" and record is not None and not record.content_visible
            and record.disposition in {"rendered", "suppressed", "superseded"}
        ) or (
            decision.block_type == "heading" and isinstance(sections, list) and len(sections) == 1
            and isinstance(sections[0], dict) and sections[0].get("columns") == 1
            and any(policy.mode == "heading" for policy in decision.text_policies)
        ):
            hints.update((f"layout_two_column_candidate:{block_id}:left", f"layout_two_column_candidate:{block_id}:right"))

        # 条件段落由源表派生。只有同表的全部条件段落都已写入 Word，才确认绑定提示。
        owner_id, _, item_index = block_id.rpartition("_context_")
        if owner_id in table_blocks and item_index.isascii() and item_index.isdecimal():
            table_contexts[owner_id].append(
                len(paragraphs) == 1 and any(policy.mode == "table_context" for policy in decision.text_policies)
            )
    hints.update(f"layout_table_context_binding:{owner_id}" for owner_id, rendered in table_contexts.items()
                 if all(rendered))
    return hints


def derive_base_quality(job: Any) -> dict | None:
    """完成 CAS 只消费自己的本代 marker 和已选 receipt；实物认证由原执行器先完成。"""
    if current_base(job) is None:
        return None
    from app.domains.document_jobs.review import receipt_identity
    receipt = job.prepared_result
    if receipt is None or receipt.generation != job.retry_count or receipt.document_ir_file_id != job.document_ir_file_id:
        raise ValueError("基础质量完成必须绑定本代已选结果凭据。")
    metadata = receipt.file.metadata
    # 不截获 mandatory 损坏；沿原严格认证器失败，不能将 fatal 改写为 pending。
    ensure_renderer_integrity(metadata)
    complete = True
    blockers = warnings = 0
    codes: set[str] = set()
    source = metadata.get("source_integrity", {})
    table_structure_reviews = [
        TableStructureReviewSummary(source_pointer=item["source_pointer"],
            page_number=item["page_index"] + 1 if item["page_index"] is not None else None,
            reason=item["reason"], preserved_as=item["preserved_as"],
            severity="blocker" if item["preserved_as"] in {"missing_notice", "editable_transcript"} else "warning")
        for item in source.get("table_structure_reviews", ())
    ]
    codes.update(review.reason for review in table_structure_reviews)
    transcript_table_blocks = {
        item["block_id"]
        for item in source.get("table_structure_reviews", ())
        if item.get("block_id") and item.get("preserved_as") == "editable_transcript"
    }
    from app.services.document_ir.models import MissingAssetNotice
    missing_notices: list[MissingAssetNotice] = []
    try:
        missing_notices = [MissingAssetNotice.model_validate(item) for item in source.get("missing_asset_notices", ())]
    except (ValidationError, TypeError):
        complete = False
    for notice in missing_notices:
        # 存在无源图缺失提示或可编辑转录回退时强制累加 blocker，确保内部草稿可下载但正式发布恒为阻断。
        blockers += 1
        if notice.object_kind == "table":
            codes.add(
                "table_editable_transcript_fallback"
                if notice.block_id in transcript_table_blocks
                else "table_missing_source_notice"
            )
        else:
            codes.add("image_missing_source_notice")
    source_count = source.get("expected_source_block_count")
    if (type(source_count) is not int or source_count < 0 or source_count != source.get("ir_main_block_count")
            or source.get("source_block_count_delta") != 0
            or not isinstance(source.get("expected_source_type_counts"), dict)
            or source.get("expected_source_type_counts") != source.get("ir_source_type_counts")):
        complete = False
    # 渲染阶段整页降级（C3）不在验证报告中，单独计入 blocker；旧结果无此字段视为 0。
    render_degraded = source.get("render_degraded_page_count", 0)
    if type(render_degraded) is not int or render_degraded < 0:
        complete = False
    else:
        blockers += render_degraded
    try:
        degraded_pages = [DegradedPageSummary.model_validate(item) for item in source.get("degraded_pages", [])]
    except (ValidationError, TypeError):
        degraded_pages, complete = [], False
    try:
        page_counts = SourcePageCounts.model_validate(source["page_counts"]) if source.get("page_counts") is not None else None
    except (ValidationError, TypeError):
        page_counts, complete = None, False
    report_value = metadata.get("mineru_validation")
    try:
        source_report = MinerUValidationReport.model_validate(report_value)
    except ValidationError:
        source_report = None
    # v4 仅新增已对账的合并正文警告，沿用 v3 的库存和风险分级合同。
    if (source_report is None or source_report.validator_version not in {"mineru-artifact-validator/v3", "mineru-artifact-validator/v4"}
            or source_report.policy_version != DEFAULT_POLICY.version):
        complete = False
    else:
        if not source_report.can_convert or source_report.fatal_count:
            from app.services.document_ir.artifact_validator import MinerUArtifactValidationError
            raise MinerUArtifactValidationError(source_report)
        blockers += source_report.blocker_count
        warnings += source_report.warning_count
        if (not source_report.complete or source_report.details_truncated or source_report.omitted_issue_count
                or not re.fullmatch(r"[0-9a-f]{64}", source_report.package_sha256)
                or not re.fullmatch(r"[0-9a-f]{64}", source_report.content_list_sha256 or "")
                or source_report.effective_inventory != {"block_count": source_count,
                    "type_counts": source.get("expected_source_type_counts")}):
            complete = False
    mandatory = metadata.get("renderer_content_contract_version") == "renderer-content/v2"
    complete = complete and mandatory and metadata.get("render_trace_status") == "complete"
    from app.services.renderer.layout_plan import is_single_column_strategy
    from app.services.renderer.render_plan import read_render_plan
    from app.services.renderer.block_evidence import read_block_render_evidence
    plan = None
    trace = None
    try:
        plan = read_render_plan(metadata.get("render_plan"))
        trace = read_block_render_evidence(metadata.get("block_render_evidence"))
        complete = complete and (plan.schema_version == "render-plan/v2" and trace.schema_version == "block-render-evidence/v2"
            and trace.complete and trace.plan_sha256 == plan.plan_sha256
            and trace.input_ir_sha256 == plan.input_ir_sha256
            and "sha256:" + trace.docx_sha256 == receipt.file.checksum_sha256)
    except ValueError:
        complete = False
    docx = metadata.get("docx_quality", {})
    if (not docx or docx.get("analysis_error") or type(docx.get("paragraph_count")) is not int
            or type(docx.get("editable_content_available")) is not bool):
        complete = False
    formula = validate_formula_report(metadata["formula_report"]) if "formula_report" in metadata else None
    if formula is None or formula != metadata.get("formula_summary"):
        complete = False
    elif formula["fallback_count"]:
        codes.add("formula_text_fallback")
        warnings += formula["fallback_count"]
    image = metadata.get("image_layout_report")
    image_summary = metadata.get("image_layout_summary", {})
    if (not isinstance(image, dict) or image.get("schema_version") != "image-layout/v1"
            or image_summary.get("schema_version") != "image-layout/v1"):
        complete = False
    table = read_table_evidence(metadata["table_evidence"]) if "table_evidence" in metadata else None
    compared_layout_hints: set[str] = set()
    if table is None:
        complete = False
    else:
        complete = complete and table.coverage == "complete"
        blockers += table.counts.blocker_count
        warnings += table.counts.warning_count
        codes.update(flag.code for item in table.tables for flag in item.flags)
        if complete:
            # 只有本代已写入 Word 的回退表可核销该表自身的几何候选。
            retained_tables = {item["block_id"]: item["preserved_as"]
                               for item in source.get("table_structure_reviews", ()) if item.get("block_id")}
            for record in trace.block_render_map:
                preservation = retained_tables.get(record.block_id)
                if preservation is None or record.disposition != "rendered":
                    continue
                role = (
                    "table" if preservation == "native"
                    else "body" if preservation in {"missing_notice", "editable_transcript"}
                    else "image_fallback"
                )
                if any(target.role == role and target.part == "word/document.xml" for target in record.targets):
                    compared_layout_hints.update((
                        f"layout_bbox_missing:{record.block_id}",
                        f"layout_wide_table:{record.block_id}",
                        f"layout_two_column_candidate:{record.block_id}:left",
                        f"layout_two_column_candidate:{record.block_id}:right",
                    ))
            noticed_by_block = {notice.block_id: notice.object_kind for notice in missing_notices}
            for record in trace.block_render_map:
                kind = noticed_by_block.get(record.block_id)
                if kind is None or record.disposition != "rendered":
                    continue
                expected_role = "body" if kind == "table" else "image_fallback"
                if any(target.role == expected_role and target.part == "word/document.xml" for target in record.targets):
                    compared_layout_hints.update((
                        f"layout_bbox_missing:{record.block_id}",
                        f"layout_wide_table:{record.block_id}",
                        f"layout_two_column_candidate:{record.block_id}:left",
                        f"layout_two_column_candidate:{record.block_id}:right",
                    ))
            # 已逐格认证的修正片段可核销分栏提示。未决数值列若完整写入原生表，
            # 同片段的宽表分类仅作诊断，数值归属风险仍由活动警告保留。
            verified_value_table_blocks: set[str] = set()
            for item in table.tables:
                warning_fragments = set()
                if table.validator_version == BINDING_VALIDATOR_VERSION and item.render_state == "native":
                    active_warnings = {flag.identity for flag in item.flags
                                       if flag.producer == "table_validator" and flag.severity == "warning"}
                    warning_fragments = {
                        finding.evidence.fragment_id for finding in item.validation.findings
                        if finding.finding_id in active_warnings
                        and finding.evidence.rule_id in REVIEWABLE_VALUE_COLUMN_RULES
                    }
                for output in item.outputs:
                    for fragment in output.fragments:
                        if (item.render_state == "native" and fragment.source_rows == fragment.retained_source_rows
                                and (fragment.value_column_review_sha256 is not None
                                     or fragment.fragment_id in warning_fragments)):
                            verified_value_table_blocks.add(fragment.block_id)
                        if fragment.value_column_review_sha256 is not None:
                            block_id = fragment.block_id
                            compared_layout_hints.update((
                                f"layout_wide_table:{block_id}",
                                f"layout_two_column_candidate:{block_id}:left",
                                f"layout_two_column_candidate:{block_id}:right",
                            ))
                        elif (fragment.fragment_id in warning_fragments
                              and fragment.source_rows == fragment.retained_source_rows):
                            compared_layout_hints.add(f"layout_wide_table:{fragment.block_id}")
            if table.validator_version == BINDING_VALIDATOR_VERSION and verified_value_table_blocks:
                compared_layout_hints.update(_verified_layout_hints(plan, trace, verified_value_table_blocks))
    if complete and plan is not None and is_single_column_strategy(getattr(plan, "layout_strategy", None)):
        # 单栏重排策略不采纳源双栏，将源双栏候选提示按策略显式对账，避免正常单栏文档卡在 pending。
        compared_layout_hints.update(
            flag for flag in metadata.get("layout_quality_flags", [])
            if isinstance(flag, str) and flag.startswith("layout_two_column_candidate:")
        )
    if LEDGER_RECOVERED in metadata.get("layout_quality_flags", []):
        warnings += 1
        codes.add(LEDGER_RECOVERED)
        compared_layout_hints.add(LEDGER_RECOVERED)
    # 翻译期受控非阻断告警（如不可拆极端超限单元原文保留、表格上下文逐表回退）计入 warning，不归为未分类风险阻断评估。
    for controlled_warning in ("translation_oversized_item_preserved_source", "table_context_unavailable"):
        if controlled_warning in metadata.get("layout_quality_flags", []):
            warnings += 1
            codes.add(controlled_warning)
            compared_layout_hints.add(controlled_warning)
    # 自由 flags 没有受控分级，即使看起来像信息提示也不能据名称忽略。
    risk_flags = [*metadata.get("quality_flags", []),
                  *(flag for flag in metadata.get("layout_quality_flags", []) if flag not in compared_layout_hints)]
    unknown_count = sum(flag != "formula_text_fallback" for flag in risk_flags)
    complete = complete and not unknown_count
    status = "blocked" if blockers else "pending" if not complete else "warning" if warnings else "passed"
    counts = BaseQualityCounts(count=source_count if type(source_count) is int and source_count >= 0 else 0,
        formula_count=formula["formula_count"] if formula else 0, fallback_count=formula["fallback_count"] if formula else 0,
        image_count=metadata.get("expected_inline_shape_count", 0), table_count=table.counts.table_count if table else 0,
        blocker_count=blockers, warning_count=warnings, unknown_flag_count=unknown_count)
    return BaseQualityContribution(generation=job.retry_count, quality_status=status,
        evaluation_state="complete" if complete else "incomplete",
        reason_code="base_checks_complete" if complete else "base_risk_unclassified" if unknown_count else "base_evidence_incomplete",
        report_sha256=canonical_sha256(metadata), receipt_sha256=receipt_identity(job), counts=counts,
        warning_codes=sorted(codes), degraded_pages=degraded_pages, page_counts=page_counts,
        table_structure_reviews=table_structure_reviews).model_dump(mode="json")
