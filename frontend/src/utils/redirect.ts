// 文件：frontend/src/utils/redirect.ts
// 用途：校验并归一化站内重定向路径与同源重载地址，阻断协议相对（//evil.com）与外部开放重定向。

const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;
const INTERNAL_ORIGIN_SENTINEL = "https://md2word.invalid";

export type SanitizeRedirectOptions = {
  allowLogin?: boolean;
};

/** 仅放行单斜杠开头的合法站内路径，拒绝 //、\、控制字符、外部协议与登录循环。 */
export function sanitizeInternalRedirect(
  raw: unknown,
  options: SanitizeRedirectOptions = {},
): string | null {
  if (typeof raw !== "string") {
    return null;
  }
  const trimmed = raw.trim();
  if (!trimmed || !trimmed.startsWith("/") || trimmed.startsWith("//")) {
    return null;
  }
  if (trimmed.includes("\\") || CONTROL_CHAR_RE.test(trimmed)) {
    return null;
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed, INTERNAL_ORIGIN_SENTINEL);
  } catch {
    return null;
  }
  if (parsed.origin !== INTERNAL_ORIGIN_SENTINEL) {
    return null;
  }
  // 点段归一化后（如 /.//evil.com -> //evil.com）必须二次复核 pathname，阻断协议相对绕过。
  if (!parsed.pathname.startsWith("/") || parsed.pathname.startsWith("//")) {
    return null;
  }
  if (!options.allowLogin && parsed.pathname.replace(/\/+$/, "").toLowerCase() === "/login") {
    return null;
  }
  return `${parsed.pathname}${parsed.search}${parsed.hash}`;
}

/** 校验整页重载目标是否为合法站内路径或与当前页面 origin 严格同源。 */
export function isSafeSameOriginReloadTarget(href: unknown, currentOrigin?: string): boolean {
  if (typeof href !== "string") {
    return false;
  }
  const trimmed = href.trim();
  if (!trimmed || trimmed.includes("\\") || CONTROL_CHAR_RE.test(trimmed)) {
    return false;
  }
  if (trimmed.startsWith("/")) {
    return sanitizeInternalRedirect(trimmed, { allowLogin: true }) !== null;
  }
  if (!currentOrigin) {
    return false;
  }
  try {
    const base = new URL(currentOrigin);
    if (base.protocol !== "http:" && base.protocol !== "https:") {
      return false;
    }
    const resolved = new URL(trimmed);
    return (
      (resolved.protocol === "http:" || resolved.protocol === "https:") &&
      resolved.origin === base.origin &&
      !resolved.pathname.startsWith("//")
    );
  } catch {
    return false;
  }
}
