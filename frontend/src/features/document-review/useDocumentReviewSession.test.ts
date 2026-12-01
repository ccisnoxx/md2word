// 文件：frontend/src/features/document-review/useDocumentReviewSession.test.ts
// 用途：验证统一文档复核工作台会话的核心契约：表格语义强确认、409 冲突保留、预览映射诚实表达与参考图 ObjectURL 释放。
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createRenderer, nextTick, reactive } from "vue";
import type { Router } from "vue-router";

import { documentJobsApi } from "@/api/documentJobs";
import type {
  DocumentJobResponse,
  DocumentJobTableReferenceListResponse,
  DocumentPreviewResponse,
  DocumentQualityPagesResponse,
  DocumentQualityResponse,
  DocumentQualityTablesResponse,
  DocumentReviewBlockDetailResponse,
  DocumentReviewBlockLocateResponse,
  DocumentReviewBlocksResponse,
} from "@/api/types";
import { useDocumentReviewSession } from "./useDocumentReviewSession";

vi.mock("@/api/documentJobs", () => ({
  documentJobsApi: {
    get: vi.fn(),
    getQuality: vi.fn(),
    listQualityTables: vi.fn(),
    listQualityPages: vi.fn(),
    getPreview: vi.fn(),
    listReviewBlocks: vi.fn(),
    locateReviewBlock: vi.fn(),
    getReviewBlockDetail: vi.fn(),
    listTableReferences: vi.fn(),
    getTableReferenceContentBlob: vi.fn(),
    submitReview: vi.fn(),
    listReviewHistory: vi.fn(),
    createDownloadUrl: vi.fn(),
  },
}));
vi.mock("element-plus", () => ({
  ElMessage: { success: vi.fn(), warning: vi.fn(), error: vi.fn() },
}));

const renderer = createRenderer<object, object>({
  patchProp: () => {},
  insert: () => {},
  remove: () => {},
  createElement: () => ({}),
  createText: () => ({}),
  createComment: () => ({}),
  setText: () => {},
  setElementText: () => {},
  parentNode: () => null,
  nextSibling: () => null,
});

const SHA_A = "a".repeat(64);
const SHA_B = "b".repeat(64);
const SHA_C = "c".repeat(64);
const SNAPSHOT_ID = "d".repeat(64);

const baseSource = {
  generation: 1,
  ir_file_id: "file_ir_1",
  result_file_id: "file_docx_1",
  result_sha256: `sha256:${SHA_A}`,
  file_review_source_revision: 2,
  receipt_sha256: `sha256:${SHA_B}`,
};

function makeJob(mode: DocumentJobResponse["mode"] = "direct_pdf_to_word"): DocumentJobResponse {
  return {
    id: "job_review_1",
    status: "succeeded",
    stage: "completed",
    mode,
    retry_count: 1,
    source_file_id: "file_pdf_1",
    result_file_id: "file_docx_1",
    document_ir_file_id: "file_ir_1",
    source_document_ir_file_id: "file_ir_1",
    quality_status: "warning",
    review_status: "unreviewed",
    delivery_status: "internal_draft",
    request_snapshot: { source_file: { original_filename: "OPA228.pdf" } },
    available_actions: {
      download: { enabled: true },
      retry: { enabled: false },
      cancel: { enabled: false },
      archive: { enabled: true },
      unarchive: { enabled: false },
      clone: { enabled: true },
      delete: { enabled: false },
      publish: { enabled: false },
      new_generation: { enabled: true },
    },
  } as unknown as DocumentJobResponse;
}

function makeQuality(): DocumentQualityResponse {
  return {
    job_id: "job_review_1",
    source: baseSource,
    states: {
      execution_status: "succeeded",
      quality_status: "warning",
      review_status: "unreviewed",
      delivery_status: "internal_draft",
    },
    summary: { quality_flags: [], layout_quality_flags: [], blocking_quality_flags: [], unknown_flag_count: 0 },
    producers: { items: [], unknown_producer_count: 0 },
    review: {
      status: "unreviewed",
      current_record_id: null,
      sequence: 0,
      issue_type: null,
      note: null,
      reviewed_by: null,
      reviewed_at: null,
      binding: null,
      validity_reason: "table_semantics_confirmation_required",
      quality: null,
    },
    available_actions: makeJob().available_actions as DocumentQualityResponse["available_actions"],
  };
}

