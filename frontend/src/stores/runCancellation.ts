import type { CancelRunResponse, RunSnapshot } from "@/types/run";
import { logRunStop, stopErrorCode } from "@/services/runStop/diagnostics";

export type StopRequestPhase = "requesting" | "accepted" | "finalizing";
export type StopRequestOutcome = "accepted" | "pending" | "finalizing" | "already-terminal";
interface CancellationIntent {
  runtimeId: string | null;
  sessionId: string;
  runId: string;
  phase: StopRequestPhase;
}

const STORAGE_KEY = "agent-friend:pending-run-cancellations:v1";

export function isRunFinalizing(error: unknown): boolean {
  return typeof error === "object" && error !== null
    && "status" in error && error.status === 409 && "code" in error && error.code === "run_finalizing";
}

function matches(intent: CancellationIntent, run: RunSnapshot): boolean {
  return run.run_id === intent.runId && run.session_id === intent.sessionId
    && (!intent.runtimeId || !run.runtime_instance_id || intent.runtimeId === run.runtime_instance_id);
}

function windowStorage(): Storage | undefined {
  try { return typeof window === "undefined" ? undefined : window.sessionStorage; }
  catch { return undefined; }
}

export function createRunCancellation(options: {
  cancel: (sessionId: string, runId: string, runtimeId?: string) => Promise<CancelRunResponse>;
  lookup: (runId: string) => Promise<RunSnapshot>;
  snapshot: (snapshot: RunSnapshot) => void;
  accepted: (sessionId: string, runId: string) => void;
  changed: (phases: Record<string, StopRequestPhase>) => void;
  runtimeMismatch?: () => void;
  storage?: () => Storage | undefined;
}) {
  const intents = new Map<string, CancellationIntent>();
  const flights = new Map<string, Promise<StopRequestOutcome>>();
  const observedVersions = new Map<string, number>();
  const retryAfterFlight = new Set<string>();
  let runtimeId: string | null = null;
  let restored = false;
  const storage = options.storage ?? windowStorage;

  function publish() {
    options.changed(Object.fromEntries([...intents].map(([id, intent]) => [id, intent.phase])));
    try {
      if (intents.size) storage()?.setItem(STORAGE_KEY, JSON.stringify([...intents.values()]));
      else storage()?.removeItem(STORAGE_KEY);
    } catch { /* Window recovery is best effort; live intent remains authoritative. */ }
  }

  function forget(runId: string) {
    if (!intents.delete(runId)) return;
    flights.delete(runId);
    observedVersions.delete(runId);
    retryAfterFlight.delete(runId);
    publish();
  }

  function mergeSnapshot(intent: CancellationIntent, run: RunSnapshot): boolean {
    if (run.version <= (observedVersions.get(intent.runId) ?? -1)) return false;
    options.snapshot(run);
    if (run.status !== "terminal") return false;
    if (intents.get(intent.runId) === intent) forget(intent.runId);
    return true;
  }

  async function confirmFinalizing(intent: CancellationIntent): Promise<StopRequestOutcome> {
    // The server has closed cancellation. Even a lost GET or reload must never replay this POST.
    intent.phase = "finalizing";
    publish();
    try {
      const run = await options.lookup(intent.runId);
      if (intents.get(intent.runId) === intent && matches(intent, run) && mergeSnapshot(intent, run)) {
        return "already-terminal";
      }
    } catch { /* Push and reconnect calibration can still confirm the original result. */ }
    return "finalizing";
  }

  function attempt(intent: CancellationIntent): Promise<StopRequestOutcome> {
    const pending = flights.get(intent.runId);
    if (pending) return pending;
    if (intents.get(intent.runId) !== intent) return Promise.resolve("pending");
    if (intent.phase !== "requesting") return Promise.resolve(intent.phase);
    const flight = (async (): Promise<StopRequestOutcome> => {
      const started = performance.now();
      const identity = { sessionId: intent.sessionId, runId: intent.runId, runtimeId: intent.runtimeId };
      logRunStop("request_started", identity);
      try {
        const response = await options.cancel(intent.sessionId, intent.runId, intent.runtimeId ?? undefined);
        const durationMs = performance.now() - started;
        if (intents.get(intent.runId) !== intent) {
          logRunStop("request_finished", { ...identity, durationMs, reason: "stale_response" });
          return response.result === "already_terminal" ? "already-terminal" : "accepted";
        }
        const run = response.run;
        if (!matches(intent, run)) {
          logRunStop("request_finished", { ...identity, durationMs, reason: "response_identity_mismatch" });
          return "pending";
        }
        logRunStop("request_finished", { ...identity, durationMs, result: response.result, status: run.status });
        if (response.result === "already_terminal") {
          if (run.status === "terminal" && mergeSnapshot(intent, run)) return "already-terminal";
          return confirmFinalizing(intent);
        }
        intent.phase = "accepted";
        publish();
        mergeSnapshot(intent, run);
        options.accepted(intent.sessionId, intent.runId);
        return "accepted";
      } catch (error) {
        logRunStop("request_finished", {
          ...identity, durationMs: performance.now() - started, reason: stopErrorCode(error),
        });
        if (intents.get(intent.runId) !== intent) return "pending";
        if (isRunFinalizing(error)) return confirmFinalizing(intent);
        if (error && typeof error === "object" && "code" in error && error.code === "run_runtime_mismatch") {
          forget(intent.runId);
          options.runtimeMismatch?.();
        }
        // 404 and transport failures are not rejection. A later lifecycle signal retries.
        return "pending";
      }
    })().finally(() => {
      if (flights.get(intent.runId) !== flight) return;
      flights.delete(intent.runId);
      if (retryAfterFlight.delete(intent.runId) && intents.get(intent.runId) === intent && intent.phase === "requesting") {
        void attempt(intent);
      }
    });
    flights.set(intent.runId, flight);
    return flight;
  }

  function signalRetry(intent: CancellationIntent) {
    if (intent.phase !== "requesting") return;
    if (flights.has(intent.runId)) retryAfterFlight.add(intent.runId);
    return attempt(intent);
  }

  return {
    restore() {
      if (restored) return;
      restored = true;
      try {
        const parsed: unknown = JSON.parse(storage()?.getItem(STORAGE_KEY) ?? "[]");
        if (Array.isArray(parsed)) for (const value of parsed) {
          if (!value || typeof value !== "object") continue;
          const row = value as Partial<CancellationIntent>;
          if (
            typeof row.runId !== "string" || !row.runId || typeof row.sessionId !== "string" || !row.sessionId
            // A reloaded window cannot bind an unowned old cancellation to a new service.
            || typeof row.runtimeId !== "string" || !row.runtimeId || (runtimeId && row.runtimeId !== runtimeId)
            || (row.phase !== "requesting" && row.phase !== "accepted" && row.phase !== "finalizing")
          ) continue;
          // Reconstruct the whitelist, never retain unknown fields from storage.
          if (intents.has(row.runId)) continue;
          intents.set(row.runId, {
            runId: row.runId, sessionId: row.sessionId, runtimeId: row.runtimeId,
            phase: row.phase,
          });
        }
      } catch { /* Ignore corrupt or unavailable session storage. */ }
      publish();
    },
    request(run: RunSnapshot) {
      if (runtimeId && run.runtime_instance_id && run.runtime_instance_id !== runtimeId) {
        return Promise.resolve<StopRequestOutcome>("pending");
      }
      const existing = intents.get(run.run_id);
      if (existing) return matches(existing, run) ? attempt(existing) : Promise.resolve<StopRequestOutcome>("pending");
      const intent: CancellationIntent = {
        runId: run.run_id, sessionId: run.session_id,
        runtimeId: run.runtime_instance_id ?? runtimeId, phase: "requesting",
      };
      intents.set(run.run_id, intent);
      observedVersions.set(run.run_id, run.version);
      publish();
      return attempt(intent);
    },
    observe(run: RunSnapshot) {
      const intent = intents.get(run.run_id);
      if (!intent || !matches(intent, run)) return;
      if (run.runtime_instance_id && intent.runtimeId === null) {
        intent.runtimeId = run.runtime_instance_id;
        publish();
      }
      if (run.status === "terminal") {
        logRunStop("terminal", {
          sessionId: run.session_id, runId: run.run_id, runtimeId: run.runtime_instance_id,
          result: run.outcome ?? undefined,
        });
        forget(run.run_id);
        return;
      }
      if (run.version <= (observedVersions.get(run.run_id) ?? -1)) return;
      observedVersions.set(run.run_id, run.version);
      void signalRetry(intent);
    },
    setRuntime(next: string) {
      runtimeId = next;
      for (const intent of intents.values()) {
        if (intent.runtimeId && intent.runtimeId !== next) forget(intent.runId);
      }
    },
    retry(runId?: string) {
      return Promise.all([...intents.values()]
        .filter((intent) => !runId || intent.runId === runId)
        .map(attempt));
    },
    has(runId: string) { return intents.has(runId); },
    identities() { return [...intents.values()].map(({ runId, sessionId, runtimeId }) => ({ runId, sessionId, runtimeId })); },
    forget,
    reset() {
      intents.clear(); flights.clear(); observedVersions.clear(); retryAfterFlight.clear();
      runtimeId = null; restored = false;
    },
  };
}
