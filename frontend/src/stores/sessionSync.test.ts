import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@tauri-apps/api/event", () => ({ listen: vi.fn() }));
vi.mock("@/utils/tauri", () => ({ isTauri: () => false }));
vi.mock("@/services", () => ({
  imApi: { listProviders: vi.fn(async () => []) },
  sessionsApi: {
    list: vi.fn(),
    get: vi.fn(),
    getApprovalMode: vi.fn(),
  },
  runAgentStream: vi.fn(),
  editResendLatestStream: vi.fn(),
  continueToolResultStream: vi.fn(),
  runsApi: {
    get: vi.fn(),
    list: vi.fn(async () => ({ runs: [] })),
    cancel: vi.fn(),
    events: vi.fn(),
    runtimeSnapshot: vi.fn(),
  },
}));
vi.mock("@/lib/persistence/chatUi", () => ({ setLastChatSessionId: vi.fn(async () => {}) }));

import { runsApi, sessionsApi } from "@/services";
import { resetConversationCoordinatorsForTests, useConversationStore } from "./conversation";
import {
  handlePushReconnectedForSync,
  handleRunEventForSync,
  handleRunChangedForSync,
  handleSessionChangedForSync,
  reattachSessionRuntimeForSync,
  resetSessionSyncForTests,
  startSessionSyncSubscriber,
} from "./sessionSync";
import { resetSessionDirectoryReads, useSessionsStore } from "./sessions";
import { useConnectionStore } from "./connection";
import { useCommandRuntimeStore } from "./commandRuntime";
import { useFilesystemApprovalsStore } from "./filesystemApprovals";
import { emptySnapshotFence } from "./snapshotFence";
import { isSessionBusy, sessionActiveRun } from "./runPresentation";
import type { PushEnvelope } from "@/types/push";
import type { RunEventJournalResponse, RunSnapshot } from "@/types/run";

function activeRun(runId = "run-active", sessionId = "s1") {
  return {
    run_id: runId,
    session_id: sessionId,
    status: "running" as const,
    outcome: null,
    reason_code: "",
    channel: "text" as const,
    origin: "ag_ui",
    control_scope: "desktop_text",
    created_at: "2026-08-18T00:00:00Z",
    started_at: "2026-08-18T00:00:01Z",
    finished_at: null,
    version: 1,
  };
}

function changed(sessionId: string, revision: number, fields: Partial<PushEnvelope> = {}) {
  return {
    kind: "session_changed" as const,
    session_id: sessionId,
    seq: revision,
    source_kind: null,
    events: [],
    revision,
    ...fields,
  };
}

function runtime(bridgeInstanceId: string, supervisorGeneration = 1) {
  return { bridgeInstanceId, supervisorGeneration, startedAt: "2026-08-18T00:00:00Z", startReason: "desktop_start" };
}

function snapshot(id: string, runs: RunSnapshot[] = []) {
  return { runtime: runtime(id), sessionRuntime: null, runs, approvals: [], commandProcesses: [] };
}

function delta(text: string, seq: number): PushEnvelope {
  return {
    ...changed("s1", seq), kind: "run_event", run_id: "r1", runtime_instance_id: "first",
    presentation: "conversation", run_event_seq: seq, events: [{ type: "text_delta", text }],
  };
}

