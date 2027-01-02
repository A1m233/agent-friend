import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { isTauri } from "@/utils/tauri";

type RenderState = { revision: number; drawable: boolean };
type Observer = (drawable: boolean) => void;
type Subscription = { observe: Observer; everyRevision: boolean };

const observers = new Set<Subscription>();
const failed = new Set<Subscription>();
let connection: ReturnType<typeof start> | undefined;
let current = false;
let latest: RenderState | undefined;

function pageVisible() {
  return typeof document === "undefined" || document.visibilityState !== "hidden";
}

export function isPetDrawable(): boolean {
  return connection ? current : pageVisible();
}

export function getPetRenderRevision(): number | undefined {
  return latest?.revision;
}

// A failed auxiliary callback must not stop the clock or prevent pause. Retry
// only that callback on the next snapshot before acknowledging the revision.
function notify(sub: Subscription) {
  try {
    sub.observe(current);
    failed.delete(sub);
  } catch (error) {
    if (!failed.has(sub)) console.warn("[pet] render observer failed", error);
    if (observers.has(sub)) failed.add(sub);
  }
}

// Capture the owner before sending the request. A late reply cannot seed a
// new subscription, even if the same renderer has been mounted again.
export function capturePetRenderSync() {
  if (!connection) return;
  return { accept: connection.accept, appliedRevision: failed.size ? undefined : latest?.revision };
}

function start() {
  const native = isTauri();
  let closed = false;
  let unlisten: UnlistenFn | undefined;

  function publish(newRevision: boolean) {
    const drawable = pageVisible() && (latest?.drawable ?? !native);
    const changed = current !== drawable;
    if (!changed && !newRevision && !failed.size) return;
    current = drawable;
    for (const sub of observers) {
      if (changed || failed.has(sub) || (newRevision && sub.everyRevision)) notify(sub);
    }
  }

  function accept(value: unknown) {
    const state = value as RenderState | null;
    if (closed || !state || !Number.isSafeInteger(state.revision) || state.revision <= 0 ||
      typeof state.drawable !== "boolean" || (latest && state.revision < latest.revision)) return;
    const changed = state.revision !== latest?.revision;
    // Equal versions still reconcile page visibility, without replaying a
    // transition or allowing a contradictory payload to replace native state.
    if (changed) latest = state;
    publish(changed);
    return changed;
  }

  async function synchronize() {
    try {
      accept(await invoke<RenderState | null>("get_pet_render_state"));
    } catch (error) {
      // No permission can be inferred from a visible WebView. The independent
      // DPR exchange recovers even when the initial snapshot never completes.
      if (!closed) console.warn("[pet] render state query failed", error);
    }
  }

  async function connect() {
    try {
      const dispose = await listen<RenderState>("pet://render-state", ({ payload }) => accept(payload));
      if (closed) { dispose(); return; }
      unlisten = dispose;
    } catch (error) {
      if (!closed) console.warn("[pet] render listener unavailable", error);
    }
    if (!closed) await synchronize();
  }

  function onVisibility() {
    if (native && pageVisible()) void synchronize();
    else publish(false);
  }

  current = !native && pageVisible();
  if (typeof document !== "undefined") document.addEventListener("visibilitychange", onVisibility);
  if (native) void connect();

  return {
    accept,
    stop() {
      closed = true;
      latest = undefined;
      if (typeof document !== "undefined") document.removeEventListener("visibilitychange", onVisibility);
      unlisten?.();
    },
  };
}

function subscribe(observe: Observer, everyRevision: boolean): () => void {
  connection ??= start();
  const sub = { observe, everyRevision };
  observers.add(sub);
  notify(sub);
  return () => {
    failed.delete(sub);
    if (observers.delete(sub) && !observers.size) {
      connection?.stop();
      connection = undefined;
    }
  };
}

export function subscribePetDrawable(observer: Observer): () => void {
  return subscribe(observer, false);
}

// A skipped pause/resume pair can end on the same boolean. The first-frame
// observer still needs to bind the next frame to the new permission.
export function subscribePetRenderEpoch(observer: Observer): () => void {
  return subscribe(observer, true);
}
