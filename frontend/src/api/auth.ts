// 文件：frontend/src/api/auth.ts
// 用途：封装登录、当前用户恢复、静默刷新、登出与自助改密接口（基于 HttpOnly Cookie 会话）。
import { apiRequest } from "@/api/client";
import type {
  AuthChangePasswordRequest,
  AuthLoginRequest,
  AuthLogoutResponse,
  AuthTokenResponse,
  CurrentUserResponse,
} from "@/api/types";

export const authApi = {
  login(payload: AuthLoginRequest): Promise<AuthTokenResponse> {
    return apiRequest<AuthTokenResponse>({
      url: "/api/v1/auth/login",
      method: "POST",
      data: payload,
    });
  },

  me(): Promise<CurrentUserResponse> {
    return apiRequest<CurrentUserResponse>({
      url: "/api/v1/auth/me",
      method: "GET",
    });
  },

  refresh(): Promise<CurrentUserResponse> {
    return apiRequest<CurrentUserResponse>({
      url: "/api/v1/auth/refresh",
      method: "POST",
    });
  },

  logout(): Promise<AuthLogoutResponse> {
    return apiRequest<AuthLogoutResponse>({
      url: "/api/v1/auth/logout",
      method: "POST",
    });
  },

  changePassword(payload: AuthChangePasswordRequest): Promise<CurrentUserResponse> {
    return apiRequest<CurrentUserResponse>({
      url: "/api/v1/auth/change-password",
      method: "POST",
      data: payload,
    });
  },
};
