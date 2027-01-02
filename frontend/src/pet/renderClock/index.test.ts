// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { drivePetTicker, isDrivenTicker, isPetDrawable, notifyPetDrag, subscribePetDrawable } from "./index";
import { startDprSync } from "@/pages/pet/dprSync";
import { capturePetRenderSync, getPetRenderRevision, subscribePetRenderEpoch } from "./drawable";

type State = { revision: number; drawable: boolean };
type Settings = { petFrameRateLimit: number };
const shell = vi.hoisted(() => ({
  native: true,
  fps: 60,
  invoke: vi.fn<() => Promise<State>>(),
  listen: vi.fn<(name: string, cb: (e: { payload: State }) => void) => Promise<() => void>>(),
  unlisten: vi.fn(),
  watchers: new Set<(settings: Settings) => void>(),
}));
vi.mock("@/utils/tauri", () => ({ isTauri: () => shell.native }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: shell.invoke }));
vi.mock("@tauri-apps/api/event", () => ({ listen: shell.listen }));
vi.mock("@/lib/settings", () => ({
  getSettingsSnapshot: () => ({ petFrameRateLimit: shell.fps }),
  observeSettings: (observer: (settings: Settings) => void) => {
    shell.watchers.add(observer);
    observer({ petFrameRateLimit: shell.fps });
    return () => shell.watchers.delete(observer);
  },
}));

const callbacks = new Map<number, FrameRequestCallback>();
const cleanup: (() => void)[] = [];
let nextId = 0;
let now = 0;
let visible = true;

function present(at: number) {
  vi.advanceTimersByTime(Math.floor(at) - Math.floor(now));
  now = at;
  const ready = [...callbacks.values()];
  callbacks.clear();
  for (const cb of ready) cb(now);
}
function changeLimit(fps: number) {
  for (const f of shell.watchers) f({ petFrameRateLimit: fps });
}
function event(revision: number, drawable: boolean) {
  shell.listen.mock.calls.at(-1)![1]({ payload: { revision, drawable } });
}
function fixture() {
  const onFrame = vi.fn<(delta: number) => void>();
  const frames: number[] = [];
  const ticker = {
    lastTime: -1, minFPS: 10, autoStart: true, stop: vi.fn(),
    update(time: number) { frames.push(time); this.lastTime = time; },
  };
  const dispose = drivePetTicker(ticker, onFrame);
  cleanup.push(dispose);
  return { ticker, frames, dispose, onFrame };
}

beforeEach(() => {
  vi.useFakeTimers();
  now = nextId = 0;
  visible = true;
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visible ? "visible" : "hidden");
  vi.spyOn(performance, "now").mockImplementation(() => now);
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
    callbacks.set(++nextId, cb);
    return nextId;
  });
  vi.stubGlobal("cancelAnimationFrame", (id: number) => callbacks.delete(id));
  shell.native = true;
  shell.fps = 60;
  shell.listen.mockResolvedValue(shell.unlisten);
  shell.invoke.mockResolvedValue({ revision: 1, drawable: true });
});

afterEach(() => {
  for (const dispose of cleanup.splice(0)) dispose();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  vi.clearAllMocks();
  expect(shell.watchers.size).toBe(0);
  expect(callbacks.size).toBe(0);
});

