// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import { capturePetRenderSync, subscribePetDrawable } from "@/pet/renderClock/drawable";
import { observePetRenderer } from "./observe";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));
vi.mock("@tauri-apps/api/event", () => ({ listen: async () => () => {} }));
vi.mock("@/utils/tauri", () => ({ isTauri: () => true }));
let releasePage: () => void;
function permit(drawable: boolean, revision = (capturePetRenderSync()?.appliedRevision ?? 0) + 1) {
  capturePetRenderSync()!.accept({ revision, drawable });
}
function fixture() {
  const callbacks = new Set<() => void>();
  const pre = new Set<{ prerender(): void }>();
  const post = new Set<{ postrender(): void }>();
  const renderer = { renderingToScreen: true, runners: {
    prerender: { add: (v: { prerender(): void }) => pre.add(v), remove: (v: { prerender(): void }) => pre.delete(v) },
    postrender: { add: (v: { postrender(): void }) => post.add(v), remove: (v: { postrender(): void }) => post.delete(v) },
  } };
  const ticker = { started: true, add: (v: () => void) => callbacks.add(v), remove: (v: () => void) => callbacks.delete(v) };
  const draw = () => {
    for (const item of pre) item.prerender();
    for (const item of post) item.postrender();
  };
  return { renderer, ticker, callbacks, pre, post, canvas: document.createElement("canvas"), draw };
}
beforeEach(async () => {
  vi.useFakeTimers();
  vi.mocked(invoke).mockResolvedValueOnce({ revision: 1, drawable: true }).mockResolvedValue(true);
  vi.spyOn(console, "info").mockImplementation(() => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});
  // The page-level input subscription remains alive across model replacements.
  releasePage = subscribePetDrawable(() => {});
  await vi.advanceTimersByTimeAsync(0);
  vi.mocked(invoke).mockClear();
});
afterEach(() => {
  releasePage();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  expect(capturePetRenderSync()).toBeUndefined();
});
describe("renderer observer", () => {
  it("preserves context transitions while IPC is in flight and detaches on cleanup", async () => {
    let accept!: (value: boolean) => void;
    vi.mocked(invoke).mockImplementationOnce(() => new Promise((resolve) => { accept = resolve; })).mockResolvedValue(true);
    const f = fixture(); const { dispose: stop } = observePetRenderer(f.renderer, f.ticker, f.canvas, "pixi7");
    f.canvas.dispatchEvent(new Event("webglcontextlost"));
    f.canvas.dispatchEvent(new Event("webglcontextrestored"));
    expect(invoke).toHaveBeenCalledTimes(1);
    accept(true); await vi.advanceTimersByTimeAsync(1);
    const samples = vi.mocked(invoke).mock.calls.map((c) => (c[1] as { sample: { kind: string; contextLost: boolean } }).sample);
    expect(samples.map((s) => s.kind)).toEqual(["started", "context-lost", "context-restored"]);
    expect(samples[1].contextLost).toBe(true);
    stop(); await vi.advanceTimersByTimeAsync(1);
    expect(f.callbacks.size + f.pre.size + f.post.size).toBe(0);
    const n = vi.mocked(invoke).mock.calls.length;
    await vi.advanceTimersByTimeAsync(20_000);
    expect(invoke).toHaveBeenCalledTimes(n);
  });
  it("reports independent timer, ticker and renderer counts", async () => {
    const f = fixture(); const { dispose: stop } = observePetRenderer(f.renderer, f.ticker, f.canvas, "pixi8");
    for (const tick of f.callbacks) tick();
    await vi.advanceTimersByTimeAsync(5_000);
    const last = vi.mocked(invoke).mock.calls.at(-1)?.[1] as { sample: { ticks: number; renders: number; timerTicks: number } };
    expect(last.sample).toMatchObject({ ticks: 1, renders: 0, timerTicks: 5 }); stop();
  });

  it.each(["pixi7", "pixi8"] as const)("confirms one screen frame per ready, visible %s model without per-frame IPC", async (backend) => {
    const f = fixture();
    const view = observePetRenderer(f.renderer, f.ticker, f.canvas, backend);
    await vi.advanceTimersByTimeAsync(10_000);
    f.draw(); // Empty slot before the model is ready.
    permit(false);
    const unmount = view.modelReady();
    await vi.advanceTimersByTimeAsync(10_000);
    f.draw();
    expect(console.info).not.toHaveBeenCalled();
    expect(console.warn).not.toHaveBeenCalled();
    permit(true);
    f.renderer.renderingToScreen = false;
    f.draw();
    expect(console.info).not.toHaveBeenCalled();
    f.renderer.renderingToScreen = true;
    const before = vi.mocked(invoke).mock.calls.length;
    for (let i = 0; i < 10_000; i++) f.draw();
    expect(invoke).toHaveBeenCalledTimes(before);
    expect(vi.getTimerCount()).toBe(1);
    expect(console.info).toHaveBeenCalledTimes(1);
    expect(console.info).toHaveBeenCalledWith("[pet] first frame", {
      backend, rendererId: expect.any(String), revision: 3, elapsedMs: 0,
    });
    permit(false);
    permit(true);
    f.draw();
    expect(console.info).toHaveBeenCalledTimes(2);
    unmount();
    f.draw();
    view.modelReady();
    unmount(); // Stale model disposer must not cancel the new model.
    f.draw();
    expect(console.info).toHaveBeenCalledTimes(3);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(console.warn).not.toHaveBeenCalled();
    view.dispose();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("does not accept a frame spanning a pause, context loss, replacement or disposal", async () => {
    const f = fixture();
    const view = observePetRenderer(f.renderer, f.ticker, f.canvas, "pixi7");
    view.modelReady();
    const [listener] = f.pre;
    const [post] = f.post;
    listener.prerender();
    permit(false);
    permit(true);
    post.postrender();
    listener.prerender();
    f.canvas.dispatchEvent(new Event("webglcontextlost"));
    f.draw();
    await vi.advanceTimersByTimeAsync(15_000);
    expect(console.warn).not.toHaveBeenCalled();
    f.canvas.dispatchEvent(new Event("webglcontextrestored"));
    post.postrender();
    listener.prerender();
    view.modelReady();
    post.postrender();
    expect(console.info).not.toHaveBeenCalled();
    f.draw();
    expect(console.info).toHaveBeenCalledTimes(1);
    permit(false);
    permit(true);
    listener.prerender();
    view.dispose();
    post.postrender();
    view.modelReady();
    listener.prerender();
    post.postrender();
    expect(console.info).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("requires a new valid frame when a newer drawable revision skips a missed pause", () => {
    const f = fixture();
    const view = observePetRenderer(f.renderer, f.ticker, f.canvas, "pixi8");
    view.modelReady();
    f.draw();
    permit(true, 1);
    f.draw();
    expect(console.info).toHaveBeenCalledTimes(1);
    permit(true, 3); // The pause notification never reached this page.
    f.canvas.width = 0;
    f.draw();
    expect(console.info).toHaveBeenCalledTimes(1);
    f.canvas.width = 128;
    f.draw();
    f.draw();
    expect(console.info).toHaveBeenCalledTimes(2);
    expect(console.info).toHaveBeenLastCalledWith("[pet] first frame", expect.objectContaining({ revision: 3 }));
    f.canvas.dispatchEvent(new Event("webglcontextlost"));
    f.canvas.dispatchEvent(new Event("webglcontextrestored"));
    f.draw();
    expect(console.info).toHaveBeenCalledTimes(3);
    view.dispose();
  });

  it("warns once for a stalled first frame, then accepts late recovery without restarting", async () => {
    const f = fixture();
    const view = observePetRenderer(f.renderer, f.ticker, f.canvas, "pixi8");
    view.modelReady();
    await vi.advanceTimersByTimeAsync(4_999);
    expect(console.warn).not.toHaveBeenCalled();
    permit(false);
    await vi.advanceTimersByTimeAsync(10_001);
    expect(console.warn).not.toHaveBeenCalled();
    permit(true);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(console.warn).toHaveBeenCalledTimes(1);
    expect(console.warn).toHaveBeenCalledWith("[pet] first frame timeout", expect.objectContaining({
      backend: "pixi8", revision: 3, elapsedMs: 5_000,
    }));
    f.draw();
    expect(console.info).toHaveBeenCalledWith("[pet] first frame", expect.objectContaining({
      backend: "pixi8", revision: 3, elapsedMs: 30_000,
    }));
    view.dispose();
  });
});
