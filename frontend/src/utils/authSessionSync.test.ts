// 文件：frontend/src/utils/authSessionSync.test.ts
// 用途：验证多标签页会话同步的 BroadcastChannel 与 localStorage storage 降级通道。
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  AUTH_SESSION_STORAGE_EVENT_KEY,
  broadcastAuthSessionEvent,
  subscribeAuthSessionSync,
} from "@/utils/authSessionSync";

describe("authSessionSync 跨标签页会话同步", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("通过 BroadcastChannel 接收其他标签页广播并过滤本标签页回环消息", () => {
    const instances: FakeBroadcastChannel[] = [];
    class FakeBroadcastChannel {
      name: string;
      onmessage: ((event: MessageEvent) => void) | null = null;
      closed = false;

      constructor(name: string) {
        this.name = name;
        instances.push(this);
      }

      postMessage(data: unknown): void {
        for (const peer of instances) {
          if (peer !== this && !peer.closed && peer.name === this.name && peer.onmessage) {
            peer.onmessage({ data } as MessageEvent);
          }
        }
      }

      close(): void {
        this.closed = true;
      }
    }

    vi.stubGlobal("BroadcastChannel", FakeBroadcastChannel);
    const received: Array<{ type: string; userId?: string | null }> = [];
    const unsubscribe = subscribeAuthSessionSync((event) => {
      received.push({ type: event.type, userId: event.userId });
    });

    // 本标签页发出的消息带相同 sender，应被忽略。
    broadcastAuthSessionEvent({ type: "logout" });
    expect(received).toEqual([]);

    // 模拟另一个标签页发送 logout 与 login 广播。
    instances[0].onmessage?.({
      data: { type: "logout", userId: null, at: Date.now(), sender: "remote-tab-1" },
    } as MessageEvent);
    instances[0].onmessage?.({
      data: { type: "login", userId: "user_admin", at: Date.now(), sender: "remote-tab-2" },
    } as MessageEvent);

    expect(received).toEqual([
      { type: "logout", userId: null },
      { type: "login", userId: "user_admin" },
    ]);

    unsubscribe();
    expect(instances[0].closed).toBe(true);
  });

  it("无 BroadcastChannel 时降级通过 storage 事件接收跨标签页通知", () => {
    vi.stubGlobal("BroadcastChannel", undefined);
    const target = new EventTarget();
    const store = new Map<string, string>();
    vi.stubGlobal(
      "window",
      Object.assign(target, {
        localStorage: {
          setItem: (key: string, value: string) => store.set(key, value),
          getItem: (key: string) => store.get(key) ?? null,
        },
      }),
    );

    const received: string[] = [];
    const unsubscribe = subscribeAuthSessionSync((event) => {
      received.push(event.type);
    });

    broadcastAuthSessionEvent({ type: "logout" });
    expect(store.has(AUTH_SESSION_STORAGE_EVENT_KEY)).toBe(true);

    const storageEvent = new Event("storage");
    Object.assign(storageEvent, {
      key: AUTH_SESSION_STORAGE_EVENT_KEY,
      newValue: JSON.stringify({ type: "logout", userId: null, at: Date.now(), sender: "other-tab" }),
    });
    target.dispatchEvent(storageEvent);
    expect(received).toEqual(["logout"]);

    unsubscribe();
  });
});
