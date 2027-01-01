import { getSettingsSnapshot, observeSettings } from "@/lib/settings";
import { isTauri } from "@/utils/tauri";
import { subscribePetDrawable } from "./drawable";

export { isPetDrawable, subscribePetDrawable } from "./drawable";

interface PetTicker {
  stop(): void;
  update(time: number): void;
  lastTime: number;
  autoStart?: boolean;
  minFPS?: number;
}

type DragPhase = "move" | "end";
const drivers = new WeakMap<object, { dispose(): void; drag(phase: DragPhase): void }>();

export function notifyPetDrag(ticker: PetTicker, phase: DragPhase): void {
  drivers.get(ticker)?.drag(phase);
}

export function isDrivenTicker(ticker: unknown): boolean {
  return typeof ticker === "object" && ticker !== null && drivers.has(ticker);
}

// Leave enough time for the browser to enqueue our rAF before the target paint.
// rAF timestamps may be rounded to a fraction of a millisecond by the WebView.
const WAKE_AHEAD_MS = 6;
const TIMESTAMP_TOLERANCE_MS = 0.2;
const DRAG_IDLE_MS = 120;

/** Own a single application's private ticker. Never pass a shared/system ticker. */
export function drivePetTicker(
  ticker: PetTicker,
  onFrame?: (deltaMs: number) => void,
): () => void {
  drivers.get(ticker)?.dispose();
  ticker.stop();
  ticker.autoStart = false;
  // Pixi's default 100 ms clamp slows animation at custom limits below 10 FPS.
  ticker.minFPS = 0;

  let period = 0;
  let previous: number | undefined;
  let deadline = 0;
  let raf: number | undefined;
  let timer: number | undefined;
  let running = false;
  let configuredLimit = 0;
  let dragUntil: number | undefined;

  function cancel() {
    if (raf !== undefined) cancelAnimationFrame(raf);
    if (timer !== undefined) window.clearTimeout(timer);
    raf = timer = undefined;
  }

  function queueFrame() {
    timer = undefined;
    if (running) raf = requestAnimationFrame(frame);
  }

  function schedule() {
    if (!running || raf !== undefined || timer !== undefined) return;
    const wait = deadline - performance.now() - WAKE_AHEAD_MS;
    if (wait >= 1) timer = window.setTimeout(queueFrame, wait);
    else queueFrame();
  }

  function frame(now: number) {
    raf = undefined;
    if (!running) return;
    if (now + TIMESTAMP_TOLERANCE_MS < deadline || (previous !== undefined && now <= previous)) {
      schedule();
      return;
    }
    // Preserve phase on non-divisible refresh rates (e.g. 60 on 144 Hz).
    // Drop missed slots after a stall instead of draining a backlog.
    if (period === 0) deadline = 0;
    else if (previous === undefined || now - deadline >= period) deadline = now + period;
    else deadline += period;

    const deltaMs = previous === undefined ? 1000 / 60 : now - previous;
    previous = now;
    ticker.lastTime = now - deltaMs;
    onFrame?.(deltaMs);
    if (running) ticker.update(now);
    // Finish the last position even if the pointer was released between paints.
    if (dragUntil !== undefined && performance.now() >= dragUntil) {
      dragUntil = undefined;
      setLimit(configuredLimit);
    }
    schedule();
  }

  function setLimit(fps: number) {
    const next = fps === 0 ? 0 : 1000 / fps;
    if (period === next) return;
    period = next;
    deadline = previous === undefined || !period ? 0 : previous + period;
    cancel();
    schedule();
  }

  function drag(phase: DragPhase) {
    if (!running) return;
    // Renew a deadline on real movement, with no extra timer or second rAF loop.
    dragUntil = phase === "move" ? performance.now() + DRAG_IDLE_MS : 0;
    setLimit(0);
  }

  function configure({ petFrameRateLimit }: { petFrameRateLimit: number }) {
    configuredLimit = petFrameRateLimit;
    if (dragUntil === undefined) setLimit(configuredLimit);
  }
  const stopSettings = isTauri() ? observeSettings(configure) : undefined;
  if (!stopSettings) configure(getSettingsSnapshot());
  const stopVisibility = subscribePetDrawable((drawable) => {
    running = drawable;
    if (drawable) schedule();
    else {
      cancel();
      previous = undefined;
      deadline = 0;
      dragUntil = undefined;
      setLimit(configuredLimit);
    }
  });

  function dispose() {
    if (drivers.get(ticker)?.dispose !== dispose) return;
    drivers.delete(ticker);
    running = false;
    cancel();
    stopVisibility();
    stopSettings?.();
  }

  drivers.set(ticker, { dispose, drag });
  return dispose;
}
