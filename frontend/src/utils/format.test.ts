import { describe, expect, it } from "vitest";

import type { DocumentFileResponse, DocumentJobResponse, DocumentJobStage } from "@/api/types";
import {
  buildDocumentJobDiagnosticRecommendation,
  buildDocumentJobQualityEvidence,
  documentJobActionDisabledReason,
  documentJobActionDisabledReasons,
  documentJobDownloadNotice,
  documentJobQualityFlagText,
  documentReviewFlagSuggestion,
  documentJobModeCreateLanguage,
  documentJobModeOptions,
  documentJobModeRequiresTranslationResources,
  documentJobModeSupportsTranslationQa,
  documentJobModeTranslationMode,
  documentLanguageLabel,
  documentLanguageMineruHint,
  documentLanguageOptions,
  isDocumentJobActionEnabled,
  jobDeliveryStatusTagType,
  jobDeliveryStatusText,
  jobQualityStatusTagType,
  jobQualityStatusText,
  jobReviewStatusTagType,
  jobReviewStatusText,
  normalizeDocumentLanguage,
  shouldShowDocumentJobAction,
} from "@/utils/format";

function buildJob(
  availableActions: DocumentJobResponse["available_actions"],
  overrides: Partial<DocumentJobResponse> = {},
): DocumentJobResponse {
  return {
    id: "docjob_unit",
    tenant_id: "tenant_default",
    company_id: "company_default",
    created_by: "user_operator",
    source_file_id: "file_unit",
    source_job_id: null,
    mode: "direct_pdf_to_word",
    translation_mode: "direct",
    document_language: "auto",
    status: "succeeded",
    stage: "completed",
    progress: 100,
    template_version_id: "template_default",
    term_version_id: null,
    result_file_id: "file_result",
    mineru_raw_result_file_id: null,
    document_ir_file_id: null,
    image_asset_file_ids: [],
    debug_full_text_enabled: false,
    mineru_batch_id: null,
    mineru_data_id: null,
    failed_stage: null,
    error_code: null,
    error_message: null,
    retry_count: 0,
    timeout_at: null,
    started_at: null,
    completed_at: "2026-06-11T00:00:00Z",
    canceled_at: null,
    archived_at: null,
    archived_by: null,
    deleted_at: null,
    deleted_by: null,
    delete_reason: null,
    translation_qa_status: "unreviewed",
    translation_qa_issue_type: null,
    translation_qa_note: null,
    translation_qa_reviewed_by: null,
    translation_qa_reviewed_at: null,
    request_snapshot: {},
    available_actions: availableActions,
    created_at: "2026-06-11T00:00:00Z",
    updated_at: "2026-06-11T00:00:00Z",
    ...overrides,
  };
}

function buildFile(overrides: Partial<DocumentFileResponse>): DocumentFileResponse {
  return {
    id: "file_unit",
    tenant_id: "tenant_default",
    company_id: "company_default",
    job_id: "docjob_unit",
    file_type: "generated_word",
    storage_provider: "local",
    bucket: "default",
    object_key: "objects/file_unit",
    original_filename: "result.docx",
    mime_type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    size_bytes: 1024,
    checksum_sha256: null,
    etag: null,
    status: "uploaded",
    expires_at: null,
    metadata: {},
    created_by: "user_operator",
    created_at: "2026-06-11T00:00:00Z",
    updated_at: "2026-06-11T00:00:00Z",
    ...overrides,
  };
}

const defaultAvailableActions: DocumentJobResponse["available_actions"] = {
  download: { enabled: true, disabled_reason: null, retryable: false },
  retry: { enabled: false, disabled_reason: "只有 failed 文档任务允许重试。", retryable: false },
  cancel: { enabled: false, disabled_reason: "只有 pending、queued、running 任务允许取消。", retryable: false },
  archive: { enabled: true, disabled_reason: null, retryable: false },
  unarchive: { enabled: false, disabled_reason: "任务未归档。", retryable: false },
  clone: { enabled: true, disabled_reason: null, retryable: false },
  delete: { enabled: true, disabled_reason: null, retryable: false },
};

