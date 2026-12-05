// 文件：frontend/src/stores/auth.ts
// 用途：基于 HttpOnly Cookie 会话管理当前登录用户状态与权限，不再在 localStorage 中持久化令牌。
import { computed, ref } from "vue";
import { defineStore } from "pinia";

import { authApi } from "@/api/auth";
import type { AuthLoginRequest, AuthTokenResponse, CurrentUserResponse } from "@/api/types";
import { broadcastAuthSessionEvent } from "@/utils/authSessionSync";
import { purgeLegacyStoredToken } from "@/utils/authStorage";

const OPERATOR_PERMISSIONS = [
  "document_jobs:read",
  "document_jobs:create",
  "document_jobs:download",
  "document_jobs:retry",
  "document_jobs:cancel",
  "document_jobs:archive",
  "document_jobs:clone",
  "translation_qa:read",
  "translation_qa:write",
  "term_proposals:read",
  "term_proposals:create",
];

const ADMIN_EXTRA_PERMISSIONS = [
  "settings:read",
  "settings:write",
  "system:read",
  "ops:read",
  "ops:write",
  "audit:read",
  "users:manage",
  "files:retention",
  "term_proposals:review",
];

function fallbackPermissions(role: string): string[] {
  const permissions = [...OPERATOR_PERMISSIONS];
  if (role === "admin") {
    permissions.push(...ADMIN_EXTRA_PERMISSIONS);
  }
  return permissions;
}

function normalizeUser(response: CurrentUserResponse): CurrentUserResponse {
  const role = response.role;
  const roles = Array.isArray(response.roles) && response.roles.length ? response.roles : [role];
  const permissions =
    Array.isArray(response.permissions) && response.permissions.length ? response.permissions : fallbackPermissions(role);
  return {
    ...response,
    department_id: response.department_id || "default_department",
    roles,
    permissions,
  };
}

function userFromTokenResponse(response: AuthTokenResponse): CurrentUserResponse {
  return normalizeUser({
    id: response.user_id,
    username: response.username,
    role: response.role,
    roles: Array.isArray(response.roles) && response.roles.length ? response.roles : [response.role],
    permissions:
      Array.isArray(response.permissions) && response.permissions.length
        ? response.permissions
        : fallbackPermissions(response.role),
    tenant_id: response.tenant_id,
    company_id: response.company_id,
    department_id: response.department_id || "default_department",
    display_name: null,
  });
}

export const useAuthStore = defineStore("auth", () => {
  // 初始化时主动清除升级前浏览器遗留在 localStorage 中的旧版 JWT。
  purgeLegacyStoredToken();

  const user = ref<CurrentUserResponse | null>(null);
  const bootstrapped = ref(false);

  const isAuthenticated = computed(() => Boolean(user.value));
  const roles = computed(() => user.value?.roles ?? []);
  const permissions = computed(() => user.value?.permissions ?? []);

  async function login(payload: AuthLoginRequest): Promise<void> {
    const response = await authApi.login(payload);
    user.value = userFromTokenResponse(response);
    bootstrapped.value = true;
    purgeLegacyStoredToken();
    broadcastAuthSessionEvent({ type: "login", userId: user.value?.id ?? null });
  }

  async function loadCurrentUser(): Promise<CurrentUserResponse | null> {
    try {
      const profile = await authApi.me();
      if (!profile || !profile.id) {
        user.value = null;
        bootstrapped.value = true;
        return null;
      }
      user.value = normalizeUser(profile);
      bootstrapped.value = true;
      return user.value;
    } catch (error) {
      user.value = null;
      bootstrapped.value = true;
      throw error;
    }
  }

  function hasRole(requiredRoles: string | string[]): boolean {
    const expected = Array.isArray(requiredRoles) ? requiredRoles : [requiredRoles];
    return expected.some((role) => roles.value.includes(role));
  }

  function hasPermission(requiredPermissions: string | string[]): boolean {
    const expected = Array.isArray(requiredPermissions) ? requiredPermissions : [requiredPermissions];
    return expected.some((permission) => permissions.value.includes(permission));
  }

  /** 仅清空本地会话状态，供 401 被动失效、改密后重登与测试复位使用（不发网络登出请求）。 */
  function clearSession(): void {
    user.value = null;
    bootstrapped.value = true;
    purgeLegacyStoredToken();
  }

  /** 用户主动退出：尽力调用后端清理 HttpOnly Cookie，无论网络结果如何均清空本地状态。 */
  async function logout(): Promise<void> {
    try {
      await authApi.logout();
    } catch {
      // 后端会话已失效或网络中断时仍继续清理本地状态。
    } finally {
      clearSession();
      broadcastAuthSessionEvent({ type: "logout" });
    }
  }

  return {
    user,
    bootstrapped,
    isAuthenticated,
    roles,
    permissions,
    login,
    loadCurrentUser,
    hasRole,
    hasPermission,
    clearSession,
    logout,
  };
});
