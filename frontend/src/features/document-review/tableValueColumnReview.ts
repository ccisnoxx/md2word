// 文件：frontend/src/features/document-review/tableValueColumnReview.ts
// 用途：表格值列人工核定（replay_table_value_columns）的强身份绑定、严格校验、去猜测原子 JSON 导入与后端原因码中文映射。
import type {
  DocumentQualityTableItemResponse,
  DocumentQualityTableValueCellBindingResponse,
  DocumentQualityTableValueFindingResponse,
  DocumentQualityTableValueFragmentBindingResponse,
  DocumentQualityUnresolvedValueColumnResponse,
  DocumentQualityValueColumnResponse,
  ManualTableValueColumnCorrectionRequest,
  ManualTableValueColumnReviewRequest,
  TableValueColumnTargetHeader,
  ValueColumnLabel,
} from "@/api/types";

export const TABLE_VALUE_TARGET_HEADERS: TableValueColumnTargetHeader[] = [
  "MIN",
  "TYP",
  "MAX",
  "NOM",
  "LOW",
  "HIGH",
];

const SHA256_HEX_RE = /^[0-9a-f]{64}$/;
const JSON_POINTER_RE = /^\/(?:content_list\/)?(?:0|[1-9][0-9]*)(?:\/(?:0|[1-9][0-9]*))?$/;

export type TableValueDraftContext = {
  sourcePdfSha256?: string;
  reportSha256?: string | null;
  generation?: number | null;
};

export type TableValueCorrectionDraft = {
  key: string;
  findingId: string;
  cellId: string | null;
  fragmentId: string;
  tableId: string;
  enabled: boolean;
  provenanceBound: boolean;
  sourceRowIndex: number;
  sourceCellIndex: number | null;
  contentSha256: string;
  rangeStart: number;
  rangeEnd: number;
  targetColumn: number;
  targetHeader: TableValueColumnTargetHeader;
  valueText: string;
  unitText: string | null;
  reasonCode: string | null;
  candidateColumns: DocumentQualityValueColumnResponse[];
};

export type TableValueFragmentReadOnlyReason = "multifragment_unsupported";

export type TableValueFragmentDraft = {
  fragmentId: string;
  tableId: string;
  pageIndex: number;
  sourceSpanCount: number;
  readOnlyReason: TableValueFragmentReadOnlyReason | null;
  provenanceBound: boolean;
  boundReportSha256: string | null;
  boundGeneration: number | null;
  sourcePdfSha256: string;
  contentListSha256: string;
  jsonPointer: string;
  rawHtmlSha256: string;
  corrections: TableValueCorrectionDraft[];
};

export type TableValueValidationResult = {
  valid: boolean;
  errors: string[];
  reviews: ManualTableValueColumnReviewRequest[];
};

export type ProvenanceImportResult = {
  ok: boolean;
  error?: string;
  appliedFragments: number;
  appliedCorrections: number;
};

export function normalizeHexSha256(value?: string | null): string {
  if (!value) {
    return "";
  }
  const trimmed = value.trim().toLowerCase();
  return trimmed.startsWith("sha256:") ? trimmed.slice(7) : trimmed;
}

export function mapValueColumnLabelToTargetHeader(label?: ValueColumnLabel | string | null): TableValueColumnTargetHeader {
  const upper = String(label || "").trim().toUpperCase();
  if (upper === "MIN" || upper === "最小") {
    return "MIN";
  }
  if (upper === "TYP" || upper === "典型") {
    return "TYP";
  }
  if (upper === "MAX" || upper === "最大") {
    return "MAX";
  }
  if (upper === "NOM") {
    return "NOM";
  }
  if (upper === "LOW") {
    return "LOW";
  }
  if (upper === "HIGH") {
    return "HIGH";
  }
  return "TYP";
}