describe("document job action contract", () => {
  it("CON-104：只消费后端发布动作，不从本地状态或旧 QA 推导资格", () => {
    const job = buildJob({
      ...defaultAvailableActions,
      publish: { enabled: false, eligible: false, disabled_reason: "服务器拒绝发布。", retryable: false },
    }, { quality_status: "passed", review_status: "approved", translation_qa_status: "approved" });
    expect(isDocumentJobActionEnabled(job, "publish")).toBe(false);
    expect(documentJobActionDisabledReason(job, "publish")).toBe("服务器拒绝发布。");

    const legacyJob = buildJob(defaultAvailableActions, { delivery_status: "published" });
    expect(isDocumentJobActionEnabled(legacyJob, "publish")).toBe(false);
    expect(documentJobActionDisabledReasons(legacyJob, "publish")).toEqual([
      { code: "", message: "后端未提供发布可用性。" },
    ]);
  });

  it("CON-104：保留未知机器码的服务端原因和旧单原因文本", () => {
    const reasons = [{ code: "future_publish_gate", message: "等待后端新增验证。" }];
    const job = buildJob({
      ...defaultAvailableActions,
      publish: { enabled: false, eligible: true, disabled_reason: "等待发布功能。", disabled_reasons: reasons, retryable: false },
    });
    expect(documentJobActionDisabledReasons(job, "publish")).toEqual(reasons);
    expect(documentJobActionDisabledReasons(job, "retry")).toEqual([
      { code: "", message: "只有 failed 文档任务允许重试。" },
    ]);
  });

  it("CON-104：内部分类与未知警告直接展示，缺字段不禁止服务器允许的下载", () => {
    expect(documentJobDownloadNotice({ classification: "internal_only", warning_code: "future_warning", warning_message: "新警告。" }))
      .toBe("仅供内部使用；新警告。");
    expect(documentJobDownloadNotice({ classification: "internal_only", warning_message: null })).toBe("仅供内部使用");
    const legacyJob = buildJob(defaultAvailableActions);
    expect(documentJobDownloadNotice(legacyJob.available_actions.download)).toBe("下载分类未提供，不能确认交付资格");
    expect(isDocumentJobActionEnabled(legacyJob, "download")).toBe(true);
  });

  it("CON-104：普通 Artifact 的空分类不套用主件资格提示", () => {
    expect(documentJobDownloadNotice({ classification: null, warning_code: null, warning_message: null }, false)).toBe("");
    expect(documentJobDownloadNotice({}, false)).toBe("");
    expect(documentJobDownloadNotice({ classification: null })).toBe("下载分类未提供，不能确认交付资格");
  });

  it.each<DocumentJobStage>(["translating", "translation_validating", "quality_checking"])(
    "CON-102：%s 阶段仍按后端动作授权禁用取消和重试",
    (stage) => {
      const job = buildJob({
        ...defaultAvailableActions,
        cancel: { enabled: false, disabled_reason: "当前任务已锁定。", retryable: false },
      }, { status: "running", stage });

      expect(isDocumentJobActionEnabled(job, "cancel")).toBe(false);
      expect(documentJobActionDisabledReason(job, "cancel")).toBe("当前任务已锁定。");
      expect(isDocumentJobActionEnabled(job, "retry")).toBe(false);
    },
  );

  it("uses server-provided action availability instead of local status fallback", () => {
    const job = buildJob({
      download: { enabled: false, disabled_reason: "结果文件已过期。", retryable: false },
      retry: { enabled: false, disabled_reason: "只有 failed 文档任务允许重试。", retryable: false },
      cancel: { enabled: false, disabled_reason: "只有 pending、queued、running 任务允许取消。", retryable: false },
      archive: { enabled: true, disabled_reason: null, retryable: false },
      unarchive: { enabled: false, disabled_reason: "任务未归档。", retryable: false },
      clone: { enabled: true, disabled_reason: null, retryable: false },
      delete: { enabled: true, disabled_reason: null, retryable: false },
    });

    expect(isDocumentJobActionEnabled(job, "download")).toBe(false);
    expect(documentJobActionDisabledReason(job, "download")).toBe("结果文件已过期。");
    expect(isDocumentJobActionEnabled(job, "archive")).toBe(true);
    expect(documentJobActionDisabledReason(job, "archive")).toBe("");
    expect(isDocumentJobActionEnabled(job, "delete")).toBe(true);
  });

  it("hides task delete when the server reports it is admin-only", () => {
    const operatorJob = buildJob({
      download: { enabled: true, disabled_reason: null, retryable: false },
      retry: { enabled: false, disabled_reason: "只有 failed 文档任务允许重试。", retryable: false },
      cancel: { enabled: false, disabled_reason: "只有 pending、queued、running 任务允许取消。", retryable: false },
      archive: { enabled: true, disabled_reason: null, retryable: false },
      unarchive: { enabled: false, disabled_reason: "任务未归档。", retryable: false },
      clone: { enabled: true, disabled_reason: null, retryable: false },
      delete: { enabled: false, disabled_reason: "只有 admin 可以删除文档任务。", retryable: false },
    });
    const adminRunningJob = buildJob({
      ...operatorJob.available_actions,
      delete: { enabled: false, disabled_reason: "只有终态任务允许删除；处理中任务请先取消。", retryable: false },
    });
    const adminTerminalJob = buildJob({
      ...operatorJob.available_actions,
      delete: { enabled: true, disabled_reason: null, retryable: false },
    });

    expect(shouldShowDocumentJobAction(operatorJob, "delete")).toBe(false);
    expect(shouldShowDocumentJobAction(adminRunningJob, "delete")).toBe(true);
    expect(shouldShowDocumentJobAction(adminTerminalJob, "delete")).toBe(true);
    expect(shouldShowDocumentJobAction(operatorJob, "download")).toBe(true);
  });
});