describe("sessionSync", () => {
  beforeEach(async () => {
    vi.useFakeTimers();
    vi.restoreAllMocks();
    vi.clearAllMocks();
    resetConversationCoordinatorsForTests();
    resetSessionSyncForTests();
    resetSessionDirectoryReads();
    useConnectionStore.setState({ ...useConnectionStore.getInitialState(), bridge: undefined });
    useConversationStore.setState(useConversationStore.getInitialState());
    useCommandRuntimeStore.setState(useCommandRuntimeStore.getInitialState());
    useFilesystemApprovalsStore.setState(useFilesystemApprovalsStore.getInitialState());
    useConversationStore.getState().invalidateBackgroundRefreshes();
    useSessionsStore.setState(useSessionsStore.getInitialState());
    useConversationStore.setState({
      currentSessionId: "s1",
      approvalMode: "per_request",
      approvalModeVersion: 0,
      messages: [],
      historyLoading: false,
      historyLoadSeq: 0,
      syncRefreshSeq: 0,
      sessionViews: {},
      runSnapshots: {},
      runtimeInstanceId: null,
      stopRequestsByRun: {},
      runCalibrationPhase: "ready",
      runFence: emptySnapshotFence(),
      unreadRunOutcomeBySession: {},
    });
    vi.mocked(sessionsApi.list).mockResolvedValue([]);
    await useSessionsStore.getState().refresh();
    vi.mocked(sessionsApi.list).mockClear();
    vi.mocked(runsApi.list).mockReset().mockResolvedValue({ runs: [] });
    vi.mocked(runsApi.runtimeSnapshot).mockReset();
    vi.mocked(runsApi.events).mockReset();
    vi.mocked(sessionsApi.getApprovalMode).mockImplementation(async (sessionId) => ({
      session_id: sessionId, approval_mode: "per_request", approval_mode_version: 0,
    }));
    vi.mocked(sessionsApi.get).mockResolvedValue({
      session_id: "s1",
      title: "t",
      persona: "default",
      model: "fake",
      events: [],
    });
  });

  it("coalesces duplicate revisions and refreshes current detail", async () => {
    handleSessionChangedForSync(changed("s1", 1));
    handleSessionChangedForSync(changed("s1", 1));
    handleSessionChangedForSync(changed("s1", 2));
    await vi.runAllTimersAsync();
    expect(sessionsApi.list).toHaveBeenCalledTimes(1);
    expect(sessionsApi.get).toHaveBeenCalledTimes(1);
    expect(sessionsApi.getApprovalMode).not.toHaveBeenCalled();
  });

  it("does not query approval mode for content or unrelated metadata bursts", async () => {
    for (let revision = 1; revision <= 30; revision += 1) {
      handleSessionChangedForSync(changed("s1", revision, {
        change_kind: revision % 2 ? "content" : "metadata", origin: "ag_ui",
      }));
    }
    await vi.runAllTimersAsync();
    expect(sessionsApi.getApprovalMode).not.toHaveBeenCalled();
    expect(sessionsApi.get).toHaveBeenCalledTimes(1);
  });

  it("refreshes an active session for an older approval event after newer content", async () => {
    const running = activeRun();
    useConversationStore.setState({ runSnapshots: { [running.run_id]: running } });
    vi.mocked(sessionsApi.getApprovalMode).mockResolvedValueOnce({
      session_id: "s1", approval_mode: "session_auto", approval_mode_version: 4,
    });
    handleSessionChangedForSync(changed("s1", 12, { change_kind: "content" }));
    const approval = changed("s1", 11, { change_kind: "metadata", origin: "approval_mode" });
    handleSessionChangedForSync(approval);
    handleSessionChangedForSync(approval);
    expect(sessionsApi.getApprovalMode).toHaveBeenCalledExactlyOnceWith("s1");
    await vi.runAllTimersAsync();
    expect(useConversationStore.getState()).toMatchObject({
      approvalMode: "session_auto", approvalModeVersion: 4,
    });
    expect(isSessionBusy(useConversationStore.getState(), "s1")).toBe(true);
    expect(sessionsApi.get).not.toHaveBeenCalled();
  });

  it("does not query another session's approval mode", async () => {
    handleSessionChangedForSync(changed("s2", 1, {
      change_kind: "metadata", origin: "approval_mode",
    }));
    await vi.runAllTimersAsync();
    expect(sessionsApi.getApprovalMode).not.toHaveBeenCalled();
  });

  it("starts a mode calibration immediately for an existing session", async () => {
    const stop = startSessionSyncSubscriber();
    expect(sessionsApi.getApprovalMode).toHaveBeenCalledExactlyOnceWith("s1");
    await Promise.resolve();
    stop();
  });

  it("does not treat selecting an optimistic new session as a mode-read trigger", async () => {
    useConversationStore.setState({ currentSessionId: null });
    const stop = startSessionSyncSubscriber();
    useConversationStore.setState({ currentSessionId: "not-created-yet" });
    await Promise.resolve();
    expect(sessionsApi.getApprovalMode).not.toHaveBeenCalled();
    stop();
  });

  it("refreshes only the list for a non-current session", async () => {
    handleSessionChangedForSync(changed("s2", 1));
    await vi.runAllTimersAsync();
    expect(sessionsApi.list).toHaveBeenCalledTimes(1);
    expect(sessionsApi.get).not.toHaveBeenCalled();
  });

  it("defers current detail while streaming and flushes after settle", async () => {
    const running = activeRun();
    useConversationStore.setState({ runSnapshots: { [running.run_id]: running } });
    vi.mocked(runsApi.list).mockResolvedValueOnce({ runs: [running] });
    const stop = startSessionSyncSubscriber();
    handleSessionChangedForSync(changed("s1", 1));
    await vi.runAllTimersAsync();
    expect(sessionsApi.get).not.toHaveBeenCalled();
    useConversationStore.getState().applyRunSnapshot({
      ...running,
      status: "terminal",
      outcome: "completed",
      finished_at: "2026-08-18T00:00:02Z",
      version: 2,
    });
    await vi.runAllTimersAsync();
    expect(sessionsApi.get).toHaveBeenCalled();
    stop();
  });

  it("reads a prepared receipt during streaming even when a newer ordinary revision arrived first", async () => {
    const running = activeRun();
    useConversationStore.setState({ runSnapshots: { [running.run_id]: running } });
    handleSessionChangedForSync(changed("s1", 12, { change_kind: "content" }));
    expect(sessionsApi.get).not.toHaveBeenCalled();
    handleSessionChangedForSync(changed("s1", 11, { change_kind: "content", origin: "prepared_message" }));
    await vi.runAllTimersAsync();
    expect(sessionsApi.get).toHaveBeenCalledTimes(1);
    expect(useConversationStore.getState().runSnapshots[running.run_id].status).toBe(running.status);
  });

  it("reconnect calibration refreshes list and current detail", async () => {
    handlePushReconnectedForSync();
    await vi.runAllTimersAsync();
    expect(sessionsApi.list).toHaveBeenCalledTimes(1);
    expect(sessionsApi.get).toHaveBeenCalledTimes(1);
    expect(sessionsApi.getApprovalMode).toHaveBeenCalledExactlyOnceWith("s1");
  });

  it("recalibrates a blank home on reconnect and observes replacement even from an empty list", async () => {
    useConversationStore.setState({ currentSessionId: null, runtimeInstanceId: "first" });
    const empty = { runs: [], runtime: runtime("second", 2) };
    vi.mocked(runsApi.list).mockRejectedValueOnce(new Error("offline")).mockResolvedValue(empty);
    const stop = startSessionSyncSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(0);
      expect(useConversationStore.getState().runCalibrationPhase).toBe("calibrating");
      handlePushReconnectedForSync();
      handlePushReconnectedForSync();
      await vi.runAllTimersAsync();
      expect(runsApi.list).toHaveBeenCalledTimes(2);
      expect(useConversationStore.getState()).toMatchObject({
        runtimeInstanceId: "second", runCalibrationPhase: "ready", currentSessionId: null,
      });
      expect(runsApi.runtimeSnapshot).not.toHaveBeenCalled();
    } finally { stop(); }
  });

  it("bounds automatic retries after persistent failure and lets a later signal recover", async () => {
    useConversationStore.setState({ currentSessionId: null });
    vi.mocked(runsApi.list).mockRejectedValue(new Error("busy"));
    const stop = startSessionSyncSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(60_000);
      const calls = vi.mocked(runsApi.list).mock.calls.length;
      expect(calls).toBeGreaterThan(1);
      expect(calls).toBeLessThanOrEqual(4);
      await vi.advanceTimersByTimeAsync(60_000);
      expect(runsApi.list).toHaveBeenCalledTimes(calls);
      expect(useConversationStore.getState().runCalibrationPhase).toBe("degraded");
      vi.mocked(runsApi.list).mockResolvedValue({ runs: [] });
      handlePushReconnectedForSync();
      await vi.advanceTimersByTimeAsync(0);
      expect(useConversationStore.getState().runCalibrationPhase).toBe("ready");
    } finally { stop(); }
  });

  it("replaces a pending global read on a new boot and refuses old or mixed identity snapshots", async () => {
    const ready = (id: string, boot: number) => ({
      service: "bridge" as const, phase: "ready" as const, instanceId: id, desired: true,
      hostId: "host", generation: boot + 2, revision: 5, bootGeneration: boot,
      operationId: null, recovering: false, lastError: null, error: null,
    });
    useConversationStore.setState({ currentSessionId: null, runtimeInstanceId: "first" });
    useConnectionStore.setState({ status: "online", bridge: ready("first", 1) });
    let old!: (result: Awaited<ReturnType<typeof runsApi.list>>) => void;
    vi.mocked(runsApi.list).mockReturnValueOnce(new Promise((resolve) => { old = resolve; }))
      .mockResolvedValue({ ...snapshot("second"), runtime: runtime("second", 2) });
    const stop = startSessionSyncSubscriber();
    try {
      useConnectionStore.setState({ status: "unknown", bridge: ready("second", 2) });
      useConnectionStore.setState({ status: "online" });
      await vi.advanceTimersByTimeAsync(0);
      expect(useConversationStore.getState()).toMatchObject({ runtimeInstanceId: "second", runCalibrationPhase: "ready" });
      old(snapshot("first", [{ ...activeRun("old"), runtime_instance_id: "first" }]));
      await vi.advanceTimersByTimeAsync(0);
      handleRunChangedForSync({ ...changed("s1", 1), kind: "run_changed",
        run: { ...activeRun("old"), runtime_instance_id: "first" } });
      expect(useConversationStore.getState().runSnapshots.old).toBeUndefined();
      expect(runsApi.runtimeSnapshot).not.toHaveBeenCalled();
      expect(useConversationStore.getState().runtimeInstanceId).toBe("second");
    } finally { stop(); }
  });

  it("recovers a transient list failure while the same session remains open", async () => {
    vi.mocked(runsApi.list).mockRejectedValueOnce(new Error("busy")).mockResolvedValue(snapshot("first"));
    vi.mocked(runsApi.runtimeSnapshot).mockResolvedValue(snapshot("first"));
    const stop = startSessionSyncSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(0);
      useConnectionStore.setState({ status: "online" });
      await vi.advanceTimersByTimeAsync(200);
      expect(runsApi.runtimeSnapshot).toHaveBeenCalledExactlyOnceWith("s1");
      expect(sessionsApi.get).toHaveBeenCalledExactlyOnceWith("s1");
      expect(useConversationStore.getState()).toMatchObject({
        currentSessionId: "s1", runCalibrationPhase: "ready", runtimeInstanceId: "first",
      });
    } finally { stop(); }
  });

  it("retains a batch queued just before reconnect and deduplicates its overlapping journal", async () => {
    const run = { ...activeRun("r1"), runtime_instance_id: "first" };
    vi.mocked(runsApi.list).mockResolvedValue({ runs: [run] });
    vi.mocked(runsApi.runtimeSnapshot).mockResolvedValue(snapshot("first", [run]));
    vi.mocked(runsApi.events).mockImplementation(async (_, after = 0) => ({
      runtime_instance_id: "first", session_id: "s1", run_id: "r1", first_seq: 1, next_seq: 3,
      truncated: false, gap_before_requested_seq: false,
      events: ["前", "后"].map((text, k) => ({ event_seq: k + 1, event: { type: "text_delta", text } }))
        .filter((record) => record.event_seq > after),
    }));
    handleRunChangedForSync({ ...changed("s1", 1), kind: "run_changed", run });
    handleRunEventForSync(delta("前", 1));
    handlePushReconnectedForSync();
    await vi.advanceTimersByTimeAsync(70);
    expect(useConversationStore.getState().messages.at(-1)?.blocks).toEqual([
      expect.objectContaining({ text: "前后" }),
    ]);
  });

  it.each(["resolve", "reject"])("fences a late journal %s after a second session replaces the runtime", async (outcome) => {
    const run = { ...activeRun("r1"), runtime_instance_id: "first" };
    let resolve!: (response: RunEventJournalResponse) => void;
    let reject!: (error: Error) => void;
    const pending = new Promise<RunEventJournalResponse>((yes, no) => { resolve = yes; reject = no; });
    vi.mocked(runsApi.runtimeSnapshot).mockResolvedValueOnce(snapshot("first", [run]))
      .mockResolvedValueOnce(snapshot("second"));
    vi.mocked(runsApi.events).mockReturnValueOnce(pending);
    vi.spyOn(useCommandRuntimeStore.getState(), "refresh").mockResolvedValue();
    vi.spyOn(useFilesystemApprovalsStore.getState(), "refresh").mockResolvedValue();
    const calibrate = vi.spyOn(useConversationStore.getState(), "calibrateRuns").mockResolvedValue();
    const old = reattachSessionRuntimeForSync("s1");
    await vi.advanceTimersByTimeAsync(0);
    expect(runsApi.events).toHaveBeenCalled();
    useConversationStore.getState().newSession();
    useConversationStore.setState({ currentSessionId: "s2" });
    await reattachSessionRuntimeForSync("s2");
    const calls = calibrate.mock.calls.length;
    if (outcome === "reject") reject(new Error("stale"));
    else resolve({
      runtime_instance_id: "first", session_id: "s1", run_id: "r1", first_seq: 1, next_seq: 2,
      truncated: false, gap_before_requested_seq: false,
      events: [{ event_seq: 1, event: { type: "text_delta", text: "过期" } }],
    });
    await old;
    await vi.advanceTimersByTimeAsync(100);
    expect(useConversationStore.getState().runtimeInstanceId).toBe("second");
    expect(useConversationStore.getState().sessionViews.s1?.messages).toEqual([]);
    expect(calibrate).toHaveBeenCalledTimes(calls);
  });

  it("does not release approvals on a stale terminal", () => {
    const run = { ...activeRun("r1"), version: 5 };
    useConversationStore.getState().applyRunSnapshot(run);
    const finish = vi.spyOn(useCommandRuntimeStore.getState(), "finishRun");
    handleRunChangedForSync({ ...changed("s1", 3), kind: "run_changed",
      run: { ...run, version: 4, status: "terminal", outcome: "cancelled" } });
    expect(finish).not.toHaveBeenCalled();
    expect(useConversationStore.getState().runSnapshots.r1).toEqual(run);
  });

  it("switching back to the same session in a new instance does not wait for old history", async () => {
    type Detail = Awaited<ReturnType<typeof sessionsApi.get>>;
    let finish!: (value: Detail) => void;
    vi.mocked(sessionsApi.get).mockReturnValueOnce(new Promise<Detail>((resolve) => { finish = resolve; }));
    const store = useConversationStore.getState();
    store.observeRuntimeIdentity("first");
    const old = store.openSession("s1");
    store.observeRuntimeIdentity("second");
    const fresh = store.openSession("s1");
    await vi.advanceTimersByTimeAsync(0);
    expect(sessionsApi.get).toHaveBeenCalledTimes(2);
    expect(await fresh).toBe(true);
    finish({ session_id: "s1", title: "old", model: "fake", persona: "test", read_only: true, events: [] });
    expect(await old).toBe(false);
    expect(useConversationStore.getState().readOnlySessionIds.s1).toBe(false);
  });

  it("resumes after an event gap from a successfully refreshed history without polling the same gap", async () => {
    const run = { ...activeRun("r1"), runtime_instance_id: "first" };
    vi.mocked(runsApi.runtimeSnapshot).mockResolvedValue(snapshot("first", [run]));
    vi.mocked(runsApi.events).mockResolvedValue({
      runtime_instance_id: "first", session_id: "s1", run_id: "r1", first_seq: 10, next_seq: 11,
      truncated: true, gap_before_requested_seq: true,
      events: [{ event_seq: 10, event: { type: "text_delta", text: "残片" } }],
    });
    await reattachSessionRuntimeForSync("s1");
    await vi.advanceTimersByTimeAsync(0);
    expect(sessionsApi.get).toHaveBeenCalledTimes(1);
    handleRunEventForSync(delta("继续", 11));
    await vi.advanceTimersByTimeAsync(33);
    expect(runsApi.events).toHaveBeenCalledTimes(1);
    expect(useConversationStore.getState().messages.at(-1)?.blocks).toEqual([
      expect.objectContaining({ text: "继续" }),
    ]);
  });

  it("calibrates active runs immediately after the subscriber starts", async () => {
    vi.mocked(runsApi.list).mockResolvedValueOnce({
      runs: [{
        run_id: "run-awaiting-approval",
        session_id: "s1",
        status: "running",
        outcome: null,
        reason_code: "",
        channel: "text",
        origin: "ag_ui",
        control_scope: "desktop_text",
        created_at: "2026-08-18T00:00:00Z",
        started_at: "2026-08-18T00:00:01Z",
        finished_at: null,
        version: 1,
      }],
    });

    const stop = startSessionSyncSubscriber();
    await vi.waitFor(() => {
      expect(sessionActiveRun(useConversationStore.getState(), "s1")?.run_id)
        .toBe("run-awaiting-approval");
    });
    stop();
  });

  it("run_changed updates only the matching session run projection", () => {
    handleRunChangedForSync({
      kind: "run_changed",
      session_id: "background",
      seq: 4,
      source_kind: null,
      events: [],
      run: {
        run_id: "run-b",
        session_id: "background",
        status: "running",
        outcome: null,
        reason_code: "",
        channel: "text",
        origin: "ag_ui",
        control_scope: "desktop_text",
        created_at: "2026-07-25T00:00:00Z",
        started_at: "2026-07-25T00:00:01Z",
        finished_at: null,
        version: 2,
      },
    });
    const state = useConversationStore.getState();
    expect(sessionActiveRun(state, "background")?.run_id).toBe("run-b");
    expect(isSessionBusy(state, "s1")).toBe(false);
  });

  it("coalesces conversation run_event deltas and flushes before terminal refresh", async () => {
    handleRunChangedForSync({
      kind: "run_changed",
      session_id: "s1",
      seq: 1,
      source_kind: null,
      events: [],
      run: {
        run_id: "run-social",
        session_id: "s1",
        status: "running",
        outcome: null,
        reason_code: "",
        channel: "text",
        origin: "system",
        control_scope: "desktop_text",
        created_at: "2026-08-02T00:00:00Z",
        started_at: "2026-08-02T00:00:01Z",
        finished_at: null,
        version: 1,
      },
    });
    for (const [seq, text] of [[2, "正在"], [3, "继续"]] as const) {
      handleRunEventForSync({
        kind: "run_event",
        session_id: "s1",
        seq,
        source_kind: "social_auth_completed",
        presentation: "conversation",
        run_id: "run-social",
        events: [{ type: "text_delta", text }],
      });
    }
    expect(useConversationStore.getState().messages).toEqual([]);
    await vi.advanceTimersByTimeAsync(33);
    expect(useConversationStore.getState().messages.at(-1)).toMatchObject({
      id: "proactive:run-social",
      status: "streaming",
      blocks: [{ kind: "text", text: "正在继续" }],
    });

    handleRunEventForSync({
      kind: "run_event",
      session_id: "s1",
      seq: 4,
      source_kind: "social_auth_completed",
      presentation: "conversation",
      run_id: "run-social",
      events: [{ type: "done" }],
    });
    handleRunChangedForSync({
      kind: "run_changed",
      session_id: "s1",
      seq: 5,
      source_kind: null,
      events: [],
      run: {
        run_id: "run-social",
        session_id: "s1",
        status: "terminal",
        outcome: "completed",
        reason_code: "",
        channel: "text",
        origin: "system",
        control_scope: "desktop_text",
        created_at: "2026-08-02T00:00:00Z",
        started_at: "2026-08-02T00:00:01Z",
        finished_at: "2026-08-02T00:00:02Z",
        version: 2,
      },
    });
    expect(useConversationStore.getState().messages.at(-1)?.status).toBe("complete");
  });

  it("reattaches an active run from its runtime journal and deduplicates live overlap", async () => {
    const running = { ...activeRun("run-resident"), runtime_instance_id: "bridge-1" };
    vi.mocked(runsApi.runtimeSnapshot).mockResolvedValueOnce({
      runtime: {
        bridgeInstanceId: "bridge-1",
        supervisorGeneration: 4,
        startedAt: "2026-08-18T00:00:00Z",
        startReason: "desktop_start",
      },
      sessionRuntime: {
        resident: true,
        modelHistoryGeneration: 0,
        providerRequestCount: 1,
        cacheEpochGeneration: 0,
        cacheEpochReason: null,
      },
      runs: [running],
      approvals: [],
      commandProcesses: [],
    });
    vi.mocked(runsApi.events).mockResolvedValueOnce({
      runtime_instance_id: "bridge-1",
      run_id: running.run_id,
      session_id: running.session_id,
      first_seq: 1,
      next_seq: 3,
      truncated: false,
      gap_before_requested_seq: false,
      events: [
        { event_seq: 1, event: { type: "text_delta", text: "仍在" } },
        { event_seq: 2, event: { type: "text_delta", text: "运行" } },
      ],
    });
    vi.spyOn(useConversationStore.getState(), "calibrateRuns").mockResolvedValue();
    vi.spyOn(useCommandRuntimeStore.getState(), "refresh").mockResolvedValue();
    vi.spyOn(useFilesystemApprovalsStore.getState(), "refresh").mockResolvedValue();

    // A different surface can start this session while it has never been opened here.
    useConversationStore.setState({ currentSessionId: "another" });
    handleRunEventForSync({
      kind: "run_event", session_id: "s1", run_id: running.run_id, seq: 1, run_event_seq: 1,
      presentation: "conversation", runtime_instance_id: "bridge-1", source_kind: null,
      events: [{ type: "text_delta", text: "仍在" }],
    });
    await vi.advanceTimersByTimeAsync(33);
    useConversationStore.setState({ currentSessionId: "s1" });
    await reattachSessionRuntimeForSync("s1");
    expect(runsApi.events).toHaveBeenCalledWith(running.run_id, 0);
    await vi.advanceTimersByTimeAsync(33);
    expect(useConversationStore.getState().messages.at(-1)).toMatchObject({
      id: "proactive:run-resident",
      status: "streaming",
      blocks: [{ kind: "text", text: "仍在运行" }],
    });

    handleRunEventForSync({
      kind: "run_event",
      session_id: "s1",
      seq: 10,
      source_kind: null,
      presentation: "conversation",
      run_id: running.run_id,
      runtime_instance_id: "bridge-1",
      run_event_seq: 2,
      events: [{ type: "text_delta", text: "重复" }],
    });
    handleRunEventForSync({
      kind: "run_event",
      session_id: "s1",
      seq: 11,
      source_kind: null,
      presentation: "conversation",
      run_id: running.run_id,
      runtime_instance_id: "bridge-1",
      run_event_seq: 3,
      events: [{ type: "text_delta", text: "中" }],
    });
    await vi.advanceTimersByTimeAsync(33);
    expect(useConversationStore.getState().messages.at(-1)?.blocks).toEqual([
      expect.objectContaining({ kind: "text", text: "仍在运行中" }),
    ]);
  });
});
