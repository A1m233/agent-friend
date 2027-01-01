import { sessionsApi } from "@/services/api/sessions";
import { retainSessionUsage } from "@/services/sessionUsage";

// The Bridge caps each draft connection at 90s, even if the WebView freezes.
// Renew on the next edit after 30s so the remaining 60s cover an idle draft.
const DRAFT_IDLE_MS = 60_000;
const DRAFT_RENEW_MS = 30_000;

export function trackDraftEdits(sender: HTMLElement, sessionId: string): () => void {
  let idle: ReturnType<typeof setTimeout> | undefined;
  let usage: {
    owner: string;
    controller: AbortController;
    since: number;
    close: () => void;
    registering?: Promise<void>;
  } | undefined;

  const release = () => {
    clearTimeout(idle);
    const previous = usage;
    usage = undefined;
    if (!previous) return;
    previous.close();
    previous.controller.abort();
    // A late DELETE must cancel only this editing period, even after reopening
    // the same session in this or another window. The server also expires it.
    void Promise.resolve(previous.registering)
      .then(() => sessionsApi.cancelPreparation(sessionId, previous.owner))
      .catch(() => undefined);
  };
  const edit = (event: Event) => {
    if (document.visibilityState !== "visible" || !document.hasFocus()) return;
    if (!event.composedPath().some(node => node instanceof HTMLTextAreaElement)) return;
    const now = performance.now();
    if (!usage || now - usage.since >= DRAFT_RENEW_MS) {
      usage?.close();
      const close = retainSessionUsage(sessionId, "draft");
      if (usage) {
        usage.since = now;
        usage.close = close;
      } else {
        usage = { owner: crypto.randomUUID(), controller: new AbortController(), since: now, close };
      }
      // Speculation must not affect receipt readiness, including on failure.
      if (!usage.registering) {
        const current = usage;
        current.registering = sessionsApi.prepare(sessionId, current.controller.signal, current.owner)
          .then(() => undefined, () => undefined)
          .finally(() => { current.registering = undefined; });
      }
    }
    clearTimeout(idle);
    idle = setTimeout(release, DRAFT_IDLE_MS);
  };
  const visibility = () => { if (document.visibilityState !== "visible") release(); };
  sender.addEventListener("input", edit, true);
  document.addEventListener("visibilitychange", visibility);
  window.addEventListener("blur", release);
  window.addEventListener("pagehide", release);
  return () => {
    sender.removeEventListener("input", edit, true);
    document.removeEventListener("visibilitychange", visibility);
    window.removeEventListener("blur", release);
    window.removeEventListener("pagehide", release);
    release();
  };
}