describe("document job diagnostic recommendation", () => {
  it("uses backend retry availability for failed-job guidance", () => {
    const retryableJob = buildJob({
      ...defaultAvailableActions,
      retry: { enabled: true, disabled_reason: null, retryable: true },
    }, {
      status: "failed",
      stage: "failed",
      failed_stage: "parsing",
      error_code: "mineru_failed",
    });
    const blockedJob = buildJob({
      ...defaultAvailableActions,
      retry: { enabled: false, disabled_reason: "人工锁定。", retryable: false },
    }, {
      status: "failed",
      stage: "failed",
      failed_stage: "rendering",
      error_code: "render_failed",
    });

    expect(buildDocumentJobDiagnosticRecommendation({ job: retryableJob }).actionLabel).toBe("使用现有重试动作");
    expect(buildDocumentJobDiagnosticRecommendation({ job: blockedJob }).description).toContain("人工锁定");
  });

  it("surfaces completed jobs with missing result evidence", () => {
    const job = buildJob(defaultAvailableActions, { status: "succeeded", result_file_id: null });

    expect(buildDocumentJobDiagnosticRecommendation({ job, missingResult: true })).toMatchObject({
      type: "warning",
      actionLabel: "刷新文件证据",
    });
  });
});

describe("document job mode metadata", () => {
  it("CON-101：所有共享入口使用同一组五个产品名称", () => {
    const productNames = ["原文 PDF 转可编辑 Word", "英译中", "俄译中", "中译英", "中译俄"];

    expect(documentJobModeOptions.map((option) => option.label)).toEqual(productNames);
    expect(documentJobModeOptions.map((option) => option.shortLabel)).toEqual(productNames);
  });

  it("defines create language and translation-resource behavior in one place", () => {
    expect(documentJobModeOptions.map((option) => option.mode)).toEqual([
      "direct_pdf_to_word",
      "en2zh_pdf_to_word",
      "ru2zh_pdf_to_word",
      "zh2en_pdf_to_word",
      "zh2ru_pdf_to_word",
    ]);

    expect(documentJobModeCreateLanguage("direct_pdf_to_word")).toBe("auto");
    expect(documentJobModeTranslationMode("direct_pdf_to_word")).toBe("direct");
    expect(documentJobModeRequiresTranslationResources("direct_pdf_to_word")).toBe(false);
    expect(documentJobModeSupportsTranslationQa("direct_pdf_to_word")).toBe(false);

    expect(documentJobModeCreateLanguage("en2zh_pdf_to_word")).toBe("en");
    expect(documentJobModeTranslationMode("en2zh_pdf_to_word")).toBe("en2zh");
    expect(documentJobModeRequiresTranslationResources("en2zh_pdf_to_word")).toBe(true);
    expect(documentJobModeSupportsTranslationQa("en2zh_pdf_to_word")).toBe(true);

    expect(documentJobModeCreateLanguage("ru2zh_pdf_to_word")).toBe("ru");
    expect(documentJobModeTranslationMode("ru2zh_pdf_to_word")).toBe("ru2zh");
    expect(documentJobModeRequiresTranslationResources("ru2zh_pdf_to_word")).toBe(true);
    expect(documentJobModeSupportsTranslationQa("ru2zh_pdf_to_word")).toBe(true);

    expect(documentJobModeCreateLanguage("zh2en_pdf_to_word")).toBe("zh");
    expect(documentJobModeTranslationMode("zh2en_pdf_to_word")).toBe("zh2en");
    expect(documentJobModeRequiresTranslationResources("zh2en_pdf_to_word")).toBe(true);
    expect(documentJobModeSupportsTranslationQa("zh2en_pdf_to_word")).toBe(true);
    expect(documentJobModeOptions.find((option) => option.mode === "zh2en_pdf_to_word")?.shortLabel).toBe("中译英");

    expect(documentJobModeCreateLanguage("zh2ru_pdf_to_word")).toBe("zh");
    expect(documentJobModeTranslationMode("zh2ru_pdf_to_word")).toBe("zh2ru");
    expect(documentJobModeRequiresTranslationResources("zh2ru_pdf_to_word")).toBe(true);
    expect(documentJobModeSupportsTranslationQa("zh2ru_pdf_to_word")).toBe(true);
    expect(documentJobModeOptions.find((option) => option.mode === "zh2ru_pdf_to_word")?.shortLabel).toBe("中译俄");
  });
});

