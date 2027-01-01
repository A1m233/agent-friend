import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { isTauri } from "@/utils/tauri";

type RenderState = { revision: number; drawable: boolean };
type Observer = (drawable: boolean) => void;

const observers = new Set<Observer>();
let stop: (() => void) | undefined;
let current = false;

function pageVisible() {
  return typeof document === "undefined" || document.visibilityState !== "hidden";
}

export function isPetDrawable(): boolean {
  return stop ? current : pageVisible();
}

// The only native listener is shared by the renderer and its auxiliary loops.
// A new subscription after the last disposal must re-read the current state.
function start() {
  const native = isTauri();
  let closed = false;
  let unlisten: UnlistenFn | undefined;
  let latest: RenderState | undefined;
  let fallback = !native;
  let timeout: number | undefined;

  function publish() {
    const drawable = pageVisible() && (latest?.drawable ?? fallback);
    if (current === drawable) return;
    current = drawable;
    for (const observe of observers) observe(drawable);
  }

  function accept(state: RenderState) {
    if (closed || !Number.isSafeInteger(state?.revision) || state.revision < 0 ||
      typeof state.drawable !== "boolean" || (latest && state.revision <= latest.revision)) return;
    latest = state;
    window.clearTimeout(timeout);
    publish();
  }

  function usePageVisibility() {
    if (closed || latest) return;
    fallback = true;
    publish();
  }

  async function synchronize() {
    try {
      const state = await invoke<RenderState>("get_pet_render_state");
      accept(state);
    } catch {
      usePageVisibility();
    }
  }

  async function connect() {
    // Subscribe first. An event can win the race with the initial IPC response.
    try {
      const dispose = await listen<RenderState>("pet://render-state", ({ payload }) => accept(payload));
      if (closed) { dispose(); return; }
      unlisten = dispose;
      await synchronize();
    } catch (error) {
      if (closed) return;
      console.warn("[pet] display state unavailable, following page visibility", error);
      usePageVisibility();
    }
  }

  function onVisibility() {
    publish();
    if (unlisten && pageVisible()) void synchronize();
  }

  current = !native && pageVisible();
  if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVisibility);
  if (native) {
    // A delayed shell must not freeze an otherwise visible renderer forever.
    timeout = window.setTimeout(usePageVisibility, 1_000);
    void connect();
  }

  return () => {
    closed = true;
    if (timeout !== undefined) window.clearTimeout(timeout);
    if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVisibility);
    unlisten?.();
  };
}

export function subscribePetDrawable(observer: Observer): () => void {
  stop ??= start();
  // Each owner gets independent disposal even when callbacks are shared.
  const notify: Observer = drawable => observer(drawable);
  observers.add(notify);
  observer(current);
  return () => {
    if (observers.delete(notify) && !observers.size) {
      stop?.();
      stop = undefined;
    }
  };
}
