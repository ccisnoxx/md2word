// 文件：frontend/src/api/client.test.ts
// 用途：验证 apiClient 的 withCredentials、X-CSRF-Token 注入、并发 401 单飞刷新与边界豁免规则。
import { AxiosError, AxiosHeaders, type AxiosAdapter, type InternalAxiosRequestConfig } from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { apiClient, setUnauthorizedHandler } from "@/api/client";

const originalAdapter = apiClient.defaults.adapter;
let cookieJar: { cookie: string };

function makeHttpError(
  config: InternalAxiosRequestConfig,
  status: number,
  code: string,
  detail: string,
): AxiosError {
  return new AxiosError(detail, AxiosError.ERR_BAD_REQUEST, config, undefined, {
    status,
    statusText: String(status),
    headers: {},
    config,
    data: { detail, error_code: code },
  });
}

function headerValue(config: InternalAxiosRequestConfig, name: string): string | undefined {
  const headers = AxiosHeaders.from(config.headers);
  const value = headers.get(name);
  return typeof value === "string" ? value : undefined;
}

describe("apiClient Cookie 会话、CSRF 注入与单飞刷新", () => {
  beforeEach(() => {
    cookieJar = { cookie: "" };
    vi.stubGlobal("document", cookieJar);
    setUnauthorizedHandler(null);
  });

  afterEach(() => {
    apiClient.defaults.adapter = originalAdapter;
    setUnauthorizedHandler(null);
    vi.unstubAllGlobals();
  });

  it("启用 withCredentials，写请求自动附带 X-CSRF-Token 且不发送 Authorization", async () => {
    expect(apiClient.defaults.withCredentials).toBe(true);
    cookieJar.cookie = "other=1; md2word_csrf_token=csrf_token_alpha_1234";

    const recorded: Array<{ method?: string; url?: string; csrf?: string; auth?: string }> = [];
    const adapter: AxiosAdapter = async (config) => {
      recorded.push({
        method: config.method,
        url: config.url,
        csrf: headerValue(config, "X-CSRF-Token"),
        auth: headerValue(config, "Authorization"),
      });
      return {
        status: 200,
        statusText: "OK",
        headers: {},
        config,
        data: { ok: true },
      };
    };
    apiClient.defaults.adapter = adapter;

    await apiClient.get("/api/v1/document-jobs");
    await apiClient.post("/api/v1/document-jobs", { source_file_id: "file_1" });
    await apiClient.patch("/api/v1/users/u1", { status: "active" });
    await apiClient.delete("/api/v1/saved-views/v1");

    expect(recorded).toEqual([
      { method: "get", url: "/api/v1/document-jobs", csrf: undefined, auth: undefined },
      { method: "post", url: "/api/v1/document-jobs", csrf: "csrf_token_alpha_1234", auth: undefined },
      { method: "patch", url: "/api/v1/users/u1", csrf: "csrf_token_alpha_1234", auth: undefined },
      { method: "delete", url: "/api/v1/saved-views/v1", csrf: "csrf_token_alpha_1234", auth: undefined },
    ]);
  });

  it("并发 401 请求并合为单次 /auth/refresh，并使用轮换后的新 CSRF 令牌重放原请求", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_token_old_1234";
    const unauthorized = vi.fn();
    setUnauthorizedHandler(unauthorized);

    let refreshCount = 0;
    let refreshed = false;
    const postCsrfHeaders: Array<string | undefined> = [];

    const adapter: AxiosAdapter = async (config) => {
      if (config.url === "/api/v1/auth/refresh") {
        refreshCount += 1;
        expect(headerValue(config, "X-CSRF-Token")).toBe("csrf_token_old_1234");
        // 模拟服务端轮换 CSRF Cookie。
        await Promise.resolve();
        refreshed = true;
        cookieJar.cookie = "md2word_csrf_token=csrf_token_new_5678";
        return {
          status: 200,
          statusText: "OK",
          headers: {},
          config,
          data: { id: "user_1" },
        };
      }

      if (config.url === "/api/v1/document-jobs" && config.method === "post") {
        postCsrfHeaders.push(headerValue(config, "X-CSRF-Token"));
      }

      if (!refreshed) {
        throw makeHttpError(config, 401, "token_expired", "Access cookie expired.");
      }

      return {
        status: 200,
        statusText: "OK",
        headers: {},
        config,
        data: { endpoint: config.url, ok: true },
      };
    };
    apiClient.defaults.adapter = adapter;

    const [getResult, postResult] = await Promise.all([
      apiClient.get("/api/v1/auth/me"),
      apiClient.post("/api/v1/document-jobs", { source_file_id: "file_1" }),
    ]);

    expect(refreshCount).toBe(1);
    expect(getResult).toEqual({ endpoint: "/api/v1/auth/me", ok: true });
    expect(postResult).toEqual({ endpoint: "/api/v1/document-jobs", ok: true });
    expect(postCsrfHeaders).toEqual(["csrf_token_old_1234", "csrf_token_new_5678"]);
    expect(unauthorized).not.toHaveBeenCalled();
  });

  it("并发 401 刷新失败时只调用一次未授权回调，避免重复跳转", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_token_old_1234";
    const unauthorized = vi.fn();
    setUnauthorizedHandler(unauthorized);

    let refreshCount = 0;
    const adapter: AxiosAdapter = async (config) => {
      if (config.url === "/api/v1/auth/refresh") {
        refreshCount += 1;
        await Promise.resolve();
        throw makeHttpError(config, 401, "token_expired", "Refresh token expired.");
      }
      throw makeHttpError(config, 401, "token_expired", "Access cookie expired.");
    };
    apiClient.defaults.adapter = adapter;

    const results = await Promise.allSettled([
      apiClient.get("/api/v1/document-jobs"),
      apiClient.get("/api/v1/auth/me"),
    ]);

    expect(refreshCount).toBe(1);
    expect(results.every((item) => item.status === "rejected")).toBe(true);
    expect(unauthorized).toHaveBeenCalledTimes(1);
    expect(unauthorized.mock.calls[0][0]).toMatchObject({ status: 401, code: "token_expired" });
  });

  it("无 CSRF Cookie 时跳过静默刷新并直接触发未授权回调", async () => {
    cookieJar.cookie = "";
    const unauthorized = vi.fn();
    setUnauthorizedHandler(unauthorized);

    const calledUrls: string[] = [];
    const adapter: AxiosAdapter = async (config) => {
      calledUrls.push(config.url || "");
      throw makeHttpError(config, 401, "unauthorized", "Authentication required.");
    };
    apiClient.defaults.adapter = adapter;

    await expect(apiClient.get("/api/v1/auth/me")).rejects.toMatchObject({
      status: 401,
      code: "unauthorized",
    });

    expect(calledUrls).toEqual(["/api/v1/auth/me"]);
    expect(unauthorized).toHaveBeenCalledTimes(1);
  });

  it("登录与登出接口返回 401 时既不触发刷新也不触发全局未授权回调", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_token_existing_1234";
    const unauthorized = vi.fn();
    setUnauthorizedHandler(unauthorized);

    const calledUrls: string[] = [];
    const adapter: AxiosAdapter = async (config) => {
      calledUrls.push(config.url || "");
      throw makeHttpError(config, 401, "invalid_credentials", "Invalid credentials.");
    };
    apiClient.defaults.adapter = adapter;

    await expect(apiClient.post("/api/v1/auth/login", { username: "a", password: "b" })).rejects.toMatchObject({
      status: 401,
      code: "invalid_credentials",
    });
    await expect(apiClient.post("/api/v1/auth/logout")).rejects.toMatchObject({
      status: 401,
    });

    expect(calledUrls).toEqual(["/api/v1/auth/login", "/api/v1/auth/logout"]);
    expect(unauthorized).not.toHaveBeenCalled();
  });

  it("跨标签页并发刷新遭遇 CSRF 轮换 403 时自动以新 Cookie 重试一次，避免误踢登出", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_tab_v1_1234";
    const unauthorized = vi.fn();
    setUnauthorizedHandler(unauthorized);

    let refreshAttempts = 0;
    const refreshHeadersSent: Array<string | undefined> = [];
    let refreshed = false;

    const adapter: AxiosAdapter = async (config) => {
      if (config.url === "/api/v1/auth/refresh") {
        refreshAttempts += 1;
        const sent = headerValue(config, "X-CSRF-Token");
        refreshHeadersSent.push(sent);
        if (refreshAttempts === 1) {
          // 模拟另一标签页抢先完成刷新并轮换了浏览器 Cookie，导致本次请求携带旧 CSRF 命中 403 csrf_failed。
          cookieJar.cookie = "md2word_csrf_token=csrf_tab_v2_5678";
          throw makeHttpError(config, 403, "csrf_failed", "CSRF token rotated by sibling tab.");
        }
        refreshed = true;
        cookieJar.cookie = "md2word_csrf_token=csrf_tab_v3_9999";
        return {
          status: 200,
          statusText: "OK",
          headers: {},
          config,
          data: { id: "user_1" },
        };
      }

      if (!refreshed) {
        throw makeHttpError(config, 401, "token_expired", "Access cookie expired.");
      }
      return {
        status: 200,
        statusText: "OK",
        headers: {},
        config,
        data: { ok: true },
      };
    };
    apiClient.defaults.adapter = adapter;

    const result = await apiClient.get("/api/v1/document-jobs");
    expect(result).toEqual({ ok: true });
    expect(refreshAttempts).toBe(2);
    expect(refreshHeadersSent).toEqual(["csrf_tab_v1_1234", "csrf_tab_v2_5678"]);
    expect(unauthorized).not.toHaveBeenCalled();
  });

  it("等跨标签页 Web Lock 期间 CSRF Cookie 已被轮换时直接复用新会话，不再重复调用 /refresh", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_before_lock_1111";
    const unauthorized = vi.fn();
    setUnauthorizedHandler(unauthorized);

    vi.stubGlobal("navigator", {
      locks: {
        request: async (_name: string, callback: () => Promise<unknown>) => {
          // 模拟排在前面的标签页刚释放锁并把 CSRF Cookie 轮换为新值。
          cookieJar.cookie = "md2word_csrf_token=csrf_after_lock_2222";
          return callback();
        },
      },
    });

    let refreshCount = 0;
    let getAttempts = 0;
    const adapter: AxiosAdapter = async (config) => {
      if (config.url === "/api/v1/auth/refresh") {
        refreshCount += 1;
        return { status: 200, statusText: "OK", headers: {}, config, data: {} };
      }
      getAttempts += 1;
      if (getAttempts === 1) {
        throw makeHttpError(config, 401, "token_expired", "Access cookie expired.");
      }
      return { status: 200, statusText: "OK", headers: {}, config, data: { reused: true } };
    };
    apiClient.defaults.adapter = adapter;

    const result = await apiClient.get("/api/v1/auth/me");
    expect(result).toEqual({ reused: true });
    expect(refreshCount).toBe(0);
    expect(getAttempts).toBe(2);
    expect(unauthorized).not.toHaveBeenCalled();
  });

  it("普通写请求遇跨标签页 CSRF 轮换 403 时使用最新 Cookie 自动重试一次", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_write_old_1111";
    const sentTokens: Array<string | undefined> = [];

    const adapter: AxiosAdapter = async (config) => {
      const sent = headerValue(config, "X-CSRF-Token");
      sentTokens.push(sent);
      if (sentTokens.length === 1) {
        cookieJar.cookie = "md2word_csrf_token=csrf_write_new_2222";
        throw makeHttpError(config, 403, "csrf_failed", "CSRF mismatch after sibling refresh.");
      }
      return { status: 200, statusText: "OK", headers: {}, config, data: { saved: true } };
    };
    apiClient.defaults.adapter = adapter;

    const result = await apiClient.post("/api/v1/document-jobs", { source_file_id: "file_1" });
    expect(result).toEqual({ saved: true });
    expect(sentTokens).toEqual(["csrf_write_old_1111", "csrf_write_new_2222"]);
  });

  it("浏览器拒绝 navigator.locks.request 时降级直接刷新而不中断 401 恢复", async () => {
    cookieJar.cookie = "md2word_csrf_token=csrf_lock_denied_1111";
    const unauthorized = vi.fn();
    setUnauthorizedHandler(unauthorized);

    vi.stubGlobal("navigator", {
      locks: {
        request: vi.fn().mockRejectedValue(new DOMException("SecurityError", "SecurityError")),
      },
    });

    let refreshed = false;
    const adapter: AxiosAdapter = async (config) => {
      if (config.url === "/api/v1/auth/refresh") {
        refreshed = true;
        cookieJar.cookie = "md2word_csrf_token=csrf_lock_denied_2222";
        return { status: 200, statusText: "OK", headers: {}, config, data: {} };
      }
      if (!refreshed) {
        throw makeHttpError(config, 401, "token_expired", "Access cookie expired.");
      }
      return { status: 200, statusText: "OK", headers: {}, config, data: { recovered: true } };
    };
    apiClient.defaults.adapter = adapter;

    const result = await apiClient.get("/api/v1/auth/me");
    expect(result).toEqual({ recovered: true });
    expect(unauthorized).not.toHaveBeenCalled();
  });
});