describe("document job quality evidence", () => {
  it("summarizes and deduplicates quality flags from generated Word and DocumentIR metadata", () => {
    const job = buildJob(defaultAvailableActions, {
      result_file_id: "file_word",
      document_ir_file_id: "file_ir",
    });
    const summary = buildDocumentJobQualityEvidence(job, [
      buildFile({
        id: "file_word",
        file_type: "generated_word",
        metadata: {
          schema_version: "document-ir/v2",
          renderer_mode: "layout_v2",
          layout_page_count: 2,
          layout_block_count: 6,
          layout_quality_flags: ["layout_wide_table:block_0003"],
          quality_flags: ["docx_latex_residue:2"],
          docx_quality: {
            editable_content_available: true,
            image_only_suspected: false,
            heading_paragraphs: 3,
            heading_like_unstyled_paragraphs: 1,
            numbering_paragraphs: 2,
            manual_list_marker_paragraphs: 1,
            toc_tab_leader_paragraphs: 1,
            plain_toc_entry_paragraphs: 1,
            table_count: 2,
            wide_table_count: 1,
            table_header_rows: 2,
            table_no_split_rows: 12,
            latex_residue_count: 2,
          },
        },
      }),
      buildFile({
        id: "file_ir",
        file_type: "document_ir",
        original_filename: "document_ir_v2.json",
        mime_type: "application/json",
        metadata: {
          quality_flags: ["layout_wide_table:block_0003", "layout_caption_binding:block_0003"],
        },
      }),
      buildFile({
        id: "file_log",
        file_type: "ai_call_log",
        original_filename: "ai-call-log.json",
        mime_type: "application/json",
        metadata: { quality_flags: ["unsupported_block_type:ignored_log"] },
      }),
    ]);

    expect(summary.status).toBe("manual_review_required_with_flags");
    expect(summary.flags).toEqual([
      "docx_latex_residue:2",
      "layout_wide_table:block_0003",
      "layout_caption_binding:block_0003",
    ]);
    expect(summary.evidenceItems).toContainEqual({ label: "Renderer", value: "layout_v2", mono: true });
    expect(summary.evidenceItems).toContainEqual({ label: "可编辑内容", value: "是", mono: true });
    expect(summary.evidenceItems).toContainEqual({ label: "疑似整页截图", value: "否", mono: true });
    expect(summary.evidenceItems).toContainEqual({ label: "疑似标题", value: "1", mono: true });
    expect(summary.evidenceItems).toContainEqual({ label: "手写列表", value: "1", mono: true });
    expect(summary.evidenceItems).toContainEqual({ label: "纯文本目录", value: "1", mono: true });
    expect(summary.evidenceItems).toContainEqual({ label: "宽表", value: "1", mono: true });
    expect(summary.evidenceItems).toContainEqual({ label: "表头重复", value: "2", mono: true });
    expect(summary.evidenceItems).toContainEqual({ label: "LaTeX 残留", value: "2", mono: true });
    expect(documentJobQualityFlagText("layout_wide_table:block_0003")).toBe("宽表 · layout_wide_table:block_0003");
    expect(documentJobQualityFlagText("docx_latex_residue:2")).toBe("LaTeX 残留 · docx_latex_residue:2");
    expect(documentJobQualityFlagText("docx_manual_list_markers:1")).toBe("手写列表符号 · docx_manual_list_markers:1");
    expect(documentJobQualityFlagText("docx_plain_toc_entries:1")).toBe("纯文本目录项 · docx_plain_toc_entries:1");
    expect(documentJobQualityFlagText("docx_unstyled_heading_candidates:1")).toBe("疑似标题未样式化 · docx_unstyled_heading_candidates:1");
    expect(documentJobQualityFlagText("docx_wide_table_without_landscape:1")).toBe("宽表未横版 · docx_wide_table_without_landscape:1");
    expect(documentJobQualityFlagText("table_missing_source_notice")).toBe("表格缺失提示（无源图） · table_missing_source_notice");
    expect(documentJobQualityFlagText("table_editable_transcript_fallback")).toBe("表格可编辑文本转录（需复核） · table_editable_transcript_fallback");
    expect(documentJobQualityFlagText("table_wide_exceeds_landscape")).toBe("超宽表超出横向页宽 · table_wide_exceeds_landscape");
    expect(documentJobQualityFlagText("image_missing_source_notice")).toBe("图片缺失提示（无源图） · image_missing_source_notice");
    expect(documentJobQualityFlagText("image_asset_downscaled")).toBe("超限图片已等比缩放 · image_asset_downscaled");
    expect(documentJobQualityFlagText("invalid_table_merge")).toBe("表格合并结构异常 · invalid_table_merge");
    expect(documentJobQualityFlagText("translation_oversized_item_preserved_source")).toBe(
      "超长受保护片段保留原文（需复核） · translation_oversized_item_preserved_source",
    );
    expect(documentJobQualityFlagText("table_context_unavailable")).toBe(
      "部分表格翻译上下文已回退 · table_context_unavailable",
    );
    expect(
      documentReviewFlagSuggestion({
        code: "translation_oversized_item_preserved_source",
        severity: "warning",
        table_id: null,
      }),
    ).toContain("保留原文");
    expect(
      documentReviewFlagSuggestion({
        code: "table_context_unavailable",
        severity: "warning",
        table_id: "tbl_01",
      }),
    ).toContain("无上下文翻译");
  });

  it("keeps successful output in manual review until an admin signs off outside automatic evidence", () => {
    const job = buildJob(defaultAvailableActions, { result_file_id: "file_word" });
    const summary = buildDocumentJobQualityEvidence(job, [
      buildFile({
        id: "file_word",
        file_type: "generated_word",
        metadata: { renderer_mode: "layout_v2" },
      }),
    ]);

    expect(summary.status).toBe("manual_review_required");
    expect(summary.flags).toEqual([]);
    expect(summary.title).toContain("人工复核");
  });

  it("formats strict_single_column/v1 and legacy layout strategies in evidence items", () => {
    const job = buildJob(defaultAvailableActions, { result_file_id: "file_word" });
    const cases: Array<[string, string]> = [
      ["strict_single_column/v1", "严格单栏（strict_single_column/v1）"],
      ["single_column_flow/v1", "单栏重排（single_column_flow/v1）"],
      ["legacy_source_layout/v1", "旧源版式（legacy_source_layout/v1）"],
    ];
    for (const [strategy, expectedLabel] of cases) {
      const summary = buildDocumentJobQualityEvidence(job, [
        buildFile({
          id: "file_word",
          file_type: "generated_word",
          metadata: { renderer_mode: "layout_v2", layout_strategy: strategy },
        }),
      ]);
      expect(summary.evidenceItems).toContainEqual({ label: "排版策略", value: expectedLabel, mono: false });
    }
  });
});

