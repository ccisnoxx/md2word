// 文件：frontend/src/features/document-review/tableValueColumnReview.test.ts
// 用途：验证表格值列人工核定强身份绑定、禁止 pdf_binding、去猜测原子 JSON 导入与幂等 503 对账。
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ref } from "vue";

import { documentJobsApi } from "@/api/documentJobs";
import { filesApi } from "@/api/files";
import type { DocumentQualityTableItemResponse, ReviewExpectedSourceRequest } from "@/api/types";
import {
  applyProvenanceJsonToDrafts,
  buildInitialFragmentDrafts,
  validateAndBuildTableValueReviews,
} from "./tableValueColumnReview";
import { useTableValueColumnReview } from "./useTableValueColumnReview";

vi.mock("@/api/documentJobs", () => ({
  documentJobsApi: {
    requestNewGeneration: vi.fn(),
    getGenerationRequest: vi.fn(),
  },
}));
vi.mock("@/api/files", () => ({
  filesApi: {
    get: vi.fn(),
  },
}));
vi.mock("element-plus", () => ({
  ElMessage: { success: vi.fn(), warning: vi.fn(), error: vi.fn() },
}));

const HEX_1 = "1".repeat(64);
const HEX_2 = "2".repeat(64);
const HEX_3 = "3".repeat(64);
const HEX_4 = "4".repeat(64);
const HEX_5 = "5".repeat(64);
const HEX_6 = "6".repeat(64);
const REPORT_SHA = "a".repeat(64);
const STALE_REPORT_SHA = "b".repeat(64);

function makeTableFixture(options: {
  tableId: string;
  fragmentId: string;
  findingId: string;
  cellId: string;
  pageIndex: number;
  rowIndex: number;
  cellIndex: number;
  value: string;
  jsonPointer?: string;
  rawHtmlSha256?: string;
  cellSha256?: string;
  sourcePdfSha256?: string | null;
  includeBinding?: boolean;
  reportSha256?: string;
  generation?: number;
}): DocumentQualityTableItemResponse {
  const {
    tableId,
    fragmentId,
    findingId,
    cellId,
    pageIndex,
    rowIndex,
    cellIndex,
    value,
    jsonPointer = "/2/0",
    rawHtmlSha256 = HEX_3,
    cellSha256 = HEX_4,
    sourcePdfSha256 = HEX_1,
    includeBinding = true,
    reportSha256 = REPORT_SHA,
    generation = 1,
  } = options;
  return {
    table_id: tableId,
    logical_group_id: `lg_${tableId}`,
    member_block_ids: [`blk_${tableId}`],
    anchor_block_id: `blk_${tableId}`,
    source_spans: [],
    source_grid: { rows: 5, columns: 4, header_rows: [0], rowspan_count: 0, colspan_count: 1 },
    references: [],
    outputs: [],
    placeholders: [],
    render_state: "native",
    flags: [],
    unknown_flag_count: 0,
    status: "warning",
    value_column_findings: [
      {
        finding_id: findingId,
        code: "table_semantics:value_column_span_ambiguous",
        fragment_id: fragmentId,
        cell_id: cellId,
        source_page_index: pageIndex,
        source_row_index: rowIndex,
        column: 1,
        end_column: 3,
        columns: [
          { column: 1, label: "MIN", group_start_column: 1 },
          { column: 2, label: "TYP", group_start_column: 1 },
        ],
        value,
        unit: "uV",
        manual_review_required: true,
      },
    ],
    unresolved_value_columns: [
      {
        finding_id: findingId,
        fragment_id: fragmentId,
        source_page_index: pageIndex,
        bbox: null,
        source_row_index: rowIndex,
        source_cell_index: cellIndex,
        reason_code: "row_ambiguous",
        manual_review_required: true,
      },
    ],
    ...(includeBinding
      ? {
          value_column_review_bindings: [
            {
              schema_version: "table-value-column-review/v1",
              report_sha256: reportSha256,
              generation,
              table_id: tableId,
              fragment_id: fragmentId,
              page_index: pageIndex,
              json_pointer: jsonPointer,
              raw_html_sha256: rawHtmlSha256,
              content_list_sha256: HEX_2,
              source_pdf_sha256: sourcePdfSha256,
              normalizer_version: "table-html/v1",
              cells: [
                {
                  finding_id: findingId,
                  cell_id: cellId,
                  source_row_index: rowIndex,
                  source_cell_index: cellIndex,
                  content_sha256: cellSha256,
                  original_column_range: [1, 3],
                },
              ],
            },
          ],
        }
      : {}),
  };
}

