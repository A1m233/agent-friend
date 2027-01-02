import { invoke } from "@tauri-apps/api/core";
import { isTauri } from "@/utils/tauri";
import { RenderStatistics } from "./statistics";
import { isDrivenTicker, isPetDrawable } from "@/pet/renderClock";
import { getPetRenderRevision, subscribePetRenderEpoch } from "@/pet/renderClock/drawable";

interface Runner { add(listener: object): unknown; remove(listener: object): unknown }
interface ObservableRenderer {
  runners: { prerender: Runner; postrender: Runner };
  readonly renderingToScreen: boolean;
}
interface ObservableTicker {
  readonly started: boolean;
  add(callback: () => void): unknown;
  remove(callback: () => void): unknown;
}
let pageId: string | undefined;
const FIRST_FRAME_TIMEOUT_MS = 5_000;

export interface PetRendererObserver {
  /** Arm only once the avatar has actually been mounted (Live2D can already draw an empty slot). */
  modelReady(): () => void;
  dispose(): void;
}

/** Observes CPU-side render lifecycle only. Never reads pixels or requests a render. */
export function observePetRenderer(
  rendererInput: unknown, tickerInput: unknown, canvas: HTMLCanvasElement,
  backend: "pixi7" | "pixi8",
): PetRendererObserver {
  if (!isTauri()) return { modelReady: () => () => {}, dispose: () => {} };
  // The repository Pixi7 shim exposes renderer as unknown; failures remain observation-only.
  const renderer = rendererInput as ObservableRenderer;
  const ticker = tickerInput as ObservableTicker;
  pageId ??= crypto.randomUUID();
  const page = pageId;
  const rendererId = crypto.randomUUID();
  const stats = new RenderStatistics();
  const started = performance.now();
  let lastReport = started;
  let sequence = 0;
  let contextLost = false;
  let closed = false;
  let pending = false;
  let dropped = 0;
  const queue: Array<Record<string, unknown>> = [];
  const pump = () => {
    if (pending || queue.length === 0) return;
    const sample = queue.shift();
    pending = true;
    void invoke<boolean>("record_pet_render_sample", { sample })
      .then((accepted) => { if (!accepted) dropped++; })
      .catch(() => { dropped++; })
      .finally(() => { pending = false; pump(); });
  };
  const send = (kind: "started" | "summary" | "context-lost" | "context-restored" | "visibility" | "stopped" | "observer-failed") => {
    if (queue.length >= 8) { dropped++; return; }
    const now = performance.now();
    const sample = { pageId: page, rendererId, backend, kind, sequence: ++sequence,
      elapsedMs: now - started, intervalMs: now - lastReport, ...stats.take(),
      visible: document.visibilityState === "visible",
      // A private ticker driven by the frame clock has no automatic rAF of its own.
      tickerStarted: ticker?.started === true || (isDrivenTicker(ticker) && isPetDrawable()),
      contextLost, width: canvas.width, height: canvas.height, dpr: window.devicePixelRatio || 1, dropped };
    dropped = 0; lastReport = now; queue.push(sample); pump();
  };
  // A frame must start and finish in the same drawable epoch. The screen-target
  // postrender callback confirms a render submission, not desktop presentation.
  let releaseModel: (() => void) | undefined;
  let first: { start: number; revision?: number; begun: boolean; warned: boolean } | undefined;
  const arm = (drawable: boolean) => {
    first = drawable && !contextLost && !closed
      ? { start: performance.now(), revision: getPetRenderRevision(), begun: false, warned: false }
      : undefined;
  };
  const modelReady = () => {
    if (closed) return () => {};
    releaseModel?.();
    let unsubscribe: () => void;
    try { unsubscribe = subscribePetRenderEpoch(arm); }
    catch {
      // An unavailable observer must not abort avatar setup or its drawing clock.
      first = undefined;
      send("observer-failed");
      return () => {};
    }
    const release = () => {
      if (releaseModel !== release) return;
      releaseModel = undefined;
      first = undefined;
      try { unsubscribe(); } catch { /* stale subscription */ }
    };
    releaseModel = release;
    return release;
  };
  const checkFirstFrame = (now: number, rendered: boolean) => {
    if (!first) return;
    const elapsedMs = Math.round(now - first.start);
    if (!rendered && (first.warned || elapsedMs < FIRST_FRAME_TIMEOUT_MS)) return;
    const details = { rendererId, backend, revision: first.revision, elapsedMs };
    if (rendered) {
      first = undefined;
      console.info("[pet] first frame", details);
    } else {
      first.warned = true;
      console.warn("[pet] first frame timeout", details);
    }
  };
  const tick = () => stats.tick(performance.now());
  const listener = {
    prerender: () => {
      stats.begin(performance.now());
      if (first) first.begun = true;
    },
    postrender: () => {
      try {
        const now = performance.now();
        const screen = renderer.renderingToScreen;
        stats.end(now, screen);
        if (first?.begun && screen && canvas.width > 0 && canvas.height > 0) checkFirstFrame(now, true);
      } catch { dropped++; }
    },
  };
  const lost = () => { contextLost = true; first = undefined; send("context-lost"); };
  const restored = () => {
    const rearm = contextLost && releaseModel;
    contextLost = false;
    if (rearm) arm(isPetDrawable());
    send("context-restored");
  };
  const visible = () => send("visibility");
  const cleanup: Array<() => void> = [];
  try {
    renderer.runners.prerender.add(listener);
    cleanup.push(() => renderer.runners.prerender.remove(listener));
    renderer.runners.postrender.add(listener);
    cleanup.push(() => renderer.runners.postrender.remove(listener));
    ticker.add(tick); cleanup.push(() => ticker.remove(tick));
    canvas.addEventListener("webglcontextlost", lost);
    canvas.addEventListener("webglcontextrestored", restored);
    document.addEventListener("visibilitychange", visible);
    cleanup.push(() => {
      canvas.removeEventListener("webglcontextlost", lost);
      canvas.removeEventListener("webglcontextrestored", restored);
      document.removeEventListener("visibilitychange", visible);
    });
    const timer = window.setInterval(() => {
      stats.timerTicks++;
      const now = performance.now();
      if (first) checkFirstFrame(now, false);
      if (now - lastReport >= 5_000) send("summary");
    }, 1_000);
    cleanup.push(() => window.clearInterval(timer));
    send("started");
  } catch { send("observer-failed"); }
  const dispose = () => {
    if (closed) return;
    closed = true;
    releaseModel?.();
    send("stopped");
    for (const dispose of cleanup.reverse()) { try { dispose(); } catch { /* stale renderer */ } }
  };
  return { modelReady, dispose };
}
