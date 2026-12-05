// 文件：frontend/src/utils/download.ts
// 用途：共享任务页面的安全下载链接校验、打开和复制提示。

const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;

export type DownloadLinkNotice = {
  label: string;
  url: string;
  expiresAt: string;
  fileName?: string | null;
  notice?: string;
};

/** 仅允许单斜杠站内路径（/api/...）或 http/https 绝对链接，阻断 javascript:/data:/协议相对链接。 */
export function isSafeDownloadUrl(url: unknown): boolean {
  if (typeof url !== "string") {
    return false;
  }
  const trimmed = url.trim();
  if (!trimmed || trimmed.includes("\\") || CONTROL_CHAR_RE.test(trimmed)) {
    return false;
  }
  if (trimmed.startsWith("/")) {
    return !trimmed.startsWith("//");
  }
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export function safeDownloadHref(url: unknown): string | undefined {
  if (!isSafeDownloadUrl(url)) {
    return undefined;
  }
  return (url as string).trim();
}

export function openDownloadLink(url: string): boolean {
  const safeUrl = safeDownloadHref(url);
  if (!safeUrl) {
    return false;
  }
  // 带 noopener 时 window.open 按规范总是返回 null，无法判断是否被拦截；改为打开后手动断开 opener。
  const opened = window.open(safeUrl, "_blank");
  if (opened === null) {
    return false;
  }
  opened.opener = null;
  return true;
}

export async function copyDownloadLink(url: string): Promise<boolean> {
  if (!navigator.clipboard) {
    return false;
  }
  await navigator.clipboard.writeText(url);
  return true;
}
