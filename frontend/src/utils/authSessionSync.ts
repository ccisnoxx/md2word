// 文件：frontend/src/utils/authSessionSync.ts
// 用途：通过 BroadcastChannel（降级 localStorage storage 事件）在同源多标签页间同步登出与切换账号事件，不写入任何令牌。

export type AuthSessionSyncEvent = {
  type: "logout" | "login";
  userId?: string | null;
  at: number;
};

type WireAuthSessionSyncEvent = AuthSessionSyncEvent & {
  sender: string;
};

export const AUTH_SESSION_CHANNEL_NAME = "md2word.auth.session";
export const AUTH_SESSION_STORAGE_EVENT_KEY = "md2word.auth.session_event";

const TAB_INSTANCE_ID = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

function parseWireEvent(raw: unknown): WireAuthSessionSyncEvent | null {
  if (!raw || typeof raw !== "object") {
    return null;
  }
  const candidate = raw as Record<string, unknown>;
  if (candidate.type !== "logout" && candidate.type !== "login") {
    return null;
  }
  if (typeof candidate.at !== "number" || typeof candidate.sender !== "string") {
    return null;
  }
  const userId = typeof candidate.userId === "string" ? candidate.userId : null;
  return {
    type: candidate.type,
    userId,
    at: candidate.at,
    sender: candidate.sender,
  };
}

/** 向同源其他标签页广播会话变更（登出或重新登录），不包含任何敏感凭据。 */
export function broadcastAuthSessionEvent(event: Omit<AuthSessionSyncEvent, "at">): void {
  const payload: WireAuthSessionSyncEvent = {
    type: event.type,
    userId: event.userId ?? null,
    at: Date.now(),
    sender: TAB_INSTANCE_ID,
  };

  if (typeof BroadcastChannel !== "undefined") {
    try {
      const channel = new BroadcastChannel(AUTH_SESSION_CHANNEL_NAME);
      channel.postMessage(payload);
      channel.close();
      return;
    } catch {
      // 回退至 localStorage storage 事件。
    }
  }

  if (typeof window !== "undefined" && window.localStorage) {
    try {
      window.localStorage.setItem(AUTH_SESSION_STORAGE_EVENT_KEY, JSON.stringify(payload));
    } catch {
      // 受限存储环境忽略跨页广播异常。
    }
  }
}

/** 订阅来自同源其他标签页的会话变更事件，返回取消订阅函数。 */
export function subscribeAuthSessionSync(handler: (event: AuthSessionSyncEvent) => void): () => void {
  const cleanups: Array<() => void> = [];

  const dispatchIfRemote = (raw: unknown): void => {
    const parsed = parseWireEvent(raw);
    if (!parsed || parsed.sender === TAB_INSTANCE_ID) {
      return;
    }
    handler({
      type: parsed.type,
      userId: parsed.userId,
      at: parsed.at,
    });
  };

  if (typeof BroadcastChannel !== "undefined") {
    try {
      const channel = new BroadcastChannel(AUTH_SESSION_CHANNEL_NAME);
      channel.onmessage = (messageEvent: MessageEvent) => {
        dispatchIfRemote(messageEvent.data);
      };
      cleanups.push(() => {
        try {
          channel.close();
        } catch {
          // 忽略重复关闭。
        }
      });
    } catch {
      // 忽略构造异常，依赖 storage 降级监听。
    }
  }

  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    const onStorage = (event: Event): void => {
      const storageEvent = event as StorageEvent;
      if (storageEvent.key !== AUTH_SESSION_STORAGE_EVENT_KEY || !storageEvent.newValue) {
        return;
      }
      try {
        dispatchIfRemote(JSON.parse(storageEvent.newValue));
      } catch {
        // 忽略畸形事件内容。
      }
    };
    window.addEventListener("storage", onStorage);
    cleanups.push(() => {
      if (typeof window.removeEventListener === "function") {
        window.removeEventListener("storage", onStorage);
      }
    });
  }

  return () => {
    for (const cleanup of cleanups) {
      cleanup();
    }
  };
}
