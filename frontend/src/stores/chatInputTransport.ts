import { chatInputsApi, runsApi, type ChatInput, type InputReceipt } from "@/services";
import type { RunSnapshot } from "@/types/run";
import type { PushEvent } from "@/types/push";

function httpStatus(error: unknown): number | undefined {
  return error && typeof error === "object" && "status" in error && typeof error.status === "number"
    ? error.status : undefined;
}

export function inputRefused(error: unknown): boolean {
  const status = httpStatus(error);
  return status !== undefined && status >= 400 && status < 500 && status !== 408 && status !== 429;
}

export function lookupInputReceipt(input: ChatInput): Promise<InputReceipt> {
  return input.inputTarget ? chatInputsApi.targetedReceipt(input) : chatInputsApi.get(input.threadId, input.messageId);
}

/** A lost response cannot decide whether the writer already fsynced the input. */
export async function submitWithReceipt(input: ChatInput, lookupFirst = false, confirmed?: () => InputReceipt | undefined): Promise<InputReceipt> {
  if (!lookupFirst) {
    try { return await chatInputsApi.submit(input); }
    catch (error) {
      const pushed = confirmed?.();
      if (pushed) return pushed;
      if (inputRefused(error)) throw error;
    }
  }
  try { return await lookupInputReceipt(input); }
  catch (error) {
    const pushed = confirmed?.();
    if (pushed) return pushed;
    if (input.inputTarget && httpStatus(error) === 409) throw error;
    // A missing new journal may already have been received and then deleted.
    if (input.inputTarget?.kind === "new") throw new Error("receipt_unknown", { cause: error });
    if (httpStatus(error) !== 404) throw new Error("receipt_unknown", { cause: error });
  }
  return chatInputsApi.submit(input);
}

/** Browser clients lack the native push subscriber. Keep one journal reader per server run. */
export function createWebRunObserver(options: {
  snapshot: (run: RunSnapshot) => void;
  events: (sessionId: string, runId: string, events: PushEvent[]) => void;
  gap: (sessionId: string) => Promise<void>;
  runtimeId: () => string | null;
}) {
  const readers = new Map<string, AbortController>();
  const cursors = new Map<string, { owner: string; after: number }>();
  const clear = () => {
    for (const controller of readers.values()) controller.abort();
    readers.clear();
    cursors.clear();
  };
  if (typeof window !== "undefined") window.addEventListener("pagehide", clear);
  return {
    clear,
    start(sessionId: string, runId: string) {
      if (readers.has(runId)) return;
      const controller = new AbortController();
      readers.set(runId, controller);
      void (async () => {
        let cursor = cursors.get(runId)?.after ?? 0;
        let owner: string | null = cursors.get(runId)?.owner ?? null;
        let errors = 0;
        while (!controller.signal.aborted) {
          try {
            // Read the state first so a terminal snapshot cannot race past a last journal entry.
            const snapshot = await runsApi.get(runId);
            if (controller.signal.aborted || snapshot.session_id !== sessionId || snapshot.run_id !== runId) break;
            const journal = await runsApi.events(runId, cursor);
            if (controller.signal.aborted || journal.session_id !== sessionId || journal.run_id !== runId) break;
            const runtime = journal.runtime_instance_id;
            if ((owner && owner !== runtime) || (options.runtimeId() && options.runtimeId() !== runtime)
              || (snapshot.runtime_instance_id && snapshot.runtime_instance_id !== runtime)) break;
            owner = runtime;
            if (journal.gap_before_requested_seq) {
              await options.gap(sessionId);
            } else {
              const records = journal.events.filter((entry) => entry.event_seq > cursor);
              if (records.length) options.events(sessionId, runId, records.map((entry) => entry.event));
            }
            cursor = Math.max(cursor, ...journal.events.map((entry) => entry.event_seq));
            cursors.set(runId, { owner: runtime, after: cursor });
            options.snapshot(snapshot);
            errors = 0;
            if (snapshot.status === "terminal") {
              cursors.delete(runId);
              break;
            }
          } catch (error) {
            if (httpStatus(error) === 404 || ++errors >= 5) break;
          }
          await new Promise<void>((resolve) => setTimeout(resolve, 250 * Math.max(1, errors)));
        }
      })().finally(() => { if (readers.get(runId) === controller) readers.delete(runId); });
    },
  };
}
