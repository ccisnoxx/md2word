// 文件：frontend/src/utils/authStorage.ts
// 用途：管理浏览器端 CSRF Cookie 读取与旧版 localStorage 令牌残留清理（不再持久化任何访问令牌）。

export const LEGACY_TOKEN_STORAGE_KEY = "md2word.frontend.access_token";
export const DEFAULT_CSRF_COOKIE_NAME = "md2word_csrf_token";

function browserStorage(): Storage | null {
  return typeof window === "undefined" ? null : window.localStorage;
}

/** 清理升级前遗留在 localStorage 中的旧版访问令牌，避免浏览器继续保留长期明文 JWT。 */
export function purgeLegacyStoredToken(): void {
  try {
    browserStorage()?.removeItem(LEGACY_TOKEN_STORAGE_KEY);
  } catch {
    // 隐私模式或受限存储环境下忽略 localStorage 清理异常。
  }
}

/** 从 document.cookie 中读取前端可见的 CSRF 令牌，用于写请求 X-CSRF-Token 双重提交校验。 */
export function getCsrfTokenFromCookie(cookieName: string = DEFAULT_CSRF_COOKIE_NAME): string | null {
  if (typeof document === "undefined" || typeof document.cookie !== "string" || !document.cookie) {
    return null;
  }
  const prefix = `${cookieName}=`;
  for (const part of document.cookie.split(";")) {
    const trimmed = part.trim();
    if (!trimmed.startsWith(prefix)) {
      continue;
    }
    const rawValue = trimmed.slice(prefix.length).trim();
    if (!rawValue) {
      return null;
    }
    try {
      return decodeURIComponent(rawValue);
    } catch {
      return rawValue;
    }
  }
  return null;
}
