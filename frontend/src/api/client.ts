// 文件：frontend/src/api/client.ts
// 用途：封装携带 HttpOnly Cookie 与 X-CSRF-Token 的 Axios 客户端，以及 401 单飞静默刷新重试机制。
import axios, { AxiosHeaders, type AxiosRequestConfig, type InternalAxiosRequestConfig } from "axios";

import { getCsrfTokenFromCookie } from "@/utils/authStorage";
import { normalizeApiError, type ApiClientError } from "@/utils/errors";

type UnauthorizedHandler = (error: ApiClientError) => void;

type AuthAwareRequestConfig = InternalAxiosRequestConfig & {
  _authRefreshed?: boolean;
  _csrfRetried?: boolean;
  _skipAuthRefresh?: boolean;
};

const UNSAFE_HTTP_METHODS = new Set(["post", "put", "patch", "delete"]);
const SKIP_REFRESH_PATHS = ["/api/v1/auth/login", "/api/v1/auth/refresh", "/api/v1/auth/logout"];
const CROSS_TAB_REFRESH_LOCK_NAME = "md2word-auth-refresh";

let unauthorizedHandler: UnauthorizedHandler | null = null;
let pendingRefresh: Promise<void> | null = null;

function readRequestHeader(config: InternalAxiosRequestConfig, name: string): string | null {
  const headers = AxiosHeaders.from(config.headers);
  const value = headers.get(name);
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

/** 支持 Web Locks API 时在同源多标签页间串行化会话刷新；若浏览器环境拒绝锁申请则安全降级直连执行。 */
async function runWithCrossTabRefreshLock<T>(task: () => Promise<T>): Promise<T> {
  if (typeof navigator !== "undefined" && navigator.locks && typeof navigator.locks.request === "function") {
    let entered = false;
    try {
      return await navigator.locks.request(CROSS_TAB_REFRESH_LOCK_NAME, () => {
        entered = true;
        return task();
      });
    } catch (error) {
      if (entered) {
        throw error;
      }
      // 非安全上下文、沙盒 iframe 或受限隐私模式下 navigator.locks.request 可能抛出 SecurityError/NotSupportedError。
      return task();
    }
  }
  return task();
}

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  unauthorizedHandler = handler;
}

/** 供原生 fetch 同源上传等非 Axios 通道在确认会话失效时复用全局未授权处理。 */
export function notifyUnauthorized(error: ApiClientError): void {
  unauthorizedHandler?.(error);
}

function isSkipRefreshUrl(url?: string): boolean {
  if (!url) {
    return false;
  }
  return SKIP_REFRESH_PATHS.some((path) => url.includes(path));
}

export const apiClient = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL || "",
  timeout: 50_000,
  withCredentials: true,
  headers: {
    "Content-Type": "application/json",
  },
});

/** 单飞并合会话刷新：同一时刻多个并发 401（含跨标签页）串行刷新，并在 CSRF 轮换竞态时自动重读 Cookie 重试一次。 */
export function triggerSingleFlightRefresh(): Promise<void> {
  if (!pendingRefresh) {
    const csrfBeforeLock = getCsrfTokenFromCookie();

    const executeRefresh = async (retryOnCsrfRotation: boolean): Promise<void> => {
      const csrfSent = getCsrfTokenFromCookie();
      try {
        await apiClient.post("/api/v1/auth/refresh", undefined, {
          _skipAuthRefresh: true,
        } as AxiosRequestConfig);
      } catch (refreshError) {
        const refreshClientError = normalizeApiError(refreshError);
        if (
          retryOnCsrfRotation &&
          refreshClientError.status === 403 &&
          refreshClientError.code === "csrf_failed"
        ) {
          const latestCsrf = getCsrfTokenFromCookie();
          if (latestCsrf && latestCsrf !== csrfSent) {
            return executeRefresh(false);
          }
        }
        if (refreshClientError.status === 401 || refreshClientError.status === 403) {
          unauthorizedHandler?.(refreshClientError);
        }
        return Promise.reject(refreshClientError);
      }
    };

    pendingRefresh = runWithCrossTabRefreshLock(async () => {
      const csrfInLock = getCsrfTokenFromCookie();
      // 等锁期间若同源另一标签页已完成刷新并轮换了 CSRF Cookie，直接复用新会话，不再重复刷新。
      if (csrfBeforeLock && csrfInLock && csrfInLock !== csrfBeforeLock) {
        return undefined;
      }
      return executeRefresh(true);
    }).finally(() => {
      pendingRefresh = null;
    });
  }
  return pendingRefresh;
}

apiClient.interceptors.request.use((config) => {
  const method = (config.method || "get").toLowerCase();
  if (UNSAFE_HTTP_METHODS.has(method)) {
    const csrfToken = getCsrfTokenFromCookie();
    if (csrfToken) {
      config.headers = AxiosHeaders.from(config.headers);
      config.headers.set("X-CSRF-Token", csrfToken);
    }
  }
  return config;
});

apiClient.interceptors.response.use(
  (response) => response.data,
  async (error) => {
    const clientError = normalizeApiError(error);
    const originalConfig = error?.config as AuthAwareRequestConfig | undefined;

    if (
      clientError.status === 401 &&
      originalConfig &&
      !originalConfig._authRefreshed &&
      !originalConfig._skipAuthRefresh &&
      !isSkipRefreshUrl(originalConfig.url) &&
      Boolean(getCsrfTokenFromCookie())
    ) {
      try {
        await triggerSingleFlightRefresh();
        originalConfig._authRefreshed = true;
        return await apiClient.request(originalConfig);
      } catch (refreshError) {
        return Promise.reject(normalizeApiError(refreshError));
      }
    }

    if (
      clientError.status === 403 &&
      clientError.code === "csrf_failed" &&
      originalConfig &&
      !originalConfig._csrfRetried &&
      !originalConfig._skipAuthRefresh &&
      !isSkipRefreshUrl(originalConfig.url)
    ) {
      const sentCsrf = readRequestHeader(originalConfig, "X-CSRF-Token");
      const latestCsrf = getCsrfTokenFromCookie();
      if (latestCsrf && latestCsrf !== sentCsrf) {
        originalConfig._csrfRetried = true;
        return apiClient.request(originalConfig);
      }
    }

    if (
      clientError.status === 401 &&
      !originalConfig?._skipAuthRefresh &&
      !isSkipRefreshUrl(originalConfig?.url)
    ) {
      unauthorizedHandler?.(clientError);
    }
    return Promise.reject(clientError);
  },
);

export function apiRequest<T>(config: AxiosRequestConfig): Promise<T> {
  return apiClient.request<T, T>(config);
}
