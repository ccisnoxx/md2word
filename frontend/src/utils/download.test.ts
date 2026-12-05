// 文件：frontend/src/utils/download.test.ts
// 用途：验证下载链接协议白名单校验与 openDownloadLink 的安全拦截行为。
import { afterEach, describe, expect, it, vi } from "vitest";

import { isSafeDownloadUrl, openDownloadLink, safeDownloadHref } from "@/utils/download";

describe("download URL 协议安全校验", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("允许单斜杠站内路径与 http/https 下载链接", () => {
    expect(isSafeDownloadUrl("/api/v1/document-jobs/job_1/download?token=abc")).toBe(true);
    expect(isSafeDownloadUrl("https://s3.example.com/bucket/file.docx?sig=1")).toBe(true);
    expect(safeDownloadHref("  https://s3.example.com/a.docx  ")).toBe("https://s3.example.com/a.docx");
  });

  it.each([
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "//evil.com/a.docx",
    "/\\evil.com/a.docx",
    "ftp://evil.com/a.docx",
    "https://evil.com/a\n.docx",
    "",
  ])("拒绝危险协议或畸形链接：%s", (badUrl) => {
    expect(isSafeDownloadUrl(badUrl)).toBe(false);
    expect(safeDownloadHref(badUrl)).toBeUndefined();
  });

  it("openDownloadLink 对危险链接直接拦截且不调用 window.open", () => {
    const openMock = vi.fn(() => ({ opener: window }));
    vi.stubGlobal("window", { open: openMock });

    expect(openDownloadLink("javascript:alert(1)")).toBe(false);
    expect(openMock).not.toHaveBeenCalled();

    expect(openDownloadLink("/api/v1/document-jobs/job_1/download?token=abc")).toBe(true);
    expect(openMock).toHaveBeenCalledTimes(1);
  });
});
