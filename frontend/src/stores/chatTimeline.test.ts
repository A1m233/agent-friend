import { describe, expect, it } from "vitest";
import type { ChatMessage } from "@/types/chat";
import type { SessionEvent } from "@/types/meta";
import type { PushEvent } from "@/types/push";
import { createTimelineLayout } from "@/pages/chat/components/turnLayout";
import { createTurnDisclosureProjection } from "@/pages/chat/components/turnDisclosure";
import { applyTimelineEvent, placeReceivedMessage } from "./chatTimeline";
import { projectSessionEvents } from "./sessionProjection";
import { createSessionHistoryPages } from "./sessionHistoryPages";

const run = "run";
const first = { assistant_segment_id: "s1", reply_to_user_message_id: "u1" };
const second = { assistant_segment_id: "s2", reply_to_user_message_id: "u2" };
function display(messages: ChatMessage[]) {
  return messages.map((m) => [m.id, m.blocks.map((b) => b.kind === "text"
    ? [b.mid, b.text] : b.kind === "tool" ? [b.toolCallId, b.result] : b.kind)]);
}
function history(type: string, uuid: string, payload: Record<string, unknown>, meta: Record<string, unknown> = {}): SessionEvent {
  return { type, uuid, ts: "2026-11-29T01:00:00Z", payload, meta: { run_id: run, ...meta } };
}

