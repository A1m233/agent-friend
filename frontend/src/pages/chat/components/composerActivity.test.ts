// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sessionsApi, type SessionPreparation } from "@/services/api/sessions";
import { retainSessionUsage } from "@/services/sessionUsage";
import { trackDraftEdits } from "./composerActivity";

vi.mock("@/services/api/sessions", () => ({ sessionsApi: { prepare: vi.fn(), cancelPreparation: vi.fn() } }));
vi.mock("@/services/sessionUsage", () => ({ retainSessionUsage: vi.fn() }));

const sender = document.createElement("div");
const editor = document.createElement("textarea");
sender.attachShadow({ mode: "open" }).append(editor);
const edit = () => editor.dispatchEvent(new Event("input", { bubbles: true, composed: true }));

describe("draft activity and optional preparation", () => {
  let detach: () => void;
  beforeEach(() => {
    vi.useFakeTimers();
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    vi.mocked(sessionsApi.prepare).mockResolvedValue({ session_id: "one", state: "preparing" });
    vi.mocked(sessionsApi.cancelPreparation).mockResolvedValue({ session_id: "one", state: "idle" });
    vi.mocked(retainSessionUsage).mockImplementation(() => vi.fn());
    detach = trackDraftEdits(sender, "one");
  });

  afterEach(async () => {
    detach();
    await vi.advanceTimersByTimeAsync(0);
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.clearAllMocks();
  });

  it("renews the same editing period only on an edit, releasing after the last edit", async () => {
    editor.dispatchEvent(new Event("focusin", { bubbles: true, composed: true }));
    editor.dispatchEvent(new Event("select", { bubbles: true, composed: true }));
    sender.dispatchEvent(new Event("input"));
    await vi.advanceTimersByTimeAsync(120_000);
    expect(retainSessionUsage).not.toHaveBeenCalled();
    expect(sessionsApi.prepare).not.toHaveBeenCalled();

    edit();
    const owner = vi.mocked(sessionsApi.prepare).mock.calls[0][2];
    expect(owner).toBeTruthy();
    expect(retainSessionUsage).toHaveBeenCalledExactlyOnceWith("one", "draft");
    const first = vi.mocked(retainSessionUsage).mock.results[0].value;
    await vi.advanceTimersByTimeAsync(29_999);
    edit();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(sessionsApi.prepare).toHaveBeenCalledOnce();
    expect(first).not.toHaveBeenCalled();
    edit();
    expect(first).toHaveBeenCalledOnce();
    expect(sessionsApi.prepare).toHaveBeenCalledTimes(2);
    expect(sessionsApi.prepare).toHaveBeenLastCalledWith("one", expect.any(AbortSignal), owner);
    const second = vi.mocked(retainSessionUsage).mock.results[1].value;
    await vi.advanceTimersByTimeAsync(59_999);
    expect(second).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(second).toHaveBeenCalledOnce();
    expect(sessionsApi.cancelPreparation).toHaveBeenCalledExactlyOnceWith("one", owner);
    await vi.advanceTimersByTimeAsync(20 * 60_000);
    expect(retainSessionUsage).toHaveBeenCalledTimes(2);
    expect(sessionsApi.prepare).toHaveBeenCalledTimes(2);
  });

  it.each(["blur", "pagehide"])("releases on %s and scopes late cancellation to the old owner", async event => {
    let resolve!: (result: SessionPreparation) => void;
    vi.mocked(sessionsApi.prepare).mockReturnValueOnce(new Promise(done => { resolve = done; }));
    edit();
    await vi.advanceTimersByTimeAsync(30_000);
    edit();
    expect(sessionsApi.prepare).toHaveBeenCalledOnce();
    const [, oldSignal, oldOwner] = vi.mocked(sessionsApi.prepare).mock.calls[0];
    const close = vi.mocked(retainSessionUsage).mock.results[1].value;
    window.dispatchEvent(new Event(event));
    expect(oldSignal?.aborted).toBe(true);
    expect(close).toHaveBeenCalledOnce();
    expect(sessionsApi.cancelPreparation).not.toHaveBeenCalled();
    vi.mocked(document.hasFocus).mockReturnValue(false);
    edit();
    vi.mocked(document.hasFocus).mockReturnValue(true);
    window.dispatchEvent(new Event("focus"));
    expect(sessionsApi.prepare).toHaveBeenCalledOnce();
    edit();
    const newOwner = vi.mocked(sessionsApi.prepare).mock.calls[1][2];
    expect(oldOwner).not.toBe(newOwner);
    resolve({ session_id: "one", state: "ready" });
    await vi.advanceTimersByTimeAsync(0);
    expect(sessionsApi.cancelPreparation).toHaveBeenCalledExactlyOnceWith("one", oldOwner);
    detach();
    edit();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(sessionsApi.cancelPreparation).toHaveBeenCalledTimes(2);
    expect(sessionsApi.cancelPreparation).toHaveBeenLastCalledWith("one", newOwner);
    expect(sessionsApi.prepare).toHaveBeenCalledTimes(2);
  });

  it("stops when hidden and ignores speculative failures without polling or resuming on visibility", async () => {
    vi.mocked(sessionsApi.prepare).mockRejectedValueOnce(new Error("offline"));
    vi.mocked(sessionsApi.cancelPreparation).mockRejectedValueOnce(new Error("offline"));
    edit();
    const close = vi.mocked(retainSessionUsage).mock.results[0].value;
    const state = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    document.dispatchEvent(new Event("visibilitychange"));
    edit();
    state.mockReturnValue("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(60_000);
    expect(close).toHaveBeenCalledOnce();
    expect(retainSessionUsage).toHaveBeenCalledOnce();
    expect(sessionsApi.prepare).toHaveBeenCalledOnce();
    expect(sessionsApi.cancelPreparation).toHaveBeenCalledOnce();
  });
});
