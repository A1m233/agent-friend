import { describe, expect, it } from "vitest";
import type { ChatMessage } from "@/types/chat";
import { groupRecoveryMessages } from "@/stores/taskRecovery";
import { hideCompletedCompactions } from "./compactionPresentation";

const message = (overrides: Partial<ChatMessage> = {}): ChatMessage => ({
  id: "assistant", role: "assistant", runId: "run", status: "complete", runOutcome: "completed",
  createdAt: "2026-12-05T00:00:00Z",
  blocks: [{ kind: "compaction", activityId: "compact", status: "complete" }],
  ...overrides,
});

describe("completed compaction presentation", () => {
  it("keeps durable facts and text identities untouched while hiding only completed activities", () => {
    const source = message({ blocks: [
      { kind: "compaction", activityId: "old", status: "complete" },
      { kind: "text", mid: "commentary", text: "Checking", phase: "commentary" },
      { kind: "compaction", activityId: "current", status: "running" },
      { kind: "text", mid: "final", text: "Result", phase: "final_answer" },
    ] });
    const untouched = message({ id: "other", blocks: [{ kind: "text", mid: "other", text: "Other" }] });
    const original = structuredClone(source);
    const [shown, other] = hideCompletedCompactions([source, untouched]);
    expect(shown.blocks).toEqual(source.blocks.slice(1));
    expect(shown.blocks[0]).toBe(source.blocks[1]);
    expect(other).toBe(untouched);
    expect(source).toEqual(original);
  });

  it("drops completed-only history rows, including legacy rows without run outcomes", () => {
    expect(hideCompletedCompactions([message(), message({ runId: undefined, runOutcome: undefined })])).toEqual([]);
    // Existing empty placeholders have their own lifecycle and are not this projection's responsibility.
    const empty = message({ blocks: [] });
    expect(hideCompletedCompactions([empty])).toEqual([empty]);
  });

  it.each([
    { status: "streaming", runOutcome: undefined },
    { status: "error", runOutcome: "failed", error: "Unable to continue", canContinue: true,
      recoveryAction: "compact_then_resume" },
    { status: "interrupted", runOutcome: "cancelled" },
    { runOutcome: "expired" },
    { runOutcome: "skipped" },
    { runOutcome: "rejected" },
    { attachments: [{ assetId: "asset", displayName: "notes.pdf", kind: "document", mediaType: "application/pdf", sizeBytes: 1 }] },
  ] satisfies Partial<ChatMessage>[])("keeps other content, progress and terminal feedback: %j", (overrides) => {
    const source = message(overrides);
    expect(hideCompletedCompactions([source])).toEqual([{ ...source, blocks: [] }]);
  });

  it("keeps the active run's row while history reconciliation reports it complete", () => {
    const source = message({ runOutcome: undefined });
    expect(hideCompletedCompactions([source], "run")).toEqual([{ ...source, blocks: [] }]);
    expect(hideCompletedCompactions([{ ...source, segmentClosed: true }], "run")).toEqual([]);
  });

  it("retains recovery grouping and timing even when the earlier attempt only contains compaction", () => {
    const first = message({ runStartedAt: "2026-12-05T00:00:00Z", runFinishedAt: "2026-12-05T00:00:03Z" });
    const continued = message({ id: "continued", runId: "continued-run", sourceRunId: "run",
      blocks: [{ kind: "text", mid: "reply", text: "Recovered", phase: "final_answer" }] });
    expect(hideCompletedCompactions(groupRecoveryMessages([first, continued]))).toEqual([
      { ...continued, rootRunId: "run", priorExecutionSeconds: 3 },
    ]);
  });
});
