import { create } from "zustand";
import { sessionsApi, type SessionComposerState } from "@/services/api/sessions";
import type { FriendlyError } from "@/services/http";
import type { StartupChatTarget } from "./startupChatTarget";
import { useStartupTextStore } from "./startupTextState";

export function canReceiveStartupText(
  config: SessionComposerState | null, expected: Extract<StartupChatTarget, { kind: "existing" }>,
): boolean {
  return config?.supports_input_target === true && config.session_id === expected.sessionId
    && config.created_at === expected.createdAt && config.navigation_visible === true && !config.read_only;
}

function startupSendPending(config: SessionComposerState | null): boolean {
  const { entry } = useStartupTextStore.getState();
  return !!entry && entry.target.kind === "existing"
    && (entry.phase === "waiting" || entry.phase === "submitting")
    && canReceiveStartupText(config, entry.target);
}

export interface ComposerSessionState {
  sessionId: string | null;
  // A verified target can accept ordinary submissions without a resident runtime.
  // Older bridges still gate ordinary input on prepare/ready.
  phase: "idle" | "loading" | "configured" | "preparing" | "ready" | "failed";
  configuration: SessionComposerState | null;
  error: string | null;
  canRetry: boolean;
}

export function canSubmitToComposer(state: ComposerSessionState): boolean {
  return state.phase === "ready" || (state.phase === "configured" && state.configuration?.read_only === false);
}

export const useComposerSessionStore = create<ComposerSessionState>(() => ({
  sessionId: null, phase: "idle", configuration: null, error: null, canRetry: false,
}));

let controller: AbortController | null = null;
let preparationOwner: string | undefined;
let timer: ReturnType<typeof setTimeout> | undefined;
let retry: (() => void) | null = null;
export const COMPOSER_RETRY_DELAYS_MS = [300, 1200, 4000];

export function canRetryComposerRead(error: unknown): boolean {
  const { code, status } = (error ?? {}) as Partial<FriendlyError>;
  return error === null || code === "history_changed" || code === "network"
    || status === 408 || status === 429 || (status !== undefined && status >= 500);
}

export function showStartupRestoreError(sessionId: string, error: string, retryRestore?: () => void): void {
  retry = retryRestore ?? null;
  useComposerSessionStore.setState({
    sessionId, phase: "failed", configuration: null, error, canRetry: Boolean(retryRestore),
  });
}

export function resetComposerSession(): Promise<void> {
  const previous = useComposerSessionStore.getState().sessionId;
  const owner = preparationOwner;
  preparationOwner = undefined;
  controller?.abort(); controller = null;
  clearTimeout(timer); timer = undefined;
  retry = null;
  useComposerSessionStore.setState(useComposerSessionStore.getInitialState());
  if (previous && owner) {
    return sessionsApi.cancelPreparation(previous, owner).then(() => undefined, () => undefined);
  }
  return Promise.resolve();
}

export function retryComposerPreparation(sessionId: string): void {
  if (useComposerSessionStore.getState().sessionId === sessionId) retry?.();
}

/** Metadata and preparation never wait for a history response. */
export function openComposerSession(
  sessionId: string, apply: (config: SessionComposerState) => void, verified?: SessionComposerState,
): void {
  const previousCancelled = resetComposerSession();
  const current = new AbortController();
  controller = current;
  const live = () => controller === current && !current.signal.aborted;
  let attempts = 0;
  useComposerSessionStore.setState({ sessionId, phase: "loading" });
  const settle = (phase: "configured" | "ready" | "failed", error: string | null = null, canRetry = false) => {
    useComposerSessionStore.setState({ phase, error, canRetry });
  };
  type Step = "configure" | "prepare" | "poll";
  const fail = (error: unknown, step: Step) => {
    if (!live()) return;
    const { code, status, friendly } = (error ?? {}) as Partial<FriendlyError>;
    if (status === 404 || status === 403) {
      settle("failed", status === 404 ? "会话已不存在" : "当前会话不允许发送消息");
      return;
    }
    if (canRetryComposerRead(error) && attempts < COMPOSER_RETRY_DELAYS_MS.length) {
      useComposerSessionStore.setState({ phase: step === "configure" ? "loading" : "preparing" });
      timer = setTimeout(() => void run(step), COMPOSER_RETRY_DELAYS_MS[attempts++]);
      return;
    }
    settle("failed", code === "history_changed" ? "会话仍在更新，暂时无法发送" : friendly || "会话准备失败", true);
    retry = () => {
      retry = null;
      attempts = 0;
      useComposerSessionStore.setState({ phase: step === "configure" ? "loading" : "preparing", error: null, canRetry: false });
      void run(step);
    };
  };
  const run = async (step: Step) => {
    if (!live()) return;
    try {
      if (step === "configure") {
        const config = verified ?? await sessionsApi.composer(sessionId, current.signal);
        if (!live()) return;
        if (config.session_id !== sessionId) throw new Error("Session composer identity mismatch");
        if (config.supports_ordinary_input_target && !config.read_only && !config.created_at?.trim()) {
          settle("failed", "无法核实原会话的身份或写入权限");
          return;
        }
        apply(config);
        if (!live()) return;
        useComposerSessionStore.setState({ configuration: config });
        if (config.read_only || config.supports_ordinary_input_target) {
          settle("configured");
          return;
        }
        await previousCancelled;
        if (live()) await run("prepare");
        return;
      }
      if (step === "prepare") {
        useComposerSessionStore.setState({ phase: "preparing" });
        // The queued send owns the next restore. Publish the configuration
        // above, then observe its outcome before starting any speculative work.
        const { configuration } = useComposerSessionStore.getState();
        if (live() && startupSendPending(configuration)) {
          const unsubscribe = useStartupTextStore.subscribe(() => {
            if (!live() || startupSendPending(configuration)) return;
            unsubscribe();
            current.signal.removeEventListener("abort", unsubscribe);
            void run("poll");
          });
          current.signal.addEventListener("abort", unsubscribe, { once: true });
          return;
        }
        preparationOwner ??= crypto.randomUUID();
      }
      const result = step === "prepare"
        ? await sessionsApi.prepare(sessionId, current.signal, preparationOwner)
        : await sessionsApi.preparation(sessionId, current.signal);
      if (!live()) return;
      if (result.session_id !== sessionId) throw new Error("Session preparation identity mismatch");
      if (result.state === "failed") { fail(null, "prepare"); return; }
      if (result.state === "idle") {
        // A queued send can settle before an older bridge ever prepares the thread.
        // Start once in that case. Expiry must not trigger periodic reloading.
        if (!preparationOwner) { await run("prepare"); return; }
        fail({ friendly: "会话准备已过期，请重新准备" }, "prepare");
        return;
      }
      if (result.state === "ready") {
        attempts = 0;
        settle("ready");
        return;
      }
      useComposerSessionStore.setState({ phase: "preparing" });
      timer = setTimeout(() => void run("poll"), 200);
    } catch (error) { fail(error, step); }
  };
  void run("configure");
}
