import type { ChatMessage, ContextRecoveryMode, RunRecoveryAction } from "@/types/chat";

const RECOVERY_ACTIONS = new Set<RunRecoveryAction>([
  "compact_then_resume", "retry", "adjust_input", "adjust_configuration", "wait",
]);

/** Decode optional protocol details without inferring actions from user-facing prose. */
export function parseRunErrorRecovery(
  value: unknown,
  casing: "camel" | "snake",
): Pick<ChatMessage, "errorReason" | "recoveryAction"> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return { errorReason: undefined, recoveryAction: undefined };
  }
  const record = value as Record<string, unknown>;
  const action = record[casing === "camel" ? "recoveryAction" : "recovery_action"];
  return {
    errorReason: typeof record.reason === "string" && record.reason ? record.reason : undefined,
    recoveryAction: typeof action === "string" && RECOVERY_ACTIONS.has(action as RunRecoveryAction)
      ? action as RunRecoveryAction : undefined,
  };
}

/** Select how an already eligible task continues; never grant canContinue here. */
export function continuationRecoveryMode(message: ChatMessage): ContextRecoveryMode {
  if (message.canContinue !== true) return "automatic";
  return message.recoveryAction === "compact_then_resume"
    || (message.recoveryAction === undefined && message.errorCode === "context_compaction_unavailable")
    ? "compact_then_resume" : "automatic";
}

/** Display grouping only. Stores keep each run separate for event routing/fencing. */
export interface RecoveryDisplayGroup {
  firstRunId: string;
  priorSeconds: number | null;
}

export interface RecoveryRowLayout {
  positions: number[];
  continuations: Map<number, (row: ChatMessage) => ChatMessage>;
}

export function groupRecoveryMessages(
  input: ChatMessage[], combined = new Map<string, RecoveryDisplayGroup>(), layout?: RecoveryRowLayout,
): ChatMessage[] {
  const output: ChatMessage[] = [];
  const sources = new Map<string, string>();
  for (const row of input) {
    if (row.role === "assistant" && row.runId && row.sourceRunId) sources.set(row.runId, row.sourceRunId);
  }
  for (const [index, message] of input.entries()) {
    const previous = output.at(-1);
    const sourceRunId = message.runId ? sources.get(message.runId) : undefined;
    if (message.role !== "assistant" || previous?.role !== "assistant"
      || !sourceRunId || previous.runId !== sourceRunId || message.runId === sourceRunId) {
      output.push(message);
      layout?.positions.push(index);
      continue;
    }
    const start = Date.parse(previous.runStartedAt ?? "");
    const end = Date.parse(previous.runFinishedAt ?? "");
    const previousGroup = combined.get(sourceRunId);
    const prior = previousGroup ? previousGroup.priorSeconds : previous.priorExecutionSeconds;
    const duration = prior === null || !Number.isFinite(start) || !Number.isFinite(end) || end < start
      ? null : (prior ?? 0) + (end - start) / 1000;
    if (message.runId) combined.set(message.runId, {
      firstRunId: previousGroup?.firstRunId ?? sourceRunId, priorSeconds: duration,
    });
    const rootRunId = previous.rootRunId ?? previous.runId;
    const prefix = previous.blocks.filter(block => block.kind !== "text" || !block.partial);
    const extend = (row: ChatMessage): ChatMessage => ({
      ...row, rootRunId, blocks: [...prefix, ...row.blocks], priorExecutionSeconds: duration,
    });
    output[output.length - 1] = extend(message);
    if (layout) {
      // The predecessor ceases to be a display row. A late change to it rebuilds
      // this seam. Further streaming in the retained row reuses its prefix.
      layout.continuations.delete(layout.positions[output.length - 1]);
      layout.positions[output.length - 1] = index;
      layout.continuations.set(index, extend);
    }
  }
  return output;
}
