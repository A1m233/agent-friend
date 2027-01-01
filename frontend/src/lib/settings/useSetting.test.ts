// @vitest-environment jsdom
import { act, createElement, StrictMode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ listen: vi.fn(), invoke: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: mocks.invoke }));
vi.mock("@tauri-apps/api/event", () => ({ listen: mocks.listen }));
import {
  applySettingCache, DEFAULT_SETTINGS, getCommittedSettingsSnapshot,
  getSettingsSnapshot, observeSettings, setSetting, useSetting,
} from "./index";
import { registerSettingsListener, unregisterSettingsListener } from "./listen";

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

function Harness() {
  const [enabled] = useSetting("notificationSoundEnabled");
  return createElement("output", null, String(enabled));
}

let root: Root;
let container: HTMLDivElement;
let mounted: boolean;

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  window.__AGENT_FRIEND_SETTINGS__ = { ...DEFAULT_SETTINGS };
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  mounted = true;
});

afterEach(async () => {
  if (mounted) await act(async () => { root.unmount(); });
  unregisterSettingsListener();
  container.remove();
  delete window.__AGENT_FRIEND_SETTINGS__;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("useSetting subscription readiness", () => {
  it("shares the page listener and refreshes mounted controls when a window that missed a change gets focus", async () => {
    vi.stubGlobal("isTauri", true);
    const stop = vi.fn();
    mocks.listen.mockResolvedValue(stop);
    mocks.invoke.mockResolvedValueOnce({ ...DEFAULT_SETTINGS, settingsRevision: 0 });
    await registerSettingsListener();
    await act(async () => { root.render(createElement(StrictMode, null, createElement(Harness))); });
    expect(mocks.listen).toHaveBeenCalledOnce();
    expect(container.textContent).toBe("true");

    mocks.invoke.mockResolvedValueOnce({ ...DEFAULT_SETTINGS, settingsRevision: 2, notificationSoundEnabled: false });
    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      window.dispatchEvent(new Event("pageshow"));
    });
    expect(mocks.invoke).toHaveBeenCalledTimes(2);
    expect(container.textContent).toBe("false");
    await act(async () => { root.unmount(); });
    mounted = false;
    expect(stop).not.toHaveBeenCalled();
    unregisterSettingsListener();
    window.dispatchEvent(new Event("focus"));
    expect(stop).toHaveBeenCalledOnce();
    expect(mocks.invoke).toHaveBeenCalledTimes(2);
  });

  it("never grants tunnel consent from optimistic state and restores confirmed state after rejection", async () => {
    const save = deferred<unknown>();
    mocks.invoke.mockReturnValueOnce(save.promise).mockResolvedValueOnce({ ...DEFAULT_SETTINGS, settingsRevision: 1 });
    const attempt = setSetting("voiceTunnelConsentAccepted", true);
    expect(getSettingsSnapshot().voiceTunnelConsentAccepted).toBe(true);
    expect(getCommittedSettingsSnapshot().voiceTunnelConsentAccepted).toBe(false);
    save.resolve(Promise.reject("maintenance_in_progress"));
    await expect(attempt).rejects.toBe("maintenance_in_progress");
    expect(getSettingsSnapshot().voiceTunnelConsentAccepted).toBe(false);
  });

  it("does not restore another unconfirmed write after two failed changes", async () => {
    const old = deferred<unknown>();
    const newer = deferred<unknown>();
    mocks.invoke.mockReturnValueOnce(old.promise).mockReturnValueOnce(newer.promise)
      .mockResolvedValueOnce({ ...DEFAULT_SETTINGS, settingsRevision: 0 });
    const first = setSetting("backgroundOnlinePolicy", "pluggedIn");
    const second = setSetting("backgroundOnlinePolicy", "always");
    old.resolve(Promise.reject("write_denied"));
    await expect(first).rejects.toBe("write_denied");
    expect(getSettingsSnapshot().backgroundOnlinePolicy).toBe("always");
    newer.resolve(Promise.reject("write_denied"));
    await expect(second).rejects.toBe("write_denied");
    expect(getSettingsSnapshot().backgroundOnlinePolicy).toBe("followSystem");
  });

  it("catches a page-cache change during StrictMode subscription setup and cleans both listeners", async () => {
    const oldSubscription = deferred<() => void>();
    const newSubscription = deferred<() => void>();
    const oldStop = vi.fn();
    const newStop = vi.fn();
    mocks.listen.mockReturnValueOnce(oldSubscription.promise).mockReturnValueOnce(newSubscription.promise);

    await act(async () => { root.render(createElement(StrictMode, null, createElement(Harness))); });
    expect(container.textContent).toBe("true");
    expect(mocks.listen).toHaveBeenCalledTimes(2);
    await act(async () => {
      applySettingCache("notificationSoundEnabled", false);
      newSubscription.resolve(newStop);
    });
    expect(container.textContent).toBe("false");

    await act(async () => { oldSubscription.resolve(oldStop); });
    expect(oldStop).toHaveBeenCalledOnce();
    expect(newStop).not.toHaveBeenCalled();
    expect(container.textContent).toBe("false");

    await act(async () => { root.unmount(); });
    mounted = false;
    expect(newStop).toHaveBeenCalledOnce();
  });

  it("keeps the current value and handles a failed subscription without an unhandled rejection", async () => {
    const warning = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    window.__AGENT_FRIEND_SETTINGS__ = { ...DEFAULT_SETTINGS, notificationSoundEnabled: false };
    mocks.listen.mockRejectedValue(new Error("subscription unavailable"));

    await act(async () => { root.render(createElement(Harness)); });
    await act(async () => { root.unmount(); });
    mounted = false;

    expect(warning).toHaveBeenCalledWith("setting subscription unavailable", expect.any(Error));
  });
});