function isNonNegativeInt(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

function isValidFragmentBinding(
  binding: DocumentQualityTableValueFragmentBindingResponse,
  tableId: string,
  expectedReportSha256: string,
  expectedGeneration: number | null,
): boolean {
  if (binding.table_id !== tableId || binding.schema_version !== "table-value-column-review/v1" || binding.normalizer_version !== "table-html/v1") {
    return false;
  }
  const bindingReportHash = normalizeHexSha256(binding.report_sha256);
  const rawHtmlHash = normalizeHexSha256(binding.raw_html_sha256);
  const contentListHash = normalizeHexSha256(binding.content_list_sha256);
  if (
    !SHA256_HEX_RE.test(bindingReportHash)
    || !SHA256_HEX_RE.test(rawHtmlHash)
    || !SHA256_HEX_RE.test(contentListHash)
    || !JSON_POINTER_RE.test(binding.json_pointer.trim())
    || !isNonNegativeInt(binding.page_index)
    || !isNonNegativeInt(binding.generation)
  ) {
    return false;
  }
  if (expectedReportSha256 && bindingReportHash !== expectedReportSha256) {
    return false;
  }
  if (expectedGeneration !== null && binding.generation !== expectedGeneration) {
    return false;
  }
  return true;
}

// 从 /quality/tables 合并疑似数值跨列发现、未解析项及同快照服务端身份绑定，按 fragment_id 分组构建初始核定草稿。
export function buildInitialFragmentDrafts(
  tables: DocumentQualityTableItemResponse[],
  contextOrPdfSha256: string | TableValueDraftContext = "",
): TableValueFragmentDraft[] {
  const context: TableValueDraftContext =
    typeof contextOrPdfSha256 === "string" ? { sourcePdfSha256: contextOrPdfSha256 } : contextOrPdfSha256;
  const fragmentMap = new Map<string, TableValueFragmentDraft>();
  const normalizedPdf = normalizeHexSha256(context.sourcePdfSha256);
  const expectedReportSha256 = normalizeHexSha256(context.reportSha256);
  const expectedGeneration = isNonNegativeInt(context.generation) ? context.generation : null;

  for (const table of tables) {
    const fragmentBindingMap = new Map<string, DocumentQualityTableValueFragmentBindingResponse>();
    const cellBindingMap = new Map<string, DocumentQualityTableValueCellBindingResponse>();

    for (const binding of table.value_column_review_bindings ?? []) {
      if (!isValidFragmentBinding(binding, table.table_id, expectedReportSha256, expectedGeneration)) {
        continue;
      }
      fragmentBindingMap.set(binding.fragment_id, binding);
      for (const cell of binding.cells) {
        cellBindingMap.set(`${binding.fragment_id}:${cell.finding_id}`, cell);
      }
    }

    const sourceSpanCount = table.source_spans?.length ?? 0;

    function ensureFragment(fragmentId: string, tableId: string, pageIndex: number | null): TableValueFragmentDraft {
      let existing = fragmentMap.get(fragmentId);
      if (!existing) {
        const binding = fragmentBindingMap.get(fragmentId);
        const boundPdf = binding ? normalizeHexSha256(binding.source_pdf_sha256) : "";
        // 跨页多片段逻辑表未提供服务端核定绑定时显式收敛为只读态，避免开放手填/导入后提交必然撞后端 unsupported_shape。
        const readOnlyReason: TableValueFragmentReadOnlyReason | null =
          !binding && sourceSpanCount > 1 ? "multifragment_unsupported" : null;
        existing = {
          fragmentId,
          tableId,
          pageIndex: binding ? binding.page_index : (pageIndex ?? 0),
          sourceSpanCount: Math.max(sourceSpanCount, 1),
          readOnlyReason,
          provenanceBound: Boolean(binding),
          boundReportSha256: binding ? normalizeHexSha256(binding.report_sha256) : (expectedReportSha256 || null),
          boundGeneration: binding ? binding.generation : expectedGeneration,
          sourcePdfSha256: boundPdf || normalizedPdf,
          contentListSha256: binding ? normalizeHexSha256(binding.content_list_sha256) : "",
          jsonPointer: binding ? binding.json_pointer.trim() : "",
          rawHtmlSha256: binding ? normalizeHexSha256(binding.raw_html_sha256) : "",
          corrections: [],
        };
        fragmentMap.set(fragmentId, existing);
      }
      return existing;
    }

    const unresolvedByFinding = new Map<string, DocumentQualityUnresolvedValueColumnResponse>();
    for (const item of table.unresolved_value_columns ?? []) {
      unresolvedByFinding.set(item.finding_id, item);
    }

    const handledFindingIds = new Set<string>();
    for (const finding of table.value_column_findings ?? []) {
      handledFindingIds.add(finding.finding_id);
      const unresolved = unresolvedByFinding.get(finding.finding_id);
      const fragment = ensureFragment(
        finding.fragment_id,
        table.table_id,
        finding.source_page_index ?? unresolved?.source_page_index ?? 0,
      );
      const firstCandidate = finding.columns[0];
      const cellBinding = fragment.provenanceBound
        ? cellBindingMap.get(`${finding.fragment_id}:${finding.finding_id}`)
        : undefined;
      const correction = createCorrectionFromFinding(table.table_id, finding, unresolved, firstCandidate, cellBinding);
      if (fragment.readOnlyReason !== null) {
        correction.enabled = false;
      }
      fragment.corrections.push(correction);
    }

    for (const unresolved of table.unresolved_value_columns ?? []) {
      if (handledFindingIds.has(unresolved.finding_id)) {
        continue;
      }
      const fragment = ensureFragment(unresolved.fragment_id, table.table_id, unresolved.source_page_index ?? 0);
      const cellBinding = fragment.provenanceBound
        ? cellBindingMap.get(`${unresolved.fragment_id}:${unresolved.finding_id}`)
        : undefined;
      const boundCellHash = cellBinding ? normalizeHexSha256(cellBinding.content_sha256) : "";
      const cellBound = Boolean(
        cellBinding
        && SHA256_HEX_RE.test(boundCellHash)
        && isNonNegativeInt(cellBinding.original_column_range[0])
        && isNonNegativeInt(cellBinding.original_column_range[1])
        && cellBinding.original_column_range[1] > cellBinding.original_column_range[0],
      );
      fragment.corrections.push({
        key: `${unresolved.fragment_id}:${unresolved.finding_id}`,
        findingId: unresolved.finding_id,
        cellId: cellBinding?.cell_id ?? null,
        fragmentId: unresolved.fragment_id,
        tableId: table.table_id,
        enabled: fragment.readOnlyReason === null,
        provenanceBound: cellBound,
        sourceRowIndex: cellBound && cellBinding ? cellBinding.source_row_index : unresolved.source_row_index,
        sourceCellIndex: cellBound && cellBinding ? cellBinding.source_cell_index : unresolved.source_cell_index,
        contentSha256: cellBound ? boundCellHash : "",
        rangeStart: cellBound && cellBinding ? cellBinding.original_column_range[0] : 0,
        rangeEnd: cellBound && cellBinding ? cellBinding.original_column_range[1] : 2,
        targetColumn: cellBound && cellBinding ? cellBinding.original_column_range[0] : 0,
        targetHeader: "TYP",
        valueText: "-",
        unitText: null,
        reasonCode: unresolved.reason_code,
        candidateColumns: [],
      });
    }
  }

  return Array.from(fragmentMap.values());
}

function createCorrectionFromFinding(
  tableId: string,
  finding: DocumentQualityTableValueFindingResponse,
  unresolved: DocumentQualityUnresolvedValueColumnResponse | undefined,
  defaultCandidate: DocumentQualityValueColumnResponse | undefined,
  cellBinding: DocumentQualityTableValueCellBindingResponse | undefined,
): TableValueCorrectionDraft {
  const boundCellHash = cellBinding ? normalizeHexSha256(cellBinding.content_sha256) : "";
  const cellBound = Boolean(
    cellBinding
    && SHA256_HEX_RE.test(boundCellHash)
    && isNonNegativeInt(cellBinding.original_column_range[0])
    && isNonNegativeInt(cellBinding.original_column_range[1])
    && cellBinding.original_column_range[1] > cellBinding.original_column_range[0],
  );
  const rangeStart = cellBound && cellBinding ? cellBinding.original_column_range[0] : finding.column;
  const rangeEnd = cellBound && cellBinding ? cellBinding.original_column_range[1] : finding.end_column;
  const defaultColumn = defaultCandidate?.column ?? rangeStart;
  return {
    key: `${finding.fragment_id}:${finding.finding_id}`,
    findingId: finding.finding_id,
    cellId: cellBinding?.cell_id ?? finding.cell_id,
    fragmentId: finding.fragment_id,
    tableId,
    enabled: true,
    provenanceBound: cellBound,
    sourceRowIndex: cellBound && cellBinding ? cellBinding.source_row_index : finding.source_row_index,
    sourceCellIndex: cellBound && cellBinding ? cellBinding.source_cell_index : (unresolved?.source_cell_index ?? null),
    contentSha256: cellBound ? boundCellHash : "",
    rangeStart,
    rangeEnd,
    targetColumn: defaultColumn >= rangeStart && defaultColumn < rangeEnd ? defaultColumn : rangeStart,
    targetHeader: mapValueColumnLabelToTargetHeader(defaultCandidate?.label),
    valueText: finding.value,
    unitText: finding.unit,
    reasonCode: unresolved?.reason_code ?? null,
    candidateColumns: finding.columns,
  };
}

// 严格按后端 table_value_column_review.py 规则校验并构造不含 pdf_binding 的合法载荷。
export function validateAndBuildTableValueReviews(
  fragments: TableValueFragmentDraft[],
  context: Pick<TableValueDraftContext, "reportSha256" | "generation"> = {},
): TableValueValidationResult {
  const errors: string[] = [];
  const reviews: ManualTableValueColumnReviewRequest[] = [];
  const seenPointers = new Set<string>();
  const expectedReportSha256 = normalizeHexSha256(context.reportSha256);
  const expectedGeneration = isNonNegativeInt(context.generation) ? context.generation : null;

  if (fragments.length > 0 && fragments.every((item) => item.readOnlyReason !== null)) {
    return {
      valid: false,
      errors: ["当前待核定问题均位于跨页多片段逻辑表，暂不支持自动重放核定，请在生成的 Word 中人工修改。"],
      reviews: [],
    };
  }

  for (const fragment of fragments) {
    const activeCorrections = fragment.corrections.filter((item) => item.enabled);
    if (fragment.readOnlyReason !== null) {
      if (activeCorrections.length) {
        errors.push(`片段 ${fragment.fragmentId}：属于跨页多片段逻辑表，当前不支持自动重放核定，请在生成的 Word 中人工修改。`);
      }
      continue;
    }
    if (!activeCorrections.length) {
      continue;
    }

    const prefix = `片段 ${fragment.fragmentId}`;
    if (
      expectedReportSha256
      && fragment.boundReportSha256
      && normalizeHexSha256(fragment.boundReportSha256) !== expectedReportSha256
    ) {
      errors.push(`${prefix}：绑定报告摘要已过期，请刷新工作台后重试。`);
    }
    if (
      expectedGeneration !== null
      && fragment.boundGeneration !== null
      && fragment.boundGeneration !== expectedGeneration
    ) {
      errors.push(`${prefix}：绑定任务代次已变化，请刷新工作台后重试。`);
    }

    const sourcePdfSha256 = normalizeHexSha256(fragment.sourcePdfSha256);
    const contentListSha256 = normalizeHexSha256(fragment.contentListSha256);
    const rawHtmlSha256 = normalizeHexSha256(fragment.rawHtmlSha256);
    const jsonPointer = fragment.jsonPointer.trim();

    if (!SHA256_HEX_RE.test(sourcePdfSha256)) {
      errors.push(`${prefix}：source_pdf_sha256 必须为 64 位小写十六进制哈希。`);
    }
    if (!SHA256_HEX_RE.test(contentListSha256)) {
      errors.push(`${prefix}：content_list_sha256 必须为 64 位小写十六进制哈希。`);
    }
    if (!SHA256_HEX_RE.test(rawHtmlSha256)) {
      errors.push(`${prefix}：raw_html_sha256 必须为 64 位小写十六进制哈希。`);
    }
    if (!JSON_POINTER_RE.test(jsonPointer)) {
      errors.push(`${prefix}：json_pointer 格式无效（示例：/0/0 或 /content_list/0/0）。`);
    } else if (seenPointers.has(jsonPointer)) {
      errors.push(`${prefix}：存在重复的 json_pointer（${jsonPointer}）。`);
    } else {
      seenPointers.add(jsonPointer);
    }
    if (!isNonNegativeInt(fragment.pageIndex)) {
      errors.push(`${prefix}：page_index 必须为非负整数。`);
    }

    const seenTargets = new Set<string>();
    const builtCorrections: ManualTableValueColumnCorrectionRequest[] = [];

    for (const item of activeCorrections) {
      const rowLabel = `${prefix} 第 ${item.sourceRowIndex + 1} 行`;
      if (!isNonNegativeInt(item.sourceRowIndex)) {
        errors.push(`${rowLabel}：source_row_index 必须为非负整数。`);
      }
      if (!isNonNegativeInt(item.sourceCellIndex)) {
        errors.push(`${rowLabel}：source_cell_index 必须为非负整数。`);
      } else {
        const targetKey = `${item.sourceRowIndex}:${item.sourceCellIndex}`;
        if (seenTargets.has(targetKey)) {
          errors.push(`${rowLabel}：同一源单元格 (${item.sourceRowIndex}, ${item.sourceCellIndex}) 不能重复核定。`);
        }
        seenTargets.add(targetKey);
      }

      const cellHash = normalizeHexSha256(item.contentSha256);
      if (!SHA256_HEX_RE.test(cellHash)) {
        errors.push(`${rowLabel}：content_sha256 必须为 64 位小写十六进制哈希。`);
      }

      if (!isNonNegativeInt(item.rangeStart) || !isNonNegativeInt(item.rangeEnd) || item.rangeEnd <= item.rangeStart) {
        errors.push(`${rowLabel}：original_column_range 必须满足 0 <= 起始列 < 结束列。`);
      } else if (!isNonNegativeInt(item.targetColumn) || item.targetColumn < item.rangeStart || item.targetColumn >= item.rangeEnd) {
        errors.push(`${rowLabel}：target_column (${item.targetColumn}) 必须落在原跨列左闭右开区间 [${item.rangeStart}, ${item.rangeEnd}) 内。`);
      }

      if (!TABLE_VALUE_TARGET_HEADERS.includes(item.targetHeader)) {
        errors.push(`${rowLabel}：target_header 必须为 MIN/TYP/MAX/NOM/LOW/HIGH 之一。`);
      }

      // 严禁输出 pdf_binding 字段（后端校验器对 pdf_binding 键存在即拒绝）。
      builtCorrections.push({
        source_row_index: item.sourceRowIndex,
        source_cell_index: item.sourceCellIndex ?? 0,
        content_sha256: cellHash,
        original_column_range: [item.rangeStart, item.rangeEnd],
        target_column: item.targetColumn,
        target_header: item.targetHeader,
      });
    }

    reviews.push({
      schema_version: "table-value-column-review/v1",
      source_pdf_sha256: sourcePdfSha256,
      content_list_sha256: contentListSha256,
      page_index: fragment.pageIndex,
      json_pointer: jsonPointer,
      raw_html_sha256: rawHtmlSha256,
      normalizer_version: "table-html/v1",
      corrections: builtCorrections,
    });
  }

  if (!reviews.length) {
    errors.push("请至少勾选并核定 1 条数值跨列记录。");
  }

  return {
    valid: errors.length === 0 && reviews.length > 0,
    errors,
    reviews,
  };
}

type StagedCorrectionPatch = {
  target: TableValueCorrectionDraft;
  sourceCellIndex?: number;
  contentSha256?: string;
  rangeStart?: number;
  rangeEnd?: number;
  targetColumn?: number;
  targetHeader?: TableValueColumnTargetHeader;
};

type StagedFragmentPatch = {
  target: TableValueFragmentDraft;
  sourcePdfSha256?: string;
  contentListSha256?: string;
  rawHtmlSha256?: string;
  jsonPointer?: string;
  pageIndex?: number;
  corrections: StagedCorrectionPatch[];
};

function rejectImport(error: string): ProvenanceImportResult {
  return { ok: false, error, appliedFragments: 0, appliedCorrections: 0 };
}

function resolveExpectedFreshness(
  fragments: TableValueFragmentDraft[],
  context: Pick<TableValueDraftContext, "reportSha256" | "generation">,
): { reportSha256: string; generation: number | null } {
  let reportSha256 = normalizeHexSha256(context.reportSha256);
  if (!reportSha256) {
    const distinctReports = new Set(
      fragments
        .map((item) => normalizeHexSha256(item.boundReportSha256))
        .filter((value) => SHA256_HEX_RE.test(value)),
    );
    if (distinctReports.size === 1) {
      reportSha256 = Array.from(distinctReports)[0];
    }
  }
  let generation = isNonNegativeInt(context.generation) ? context.generation : null;
  if (generation === null) {
    const distinctGenerations = new Set(
      fragments
        .map((item) => item.boundGeneration)
        .filter((value): value is number => isNonNegativeInt(value)),
    );
    if (distinctGenerations.size === 1) {
      generation = Array.from(distinctGenerations)[0];
    }
  }
  return { reportSha256, generation };
}

function checkFreshnessFields(
  record: Record<string, unknown>,
  expected: { reportSha256: string; generation: number | null },
  label: string,
): string | null {
  if ("report_sha256" in record && record.report_sha256 !== undefined && record.report_sha256 !== null) {
    if (typeof record.report_sha256 !== "string") {
      return `${label}的 report_sha256 格式无效，已拒绝导入。`;
    }
    const providedReport = normalizeHexSha256(record.report_sha256);
    if (!SHA256_HEX_RE.test(providedReport)) {
      return `${label}的 report_sha256 必须为 64 位小写十六进制哈希，已拒绝导入。`;
    }
    if (expected.reportSha256 && providedReport !== expected.reportSha256) {
      return `${label}对应的表格报告已过期或与当前报告不一致，请刷新后重新核定。`;
    }
  }
  if ("generation" in record && record.generation !== undefined && record.generation !== null) {
    if (!isNonNegativeInt(record.generation)) {
      return `${label}的 generation 必须为非负整数，已拒绝导入。`;
    }
    if (expected.generation !== null && record.generation !== expected.generation) {
      return `${label}对应的任务代次（第 ${record.generation + 1} 代）已过期，当前为第 ${expected.generation + 1} 代，已拒绝导入。`;
    }
  }
  return null;
}

// 解析 table-value-column-review/v1 JSON（单对象、数组或包装对象），采用强身份唯一匹配与两阶段原子校验，彻底禁止按页序或下标猜测。
export function applyProvenanceJsonToDrafts(
  rawJson: string,
  fragments: TableValueFragmentDraft[],
  context: Pick<TableValueDraftContext, "reportSha256" | "generation"> = {},
): ProvenanceImportResult {
  let parsed: unknown;
  try {
    parsed = JSON.parse(rawJson);
  } catch {
    return rejectImport("JSON 格式解析失败，请检查括号与引号。");
  }

  const expectedFreshness = resolveExpectedFreshness(fragments, context);
  let list: unknown[];

  if (Array.isArray(parsed)) {
    list = parsed;
  } else if (
    typeof parsed === "object"
    && parsed !== null
    && "table_value_column_reviews" in parsed
    && Array.isArray((parsed as Record<string, unknown>).table_value_column_reviews)
  ) {
    const wrapper = parsed as Record<string, unknown>;
    const freshnessErr = checkFreshnessFields(wrapper, expectedFreshness, "导入 JSON");
    if (freshnessErr) {
      return rejectImport(freshnessErr);
    }
    list = wrapper.table_value_column_reviews as unknown[];
  } else {
    list = [parsed];
  }

  if (!list.length) {
    return rejectImport("导入内容为空。");
  }

  const usedFragmentIds = new Set<string>();
  const stagedPlans: StagedFragmentPatch[] = [];

  for (let index = 0; index < list.length; index += 1) {
    const rawEntry = list[index];
    const entryLabel = `第 ${index + 1} 项导入记录`;
    if (!rawEntry || typeof rawEntry !== "object" || Array.isArray(rawEntry)) {
      return rejectImport(`${entryLabel}必须为 JSON 对象。`);
    }
    const entry = rawEntry as Record<string, unknown>;
    const freshnessErr = checkFreshnessFields(entry, expectedFreshness, entryLabel);
    if (freshnessErr) {
      return rejectImport(freshnessErr);
    }
    if ("schema_version" in entry && entry.schema_version !== undefined && entry.schema_version !== "table-value-column-review/v1") {
      return rejectImport(`${entryLabel}的 schema_version 不受支持，已拒绝导入。`);
    }
    if ("normalizer_version" in entry && entry.normalizer_version !== undefined && entry.normalizer_version !== "table-html/v1") {
      return rejectImport(`${entryLabel}的 normalizer_version 不受支持，已拒绝导入。`);
    }

    const rawCorrections = entry.corrections;
    if (rawCorrections !== undefined && !Array.isArray(rawCorrections)) {
      return rejectImport(`${entryLabel}的 corrections 必须为数组。`);
    }
    if (Array.isArray(rawCorrections)) {
      for (const correction of rawCorrections) {
        if (correction && typeof correction === "object" && "pdf_binding" in correction) {
          return rejectImport("人工核定不能提交自动出处（pdf_binding），已拒绝导入。");
        }
      }
    }

    const entryFragmentId = typeof entry.fragment_id === "string" ? entry.fragment_id.trim() : "";
    const entryPointer = typeof entry.json_pointer === "string" ? entry.json_pointer.trim() : "";
    if (entryPointer && !JSON_POINTER_RE.test(entryPointer)) {
      return rejectImport(`${entryLabel}的 json_pointer 格式无效，已拒绝导入。`);
    }

    let entryPageIndex: number | null = null;
    if ("page_index" in entry && entry.page_index !== undefined) {
      if (!isNonNegativeInt(entry.page_index)) {
        return rejectImport(`${entryLabel}的 page_index 必须为非负整数，已拒绝导入。`);
      }
      entryPageIndex = entry.page_index;
    }

    const entryPdfSha = typeof entry.source_pdf_sha256 === "string" ? normalizeHexSha256(entry.source_pdf_sha256) : "";
    const entryContentListSha = typeof entry.content_list_sha256 === "string" ? normalizeHexSha256(entry.content_list_sha256) : "";
    const entryRawHtmlSha = typeof entry.raw_html_sha256 === "string" ? normalizeHexSha256(entry.raw_html_sha256) : "";
    if (entryPdfSha && !SHA256_HEX_RE.test(entryPdfSha)) {
      return rejectImport(`${entryLabel}的 source_pdf_sha256 格式无效，已拒绝导入。`);
    }
    if (entryContentListSha && !SHA256_HEX_RE.test(entryContentListSha)) {
      return rejectImport(`${entryLabel}的 content_list_sha256 格式无效，已拒绝导入。`);
    }
    if (entryRawHtmlSha && !SHA256_HEX_RE.test(entryRawHtmlSha)) {
      return rejectImport(`${entryLabel}的 raw_html_sha256 格式无效，已拒绝导入。`);
    }

    // 严格按稳定身份唯一匹配：已绑定的 json_pointer 与显式 fragment_id 必须一致，禁止同页首项或数组下标猜测。
    let byFragmentId: TableValueFragmentDraft | null = null;
    if (entryFragmentId) {
      const matchedById = fragments.filter((item) => item.fragmentId === entryFragmentId);
      if (matchedById.length !== 1) {
        return rejectImport(`${entryLabel}的 fragment_id（${entryFragmentId}）未匹配到当前待核定表格片段，已拒绝导入。`);
      }
      byFragmentId = matchedById[0];
    }

    let byPointer: TableValueFragmentDraft | null = null;
    if (entryPointer) {
      const matchedByPointer = fragments.filter((item) => item.provenanceBound && item.jsonPointer === entryPointer);
      if (matchedByPointer.length > 1) {
        return rejectImport(`${entryLabel}的 json_pointer（${entryPointer}）命中多个片段，无法唯一确定目标表格，已拒绝导入。`);
      }
      if (matchedByPointer.length === 1) {
        byPointer = matchedByPointer[0];
      }
    }

    if (byFragmentId && byPointer && byFragmentId.fragmentId !== byPointer.fragmentId) {
      return rejectImport(
        `${entryLabel}的 fragment_id（${byFragmentId.fragmentId}）与 json_pointer（${entryPointer}）指向不同表格片段，已拒绝导入。`,
      );
    }

    const target = byPointer ?? byFragmentId;
    if (!target) {
      return rejectImport(
        `${entryLabel}无法唯一匹配当前待核定表格（请确认当前表格已具备服务端来源绑定，或提供与当前报告一致的显式 fragment_id），已拒绝导入。`,
      );
    }
    if (target.readOnlyReason !== null) {
      return rejectImport(
        `${entryLabel}指向跨页多片段逻辑表片段（${target.fragmentId}），当前不支持自动重放核定，请在生成的 Word 中人工修改，已拒绝导入。`,
      );
    }
    if (usedFragmentIds.has(target.fragmentId)) {
      return rejectImport(`导入 JSON 重复指向同一表格片段（${target.fragmentId}），已拒绝导入。`);
    }
    usedFragmentIds.add(target.fragmentId);

    // 核对已绑定或已填写的来源指纹，禁止用另一张表的指纹覆盖当前展示表。
    if (target.provenanceBound) {
      if (entryPointer && entryPointer !== target.jsonPointer) {
        return rejectImport(`${entryLabel}的 json_pointer（${entryPointer}）与目标片段绑定值（${target.jsonPointer}）不一致，已拒绝导入。`);
      }
      if (entryPageIndex !== null && entryPageIndex !== target.pageIndex) {
        return rejectImport(`${entryLabel}的 page_index 与目标片段不一致，已拒绝导入。`);
      }
      if (entryRawHtmlSha && entryRawHtmlSha !== normalizeHexSha256(target.rawHtmlSha256)) {
        return rejectImport(`${entryLabel}的 raw_html_sha256 与目标片段不一致，已拒绝导入。`);
      }
      if (entryContentListSha && entryContentListSha !== normalizeHexSha256(target.contentListSha256)) {
        return rejectImport(`${entryLabel}的 content_list_sha256 与目标片段不一致，已拒绝导入。`);
      }
      if (entryPdfSha && target.sourcePdfSha256 && entryPdfSha !== normalizeHexSha256(target.sourcePdfSha256)) {
        return rejectImport(`${entryLabel}的 source_pdf_sha256 与当前任务源 PDF 不一致，已拒绝导入。`);
      }
    } else {
      if (entryPageIndex !== null && entryPageIndex !== target.pageIndex) {
        return rejectImport(`${entryLabel}的 page_index 与目标片段不一致，已拒绝导入。`);
      }
      if (target.jsonPointer && entryPointer && entryPointer !== target.jsonPointer.trim()) {
        return rejectImport(`${entryLabel}的 json_pointer 与目标片段已有绑定不一致，已拒绝导入。`);
      }
      if (target.rawHtmlSha256 && entryRawHtmlSha && entryRawHtmlSha !== normalizeHexSha256(target.rawHtmlSha256)) {
        return rejectImport(`${entryLabel}的 raw_html_sha256 与目标片段已有绑定不一致，已拒绝导入。`);
      }
      if (target.contentListSha256 && entryContentListSha && entryContentListSha !== normalizeHexSha256(target.contentListSha256)) {
        return rejectImport(`${entryLabel}的 content_list_sha256 与目标片段已有绑定不一致，已拒绝导入。`);
      }
      if (target.sourcePdfSha256 && entryPdfSha && entryPdfSha !== normalizeHexSha256(target.sourcePdfSha256)) {
        return rejectImport(`${entryLabel}的 source_pdf_sha256 与当前任务源 PDF 不一致，已拒绝导入。`);
      }
    }

    const stagedCorrections: StagedCorrectionPatch[] = [];
    const seenCellKeys = new Set<string>();

    if (Array.isArray(rawCorrections)) {
      for (let corrIdx = 0; corrIdx < rawCorrections.length; corrIdx += 1) {
        const rawCorr = rawCorrections[corrIdx];
        const corrLabel = `${entryLabel}第 ${corrIdx + 1} 条单元格记录`;
        if (!rawCorr || typeof rawCorr !== "object" || Array.isArray(rawCorr)) {
          return rejectImport(`${corrLabel}必须为 JSON 对象。`);
        }
        const corr = rawCorr as Record<string, unknown>;
        const rowIndex = isNonNegativeInt(corr.source_row_index) ? corr.source_row_index : null;
        const cellIndex = isNonNegativeInt(corr.source_cell_index) ? corr.source_cell_index : null;
        if (rowIndex === null) {
          return rejectImport(`${corrLabel}缺少合法的 source_row_index，已拒绝导入。`);
        }
        if ("source_cell_index" in corr && corr.source_cell_index !== undefined && cellIndex === null) {
          return rejectImport(`${corrLabel}的 source_cell_index 必须为非负整数，已拒绝导入。`);
        }

        let candidates: TableValueCorrectionDraft[];
        if (cellIndex !== null) {
          candidates = target.corrections.filter(
            (item) => item.sourceRowIndex === rowIndex && item.sourceCellIndex === cellIndex,
          );
          if (!candidates.length) {
            candidates = target.corrections.filter(
              (item) => !item.provenanceBound && item.sourceRowIndex === rowIndex && item.sourceCellIndex === null,
            );
          }
        } else {
          candidates = target.corrections.filter((item) => item.sourceRowIndex === rowIndex);
        }

        if (candidates.length !== 1) {
          return rejectImport(
            `${corrLabel}（行 ${rowIndex}，格 ${cellIndex ?? "未指定"}）在目标片段 ${target.fragmentId} 中无法唯一匹配，已拒绝导入。`,
          );
        }
        const matched = candidates[0];
        if (seenCellKeys.has(matched.key)) {
          return rejectImport(`${corrLabel}重复指向同一单元格，已拒绝导入。`);
        }
        seenCellKeys.add(matched.key);

        const corrHash = typeof corr.content_sha256 === "string" ? normalizeHexSha256(corr.content_sha256) : "";
        if (corrHash && !SHA256_HEX_RE.test(corrHash)) {
          return rejectImport(`${corrLabel}的 content_sha256 格式无效，已拒绝导入。`);
        }
        if (matched.provenanceBound && corrHash && corrHash !== normalizeHexSha256(matched.contentSha256)) {
          return rejectImport(`${corrLabel}的 content_sha256 与目标单元格不一致，已拒绝导入。`);
        }
        if (!matched.provenanceBound && matched.contentSha256 && corrHash && corrHash !== normalizeHexSha256(matched.contentSha256)) {
          return rejectImport(`${corrLabel}的 content_sha256 与目标单元格已有绑定不一致，已拒绝导入。`);
        }

        let providedRange: [number, number] | null = null;
        if ("original_column_range" in corr && corr.original_column_range !== undefined) {
          if (
            !Array.isArray(corr.original_column_range)
            || corr.original_column_range.length !== 2
            || !isNonNegativeInt(corr.original_column_range[0])
            || !isNonNegativeInt(corr.original_column_range[1])
            || corr.original_column_range[1] <= corr.original_column_range[0]
          ) {
            return rejectImport(`${corrLabel}的 original_column_range 无效，已拒绝导入。`);
          }
          providedRange = [corr.original_column_range[0], corr.original_column_range[1]];
          if (
            matched.provenanceBound
            && (providedRange[0] !== matched.rangeStart || providedRange[1] !== matched.rangeEnd)
          ) {
            return rejectImport(
              `${corrLabel}的 original_column_range [${providedRange[0]}, ${providedRange[1]}) 与目标单元格绑定区间 [${matched.rangeStart}, ${matched.rangeEnd}) 不一致，已拒绝导入。`,
            );
          }
        }

        const effectiveStart = matched.provenanceBound ? matched.rangeStart : (providedRange ? providedRange[0] : matched.rangeStart);
        const effectiveEnd = matched.provenanceBound ? matched.rangeEnd : (providedRange ? providedRange[1] : matched.rangeEnd);

        let targetColumn: number | undefined;
        if ("target_column" in corr && corr.target_column !== undefined) {
          if (!isNonNegativeInt(corr.target_column) || corr.target_column < effectiveStart || corr.target_column >= effectiveEnd) {
            return rejectImport(
              `${corrLabel}的 target_column 超出原跨列区间 [${effectiveStart}, ${effectiveEnd})，已拒绝导入。`,
            );
          }
          targetColumn = corr.target_column;
        }

        let targetHeader: TableValueColumnTargetHeader | undefined;
        if ("target_header" in corr && corr.target_header !== undefined) {
          if (typeof corr.target_header !== "string" || !TABLE_VALUE_TARGET_HEADERS.includes(corr.target_header as TableValueColumnTargetHeader)) {
            return rejectImport(`${corrLabel}的 target_header 无效，已拒绝导入。`);
          }
          targetHeader = corr.target_header as TableValueColumnTargetHeader;
        }

        stagedCorrections.push({
          target: matched,
          sourceCellIndex: !matched.provenanceBound && cellIndex !== null ? cellIndex : undefined,
          contentSha256: !matched.provenanceBound && corrHash ? corrHash : undefined,
          rangeStart: !matched.provenanceBound && providedRange ? providedRange[0] : undefined,
          rangeEnd: !matched.provenanceBound && providedRange ? providedRange[1] : undefined,
          targetColumn,
          targetHeader,
        });
      }
    }

    stagedPlans.push({
      target,
      sourcePdfSha256: !target.sourcePdfSha256 && entryPdfSha ? entryPdfSha : undefined,
      contentListSha256: !target.provenanceBound && entryContentListSha ? entryContentListSha : undefined,
      rawHtmlSha256: !target.provenanceBound && entryRawHtmlSha ? entryRawHtmlSha : undefined,
      jsonPointer: !target.provenanceBound && entryPointer ? entryPointer : undefined,
      pageIndex: !target.provenanceBound && entryPageIndex !== null ? entryPageIndex : undefined,
      corrections: stagedCorrections,
    });
  }

  // 所有条目与单元格全部核验通过后，才一次性原子写回草稿。
  let appliedCorrections = 0;
  for (const plan of stagedPlans) {
    const { target } = plan;
    if (plan.sourcePdfSha256) {
      target.sourcePdfSha256 = plan.sourcePdfSha256;
    }
    if (!target.provenanceBound) {
      if (plan.contentListSha256) {
        target.contentListSha256 = plan.contentListSha256;
      }
      if (plan.rawHtmlSha256) {
        target.rawHtmlSha256 = plan.rawHtmlSha256;
      }
      if (plan.jsonPointer) {
        target.jsonPointer = plan.jsonPointer;
      }
      if (plan.pageIndex !== undefined) {
        target.pageIndex = plan.pageIndex;
      }
    }
    for (const corrPatch of plan.corrections) {
      appliedCorrections += 1;
      corrPatch.target.enabled = true;
      if (corrPatch.sourceCellIndex !== undefined) {
        corrPatch.target.sourceCellIndex = corrPatch.sourceCellIndex;
      }
      if (corrPatch.contentSha256 !== undefined) {
        corrPatch.target.contentSha256 = corrPatch.contentSha256;
      }
      if (corrPatch.rangeStart !== undefined && corrPatch.rangeEnd !== undefined) {
        corrPatch.target.rangeStart = corrPatch.rangeStart;
        corrPatch.target.rangeEnd = corrPatch.rangeEnd;
      }
      if (corrPatch.targetColumn !== undefined) {
        corrPatch.target.targetColumn = corrPatch.targetColumn;
      }
      if (corrPatch.targetHeader !== undefined) {
        corrPatch.target.targetHeader = corrPatch.targetHeader;
      }
    }
  }

  return { ok: true, appliedFragments: stagedPlans.length, appliedCorrections };
}

export function tableReplayReasonLabel(reasonCode?: string | null): string {
  const map: Record<string, string> = {
    table_value_column_review_disabled: "当前租户/公司未启用表格值列同包核定试点开关。",
    table_value_column_review_mode_unsupported: "表格值列同包核定仅支持原文直转（direct）模式任务。",
    table_value_column_review_invalid: "人工核定记录未通过后端来源绑定或原格范围校验，请检查指纹与列区间。",
    table_value_column_source_unverified: "原 PDF 或 MinerU 原始结果包身份核对未通过，无法执行同包重放。",
    quality_evidence_conflict: "当前质量证据已过期或无未解析数值列，请刷新工作台后重试。",
    new_generation_source_changed: "任务当前主件或代次已变化，请刷新后重新核定。",
  };
  return reasonCode && map[reasonCode] ? map[reasonCode] : "";
}