describe("document language and four-state presentation helpers", () => {
  it("normalizes known document languages and preserves unknown values safely", () => {
    expect(documentLanguageOptions.map((item) => item.value)).toEqual(["auto", "zh", "en", "ru"]);
    expect(normalizeDocumentLanguage("ru")).toBe("ru");
    expect(normalizeDocumentLanguage("fr")).toBe("");
    expect(documentLanguageLabel("zh")).toBe("中文");
    expect(documentLanguageLabel("ru")).toBe("俄文");
    expect(documentLanguageLabel("ja")).toBe("ja");
    expect(documentLanguageLabel(null)).toBe("-");
    expect(documentLanguageMineruHint("ru")).toContain("east_slavic");
    expect(documentLanguageMineruHint("zh")).toContain("ch");
    expect(documentLanguageMineruHint("unknown")).toBe("");
  });

  it("maps quality, review, and delivery states to labels and semantic tag types", () => {
    expect(jobQualityStatusText.blocked).toBe("阻断");
    expect(jobQualityStatusTagType("passed")).toBe("success");
    expect(jobQualityStatusTagType("warning")).toBe("warning");
    expect(jobQualityStatusTagType("blocked")).toBe("danger");
    expect(jobQualityStatusTagType("pending")).toBe("info");

    expect(jobReviewStatusText.approved).toBe("已批准");
    expect(jobReviewStatusTagType("approved")).toBe("success");
    expect(jobReviewStatusTagType("needs_fix")).toBe("warning");
    expect(jobReviewStatusTagType("blocked")).toBe("danger");
    expect(jobReviewStatusTagType("unreviewed")).toBe("info");

    expect(jobDeliveryStatusText.published).toBe("已发布");
    expect(jobDeliveryStatusTagType("published")).toBe("success");
    expect(jobDeliveryStatusTagType("ready_to_publish")).toBe("warning");
    expect(jobDeliveryStatusTagType("internal_draft")).toBe("info");
  });
});