function makeTables(withFinding = true): DocumentQualityTablesResponse {
  return {
    job_id: "job_review_1",
    source: baseSource,
    availability: "available",
    reason_code: null,
    report: {
      schema_version: "table-evidence/v1",
      report_file_id: "file_tbl_report",
      report_sha256: SHA_C,
      coverage: "complete",
      status: "warning",
      counts: {},
    },
    items: withFinding
      ? [
          {
            table_id: "tbl_04",
            logical_group_id: "lg_04",
            member_block_ids: ["blk_04"],
            anchor_block_id: "blk_04",
            source_spans: [],
            source_grid: { rows: 6, columns: 4, header_rows: [0], rowspan_count: 0, colspan_count: 1 },
            references: [],
            outputs: [],
            placeholders: [],
            render_state: "native",
            flags: [],
            unknown_flag_count: 0,
            status: "warning",
            value_column_findings: [
              {
                finding_id: "find_1",
                code: "table_semantics:value_column_span_ambiguous",
                fragment_id: "frag_1",
                cell_id: "cell_1",
                source_page_index: 2,
                source_row_index: 3,
                column: 1,
                end_column: 3,
                columns: [
                  { column: 1, label: "MIN", group_start_column: 1 },
                  { column: 2, label: "TYP", group_start_column: 1 },
                ],
                value: "1.5",
                unit: "mV",
                manual_review_required: true,
              },
            ],
            unresolved_value_columns: [],
          },
        ]
      : [],
    next_cursor: null,
  };
}

function makeBlocks(): DocumentReviewBlocksResponse {
  return {
    job_id: "job_review_1",
    source: baseSource,
    content_snapshot: {
      snapshot_id: SNAPSHOT_ID,
      source_pdf_file_id: "file_pdf_1",
      source_ir_file_id: "file_ir_1",
      final_ir_file_id: null,
      preview_run_id: "prev_1",
      preview_revision: 1,
      preview_attempt: 1,
      basis: "final",
      source_content: { availability: "available", reason_code: null },
      target_content: { availability: "available", reason_code: null },
      translation: { availability: "not_applicable", reason_code: null },
      preview: { availability: "available", reason_code: null },
      mapping: { availability: "available", reason_code: null },
      tables: { availability: "available", reason_code: null },
    },
    availability: "available",
    reason_code: null,
    total: 2,
    items: [
      {
        block_id: "blk_04",
        order: 4,
        block_type: "table",
        source_type: "table",
        excerpt: "Electrical Characteristics",
        source_spans: [
          {
            source_page_index: 2,
            bbox: null,
            page_width: null,
            page_height: null,
            coordinate_unit: "mineru",
            coordinate_verified: false,
            reason_code: "coordinate_space_unverified",
            fragment_id: "frag_1",
          },
        ],
        location: {
          kind: "single_page",
          preview_page_index: 3,
          confidence: "high",
          reason_code: null,
          bookmark_label: null,
          disposition: "rendered",
          representative_block_id: null,
          fallback_page_index: null,
          fallback_block_id: null,
          provenance_status: "verified_ir205",
        },
        flags: [{ code: "table_continuation_uncertain", severity: "warning", table_id: "tbl_04" }],
        table_ids: ["tbl_04"],
      },
      {
        block_id: "blk_05",
        order: 5,
        block_type: "paragraph",
        source_type: "text",
        excerpt: "Note 1",
        source_spans: [
          {
            source_page_index: 4,
            bbox: null,
            page_width: null,
            page_height: null,
            coordinate_unit: "mineru",
            coordinate_verified: false,
            reason_code: "coordinate_space_unverified",
            fragment_id: null,
          },
        ],
        location: {
          kind: "unavailable",
          preview_page_index: null,
          confidence: "none",
          reason_code: "mapping_missing",
          bookmark_label: null,
          disposition: "not_emitted",
          representative_block_id: null,
          fallback_page_index: 1,
          fallback_block_id: null,
          provenance_status: "unavailable",
        },
        flags: [],
        table_ids: [],
      },
    ],
    next_cursor: null,
  };
}

function makePreview(status: DocumentPreviewResponse["status"] = "succeeded"): DocumentPreviewResponse {
  return {
    job_id: "job_review_1",
    source: baseSource,
    status,
    availability: status === "succeeded" ? "available" : "disabled",
    reason_code: status === "succeeded" ? null : "preview_disabled",
    run: null,
    pdf_file_id: null,
    page_count: status === "succeeded" ? 4 : null,
    items: status === "succeeded"
      ? [
          { file_id: "prev_p0", page_index: 0, width: 800, height: 1130 },
          { file_id: "prev_p3", page_index: 3, width: 800, height: 1130 },
        ]
      : [],
    next_cursor: null,
  };
}

function makePages(): DocumentQualityPagesResponse {
  return {
    job_id: "job_review_1",
    source: baseSource,
    availability: "available",
    reason_code: null,
    report: null,
    items: [],
    next_cursor: null,
  };
}

function makeTableRefs(): DocumentJobTableReferenceListResponse {
  return {
    job_id: "job_review_1",
    generation: 1,
    ir_file_id: "file_ir_1",
    evidence_status: "registered",
    items: [
      {
        block_id: "blk_04",
        fragment_id: "frag_1",
        logical_group_id: "lg_04",
        page_index: 2,
        bbox: null,
        asset_id: "asset_1",
        file_id: "file_ref_1",
        source_status: "valid",
        availability: "available",
        mime_type: "image/png",
        checksum_sha256: `sha256:${SHA_A}`,
        size_bytes: 1024,
        warning_codes: [],
        display_supported: true,
        content_path: "/api/v1/document-jobs/job_review_1/table-references/asset_1/content?generation=1&ir_file_id=file_ir_1",
      },
    ],
  };
}

