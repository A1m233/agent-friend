// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { beginUpdateBlocker, submissionsPaused } from "./windowBlockers";
import { startUpdateWindowGuard } from "./windowGuard";

const host = vi.hoisted(() => ({
  invoke: vi.fn(async (_command: string, _reply: unknown) => {}),
  listen: vi.fn(async (_event: string, _callback: (event: { payload: unknown }) => void) => vi.fn()),
}));
vi.mock("@tauri-apps/api/core", () => ({ invoke: host.invoke }));
vi.mock("@tauri-apps/api/webviewWindow", () => ({ getCurrentWebviewWindow: () => host }));
vi.mock("@/utils/tauri", () => ({ isTauri: () => true }));

function probe(phase: "prepare" | "verify" | "release", nonce = "a", automatic = false) {
  host.listen.mock.calls.at(-1)![1]({ payload: { nonce, phase, automatic, ttlMs: 25_000 } });
}

function expectReply(phase: string, busy: boolean, recent = false) {
  expect(host.invoke).toHaveBeenLastCalledWith("app_update_window_reply", { nonce: "a", phase, busy, recent });
}

describe("desktop update window reservation", () => {
  let stop: () => void;
  const busy = vi.fn(() => false);
  const unsubscribe = vi.fn();
  const subscribe = vi.fn((_check: () => void) => unsubscribe);
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    stop = startUpdateWindowGuard({ busy, subscribe });
    expect(host.listen).toHaveBeenCalledWith("app-update://window", expect.any(Function));
  });
  afterEach(() => {
    stop();
    document.body.replaceChildren();
    vi.useRealTimers();
  });

  it("protects missing activity history only for automatic installation", () => {
    probe("prepare", "a", true);
    expectReply("prepare", false, true);
    expect(submissionsPaused()).toBe(false);
    vi.advanceTimersByTime(600_000);
    probe("prepare", "a", true);
    expectReply("prepare", false);
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Meta" }));
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "l", metaKey: true }));
    probe("verify", "a", true);
    expectReply("verify", false);
  });

  it("ignores unrelated releases, rejects verification after expiry or reload", () => {
    probe("verify");
    expectReply("verify", true);
    probe("prepare");
    expectReply("prepare", false);
    probe("release", "old");
    probe("verify");
    expectReply("verify", false);
    vi.advanceTimersByTime(25_000);
    expect(submissionsPaused()).toBe(false);
    expect(unsubscribe).toHaveBeenCalledOnce();
    probe("verify");
    expectReply("verify", true);
  });

  it("keeps input, vetoes immediately even after verification, and pauses sending until release", () => {
    probe("prepare");
    probe("verify");
    const input = document.createElement("textarea");
    document.body.append(input);
    input.value = "private text";
    expect(input.dispatchEvent(new Event("input", { cancelable: true }))).toBe(true);
    expect(input.value).toBe("private text");
    expectReply("prepare", true);
    expect(submissionsPaused()).toBe(true);
    expect(window.dispatchEvent(new Event("submit", { cancelable: true }))).toBe(false);
    probe("verify");
    expectReply("verify", true);
    probe("release");
    expect(submissionsPaused()).toBe(false);
    expect(window.dispatchEvent(new Event("submit", { cancelable: true }))).toBe(true);
  });

  it("protects independent settings writes, late blockers and transient changes", () => {
    const done = beginUpdateBlocker();
    const done2 = beginUpdateBlocker();
    done();
    probe("prepare");
    expectReply("prepare", true);
    done2();
    probe("prepare");
    expectReply("prepare", false);
    const finishTransientWrite = beginUpdateBlocker();
    finishTransientWrite();
    expectReply("prepare", true);
    probe("release");
    probe("prepare");
    busy.mockReturnValueOnce(true);
    subscribe.mock.calls.at(-1)![0]();
    expectReply("prepare", true);
    probe("verify");
    expectReply("verify", true);
  });

  it("protects blocking dialogs and page replacement", async () => {
    const dialog = document.createElement("div");
    dialog.setAttribute("role", "alertdialog");
    document.body.append(dialog);
    probe("prepare");
    expectReply("prepare", true);
    dialog.remove();
    probe("prepare");
    expectReply("prepare", false);
    document.body.append(dialog);
    await Promise.resolve();
    expectReply("prepare", true);
    dialog.remove();
    probe("release");
    probe("prepare");
    expectReply("prepare", false);
    window.dispatchEvent(new Event("pagehide"));
    expectReply("prepare", true);
  });

  it("keeps hidden editor state in the vote and reacts to changes after a positive vote", async () => {
    const panel = document.createElement("section");
    panel.hidden = true;
    panel.dataset.updateBlocked = "true";
    document.body.append(panel);
    probe("prepare");
    expectReply("prepare", true);
    panel.dataset.updateBlocked = "false";
    probe("prepare");
    expectReply("prepare", false);
    panel.dataset.updateBlocked = "true";
    await Promise.resolve();
    expectReply("prepare", true);
  });
});
