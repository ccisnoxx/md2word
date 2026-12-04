// 文件：frontend/src/stores/auth.test.ts
// 用途：验证基于 HttpOnly Cookie 会话的 auth store 权限、零 localStorage 落盘及主动/被动登出语义。
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";

import { authApi } from "@/api/auth";
import { useAuthStore } from "@/stores/auth";
import { LEGACY_TOKEN_STORAGE_KEY } from "@/utils/authStorage";

vi.mock("@/api/auth", () => ({
  authApi: {
    login: vi.fn(),
    me: vi.fn(),
    refresh: vi.fn(),
    logout: vi.fn(),
  },
}));

function stubLocalStorage(initial: Record<string, string> = {}): Map<string, string> {
  const store = new Map<string, string>(Object.entries(initial));
  vi.stubGlobal("window", {
    localStorage: {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => {
        store.set(key, value);
      },
      removeItem: (key: string) => {
        store.delete(key);
      },
    },
  });
  return store;
}

describe("auth store Cookie 会话与权限", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("初始化时清理旧版 localStorage 残留，登录不写回任何访问令牌", async () => {
    const storage = stubLocalStorage({ [LEGACY_TOKEN_STORAGE_KEY]: "legacy_jwt_token" });
    vi.mocked(authApi.login).mockResolvedValue({
      access_token: "token_admin",
      token_type: "bearer",
      expires_in: 3600,
      role: "admin",
      user_id: "user_admin",
      username: "admin",
      tenant_id: "tenant_default",
      company_id: "company_default",
    });

    const auth = useAuthStore();
    expect(storage.has(LEGACY_TOKEN_STORAGE_KEY)).toBe(false);

    await auth.login({ username: "admin", password: "secret" });

    expect(auth.isAuthenticated).toBe(true);
    expect(auth.bootstrapped).toBe(true);
    expect(auth.hasRole("admin")).toBe(true);
    expect(auth.hasPermission("document_jobs:read")).toBe(true);
    expect(auth.hasPermission("ops:read")).toBe(true);
    expect(storage.has(LEGACY_TOKEN_STORAGE_KEY)).toBe(false);
  });

  it("通过 /auth/me 恢复操作员会话时保持管理员权限隔离", async () => {
    stubLocalStorage();
    vi.mocked(authApi.me).mockResolvedValue({
      id: "user_operator",
      username: "operator",
      role: "operator",
      roles: ["operator"],
      permissions: ["document_jobs:read", "term_proposals:read"],
      tenant_id: "tenant_default",
      company_id: "company_default",
      display_name: "Operator",
    });

    const auth = useAuthStore();
    await auth.loadCurrentUser();

    expect(auth.isAuthenticated).toBe(true);
    expect(auth.bootstrapped).toBe(true);
    expect(auth.hasPermission("document_jobs:read")).toBe(true);
    expect(auth.hasPermission("settings:read")).toBe(false);
  });

  it("clearSession 仅清理本地状态，不触发后端登出接口", async () => {
    stubLocalStorage();
    vi.mocked(authApi.me).mockResolvedValue({
      id: "user_operator",
      username: "operator",
      role: "operator",
      roles: ["operator"],
      permissions: ["document_jobs:read"],
      tenant_id: "tenant_default",
      company_id: "company_default",
      display_name: "Operator",
    });

    const auth = useAuthStore();
    await auth.loadCurrentUser();
    expect(auth.isAuthenticated).toBe(true);

    auth.clearSession();
    expect(auth.isAuthenticated).toBe(false);
    expect(auth.user).toBeNull();
    expect(auth.bootstrapped).toBe(true);
    expect(authApi.logout).not.toHaveBeenCalled();
  });

  it("主动 logout 调用后端清理 Cookie，且后端异常时仍清空本地会话", async () => {
    stubLocalStorage();
    vi.mocked(authApi.me).mockResolvedValue({
      id: "user_operator",
      username: "operator",
      role: "operator",
      roles: ["operator"],
      permissions: ["document_jobs:read"],
      tenant_id: "tenant_default",
      company_id: "company_default",
      display_name: "Operator",
    });
    vi.mocked(authApi.logout).mockRejectedValue(new Error("network_down"));

    const auth = useAuthStore();
    await auth.loadCurrentUser();
    await auth.logout();

    expect(authApi.logout).toHaveBeenCalledTimes(1);
    expect(auth.isAuthenticated).toBe(false);
    expect(auth.user).toBeNull();
  });
});
