// 文件：frontend/src/features/document-review/useDocumentReviewSession.ts
// 用途：统一文档复核工作台（/jobs/:jobId/review）的单数据源 Owner，统筹质量、块详情、表格参考图、预览页与复核提交。
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import type { RouteLocationNormalizedLoaded, Router } from "vue-router";

import { documentJobsApi } from "@/api/documentJobs";
import type {
  DocumentJobResponse,
  DocumentJobReviewStatus,
  DocumentJobTableReferenceListResponse,
  DocumentJobTableReferenceResponse,
  DocumentPreviewResponse,
  DocumentQualityPagesResponse,
  DocumentQualityResponse,
  DocumentQualitySourceResponse,
  DocumentQualityTableItemResponse,
  DocumentQualityTablesResponse,
  DocumentQualityTableValueFindingResponse,
  DocumentQualityUnresolvedValueColumnResponse,
  DocumentReviewBlockDetailResponse,
  DocumentReviewBlockFlagResponse,
  DocumentReviewBlockItemResponse,
  DocumentReviewBlockLocateResponse,
  DocumentReviewBlocksResponse,
  DocumentReviewHistoryResponse,
  DocumentReviewUpdateRequest,
  QualityIssue,
  ReviewExpectedSourceRequest,
} from "@/api/types";
import { normalizeApiError, type ApiClientError } from "@/utils/errors";
import { documentJobModeSupportsTranslationQa, getJobSourceFilename } from "@/utils/format";
import { openDownloadLink } from "@/utils/download";
import { isEditableShortcutTarget } from "@/utils/keyboardShortcuts";
import {
  buildExpectedSource,
  isTableSemanticsConflictReason,
  languagePairFromJobMode,
} from "./documentReviewFormat";

export type ReviewOutlineFilter = {
  problem: "all" | "flagged";
  blockType: "" | DocumentReviewBlockItemResponse["block_type"];
  severity: "all" | DocumentReviewBlockFlagResponse["severity"];
  sourcePageIndex: number | null;
  q: string;
};

export type TableFindingsPageState = {
  valueColumnFindings: DocumentQualityTableValueFindingResponse[];
  unresolvedValueColumns: DocumentQualityUnresolvedValueColumnResponse[];
  nextCursor: string | null;
  loadedOnce: boolean;
  loading: boolean;
  error: string;
};

// 单次自动游标续拉的页数上限（每页 100 条，最多覆盖 2000 条），防止异常游标引发死循环。
const MAX_AUTO_PAGINATION_ROUNDS = 20;

