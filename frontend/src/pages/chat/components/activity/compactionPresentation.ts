import { isActiveRunMessage } from "@/stores/runPresentation";
import type { ChatMessage } from "@/types/chat";

/** Keep durable compaction facts in the store, but show only ongoing activity. */
export function hideCompletedCompactions(
  messages: ChatMessage[],
  activeRunId?: string,
): ChatMessage[] {
  return messages.flatMap((message) => visibleCompactionRow(message, activeRunId) ?? []);
}

const cached = new WeakMap<ChatMessage, { idle: ChatMessage | null; active: ChatMessage }>();

function compactionRows(message: ChatMessage) {
  let hit = cached.get(message);
  if (hit) return hit;
  hit = { idle: message, active: message };
  if (message.role === "assistant" && message.blocks.some(block => block.kind === "compaction" && block.status !== "running")) {
    const blocks = message.blocks.filter(block => block.kind !== "compaction" || block.status === "running");
    const shown = { ...message, blocks };
    const empty = !blocks.length && !message.attachments?.length && !message.error && !message.canContinue
      && message.status === "complete" && (!message.runOutcome || message.runOutcome === "completed");
    hit = { idle: empty ? null : shown, active: shown };
  }
  cached.set(message, hit);
  return hit;
}

export function visibleCompactionRow(message: ChatMessage, activeRunId?: string) {
  const rows = compactionRows(message);
  return isActiveRunMessage(message, activeRunId) ? rows.active : rows.idle;
}

export function visibilityDependsOnRun(message: ChatMessage) {
  return message.runId && !message.segmentClosed && !compactionRows(message).idle ? message.runId : undefined;
}
