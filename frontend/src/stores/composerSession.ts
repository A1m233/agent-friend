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
  phase: "idle" | "loading" | "preparing" | "ready" | "failed";
  configuration: SessionComposerState | null;
  error: string | null;
  canRetry: boolean;
}

export const useComposerSessionStore = create<ComposerSessionState>(() => ({
  sessionId: null, phase: "idle", configuration: null, error: null, canRetry: false,
}));

let controller: AbortController | null = null;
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
  controller?.abort(); controller = null;
  clearTimeout(timer); timer = undefined;
  retry = null;
  useComposerSessionStore.setState(useComposerSessionStore.getInitialState());
  if (previous && typeof sessionsApi.cancelPreparation === "function") {
    return sessionsApi.cancelPreparation(previous).then(() => undefined, () => undefined);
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
  const settle = (phase: "ready" | "failed", error: string | null = null, canRetry = false) => {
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
        apply(config);
        useComposerSessionStore.setState({ configuration: config });
        if (config.read_only) { settle("ready"); return; }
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
      }
      const result = step === "prepare"
        ? await sessionsApi.prepare(sessionId, current.signal)
        : await sessionsApi.preparation(sessionId, current.signal);
      if (!live()) return;
      if (result.session_id !== sessionId) throw new Error("Session preparation identity mismatch");
      if (result.state === "failed") { fail(null, "prepare"); return; }
      if (result.state === "idle" && step === "poll") { await run("prepare"); return; }
      if (result.state === "ready") {
        attempts = 0;
        settle("ready");
      } else {
        useComposerSessionStore.setState({ phase: "preparing" });
      }
      timer = setTimeout(() => void run("poll"), result.state === "ready" ? 10000 : 200);
    } catch (error) { fail(error, step); }
  };
  void run("configure");
}