describe("ActionBar saved page snapshot", () => {
  it.each([undefined, -1, 1.5, Number.NaN, 0x1_0000_0000])("defaults an absent or invalid page %s to zero", (page) => {
    window.__AGENT_FRIEND_SETTINGS__ = { petActionBarPage: page };
    expect(getSettingsSnapshot().petActionBarPage).toBe(0);
  });
  it.each([0, 2, 0xffff_ffff])("preserves valid page %s for layout-level clamping", (page) => {
    window.__AGENT_FRIEND_SETTINGS__ = { petActionBarPage: page };
    expect(getSettingsSnapshot().petActionBarPage).toBe(page);
  });
});

describe("pet frame rate snapshots", () => {
  it.each([undefined, -1, 1.5, Number.NaN, 0x1_0000_0000])("defaults an invalid limit %s to 60", (value) => {
    window.__AGENT_FRIEND_SETTINGS__ = { petFrameRateLimit: value };
    expect(getSettingsSnapshot().petFrameRateLimit).toBe(60);
  });

  it("delivers the current cap immediately, follows committed revisions and unsubscribes", async () => {
    const stop = vi.fn();
    mocks.listen.mockResolvedValue(stop);
    window.__AGENT_FRIEND_SETTINGS__ = { petFrameRateLimit: 0, settingsRevision: 1 };
    const observed: number[] = [];
    const dispose = observeSettings((settings) => observed.push(settings.petFrameRateLimit));
    expect(observed).toEqual([0]);
    await act(async () => root.render(createElement(Harness)));
    expect(mocks.listen).toHaveBeenCalledOnce();
    const push = (limit: number, revision: number) => mocks.listen.mock.calls[0][1]({
      payload: {
        key: "petFrameRateLimit", value: limit,
        snapshot: { ...DEFAULT_SETTINGS, petFrameRateLimit: limit, settingsRevision: revision },
      },
    });
    await act(async () => { push(144, 3); push(60, 2); });
    dispose();
    await act(async () => { push(30, 4); });
    expect(observed).toEqual([0, 144]);
    expect(stop).not.toHaveBeenCalled();
    expect(getSettingsSnapshot().petFrameRateLimit).toBe(30);
  });
});