const tableFixture = makeTableFixture({
  tableId: "tbl_01",
  fragmentId: "frag_1",
  findingId: "find_1",
  cellId: "cell_1",
  pageIndex: 2,
  rowIndex: 3,
  cellIndex: 1,
  value: "75",
});

const unboundTableFixture = makeTableFixture({
  tableId: "tbl_01",
  fragmentId: "frag_1",
  findingId: "find_1",
  cellId: "cell_1",
  pageIndex: 2,
  rowIndex: 3,
  cellIndex: 1,
  value: "75",
  includeBinding: false,
});

const expectedSource: ReviewExpectedSourceRequest = {
  generation: 1,
  result_file_id: "file_docx_1",
  result_sha256: `sha256:${HEX_1}`,
  file_review_source_revision: 2,
  receipt_sha256: `sha256:${HEX_2}`,
};

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("tableValueColumnReview 强身份绑定与载荷构建", () => {
  it("消费服务端 value_column_review_bindings 自动绑定全部指纹，直接点选目标列即可通过校验", () => {
    const drafts = buildInitialFragmentDrafts([tableFixture], {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    expect(drafts).toHaveLength(1);
    expect(drafts[0].provenanceBound).toBe(true);
    expect(drafts[0].jsonPointer).toBe("/2/0");
    expect(drafts[0].sourcePdfSha256).toBe(HEX_1);
    expect(drafts[0].contentListSha256).toBe(HEX_2);
    expect(drafts[0].rawHtmlSha256).toBe(HEX_3);
    expect(drafts[0].corrections[0].provenanceBound).toBe(true);
    expect(drafts[0].corrections[0].contentSha256).toBe(HEX_4);

    // 越界目标列仍被拦截
    drafts[0].corrections[0].targetColumn = 3;
    const outOfRange = validateAndBuildTableValueReviews(drafts, {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    expect(outOfRange.valid).toBe(false);
    expect(outOfRange.errors.some((e) => e.includes("[1, 3)"))).toBe(true);

    // 调整为合法 target_column=2, target_header="TYP"
    drafts[0].corrections[0].targetColumn = 2;
    drafts[0].corrections[0].targetHeader = "TYP";
    const valid = validateAndBuildTableValueReviews(drafts, {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    expect(valid.valid).toBe(true);
    expect(valid.reviews).toEqual([
      {
        schema_version: "table-value-column-review/v1",
        source_pdf_sha256: HEX_1,
        content_list_sha256: HEX_2,
        page_index: 2,
        json_pointer: "/2/0",
        raw_html_sha256: HEX_3,
        normalizer_version: "table-html/v1",
        corrections: [
          {
            source_row_index: 3,
            source_cell_index: 1,
            content_sha256: HEX_4,
            original_column_range: [1, 3],
            target_column: 2,
            target_header: "TYP",
          },
        ],
      },
    ]);
    expect("pdf_binding" in valid.reviews[0].corrections[0]).toBe(false);
  });

  it("同页两张表反序导入标准 table-value-column-review/v1 JSON（无 fragment_id），严格按绑定 json_pointer 精确回填不错绑", () => {
    const tableA = makeTableFixture({
      tableId: "tbl_A",
      fragmentId: "frag_A",
      findingId: "find_A",
      cellId: "cell_A",
      pageIndex: 0,
      rowIndex: 1,
      cellIndex: 1,
      value: "10",
      jsonPointer: "/0/0",
      rawHtmlSha256: HEX_3,
      cellSha256: HEX_4,
    });
    const tableB = makeTableFixture({
      tableId: "tbl_B",
      fragmentId: "frag_B",
      findingId: "find_B",
      cellId: "cell_B",
      pageIndex: 0,
      rowIndex: 1,
      cellIndex: 1,
      value: "20",
      jsonPointer: "/0/1",
      rawHtmlSha256: HEX_5,
      cellSha256: HEX_6,
    });

    const drafts = buildInitialFragmentDrafts([tableA, tableB], {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    // 导入顺序为 [B, A]，且不含 fragment_id（真实 table-value-column-review/v1 格式）
    const imported = applyProvenanceJsonToDrafts(
      JSON.stringify([
        {
          schema_version: "table-value-column-review/v1",
          source_pdf_sha256: HEX_1,
          content_list_sha256: HEX_2,
          page_index: 0,
          json_pointer: "/0/1",
          raw_html_sha256: HEX_5,
          normalizer_version: "table-html/v1",
          corrections: [
            {
              source_row_index: 1,
              source_cell_index: 1,
              content_sha256: HEX_6,
              original_column_range: [1, 3],
              target_column: 2,
              target_header: "TYP",
            },
          ],
        },
        {
          schema_version: "table-value-column-review/v1",
          source_pdf_sha256: HEX_1,
          content_list_sha256: HEX_2,
          page_index: 0,
          json_pointer: "/0/0",
          raw_html_sha256: HEX_3,
          normalizer_version: "table-html/v1",
          corrections: [
            {
              source_row_index: 1,
              source_cell_index: 1,
              content_sha256: HEX_4,
              original_column_range: [1, 3],
              target_column: 1,
              target_header: "MIN",
            },
          ],
        },
      ]),
      drafts,
      { reportSha256: REPORT_SHA, generation: 1 },
    );

    expect(imported).toEqual({ ok: true, appliedFragments: 2, appliedCorrections: 2 });
    // 表 A（展示值 10）保持 /0/0 与 MIN(1)；表 B（展示值 20）保持 /0/1 与 TYP(2)
    expect(drafts[0].fragmentId).toBe("frag_A");
    expect(drafts[0].jsonPointer).toBe("/0/0");
    expect(drafts[0].corrections[0].valueText).toBe("10");
    expect(drafts[0].corrections[0].targetColumn).toBe(1);
    expect(drafts[0].corrections[0].targetHeader).toBe("MIN");

    expect(drafts[1].fragmentId).toBe("frag_B");
    expect(drafts[1].jsonPointer).toBe("/0/1");
    expect(drafts[1].corrections[0].valueText).toBe("20");
    expect(drafts[1].corrections[0].targetColumn).toBe(2);
    expect(drafts[1].corrections[0].targetHeader).toBe("TYP");

    const built = validateAndBuildTableValueReviews(drafts, {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    expect(built.valid).toBe(true);
    expect(built.reviews.map((r) => [r.json_pointer, r.corrections[0].target_column, r.corrections[0].target_header])).toEqual([
      ["/0/0", 1, "MIN"],
      ["/0/1", 2, "TYP"],
    ]);
  });

  it("未获得服务端绑定且导入 JSON 无显式 fragment_id 时坚决拒绝，不再按同页顺序或数组下标猜测错绑", () => {
    const tableA = makeTableFixture({
      tableId: "tbl_A",
      fragmentId: "frag_A",
      findingId: "find_A",
      cellId: "cell_A",
      pageIndex: 0,
      rowIndex: 1,
      cellIndex: 1,
      value: "10",
      includeBinding: false,
    });
    const tableB = makeTableFixture({
      tableId: "tbl_B",
      fragmentId: "frag_B",
      findingId: "find_B",
      cellId: "cell_B",
      pageIndex: 0,
      rowIndex: 1,
      cellIndex: 1,
      value: "20",
      includeBinding: false,
    });
    const drafts = buildInitialFragmentDrafts([tableA, tableB]);
    const rejected = applyProvenanceJsonToDrafts(
      JSON.stringify([
        {
          source_pdf_sha256: HEX_1,
          content_list_sha256: HEX_2,
          page_index: 0,
          json_pointer: "/0/1",
          raw_html_sha256: HEX_5,
          corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_6, target_column: 2, target_header: "TYP" }],
        },
        {
          source_pdf_sha256: HEX_1,
          content_list_sha256: HEX_2,
          page_index: 0,
          json_pointer: "/0/0",
          raw_html_sha256: HEX_3,
          corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_4, target_column: 1, target_header: "MIN" }],
        },
      ]),
      drafts,
    );
    expect(rejected.ok).toBe(false);
    expect(rejected.appliedFragments).toBe(0);
    // 原子拒绝：零草稿被污染
    expect(drafts[0].jsonPointer).toBe("");
    expect(drafts[1].jsonPointer).toBe("");
  });

  it("拒绝 pdf_binding、fragment_id/json_pointer 冲突、指纹或列区间不符、重复目标及过期报告，且保持整批原子性", () => {
    const tableA = makeTableFixture({
      tableId: "tbl_A",
      fragmentId: "frag_A",
      findingId: "find_A",
      cellId: "cell_A",
      pageIndex: 0,
      rowIndex: 1,
      cellIndex: 1,
      value: "10",
      jsonPointer: "/0/0",
      rawHtmlSha256: HEX_3,
      cellSha256: HEX_4,
    });
    const tableB = makeTableFixture({
      tableId: "tbl_B",
      fragmentId: "frag_B",
      findingId: "find_B",
      cellId: "cell_B",
      pageIndex: 0,
      rowIndex: 1,
      cellIndex: 1,
      value: "20",
      jsonPointer: "/0/1",
      rawHtmlSha256: HEX_5,
      cellSha256: HEX_6,
    });

    const makeFreshDrafts = () =>
      buildInitialFragmentDrafts([tableA, tableB], { reportSha256: REPORT_SHA, generation: 1 });

    // 1. 含 pdf_binding
    const d1 = makeFreshDrafts();
    const rPdfBinding = applyProvenanceJsonToDrafts(
      JSON.stringify({
        json_pointer: "/0/0",
        raw_html_sha256: HEX_3,
        content_list_sha256: HEX_2,
        corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_4, pdf_binding: null }],
      }),
      d1,
      { reportSha256: REPORT_SHA, generation: 1 },
    );
    expect(rPdfBinding.ok).toBe(false);
    expect(rPdfBinding.error).toContain("pdf_binding");

    // 2. fragment_id 与 json_pointer 指向不同表格
    const d2 = makeFreshDrafts();
    const rConflict = applyProvenanceJsonToDrafts(
      JSON.stringify({
        fragment_id: "frag_A",
        json_pointer: "/0/1",
        raw_html_sha256: HEX_5,
        content_list_sha256: HEX_2,
        corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_6, target_column: 2, target_header: "TYP" }],
      }),
      d2,
      { reportSha256: REPORT_SHA, generation: 1 },
    );
    expect(rConflict.ok).toBe(false);
    expect(rConflict.error).toContain("指向不同表格片段");

    // 3. 第二项指纹不匹配时，第一项也不得落入草稿（原子性）
    const d3 = makeFreshDrafts();
    const rAtomic = applyProvenanceJsonToDrafts(
      JSON.stringify([
        {
          json_pointer: "/0/0",
          raw_html_sha256: HEX_3,
          content_list_sha256: HEX_2,
          corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_4, target_column: 2, target_header: "TYP" }],
        },
        {
          json_pointer: "/0/1",
          raw_html_sha256: HEX_3, // 错误：表 B 应为 HEX_5
          content_list_sha256: HEX_2,
          corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_6, target_column: 2, target_header: "TYP" }],
        },
      ]),
      d3,
      { reportSha256: REPORT_SHA, generation: 1 },
    );
    expect(rAtomic.ok).toBe(false);
    expect(d3[0].corrections[0].targetColumn).toBe(1); // 保持默认值，未被第 1 项脏写

    // 4. 过期 report_sha256 / generation 拒绝
    const d4 = makeFreshDrafts();
    const rStaleReport = applyProvenanceJsonToDrafts(
      JSON.stringify({
        report_sha256: STALE_REPORT_SHA,
        table_value_column_reviews: [
          {
            json_pointer: "/0/0",
            raw_html_sha256: HEX_3,
            content_list_sha256: HEX_2,
            corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_4, target_column: 2, target_header: "TYP" }],
          },
        ],
      }),
      d4,
      { reportSha256: REPORT_SHA, generation: 1 },
    );
    expect(rStaleReport.ok).toBe(false);
    expect(rStaleReport.error).toContain("过期");

    const d5 = makeFreshDrafts();
    const rStaleGen = applyProvenanceJsonToDrafts(
      JSON.stringify({
        generation: 0,
        json_pointer: "/0/0",
        raw_html_sha256: HEX_3,
        content_list_sha256: HEX_2,
        corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_4, target_column: 2, target_header: "TYP" }],
      }),
      d5,
      { reportSha256: REPORT_SHA, generation: 1 },
    );
    expect(rStaleGen.ok).toBe(false);
    expect(rStaleGen.error).toContain("代次");

    // 5. 单元格 content_sha256 或列区间不符拒绝
    const d6 = makeFreshDrafts();
    const rCellMismatch = applyProvenanceJsonToDrafts(
      JSON.stringify({
        json_pointer: "/0/0",
        raw_html_sha256: HEX_3,
        content_list_sha256: HEX_2,
        corrections: [
          {
            source_row_index: 1,
            source_cell_index: 1,
            content_sha256: HEX_6, // 错格哈希
            original_column_range: [1, 3],
            target_column: 2,
            target_header: "TYP",
          },
        ],
      }),
      d6,
      { reportSha256: REPORT_SHA, generation: 1 },
    );
    expect(rCellMismatch.ok).toBe(false);
    expect(rCellMismatch.error).toContain("content_sha256");

    // 6. 重复指向同一片段拒绝
    const d7 = makeFreshDrafts();
    const rDup = applyProvenanceJsonToDrafts(
      JSON.stringify([
        {
          json_pointer: "/0/0",
          raw_html_sha256: HEX_3,
          content_list_sha256: HEX_2,
          corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_4, target_column: 2, target_header: "TYP" }],
        },
        {
          json_pointer: "/0/0",
          raw_html_sha256: HEX_3,
          content_list_sha256: HEX_2,
          corrections: [{ source_row_index: 1, source_cell_index: 1, content_sha256: HEX_4, target_column: 1, target_header: "MIN" }],
        },
      ]),
      d7,
      { reportSha256: REPORT_SHA, generation: 1 },
    );
    expect(rDup.ok).toBe(false);
    expect(rDup.error).toContain("重复");
  });

  it("兼容旧无绑定草稿：仅在显式提供唯一 fragment_id 时允许回填", () => {
    const drafts = buildInitialFragmentDrafts([unboundTableFixture]);
    const accepted = applyProvenanceJsonToDrafts(
      JSON.stringify({
        fragment_id: "frag_1",
        source_pdf_sha256: `sha256:${HEX_1}`,
        content_list_sha256: HEX_2,
        raw_html_sha256: HEX_3,
        json_pointer: "/2/0",
        page_index: 2,
        corrections: [
          {
            source_row_index: 3,
            source_cell_index: 1,
            content_sha256: HEX_4,
            original_column_range: [1, 3],
            target_column: 2,
            target_header: "TYP",
          },
        ],
      }),
      drafts,
    );
    expect(accepted).toEqual({ ok: true, appliedFragments: 1, appliedCorrections: 1 });
    expect(validateAndBuildTableValueReviews(drafts).valid).toBe(true);
  });
});