function makeBlockDetail(blockId = "blk_04"): DocumentReviewBlockDetailResponse {
  const blocks = makeBlocks();
  const block = blocks.items.find((item) => item.block_id === blockId) || blocks.items[0];
  return {
    job_id: "job_review_1",
    source: baseSource,
    content_snapshot: blocks.content_snapshot,
    block,
    items: [
      {
        kind: "text",
        side: "target",
        field: "text",
        offset: 0,
        text: "Electrical Characteristics Table",
        truncated: false,
      },
    ],
    next_cursor: null,
  };
}

const disposers: Array<() => void> = [];

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(documentJobsApi.get).mockResolvedValue(makeJob());
  vi.mocked(documentJobsApi.getQuality).mockResolvedValue(makeQuality());
  vi.mocked(documentJobsApi.listQualityTables).mockResolvedValue(makeTables(true));
  vi.mocked(documentJobsApi.listQualityPages).mockResolvedValue(makePages());
  vi.mocked(documentJobsApi.getPreview).mockResolvedValue(makePreview("succeeded"));
  vi.mocked(documentJobsApi.listReviewBlocks).mockResolvedValue(makeBlocks());
  vi.mocked(documentJobsApi.listTableReferences).mockResolvedValue(makeTableRefs());
  vi.mocked(documentJobsApi.getReviewBlockDetail).mockImplementation(async (_jobId, blockId) => makeBlockDetail(blockId));
  vi.mocked(documentJobsApi.createDownloadUrl).mockResolvedValue({
    download_url: "https://example.test/preview.png",
    expires_at: "2026-12-01T00:00:00Z",
    file: { original_filename: "preview.png" },
  } as never);
  vi.mocked(documentJobsApi.getTableReferenceContentBlob).mockResolvedValue(new Blob(["png"], { type: "image/png" }));
});

afterEach(() => {
  disposers.splice(0).forEach((dispose) => dispose());
  vi.unstubAllGlobals();
});

