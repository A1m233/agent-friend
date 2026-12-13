import { describe, expect, it } from "vitest";
import type { SessionDetail, SessionEvent } from "@/types/meta";
import { createSessionHistoryPages } from "./sessionHistoryPages";
import { historyRowPages } from "./historyRowPages";
import { projectSessionEvents } from "./sessionProjection";

function event(type: string, id: string, run: string, p = {}, meta = {}): SessionEvent {
  return { type, uuid: id, ts: "2026-12-01T00:00:00Z", payload: p, meta: { run_id: run, ...meta } };
}
function turn(run: string) {
  return [
    event("run_started", run + "s", run), event("user_input_received", run + "u", run, { content: run + " input" }),
    event("assistant_message", run + "a", run, { content: run + " answer" }, { assistant_segment_id: run + "segment" }),
    event("run_terminal", run + "t", run, { status: "completed" }),
  ];
}
const base = { session_id: "test", history_epoch: "epoch", history_cursor: "next", revision: 1 };
function detail(events: SessionEvent[]): SessionDetail { return { ...base, active_events: events }; }

describe("independent history pages", () => {
  it("replays the affected seam and keeps independent newer rows for late results and continued runs", () => {
    const pages = createSessionHistoryPages();
    const recent = turn("new");
    const initial = pages.rows(pages.accept(detail(recent)));
    const shared = [event("user_input_received", "followup", "middle"),
      event("tool_call_result", "done", "middle", { event_tool_call_id: "tool", content: "result" }),
      event("assistant_message", "response", "middle", { content: "body" }, { assistant_segment_id: "m2" })];
    pages.rows(pages.accept(detail(shared), true));
    const old = [event("user_input_received", "user", "old"),
      event("tool_call_request", "call", "old", { event_tool_call_id: "tool", tool_name: "test" }),
      event("run_started", "resume", "middle", { source_run_id: "old" })];
    const merged = pages.rows(pages.accept(detail(old), true));
    expect(merged).toEqual(projectSessionEvents([...old, ...shared, ...recent]).map(m => ({ ...m, canContinue: false })));
    expect(merged.at(-1)).toBe(initial.at(-1));
    expect(historyRowPages(merged)).toHaveLength(2);
  });

  it.each([10, 1000])("prepends one page without traversing %s old turns", count => {
    let reads = 0;
    const old = Array.from({ length: count }, (_, i) => turn("r" + i).map(ev => new Proxy(ev, {
      get(target, key, self) { reads++; return Reflect.get(target, key, self); },
    }))).flat();
    const pages = createSessionHistoryPages();
    const recent = pages.accept(detail(old));
    const visible = pages.rows(recent);
    reads = 0;
    const incoming = turn("earlier");
    expect(pages.hasNew(recent, incoming)).toBe(true);
    const merged = pages.accept(detail(incoming), true);
    expect(pages.accept(merged)).toBe(merged);
    const result = pages.rows(merged);
    expect(result.at(-1)).toBe(visible.at(-1));
    expect(result[2]).toBe(visible[0]);
    expect(reads).toBe(0);
  });

  it("rechecks the whole seam if a legacy trigger precedes an assistant without an input boundary", () => {
    const pages = createSessionHistoryPages();
    const tail = [{ type: "assistant_message", uuid: "a", ts: "t", payload: { content: "hidden" } }];
    const recent = pages.accept(detail(tail));
    expect(pages.rows(recent)).toHaveLength(1);
    const start = [{ type: "system_trigger", uuid: "s", ts: "t", payload: { output_visibility: "user" } }];
    const merged = pages.accept(detail(start), true);
    expect(pages.rows(merged)).toEqual([]);
  });
});
