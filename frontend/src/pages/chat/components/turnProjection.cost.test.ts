import { describe, expect, it } from "vitest";
import type { ChatMessage } from "@/types/chat";
import { appendTimelineRow, replaceTimelineRow } from "@/stores/messageReplacements";
import { applyTimelineEvent } from "@/stores/chatTimeline";
import { createSocialAuthProjection } from "./activity/primaryActivity";
import { createTimelineLayout } from "./turnLayout";
import { createTurnDisclosureProjection } from "./turnDisclosure";

function message(i: number, runId = `run-${i}`): ChatMessage {
  return { id: `reply-${i}`, runId, role: "assistant", status: "streaming",
    createdAt: "2026-12-01", blocks: [{ kind: "text", mid: `text-${i}`, text: "a" }] };
}

describe("timeline projection growth", () => {
  it.each([false, true])("reuses an immutable prefix during a streamed edit (one turn=%s)", sameRun => {
    for (const size of [10, 1000]) {
      let reads = 0;
      const rows = Array.from({ length: size }, (_, i) => new Proxy(message(i, sameRun ? "same" : undefined), {
        get(target, key, receiver) { reads++; return Reflect.get(target, key, receiver); },
      }));
      const prepare = createTimelineLayout(), project = createTurnDisclosureProjection(), auth = createSocialAuthProjection();
      const a = prepare(rows), first = project(a, {}, true, {}), oldHead = first(0);
      const oldTail = first(size - 1);
      const authBefore = auth(rows);
      const next = replaceTimelineRow(rows, size - 1, { ...rows[size - 1], blocks: [{ kind: "text", mid: "new", text: "updated" }] });
      reads = 0;
      const b = prepare(next), projected = project(b, {}, true, {});
      expect(b.shape).toBe(a.shape);
      expect(projected(0)).toBe(oldHead);
      expect(projected(size - 1)?.segments).not.toBe(oldTail?.segments);
      expect(auth(next)).toBe(authBefore);
      // Count actual reads of old row fields in the hot path, including the header.
      expect(reads).toBeLessThan(100);
      reads = 0;
      const otherAuth = project(b, {}, true, { other: { loading: false, submitting: false, error: null, snapshot: null } });
      expect(otherAuth(0)).toBe(oldHead);
      expect(reads).toBeLessThan(40);
    }
  });

  it("extends long turns, retaining the precise facts of an older render", () => {
    for (const size of [100, 1000]) {
      let reads = 0;
      const rows = Array.from({ length: size }, (_, i) => new Proxy(message(i, "one"), {
        get(target, key, self) { reads++; return Reflect.get(target, key, self); },
      }));
      const prepare = createTimelineLayout(), project = createTurnDisclosureProjection(), auth = {};
      const a = prepare(rows), original = project(a, {}, true, auth);
      const oldFinal = original(size - 1);
      const next = appendTimelineRow(rows, message(size, "one"));
      reads = 0;
      const b = prepare(next), current = project(b, {}, true, auth);
      expect(current(size)?.turn.headerId).toBe(rows[0].id);
      expect(reads).toBeLessThan(100);
      expect(a.length).toBe(size);
      expect(a.at(size - 1)).toBe(rows[size - 1]);
      expect(original(size - 1)?.policy).toEqual(oldFinal?.policy);
      expect(current(size)?.policy.source).toBe("inferred");
    }
  });

  it("locates a late tool result and a new segment without reading unrelated previous runs", () => {
    for (const size of [10, 1000]) {
      let reads = 0;
      const initial = Array.from({ length: size }, (_, i) => new Proxy(message(i), {
        get(target, key, self) { reads++; return Reflect.get(target, key, self); },
      }));
      const input = applyTimelineEvent(initial, "one", { type: "input_received", message_id: "u", text: "hi" });
      const attributed = { assistant_segment_id: "seg", reply_to_user_message_id: "u" };
      const segment = applyTimelineEvent(input, "one", { type: "assistant_segment_started", ...attributed });
      const tool = applyTimelineEvent(segment, "one", { type: "tool_call_request", ...attributed,
        tool_call_id: "call", tool_name: "test", args: {} });
      reads = 0;
      const followup = applyTimelineEvent(tool, "one", { type: "input_received", message_id: "u2", text: "more" });
      const reply = applyTimelineEvent(followup, "one", { type: "assistant_segment_started",
        assistant_segment_id: "seg2", reply_to_user_message_id: "u2" });
      const result = applyTimelineEvent(reply, "one", { type: "tool_call_result", tool_call_id: "call", content: "ok" });
      expect(result.at(-1)?.id).toBe("seg2");
      expect(result[size + 1].blocks).toContainEqual(expect.objectContaining({ kind: "tool", status: "done" }));
      expect(reads).toBeLessThan(20);
    }
  });

  it("invalidates visibility when a currently active compaction becomes the only row content", () => {
    const prepare = createTimelineLayout(), first = [message(1)];
    expect(prepare(first, "run-1").length).toBe(1);
    const done = replaceTimelineRow(first, 0, { ...first[0], status: "complete", runOutcome: "completed",
      blocks: [{ kind: "compaction", activityId: "c", status: "complete" }] });
    expect(prepare(done, "run-1").length).toBe(1);
    expect(prepare(done).length).toBe(0);
    expect(prepare(done, "run-1").length).toBe(1);
  });

  it("advances an existing search target when a stream replaces its text identity", () => {
    const prepare = createTimelineLayout(), rows = [message(1), message(2)];
    expect(prepare(rows).findAnchor("text-2")).toBe(1);
    const updated = replaceTimelineRow(rows, 0, { ...rows[0], blocks: rows[1].blocks });
    expect(prepare(updated).findAnchor("text-2")).toBe(0);
    expect(prepare(replaceTimelineRow(updated, 0, { ...rows[0], blocks: [] })).findAnchor("text-2")).toBe(1);
  });

  it("rebuilds an unproven replacement including a changed middle row with identical endpoints", () => {
    const rows = [message(1), message(2), message(3)];
    const prepare = createTimelineLayout();
    const before = prepare(rows);
    const after = prepare([rows[0], { ...rows[1], role: "user" }, rows[2]]);
    expect(after.shape).not.toBe(before.shape);
    expect(after.shape.latestUser).toBe(1);
    expect(before.at(1).role).toBe("assistant");
    expect(after.at(1).role).toBe("user");
  });

  it("merges a directly related continuation again after a late predecessor replacement", () => {
    const rows = [message(1), { ...message(2), sourceRunId: "run-1" }];
    const prepare = createTimelineLayout();
    const project = createTurnDisclosureProjection(), auth = {};
    const previous = prepare(rows);
    const before = project(previous, {}, true, auth)(0);
    const next = prepare(replaceTimelineRow(rows, 0, { ...rows[0], blocks: [] }));
    expect(previous.length).toBe(1);
    expect(next.shape).not.toBe(previous.shape);
    expect(next.at(0).blocks).toEqual(rows[1].blocks);
    expect(before?.sections.flatMap(section => section.textIds)).toEqual(["text-1", "text-2"]);
    expect(project(next, {}, true, auth)(0)?.sections.flatMap(section => section.textIds)).toEqual(["text-2"]);
  });
});