describe("useDocumentReviewSession", () => {
  it("强制批准时勾选表格语义报告摘要，非批准自动清除，并在 409 冲突时保留用户输入", async () => {
    const createObjectURL = vi.fn(() => "blob:table-ref-1");
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", { createObjectURL, revokeObjectURL });
    vi.stubGlobal("window", Object.assign(new EventTarget(), {}));

    const route = reactive({ params: { jobId: "job_review_1" }, query: {}, fullPath: "/jobs/job_review_1/review" });
    const router = { push: vi.fn(), replace: vi.fn() } as unknown as Router;

    let session!: ReturnType<typeof useDocumentReviewSession>;
    const app = renderer.createApp({
      setup() {
        session = useDocumentReviewSession(route, router);
        return () => null;
      },
    });
    app.mount({});
    disposers.push(() => app.unmount());

    await vi.waitFor(() => expect(session.blockDetail.value).not.toBeNull());
    await vi.waitFor(() => expect(createObjectURL).toHaveBeenCalledTimes(1));

    // direct 模式翻译隔离与预览页精确同步（preview_page_index=3，而非 source_page_index=2）
    expect(session.isTranslationJob.value).toBe(false);
    expect(session.activePreviewPageIndex.value).toBe(3);

    // 切到 location.kind=unavailable 的块时，绝不把 source_page_index=4 冒充为 Word 预览页
    await session.selectBlock("blk_05");
    expect(session.activePreviewPageIndex.value).toBe(3);

    // 批准前存在表格语义发现 -> 未勾选前禁止提交
    session.reviewForm.status = "approved";
    session.reviewForm.note = "已核对全部表格";
    await nextTick();
    expect(session.mustTickTableSemanticsToApprove.value).toBe(true);
    expect(session.canSubmitReview.value).toBe(false);

    // 勾选后可提交并附带 report_sha256
    session.reviewForm.acknowledgeTableSemantics = true;
    await nextTick();
    expect(session.canSubmitReview.value).toBe(true);

    // 模拟 409 来源冲突 -> 保留用户输入，不覆盖草稿
    vi.mocked(documentJobsApi.submitReview).mockRejectedValueOnce({
      status: 409,
      code: "conflict",
      message: "复核提交条件已变化，请重新读取。",
      raw: {},
    });
    const conflictOk = await session.submitReview();
    expect(conflictOk).toBe(false);
    expect(session.reviewConflictActive.value).toBe(true);
    expect(session.reviewForm.status).toBe("approved");
    expect(session.reviewForm.note).toBe("已核对全部表格");
    expect(documentJobsApi.submitReview).toHaveBeenCalledWith("job_review_1", {
      status: "approved",
      issue_type: null,
      note: "已核对全部表格",
      expected_source: {
        generation: baseSource.generation,
        result_file_id: baseSource.result_file_id,
        result_sha256: baseSource.result_sha256,
        file_review_source_revision: baseSource.file_review_source_revision,
        receipt_sha256: baseSource.receipt_sha256,
      },
      acknowledged_table_semantics_report_sha256: SHA_C,
    });

    // 切换为 needs_fix 后自动清除 acknowledged_table_semantics_report_sha256，遵守后端非批准禁传规则
    session.reviewForm.status = "needs_fix";
    await nextTick();
    expect(session.reviewForm.acknowledgeTableSemantics).toBe(false);
    vi.mocked(documentJobsApi.submitReview).mockResolvedValueOnce({
      job_id: "job_review_1",
      accepted_record_id: "rev_2",
      accepted_sequence: 1,
      source: baseSource,
      review: { ...makeQuality().review, status: "needs_fix", sequence: 1, validity_reason: null },
      available_actions: makeQuality().available_actions,
    });
    const ok = await session.submitReview();
    expect(ok).toBe(true);
    const secondCallPayload = vi.mocked(documentJobsApi.submitReview).mock.calls[1][1];
    expect(secondCallPayload.acknowledged_table_semantics_report_sha256).toBeUndefined();

    // 卸载时自动 revokeObjectURL 释放内存
    app.unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:table-ref-1");
  });

  it("预览未启用时优雅降级且不中断块详情与复核提交", async () => {
    vi.stubGlobal("window", Object.assign(new EventTarget(), {}));
    vi.mocked(documentJobsApi.getPreview).mockResolvedValueOnce(makePreview("disabled"));
    vi.mocked(documentJobsApi.listQualityTables).mockResolvedValueOnce(makeTables(false));

    const route = reactive({ params: { jobId: "job_review_1" }, query: {}, fullPath: "/jobs/job_review_1/review" });
    const router = { push: vi.fn(), replace: vi.fn() } as unknown as Router;

    let session!: ReturnType<typeof useDocumentReviewSession>;
    const app = renderer.createApp({
      setup() {
        session = useDocumentReviewSession(route, router);
        return () => null;
      },
    });
    app.mount({});
    disposers.push(() => app.unmount());

    await vi.waitFor(() => expect(session.blockDetail.value).not.toBeNull());
    expect(session.previewResponse.value?.status).toBe("disabled");
    expect(session.previewPages.value).toHaveLength(0);
    expect(session.pageError.value).toBeNull();
  });

  it("前 100 张表无问题时仍消费整份报告级语义确认并支持抽屉多页续拉与 409 冲突阻断", async () => {
    vi.stubGlobal("window", Object.assign(new EventTarget(), {}));
    const qualityWithoutConflict = makeQuality();
    qualityWithoutConflict.review.validity_reason = null;
    qualityWithoutConflict.table_semantics_confirmation_required = true;
    qualityWithoutConflict.required_table_semantics_report_sha256 = SHA_C;

    const cleanTable = {
      ...makeTables(true).items[0],
      table_id: "tbl_01",
      logical_group_id: "lg_01",
      member_block_ids: ["blk_01"],
      anchor_block_id: "blk_01",
      value_column_findings: [],
      unresolved_value_columns: [],
    };
    const tailTable = {
      ...makeTables(true).items[0],
      table_id: "tbl_105",
      logical_group_id: "lg_105",
      member_block_ids: ["blk_105"],
      anchor_block_id: "blk_105",
    };

    const page1Tables: DocumentQualityTablesResponse = {
      ...makeTables(false),
      report: {
        ...makeTables(false).report!,
        table_semantics_confirmation_required: true,
        table_semantics_findings_count: 1,
      },
      items: [cleanTable],
      next_cursor: "cur_tables_2",
    };
    const page2Tables: DocumentQualityTablesResponse = {
      ...page1Tables,
      items: [tailTable],
      next_cursor: null,
    };

    vi.mocked(documentJobsApi.getQuality).mockResolvedValue(qualityWithoutConflict);
    vi.mocked(documentJobsApi.listQualityTables)
      .mockResolvedValueOnce(page1Tables)
      .mockResolvedValueOnce(page2Tables);

    const route = reactive({ params: { jobId: "job_review_1" }, query: {}, fullPath: "/jobs/job_review_1/review" });
    const router = { push: vi.fn(), replace: vi.fn() } as unknown as Router;

    let session!: ReturnType<typeof useDocumentReviewSession>;
    const app = renderer.createApp({
      setup() {
        session = useDocumentReviewSession(route, router);
        return () => null;
      },
    });
    app.mount({});
    disposers.push(() => app.unmount());

    await vi.waitFor(() => expect(session.blockDetail.value).not.toBeNull());

    // 仅加载第 1 页干净表时，仍按整份报告级状态展示确认项并携带权威摘要，批准不再卡死。
    expect(session.hasMoreTables.value).toBe(true);
    expect(session.tableSemanticsFindingsCount.value).toBe(1);
    expect(session.needsTableSemanticsConfirmation.value).toBe(true);
    expect(session.tableSemanticsReportSha256.value).toBe(SHA_C);

    session.reviewForm.status = "approved";
    await nextTick();
    expect(session.mustTickTableSemanticsToApprove.value).toBe(true);
    expect(session.canSubmitReview.value).toBe(false);

    session.reviewForm.acknowledgeTableSemantics = true;
    await nextTick();
    expect(session.canSubmitReview.value).toBe(true);

    // 打开核定抽屉前续拉剩余游标，完整合并第 101+ 张表。
    const loadedAll = await session.ensureAllTablesLoaded();
    expect(loadedAll).toBe(true);
    expect(session.hasMoreTables.value).toBe(false);
    expect(session.tablesResponse.value?.items.map((item) => item.table_id)).toEqual(["tbl_01", "tbl_105"]);
    expect(documentJobsApi.listQualityTables).toHaveBeenNthCalledWith(2, "job_review_1", {
      limit: 100,
      cursor: "cur_tables_2",
    });

    // 若续拉遭遇 409 quality_source_changed，返回 false 并暴露 tablesError。
    session.tablesResponse.value = { ...page1Tables };
    vi.mocked(documentJobsApi.listQualityTables).mockRejectedValueOnce({
      status: 409,
      code: "conflict",
      reason_code: "quality_source_changed",
      message: "质量分页来源已变化，请重新读取。",
      raw: {},
    });
    const failedAll = await session.ensureAllTablesLoaded();
    expect(failedAll).toBe(false);
    expect(session.tablesError.value?.status).toBe(409);
    expect(session.hasMoreTables.value).toBe(true);
  });

  it("跨第 100 页翻页与按块跳转时自动消费 preview 与 quality/pages 游标", async () => {
    vi.stubGlobal("window", Object.assign(new EventTarget(), {}));
    const blocks = makeBlocks();
    blocks.items[0].location.preview_page_index = 99;
    blocks.items.push({
      ...blocks.items[0],
      block_id: "blk_120",
      order: 120,
      location: {
        ...blocks.items[0].location,
        preview_page_index: 120,
      },
    });

    const previewPage1: DocumentPreviewResponse = {
      ...makePreview("succeeded"),
      page_count: 125,
      items: [
        { file_id: "prev_p0", page_index: 0, width: 800, height: 1130 },
        { file_id: "prev_p99", page_index: 99, width: 800, height: 1130 },
      ],
      next_cursor: "cur_preview_2",
    };
    const previewPage2: DocumentPreviewResponse = {
      ...previewPage1,
      items: [
        { file_id: "prev_p100", page_index: 100, width: 800, height: 1130 },
        { file_id: "prev_p120", page_index: 120, width: 800, height: 1130 },
      ],
      next_cursor: null,
    };

    const qualityPages1: DocumentQualityPagesResponse = {
      ...makePages(),
      items: [
        {
          preview_page_index: 0,
          rules: {},
          flags: [],
          unknown_flag_count: 0,
          manual_checks: [],
          block_candidates: [],
        },
        {
          preview_page_index: 99,
          rules: {},
          flags: [],
          unknown_flag_count: 0,
          manual_checks: [],
          block_candidates: [],
        },
      ],
      next_cursor: "cur_pages_2",
    };
    const qualityPages2: DocumentQualityPagesResponse = {
      ...qualityPages1,
      items: [
        {
          preview_page_index: 100,
          rules: {},
          flags: [],
          unknown_flag_count: 0,
          manual_checks: [],
          block_candidates: [],
        },
        {
          preview_page_index: 120,
          rules: {},
          flags: [],
          unknown_flag_count: 0,
          manual_checks: [],
          block_candidates: [],
        },
      ],
      next_cursor: null,
    };

    vi.mocked(documentJobsApi.listReviewBlocks).mockResolvedValue(blocks);
    vi.mocked(documentJobsApi.getPreview)
      .mockResolvedValueOnce(previewPage1)
      .mockResolvedValueOnce(previewPage2);
    vi.mocked(documentJobsApi.listQualityPages)
      .mockResolvedValueOnce(qualityPages1)
      .mockResolvedValueOnce(qualityPages2);

    const route = reactive({ params: { jobId: "job_review_1" }, query: {}, fullPath: "/jobs/job_review_1/review" });
    const router = { push: vi.fn(), replace: vi.fn() } as unknown as Router;

    let session!: ReturnType<typeof useDocumentReviewSession>;
    const app = renderer.createApp({
      setup() {
        session = useDocumentReviewSession(route, router);
        return () => null;
      },
    });
    app.mount({});
    disposers.push(() => app.unmount());

    await vi.waitFor(() => expect(session.blockDetail.value).not.toBeNull());
    expect(session.activePreviewPageIndex.value).toBe(99);
    expect(session.hasMorePreviewPages.value).toBe(true);
    expect(session.hasMorePages.value).toBe(true);

    // 在第 100 页（index=99）点下一页时，自动续拉 preview 第 2 页并同步续拉 quality/pages 第 2 页。
    await session.stepPreviewPage(1);
    expect(session.activePreviewPageIndex.value).toBe(100);
    expect(session.hasMorePreviewPages.value).toBe(false);
    expect(documentJobsApi.getPreview).toHaveBeenNthCalledWith(2, "job_review_1", {
      limit: 100,
      cursor: "cur_preview_2",
    });
    await vi.waitFor(() =>
      expect(session.pagesResponse.value?.items.some((item) => item.preview_page_index === 100)).toBe(true),
    );
    expect(session.hasMorePages.value).toBe(false);

    // 跳转到第 121 页（index=120）的块时直接定位并保持匹配。
    await session.selectBlock("blk_120");
    expect(session.activePreviewPageIndex.value).toBe(120);
  });

  it("直接跳转到第 101+ 页的块时自动按需续拉 preview 与 quality/pages", async () => {
    vi.stubGlobal("window", Object.assign(new EventTarget(), {}));
    const blocks = makeBlocks();
    blocks.items[0].location.preview_page_index = 0;
    blocks.items.push({
      ...blocks.items[0],
      block_id: "blk_120",
      order: 120,
      location: {
        ...blocks.items[0].location,
        preview_page_index: 120,
      },
    });
    const previewPage1: DocumentPreviewResponse = {
      ...makePreview("succeeded"),
      page_count: 125,
      items: [{ file_id: "prev_p0", page_index: 0, width: 800, height: 1130 }],
      next_cursor: "cur_preview_2",
    };
    const previewPage2: DocumentPreviewResponse = {
      ...previewPage1,
      items: [{ file_id: "prev_p120", page_index: 120, width: 800, height: 1130 }],
      next_cursor: null,
    };
    const qualityPages1: DocumentQualityPagesResponse = {
      ...makePages(),
      items: [
        {
          preview_page_index: 0,
          rules: {},
          flags: [],
          unknown_flag_count: 0,
          manual_checks: [],
          block_candidates: [],
        },
      ],
      next_cursor: "cur_pages_2",
    };
    const qualityPages2: DocumentQualityPagesResponse = {
      ...qualityPages1,
      items: [
        {
          preview_page_index: 120,
          rules: {},
          flags: [],
          unknown_flag_count: 0,
          manual_checks: [],
          block_candidates: [],
        },
      ],
      next_cursor: null,
    };

    vi.mocked(documentJobsApi.listReviewBlocks).mockResolvedValue(blocks);
    vi.mocked(documentJobsApi.getPreview)
      .mockResolvedValueOnce(previewPage1)
      .mockResolvedValueOnce(previewPage2);
    vi.mocked(documentJobsApi.listQualityPages)
      .mockResolvedValueOnce(qualityPages1)
      .mockResolvedValueOnce(qualityPages2);

    const route = reactive({ params: { jobId: "job_review_1" }, query: {}, fullPath: "/jobs/job_review_1/review" });
    const router = { push: vi.fn(), replace: vi.fn() } as unknown as Router;

    let session!: ReturnType<typeof useDocumentReviewSession>;
    const app = renderer.createApp({
      setup() {
        session = useDocumentReviewSession(route, router);
        return () => null;
      },
    });
    app.mount({});
    disposers.push(() => app.unmount());

    await vi.waitFor(() => expect(session.blockDetail.value).not.toBeNull());
    expect(session.activePreviewPageIndex.value).toBe(0);

    await session.selectBlock("blk_120");
    expect(session.activePreviewPageIndex.value).toBe(120);
    await vi.waitFor(() =>
      expect(session.pagesResponse.value?.items.some((item) => item.preview_page_index === 120)).toBe(true),
    );
  });

  it("表格摘要损坏导致后端要求确认但未给出摘要时禁止直接批准", async () => {
    vi.stubGlobal("window", Object.assign(new EventTarget(), {}));
    const corruptedQuality = makeQuality();
    corruptedQuality.review.validity_reason = null;
    corruptedQuality.table_semantics_confirmation_required = true;
    corruptedQuality.required_table_semantics_report_sha256 = undefined;
    corruptedQuality.producers = {
      items: [
        {
          producer: "table_evidence",
          schema_version: "table-evidence/v1",
          quality_status: "warning",
          evaluation_state: null,
          availability: "available",
          coverage: "complete",
          report_sha256: SHA_C,
          reason_code: null,
          counts: {},
          flags: [],
          unknown_flag_count: 0,
        },
      ],
      unknown_producer_count: 0,
    };

    const unavailableTables: DocumentQualityTablesResponse = {
      ...makeTables(false),
      availability: "unavailable",
      reason_code: "table_evidence_integrity",
      report: null,
      items: [],
    };

    vi.mocked(documentJobsApi.getQuality).mockResolvedValue(corruptedQuality);
    vi.mocked(documentJobsApi.listQualityTables).mockResolvedValue(unavailableTables);

    const route = reactive({ params: { jobId: "job_review_1" }, query: {}, fullPath: "/jobs/job_review_1/review" });
    const router = { push: vi.fn(), replace: vi.fn() } as unknown as Router;

    let session!: ReturnType<typeof useDocumentReviewSession>;
    const app = renderer.createApp({
      setup() {
        session = useDocumentReviewSession(route, router);
        return () => null;
      },
    });
    app.mount({});
    disposers.push(() => app.unmount());

    await vi.waitFor(() => expect(session.blockDetail.value).not.toBeNull());
    session.reviewForm.status = "approved";
    session.reviewForm.acknowledgeTableSemantics = true;
    await nextTick();

    expect(session.needsTableSemanticsConfirmation.value).toBe(true);
    expect(session.tableSemanticsReportSha256.value).toBeNull();
    expect(session.canSubmitReview.value).toBe(false);
  });

  it("深链接 ?block= 直达首屏外目标块、消费全文档源页列表并支持 J 键触底自动续拉", async () => {
    vi.stubGlobal("window", Object.assign(new EventTarget(), {}));
    const baseBlocks = makeBlocks();
    const block120 = {
      ...baseBlocks.items[0],
      block_id: "blk_120",
      order: 120,
      excerpt: "Page 120 Electrical Table",
      source_spans: [{ ...baseBlocks.items[0].source_spans[0], source_page_index: 119 }],
      location: { ...baseBlocks.items[0].location, preview_page_index: 3 },
    };
    const block121 = {
      ...baseBlocks.items[1],
      block_id: "blk_121",
      order: 121,
      excerpt: "Next page first block",
    };

    const locatedResponse: DocumentReviewBlockLocateResponse = {
      job_id: "job_review_1",
      source: baseSource,
      content_snapshot: baseBlocks.content_snapshot,
      block: block120,
      index_in_filtered: 120,
      total: 150,
      window_start: 100,
      page_cursor: "cur_100",
      next_cursor: "cur_121",
      prev_block_id: "blk_119",
      next_block_id: "blk_121",
      available_source_pages: [0, 15, 119, 149],
      problem_counts: { flagged: 3, blocker: 1, warning: 2, info: 0 },
      review_manifest_sha256: SHA_A,
      window_items: [block120],
    };

    vi.mocked(documentJobsApi.locateReviewBlock).mockResolvedValueOnce(locatedResponse);
    vi.mocked(documentJobsApi.listReviewBlocks).mockResolvedValueOnce({
      ...baseBlocks,
      total: 150,
      items: [block121],
      next_cursor: null,
      available_source_pages: [0, 15, 119, 149],
    });
    vi.mocked(documentJobsApi.getReviewBlockDetail).mockImplementation(async (_jobId, blockId) => ({
      ...makeBlockDetail(blockId),
      block: blockId === "blk_120" ? block120 : block121,
    }));

    const route = reactive({
      params: { jobId: "job_review_1" },
      query: { block: "blk_120" } as Record<string, string>,
      fullPath: "/jobs/job_review_1/review?block=blk_120",
    });
    const router = { push: vi.fn(), replace: vi.fn() } as unknown as Router;

    let session!: ReturnType<typeof useDocumentReviewSession>;
    const app = renderer.createApp({
      setup() {
        session = useDocumentReviewSession(route, router);
        return () => null;
      },
    });
    app.mount({});
    disposers.push(() => app.unmount());

    await vi.waitFor(() => expect(session.selectedBlockId.value).toBe("blk_120"));
    expect(documentJobsApi.locateReviewBlock).toHaveBeenCalledWith(
      "job_review_1",
      expect.objectContaining({ block_id: "blk_120", limit: 50 }),
    );
    expect(session.availableSourcePages.value).toEqual([0, 15, 119, 149]);
    expect(session.hasMoreBlocks.value).toBe(true);

    // 到达当前窗口末块时按 J（stepBlock(1)）自动续拉下一页并选中 blk_121。
    await session.stepBlock(1);
    expect(documentJobsApi.listReviewBlocks).toHaveBeenCalledWith(
      "job_review_1",
      expect.objectContaining({ cursor: "cur_121", limit: 50 }),
    );
    expect(session.selectedBlockId.value).toBe("blk_121");
    expect(session.hasMoreBlocks.value).toBe(false);
  });

  it("核定抽屉走服务端过滤问题表流、按需拉取参考图、分页加载超大表发现，并分离可操作/只读语义计数", async () => {
    const createObjectURL = vi.fn(() => "blob:late-ref-1");
    const revokeObjectURL = vi.fn();
    vi.stubGlobal("URL", { createObjectURL, revokeObjectURL });
    vi.stubGlobal("window", Object.assign(new EventTarget(), {}));

    const readonlyOnlyTables: DocumentQualityTablesResponse = {
      ...makeTables(false),
      report: {
        ...makeTables(false).report!,
        table_semantics_confirmation_required: true,
        table_semantics_findings_count: 3,
        table_semantics_actionable_findings_count: 0,
        table_semantics_readonly_findings_count: 3,
      },
      items: [],
      next_cursor: "cur_all_2",
    };

    const filteredPage1: DocumentQualityTablesResponse = {
      ...makeTables(true),
      items: [
        {
          ...makeTables(true).items[0],
          table_id: "tbl_2100",
          anchor_block_id: "blk_2100",
        },
      ],
      next_cursor: "cur_issue_2",
    };
    const filteredPage2: DocumentQualityTablesResponse = {
      ...makeTables(true),
      items: [
        {
          ...makeTables(true).items[0],
          table_id: "tbl_2150",
          anchor_block_id: "blk_2150",
        },
      ],
      next_cursor: null,
    };
    const findingsPage1: DocumentQualityTablesResponse = {
      ...makeTables(true),
      items: [
        {
          ...makeTables(true).items[0],
          table_id: "tbl_giant",
          value_column_findings: [
            { ...makeTables(true).items[0].value_column_findings![0], finding_id: "find_extra_1" },
          ],
          unresolved_value_columns: [],
        },
      ],
      next_cursor: null,
      findings_next_cursor: "cur_findings_2",
    };

    vi.mocked(documentJobsApi.listQualityTables)
      .mockResolvedValueOnce(readonlyOnlyTables) // 初始 loadAll
      .mockResolvedValueOnce(filteredPage1)      // loadSemanticsIssueTables(false)
      .mockResolvedValueOnce(filteredPage2)      // loadSemanticsIssueTables(true)
      .mockResolvedValueOnce(findingsPage1);     // loadMoreTableFindings("tbl_giant")

    vi.mocked(documentJobsApi.listTableReferences).mockResolvedValueOnce({
      ...makeTableRefs(),
      items: [
        {
          ...makeTableRefs().items[0],
          block_id: "blk_2100",
          fragment_id: "frag_late",
          content_path: "/api/v1/document-jobs/job_review_1/table-references/late/content?generation=1&ir_file_id=file_ir_1",
        },
      ],
    });

    const route = reactive({ params: { jobId: "job_review_1" }, query: {}, fullPath: "/jobs/job_review_1/review" });
    const router = { push: vi.fn(), replace: vi.fn() } as unknown as Router;

    let session!: ReturnType<typeof useDocumentReviewSession>;
    const app = renderer.createApp({
      setup() {
        session = useDocumentReviewSession(route, router);
        return () => null;
      },
    });
    app.mount({});
    disposers.push(() => app.unmount());

    await vi.waitFor(() => expect(session.blockDetail.value).not.toBeNull());

    // P2-08：可操作 0 / 只读 3 分离统计直接消费服务端 report
    expect(session.tableSemanticsFindingsCount.value).toBe(3);
    expect(session.tableSemanticsActionableFindingsCount.value).toBe(0);
    expect(session.tableSemanticsReadonlyFindingsCount.value).toBe(3);

    // P2-07：核定抽屉独立按 finding_code + include_cell_grid=false 服务端过滤分页
    const firstIssueBatch = await session.loadSemanticsIssueTables(false);
    expect(firstIssueBatch?.map((t) => t.table_id)).toEqual(["tbl_2100"]);
    expect(session.hasMoreIssueTables.value).toBe(true);
    expect(documentJobsApi.listQualityTables).toHaveBeenNthCalledWith(2, "job_review_1", {
      finding_code: "value_column_span_ambiguous",
      include_cell_grid: false,
      limit: 100,
    });

    const secondIssueBatch = await session.loadSemanticsIssueTables(true);
    expect(secondIssueBatch?.map((t) => t.table_id)).toEqual(["tbl_2150"]);
    expect(session.hasMoreIssueTables.value).toBe(false);
    expect(documentJobsApi.listQualityTables).toHaveBeenNthCalledWith(3, "job_review_1", {
      finding_code: "value_column_span_ambiguous",
      include_cell_grid: false,
      limit: 100,
      cursor: "cur_issue_2",
    });

    // 抽屉切换至未在主工作台点选过的深页片段时按需加载参考图并在卸载时释放
    await session.ensureTableReferenceImageForFragment("frag_late");
    expect(documentJobsApi.getTableReferenceContentBlob).toHaveBeenCalledWith(
      "/api/v1/document-jobs/job_review_1/table-references/late/content?generation=1&ir_file_id=file_ir_1",
    );
    expect(
      session.tableRefObjectUrls[
        "/api/v1/document-jobs/job_review_1/table-references/late/content?generation=1&ir_file_id=file_ir_1"
      ],
    ).toBe("blob:late-ref-1");

    // P1-06：超大单表按需分页展开发现
    await session.loadMoreTableFindings("tbl_giant");
    expect(documentJobsApi.listQualityTables).toHaveBeenNthCalledWith(4, "job_review_1", {
      table_id: "tbl_giant",
      include_cell_grid: false,
      findings_limit: 100,
    });
    expect(session.tableFindingsPages["tbl_giant"]?.valueColumnFindings.map((f) => f.finding_id)).toEqual([
      "find_extra_1",
    ]);
    expect(session.tableFindingsPages["tbl_giant"]?.nextCursor).toBe("cur_findings_2");

    app.unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:late-ref-1");
  });
});
