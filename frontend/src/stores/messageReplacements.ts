import type { ChatMessage } from "@/types/chat";

// A push batch can create several arrays before React sees the last one.
// This evidence covers only substitutions and appends in the same order.
const previous = new WeakMap<readonly ChatMessage[], { input: WeakRef<readonly ChatMessage[]>; changed: number[] }>();

export function recordTimelineChanges(input: readonly ChatMessage[], next: ChatMessage[], changed: number[]) {
  previous.set(next, { input: new WeakRef(input), changed });
  return next;
}

export function previousTimelineChange(rows: readonly ChatMessage[]) {
  const link = previous.get(rows);
  const input = link?.input.deref();
  return link && input ? { input, changed: link.changed } : undefined;
}

export function replaceTimelineRow(input: ChatMessage[], index: number, row: ChatMessage) {
  if (input[index] === row) return input;
  const next = input.slice();
  next[index] = row;
  return recordTimelineChanges(input, next, [index]);
}

export function appendTimelineRow(input: ChatMessage[], row: ChatMessage) {
  return recordTimelineChanges(input, [...input, row], []);
}

export function timelineChanges(input: readonly ChatMessage[], next: readonly ChatMessage[]): Set<number> | undefined {
  const indices = new Set<number>();
  for (let remaining = 32; next !== input; remaining--) {
    if (!remaining) return undefined;
    const link = previous.get(next);
    const parent = link?.input.deref();
    if (!link || !parent) return undefined;
    for (const i of link.changed) if (i < input.length) indices.add(i);
    next = parent;
  }
  return indices;
}

export function changedTimelineRows(input: ChatMessage[], next: ChatMessage[]) {
  return input.length === next.length ? timelineChanges(input, next) : undefined;
}
