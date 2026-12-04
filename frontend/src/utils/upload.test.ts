// 文件：frontend/src/utils/upload.test.ts
// 用途：验证同源代理上传携带 Cookie+CSRF 与 401 单次刷新重试，以及外部 S3 预签名直传显式不带凭据。
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { notifyUnauthorized, triggerSingleFlightRefresh } from "@/api/client";
import type { FileUploadUrlResponse } from "@/api/types";
import { isApiProxyUploadUrl, uploadFileContent } from "@/utils/upload";

vi.mock("@/api/client", () => ({
  notifyUnauthorized: vi.fn(),
  triggerSingleFlightRefresh: vi.fn(),
}));

let cookieJar: { cookie: string };

function sampleAuthorization(uploadUrl: string): FileUploadUrlResponse {
  return {
    file_id: "file_demo_001",
    upload_url: uploadUrl,
    method: "PUT",
    headers: { "Content-Type": "application/pdf" },
    expires_at: "2026-12-04T00:05:00Z",
    object_key: "uploads/file_demo_001.pdf",
    max_bytes: 52_428_800,
    file: {
      id: "file_demo_001",
      tenant_id: "tenant_default",
      company_id: "company_default",
      job_id: null,
      file_type: "source_pdf",
      storage_provider: "local",
      bucket: "local",
      object_key: "uploads/file_demo_001.pdf",
      original_filename: "sample.pdf",
      mime_type: "application/pdf",
      size_bytes: 12,
      checksum_sha256: null,
      etag: null,
      status: "uploaded",
      expires_at: null,
      metadata: {},
      created_by: "user_demo",
      created_at: "2026-12-04T00:00:00Z",
      updated_at: "2026-12-04T00:00:00Z",
    },
  };
}

