// 文件：frontend/src/utils/redirect.test.ts
// 用途：验证站内重定向路径白名单与同源重载校验，阻断协议相对与外部开放重定向。
import { describe, expect, it } from "vitest";

import { isSafeSameOriginReloadTarget, sanitizeInternalRedirect } from "@/utils/redirect";

describe("sanitizeInternalRedirect & isSafeSameOriginReloadTarget", () => {
  it("保留合法站内深链接（含查询参数与锚点）", () => {
    expect(sanitizeInternalRedirect("/jobs/job_42?tab=events&filter=failed#details")).toBe(
      "/jobs/job_42?tab=events&filter=failed#details",
    );
    expect(sanitizeInternalRedirect("  /cockpit  ")).toBe("/cockpit");
  });

  it.each([
    "//evil.com",
    "//evil.com/phish",
    "/.//evil.com",
    "/..//evil.com",
    "/a/..//evil.com",
    "/%2e//evil.com",
    "/%2e%2e//evil.com",
    "https://evil.com/jobs",
    "http://evil.com",
    "javascript:alert(1)",
    "/\\evil.com",
    "/jobs\r\nSet-Cookie: a=1",
    "/login",
    "/login/",
    "/LOGIN",
    "/login?redirect=/cockpit",
    "",
    "   ",
    null,
    undefined,
  ])("拒绝不安全或循环跳转目标：%s", (raw) => {
    expect(sanitizeInternalRedirect(raw)).toBeNull();
  });

  it("allowLogin=true 时放行 /login 供 stale-chunk 自重载使用", () => {
    expect(sanitizeInternalRedirect("/login?auth=token_expired", { allowLogin: true })).toBe(
      "/login?auth=token_expired",
    );
  });

  it("整页重载目标仅接受合法站内路径或严格同源 URL", () => {
    expect(isSafeSameOriginReloadTarget("/jobs/42?tab=1")).toBe(true);
    expect(isSafeSameOriginReloadTarget("/login")).toBe(true);
    expect(isSafeSameOriginReloadTarget("https://portal.example.com/jobs/42", "https://portal.example.com")).toBe(
      true,
    );
    expect(isSafeSameOriginReloadTarget("//evil.com", "https://portal.example.com")).toBe(false);
    expect(isSafeSameOriginReloadTarget("/.//evil.com", "https://portal.example.com")).toBe(false);
    expect(isSafeSameOriginReloadTarget("https://evil.com/jobs/42", "https://portal.example.com")).toBe(false);
    expect(isSafeSameOriginReloadTarget("javascript:alert(1)", "https://portal.example.com")).toBe(false);
  });
});
