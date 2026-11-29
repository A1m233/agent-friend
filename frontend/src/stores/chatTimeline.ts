import type { ChatMessage } from "@/types/chat";
import type { PushEvent } from "@/types/push";
import { applyPushConversationEvent } from "./conversationReducer";
import { attachmentsOf, referencesOf } from "./sessionProjection";

function matchesAnchor(message: ChatMessage, anchor: string): boolean {
  return message.id === anchor || message.blocks.some((block) => (
    (block.kind === "text" || block.kind === "image") ? block.mid === anchor
      : block.kind === "tool" && block.toolCallId === anchor
  ));
}

export function placeReceivedMessage(messages: readonly ChatMessage[], message: ChatMessage): ChatMessage[] {
  const oldIndex = messages.findIndex((item) => item.id === message.id);
  const rows = messages.filter((item) => item.id !== message.id);
  const anchor = message.previousEventId;
  let after = anchor ? rows.findIndex((item) => matchesAnchor(item, anchor)) : -1;
  // The predecessor may be a journal-only fact. The first speculative row is
  // the boundary between confirmed history and local inputs in send order.
  const successor = rows.findIndex((item) => item.previousEventId === message.id
    || item.replyToUserMessageId === message.id);
  const pending = rows.findIndex((item) => item.inputDelivery);
  if (after === -1 && successor < 0 && oldIndex >= 0) after = oldIndex - 1;
  const position = after >= 0 ? after + 1 : successor >= 0 ? successor
    : oldIndex >= 0 ? Math.min(oldIndex, rows.length) : pending >= 0 ? pending : rows.length;
  rows.splice(position, 0, message);
  // A delivered user message seals already published text, independent of a
  // tool still running in that segment. Its eventual result updates that tool.
  if (message.runId) for (let i = 0; i < position; i++) {
    const m = rows[i];
    if (m.role === "assistant" && m.runId === message.runId && !m.segmentClosed) {
      rows[i] = { ...m, segmentClosed: true, status: m.status === "streaming" ? "complete" : m.status };
    }
  }
  return rows;
}

export function applyTimelineEvent(messages: ChatMessage[], runId: string, event: PushEvent): ChatMessage[] {
  if (event.type === "input_received") {
    if (typeof event.message_id !== "string") return messages;
    const id = event.message_id;
    const previous = messages.find((item) => item.id === id);
    const text = event.text;
    return placeReceivedMessage(messages, {
      ...previous, id, role: "user", runId, inputDelivery: undefined, inputStatus: previous?.inputStatus ?? "received",
      previousEventId: typeof event.previous_event_id === "string" ? event.previous_event_id : null,
      createdAt: typeof event.ts === "string" ? event.ts : previous?.createdAt ?? new Date().toISOString(),
      blocks: typeof text === "string" ? (text ? [{ kind: "text", mid: id, text }] : []) : previous?.blocks ?? [],
      attachments: event.attachments ? attachmentsOf(event.attachments) : previous?.attachments,
      references: event.references ? referencesOf(event.references) : previous?.references,
      status: "complete",
    });
  }
  if (event.type === "input_applied") {
    const ids = Array.isArray(event.message_ids) ? new Set(event.message_ids) : new Set();
    return messages.map((m) => m.role === "user" && m.runId === runId && ids.has(m.id)
      ? { ...m, inputStatus: "applied", unprocessedAtEnd: undefined } : m);
  }
  const segment = typeof event.assistant_segment_id === "string" ? event.assistant_segment_id : undefined;
  const replyTo = typeof event.reply_to_user_message_id === "string" ? event.reply_to_user_message_id : undefined;
  const callId = event.event_tool_call_id ?? event.tool_call_id;
  let index = event.type === "tool_call_result" && typeof callId === "string"
    ? messages.findIndex((m) => m.runId === runId
      && m.blocks.some((b) => b.kind === "tool" && b.toolCallId === callId)) : -1;
  if (index < 0) {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role === "assistant" && messages[i].runId === runId
          && (!segment || messages[i].assistantSegmentId === segment)) { index = i; break; }
    }
  }
  const rows = messages.slice();
  if (index < 0 && segment) {
    // A run may publish its initial model status before the first visible item.
    // The first attributed segment takes over that otherwise empty status row.
    index = rows.findIndex((m) => m.role === "assistant" && m.runId === runId
      && !m.assistantSegmentId && !m.segmentClosed && !m.blocks.length);
    if (index >= 0) rows[index] = { ...rows[index], id: segment, assistantSegmentId: segment, replyToUserMessageId: replyTo };
  }
  const old = rows[index];
  if (event.type === "text_delta" && typeof event.message_id === "string"
    && old?.blocks.some((b) => b.kind === "text" && b.mid === event.message_id && b.durable)) return messages;
  const message: ChatMessage = old ?? {
    id: segment ?? `proactive:${runId}`, assistantSegmentId: segment, role: "assistant", runId,
    replyToUserMessageId: replyTo, createdAt: new Date().toISOString(), blocks: [], status: "streaming",
  };
  const updated = event.type === "assistant_segment_started" ? message
    : applyPushConversationEvent(message, event, runId);
  if (updated === old) return old !== messages[index] ? rows : messages;
  if (index >= 0) rows[index] = old.segmentClosed ? { ...updated, status: old.status } : updated;
  else {
    const parent = replyTo ? rows.findIndex((m) => m.id === replyTo) : -1;
    let insert = parent < 0 ? -1 : rows.findIndex((m, i) => i > parent && m.role === "user");
    if (insert < 0) insert = rows.findIndex((m) => Boolean(m.inputDelivery));
    if (insert < 0) insert = rows.length;
    rows.splice(insert, 0, updated);
  }
  return rows;
}

/** A bounded history read contains sealed items; an active sampler may still have
 * visible text or tool progress that has not entered that history page yet. */
export function retainLiveSegments(history: ChatMessage[], live: readonly ChatMessage[], runIds: Set<string>): ChatMessage[] {
  let merged = history.slice();
  for (const row of live) {
    if (!row.runId || !runIds.has(row.runId)) continue;
    if (row.role === "user") {
      if (!merged.some((m) => m.id === row.id)) merged = placeReceivedMessage(merged, row);
      continue;
    }
    if (!row.assistantSegmentId) continue;
    const at = merged.findIndex((m) => m.assistantSegmentId === row.assistantSegmentId);
    if (at < 0) {
      const parent = merged.findIndex((m) => m.id === row.replyToUserMessageId);
      if (parent < 0) continue;
      const next = merged.findIndex((m, i) => i > parent && m.role === "user");
      merged.splice(next < 0 ? merged.length : next, 0, row);
    } else {
      const durable = merged[at];
      const key = (b: ChatMessage["blocks"][number]) => b.kind === "text" || b.kind === "image" ? b.mid
        : b.kind === "tool" ? b.toolCallId : b.kind === "compaction" ? b.activityId : undefined;
      const committed = new Map(durable.blocks.map((b) => [key(b), b]));
      const liveKeys = new Set(row.blocks.map(key));
      const blocks = row.blocks.map((b) => {
        const saved = committed.get(key(b));
        return b.kind === "tool" && b.status !== "running" ? b : saved ?? b;
      });
      merged[at] = { ...durable, ...row, blocks: [...durable.blocks.filter((b) => !liveKeys.has(key(b))), ...blocks] };
    }
  }
  return merged;
}
