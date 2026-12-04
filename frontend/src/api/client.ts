// 文件：frontend/src/api/client.ts
// 用途：封装携带 HttpOnly Cookie 与 X-CSRF-Token 的 Axios 客户端，以及 401 单飞静默刷新重试机制。
import axios, { AxiosHeaders, type AxiosRequestConfig, type InternalAxiosRequestConfig } from "axios";

import { getCsrfTokenFromCookie } from "@/utils/authStorage";
import { normalizeApiError, type ApiClientError } from "@/utils/errors";

type UnauthorizedHandler = (error: ApiClientError) => void;

type AuthAwareRequestConfig = InternalAxiosRequestConfig & {
  _authRefreshed?: boolean;
  _skipAuthRefresh?: boolean;
};

const UNSAFE_HTTP_METHODS = new Set(["post", "put", "patch", "delete"]);
const SKIP_REFRESH_PATHS = ["/api/v1/auth/login", "/api/v1/auth/refresh", "/api/v1/auth/logout"];

let unauthorizedHandler: UnauthorizedHandler | null = null;
let pendingRefresh: Promise<void> | null = null;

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

/** 单飞并合会话刷新：同一时刻多个并发 401 请求只触发一次 /api/v1/auth/refresh。 */
export function triggerSingleFlightRefresh(): Promise<void> {
  if (!pendingRefresh) {
    pendingRefresh = apiClient
      .post("/api/v1/auth/refresh", undefined, {
        _skipAuthRefresh: true,
      } as AxiosRequestConfig)
      .then(() => undefined)
      .catch((refreshError) => {
        const refreshClientError = normalizeApiError(refreshError);
        if (refreshClientError.status === 401 || refreshClientError.status === 403) {
          unauthorizedHandler?.(refreshClientError);
        }
        return Promise.reject(refreshClientError);
      })
      .finally(() => {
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
