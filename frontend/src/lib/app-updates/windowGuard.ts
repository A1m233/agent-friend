import { invoke } from "@tauri-apps/api/core";
import { getCurrentWebviewWindow } from "@tauri-apps/api/webviewWindow";
import { isTauri } from "@/utils/tauri";
import { hasUpdateBlocker, reserveSubmissions } from "./windowBlockers";

export interface WindowReadiness {
  busy(): boolean;
  subscribe(check: () => void): () => void;
}

interface Probe {
  nonce: string;
  phase: "prepare" | "verify" | "release";
  automatic: boolean;
  ttlMs: number;
}

const RECENT_MS = 10 * 60_000;
const INPUTS = [
  "pointerdown", "keydown", "wheel", "beforeinput", "input", "compositionstart",
  "paste", "drop", "submit",
];

// React Activity keeps hidden editors in the document but disconnects their effects.
// Only inspect the declarative busy flag and dialog state, never input values.
function hasBlockedEditor(): boolean {
  return !!document.querySelector(
    '[data-update-blocked="true"], dialog[open], [role="dialog"]:not([data-state="closed"]), [role="alertdialog"]:not([data-state="closed"])',
  );
}

export function startUpdateWindowGuard(readiness?: WindowReadiness): () => void {
  if (!isTauri()) return () => {};
  // A reload loses interaction history. Observe a full quiet period in that case.
  let lastInteraction = performance.now();
  let stopped = false;
  let lease: { nonce: string; expires: number; veto(): void; release(): void; revoked(): boolean } | undefined;

  function reply({ nonce, phase }: Probe, busy: boolean, recent = false) {
    void invoke("app_update_window_reply", { nonce, phase, busy, recent }).catch(() => {
      // No acknowledgement means the host will time out and roll back.
    });
  }

  function busy() {
    return hasUpdateBlocker() || hasBlockedEditor() || !!readiness?.busy();
  }

  function reserve(probe: Probe) {
    let revoked = false;
    const expires = performance.now() + probe.ttlMs;
    function veto() {
      if (!revoked) reply(probe, true);
      revoked = true;
    }
    const resume = reserveSubmissions(expires, veto);
    const unsubscribe = readiness?.subscribe(() => { if (busy()) veto(); });
    const editors = new MutationObserver(() => { if (hasBlockedEditor()) veto(); });
    editors.observe(document.body, {
      subtree: true, childList: true, attributeFilter: ["role", "open", "data-state", "data-update-blocked"],
    });
    function release() {
      if (lease?.nonce !== probe.nonce) return;
      lease = undefined;
      window.clearTimeout(timer);
      editors.disconnect();
      unsubscribe?.();
      resume();
    }
    const timer = window.setTimeout(release, probe.ttlMs);
    lease = { nonce: probe.nonce, expires, veto, release, revoked: () => revoked };
  }

  function releaseExpired() {
    if (lease && performance.now() >= lease.expires) lease.release();
  }

  function receive(probe: Probe) {
    if (stopped) return;
    releaseExpired();
    if (probe.phase === "release") {
      if (lease?.nonce === probe.nonce) lease.release();
      return;
    }
    const recent = probe.automatic && performance.now() - lastInteraction < RECENT_MS;
    const blocked = busy();
    if (blocked || recent) {
      reply(probe, blocked, recent);
      return;
    }
    if (probe.phase === "prepare" && !lease) reserve(probe);
    // Verification cannot re-create an expired reservation or accept a reloaded window.
    reply(probe, lease?.nonce !== probe.nonce || lease.revoked());
  }

  function onInput(event: Event) {
    if (event instanceof KeyboardEvent && (event.key === "Meta" || event.metaKey)) return;
    if (event.isTrusted) lastInteraction = performance.now();
    releaseExpired();
    if (!lease) return;
    // Let edits land in their usual stores, but keep the draft until release.
    lease.veto();
    if (event.type === "submit") {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }
  function invalidate() { lease?.veto(); }

  for (const event of INPUTS) window.addEventListener(event, onInput, true);
  window.addEventListener("pagehide", invalidate);
  const subscription = getCurrentWebviewWindow()
    .listen<Probe>("app-update://window", ({ payload }) => receive(payload))
    .catch(() => undefined);
  return () => {
    stopped = true;
    invalidate();
    lease?.release();
    for (const event of INPUTS) window.removeEventListener(event, onInput, true);
    window.removeEventListener("pagehide", invalidate);
    void subscription.then((stop) => stop?.());
  };
}
