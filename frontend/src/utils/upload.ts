// 文件：frontend/src/utils/upload.ts
// 用途：PDF 上传前置校验及受控二进制上传（同源代理上传携带 Cookie+CSRF，外部 S3 预签名显式不带凭据）。
import { notifyUnauthorized, triggerSingleFlightRefresh } from "@/api/client";
import type { FileUploadResponse, FileUploadUrlResponse } from "@/api/types";
import { getCsrfTokenFromCookie } from "@/utils/authStorage";
import { normalizeApiErrorBody, type ApiClientError } from "@/utils/errors";

const DEFAULT_MAX_UPLOAD_BYTES = 52_428_800;
const API_PROXY_UPLOAD_PATH_RE = /^\/api\/v1\/files\/[^/]+\/content$/;

export function getMaxUploadBytes(): number {
  const configured = Number(import.meta.env.VITE_MAX_UPLOAD_BYTES || DEFAULT_MAX_UPLOAD_BYTES);
  return Number.isFinite(configured) && configured > 0 ? configured : DEFAULT_MAX_UPLOAD_BYTES;
}

export function validatePdfFile(file: File): string | null {
  const hasPdfName = file.name.toLowerCase().endsWith(".pdf");
  const hasPdfType = file.type === "application/pdf" || file.type === "";

  if (!hasPdfName || !hasPdfType) {
    return "请选择 PDF 文件。";
  }
  if (file.size > getMaxUploadBytes()) {
    return `文件大小超过限制，当前上限为 ${Math.round(getMaxUploadBytes() / 1024 / 1024)} MB。`;
  }
  return null;
}

function buildUploadHeaders(
  authorization: FileUploadUrlResponse,
  file: File,
  isProxyUpload: boolean,
): Headers {
  const headers = new Headers(authorization.headers);
  if (!headers.has("Content-Type")) {
    headers.set("Content-Type", file.type || "application/pdf");
  }
  if (isProxyUpload) {
    const csrfToken = getCsrfTokenFromCookie();
    if (csrfToken) {
      headers.set("X-CSRF-Token", csrfToken);
    }
  }
  return headers;
}

export async function uploadFileContent(
  authorization: FileUploadUrlResponse,
  file: File,
  _legacyToken?: string | null,
): Promise<FileUploadResponse> {
  const isProxyUpload = isApiProxyUploadUrl(authorization.upload_url);
  const credentials: RequestCredentials = isProxyUpload ? "include" : "omit";

  let response = await fetch(authorization.upload_url, {
    method: authorization.method,
    headers: buildUploadHeaders(authorization, file, isProxyUpload),
    credentials,
    body: file,
  });

  // 同源代理上传若遇 401：有 CSRF 会话提示时触发单飞刷新并重试一次；无提示或重试仍 401 时通知全局未授权处理器。
  if (response.status === 401 && isProxyUpload) {
    if (Boolean(getCsrfTokenFromCookie())) {
      await triggerSingleFlightRefresh();
      response = await fetch(authorization.upload_url, {
        method: authorization.method,
        headers: buildUploadHeaders(authorization, file, true),
        credentials: "include",
        body: file,
      });
    }
    if (response.status === 401) {
      const apiError = await buildFetchApiError(response);
      notifyUnauthorized(apiError);
      throw apiError;
    }
  }

  if (!response.ok) {
    throw await buildFetchApiError(response);
  }

  return await parseUploadSuccess(response, authorization, isProxyUpload);
}

function allowedApiOrigins(baseOrigin: string): Set<string> {
  const origins = new Set<string>([baseOrigin]);
  const configuredBase = import.meta.env.VITE_API_BASE_URL;
  if (typeof configuredBase === "string" && configuredBase.trim()) {
    try {
      origins.add(new URL(configuredBase, baseOrigin).origin);
    } catch {
      // 忽略非法构建期 API 地址，仅保留当前页面同源。
    }
  }
  return origins;
}

export function isApiProxyUploadUrl(uploadUrl: string): boolean {
  try {
    const baseOrigin = typeof window !== "undefined" ? window.location.origin : "http://localhost";
    const parsed = new URL(uploadUrl, baseOrigin);
    if (!allowedApiOrigins(baseOrigin).has(parsed.origin)) {
      return false;
    }
    return API_PROXY_UPLOAD_PATH_RE.test(parsed.pathname);
  } catch {
    return false;
  }
}

async function buildFetchApiError(response: Response): Promise<ApiClientError> {
  const traceId = response.headers.get("x-trace-id");
  const text = await response.text();
  if (!text) {
    return {
      status: response.status,
      message: response.statusText || "上传失败。",
      traceId: traceId || undefined,
      raw: null,
    };
  }

  try {
    return normalizeApiErrorBody(response.status, JSON.parse(text), traceId);
  } catch {
    return {
      status: response.status,
      message: text,
      traceId: traceId || undefined,
      raw: text,
    };
  }
}

async function parseUploadSuccess(
  response: Response,
  authorization: FileUploadUrlResponse,
  isProxyUpload: boolean,
): Promise<FileUploadResponse> {
  const text = await response.text();
  if (!text.trim()) {
    if (isProxyUpload) {
      throw {
        status: response.status,
        code: "invalid_upload_response",
        message: "文件上传接口没有返回文件登记结果。",
        raw: null,
      } satisfies ApiClientError;
    }
    return { file: authorization.file };
  }

  try {
    const parsed = JSON.parse(text) as Partial<FileUploadResponse>;
    if (parsed && parsed.file) {
      return parsed as FileUploadResponse;
    }
  } catch {
    if (!isProxyUpload) {
      return { file: authorization.file };
    }
  }

  if (isProxyUpload) {
    throw {
      status: response.status,
      code: "invalid_upload_response",
      message: "文件上传接口返回了非预期结果。",
      raw: text,
    } satisfies ApiClientError;
  }

  return { file: authorization.file };
}
