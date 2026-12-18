import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { readActiveChatSession, subscribeActiveChatSessionRequests } from "@/lib/active-chat-session";
import { watchVoiceSnapshots } from "./voiceSync";

const bus = vi.hoisted(() => {
  const listeners = new Map<string, (event: { payload: unknown }) => void>();
  return {
    listeners,
    emit: vi.fn(async (name: string, payload: unknown) => listeners.get(name)?.({ payload })),
    listen: vi.fn(async (name: string, handler: (event: { payload: unknown }) => void) => {
      listeners.set(name, handler);
      return () => listeners.delete(name);
    }),
  };
});

vi.mock("@/utils/tauri", () => ({ isTauri: () => true }));
vi.mock("@tauri-apps/api/event", () => bus);

beforeEach(() => {
  vi.stubGlobal("window", new EventTarget());
  vi.clearAllMocks();
  bus.listeners.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("cross-window call selection", () => {
  it("subscribes before asking and captures the chat owner's original creation identity", async () => {
    let selection = { sessionId: "s1", createdAt: "original" };
    const close = subscribeActiveChatSessionRequests(() => selection);
    const first = await readActiveChatSession();
    selection = { sessionId: "s1", createdAt: "recreated" };
    const second = await readActiveChatSession();
    expect(first).toMatchObject({ sessionId: "s1", createdAt: "original" });
    expect(second).toMatchObject({ sessionId: "s1", createdAt: "recreated" });
    expect(bus.listeners.has("chat://active-session")).toBe(false);
    close();
    expect(bus.listeners.size).toBe(0);
  });

  it("does not take a stale broadcast as permission to dial or create a session", async () => {
    vi.useFakeTimers();
    const result = readActiveChatSession();
    await vi.advanceTimersByTimeAsync(1);
    await bus.emit("chat://active-session", { sessionId: "old", createdAt: "old" });
    await bus.emit("chat://active-session", { sessionId: null, newSession: true, requestId: "stale" });
    await vi.runAllTimersAsync();
    await expect(result).resolves.toBeNull();
    expect(bus.listeners.size).toBe(0);
  });

  it("handles subscription completion after timeout without leaving handlers", async () => {
    vi.useFakeTimers();
    const cleanup = vi.fn();
    bus.listen.mockImplementationOnce(async () => {
      await new Promise((resolve) => setTimeout(resolve, 3000));
      return cleanup;
    });
    const result = readActiveChatSession();
    await vi.runAllTimersAsync();
    expect(await result).toBeNull();
    expect(cleanup).toHaveBeenCalledOnce();
    expect(bus.emit).not.toHaveBeenCalled();
  });
});

describe("voice state calibration", () => {
  it("rechecks owner changes, ignores old revisions and prevents post-disposal updates", async () => {
    const apply = vi.fn();
    const stop = watchVoiceSnapshots(apply);
    await vi.waitFor(() => expect(bus.emit).toHaveBeenCalledTimes(1));
    const request = () => (bus.emit.mock.calls.filter(([name]) =>
      name === "voice://snapshot-request").at(-1)![1] as { id: string }).id;
    const replyTo = request();
    const send = (owner: string, revision: number, phase: string, id?: string) =>
      bus.emit("voice://state", { owner, revision, phase, replyTo: id });
    await send("first", 1, "idle", replyTo);
    await send("first", 3, "active");
    await send("first", 2, "idle");
    await send("second", 1, "idle");
    expect(request()).not.toBe(replyTo);
    await send("second", 3, "joining_room");
    await send("second", 2, "preflighting", request());
    await send("first", 4, "ended");
    await send("first", 5, "ended", replyTo);
    stop();
    await send("second", 4, "active");
    expect(apply.mock.calls.map(([snapshot]) => snapshot.phase)).toEqual(["idle", "active", "joining_room"]);
    expect(bus.listeners.size).toBe(0);
  });
});
