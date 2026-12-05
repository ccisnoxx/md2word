from __future__ import annotations

# app/domains/translation/document_ir_translator.py: 只翻译 DocumentIR 文本节点并保持结构字段稳定。

import hashlib
import re
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Literal, Protocol

from billiard.exceptions import SoftTimeLimitExceeded
from bs4 import BeautifulSoup
from bs4.element import NavigableString

from app.conversion.docx_rules.formula import scan_math_spans
from app.services.document_ir.integrity import DocumentIntegrityError
from app.services.document_ir.models import DocumentIR, DocumentIRBlock
from app.services.document_ir.source_item_ledger import (
    ANNOTATION_LEDGER_MISMATCH,
    LEDGER_RECOVERED,
    LIST_ITEM_LEDGER_MISMATCH,
    apply_target_digests,
    ledger_positions,
    validate_ledger_source_identity,
    validate_source_item_ledgers,
)
from app.services.document_ir.table_annotations import freeze_table_annotation_sources
from app.domains.translation.models import (
    TRANSLATION_ANNOTATION_FIELDS,
    TableTranslationContext,
    TermVersionSnapshot,
    TranslationPromptSnapshot,
    TranslationTermEntry,
    TranslationTermMatchTraceRecord,
    TranslationProviderRequest,
    TranslationProviderResult,
    TranslationTextItem,
    annotation_item_id,
    normalize_translation_source_term,
)
from app.domains.translation.provider import (
    TranslationProvider,
    TranslationProviderCallError,
    TranslationProviderResponseError,
)
from app.domains.translation.integrity import (
    TranslationIntegrityBinding,
    TranslationIntegrityEvidence,
    TranslationIntegrityError,
    TranslationIntegrityValidator,
    ValidatedTranslationBatch,
)
from app.domains.translation.item_splitter import (
    DEFAULT_MAX_CHUNKS_PER_ITEM,
    OVERSIZED_ITEM_PRESERVED_SOURCE_FLAG,
    ItemSplitPlan,
    OversizedItemPolicy,
    plan_item_split,
    reassemble_item_chunks,
)
from app.domains.translation.protected_tokens import EncodedTokenBatch, ProtectedTokenKind, encode
from app.domains.translation.table_context import (
    DEFAULT_MAX_TABLE_CONTEXT_TOTAL_CHARS,
    TABLE_CONTEXT_UNAVAILABLE_FLAG,
    TableContextBuildResult,
    TableContextBuilder,
    TableContextMappingError,
    TableContextMode,
    context_char_count,
)


_TRACE_CONTEXT_RADIUS = 40
_TRACE_CONTEXT_MAX_CHARS = 120
DEFAULT_MAX_ITEMS_PER_PROVIDER_REQUEST = 300
DEFAULT_MAX_CHARS_PER_PROVIDER_REQUEST = 8000
_FORMULA_BOUNDARY_ERROR = "translation_formula_boundary_unprotected"
_FORMULA_BOUNDARY_MESSAGE = "公式翻译保护边界无法完整闭合，已停止翻译。"


class TranslationCanceledError(RuntimeError):
    """任务在超长单单元分片翻译片间检测到取消，协作中止后续 Provider 调用。"""


class TranslationWorkerShutdownError(RuntimeError):
    """Worker 在翻译批次或分片片间检测到优雅停机，协作释放租约以便健康副本接管。"""

    def __init__(self, message: str, *, provider_called: bool = False) -> None:
        super().__init__(message)
        self.provider_called = provider_called


class TranslationLeaseLostError(RuntimeError):
    """翻译批次租约续租被拒绝或超过本地截止线，协作静默让出且严禁覆写新持有者状态。"""

    def __init__(self, message: str, *, provider_called: bool = False) -> None:
        super().__init__(message)
        self.provider_called = provider_called


