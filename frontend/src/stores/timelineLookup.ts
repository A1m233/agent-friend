import type { ChatMessage } from "@/types/chat";
import { previousTimelineChange, recordTimelineChanges } from "./messageReplacements";

function rowKeys(row: ChatMessage): string[] {
  const keys = [`id:${row.id}`, `anchor:${row.id}`];
  if (row.previousEventId) keys.push(`after:${row.previousEventId}`);
  if (row.replyToUserMessageId) keys.push(`after:${row.replyToUserMessageId}`);
  if (row.inputDelivery) keys.push("pending");

  if (row.runId) keys.push(`run:${row.runId}`);
  if (row.role === "assistant" && row.runId) {
    keys.push(`assistant:${row.runId}`);
    if (!row.segmentClosed) {
      keys.push(`open:${row.runId}`);
      if (!row.assistantSegmentId && !row.blocks.length) keys.push(`empty:${row.runId}`);
    }
    if (row.assistantSegmentId) keys.push(`segment:${row.assistantSegmentId}`);
  }
  for (const block of row.blocks) {
    if (block.kind === "text" || block.kind === "image") keys.push(`anchor:${block.mid}`);
    if (block.kind === "tool") keys.push(`anchor:${block.toolCallId}`, `tool:${block.toolCallId}`);
  }
  return keys;
}

class Positions {
  // Event and segment identities are normally unique. Allocate a Set only for repeated keys.
  private readonly keys = new Map<string, number | Set<number>>();
  version: WeakRef<readonly ChatMessage[]>;

  constructor(rows: readonly ChatMessage[]) {
    this.version = new WeakRef(rows);
    rows.forEach((row, i) => this.add(row, i));
  }

  private add(row: ChatMessage, index: number) {
    for (const key of rowKeys(row)) {
      const found = this.keys.get(key);
      if (found === undefined) this.keys.set(key, index);
      else if (typeof found !== "number") found.add(index);
      else if (found !== index) this.keys.set(key, new Set([found, index]));
    }
  }

  advance(before: readonly ChatMessage[], after: readonly ChatMessage[], changed: number[]) {
    for (const i of changed) {
      for (const key of rowKeys(before[i])) {
        const found = this.keys.get(key);
        if (found === i) this.keys.delete(key);
        else if (found instanceof Set && found.delete(i) && found.size === 1) {
          this.keys.set(key, found.values().next().value!);
        }
      }
      this.add(after[i], i);
    }
    for (let i = before.length; i < after.length; i++) this.add(after[i], i);
    this.version = new WeakRef(after);
  }

  duplicates(key: string) { return this.keys.get(key) instanceof Set; }

  all(key: string): Iterable<number> {
    const found = this.keys.get(key);
    return typeof found === "number" ? [found] : found ?? empty;
  }

  first(key: string, except = -1, eligible?: (i: number) => boolean) {
    let found = Infinity;
    for (const i of this.all(key)) if (i !== except && i < found && (!eligible || eligible(i))) found = i;
    return Number.isFinite(found) ? found : -1;
  }

  last(key: string, eligible?: (i: number) => boolean) {
    let found = -1;
    for (const i of this.all(key)) if (i > found && (!eligible || eligible(i))) found = i;
    return found;
  }
}

const empty: ReadonlySet<number> = new Set();
const positions = new WeakMap<readonly ChatMessage[], Positions>();

export function timelineLookup(rows: readonly ChatMessage[]): Positions {
  const chain: { before: readonly ChatMessage[]; after: readonly ChatMessage[]; changed: number[] }[] = [];
  for (let current = rows; chain.length < 32;) {
    const cached = positions.get(current);
    if (cached?.version.deref() === current) {
      for (const { before, after, changed } of chain.reverse()) cached.advance(before, after, changed);
      positions.set(rows, cached);
      return cached;
    }
    const link = previousTimelineChange(current);
    if (!link) break;
    chain.push({ before: link.input, after: current, changed: link.changed });
    current = link.input;
  }
  const built = new Positions(rows);
  positions.set(rows, built);
  return built;
}

/** Copy the store's public array once only when an owned row actually changed. */
export function updateRunRows(input: ChatMessage[], run: string, update: (row: ChatMessage) => ChatMessage) {
  const changes: number[] = [];
  let output = input;
  for (const i of timelineLookup(input).all(`run:${run}`)) {
    const row = update(input[i]);
    if (row === input[i]) continue;
    if (output === input) output = input.slice();
    output[i] = row;
    changes.push(i);
  }
  return output === input ? input : recordTimelineChanges(input, output, changes);
}
