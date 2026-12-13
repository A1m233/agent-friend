import type { ChatMessage } from "@/types/chat";
import type { SessionDetail, SessionEvent } from "@/types/meta";
import { projectSessionEvents } from "./sessionProjection";

// The public store still exposes a flat immutable array. Only complete,
// independently projected pages are eligible for reuse by the virtual timeline.
const layouts = new WeakMap<ChatMessage[], readonly ChatMessage[][]>();
export function historyRowPages(rows: ChatMessage[]) { return layouts.get(rows); }

function keys(event: SessionEvent, out: Set<string>) {
  const p = event.payload, m = event.meta;
  // Includes identities read by late metadata, placeholders and cross-page tool results.
  for (const id of [m?.run_id, p?.run_id, p?.source_run_id, m?.assistant_segment_id,
    p?.event_tool_call_id, p?.tool_call_id, p?.occurrence_id, event.uuid]) {
    if (typeof id === "string" && id) out.add(id);
  }
  if (event.type === "run_error" && !m?.run_id && !p?.run_id) out.add(`legacy:${event.uuid}`);
}

function startsWithInput(events: SessionEvent[]) {
  // run facts are applied after body projection. A user input resets the open
  // assistant and the skip/reminder flags carried by older-format histories.
  for (const event of events) {
    if (["run_started", "run_terminal", "assistant_phase", "session_meta"].includes(event.type)) continue;
    return event.type === "user_message" || event.type === "user_input_received";
  }
  return false;
}

interface Page { events: SessionEvent[]; rows: ChatMessage[]; startsWithInput: boolean }

export class HistoryRowProjection {
  private readonly pages: Page[] = []; // newest first
  private readonly owners = new Map<string, number>();
  private current: ChatMessage[] = [];

  constructor(private readonly detail: Pick<SessionDetail, "read_only" | "recovery">, events: SessionEvent[]) {
    this.prepend(events);
  }

  get rows() { return this.current; }

  prepend(older: SessionEvent[]) {
    if (!older.length) return;
    let end = this.pages.length;
    const incoming = new Set<string>();
    for (const event of older) keys(event, incoming);
    for (const id of incoming) end = Math.min(end, this.owners.get(id) ?? end);
    while (end > 0 && !this.pages[end - 1].startsWithInput) end--;
    // Include the whole overlapping seam. Every retained newer page already
    // has disjoint run/segment/tool identities and its own input boundary.
    const overlap = this.pages.splice(end).reverse();
    const events = overlap.length ? older.concat(...overlap.map(page => page.events)) : older;
    const visible = this.detail.read_only ? events.map(event => event.type === "system_trigger"
      ? { ...event, payload: { ...event.payload, presentation: "conversation" } } : event) : events;
    const rows = projectSessionEvents(visible).map(message => ({
      ...message, canContinue: message.role === "assistant" && !message.segmentClosed && !this.detail.read_only
        && Boolean(this.detail.recovery && message.runId === this.detail.recovery.sourceRunId),
    }));
    if (overlap.length) for (const page of overlap) for (const event of page.events) keys(event, incoming);
    for (const id of incoming) this.owners.set(id, end);
    this.pages.push({ events, rows, startsWithInput: startsWithInput(events) });
    const pieces = this.pages.map(page => page.rows).reverse();
    this.current = pieces.length === 1 ? pieces[0] : pieces.flat();
    layouts.set(this.current, pieces);
  }
}