class DocumentIRTranslationError(RuntimeError):
    """翻译失败的安全领域错误；保留专用机器码与脱敏证据。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "translation_provider_failed",
        evidence: TranslationIntegrityEvidence | None = None,
        formula_protection: dict[str, str | int] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.evidence = evidence
        self.formula_protection = formula_protection

    @classmethod
    def from_source_integrity(cls, error: DocumentIntegrityError) -> DocumentIRTranslationError:
        """将 IR 认证失败交给现有翻译失败收口，调用方以异常链保留结构化证据。"""
        flags = error.evidence["blocking_quality_flags"]
        return cls("翻译来源账本校验失败。", code=flags[0])


class TranslationCallRecorder(Protocol):
    """DocumentIR 翻译过程的审计回调端口。"""

    def record_success(
        self,
        request: TranslationProviderRequest,
        result: TranslationProviderResult,
        *,
        duration_ms: int,
        integrity: TranslationIntegrityEvidence | None = None,
    ) -> None: ...

    def record_failure(
        self,
        request: TranslationProviderRequest,
        result: TranslationProviderResult | None,
        *,
        error: Exception,
        duration_ms: int,
        integrity: TranslationIntegrityEvidence | None = None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class DocumentIRTranslationTarget:
    """DocumentIR 内一个可翻译文本节点的位置。"""

    item_id: str
    block_id: str
    field: Literal["text", "list_items", "html", "captions", "footnotes"]
    index: int | None = None
    page_number: int | None = None
    order: int = 0


@dataclass(frozen=True, slots=True)
class DocumentIRTranslationBatchPlan:
    """一次 provider batch task 的确定性输入边界。"""

    batch_id: str
    item_ids: tuple[str, ...]
    page_start: int | None
    page_end: int | None
    item_count: int
    char_count: int
    split_level: int = 0
    parent_batch_id: str | None = None


@dataclass(frozen=True, slots=True)
class _TermMatch:
    entry: TranslationTermEntry
    item_id: str
    item_index: int
    match_start: int
    match_end: int
    context_snippet: str = field(repr=False)
    term_index: int

    @property
    def matched_length(self) -> int:
        return self.match_end - self.match_start


@dataclass(frozen=True, slots=True)
class PreparedTranslationRequest:
    """单次调用的原文、真实请求与内存 ledger；不得把该载体落盘或发给 Provider。"""

    source_items: tuple[TranslationTextItem, ...] = field(repr=False)
    request: TranslationProviderRequest = field(repr=False)
    encoded_batch: EncodedTokenBatch = field(repr=False)
    table_context_summary: dict | None = None


@dataclass(frozen=True, slots=True)
class SingleItemChunkExecutionResult:
    """单个超长逻辑单元经内部安全分片（或受控原文保留）执行后的统一汇总结果。"""

    validated: ValidatedTranslationBatch
    result: TranslationProviderResult
    chunk_count: int
    preserved_source_item_ids: tuple[str, ...] = ()
    table_context_summary: dict | None = None


def _call_recorder(
    recorder: TranslationCallRecorder,
    method_name: str,
    *args,
    chunk_execution: dict | None = None,
    table_context_summary: dict | None = None,
    **kwargs,
) -> None:
    """仅在携带新元数据时透传可选关键字，保持历史精简 mock recorder 零破坏。"""
    if chunk_execution is not None:
        kwargs["chunk_execution"] = chunk_execution
    if table_context_summary is not None:
        kwargs["table_context_summary"] = table_context_summary
    getattr(recorder, method_name)(*args, **kwargs)


class DocumentIRTranslationService:
    """翻译 DocumentIR 文本；可选只读表格上下文不参与结构或内容回填。"""

    def __init__(
        self,
        provider: TranslationProvider,
        *,
        max_items_per_request: int = DEFAULT_MAX_ITEMS_PER_PROVIDER_REQUEST,
        max_chars_per_request: int = DEFAULT_MAX_CHARS_PER_PROVIDER_REQUEST,
        table_context_enabled: bool | None = None,
        table_context_mode: TableContextMode | None = None,
        max_table_context_chars: int = DEFAULT_MAX_TABLE_CONTEXT_TOTAL_CHARS,
        oversized_item_policy: OversizedItemPolicy = "split_or_preserve",
        max_chunks_per_item: int = DEFAULT_MAX_CHUNKS_PER_ITEM,
    ) -> None:
        self.provider = provider
        self.validator = TranslationIntegrityValidator()
        self.max_items_per_request = max(1, int(max_items_per_request))
        self.max_chars_per_request = max(1, int(max_chars_per_request))
        if table_context_mode is not None:
            self.table_context_mode: TableContextMode = table_context_mode
        elif table_context_enabled is not None:
            self.table_context_mode = "best_effort" if table_context_enabled else "off"
        else:
            self.table_context_mode = "off"
        self.max_table_context_chars = max(1024, int(max_table_context_chars))
        self.oversized_item_policy: OversizedItemPolicy = oversized_item_policy
        self.max_chunks_per_item = max(2, int(max_chunks_per_item))

    @property
    def table_context_enabled(self) -> bool:
        return self.table_context_mode != "off"

    @table_context_enabled.setter
    def table_context_enabled(self, value: bool) -> None:
        self.table_context_mode = "best_effort" if value else "off"

    def plan_single_item_split(
        self,
        item: TranslationTextItem,
        *,
        max_chars: int,
        force_chunk_limit: int | None = None,
    ) -> ItemSplitPlan:
        """为单条超限（或截断缩片）逻辑单元生成分片计划；strict 不可拆时按预算超限失败关闭。"""
        encoded = encode((item,))
        self._validate_formula_protection((item,), encoded)
        effective_limit = max_chars if force_chunk_limit is None else min(max_chars, force_chunk_limit)
        split_plan = plan_item_split(
            item,
            max_encoded_chars=effective_limit,
            max_chunks=self.max_chunks_per_item,
            oversized_policy=self.oversized_item_policy,
            force_split=force_chunk_limit is not None,
        )
        if split_plan is None:
            code = "translation_request_budget_exceeded"
            evidence = self.validator.call_failure_evidence((item,), encoded, error_code=code)
            raise TranslationIntegrityError(code, replace(evidence, stage="budget"))
        return split_plan

    def needs_single_item_split(
        self,
        document_ir: DocumentIR,
        item: TranslationTextItem,
        *,
        max_chars: int,
    ) -> bool:
        """判断单条逻辑单元正文编码后是否超预算，需进入内部安全分片/原文保留路径。"""
        return len(encode((item,)).items[0].text) > max_chars

    def execute_single_item_chunked(
        self,
        document_ir: DocumentIR,
        item: TranslationTextItem,
        *,
        term_version: TermVersionSnapshot | None,
        language_pair: str,
        prompt: TranslationPromptSnapshot | None,
        batch_id: str,
        attempt: int | None = None,
        split_level: int | None = None,
        parent_batch_id: str | None = None,
        page_start: int | None = None,
        page_end: int | None = None,
        max_chars_per_request: int | None = None,
        force_chunk_limit: int | None = None,
        call_recorder: TranslationCallRecorder | None = None,
        binding: TranslationIntegrityBinding | None = None,
        normalize_provider_error: bool = False,
        should_cancel: Callable[[], bool] | None = None,
        should_abort: Callable[[], bool] | None = None,
        check_lease: Callable[[bool], bool] | None = None,
    ) -> SingleItemChunkExecutionResult:
        """对单条超限逻辑单元执行内部安全分片翻译（或受控保留原文）并完成整项级完整性复核。"""
        max_chars = max_chars_per_request if max_chars_per_request is not None else self.max_chars_per_request
        split_plan = self.plan_single_item_split(item, max_chars=max_chars, force_chunk_limit=force_chunk_limit)
        if split_plan.mode == "preserved_source":
            validated = self.validator.validate_reassembled_item(item, item.text, response_items=())
            return SingleItemChunkExecutionResult(
                validated=validated,
                result=TranslationProviderResult(
                    items=(),
                    finish_reason="preserved_source",
                    usage={},
                    publication_provenance=None,
                ),
                chunk_count=0,
                preserved_source_item_ids=(item.id,),
            )

        chunk_limit = max_chars if force_chunk_limit is None else min(max_chars, force_chunk_limit)
        context_result = self._build_table_context_result(document_ir, (item,))
        raw_contexts = context_result.contexts
        full_encoded = encode((item,))
        full_matches = self._find_item_term_matches(
            item=item,
            item_index=0,
            term_version=term_version,
            language_pair=language_pair,
            encoded_batch=full_encoded,
        )
        restored_by_chunk_id: dict[str, str] = {}
        all_chunk_responses: list[TranslationTextItem] = []
        merged_usage: dict[str, int] = {}
        last_finish_reason: str | None = None
        last_response_id: str | None = None
        last_provider_trace_id: str | None = None
        total_content_length = 0
        consistent_provenance: dict | None = None
        provenance_initialized = False
        total_attached_contexts = 0
        total_truncated_contexts = 0
        total_item_budget_fallbacks = 0
        any_provider_called = False

        for chunk in split_plan.chunks:
            if should_cancel is not None and should_cancel():
                raise TranslationCanceledError("文档任务已取消，已于分片间协作中止翻译。")
            if should_abort is not None and should_abort():
                raise TranslationWorkerShutdownError(
                    "Worker 进入优雅停机，已于分片间协作中止翻译。",
                    provider_called=any_provider_called,
                )
            if check_lease is not None and not check_lease(False):
                raise TranslationLeaseLostError(
                    "翻译批次租约已失守，已于分片调用前协作中止翻译。",
                    provider_called=any_provider_called,
                )
            chunk_item = TranslationTextItem(id=chunk.chunk_id, text=chunk.text)
            chunk_encoded = self.validator.prepare((chunk_item,), max_chars=chunk_limit)
            self._validate_formula_protection((chunk_item,), chunk_encoded)
            chunk_contexts: tuple[TableTranslationContext, ...] = ()
            chunk_truncated = 0
            chunk_item_fallbacks = 0
            if item.id in raw_contexts:
                projected_ctx = replace(raw_contexts[item.id], item_id=chunk.chunk_id)
                candidate_contexts, chunk_truncated, chunk_item_fallbacks = TableContextBuilder().encode_and_select_with_metrics(
                    {chunk.chunk_id: projected_ctx},
                    chunk_encoded,
                    max_chars=chunk_limit,
                    best_effort=True,
                )
                context_cost = sum(context_char_count(ctx) for ctx in candidate_contexts)
                if sum(len(encoded_item.text) for encoded_item in chunk_encoded.items) + context_cost <= chunk_limit:
                    chunk_contexts = candidate_contexts
                    total_attached_contexts += len(chunk_contexts)
                    total_truncated_contexts += chunk_truncated
                else:
                    chunk_item_fallbacks += 1
                total_item_budget_fallbacks += chunk_item_fallbacks
            chunk_table_context_summary = (
                context_result.to_summary(
                    attached_item_count=len(chunk_contexts),
                    truncated_item_count=chunk_truncated,
                    item_budget_fallback_count=chunk_item_fallbacks,
                )
                if self.table_context_mode != "off"
                else None
            )
            chunk_matches = [
                match
                for match in full_matches
                if match.match_start < chunk.char_end and chunk.char_start < match.match_end
            ]
            matched_terms, term_traces = self._build_terms_and_traces(
                matches=chunk_matches,
                term_version=term_version,
                job_id=document_ir.metadata.job_id or "",
                batch_id=batch_id,
            )
            chunk_request = TranslationProviderRequest(
                language_pair=language_pair,
                source_language=self._source_language(language_pair),
                target_language=self._target_language(language_pair),
                items=chunk_encoded.items,
                prompt_id=prompt.id if prompt is not None else None,
                prompt_content_hash=prompt.content_hash if prompt is not None else None,
                system_prompt_markdown=prompt.markdown if prompt is not None else None,
                terms=matched_terms,
                term_traces=term_traces,
                batch_id=batch_id,
                attempt=attempt,
                split_level=split_level,
                parent_batch_id=parent_batch_id,
                page_start=page_start,
                page_end=page_end,
                table_contexts=chunk_contexts,
            )
            chunk_meta = chunk.chunk_execution_metadata() if split_plan.mode == "chunked" else None
            started_at = time.perf_counter()
            chunk_result: TranslationProviderResult | None = None
            try:
                try:
                    any_provider_called = True
                    chunk_result = self.provider.translate(chunk_request)
                except (TranslationProviderCallError, SoftTimeLimitExceeded):
                    raise
                except Exception as provider_exc:
                    if normalize_provider_error:
                        raise RuntimeError("翻译 Provider 调用失败。") from None
                    raise provider_exc
                chunk_validated = self.validator.validate((chunk_item,), chunk_encoded, chunk_result)
            except Exception as exc:
                duration_ms = int((time.perf_counter() - started_at) * 1000)
                code = (
                    "translation_batch_timeout"
                    if isinstance(exc, SoftTimeLimitExceeded)
                    else exc.code
                    if isinstance(exc, TranslationIntegrityError)
                    else (
                        "translation_provider_truncated"
                        if isinstance(exc, TranslationProviderResponseError) and exc.suspected_truncation
                        else "translation_provider_invalid_response"
                        if isinstance(exc, TranslationProviderResponseError)
                        else "translation_provider_failed"
                    )
                )
                evidence = exc.evidence if isinstance(exc, TranslationIntegrityError) else self.validator.call_failure_evidence(
                    (chunk_item,), chunk_encoded, error_code=code,
                )
                if binding is not None:
                    evidence = evidence.bind(binding)
                if call_recorder is not None:
                    _call_recorder(
                        call_recorder,
                        "record_failure",
                        chunk_request,
                        chunk_result,
                        error=exc,
                        duration_ms=duration_ms,
                        integrity=evidence,
                        chunk_execution=chunk_meta,
                        table_context_summary=chunk_table_context_summary,
                    )
                if normalize_provider_error:
                    raise
                raise DocumentIRTranslationError("翻译 Provider 调用或完整性校验失败。", code=code, evidence=evidence) from None
            duration_ms = int((time.perf_counter() - started_at) * 1000)
            chunk_integrity = chunk_validated.evidence.bind(binding) if binding is not None else chunk_validated.evidence
            if call_recorder is not None:
                _call_recorder(
                    call_recorder,
                    "record_success",
                    chunk_request,
                    chunk_result,
                    duration_ms=duration_ms,
                    integrity=chunk_integrity,
                    chunk_execution=chunk_meta,
                    table_context_summary=chunk_table_context_summary,
                )
            restored_by_chunk_id[chunk.chunk_id] = chunk_validated.replacements[chunk.chunk_id]
            all_chunk_responses.extend(chunk_result.items)
            for key, value in (chunk_result.usage or {}).items():
                if type(value) is int:
                    merged_usage[key] = merged_usage.get(key, 0) + value
            last_finish_reason = chunk_result.finish_reason
            last_response_id = chunk_result.response_id
            last_provider_trace_id = chunk_result.provider_trace_id
            if type(chunk_result.content_length) is int:
                total_content_length += chunk_result.content_length
            if not provenance_initialized:
                consistent_provenance = chunk_result.publication_provenance
                provenance_initialized = True
            elif consistent_provenance != chunk_result.publication_provenance:
                consistent_provenance = None
            # 单分片调用完成后强制同步续租并核验 owner，防止多片总耗时越过租约 TTL。
            if check_lease is not None and not check_lease(True):
                raise TranslationLeaseLostError(
                    "翻译批次租约已失守，已于分片调用后协作中止翻译。",
                    provider_called=True,
                )

        if split_plan.mode == "chunked":
            restored_text = reassemble_item_chunks(split_plan, restored_by_chunk_id)
        else:
            only_chunk = split_plan.chunks[0]
            restored_text = f"{only_chunk.leading_ws}{restored_by_chunk_id[only_chunk.chunk_id]}{only_chunk.trailing_ws}"
        validated = self.validator.validate_reassembled_item(
            item,
            restored_text,
            response_items=tuple(all_chunk_responses),
        )
        aggregated_result = TranslationProviderResult(
            items=tuple(all_chunk_responses),
            finish_reason=last_finish_reason,
            usage=merged_usage,
            response_id=last_response_id,
            provider_trace_id=last_provider_trace_id,
            content_length=total_content_length or None,
            content_sha256=None,
            publication_provenance=consistent_provenance,
        )
        batch_table_context_summary = (
            context_result.to_summary(
                attached_item_count=total_attached_contexts,
                truncated_item_count=total_truncated_contexts,
                item_budget_fallback_count=total_item_budget_fallbacks,
            )
            if self.table_context_mode != "off"
            else None
        )
        return SingleItemChunkExecutionResult(
            validated=validated,
            result=aggregated_result,
            chunk_count=len(split_plan.chunks),
            preserved_source_item_ids=(),
            table_context_summary=batch_table_context_summary,
        )

    def translate(
        self,
        document_ir: DocumentIR,
        *,
        term_version: TermVersionSnapshot | None,
        language_pair: str = "en2zh",
        prompt: TranslationPromptSnapshot | None = None,
        call_recorder: TranslationCallRecorder | None = None,
        max_pages_per_batch: int | None = None,
    ) -> DocumentIR:
        """返回翻译后的 DocumentIR 副本；blocks/assets 数量和顺序保持不变。"""

        source = document_ir
        translated = document_ir.model_copy(deep=True)
        if translated.metadata.translation_item_scope is None:
            translated.metadata.translation_item_scope = "annotations-v1"
            freeze_table_annotation_sources(translated)
            # 同步翻译也固定抽取范围，且不会改写输入对象。
            document_ir = translated
        try:
            targets, items, batches = self.build_translation_plan(
                document_ir,
                max_pages_per_batch=max_pages_per_batch or max(1, len(document_ir.pages)),
                max_chars_per_batch=self.max_chars_per_request,
                batch_id_prefix="document_ir_provider_request",
            )
        except TranslationIntegrityError as exc:
            raise DocumentIRTranslationError(str(exc), code=exc.code, evidence=exc.evidence) from None
        if not items:
            return translated
        items_by_id = {item.id: item for item in items}
        replacements: dict[str, str] = {}
        preserved_source_ids: list[str] = []
        has_table_context_fallback = False
        for batch in batches:
            batch_items = [items_by_id[item_id] for item_id in batch.item_ids]
            if len(batch_items) == 1 and self.needs_single_item_split(
                document_ir,
                batch_items[0],
                max_chars=self.max_chars_per_request,
            ):
                try:
                    outcome = self.execute_single_item_chunked(
                        document_ir,
                        batch_items[0],
                        term_version=term_version,
                        language_pair=language_pair,
                        prompt=prompt,
                        batch_id=batch.batch_id,
                        page_start=batch.page_start,
                        page_end=batch.page_end,
                        max_chars_per_request=self.max_chars_per_request,
                        call_recorder=call_recorder,
                    )
                except TranslationIntegrityError as exc:
                    raise DocumentIRTranslationError(str(exc), code=exc.code, evidence=exc.evidence) from None
                replacements.update(outcome.validated.replacements)
                preserved_source_ids.extend(outcome.preserved_source_item_ids)
                if outcome.table_context_summary and (
                    outcome.table_context_summary.get("context_tables_fallback", 0) > 0
                    or bool(outcome.table_context_summary.get("fallback_reason_counts"))
                ):
                    has_table_context_fallback = True
                continue
            prepared = self.build_provider_request(
                document_ir, batch_items,
                term_version=term_version, language_pair=language_pair, prompt=prompt,
                batch_id=batch.batch_id, page_start=batch.page_start, page_end=batch.page_end,
            )
            if prepared.table_context_summary and (
                prepared.table_context_summary.get("context_tables_fallback", 0) > 0
                or bool(prepared.table_context_summary.get("fallback_reason_counts"))
            ):
                has_table_context_fallback = True
            request = prepared.request
            started_at = time.perf_counter()
            result: TranslationProviderResult | None = None
            try:
                result = self.provider.translate(request)
                validated = self.validator.validate(prepared.source_items, prepared.encoded_batch, result)
            except Exception as exc:
                duration_ms = int((time.perf_counter() - started_at) * 1000)
                code = exc.code if isinstance(exc, TranslationIntegrityError) else (
                    "translation_provider_truncated" if isinstance(exc, TranslationProviderResponseError) and exc.suspected_truncation else
                    "translation_provider_invalid_response" if isinstance(exc, TranslationProviderResponseError) else "translation_provider_failed"
                )
                evidence = exc.evidence if isinstance(exc, TranslationIntegrityError) else self.validator.call_failure_evidence(
                    prepared.source_items, prepared.encoded_batch, error_code=code,
                )
                if call_recorder is not None:
                    _call_recorder(
                        call_recorder,
                        "record_failure",
                        request,
                        result,
                        error=exc,
                        duration_ms=duration_ms,
                        integrity=evidence,
                        table_context_summary=prepared.table_context_summary,
                    )
                raise DocumentIRTranslationError("翻译 Provider 调用或完整性校验失败。", code=code, evidence=evidence) from None
            duration_ms = int((time.perf_counter() - started_at) * 1000)
            if call_recorder is not None:
                _call_recorder(
                    call_recorder,
                    "record_success",
                    request,
                    result,
                    duration_ms=duration_ms,
                    integrity=validated.evidence,
                    table_context_summary=prepared.table_context_summary,
                )
            replacements.update(validated.replacements)
        self.apply_replacements(translated, targets, replacements)
        self.confirm_ledger_result(source, translated, replacements)
        if preserved_source_ids and OVERSIZED_ITEM_PRESERVED_SOURCE_FLAG not in translated.quality_flags:
            translated.quality_flags.append(OVERSIZED_ITEM_PRESERVED_SOURCE_FLAG)
        if has_table_context_fallback and TABLE_CONTEXT_UNAVAILABLE_FLAG not in translated.quality_flags:
            translated.quality_flags.append(TABLE_CONTEXT_UNAVAILABLE_FLAG)
        translated.metadata.document_language = self._target_document_language(language_pair)
        return translated

    def build_translation_plan(
        self,
        document_ir: DocumentIR,
        *,
        max_pages_per_batch: int,
        max_chars_per_batch: int,
        batch_id_prefix: str,
    ) -> tuple[
        list[DocumentIRTranslationTarget],
        list[TranslationTextItem],
        list[DocumentIRTranslationBatchPlan],
    ]:
        """按页数、实际编码字符和 item 数生成确定性计划；char_count 仍表示源文。"""

        targets, items = self.extract_translation_items(document_ir)
        if document_ir.metadata.source_item_ledger_scope is not None:
            try:
                self._verified_ledger_targets(document_ir, targets)
            except DocumentIntegrityError as error:
                raise DocumentIRTranslationError.from_source_integrity(error) from error
        if not items:
            return targets, items, []
        targets_by_id = {target.item_id: target for target in targets}
        context_result = self._build_table_context_result(document_ir, tuple(items))
        batches: list[DocumentIRTranslationBatchPlan] = []
        current: list[TranslationTextItem] = []
        current_chars = 0
        current_page_start: int | None = None
        current_page_end: int | None = None
        max_pages = max(1, int(max_pages_per_batch))
        max_chars = max(1, int(max_chars_per_batch))

        def flush() -> None:
            nonlocal current, current_chars, current_page_start, current_page_end
            if not current:
                return
            batch_index = len(batches) + 1
            batches.append(
                DocumentIRTranslationBatchPlan(
                    batch_id=f"{batch_id_prefix}_{batch_index:04d}",
                    item_ids=tuple(item.id for item in current),
                    page_start=current_page_start,
                    page_end=current_page_end,
                    item_count=len(current),
                    char_count=current_chars,
                )
            )
            current = []
            current_chars = 0
            current_page_start = None
            current_page_end = None

        for item in items:
            target = targets_by_id[item.id]
            item_chars = len(item.text)
            item_page = target.page_number
            standalone_oversized = False
            try:
                self._prepare_request_content((item,), context_result, max_chars=max_chars)
            except TranslationIntegrityError as exc:
                if exc.code != "translation_request_budget_exceeded":
                    raise
                # 仅当正文自身编码后超预算时才走超长单元安全分片；strict 表上下文超预算保持原样失败关闭。
                if len(encode((item,)).items[0].text) <= max_chars:
                    raise
                self.plan_single_item_split(item, max_chars=max_chars)
                standalone_oversized = True
            if standalone_oversized:
                flush()
                current.append(item)
                current_chars = item_chars
                current_page_start = item_page
                current_page_end = item_page
                flush()
                continue
            next_page_start = current_page_start
            next_page_end = current_page_end
            if item_page is not None:
                next_page_start = item_page if next_page_start is None else min(next_page_start, item_page)
                next_page_end = item_page if next_page_end is None else max(next_page_end, item_page)
            exceeds_pages = (
                bool(current)
                and next_page_start is not None
                and next_page_end is not None
                and next_page_end - next_page_start + 1 > max_pages
            )
            exceeds_chars = False
            if current:
                try:
                    self._prepare_request_content(tuple([*current, item]), context_result, max_chars=max_chars)
                except TranslationIntegrityError as exc:
                    if exc.code != "translation_request_budget_exceeded":
                        raise
                    exceeds_chars = True
            exceeds_items = bool(current) and len(current) >= self.max_items_per_request
            if exceeds_pages or exceeds_chars or exceeds_items:
                flush()
                next_page_start = item_page
                next_page_end = item_page
            current.append(item)
            current_chars += item_chars
            current_page_start = next_page_start
            current_page_end = next_page_end
        flush()
        return targets, items, batches

    def build_provider_request(
        self,
        document_ir: DocumentIR,
        items: list[TranslationTextItem],
        *,
        term_version: TermVersionSnapshot | None,
        language_pair: str,
        prompt: TranslationPromptSnapshot | None = None,
        batch_id: str,
        attempt: int | None = None,
        split_level: int | None = None,
        parent_batch_id: str | None = None,
        page_start: int | None = None,
        page_end: int | None = None,
        max_chars_per_request: int | None = None,
    ) -> PreparedTranslationRequest:
        source_items = tuple(items)
        context_result = self._build_table_context_result(document_ir, source_items)
        encoded, contexts, table_context_summary = self._prepare_request_content(
            source_items,
            context_result,
            max_chars=max_chars_per_request if max_chars_per_request is not None else self.max_chars_per_request,
        )
        matched_terms, term_traces = self._match_request_terms(
            items=items,
            term_version=term_version,
            language_pair=language_pair,
            job_id=document_ir.metadata.job_id or "",
            batch_id=batch_id,
            encoded_batch=encoded,
        )
        request = TranslationProviderRequest(
            language_pair=language_pair,
            source_language=self._source_language(language_pair),
            target_language=self._target_language(language_pair),
            items=encoded.items,
            prompt_id=prompt.id if prompt is not None else None,
            prompt_content_hash=prompt.content_hash if prompt is not None else None,
            system_prompt_markdown=prompt.markdown if prompt is not None else None,
            terms=matched_terms,
            term_traces=term_traces,
            batch_id=batch_id,
            attempt=attempt,
            split_level=split_level,
            parent_batch_id=parent_batch_id,
            page_start=page_start,
            page_end=page_end,
            table_contexts=contexts,
        )
        return PreparedTranslationRequest(source_items, request, encoded, table_context_summary=table_context_summary)

    def _build_table_context_result(
        self, document_ir: DocumentIR, items: tuple[TranslationTextItem, ...],
    ) -> TableContextBuildResult:
        if self.table_context_mode == "off":
            return TableContextBuildResult(mode="off")
        try:
            return TableContextBuilder().build_with_metrics(
                document_ir,
                items,
                mode=self.table_context_mode,
                max_table_context_chars=self.max_table_context_chars,
            )
        except TableContextMappingError:
            raise DocumentIRTranslationError(
                "表格上下文无法与原始单元格可靠对应。", code="translation_table_context_unmapped",
            ) from None

    def _build_table_contexts(
        self, document_ir: DocumentIR, items: tuple[TranslationTextItem, ...],
    ) -> dict[str, TableTranslationContext]:
        return self._build_table_context_result(document_ir, items).contexts

    def _prepare_request_content(
        self,
        source_items: tuple[TranslationTextItem, ...],
        context_result: TableContextBuildResult | dict[str, TableTranslationContext],
        *,
        max_chars: int,
    ) -> tuple[EncodedTokenBatch, tuple[TableTranslationContext, ...], dict | None]:
        """计划和调用共享编码与预算，完整性证据始终只描述原正文集合。"""
        if isinstance(context_result, dict):
            context_result = TableContextBuildResult(mode=self.table_context_mode, contexts=context_result)
        encoded = self.validator.prepare(source_items, max_chars=max_chars)
        self._validate_formula_protection(source_items, encoded)
        raw_contexts = context_result.contexts
        best_effort = self.table_context_mode == "best_effort"
        if raw_contexts:
            contexts, truncated_count, item_budget_fallbacks = TableContextBuilder().encode_and_select_with_metrics(
                raw_contexts,
                encoded,
                max_chars=max_chars,
                best_effort=best_effort,
            )
        else:
            contexts, truncated_count, item_budget_fallbacks = (), 0, 0
        chars = sum(len(item.text) for item in encoded.items) + sum(context_char_count(context) for context in contexts)
        if chars > max_chars or (self.table_context_enabled and len(source_items) > self.max_items_per_request):
            code = "translation_request_budget_exceeded"
            evidence = self.validator.call_failure_evidence(source_items, encoded, error_code=code)
            raise TranslationIntegrityError(code, replace(evidence, stage="budget"))
        summary = (
            context_result.to_summary(
                attached_item_count=len(contexts),
                truncated_item_count=truncated_count,
                item_budget_fallback_count=item_budget_fallbacks,
            )
            if self.table_context_mode != "off"
            else None
        )
        return encoded, contexts, summary

    @staticmethod
    def _validate_formula_protection(
        source_items: tuple[TranslationTextItem, ...],
        encoded: EncodedTokenBatch,
    ) -> None:
        """共享数学边界必须由同次 Codec 的单个完整公式 Token 覆盖。"""

        formula_count = 0
        unprotected_count = 0
        for item in source_items:
            for span in scan_math_spans(item.text, standalone_footnote_markers=True):
                formula_count += 1
                if not any(
                    token.item_id == item.id
                    and token.kind == ProtectedTokenKind.FORMULA
                    and token.start <= span.start
                    and span.end <= token.end
                    for token in encoded.occurrences
                ):
                    unprotected_count += 1
        if unprotected_count:
            DocumentIRTranslationService._raise_formula_boundary_error(formula_count, unprotected_count)

    @staticmethod
    def _raise_formula_boundary_error(formula_count: int, unprotected_count: int) -> None:
        raise DocumentIRTranslationError(
            _FORMULA_BOUNDARY_MESSAGE,
            code=_FORMULA_BOUNDARY_ERROR,
            formula_protection={
                "code": _FORMULA_BOUNDARY_ERROR,
                "formula_count": formula_count,
                "unprotected_count": unprotected_count,
            },
        ) from None

    def _match_request_terms(
        self,
        *,
        items: list[TranslationTextItem],
        term_version: TermVersionSnapshot | None,
        language_pair: str,
        job_id: str,
        batch_id: str,
        encoded_batch: EncodedTokenBatch,
    ) -> tuple[tuple[TranslationTermEntry, ...], tuple[TranslationTermMatchTraceRecord, ...]]:
        if term_version is None:
            return (), ()
        matches: list[_TermMatch] = []
        for item_index, item in enumerate(items):
            matches.extend(
                self._find_item_term_matches(
                    item=item,
                    item_index=item_index,
                    term_version=term_version,
                    language_pair=language_pair,
                    encoded_batch=encoded_batch,
                )
            )
        return self._build_terms_and_traces(
            matches=matches,
            term_version=term_version,
            job_id=job_id,
            batch_id=batch_id,
        )

    def _find_item_term_matches(
        self,
        *,
        item: TranslationTextItem,
        item_index: int,
        term_version: TermVersionSnapshot | None,
        language_pair: str,
        encoded_batch: EncodedTokenBatch,
    ) -> list[_TermMatch]:
        if term_version is None:
            return []
        item_matches: list[_TermMatch] = []
        for term_index, entry in enumerate(term_version.entries):
            if entry.language_pair != language_pair or entry.status not in {"publishable", "active"}:
                continue
            pattern = self._build_term_pattern(entry)
            if pattern is None:
                continue
            for match in pattern.finditer(item.text):
                if any(
                    token.item_id == item.id and match.start() < token.end and token.start < match.end()
                    for token in encoded_batch.occurrences
                ):
                    continue
                item_matches.append(
                    _TermMatch(
                        entry=entry,
                        item_id=item.id,
                        item_index=item_index,
                        match_start=match.start(),
                        match_end=match.end(),
                        context_snippet=self._context_snippet(item.text, match.start(), match.end()),
                        term_index=term_index,
                    )
                )
        return self._select_non_overlapping_matches(item_matches)

    def _build_terms_and_traces(
        self,
        *,
        matches: list[_TermMatch],
        term_version: TermVersionSnapshot | None,
        job_id: str,
        batch_id: str,
    ) -> tuple[tuple[TranslationTermEntry, ...], tuple[TranslationTermMatchTraceRecord, ...]]:
        if not matches or term_version is None:
            return (), ()

        injected_matches = self._dedupe_injected_matches(matches)
        terms = tuple(match.entry for match in injected_matches)
        traces = tuple(
            self._build_trace_record(
                match=match,
                term_version=term_version,
                job_id=job_id,
                batch_id=batch_id,
                sequence=index,
            )
            for index, match in enumerate(injected_matches, start=1)
        )
        return terms, traces

    def _select_non_overlapping_matches(self, matches: list[_TermMatch]) -> list[_TermMatch]:
        selected: list[_TermMatch] = []
        selected_ranges: list[tuple[int, int]] = []
        for match in sorted(matches, key=self._match_rank):
            if any(match.match_start < end and start < match.match_end for start, end in selected_ranges):
                continue
            selected.append(match)
            selected_ranges.append((match.match_start, match.match_end))
        return selected

    def _dedupe_injected_matches(self, matches: list[_TermMatch]) -> list[_TermMatch]:
        injected: list[_TermMatch] = []
        seen_terms: set[tuple[str, str, str]] = set()
        for match in sorted(matches, key=self._match_rank):
            normalized_source_term = (
                match.entry.normalized_source_term
                or normalize_translation_source_term(match.entry.source_term)
            )
            term_key = (match.entry.set_id, match.entry.version, normalized_source_term)
            if term_key in seen_terms:
                continue
            seen_terms.add(term_key)
            injected.append(match)
        return injected

    def _build_trace_record(
        self,
        *,
        match: _TermMatch,
        term_version: TermVersionSnapshot,
        job_id: str,
        batch_id: str,
        sequence: int,
    ) -> TranslationTermMatchTraceRecord:
        trace_key = "|".join(
            [
                job_id,
                match.item_id,
                match.entry.set_id,
                term_version.version,
                match.entry.source_term,
                str(match.match_start),
                str(match.match_end),
                str(sequence),
            ]
        )
        trace_id = f"ttmt_{hashlib.sha256(trace_key.encode('utf-8')).hexdigest()[:16]}"
        return TranslationTermMatchTraceRecord(
            id=trace_id,
            job_id=job_id,
            segment_id=match.item_id,
            batch_id=batch_id,
            translation_term_set_id=match.entry.set_id,
            translation_term_version=term_version.version,
            source_term=match.entry.source_term,
            target_term=match.entry.target_term,
            match_start=match.match_start,
            match_end=match.match_end,
            context_snippet=match.context_snippet,
            injected_to_glossary=True,
        )

    @staticmethod
    def _build_term_pattern(entry: TranslationTermEntry) -> re.Pattern[str] | None:
        source_term = " ".join(entry.source_term.strip().split())
        if not source_term:
            return None
        escaped_parts = [re.escape(part) for part in source_term.split(" ")]
        flags = 0 if entry.case_sensitive else re.IGNORECASE
        return re.compile(r"\s+".join(escaped_parts), flags=flags)

    @staticmethod
    def _match_rank(match: _TermMatch) -> tuple[int, int, int, int, int, int]:
        return (
            -match.matched_length,
            -match.entry.priority,
            match.term_index,
            match.item_index,
            match.match_start,
            match.match_end,
        )

    @staticmethod
    def _context_snippet(text: str, match_start: int, match_end: int) -> str:
        snippet_start = max(0, match_start - _TRACE_CONTEXT_RADIUS)
        snippet_end = min(len(text), match_end + _TRACE_CONTEXT_RADIUS)
        snippet = text[snippet_start:snippet_end]
        if snippet_start > 0:
            snippet = "..." + snippet
        if snippet_end < len(text):
            snippet += "..."
        if len(snippet) > _TRACE_CONTEXT_MAX_CHARS:
            return snippet[: _TRACE_CONTEXT_MAX_CHARS - 3] + "..."
        return snippet

    @classmethod
    def extract_translation_items(
        cls,
        document_ir: DocumentIR,
    ) -> tuple[list[DocumentIRTranslationTarget], list[TranslationTextItem]]:
        """纯提取稳定单元；类调用与原实例调用共享同一排序及校验。"""
        targets: list[DocumentIRTranslationTarget] = []
        items: list[TranslationTextItem] = []
        include_annotations = document_ir.metadata.translation_item_scope == "annotations-v1"
        for block in sorted(document_ir.blocks, key=lambda item: item.order):
            if block.metadata.get("synthetic"):
                # 整页降级的提示与页面图像不是源文本：提示保持中文，不送翻译、不进复核单元。
                continue
            if not include_annotations or block.caption_text_alias_index is None:
                # 转换期已落为可编辑逐格转录的坏表不把 | 分隔原文送去翻译，避免破坏分隔结构；题注/附注仍正常翻译。
                if not (block.type == "table" and block.metadata.get("editable_table_transcript") is True):
                    cls._append_block_text(block, targets, items)
            cls._append_list_items(block, targets, items)
            cls._append_table_text_nodes(block, targets, items)
            if include_annotations and (
                block.type in {"image", "table"}
                or document_ir.metadata.source_item_ledger_scope is not None
            ):
                for annotation_field in TRANSLATION_ANNOTATION_FIELDS:
                    for index, value in enumerate(getattr(block, annotation_field)):
                        if not cls._has_text(value):
                            continue
                        item_id = annotation_item_id(block.id, annotation_field, index)
                        targets.append(DocumentIRTranslationTarget(
                            item_id=item_id, block_id=block.id, field=annotation_field, index=index,
                            page_number=cls._block_page_number(block), order=block.order,
                        ))
                        items.append(TranslationTextItem(id=item_id, text=value.strip()))
        return targets, items

    @classmethod
    def _append_block_text(
        cls,
        block: DocumentIRBlock,
        targets: list[DocumentIRTranslationTarget],
        items: list[TranslationTextItem],
    ) -> None:
        if block.type in {"formula", "list"} or not cls._has_text(block.text):
            return
        item_id = f"{block.id}.text"
        targets.append(
            DocumentIRTranslationTarget(
                item_id=item_id,
                block_id=block.id,
                field="text",
                page_number=cls._block_page_number(block),
                order=block.order,
            )
        )
        items.append(TranslationTextItem(id=item_id, text=block.text.strip()))

    @classmethod
    def _append_list_items(
        cls,
        block: DocumentIRBlock,
        targets: list[DocumentIRTranslationTarget],
        items: list[TranslationTextItem],
    ) -> None:
        if block.type != "list" or not block.list_items:
            return
        for index, item in enumerate(block.list_items):
            if not cls._has_text(item):
                continue
            item_id = f"{block.id}.list_items.{index:04d}"
            targets.append(
                DocumentIRTranslationTarget(
                    item_id=item_id,
                    block_id=block.id,
                    field="list_items",
                    index=index,
                    page_number=cls._block_page_number(block),
                    order=block.order,
                )
            )
            items.append(TranslationTextItem(id=item_id, text=item.strip()))

    @classmethod
    def _append_table_text_nodes(
        cls,
        block: DocumentIRBlock,
        targets: list[DocumentIRTranslationTarget],
        items: list[TranslationTextItem],
    ) -> None:
        if block.type != "table" or not block.html:
            return
        soup = BeautifulSoup(block.html, "html.parser")
        cls._validate_html_formula_boundaries(soup)
        text_index = 0
        for node in soup.find_all(string=True):
            text = str(node).strip()
            if not text:
                continue
            # 数学后代仍占用原索引，后续正文 ID 与旧回填位置保持一致。
            if node.find_parent("eq") is not None:
                text_index += 1
                continue
            item_id = f"{block.id}.html.{text_index:04d}"
            targets.append(
                DocumentIRTranslationTarget(
                    item_id=item_id,
                    block_id=block.id,
                    field="html",
                    index=text_index,
                    page_number=cls._block_page_number(block),
                    order=block.order,
                )
            )
            items.append(TranslationTextItem(id=item_id, text=text))
            text_index += 1

    @staticmethod
    def _validate_html_formula_boundaries(soup: BeautifulSoup) -> None:
        """仅投影同一单元格的 DOM 文字，拒绝跨节点且无数学子树归属的公式。"""

        groups: dict[int, list[NavigableString]] = {}
        for node in soup.find_all(string=True):
            cell = node.find_parent(["td", "th"])
            groups.setdefault(id(cell if cell is not None else soup), []).append(node)
        # HTML 上下标的数学语义会在纯文字投影中丢失；共享 scanner 在完整 DOM 串上认领。
        semantic_spans = [span for span in scan_math_spans(str(soup)) if span.boundary == "semantic"]
        formula_count = len(semantic_spans)
        unprotected_count = len(semantic_spans)
        for nodes in groups.values():
            text = "".join(str(node) for node in nodes)
            spans = scan_math_spans(text, standalone_footnote_markers=True)
            formula_count += len(spans)
            positions = []
            cursor = 0
            for node in nodes:
                end = cursor + len(str(node))
                positions.append((cursor, end, node))
                cursor = end
            for span in spans:
                owners = [node for start, end, node in positions if start < span.end and span.start < end]
                math_owner = owners[0].find_parent("eq")
                if math_owner is not None and all(node.find_parent("eq") is math_owner for node in owners):
                    continue
                if len(owners) != 1 or math_owner is not None:
                    unprotected_count += 1
        if unprotected_count:
            DocumentIRTranslationService._raise_formula_boundary_error(formula_count, unprotected_count)

    @staticmethod
    def _verified_ledger_targets(
        document_ir: DocumentIR,
        targets: list[DocumentIRTranslationTarget],
    ) -> tuple[tuple[str, str, int, str], ...]:
        """先核对源件，再把翻译计划中的 ID、位置及顺序与账本对齐。"""

        validate_source_item_ledgers(document_ir)
        expected = tuple((block_id, field, index, f"{block_id}.{field}.{index:04d}")
                         for block_id, field, index in ledger_positions(document_ir))
        selected = [target for target in targets if target.field in {"list_items", *TRANSLATION_ANNOTATION_FIELDS}]
        actual = tuple((target.block_id, target.field, target.index, target.item_id) for target in selected)
        if (actual != expected or document_ir.metadata.translation_items_applied
                or len({target.item_id for target in targets}) != len(targets)):
            list_mismatch = ([position for position in actual if position[1] == "list_items"]
                             != [position for position in expected if position[1] == "list_items"])
            code = LIST_ITEM_LEDGER_MISMATCH if list_mismatch else ANNOTATION_LEDGER_MISMATCH
            raise DocumentIntegrityError("翻译回填", {"blocking_quality_flags": [code]})
        return expected

    def apply_replacements(
        self,
        document_ir: DocumentIR,
        targets: list[DocumentIRTranslationTarget],
        replacements: dict[str, str],
    ) -> None:
        blocks_by_id = {block.id: block for block in document_ir.blocks}
        tracked_values: dict[tuple[str, str, int], str] = {}
        if document_ir.metadata.source_item_ledger_scope is not None:
            ledger_targets = self._verified_ledger_targets(document_ir, targets)
            for block_id, field, index, item_id in ledger_targets:
                value = replacements.get(item_id)
                if not isinstance(value, str) or not value.strip():
                    code = LIST_ITEM_LEDGER_MISMATCH if field == "list_items" else ANNOTATION_LEDGER_MISMATCH
                    raise DocumentIntegrityError("翻译回填", {"blocking_quality_flags": [code]})
                tracked_values[block_id, field, index] = value
            # 预期摘要只取自已获准的结果，实际写入值在回填后另行对账。
            apply_target_digests(document_ir, tracked_values)
        html_replacements: dict[str, dict[int, str]] = {}
        for target in targets:
            block = blocks_by_id[target.block_id]
            translated_text = replacements[target.item_id]
            if target.field == "text":
                block.text = translated_text
            elif target.field == "list_items" and block.list_items is not None and target.index is not None:
                block.list_items[target.index] = translated_text
            elif target.field == "html" and target.index is not None:
                html_replacements.setdefault(block.id, {})[target.index] = translated_text
            elif target.field in {"captions", "footnotes"} and target.index is not None:
                getattr(block, target.field)[target.index] = translated_text
                if target.field == "captions" and target.index == block.caption_text_alias_index:
                    block.text = translated_text

        for block_id, replacements_by_index in html_replacements.items():
            block = blocks_by_id[block_id]
            block.html = self._replace_html_text_nodes(block.html or "", replacements_by_index)
        if document_ir.metadata.translation_item_scope == "annotations-v1":
            document_ir.metadata.translation_items_applied = True
        self._confirm_ledger_values(document_ir, tracked_values)

    @staticmethod
    def _confirm_ledger_values(
        document_ir: DocumentIR, values: dict[tuple[str, str, int], str],
    ) -> None:
        """用已验证的译文恢复字段，再核对原有账本是否仍认证这些值。"""

        ledger_fields: dict[tuple[str, str], list[str]] = {}
        for (block_id, field, _index), value in values.items():
            ledger_fields.setdefault((block_id, field), []).append(value)
        blocks_by_id = {block.id: block for block in document_ir.blocks}
        recovered = False
        for (block_id, field), expected_values in ledger_fields.items():
            block = blocks_by_id.get(block_id)
            if block is None:
                code = LIST_ITEM_LEDGER_MISMATCH if field == "list_items" else ANNOTATION_LEDGER_MISMATCH
                raise DocumentIntegrityError("翻译回填", {"blocking_quality_flags": [code]})
            if getattr(block, field) != expected_values:
                setattr(block, field, expected_values)
                recovered = True
            if field == "captions" and (index := block.caption_text_alias_index) is not None:
                if type(index) is not int or not 0 <= index < len(expected_values):
                    raise DocumentIntegrityError("翻译回填", {"blocking_quality_flags": [ANNOTATION_LEDGER_MISMATCH]})
                if block.text != expected_values[index]:
                    block.text = expected_values[index]
                    recovered = True
        validate_source_item_ledgers(document_ir)
        if recovered and LEDGER_RECOVERED not in document_ir.quality_flags:
            document_ir.quality_flags.append(LEDGER_RECOVERED)

    @classmethod
    def confirm_ledger_result(
        cls, source: DocumentIR, target: DocumentIR, replacements: dict[str, str],
    ) -> None:
        """登记前重新以检验过的批次结果为准核对译文和冻结源身份。"""

        cls._confirm_ledger_values(target, {
            (block_id, field, index): replacements[f"{block_id}.{field}.{index:04d}"]
            for block_id, field, index in ledger_positions(source)
        })
        validate_ledger_source_identity(source, target)

    @staticmethod
    def _block_page_number(block: DocumentIRBlock) -> int | None:
        page_index = block.layout.page_index if block.layout is not None else block.page_index
        if page_index is None:
            return None
        return page_index + 1

    def _replace_html_text_nodes(self, html: str, replacements: dict[int, str]) -> str:
        soup = BeautifulSoup(html, "html.parser")
        text_index = 0
        for node in soup.find_all(string=True):
            text = str(node).strip()
            if not text:
                continue
            if text_index in replacements:
                node.replace_with(NavigableString(replacements[text_index]))
            text_index += 1
        return str(soup)

    @staticmethod
    def _has_text(value: str | None) -> bool:
        return bool(value and value.strip())

    @staticmethod
    def _source_language(language_pair: str) -> str:
        source, _, _target = language_pair.partition("2")
        return source or "en"

    @staticmethod
    def _target_language(language_pair: str) -> str:
        _source, separator, target = language_pair.partition("2")
        return target if separator and target else "zh"

    @staticmethod
    def _target_document_language(language_pair: str) -> str:
        target = DocumentIRTranslationService._target_language(language_pair)
        if target.lower().startswith("zh"):
            return "zh"
        if target.lower().startswith("en"):
            return "en"
        return target