export function useDocumentReviewSession(
  route: Pick<RouteLocationNormalizedLoaded, "params" | "query" | "fullPath">,
  router: Pick<Router, "push" | "replace">,
  options: {
    isOverlayOpen?: () => boolean;
  } = {},
) {
  const jobId = computed(() => String(route.params.jobId || ""));

  const job = ref<DocumentJobResponse | null>(null);
  const quality = ref<DocumentQualityResponse | null>(null);
  const blocksResponse = ref<DocumentReviewBlocksResponse | null>(null);
  const tablesResponse = ref<DocumentQualityTablesResponse | null>(null);
  const pagesResponse = ref<DocumentQualityPagesResponse | null>(null);
  const previewResponse = ref<DocumentPreviewResponse | null>(null);
  const tableReferencesResponse = ref<DocumentJobTableReferenceListResponse | null>(null);
  const issueTablesResponse = ref<DocumentQualityTablesResponse | null>(null);

  const selectedBlockId = ref<string>("");
  const blockDetail = ref<DocumentReviewBlockDetailResponse | null>(null);

  const reviewHistory = ref<DocumentReviewHistoryResponse | null>(null);
  const reviewHistoryOpen = ref(false);
  const reviewHistoryLoading = ref(false);
  const reviewHistoryError = ref<ApiClientError | null>(null);

  const loading = ref(false);
  const blocksLoading = ref(false);
  const blockDetailLoading = ref(false);
  const tablesLoadingMore = ref(false);
  const issueTablesLoading = ref(false);
  const pagesLoadingMore = ref(false);
  const previewLoadingMore = ref(false);
  const submittingReview = ref(false);
  const openingSourcePdf = ref(false);
  const downloadingDraft = ref(false);

  const pageError = ref<ApiClientError | null>(null);
  const blocksError = ref<ApiClientError | null>(null);
  const blockDetailError = ref<ApiClientError | null>(null);
  const previewError = ref<ApiClientError | null>(null);
  const tablesError = ref<ApiClientError | null>(null);
  const issueTablesError = ref<ApiClientError | null>(null);
  const pagesError = ref<ApiClientError | null>(null);
  const reviewSubmitError = ref<ApiClientError | null>(null);
  const reviewConflictActive = ref(false);

  const outlineFilter = reactive<ReviewOutlineFilter>({
    problem: "all",
    blockType: "",
    severity: "all",
    sourcePageIndex: null,
    q: "",
  });

  const reviewForm = reactive<{
    status: DocumentJobReviewStatus;
    issueType: QualityIssue | null;
    note: string;
    acknowledgeTableSemantics: boolean;
  }>({
    status: "unreviewed",
    issueType: null,
    note: "",
    acknowledgeTableSemantics: false,
  });

  // Word 预览页控制状态
  const activePreviewPageIndex = ref<number>(0);
  const previewZoom = ref<number>(100);
  const previewImageUrls = reactive<Record<string, string>>({});
  const previewImageLoading = reactive<Record<string, boolean>>({});
  const previewImageErrors = reactive<Record<string, string>>({});

  // 表格参考图 ObjectURL 缓存（卸载或切任务时全部 revokeObjectURL）
  const tableRefObjectUrls = reactive<Record<string, string>>({});
  const tableRefLoading = reactive<Record<string, boolean>>({});
  const tableRefErrors = reactive<Record<string, string>>({});
  // 超大单表按需分页加载的数值列发现缓存
  const tableFindingsPages = reactive<Record<string, TableFindingsPageState>>({});

  let disposed = false;
  let sessionSeq = 0;
  let blocksSeq = 0;
  let detailSeq = 0;
  let historySeq = 0;
  let tablesSeq = 0;
  let issueTablesSeq = 0;
  let pagesSeq = 0;
  let previewSeq = 0;

  const isTranslationJob = computed(() => Boolean(job.value && documentJobModeSupportsTranslationQa(job.value.mode)));
  const languagePair = computed(() => languagePairFromJobMode(job.value?.mode));
  const sourceFilename = computed(() => (job.value ? getJobSourceFilename(job.value) : jobId.value || "文档复核"));

  const observedSource = computed<DocumentQualitySourceResponse | null>(() =>
    quality.value?.source ?? blocksResponse.value?.source ?? previewResponse.value?.source ?? null,
  );

  const expectedSource = computed<ReviewExpectedSourceRequest | null>(() =>
    observedSource.value ? buildExpectedSource(observedSource.value) : null,
  );

  const contentSnapshotId = computed<string | null>(() => blocksResponse.value?.content_snapshot.snapshot_id ?? null);
  const sourcePdfFileId = computed<string | null>(
    () => blocksResponse.value?.content_snapshot.source_pdf_file_id ?? job.value?.source_file_id ?? null,
  );

  const blocks = computed<DocumentReviewBlockItemResponse[]>(() => blocksResponse.value?.items ?? []);
  const selectedBlock = computed<DocumentReviewBlockItemResponse | null>(
    () => blocks.value.find((item) => item.block_id === selectedBlockId.value) ?? blockDetail.value?.block ?? null,
  );

  const availableSourcePages = computed<number[]>(() => {
    const serverPages = blocksResponse.value?.available_source_pages;
    if (Array.isArray(serverPages) && serverPages.length > 0) {
      return Array.from(new Set(serverPages)).sort((a, b) => a - b);
    }
    const pages = new Set<number>();
    for (const item of blocks.value) {
      for (const span of item.source_spans) {
        if (span.source_page_index !== null) {
          pages.add(span.source_page_index);
        }
      }
    }
    return Array.from(pages).sort((a, b) => a - b);
  });

  const currentSourcePageNumber = computed<number | null>(() => {
    const spans = selectedBlock.value?.source_spans ?? [];
    for (const span of spans) {
      if (span.source_page_index !== null) {
        return span.source_page_index + 1;
      }
    }
    return null;
  });

  const previewPages = computed(() => previewResponse.value?.items ?? []);
  const hasMoreBlocks = computed(() => Boolean(blocksResponse.value?.next_cursor));
  const hasMoreTables = computed(() => Boolean(tablesResponse.value?.next_cursor));
  const hasMoreIssueTables = computed(() => Boolean(issueTablesResponse.value?.next_cursor));
  const issueTables = computed<DocumentQualityTableItemResponse[]>(() => issueTablesResponse.value?.items ?? []);
  const hasMorePages = computed(() => Boolean(pagesResponse.value?.next_cursor));
  const hasMorePreviewPages = computed(() => Boolean(previewResponse.value?.next_cursor));
  const currentPreviewPage = computed(() =>
    previewPages.value.find((item) => item.page_index === activePreviewPageIndex.value)
    ?? previewPages.value[0]
    ?? null,
  );
  const currentPreviewImageUrl = computed(() =>
    currentPreviewPage.value ? previewImageUrls[currentPreviewPage.value.file_id] || "" : "",
  );
  const currentPreviewImageLoading = computed(() =>
    currentPreviewPage.value ? Boolean(previewImageLoading[currentPreviewPage.value.file_id]) : false,
  );
  const currentPreviewImageError = computed(() =>
    currentPreviewPage.value ? previewImageErrors[currentPreviewPage.value.file_id] || "" : "",
  );

  const tableItemsById = computed<Record<string, DocumentQualityTableItemResponse>>(() => {
    const map: Record<string, DocumentQualityTableItemResponse> = {};
    for (const item of tablesResponse.value?.items ?? []) {
      map[item.table_id] = item;
    }
    return map;
  });

  const selectedBlockTables = computed<DocumentQualityTableItemResponse[]>(() => {
    const fromParts = (blockDetail.value?.items ?? [])
      .map((part) => part.table)
      .filter((item): item is DocumentQualityTableItemResponse => Boolean(item));
    const seen = new Set(fromParts.map((item) => item.table_id));
    for (const tableId of selectedBlock.value?.table_ids ?? []) {
      const matched = tableItemsById.value[tableId];
      if (matched && !seen.has(matched.table_id)) {
        seen.add(matched.table_id);
        fromParts.push(matched);
      }
    }
    return fromParts;
  });

  const selectedBlockReferences = computed<DocumentJobTableReferenceResponse[]>(() => {
    const list: DocumentJobTableReferenceResponse[] = [];
    const seen = new Set<string>();
    for (const part of blockDetail.value?.items ?? []) {
      if (part.reference) {
        const key = `${part.reference.fragment_id}:${part.reference.asset_id || ""}`;
        if (!seen.has(key)) {
          seen.add(key);
          list.push(part.reference);
        }
      }
    }
    if (selectedBlock.value) {
      for (const refItem of tableReferencesResponse.value?.items ?? []) {
        if (refItem.block_id === selectedBlock.value.block_id) {
          const key = `${refItem.fragment_id}:${refItem.asset_id || ""}`;
          if (!seen.has(key)) {
            seen.add(key);
            list.push(refItem);
          }
        }
      }
    }
    return list;
  });

  const tableSemanticsReportSha256 = computed<string | null>(() => {
    if (quality.value?.required_table_semantics_report_sha256) {
      return quality.value.required_table_semantics_report_sha256;
    }
    if (tablesResponse.value?.report?.report_sha256) {
      return tablesResponse.value.report.report_sha256;
    }
    // 后端主接口显式标记需要语义确认但未给出摘要（摘要损坏）时，不回退旧 producer 字段。
    if (quality.value?.table_semantics_confirmation_required === true) {
      return null;
    }
    const producer = quality.value?.producers?.items?.find((item) => item.producer === "table_evidence");
    return producer?.report_sha256 ?? null;
  });

  const tableSemanticsFindingsCount = computed<number>(() => {
    const reportCount = tablesResponse.value?.report?.table_semantics_findings_count;
    if (typeof reportCount === "number" && Number.isInteger(reportCount) && reportCount >= 0) {
      return reportCount;
    }
    const qualityCount = quality.value?.table_semantics_findings_count;
    if (typeof qualityCount === "number" && Number.isInteger(qualityCount) && qualityCount >= 0) {
      return qualityCount;
    }
    const seenIds = new Set<string>();
    let fallbackCount = 0;
    for (const item of tablesResponse.value?.items ?? []) {
      for (const finding of item.value_column_findings ?? []) {
        if (finding.finding_id) {
          seenIds.add(finding.finding_id);
        } else {
          fallbackCount += 1;
        }
      }
      for (const unresolved of item.unresolved_value_columns ?? []) {
        if (unresolved.finding_id) {
          seenIds.add(unresolved.finding_id);
        } else {
          fallbackCount += 1;
        }
      }
    }
    return seenIds.size + fallbackCount;
  });

  const tableSemanticsActionableFindingsCount = computed<number>(() => {
    const reportCount = tablesResponse.value?.report?.table_semantics_actionable_findings_count;
    if (typeof reportCount === "number" && Number.isInteger(reportCount) && reportCount >= 0) {
      return reportCount;
    }
    const qualityCount = quality.value?.table_semantics_actionable_findings_count;
    if (typeof qualityCount === "number" && Number.isInteger(qualityCount) && qualityCount >= 0) {
      return qualityCount;
    }
    // 兼容旧后端未返回可操作统计字段时的本地推导：优先依据服务端 binding，单片段无绑定按可编辑计，跨页多片段无绑定按只读计。
    const actionableIds = new Set<string>();
    let fallbackCount = 0;
    for (const item of tablesResponse.value?.items ?? []) {
      const tableFindingIds = new Set<string>();
      let unkeyed = 0;
      for (const finding of item.value_column_findings ?? []) {
        if (finding.finding_id) {
          tableFindingIds.add(finding.finding_id);
        } else {
          unkeyed += 1;
        }
      }
      for (const unresolved of item.unresolved_value_columns ?? []) {
        if (unresolved.finding_id) {
          tableFindingIds.add(unresolved.finding_id);
        } else {
          unkeyed += 1;
        }
      }
      if (!tableFindingIds.size && !unkeyed) {
        continue;
      }
      if (item.value_column_review_bindings?.length) {
        for (const binding of item.value_column_review_bindings) {
          for (const cell of binding.cells) {
            if (tableFindingIds.has(cell.finding_id)) {
              actionableIds.add(cell.finding_id);
            }
          }
        }
      } else if ((item.source_spans?.length ?? 0) <= 1) {
        for (const id of tableFindingIds) {
          actionableIds.add(id);
        }
        fallbackCount += unkeyed;
      }
    }
    return actionableIds.size + fallbackCount;
  });

  const tableSemanticsReadonlyFindingsCount = computed<number>(() => {
    const reportCount = tablesResponse.value?.report?.table_semantics_readonly_findings_count;
    if (typeof reportCount === "number" && Number.isInteger(reportCount) && reportCount >= 0) {
      return reportCount;
    }
    const qualityCount = quality.value?.table_semantics_readonly_findings_count;
    if (typeof qualityCount === "number" && Number.isInteger(qualityCount) && qualityCount >= 0) {
      return qualityCount;
    }
    return Math.max(0, tableSemanticsFindingsCount.value - tableSemanticsActionableFindingsCount.value);
  });

  const currentReview = computed(() => quality.value?.review ?? null);
  const hasTableSemanticsConflict = computed(() =>
    isTableSemanticsConflictReason(currentReview.value?.validity_reason ?? null),
  );
  const needsTableSemanticsConfirmation = computed(() =>
    Boolean(quality.value?.table_semantics_confirmation_required)
    || Boolean(tablesResponse.value?.report?.table_semantics_confirmation_required)
    || tableSemanticsFindingsCount.value > 0
    || hasTableSemanticsConflict.value,
  );
  const mustTickTableSemanticsToApprove = computed(() =>
    reviewForm.status === "approved" && needsTableSemanticsConfirmation.value,
  );
  const canSubmitReview = computed(() => {
    if (!expectedSource.value || submittingReview.value || loading.value) {
      return false;
    }
    if (mustTickTableSemanticsToApprove.value) {
      return Boolean(reviewForm.acknowledgeTableSemantics && tableSemanticsReportSha256.value);
    }
    return true;
  });

  const effectiveActions = computed(() => quality.value?.available_actions ?? job.value?.available_actions ?? null);
  const canRequestNewGeneration = computed(() => effectiveActions.value?.new_generation?.enabled === true);
  const newGenerationDisabledReason = computed(
    () => effectiveActions.value?.new_generation?.disabled_reason ?? "",
  );

  function revokeAllTableRefUrls(): void {
    for (const key of Object.keys(tableRefObjectUrls)) {
      const url = tableRefObjectUrls[key];
      if (url && typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
        URL.revokeObjectURL(url);
      }
      delete tableRefObjectUrls[key];
      delete tableRefLoading[key];
      delete tableRefErrors[key];
    }
  }

  function clearPreviewImageCache(): void {
    for (const key of Object.keys(previewImageUrls)) {
      delete previewImageUrls[key];
    }
    for (const key of Object.keys(previewImageLoading)) {
      delete previewImageLoading[key];
    }
    for (const key of Object.keys(previewImageErrors)) {
      delete previewImageErrors[key];
    }
  }

  function clearTableFindingsPages(): void {
    for (const key of Object.keys(tableFindingsPages)) {
      delete tableFindingsPages[key];
    }
  }

  function syncReviewFormFromServer(): void {
    const serverReview = quality.value?.review;
    if (!serverReview) {
      return;
    }
    reviewForm.status = serverReview.status;
    reviewForm.issueType = serverReview.issue_type;
    reviewForm.note = serverReview.note || "";
    const ackHash = serverReview.binding?.acknowledged_table_semantics_report_sha256 ?? null;
    reviewForm.acknowledgeTableSemantics = Boolean(
      ackHash && tableSemanticsReportSha256.value && ackHash === tableSemanticsReportSha256.value,
    );
  }

  async function ensurePreviewPageImage(pageIndex: number): Promise<void> {
    const pageItem = previewPages.value.find((item) => item.page_index === pageIndex);
    if (!pageItem) {
      return;
    }
    const fileId = pageItem.file_id;
    if (previewImageUrls[fileId] || previewImageLoading[fileId]) {
      return;
    }
    const targetJobId = jobId.value;
    previewImageLoading[fileId] = true;
    previewImageErrors[fileId] = "";
    try {
      const response = await documentJobsApi.createDownloadUrl(targetJobId, fileId);
      if (!disposed && targetJobId === jobId.value) {
        previewImageUrls[fileId] = response.download_url;
      }
    } catch (caught) {
      if (!disposed && targetJobId === jobId.value) {
        previewImageErrors[fileId] = normalizeApiError(caught).message;
      }
    } finally {
      if (!disposed && targetJobId === jobId.value) {
        previewImageLoading[fileId] = false;
      }
    }
  }

  async function loadTableReferenceImages(refs: DocumentJobTableReferenceResponse[]): Promise<void> {
    const targetJobId = jobId.value;
    const loadable = refs.filter(
      (item) => item.availability === "available" && item.display_supported && item.content_path,
    );
    await Promise.all(
      loadable.map(async (item) => {
        const path = item.content_path!;
        if (tableRefObjectUrls[path] || tableRefLoading[path]) {
          return;
        }
        tableRefLoading[path] = true;
        tableRefErrors[path] = "";
        try {
          const blob = await documentJobsApi.getTableReferenceContentBlob(path);
          if (disposed || targetJobId !== jobId.value) {
            return;
          }
          if (typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
            tableRefObjectUrls[path] = URL.createObjectURL(blob);
          }
        } catch (caught) {
          if (!disposed && targetJobId === jobId.value) {
            tableRefErrors[path] = normalizeApiError(caught).message;
          }
        } finally {
          if (!disposed && targetJobId === jobId.value) {
            tableRefLoading[path] = false;
          }
        }
      }),
    );
  }

  async function loadBlockDetail(blockId: string, append = false): Promise<void> {
    const targetJobId = jobId.value;
    const snapshotId = contentSnapshotId.value;
    if (!targetJobId || !blockId || !snapshotId) {
      return;
    }
    const seq = ++detailSeq;
    const cursor = append ? blockDetail.value?.next_cursor ?? undefined : undefined;
    if (append && !cursor) {
      return;
    }
    blockDetailLoading.value = true;
    blockDetailError.value = null;
    if (!append) {
      blockDetail.value = null;
    }
    try {
      const response = await documentJobsApi.getReviewBlockDetail(targetJobId, blockId, {
        snapshot_id: snapshotId,
        limit: 50,
        ...(cursor ? { cursor } : {}),
      });
      if (disposed || seq !== detailSeq || targetJobId !== jobId.value) {
        return;
      }
      blockDetail.value = append && blockDetail.value
        ? { ...response, items: [...blockDetail.value.items, ...response.items] }
        : response;
      void loadTableReferenceImages(selectedBlockReferences.value);
    } catch (caught) {
      if (!disposed && seq === detailSeq && targetJobId === jobId.value) {
        blockDetailError.value = normalizeApiError(caught);
      }
    } finally {
      if (!disposed && seq === detailSeq && targetJobId === jobId.value) {
        blockDetailLoading.value = false;
      }
    }
  }

  async function loadMoreTables(): Promise<boolean> {
    const targetJobId = jobId.value;
    const cursor = tablesResponse.value?.next_cursor ?? null;
    if (!targetJobId || !cursor || tablesLoadingMore.value) {
      return false;
    }
    const seq = ++tablesSeq;
    tablesLoadingMore.value = true;
    tablesError.value = null;
    try {
      const response = await documentJobsApi.listQualityTables(targetJobId, {
        limit: 100,
        cursor,
      });
      if (disposed || seq !== tablesSeq || targetJobId !== jobId.value) {
        return false;
      }
      const existing = tablesResponse.value?.items ?? [];
      const seen = new Set(existing.map((item) => item.table_id));
      tablesResponse.value = {
        ...response,
        items: [...existing, ...response.items.filter((item) => !seen.has(item.table_id))],
      };
      return true;
    } catch (caught) {
      if (!disposed && seq === tablesSeq && targetJobId === jobId.value) {
        tablesError.value = normalizeApiError(caught);
      }
      return false;
    } finally {
      if (!disposed && seq === tablesSeq && targetJobId === jobId.value) {
        tablesLoadingMore.value = false;
      }
    }
  }

  async function ensureAllTablesLoaded(): Promise<boolean> {
    if (!tablesResponse.value) {
      return false;
    }
    let rounds = 0;
    while (tablesResponse.value.next_cursor && rounds < MAX_AUTO_PAGINATION_ROUNDS) {
      const prevCursor: string | null = tablesResponse.value.next_cursor;
      const ok = await loadMoreTables();
      if (!ok) {
        return false;
      }
      rounds += 1;
      if (tablesResponse.value?.next_cursor === prevCursor) {
        break;
      }
    }
    return !tablesResponse.value?.next_cursor;
  }

  // 核定抽屉专用：走服务端 finding_code 过滤 + include_cell_grid=false 轻量化分页拉取问题表，解除大文档全表扫描上限。
  async function loadSemanticsIssueTables(append = false): Promise<DocumentQualityTableItemResponse[] | null> {
    const targetJobId = jobId.value;
    if (!targetJobId) {
      return null;
    }
    const cursor = append ? issueTablesResponse.value?.next_cursor ?? undefined : undefined;
    if (append && !cursor) {
      return [];
    }
    const seq = ++issueTablesSeq;
    issueTablesLoading.value = true;
    issueTablesError.value = null;
    try {
      const response = await documentJobsApi.listQualityTables(targetJobId, {
        finding_code: "value_column_span_ambiguous",
        include_cell_grid: false,
        limit: 100,
        ...(cursor ? { cursor } : {}),
      });
      if (disposed || seq !== issueTablesSeq || targetJobId !== jobId.value) {
        return null;
      }
      if (append && issueTablesResponse.value) {
        const existing = issueTablesResponse.value.items;
        const seen = new Set(existing.map((item) => item.table_id));
        const added = response.items.filter((item) => !seen.has(item.table_id));
        issueTablesResponse.value = {
          ...response,
          items: [...existing, ...added],
        };
        return added;
      }
      issueTablesResponse.value = response;
      return response.items;
    } catch (caught) {
      if (!disposed && seq === issueTablesSeq && targetJobId === jobId.value) {
        issueTablesError.value = normalizeApiError(caught);
      }
      return null;
    } finally {
      if (!disposed && seq === issueTablesSeq && targetJobId === jobId.value) {
        issueTablesLoading.value = false;
      }
    }
  }

  // 抽屉打开或切换片段时按需加载对应片段的受鉴权参考截图，无需用户先在大纲中手动点击该表格块。
  async function ensureTableReferenceImageForFragment(fragmentId: string): Promise<void> {
    const targetJobId = jobId.value;
    if (!targetJobId || !fragmentId) {
      return;
    }
    let matched = (tableReferencesResponse.value?.items ?? []).filter(
      (item) => item.fragment_id === fragmentId,
    );
    if (!matched.length) {
      const tableMatch = [...issueTables.value, ...(tablesResponse.value?.items ?? []), ...selectedBlockTables.value]
        .find((table) =>
          table.source_spans.some((span) => span.fragment_id === fragmentId)
          || table.value_column_findings?.some((f) => f.fragment_id === fragmentId)
          || table.unresolved_value_columns?.some((u) => u.fragment_id === fragmentId),
        );
      if (tableMatch?.anchor_block_id) {
        try {
          const refRes = await documentJobsApi.listTableReferences(targetJobId, {
            block_id: tableMatch.anchor_block_id,
          });
          if (disposed || targetJobId !== jobId.value) {
            return;
          }
          if (tableReferencesResponse.value) {
            const seen = new Set(
              tableReferencesResponse.value.items.map((item) => `${item.fragment_id}:${item.asset_id || ""}`),
            );
            const appended = refRes.items.filter((item) => !seen.has(`${item.fragment_id}:${item.asset_id || ""}`));
            if (appended.length) {
              tableReferencesResponse.value = {
                ...tableReferencesResponse.value,
                items: [...tableReferencesResponse.value.items, ...appended],
              };
            }
          } else {
            tableReferencesResponse.value = refRes;
          }
          matched = refRes.items.filter((item) => item.fragment_id === fragmentId);
        } catch {
          // 补充参考图元数据失败时静默交由抽屉占位提示处理，不阻断核定流程。
        }
      }
    }
    if (matched.length) {
      await loadTableReferenceImages(matched);
    }
  }

  // 超大单表在块详情中折叠发现列表后，按需通过 /quality/tables?table_id=...&findings_limit=... 分页展开。
  async function loadMoreTableFindings(tableId: string): Promise<void> {
    const targetJobId = jobId.value;
    if (!targetJobId || !tableId) {
      return;
    }
    let state = tableFindingsPages[tableId];
    if (!state) {
      state = {
        valueColumnFindings: [],
        unresolvedValueColumns: [],
        nextCursor: null,
        loadedOnce: false,
        loading: false,
        error: "",
      };
      tableFindingsPages[tableId] = state;
    }
    if (state.loading || (state.loadedOnce && !state.nextCursor)) {
      return;
    }
    state.loading = true;
    state.error = "";
    try {
      const response = await documentJobsApi.listQualityTables(targetJobId, {
        table_id: tableId,
        include_cell_grid: false,
        findings_limit: 100,
        ...(state.loadedOnce && state.nextCursor ? { findings_cursor: state.nextCursor } : {}),
      });
      if (disposed || targetJobId !== jobId.value) {
        return;
      }
      const matched = response.items.find((item) => item.table_id === tableId) ?? response.items[0];
      if (matched) {
        const seenFindings = new Set(state.valueColumnFindings.map((item) => item.finding_id));
        for (const finding of matched.value_column_findings ?? []) {
          if (!seenFindings.has(finding.finding_id)) {
            seenFindings.add(finding.finding_id);
            state.valueColumnFindings.push(finding);
          }
        }
        const seenUnresolved = new Set(state.unresolvedValueColumns.map((item) => item.finding_id));
        for (const unresolved of matched.unresolved_value_columns ?? []) {
          if (!seenUnresolved.has(unresolved.finding_id)) {
            seenUnresolved.add(unresolved.finding_id);
            state.unresolvedValueColumns.push(unresolved);
          }
        }
      }
      state.loadedOnce = true;
      state.nextCursor = response.findings_next_cursor ?? null;
    } catch (caught) {
      if (!disposed && targetJobId === jobId.value) {
        state.error = normalizeApiError(caught).message;
      }
    } finally {
      if (!disposed && targetJobId === jobId.value) {
        state.loading = false;
      }
    }
  }

  async function loadMoreQualityPages(): Promise<boolean> {
    const targetJobId = jobId.value;
    const cursor = pagesResponse.value?.next_cursor ?? null;
    if (!targetJobId || !cursor || pagesLoadingMore.value) {
      return false;
    }
    const seq = ++pagesSeq;
    pagesLoadingMore.value = true;
    pagesError.value = null;
    try {
      const response = await documentJobsApi.listQualityPages(targetJobId, {
        limit: 100,
        cursor,
      });
      if (disposed || seq !== pagesSeq || targetJobId !== jobId.value) {
        return false;
      }
      const existing = pagesResponse.value?.items ?? [];
      const seen = new Set(existing.map((item) => item.preview_page_index));
      pagesResponse.value = {
        ...response,
        items: [...existing, ...response.items.filter((item) => !seen.has(item.preview_page_index))],
      };
      return true;
    } catch (caught) {
      if (!disposed && seq === pagesSeq && targetJobId === jobId.value) {
        pagesError.value = normalizeApiError(caught);
      }
      return false;
    } finally {
      if (!disposed && seq === pagesSeq && targetJobId === jobId.value) {
        pagesLoadingMore.value = false;
      }
    }
  }

  async function ensureQualityPageLoaded(targetPreviewPageIndex: number): Promise<boolean> {
    if (!pagesResponse.value || pagesResponse.value.availability !== "available") {
      return false;
    }
    if (pagesResponse.value.items.some((item) => item.preview_page_index === targetPreviewPageIndex)) {
      return true;
    }
    let rounds = 0;
    while (pagesResponse.value?.next_cursor && rounds < MAX_AUTO_PAGINATION_ROUNDS) {
      const prevCursor: string | null = pagesResponse.value.next_cursor;
      const ok = await loadMoreQualityPages();
      if (!ok) {
        return false;
      }
      rounds += 1;
      if (pagesResponse.value?.items.some((item) => item.preview_page_index === targetPreviewPageIndex)) {
        return true;
      }
      if (pagesResponse.value?.next_cursor === prevCursor) {
        break;
      }
    }
    return Boolean(
      pagesResponse.value?.items.some((item) => item.preview_page_index === targetPreviewPageIndex),
    );
  }

  async function loadMorePreviewPages(): Promise<boolean> {
    const targetJobId = jobId.value;
    const cursor = previewResponse.value?.next_cursor ?? null;
    if (!targetJobId || !cursor || previewLoadingMore.value) {
      return false;
    }
    const seq = ++previewSeq;
    previewLoadingMore.value = true;
    previewError.value = null;
    try {
      const response = await documentJobsApi.getPreview(targetJobId, {
        limit: 100,
        cursor,
      });
      if (disposed || seq !== previewSeq || targetJobId !== jobId.value) {
        return false;
      }
      const existing = previewResponse.value?.items ?? [];
      const seen = new Set(existing.map((item) => item.page_index));
      previewResponse.value = {
        ...response,
        items: [...existing, ...response.items.filter((item) => !seen.has(item.page_index))],
      };
      return true;
    } catch (caught) {
      if (!disposed && seq === previewSeq && targetJobId === jobId.value) {
        previewError.value = normalizeApiError(caught);
      }
      return false;
    } finally {
      if (!disposed && seq === previewSeq && targetJobId === jobId.value) {
        previewLoadingMore.value = false;
      }
    }
  }

  async function ensurePreviewPageLoaded(targetPageIndex: number): Promise<boolean> {
    if (!previewResponse.value || previewResponse.value.status !== "succeeded") {
      return false;
    }
    if (previewPages.value.some((item) => item.page_index === targetPageIndex)) {
      return true;
    }
    let rounds = 0;
    while (previewResponse.value?.next_cursor && rounds < MAX_AUTO_PAGINATION_ROUNDS) {
      const prevCursor: string | null = previewResponse.value.next_cursor;
      const ok = await loadMorePreviewPages();
      if (!ok) {
        return false;
      }
      rounds += 1;
      if (previewPages.value.some((item) => item.page_index === targetPageIndex)) {
        return true;
      }
      if (previewResponse.value?.next_cursor === prevCursor) {
        break;
      }
    }
    return previewPages.value.some((item) => item.page_index === targetPageIndex);
  }

  async function syncPreviewToBlock(block: DocumentReviewBlockItemResponse | null): Promise<void> {
    if (!block || !previewPages.value.length) {
      return;
    }
    // 严格只使用后端返回的 preview_page_index，绝不把 source_page_index 当作 Word 预览页码。
    const targetPreviewIndex = block.location.preview_page_index;
    if (targetPreviewIndex !== null) {
      await setPreviewPageIndex(targetPreviewIndex);
    }
  }

  function parseDeepLinkTarget(): {
    blockId: string;
    tableId: string;
    sourcePageIndex: number | null;
  } {
    const blockId = typeof route.query.block === "string" ? route.query.block.trim() : "";
    const tableId = typeof route.query.table === "string" ? route.query.table.trim() : "";
    let sourcePageIndex: number | null = null;
    if (typeof route.query.source_page_index === "string" && /^\d+$/.test(route.query.source_page_index.trim())) {
      sourcePageIndex = Number(route.query.source_page_index.trim());
    } else if (typeof route.query.page === "string" && /^\d+$/.test(route.query.page.trim())) {
      // URL ?page= 沿用源 PDF 1-based 页码，换算为后端 0-based source_page_index。
      const parsed = Number(route.query.page.trim());
      sourcePageIndex = parsed > 0 ? parsed - 1 : 0;
    }
    return { blockId, tableId, sourcePageIndex };
  }

  function applyLocatedWindow(located: DocumentReviewBlockLocateResponse): void {
    blocksResponse.value = {
      job_id: located.job_id,
      source: located.source,
      content_snapshot: located.content_snapshot,
      availability: "available",
      reason_code: null,
      total: located.total,
      items: located.window_items,
      next_cursor: located.next_cursor,
      available_source_pages: located.available_source_pages,
      problem_counts: located.problem_counts ?? null,
      review_manifest_sha256: located.review_manifest_sha256 ?? null,
    };
  }

  async function locateBlock(
    target: {
      blockId?: string;
      tableId?: string;
      sourcePageIndex?: number | null;
      q?: string;
    },
    opts: { syncQuery?: boolean; silentNotFound?: boolean } = {},
  ): Promise<boolean> {
    const targetJobId = jobId.value;
    const blockId = target.blockId?.trim() || "";
    const tableId = target.tableId?.trim() || "";
    const queryText = target.q?.trim() || "";
    const sourcePageIndex = typeof target.sourcePageIndex === "number" ? target.sourcePageIndex : null;
    if (!targetJobId || (!blockId && !tableId && sourcePageIndex === null && !queryText)) {
      return false;
    }
    if (typeof documentJobsApi.locateReviewBlock !== "function") {
      return false;
    }
    const seq = ++blocksSeq;
    blocksLoading.value = true;
    blocksError.value = null;
    try {
      const effectiveSourcePage = sourcePageIndex !== null ? sourcePageIndex : outlineFilter.sourcePageIndex;
      const effectiveQ = queryText || outlineFilter.q.trim();
      const located = await documentJobsApi.locateReviewBlock(targetJobId, {
        limit: 50,
        problem: outlineFilter.problem,
        severity: outlineFilter.severity,
        ...(outlineFilter.blockType ? { block_type: outlineFilter.blockType } : {}),
        ...(effectiveSourcePage !== null ? { source_page_index: effectiveSourcePage } : {}),
        ...(effectiveQ ? { q: effectiveQ } : {}),
        ...(blockId ? { block_id: blockId } : {}),
        ...(tableId ? { table_id: tableId } : {}),
      });
      if (disposed || seq !== blocksSeq || targetJobId !== jobId.value) {
        return false;
      }
      applyLocatedWindow(located);
      await selectBlock(located.block.block_id, opts.syncQuery ?? false);
      return true;
    } catch (caught) {
      if (!disposed && seq === blocksSeq && targetJobId === jobId.value) {
        const normalized = normalizeApiError(caught);
        if (opts.silentNotFound && normalized.status === 404) {
          ElMessage.warning("未找到链接指定的定位目标，已回退到文档首屏。");
        } else {
          blocksError.value = normalized;
        }
      }
      return false;
    } finally {
      if (!disposed && seq === blocksSeq && targetJobId === jobId.value) {
        blocksLoading.value = false;
      }
    }
  }

  async function selectBlock(blockId: string, syncQuery = true): Promise<void> {
    if (!blockId) {
      selectedBlockId.value = "";
      blockDetail.value = null;
      return;
    }
    selectedBlockId.value = blockId;
    if (syncQuery && route.query.block !== blockId) {
      const nextQuery: Record<string, (typeof route.query)[string]> = { ...route.query, block: blockId };
      delete nextQuery.table;
      delete nextQuery.page;
      delete nextQuery.source_page_index;
      void router.replace({
        query: nextQuery,
      });
    }
    const block = blocks.value.find((item) => item.block_id === blockId) ?? null;
    await Promise.all([syncPreviewToBlock(block), loadBlockDetail(blockId, false)]);
  }

  async function stepBlock(delta: 1 | -1): Promise<void> {
    if (!blocks.value.length) {
      return;
    }
    const currentIndex = blocks.value.findIndex((item) => item.block_id === selectedBlockId.value);
    if (delta === 1 && currentIndex === blocks.value.length - 1 && blocksResponse.value?.next_cursor && !blocksLoading.value) {
      await loadBlocks(true);
    }
    const refreshedIndex = blocks.value.findIndex((item) => item.block_id === selectedBlockId.value);
    const nextIndex = refreshedIndex === -1
      ? 0
      : Math.min(Math.max(refreshedIndex + delta, 0), blocks.value.length - 1);
    const nextBlock = blocks.value[nextIndex];
    if (nextBlock && nextBlock.block_id !== selectedBlockId.value) {
      await selectBlock(nextBlock.block_id);
    }
  }

  async function setPreviewPageIndex(pageIndex: number): Promise<void> {
    let matched = previewPages.value.find((item) => item.page_index === pageIndex);
    if (!matched && hasMorePreviewPages.value) {
      await ensurePreviewPageLoaded(pageIndex);
      matched = previewPages.value.find((item) => item.page_index === pageIndex);
    }
    if (!matched) {
      return;
    }
    activePreviewPageIndex.value = matched.page_index;
    void ensurePreviewPageImage(matched.page_index);
    void ensureQualityPageLoaded(matched.page_index);
  }

  async function stepPreviewPage(delta: 1 | -1): Promise<void> {
    if (!previewPages.value.length) {
      return;
    }
    const idx = previewPages.value.findIndex((item) => item.page_index === activePreviewPageIndex.value);
    if (delta === 1 && idx === previewPages.value.length - 1 && hasMorePreviewPages.value) {
      const loaded = await loadMorePreviewPages();
      if (!loaded) {
        return;
      }
    }
    const curIdx = previewPages.value.findIndex((item) => item.page_index === activePreviewPageIndex.value);
    const nextIdx = curIdx === -1 ? 0 : Math.min(Math.max(curIdx + delta, 0), previewPages.value.length - 1);
    const nextPage = previewPages.value[nextIdx];
    if (nextPage) {
      await setPreviewPageIndex(nextPage.page_index);
    }
  }

  async function loadBlocks(append = false): Promise<void> {
    const targetJobId = jobId.value;
    if (!targetJobId) {
      return;
    }
    const seq = ++blocksSeq;
    const cursor = append ? blocksResponse.value?.next_cursor ?? undefined : undefined;
    if (append && !cursor) {
      return;
    }
    blocksLoading.value = true;
    blocksError.value = null;
    try {
      const searchQ = outlineFilter.q.trim();
      const response = await documentJobsApi.listReviewBlocks(targetJobId, {
        limit: 50,
        problem: outlineFilter.problem,
        severity: outlineFilter.severity,
        ...(outlineFilter.blockType ? { block_type: outlineFilter.blockType } : {}),
        ...(outlineFilter.sourcePageIndex !== null ? { source_page_index: outlineFilter.sourcePageIndex } : {}),
        ...(searchQ ? { q: searchQ } : {}),
        ...(cursor ? { cursor } : {}),
      });
      if (disposed || seq !== blocksSeq || targetJobId !== jobId.value) {
        return;
      }
      blocksResponse.value = append && blocksResponse.value
        ? { ...response, items: [...blocksResponse.value.items, ...response.items] }
        : response;

      if (!append) {
        const queryBlockId = typeof route.query.block === "string" ? route.query.block.trim() : "";
        const preferred =
          (queryBlockId && response.items.find((item) => item.block_id === queryBlockId)?.block_id)
          || (selectedBlockId.value && response.items.find((item) => item.block_id === selectedBlockId.value)?.block_id)
          || response.items[0]?.block_id
          || "";
        if (preferred) {
          await selectBlock(preferred, false);
        } else {
          selectedBlockId.value = "";
          blockDetail.value = null;
        }
      }
    } catch (caught) {
      if (!disposed && seq === blocksSeq && targetJobId === jobId.value) {
        blocksError.value = normalizeApiError(caught);
      }
    } finally {
      if (!disposed && seq === blocksSeq && targetJobId === jobId.value) {
        blocksLoading.value = false;
      }
    }
  }

  async function loadAll(preserveDraft = false): Promise<void> {
    const targetJobId = jobId.value;
    if (!targetJobId) {
      return;
    }
    const seq = ++sessionSeq;
    tablesSeq += 1;
    issueTablesSeq += 1;
    pagesSeq += 1;
    previewSeq += 1;
    tablesLoadingMore.value = false;
    issueTablesLoading.value = false;
    pagesLoadingMore.value = false;
    previewLoadingMore.value = false;
    loading.value = true;
    pageError.value = null;
    blocksError.value = null;
    tablesError.value = null;
    issueTablesResponse.value = null;
    issueTablesError.value = null;
    pagesError.value = null;
    previewError.value = null;
    reviewSubmitError.value = null;
    reviewConflictActive.value = false;
    clearPreviewImageCache();
    clearTableFindingsPages();

    try {
      const [jobRes, qualityRes, tablesRes, pagesRes, previewRes, tableRefsRes] = await Promise.allSettled([
        documentJobsApi.get(targetJobId),
        documentJobsApi.getQuality(targetJobId),
        documentJobsApi.listQualityTables(targetJobId, { limit: 100 }),
        documentJobsApi.listQualityPages(targetJobId, { limit: 100 }),
        documentJobsApi.getPreview(targetJobId, { limit: 100 }),
        documentJobsApi.listTableReferences(targetJobId),
      ]);

      if (disposed || seq !== sessionSeq || targetJobId !== jobId.value) {
        return;
      }

      if (jobRes.status === "fulfilled") {
        job.value = jobRes.value;
      } else {
        pageError.value = normalizeApiError(jobRes.reason);
      }

      if (qualityRes.status === "fulfilled") {
        quality.value = qualityRes.value;
      } else if (!pageError.value) {
        pageError.value = normalizeApiError(qualityRes.reason);
      }

      if (tablesRes.status === "fulfilled") {
        tablesResponse.value = tablesRes.value;
      } else {
        tablesResponse.value = null;
        tablesError.value = normalizeApiError(tablesRes.reason);
      }

      if (pagesRes.status === "fulfilled") {
        pagesResponse.value = pagesRes.value;
      } else {
        pagesResponse.value = null;
        pagesError.value = normalizeApiError(pagesRes.reason);
      }

      if (previewRes.status === "fulfilled") {
        previewResponse.value = previewRes.value;
        if (previewRes.value.items.length > 0) {
          const firstPage = previewRes.value.items[0].page_index;
          activePreviewPageIndex.value = firstPage;
          void ensurePreviewPageImage(firstPage);
        }
      } else {
        previewResponse.value = null;
        previewError.value = normalizeApiError(previewRes.reason);
      }

      if (tableRefsRes.status === "fulfilled") {
        tableReferencesResponse.value = tableRefsRes.value;
      } else {
        tableReferencesResponse.value = null;
      }

      if (!preserveDraft) {
        syncReviewFormFromServer();
      }

      const deepLink = parseDeepLinkTarget();
      const hasDeepLink = Boolean(deepLink.blockId || deepLink.tableId || deepLink.sourcePageIndex !== null);
      if (hasDeepLink && typeof documentJobsApi.locateReviewBlock === "function") {
        const located = await locateBlock(deepLink, { syncQuery: false, silentNotFound: true });
        if (!located && !disposed && seq === sessionSeq && targetJobId === jobId.value) {
          await loadBlocks(false);
        }
      } else {
        await loadBlocks(false);
      }
    } finally {
      if (!disposed && seq === sessionSeq && targetJobId === jobId.value) {
        loading.value = false;
      }
    }
  }

  async function submitReview(): Promise<boolean> {
    if (!expectedSource.value) {
      ElMessage.warning("尚未获取到当前主件来源，请先刷新工作台。");
      return false;
    }
    if (mustTickTableSemanticsToApprove.value && (!reviewForm.acknowledgeTableSemantics || !tableSemanticsReportSha256.value)) {
      ElMessage.warning("请先勾选确认已核对表格语义归属报告后再批准复核。");
      return false;
    }
    const targetJobId = jobId.value;
    submittingReview.value = true;
    reviewSubmitError.value = null;
    reviewConflictActive.value = false;

    const payload: DocumentReviewUpdateRequest = {
      status: reviewForm.status,
      issue_type: reviewForm.issueType,
      note: reviewForm.note.trim() || null,
      expected_source: expectedSource.value,
      // 后端约束：非 approved 状态严禁携带 acknowledged_table_semantics_report_sha256。
      ...(reviewForm.status === "approved" && reviewForm.acknowledgeTableSemantics && tableSemanticsReportSha256.value
        ? { acknowledged_table_semantics_report_sha256: tableSemanticsReportSha256.value }
        : {}),
    };

    try {
      const response = await documentJobsApi.submitReview(targetJobId, payload);
      if (disposed || targetJobId !== jobId.value) {
        return false;
      }
      if (quality.value) {
        quality.value = {
          ...quality.value,
          source: response.source,
          review: response.review,
          available_actions: response.available_actions,
          states: {
            ...quality.value.states,
            review_status: response.review.status,
          },
        };
      }
      if (job.value) {
        job.value = {
          ...job.value,
          review_status: response.review.status,
          available_actions: {
            ...job.value.available_actions,
            ...response.available_actions,
          },
        };
      }
      ElMessage.success(`复核结论已提交（第 #${response.accepted_sequence} 次记录）。`);
      return true;
    } catch (caught) {
      if (disposed || targetJobId !== jobId.value) {
        return false;
      }
      const normalized = normalizeApiError(caught);
      reviewSubmitError.value = normalized;
      if (normalized.status === 409) {
        // 409 冲突时保留用户已填状态与备注，绝不自动覆盖或盲目重试。
        reviewConflictActive.value = true;
      }
      return false;
    } finally {
      if (!disposed && targetJobId === jobId.value) {
        submittingReview.value = false;
      }
    }
  }

  async function loadReviewHistory(append = false): Promise<void> {
    const targetJobId = jobId.value;
    if (!targetJobId) {
      return;
    }
    const cursor = append ? reviewHistory.value?.next_cursor ?? undefined : undefined;
    if (append && !cursor) {
      return;
    }
    const seq = ++historySeq;
    reviewHistoryLoading.value = true;
    reviewHistoryError.value = null;
    try {
      const response = await documentJobsApi.listReviewHistory(targetJobId, {
        limit: 50,
        ...(cursor ? { cursor } : {}),
      });
      if (disposed || seq !== historySeq || targetJobId !== jobId.value) {
        return;
      }
      reviewHistory.value = append && reviewHistory.value
        ? { ...response, items: [...reviewHistory.value.items, ...response.items] }
        : response;
    } catch (caught) {
      if (!disposed && seq === historySeq && targetJobId === jobId.value) {
        reviewHistoryError.value = normalizeApiError(caught);
      }
    } finally {
      if (!disposed && seq === historySeq && targetJobId === jobId.value) {
        reviewHistoryLoading.value = false;
      }
    }
  }

  function openReviewHistory(): void {
    reviewHistoryOpen.value = true;
    void loadReviewHistory(false);
  }

  async function openSourcePdf(): Promise<void> {
    const fileId = sourcePdfFileId.value;
    if (!fileId || !jobId.value) {
      ElMessage.warning("当前任务暂无可打开的源 PDF 文件。");
      return;
    }
    openingSourcePdf.value = true;
    try {
      const response = await documentJobsApi.createDownloadUrl(jobId.value, fileId);
      const pageNum = currentSourcePageNumber.value;
      const targetUrl = pageNum ? `${response.download_url}#page=${pageNum}` : response.download_url;
      const opened = openDownloadLink(targetUrl);
      if (!opened) {
        ElMessage.warning("浏览器拦截了新窗口，请允许弹窗后重试打开源 PDF。");
      }
    } catch (caught) {
      ElMessage.error(normalizeApiError(caught).message);
    } finally {
      openingSourcePdf.value = false;
    }
  }

  async function downloadInternalDraft(): Promise<void> {
    if (!jobId.value) {
      return;
    }
    downloadingDraft.value = true;
    try {
      const response = await documentJobsApi.createDownloadUrl(jobId.value);
      const opened = openDownloadLink(response.download_url);
      if (opened) {
        ElMessage.warning("已打开内部草稿 Word 下载链接（仅供内部核对，非正式发布件）。");
      } else {
        ElMessage.warning("浏览器拦截了新窗口，请前往详情页查看下载链接。");
      }
    } catch (caught) {
      ElMessage.error(normalizeApiError(caught).message);
    } finally {
      downloadingDraft.value = false;
    }
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (event.metaKey || event.ctrlKey || event.altKey) {
      return;
    }
    if (options.isOverlayOpen?.() || reviewHistoryOpen.value) {
      return;
    }
    if (isEditableShortcutTarget(event.target)) {
      return;
    }
    const key = event.key.toLowerCase();
    if (key === "j") {
      event.preventDefault();
      void stepBlock(1);
    } else if (key === "k") {
      event.preventDefault();
      void stepBlock(-1);
    }
  }

  watch(
    () => [outlineFilter.problem, outlineFilter.blockType, outlineFilter.severity, outlineFilter.sourcePageIndex],
    () => {
      if (!loading.value && jobId.value) {
        void loadBlocks(false);
      }
    },
  );

  watch(
    () => [route.query.block, route.query.table, route.query.page, route.query.source_page_index],
    () => {
      if (loading.value || !jobId.value) {
        return;
      }
      const target = parseDeepLinkTarget();
      if (!target.blockId && !target.tableId && target.sourcePageIndex === null) {
        return;
      }
      if (target.blockId && target.blockId === selectedBlockId.value && !target.tableId && target.sourcePageIndex === null) {
        return;
      }
      if (target.blockId && blocks.value.some((item) => item.block_id === target.blockId)) {
        void selectBlock(target.blockId, false);
        return;
      }
      void locateBlock(target, { syncQuery: false, silentNotFound: true });
    },
  );

  watch(
    () => reviewForm.status,
    (nextStatus) => {
      if (nextStatus !== "approved") {
        reviewForm.acknowledgeTableSemantics = false;
      }
    },
  );

  watch(jobId, (nextJobId, prevJobId) => {
    if (!nextJobId || nextJobId === prevJobId) {
      return;
    }
    revokeAllTableRefUrls();
    clearPreviewImageCache();
    clearTableFindingsPages();
    issueTablesResponse.value = null;
    issueTablesError.value = null;
    selectedBlockId.value = "";
    blockDetail.value = null;
    reviewHistory.value = null;
    void loadAll(false);
  });

  onMounted(() => {
    if (typeof window !== "undefined") {
      window.addEventListener("keydown", handleKeydown);
    }
    void loadAll(false);
  });

  onBeforeUnmount(() => {
    disposed = true;
    if (typeof window !== "undefined") {
      window.removeEventListener("keydown", handleKeydown);
    }
    revokeAllTableRefUrls();
    clearPreviewImageCache();
  });

  return {
    jobId,
    job,
    quality,
    blocksResponse,
    tablesResponse,
    pagesResponse,
    previewResponse,
    tableReferencesResponse,
    blocks,
    selectedBlockId,
    selectedBlock,
    blockDetail,
    selectedBlockTables,
    selectedBlockReferences,
    availableSourcePages,
    currentSourcePageNumber,
    isTranslationJob,
    languagePair,
    sourceFilename,
    observedSource,
    expectedSource,
    contentSnapshotId,
    outlineFilter,
    reviewForm,
    currentReview,
    tableSemanticsReportSha256,
    tableSemanticsFindingsCount,
    tableSemanticsActionableFindingsCount,
    tableSemanticsReadonlyFindingsCount,
    hasTableSemanticsConflict,
    needsTableSemanticsConfirmation,
    mustTickTableSemanticsToApprove,
    canSubmitReview,
    effectiveActions,
    canRequestNewGeneration,
    newGenerationDisabledReason,
    previewPages,
    hasMoreBlocks,
    hasMoreTables,
    hasMoreIssueTables,
    issueTables,
    issueTablesResponse,
    hasMorePages,
    hasMorePreviewPages,
    activePreviewPageIndex,
    currentPreviewPage,
    currentPreviewImageUrl,
    currentPreviewImageLoading,
    currentPreviewImageError,
    previewZoom,
    tableRefObjectUrls,
    tableRefLoading,
    tableRefErrors,
    tableFindingsPages,
    reviewHistory,
    reviewHistoryOpen,
    reviewHistoryLoading,
    reviewHistoryError,
    loading,
    blocksLoading,
    blockDetailLoading,
    tablesLoadingMore,
    issueTablesLoading,
    pagesLoadingMore,
    previewLoadingMore,
    submittingReview,
    openingSourcePdf,
    downloadingDraft,
    pageError,
    blocksError,
    blockDetailError,
    previewError,
    tablesError,
    issueTablesError,
    pagesError,
    reviewSubmitError,
    reviewConflictActive,
    loadAll,
    loadBlocks,
    locateBlock,
    loadBlockDetail,
    loadMoreTables,
    ensureAllTablesLoaded,
    loadSemanticsIssueTables,
    ensureTableReferenceImageForFragment,
    loadMoreTableFindings,
    loadMoreQualityPages,
    ensureQualityPageLoaded,
    loadMorePreviewPages,
    ensurePreviewPageLoaded,
    selectBlock,
    stepBlock,
    setPreviewPageIndex,
    stepPreviewPage,
    submitReview,
    openReviewHistory,
    loadReviewHistory,
    openSourcePdf,
    downloadInternalDraft,
  };
}

export type DocumentReviewSession = ReturnType<typeof useDocumentReviewSession>;