describe("pet application clock", () => {
  it("repairs missed startup, pause and resume events on existing window round trips", async () => {
    shell.invoke.mockResolvedValue({ revision: 0, drawable: false });
    const cursor = vi.fn();
    cleanup.push(subscribePetDrawable(cursor));
    const original = fixture();
    let state: State | null = null;
    const send = vi.fn(async (_dpr: number, _version: unknown, _applied?: number) => state);
    cleanup.push(startDprSync(() => 1.25, send));
    await vi.advanceTimersByTimeAsync(0);
    original.dispose();
    const { frames, onFrame } = fixture();
    present(75);
    state = { revision: 1, drawable: true };
    await vi.advanceTimersByTimeAsync(1925);
    now = 2000;
    present(2001);
    expect(frames).toEqual([2001]);
    state = { revision: 2, drawable: false };
    await vi.advanceTimersByTimeAsync(2000);
    now = 4001;
    present(4002);
    expect(callbacks.size).toBe(0);
    expect(frames).toEqual([2001]);
    state = { revision: 3, drawable: true };
    await vi.advanceTimersByTimeAsync(2000);
    now = 6002;
    present(6003);
    expect(onFrame).toHaveBeenLastCalledWith(1000 / 60);
    expect(frames).toEqual([2001, 6003]);
    expect(cursor.mock.calls.flat()).toEqual([false, true, false, true]);
    expect(send.mock.calls.map(call => call[2])).toEqual([undefined, undefined, 1, 2]);
    expect(shell.invoke).toHaveBeenCalledOnce();
  });

  it("does not let late replies from an old page, effect or render revision resume a hidden pet", async () => {
    const { dispose } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    const old = capturePetRenderSync()!;
    dispose();
    const { frames } = fixture();
    let finish!: (s: State) => void;
    const stop = startDprSync(() => 1, () => new Promise<State>(resolve => { finish = resolve; }));
    stop();
    await vi.advanceTimersByTimeAsync(0);
    event(3, false);
    old.accept({ revision: 99, drawable: true });
    finish({ revision: 100, drawable: true });
    await vi.advanceTimersByTimeAsync(0);
    const sync = capturePetRenderSync()!;
    for (const revision of [0, 1, 2, 3, -1, NaN, 3.5, Infinity, Number.MAX_SAFE_INTEGER + 1]) {
      sync.accept({ revision, drawable: true });
    }
    sync.accept({ revision: 10, drawable: "true" });
    sync.accept(null);
    expect(getPetRenderRevision()).toBe(3);
    present(30_000);
    expect(frames).toEqual([]);
    event(4, true);
    present(30_001);
    expect(frames).toEqual([30_001]);
  });

  it("keeps working if the initial query and event registration never finish", async () => {
    shell.listen.mockImplementationOnce(() => new Promise(() => {}));
    const { frames } = fixture();
    const send = vi.fn().mockRejectedValueOnce(new Error("IPC unavailable"))
      .mockResolvedValueOnce(null).mockResolvedValue({ revision: 2, drawable: true });
    cleanup.push(startDprSync(() => 1, send));
    await vi.advanceTimersByTimeAsync(3999);
    expect(isPetDrawable()).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    now = 4000;
    present(4001);
    expect(frames).toEqual([4001]);
    expect(shell.invoke).not.toHaveBeenCalled();
  });

  it("rechecks actual page visibility on equal snapshots without restarting a healthy renderer", async () => {
    const epoch = vi.fn();
    cleanup.push(subscribePetRenderEpoch(epoch));
    const { frames } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    const reply = capturePetRenderSync()!.accept;
    const same = { revision: 1, drawable: true };
    present(1);
    visible = false;
    reply(same);
    present(100);
    visible = true;
    reply(same);
    present(101);
    for (let i = 0; i < 10_000; i++) reply(same);
    expect(frames).toEqual([1, 101]);
    expect(epoch.mock.calls.flat()).toEqual([false, true, false, true]);
    expect(shell.invoke).toHaveBeenCalledOnce();
    expect(shell.listen).toHaveBeenCalledOnce();
  });

  it("keeps the DPR cadence and parks all frame work for 10 minutes of native pause", async () => {
    const logged = vi.spyOn(console, "info").mockImplementation(() => {});
    const observer = vi.fn();
    const release = subscribePetDrawable(observer);
    const { frames, dispose } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    event(2, false);
    const send = vi.fn().mockResolvedValue({ revision: 2, drawable: false });
    const stop = startDprSync(() => 1.5, send);
    await vi.advanceTimersByTimeAsync(600_000);
    expect(frames).toEqual([]);
    expect(callbacks.size).toBe(0);
    expect(vi.getTimerCount()).toBe(1);
    expect(observer.mock.calls.flat()).toEqual([false, true, false]);
    expect(send).toHaveBeenCalledTimes(301);
    expect(logged).not.toHaveBeenCalled();
    expect(shell.invoke).toHaveBeenCalledOnce();
    expect(shell.listen).toHaveBeenCalledOnce();
    stop();
    dispose();
    release();
    expect(vi.getTimerCount()).toBe(0);
    expect(capturePetRenderSync()).toBeUndefined();
  });

  it("accepts only the newest state across reordered DPR replies and a lock during drag", async () => {
    const pending: Array<(s: State) => void> = [];
    const { ticker, frames } = fixture();
    const logged = vi.spyOn(console, "info").mockImplementation(() => {});
    cleanup.push(startDprSync(() => 1.25, () => new Promise<State>(resolve => pending.push(resolve))));
    await vi.advanceTimersByTimeAsync(0);
    present(1);
    notifyPetDrag(ticker, "move");
    present(3);
    event(2, false);
    await vi.advanceTimersByTimeAsync(4000);
    now = 4003;
    pending[1]({ revision: 2, drawable: false });
    pending[0]({ revision: 1, drawable: true });
    await vi.advanceTimersByTimeAsync(0);
    present(4004);
    expect(frames).toEqual([1, 3]);
    expect(logged).not.toHaveBeenCalled();
    pending[2]({ revision: 3, drawable: true });
    await vi.advanceTimersByTimeAsync(0);
    present(4005);
    present(4007);
    expect(frames).toEqual([1, 3, 4005]);
    expect(logged).toHaveBeenCalledOnce();
    expect(capturePetRenderSync()?.appliedRevision).toBe(3);
  });

  it("keeps a single clock through 100 rapid hide, lock and resume cycles", async () => {
    const { frames, onFrame } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    for (let cycle = 0; cycle < 100; cycle++) {
      const paused = 2 + 2 * cycle;
      event(paused, false);
      event(paused - 1, true);
      present(cycle * 100 + 30);
      expect(callbacks.size).toBe(0);
      event(paused + 1, true);
      event(paused + 1, true);
      expect(callbacks.size).toBe(1);
      present(cycle * 100 + 50);
      expect(onFrame).toHaveBeenLastCalledWith(1000 / 60);
    }
    expect(frames).toHaveLength(100);
    expect(shell.listen).toHaveBeenCalledOnce();
    expect(shell.invoke).toHaveBeenCalledOnce();
  });

  it("isolates a failing observer and retries it before reporting the applied version", async () => {
    let broken = true;
    const log = vi.spyOn(console, "warn").mockImplementation(() => {});
    cleanup.push(subscribePetDrawable(drawable => {
      if (drawable && broken) throw new Error("unavailable");
    }));
    const healthy = vi.fn();
    cleanup.push(subscribePetDrawable(healthy));
    const { frames } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    present(1);
    expect(frames).toEqual([1]);
    const sync = capturePetRenderSync()!;
    expect(sync.appliedRevision).toBeUndefined();
    sync.accept({ revision: 1, drawable: true });
    broken = false;
    sync.accept({ revision: 1, drawable: true });
    expect(capturePetRenderSync()?.appliedRevision).toBe(1);
    expect(healthy.mock.calls.flat()).toEqual([false, true]);
    expect(log).toHaveBeenCalledOnce();
  });

  it.each([60, 144, 240, 300])("draws once per available %i Hz frame during movement", async hz => {
    shell.fps = 1;
    const { ticker, frames } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    present(0);
    for (let i = 1; i <= hz; i++) {
      notifyPetDrag(ticker, "move");
      notifyPetDrag(ticker, "move");
      expect(callbacks.size).toBe(1);
      present(i * 1000 / hz);
    }
    expect(frames).toHaveLength(hz + 1);
    changeLimit(30);
    present(1004);
    notifyPetDrag(ticker, "end");
    present(1008);
    present(1012);
    present(1042);
    expect(frames.slice(-4)).toEqual([1000, 1004, 1008, 1042]);
  });

  it("drops back while held still and renders a short drag even between two capped frames", async () => {
    shell.fps = 15;
    const { ticker, frames } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    present(0);
    notifyPetDrag(ticker, "move");
    present(8);
    present(120);
    present(128);
    present(187);
    notifyPetDrag(ticker, "move");
    notifyPetDrag(ticker, "end");
    present(195);
    present(203);
    present(262);
    expect(frames).toEqual([0, 8, 120, 187, 195, 262]);
  });

  it("isolates drag state, discards it on pause and preserves a user-selected unlimited rate", async () => {
    shell.fps = 1;
    const a = fixture();
    const b = fixture();
    await vi.advanceTimersByTimeAsync(0);
    present(0);
    notifyPetDrag(a.ticker, "move");
    present(5);
    event(2, false);
    notifyPetDrag(a.ticker, "move");
    expect(callbacks.size).toBe(0);
    event(3, true);
    present(10);
    present(15);
    expect(a.frames).toEqual([0, 5, 10]);
    expect(b.frames).toEqual([0, 10]);
    notifyPetDrag(a.ticker, "move");
    changeLimit(0);
    notifyPetDrag(a.ticker, "end");
    present(20);
    present(25);
    a.dispose();
    notifyPetDrag(a.ticker, "move");
    present(30);
    expect(a.frames).toEqual([0, 5, 10, 20, 25]);
    expect(b.frames).toEqual([0, 10, 20, 25, 30]);
  });

  it.each(["Pixi 7", "Pixi 8"])("drives %s listeners exactly once and preserves sub-10 FPS animation time", async (version) => {
    // Use the actual packages. The project's Pixi 7 shim declares only Application.ticker.
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(null);
    const pkg = version === "Pixi 7" ? await import("pixi7") : await import("pixi.js");
    const { Ticker } = pkg as unknown as typeof import("pixi.js");
    const ticker = new Ticker();
    shell.fps = 1;
    const elapsed: number[] = [];
    const dispose = drivePetTicker(ticker);
    cleanup.push(dispose);
    ticker.add(() => elapsed.push(ticker.deltaMS));
    await vi.advanceTimersByTimeAsync(0);
    present(1);
    present(1001);
    event(2, false);
    present(11_001);
    event(3, true);
    present(11_002);
    expect(elapsed).toHaveLength(3);
    expect(elapsed[0]).toBeCloseTo(1000 / 60);
    expect(elapsed[1]).toBe(1000);
    expect(elapsed[2]).toBeCloseTo(1000 / 60);
    expect(ticker.started).toBe(false);
    dispose();
    ticker.destroy();
  });

  it.each([
    [60, 300], [60, 208], [60, 144], [60, 60], [60, 30], [120, 144],
    [1, 240], [15, 60], [30, 60], [45, 144], [144, 240], [0, 240],
  ])("keeps a %i FPS budget on a %i Hz surface for 30 seconds", (limit, hz) => {
    shell.native = false;
    shell.fps = limit;
    const { frames, ticker } = fixture();
    for (let n = 0; n < hz * 30; n++) present(1000 * n / hz);
    const expected = Math.min(limit || hz, hz) * 30;
    expect(Math.abs(frames.length - expected)).toBeLessThanOrEqual(1);
    expect(ticker.stop).toHaveBeenCalledOnce();
    expect(ticker.autoStart).toBe(false);
    expect(ticker.minFPS).toBe(0);
    if (limit === 1) expect(nextId).toBeLessThan(100);
    expect(shell.listen).not.toHaveBeenCalled();
  });

  it("applies a new limit immediately, advances once before drawing and does not repay missed frames", async () => {
    shell.fps = 1;
    const { ticker, onFrame, frames } = fixture();
    const update = vi.spyOn(ticker, "update");
    await vi.advanceTimersByTimeAsync(0);
    present(0);
    present(1000);
    expect(onFrame).toHaveBeenLastCalledWith(1000);
    expect(onFrame.mock.invocationCallOrder[1]).toBeLessThan(update.mock.invocationCallOrder[1]);
    changeLimit(0);
    present(1003);
    present(1006);
    changeLimit(30);
    present(1009);
    present(5000);
    present(5003);
    present(5034);
    expect(frames).toEqual([0, 1000, 1003, 1006, 5000, 5034]);
  });

  it("stops pending timers, shares the listener with lipsync, and starts a new epoch on resume", async () => {
    shell.fps = 1;
    const { ticker, onFrame, frames, dispose } = fixture();
    const observe = vi.fn();
    const unsubscribe = subscribePetDrawable(observe);
    cleanup.push(unsubscribe);
    expect(isPetDrawable()).toBe(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(shell.listen).toHaveBeenCalledOnce();
    expect(isDrivenTicker(ticker)).toBe(true);
    present(10);
    event(2, false);
    changeLimit(120);
    present(60_010);
    expect(callbacks.size).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
    event(3, true);
    present(60_011);
    expect(onFrame).toHaveBeenLastCalledWith(1000 / 60);
    expect(observe.mock.calls.flat()).toEqual([false, true, false, true]);
    dispose();
    expect(isDrivenTicker(ticker)).toBe(false);
    expect(shell.unlisten).not.toHaveBeenCalled();
    present(61_000);
    expect(frames).toEqual([10, 60_011]);
    unsubscribe();
    expect(shell.unlisten).toHaveBeenCalledOnce();
  });

  it("ignores stale IPC snapshots and events, even if a new view replaces the old one", async () => {
    let reply!: (value: State) => void;
    shell.invoke.mockImplementationOnce(() => new Promise(resolve => { reply = resolve; }));
    const { frames, ticker, dispose } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    event(7, false);
    reply({ revision: 5, drawable: true });
    await vi.advanceTimersByTimeAsync(0);
    event(6, true);
    present(2000);
    expect(frames).toHaveLength(0);
    cleanup.push(drivePetTicker(ticker));
    dispose();
    await vi.advanceTimersByTimeAsync(0);
    shell.listen.mock.calls[0][1]({ payload: { revision: 20, drawable: false } });
    present(2010);
    expect(frames).toEqual([2010]);
    expect(shell.watchers.size).toBe(1);
  });

  it("reconciles page visibility and lock state independently", async () => {
    const { frames } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    visible = false;
    document.dispatchEvent(new Event("visibilitychange"));
    event(2, true);
    present(100);
    event(3, false);
    visible = true;
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(0);
    present(200);
    event(4, true);
    present(300);
    expect(frames).toEqual([300]);
  });

  it("disposes a late listener without reading state or leaking timers", async () => {
    let ready!: (cleanup: () => void) => void;
    shell.listen.mockImplementationOnce(() => new Promise(resolve => { ready = resolve; }));
    fixture().dispose();
    ready(shell.unlisten);
    await vi.advanceTimersByTimeAsync(0);
    expect(shell.unlisten).toHaveBeenCalledOnce();
    expect(shell.invoke).not.toHaveBeenCalled();
    expect(vi.getTimerCount()).toBe(0);
  });

  it("does not tear down a second subscriber using the same callback", async () => {
    const observe = vi.fn();
    const first = subscribePetDrawable(observe);
    const second = subscribePetDrawable(observe);
    cleanup.push(first, second);
    await vi.advanceTimersByTimeAsync(0);
    first();
    first();
    expect(shell.unlisten).not.toHaveBeenCalled();
    observe.mockClear();
    event(2, false);
    expect(observe.mock.calls).toEqual([[false]]);
    second();
    expect(shell.unlisten).toHaveBeenCalledOnce();
  });

  it("does not override a possible startup lock while the listener is pending", () => {
    shell.listen.mockImplementationOnce(() => new Promise(() => {}));
    const { frames } = fixture();
    present(1001);
    expect(frames).toHaveLength(0);
    event(1, false);
    present(1011);
    expect(frames).toHaveLength(0);
    event(2, true);
    present(1021);
    expect(frames).toEqual([1021]);
  });

  it("does not infer permission from the page if the first snapshot fails", async () => {
    shell.invoke.mockRejectedValueOnce(new Error("cold start"));
    const { frames } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    present(10_000);
    expect(frames).toHaveLength(0);
    event(1, true);
    present(10_001);
    expect(frames).toEqual([10_001]);
  });

  it("retains a known native pause if refreshing after page visibility fails", async () => {
    const { frames } = fixture();
    await vi.advanceTimersByTimeAsync(0);
    event(2, false);
    shell.invoke.mockRejectedValueOnce(new Error("unavailable"));
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(0);
    present(1001);
    expect(frames).toHaveLength(0);
    event(3, true);
    present(1010);
    expect(frames).toEqual([1010]);
  });
});