describe("uploadFileContent 同源 Cookie 上传与外站预签名隔离", () => {
  beforeEach(() => {
    cookieJar = { cookie: "" };
    vi.stubGlobal("document", cookieJar);
    vi.stubGlobal("window", { location: { origin: "https://workbench.example.test" } });
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("识别同源 API 上传路径与外部对象存储预签名地址（含仿冒同路径外站域名）", () => {
    expect(isApiProxyUploadUrl("/api/v1/files/file_demo_001/content")).toBe(true);
    expect(isApiProxyUploadUrl("https://workbench.example.test/api/v1/files/file_demo_001/content")).toBe(true);
    expect(isApiProxyUploadUrl("https://s3.example.test/bucket/file_demo_001.pdf?X-Amz-Signature=abc")).toBe(false);
    expect(isApiProxyUploadUrl("https://s3.example.test/api/v1/files/file_demo_001/content?X-Amz-Signature=abc")).toBe(false);
    expect(isApiProxyUploadUrl("/api/v1/files/nested/extra/content")).toBe(false);
  });

  it("同源代理上传使用 credentials=include 并附带 X-CSRF-Token，不发送 Authorization", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_upload_token_1234";
    const authorization = sampleAuthorization("/api/v1/files/file_demo_001/content");
    const fetchMock = vi.fn<typeof fetch>(async () => new Response(JSON.stringify({ file: authorization.file }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    const file = new File(["%PDF-1.7\n"], "sample.pdf", { type: "application/pdf" });
    const result = await uploadFileContent(authorization, file);

    expect(result.file.id).toBe("file_demo_001");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0];
    expect(init?.credentials).toBe("include");
    const headers = init?.headers as Headers;
    expect(headers.get("X-CSRF-Token")).toBe("csrf_upload_token_1234");
    expect(headers.get("Authorization")).toBeNull();
  });

  it("同源代理上传遇 401 时触发单飞刷新并使用新 CSRF 令牌重试一次", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_before_refresh_1234";
    const authorization = sampleAuthorization("/api/v1/files/file_demo_001/content");
    vi.mocked(triggerSingleFlightRefresh).mockImplementation(async () => {
      cookieJar.cookie = "md2word_csrf_token=csrf_after_refresh_5678";
    });

    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: "Expired", error_code: "token_expired" }), { status: 401 }),
      )
      .mockResolvedValueOnce(new Response(JSON.stringify({ file: authorization.file }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    const file = new File(["%PDF-1.7\n"], "sample.pdf", { type: "application/pdf" });
    const result = await uploadFileContent(authorization, file);

    expect(result.file.id).toBe("file_demo_001");
    expect(triggerSingleFlightRefresh).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const firstHeaders = fetchMock.mock.calls[0][1]?.headers as Headers;
    const secondHeaders = fetchMock.mock.calls[1][1]?.headers as Headers;
    expect(firstHeaders.get("X-CSRF-Token")).toBe("csrf_before_refresh_1234");
    expect(secondHeaders.get("X-CSRF-Token")).toBe("csrf_after_refresh_5678");
  });

  it("外部 S3 预签名上传强制 credentials=omit，绝不附带 CSRF 或 Authorization", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_must_not_leak_1234";
    const authorization = sampleAuthorization("https://s3.example.test/bucket/file_demo_001.pdf?X-Amz-Signature=abc");
    const fetchMock = vi.fn<typeof fetch>(async () => new Response("", { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    const file = new File(["%PDF-1.7\n"], "sample.pdf", { type: "application/pdf" });
    const result = await uploadFileContent(authorization, file);

    expect(result.file.id).toBe("file_demo_001");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0];
    expect(init?.credentials).toBe("omit");
    const headers = init?.headers as Headers;
    expect(headers.get("X-CSRF-Token")).toBeNull();
    expect(headers.get("Authorization")).toBeNull();
    expect(triggerSingleFlightRefresh).not.toHaveBeenCalled();
  });

  it("外部域名即便路径形似 /api/v1/files/*/content 也强制 credentials=omit 且不泄露 CSRF 或触发全局登出", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_must_not_leak_1234";
    const authorization = sampleAuthorization(
      "https://s3.example.test/api/v1/files/file_demo_001/content?X-Amz-Signature=abc",
    );
    const fetchMock = vi.fn<typeof fetch>(async () => new Response("SignatureExpired", { status: 401 }));
    vi.stubGlobal("fetch", fetchMock);

    const file = new File(["%PDF-1.7\n"], "sample.pdf", { type: "application/pdf" });
    await expect(uploadFileContent(authorization, file)).rejects.toMatchObject({ status: 401 });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0];
    expect(init?.credentials).toBe("omit");
    const headers = init?.headers as Headers;
    expect(headers.get("X-CSRF-Token")).toBeNull();
    expect(headers.get("Authorization")).toBeNull();
    expect(triggerSingleFlightRefresh).not.toHaveBeenCalled();
    expect(notifyUnauthorized).not.toHaveBeenCalled();
  });

  it("同源代理上传遇 401 且无 CSRF Cookie 或刷新重试仍 401 时通知全局未授权处理器", async () => {
    const authorization = sampleAuthorization("/api/v1/files/file_demo_001/content");
    const file = new File(["%PDF-1.7\n"], "sample.pdf", { type: "application/pdf" });

    // 场景 1：无 CSRF Cookie 时不调用刷新，直接触发 notifyUnauthorized。
    cookieJar.cookie = "";
    const noCsrfFetch = vi.fn<typeof fetch>(
      async () => new Response(JSON.stringify({ detail: "Unauthorized", error_code: "unauthorized" }), { status: 401 }),
    );
    vi.stubGlobal("fetch", noCsrfFetch);
    await expect(uploadFileContent(authorization, file)).rejects.toMatchObject({ status: 401, code: "unauthorized" });
    expect(triggerSingleFlightRefresh).not.toHaveBeenCalled();
    expect(notifyUnauthorized).toHaveBeenCalledTimes(1);

    // 场景 2：有 CSRF Cookie 且刷新成功但重试仍返回 401 时，触发 notifyUnauthorized。
    vi.clearAllMocks();
    cookieJar.cookie = "md2word_csrf_token=csrf_valid_123456";
    vi.mocked(triggerSingleFlightRefresh).mockResolvedValue(undefined);
    const still401Fetch = vi.fn<typeof fetch>(
      async () => new Response(JSON.stringify({ detail: "Disabled", error_code: "invalid_token" }), { status: 401 }),
    );
    vi.stubGlobal("fetch", still401Fetch);
    await expect(uploadFileContent(authorization, file)).rejects.toMatchObject({ status: 401, code: "invalid_token" });
    expect(triggerSingleFlightRefresh).toHaveBeenCalledTimes(1);
    expect(still401Fetch).toHaveBeenCalledTimes(2);
    expect(notifyUnauthorized).toHaveBeenCalledTimes(1);
  });
});
