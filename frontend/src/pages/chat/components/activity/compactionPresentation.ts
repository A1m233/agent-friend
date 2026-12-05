import { isActiveRunMessage } from "@/stores/runPresentation";
import type { ChatMessage } from "@/types/chat";

/** Keep durable compaction facts in the store, but show only ongoing activity. */
export function hideCompletedCompactions(
  messages: ChatMessage[],
  activeRunId?: string,
): ChatMessage[] {
  return messages.flatMap((message) => {
    if (message.role !== "assistant") return [message];
    const blocks = message.blocks.filter((block) => block.kind !== "compaction" || block.status === "running");
    if (blocks.length === message.blocks.length) return [message];

    // Drop rows made empty by this projection, keeping live progress and terminal
    // feedback (including cancellation), attachments and recovery controls.
    if (!blocks.length && !message.attachments?.length && !message.error && !message.canContinue
      && message.status === "complete" && (!message.runOutcome || message.runOutcome === "completed")
      && !isActiveRunMessage(message, activeRunId)) return [];

    return [{ ...message, blocks }];
  });
}
