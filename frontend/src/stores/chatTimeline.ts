import type { ChatMessage } from "@/types/chat";
import type { PushEvent } from "@/types/push";
import { applyPushConversationEvent } from "./conversationReducer";
import { attachmentsOf, referencesOf } from "./sessionProjection";
import { appendTimelineRow, recordTimelineChanges, replaceTimelineRow } from "./messageReplacements";
import { timelineLookup } from "./timelineLookup";



export function placeReceivedMessage(messages: readonly ChatMessage[], message: ChatMessage): ChatMessage[] {
  const lookup = timelineLookup(messages);
  const idKey = `id:${message.id}`;
  const oldIndex = lookup.first(idKey);
  if (lookup.duplicates(idKey)) return placeReceivedMessage(messages.filter((row, i) =>
    row.id !== message.id || i === oldIndex), message);
  const filtered = (i: number) => oldIndex >= 0 && i > oldIndex ? i - 1 : i;
  const after = message.previousEventId ? filtered(lookup.first(`anchor:${message.previousEventId}`, oldIndex)) : -1;
  const successor = filtered(lookup.first(`after:${message.id}`, oldIndex));
  const pending = filtered(lookup.first("pending", oldIndex));
  const position = after >= 0 ? after + 1 : successor >= 0 ? successor
    : oldIndex >= 0 ? oldIndex : pending >= 0 ? pending : messages.length;
  const rows = messages.slice();
  if (oldIndex === position) rows[position] = message;
  else {
    if (oldIndex >= 0) rows.splice(oldIndex, 1);
    rows.splice(position, 0, message);
  }
  const changed = oldIndex < 0 ? [] : [position];
  if (message.runId) for (const before of lookup.all(`open:${message.runId}`)) {
    if (before === oldIndex) continue;
    const i = filtered(before);
    if (i >= position) continue;
    const m = messages[before];
    rows[i] = { ...m, segmentClosed: true, status: m.status === "streaming" ? "complete" : m.status };
    changed.push(i);
  }
  return position === oldIndex || (oldIndex < 0 && position === messages.length)
    ? recordTimelineChanges(messages, rows, changed) : rows;
}



export function applyTimelineEvent(messages: ChatMessage[], runId: string, event: PushEvent): ChatMessage[] {
  if (event.type === "input_received") {
    if (typeof event.message_id !== "string") return messages;
    const id = event.message_id;
    const previous = messages[timelineLookup(messages).first(`id:${id}`)];
    const text = event.text;
    return placeReceivedMessage(messages, {
      ...previous, id, role: "user", runId, inputDelivery: undefined, submissionRunId: undefined, inputStatus: previous?.inputStatus ?? "received",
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
    const changed = new Set<number>();
    const lookup = timelineLookup(messages);
    for (const id of ids) if (typeof id === "string") {
      for (const i of lookup.all(`id:${id}`)) {
        if (messages[i].role === "user" && messages[i].runId === runId) changed.add(i);
      }
    }
    if (!changed.size) return messages;
    const next = messages.slice();
    for (const i of changed) next[i] = { ...messages[i], inputStatus: "applied", unprocessedAtEnd: undefined };
    return recordTimelineChanges(messages, next, [...changed]);
  }
  const segment = typeof event.assistant_segment_id === "string" ? event.assistant_segment_id : undefined;
  const replyTo = typeof event.reply_to_user_message_id === "string" ? event.reply_to_user_message_id : undefined;
  const callId = event.event_tool_call_id ?? event.tool_call_id;
  const lookup = () => timelineLookup(messages);
  let index = event.type === "tool_call_result" && typeof callId === "string"
    ? lookup().first(`tool:${callId}`, -1, i => messages[i].runId === runId) : -1;
  if (index < 0) {
    const last = messages.at(-1);
    index = last?.role === "assistant" && last.runId === runId && (!segment || last.assistantSegmentId === segment)
      ? messages.length - 1 : segment ? lookup().last(`segment:${segment}`, i => messages[i].runId === runId)
      : lookup().last(`assistant:${runId}`);
  }
  let assigned: ChatMessage | undefined;
  if (index < 0 && segment) {
    // A run may publish its initial model status before the first visible item.
    // The first attributed segment takes over that otherwise empty status row.
    index = lookup().first(`empty:${runId}`);
    if (index >= 0) assigned = { ...messages[index], id: segment, assistantSegmentId: segment, replyToUserMessageId: replyTo };
  }
  const old = assigned ?? messages[index];
  if (event.type === "text_delta" && typeof event.message_id === "string"
    && old?.blocks.some((b) => b.kind === "text" && b.mid === event.message_id && b.durable)) return messages;
  const message: ChatMessage = old ?? {
    id: segment ?? `proactive:${runId}`, assistantSegmentId: segment, role: "assistant", runId,
    replyToUserMessageId: replyTo, createdAt: new Date().toISOString(), blocks: [], status: "streaming",
  };
  const updated = event.type === "assistant_segment_started" ? message
    : applyPushConversationEvent(message, event, runId);
  if (index >= 0) return replaceTimelineRow(messages, index,
    old.segmentClosed && updated !== old ? { ...updated, status: old.status } : updated);
  const parent = replyTo ? lookup().first(`id:${replyTo}`) : -1;
  let insert = -1;
  if (parent >= 0) for (let i = parent + 1; i < messages.length; i++) {
    if (messages[i].role === "user") { insert = i; break; }
  }
  if (insert < 0) insert = lookup().first("pending");
  if (insert < 0) return appendTimelineRow(messages, updated);
  const rows = messages.slice();
  rows.splice(insert, 0, updated);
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
