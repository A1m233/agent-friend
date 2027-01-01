// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const plugin = vi.hoisted(() => ({
  info: vi.fn<(message: string, options: { file: string }) => Promise<void>>(),
  warn: vi.fn<(message: string, options: { file: string }) => Promise<void>>(),
  error: vi.fn<(message: string, options: { file: string }) => Promise<void>>(),
}));
vi.mock("@tauri-apps/plugin-log", () => plugin);

function stale(id: number) {
  return `[TAURI] Couldn't find callback id ${id}. This might happen when the app is reloaded while Rust is running an asynchronous operation.`;
}

const devtools = { info: vi.fn(), warn: vi.fn(), error: vi.fn() };

beforeEach(async () => {
  vi.useFakeTimers();
  vi.setSystemTime(10_000);
  vi.resetModules();
  vi.resetAllMocks();
  for (const fn of Object.values(plugin)) fn.mockResolvedValue(undefined);
  vi.stubGlobal("console", { ...console, ...devtools });
  await import("./logger");
});

afterEach(() => {
  window.dispatchEvent(new Event("pagehide"));
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("desktop console forwarding", () => {
  it("retains the first warning and reports the time range and count once per burst", () => {
    for (let i = 0; i < 1_000; i++) {
      console.warn(stale(i));
      vi.advanceTimersByTime(1);
    }
    expect(devtools.warn).toHaveBeenCalledTimes(1_000);
    expect(plugin.warn).toHaveBeenCalledExactlyOnceWith(stale(0), expect.any(Object));
    expect(vi.getTimerCount()).toBe(1);
    vi.advanceTimersByTime(4_000);
    expect(plugin.warn).toHaveBeenCalledTimes(2);
    expect(plugin.warn).toHaveBeenLastCalledWith(
      "[TAURI] Stale callbacks including first: count=1000 firstAt=10000 lastAt=10999",
      expect.any(Object),
    );
    expect(vi.getTimerCount()).toBe(0);
    console.warn(stale(9999));
    expect(plugin.warn).toHaveBeenLastCalledWith(stale(9999), expect.any(Object));
    expect(vi.getTimerCount()).toBe(0);
  });

  it("never combines errors, structured context or unrelated warnings and finishes on hide", () => {
    for (let i = 0; i < 2; i++) {
      console.warn(stale(i));
      console.error(stale(i));
      console.warn(stale(i), { event: i });
      console.warn("service unavailable");
      console.info("service restored");
    }
    expect(plugin.error).toHaveBeenCalledTimes(2);
    expect(plugin.info).toHaveBeenCalledTimes(2);
    expect(plugin.warn).toHaveBeenCalledTimes(5);
    expect(plugin.warn).toHaveBeenCalledWith(`${stale(1)} {"event":1}`, expect.any(Object));
    window.dispatchEvent(new Event("pagehide"));
    vi.advanceTimersByTime(10_000);
    expect(plugin.warn).toHaveBeenCalledTimes(6);
    expect(plugin.warn).toHaveBeenLastCalledWith(expect.stringContaining("count=2"), expect.any(Object));
  });

  it("keeps the original console usable after serialization and transport failures", () => {
    plugin.error.mockRejectedValueOnce(new Error("unavailable"));
    plugin.warn.mockImplementationOnce(() => { throw new Error("unavailable"); });
    const malformed = Object.assign(Object.create(null), { toJSON() { throw new Error("invalid"); } });
    expect(() => {
      console.error("not persisted");
      console.warn("not persisted");
      console.info(malformed);
      console.info("next");
    }).not.toThrow();
    expect(devtools.info).toHaveBeenCalledTimes(2);
    expect(plugin.info).toHaveBeenCalledExactlyOnceWith("next", expect.any(Object));
  });
});