describe("steered conversation timeline", () => {
  it("keeps a closed reply's conflict local through late updates and history reload", () => {
    const conflict = { mode: "legacy", validation: "conflict" };
    const valid = { mode: "legacy", validation: "valid" };
    const stream: PushEvent[] = [
      { type: "input_received", message_id: "u1", text: "开始" },
      { type: "assistant_segment_started", ...first },
      { type: "text_delta", message_id: "t1", text: "先检查", phase: "commentary", ...first },
      { type: "input_received", message_id: "u2", text: "继续", previous_event_id: "t1" },
      { type: "assistant_segment_started", ...second },
      { type: "text_delta", message_id: "t2", text: "正在核对", phase: "commentary", ...second },
      { type: "text_delta", message_id: "t3", text: "核对完成", phase: "final_answer", ...second },
      { type: "assistant_phase", ...valid, ...second },
      { type: "assistant_phase", ...conflict, ...first },
    ];
    const live = stream.reduce((rows, event) => applyTimelineEvent(rows, run, event), [] as ChatMessage[]);
    const events = [
      history("user_input_received", "u1", { content: "开始" }),
      history("assistant_phase", "initial", { mode: "legacy", validation: "pending" }, first),
      history("assistant_message", "t1", { content: "先检查", phase: "commentary" }, first),
      history("user_input_received", "u2", { content: "继续" }, { previous_event_id: "t1" }),
      history("assistant_message", "t2", { content: "正在核对", phase: "commentary" }, second),
      history("assistant_message", "t3", { content: "核对完成", phase: "final_answer" }, second),
      history("assistant_phase", "p2", valid, second),
      history("assistant_phase", "p1", conflict, first),
      history("assistant_phase", "wrong", conflict, { ...second, reply_to_user_message_id: "u1" }),
      history("run_terminal", "end", { status: "completed" }),
    ];
    const restored = projectSessionEvents(events);
    expect(display(live)).toEqual(display(restored));
    for (const rows of [live, restored]) {
      expect(rows[1]).toMatchObject({ segmentClosed: true, assistantPhase: conflict });
      expect(rows[3].assistantPhase).toEqual(valid);
    }
    const project = createTurnDisclosureProjection()(createTimelineLayout()(restored), {}, true, {});
    expect(project(1)?.sections.every(section => !section.execution)).toBe(true);
    expect(project(3)?.policy.processTextIds).toEqual(["t2"]);
    expect(project(1)?.turn).toBe(project(3)?.turn);
    expect(project(3)?.turn).toMatchObject({ headerId: "s1", collapse: true });

    const legacy = projectSessionEvents([
      ...events.filter(event => event.type !== "assistant_phase"),
      history("assistant_phase", "run-status", conflict),
    ]);
    expect(legacy[1].assistantPhase).toBeUndefined();
    expect(legacy[3].assistantPhase).toEqual(conflict);
  });

  it("rehydrates the same segments and attaches a late tool result to its originating page", () => {
    const stream: PushEvent[] = [
      { type: "input_received", message_id: "u1", previous_event_id: null, text: "开始" },
      { type: "assistant_segment_started", ...first },
      { type: "text_delta", message_id: "t1", text: "已经开始", ...first },
      { type: "tool_call_request", event_tool_call_id: "c", tool_name: "check", ...first },
      { type: "input_received", message_id: "u2", previous_event_id: "c", text: "改一下" },
      { type: "tool_call_result", event_tool_call_id: "c", text: "完成", ...first },
      { type: "assistant_segment_started", ...second },
      { type: "text_delta", message_id: "t2", text: "按新方向继续", ...second },
    ];
    const projected = stream.reduce((messages, event) => applyTimelineEvent(messages, run, event), [] as ChatMessage[]);
    const prior = [
      history("user_input_received", "u1", { content: "开始" }, { previous_event_id: null }),
      history("assistant_message", "t1", { content: "已经开始", partial: true, interruption_reason: "sampling_preempted" }, first),
      history("tool_call_request", "call", { event_tool_call_id: "c", tool_name: "check" }, first),
    ];
    const recent = [
      history("user_message", "u2", { content: "改一下" }, { previous_event_id: "c" }),
      history("tool_call_result", "result", { event_tool_call_id: "c", content: "完成" }, first),
      history("assistant_message", "t2", { content: "按新方向继续" }, second),
      history("run_terminal", "end", { status: "failed" }),
    ];
    const pages = createSessionHistoryPages();
    const base = { session_id: "session", title: "", persona: "", history_epoch: "epoch", revision: 1 };
    pages.accept({ ...base, active_events: recent, history_cursor: "u2" });
    const merged = pages.accept({ ...base, active_events: prior, history_cursor: null }, true);
    const restored = projectSessionEvents(merged.active_events!);
    expect(display(restored)).toEqual(display(projected));
    expect(restored.map((m) => m.id)).toEqual(["u1", "s1", "u2", "s2"]);
    expect(restored[1]).toMatchObject({ segmentClosed: true, status: "complete" });
    expect(restored[3]).toMatchObject({ status: "error", runOutcome: "failed" });
    const replayed = applyTimelineEvent(restored, run, stream[2]);
    expect(display(replayed)).toEqual(display(restored));
  });

  it("inserts a remote message ahead of local speculative input and reconciles duplicate confirmations", () => {
    const row = (id: string, previousEventId?: string): ChatMessage => ({
      id, role: "user", runId: run, previousEventId, createdAt: "now",
      blocks: [], status: "complete",
    });
    const local = { ...row("local"), inputDelivery: "submitting" as const };
    const remote = row("remote", "first");
    let rows = placeReceivedMessage([row("first"), local], remote);
    rows = placeReceivedMessage(rows, row("local", "remote"));
    rows = placeReceivedMessage(rows, remote);
    expect(rows.map((m) => m.id)).toEqual(["first", "remote", "local"]);
  });
  it("shows a terminal input as unprocessed only with authoritative per-message evidence", () => {
    const rows = projectSessionEvents([
      history("user_message", "legacy", { content: "旧消息" }),
      history("user_message", "applied", { content: "已纳入" }, { input_status: "applied" }),
      history("user_message", "received", { content: "仅接收" }, { input_status: "received" }),
      history("run_terminal", "terminal", { status: "interrupted" }),
    ]);
    expect(rows.filter((m) => m.unprocessedAtEnd).map((m) => m.id)).toEqual(["received"]);
  });
});
