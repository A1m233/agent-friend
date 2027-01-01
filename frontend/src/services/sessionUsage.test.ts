import { afterEach, describe, expect, it, vi } from "vitest";

const ready = vi.hoisted(() => vi.fn(() => Promise.resolve()));
vi.mock("@/services/runtime", () => ({ ensureLocalServiceReady: ready }));
import { retainSessionUsage } from "./sessionUsage";

afterEach(() => { vi.unstubAllGlobals(); ready.mockReset(); });

describe("session usage connection", () => {
  it("closes only its own connection when another window still uses the session", async () => {
    const closes: ReturnType<typeof vi.fn>[] = [];
    vi.stubGlobal("EventSource", class {
      close = vi.fn();
      constructor() { closes.push(this.close); }
    });
    ready.mockResolvedValue(undefined);
    const closeOld = retainSessionUsage("a");
    const closeNew = retainSessionUsage("a");
    await Promise.resolve();
    closeOld();
    expect(closes[0]).toHaveBeenCalledOnce();
    expect(closes[1]).not.toHaveBeenCalled();
    closeNew();
    expect(closes[1]).toHaveBeenCalledOnce();
  });

  it("only uses a bounded draft pin for chat and prevents passive EventSource reconnection", async () => {
    const streams: { url: string; onerror?: () => void; close: ReturnType<typeof vi.fn> }[] = [];
    vi.stubGlobal("EventSource", class {
      close = vi.fn();
      constructor(public url: string) { streams.push(this); }
    });
    ready.mockResolvedValue(undefined);
    const closeDraft = retainSessionUsage("im/g:1", "draft");
    const closeVoice = retainSessionUsage("im/g:1");
    await Promise.resolve();
    expect(streams.map(stream => stream.url)).toEqual([
      expect.stringMatching(/\/sessions\/im%2Fg%3A1\/usage\?draft=true$/),
      expect.stringMatching(/\/sessions\/im%2Fg%3A1\/usage$/),
    ]);
    streams[0].onerror!();
    expect(streams[0].close).toHaveBeenCalledOnce();
    expect(streams[1].onerror).toBeUndefined();
    closeDraft();
    expect(streams[0].close).toHaveBeenCalledOnce();
    expect(streams[1].close).not.toHaveBeenCalled();
    closeVoice();
    expect(streams[1].close).toHaveBeenCalledOnce();
  });

  it("does not retry an unavailable draft bridge on a timer", async () => {
    vi.useFakeTimers();
    try {
      ready.mockRejectedValue(new Error("offline"));
      const close = retainSessionUsage("draft", "draft");
      await vi.advanceTimersByTimeAsync(60_000);
      expect(ready).toHaveBeenCalledOnce();
      close();
    } finally { vi.useRealTimers(); }
  });

  it("does not resurrect a closed view after readiness finishes", async () => {
    let resolve!: () => void;
    ready.mockReturnValue(new Promise<void>((done) => { resolve = done; }));
    const create = vi.fn();
    vi.stubGlobal("EventSource", create);
    const close = retainSessionUsage("loading");
    close(); resolve();
    await Promise.resolve();
    expect(create).not.toHaveBeenCalled();
  });
});