describe("useTableValueColumnReview 幂等提交与对账", () => {
  it("后端自动绑定全部来源后直接提交 replay_table_value_columns，遇 503 保留 UUID 走 GET 对账", async () => {
    const store = new Map<string, string>();
    vi.stubGlobal("window", {
      sessionStorage: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => { store.set(k, v); },
        removeItem: (k: string) => { store.delete(k); },
      },
    });
    vi.mocked(filesApi.get).mockResolvedValue({
      id: "file_pdf_1",
      checksum_sha256: `sha256:${HEX_1}`,
    } as never);

    const onAccepted = vi.fn();
    const ctrl = useTableValueColumnReview({
      jobId: ref("job_p3_1"),
      sourcePdfFileId: ref("file_pdf_1"),
      onAccepted,
    });

    // 后端代次与主件代次不一致时拒绝打开过期抽屉
    ctrl.open([tableFixture], expectedSource, { reportSha256: REPORT_SHA, generation: 0 });
    expect(ctrl.visible.value).toBe(false);

    // 正常打开（后端绑定已自带 source_pdf_sha256，无需再次调用 filesApi.get）
    ctrl.open([tableFixture], expectedSource, { reportSha256: REPORT_SHA, generation: 1 });
    expect(ctrl.visible.value).toBe(true);
    expect(filesApi.get).not.toHaveBeenCalled();
    expect(ctrl.fragments.value[0].provenanceBound).toBe(true);

    const uuid = ctrl.form.requestId;
    ctrl.fragments.value[0].corrections[0].targetColumn = 2;
    ctrl.fragments.value[0].corrections[0].targetHeader = "TYP";
    ctrl.form.note = "人工核对第 4 行数值归属 TYP 列";

    vi.mocked(documentJobsApi.requestNewGeneration).mockRejectedValueOnce({
      status: 503,
      code: "service_unavailable",
      generationRequestId: uuid,
      accepted: true,
      acceptedGeneration: 2,
      message: "队列暂不可用",
      raw: {},
    });

    expect(await ctrl.submit()).toBeNull();
    expect(documentJobsApi.requestNewGeneration).toHaveBeenCalledWith("job_p3_1", {
      request_id: uuid,
      note: "人工核对第 4 行数值归属 TYP 列",
      expected_source: expectedSource,
      action: "replay_table_value_columns",
      table_value_column_reviews: [
        expect.objectContaining({
          schema_version: "table-value-column-review/v1",
          json_pointer: "/2/0",
          normalizer_version: "table-html/v1",
        }),
      ],
    });
    expect(ctrl.form.needsReconcile).toBe(true);
    expect(ctrl.form.requestId).toBe(uuid);

    vi.mocked(documentJobsApi.getGenerationRequest).mockResolvedValueOnce({
      accepted: true,
      request_id: uuid,
      job_id: "job_p3_1",
      accepted_generation: 2,
      accepted_at: "2026-11-27T15:30:00Z",
      source: expectedSource,
      audit_id: "audit_replay_1",
      replayed: true,
    } as never);

    const reconciled = await ctrl.reconcile();
    expect(reconciled?.accepted).toBe(true);
    expect(ctrl.form.needsReconcile).toBe(false);
    expect(onAccepted).toHaveBeenCalledTimes(1);
  });

  it("跨页多片段逻辑表无服务端绑定时收敛为只读态，禁止编辑导入提交且不阻断同报告单片段表", () => {
    const multiFragmentTable: DocumentQualityTableItemResponse = {
      ...makeTableFixture({
        tableId: "tbl_multi",
        fragmentId: "frag_multi_p2",
        findingId: "find_multi_1",
        cellId: "cell_multi_1",
        pageIndex: 1,
        rowIndex: 1,
        cellIndex: 1,
        value: "15",
        includeBinding: false,
      }),
      source_spans: [
        { fragment_id: "frag_multi_p1", source_page_index: 0, bbox: [40, 650, 960, 960], html_state: "present" },
        { fragment_id: "frag_multi_p2", source_page_index: 1, bbox: [40, 40, 960, 340], html_state: "present" },
      ],
    };

    // 1. 纯跨页多片段文档：只读、默认不勾选、不可提交、给出明确只读说明且拒绝显式 fragment_id 导入。
    const onlyMultiDrafts = buildInitialFragmentDrafts([multiFragmentTable], {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    expect(onlyMultiDrafts).toHaveLength(1);
    expect(onlyMultiDrafts[0].readOnlyReason).toBe("multifragment_unsupported");
    expect(onlyMultiDrafts[0].sourceSpanCount).toBe(2);
    expect(onlyMultiDrafts[0].corrections[0].enabled).toBe(false);

    const onlyMultiCheck = validateAndBuildTableValueReviews(onlyMultiDrafts, {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    expect(onlyMultiCheck.valid).toBe(false);
    expect(onlyMultiCheck.reviews).toEqual([]);
    expect(onlyMultiCheck.errors[0]).toContain("跨页多片段逻辑表");

    const importIntoMulti = applyProvenanceJsonToDrafts(
      JSON.stringify([
        {
          schema_version: "table-value-column-review/v1",
          fragment_id: "frag_multi_p2",
          source_pdf_sha256: HEX_1,
          content_list_sha256: HEX_2,
          page_index: 1,
          json_pointer: "/1/0",
          raw_html_sha256: HEX_3,
          normalizer_version: "table-html/v1",
          corrections: [
            {
              source_row_index: 1,
              source_cell_index: 1,
              content_sha256: HEX_4,
              original_column_range: [1, 3],
              target_column: 2,
              target_header: "TYP",
            },
          ],
        },
      ]),
      onlyMultiDrafts,
      { reportSha256: REPORT_SHA, generation: 1 },
    );
    expect(importIntoMulti.ok).toBe(false);
    expect(importIntoMulti.error).toContain("跨页多片段逻辑表");

    // 即使以编程方式强行勾选只读片段，校验器也必须拦截而不产出提交项。
    onlyMultiDrafts[0].corrections[0].enabled = true;
    const forcedMultiCheck = validateAndBuildTableValueReviews(onlyMultiDrafts, {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    expect(forcedMultiCheck.valid).toBe(false);
    expect(forcedMultiCheck.reviews).toEqual([]);

    // 2. 混合文档（多片段只读表 + 单片段可核定表）：默认聚焦可编辑片段，仅单片段进入提交载荷。
    const ctrl = useTableValueColumnReview({
      jobId: ref("job_mixed_1"),
      sourcePdfFileId: ref("file_pdf_1"),
    });
    ctrl.open([multiFragmentTable, tableFixture], expectedSource, {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    expect(ctrl.hasEditableFragments.value).toBe(true);
    expect(ctrl.activeFragmentId.value).toBe("frag_1");
    expect(filesApi.get).not.toHaveBeenCalled();

    ctrl.form.note = "仅提交单片段表人工核定";
    expect(ctrl.canSubmit.value).toBe(true);
    expect(ctrl.validation.value.valid).toBe(true);
    expect(ctrl.validation.value.reviews).toHaveLength(1);
    expect(ctrl.validation.value.reviews[0].json_pointer).toBe("/2/0");

    // 3. 控制器仅含多片段只读表时：hasEditableFragments=false、canSubmit=false、不请求 sourcePdfSha256。
    const readOnlyCtrl = useTableValueColumnReview({
      jobId: ref("job_multi_only"),
      sourcePdfFileId: ref("file_pdf_1"),
    });
    readOnlyCtrl.open([multiFragmentTable], expectedSource, {
      reportSha256: REPORT_SHA,
      generation: 1,
    });
    readOnlyCtrl.form.note = "尝试填写原因";
    expect(readOnlyCtrl.hasEditableFragments.value).toBe(false);
    expect(readOnlyCtrl.canSubmit.value).toBe(false);
    expect(filesApi.get).not.toHaveBeenCalled();
  });

  it("appendTables 续拉剩余问题表时保留既有编辑草稿并自动去重", () => {
    const tableA = makeTableFixture({
      tableId: "tbl_A",
      fragmentId: "frag_A",
      findingId: "find_A",
      cellId: "cell_A",
      pageIndex: 0,
      rowIndex: 1,
      cellIndex: 1,
      value: "10",
      jsonPointer: "/0/0",
      rawHtmlSha256: HEX_3,
      cellSha256: HEX_4,
    });
    const tableB = makeTableFixture({
      tableId: "tbl_B",
      fragmentId: "frag_B",
      findingId: "find_B",
      cellId: "cell_B",
      pageIndex: 120,
      rowIndex: 2,
      cellIndex: 1,
      value: "20",
      jsonPointer: "/120/0",
      rawHtmlSha256: HEX_5,
      cellSha256: HEX_6,
    });
    const ctrl = useTableValueColumnReview({
      jobId: ref("job_append_1"),
      sourcePdfFileId: ref("file_pdf_1"),
    });
    ctrl.open([tableA], expectedSource, { reportSha256: REPORT_SHA, generation: 1 });
    ctrl.fragments.value[0].corrections[0].targetColumn = 2;
    ctrl.fragments.value[0].corrections[0].targetHeader = "TYP";

    // 重复传 tableA + 新增 tableB：仅追加 frag_B，不覆盖 frag_A 已有核定修改。
    const addedCount = ctrl.appendTables([tableA, tableB]);
    expect(addedCount).toBe(1);
    expect(ctrl.fragments.value.map((item) => item.fragmentId)).toEqual(["frag_A", "frag_B"]);
    expect(ctrl.fragments.value[0].corrections[0].targetColumn).toBe(2);
    expect(ctrl.fragments.value[0].corrections[0].targetHeader).toBe("TYP");
  });
});
