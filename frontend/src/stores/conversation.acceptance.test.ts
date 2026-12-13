import { beforeEach, describe, expect, it, vi } from "vitest";
import type { RunSnapshot } from "@/types/run";

const { isTauriMock } = vi.hoisted(() => ({ isTauriMock: vi.fn(() => false) }));
vi.mock("@/utils/tauri", () => ({ isTauri: isTauriMock }));
vi.mock("@/lib/persistence/chatUi", () => ({ setLastChatSessionId: vi.fn(async () => undefined) }));
vi.mock("@/services", () => ({
  chatInputsApi: { submit: vi.fn(), get: vi.fn() },
  modelsApi: { validate: vi.fn() },
  runsApi: { get: vi.fn(), list: vi.fn(async () => ({ runs: [] })), cancel: vi.fn() },
  sessionsApi: {
    composer: vi.fn(async (id: string) => ({ session_id: id, read_only: false })),
    get: vi.fn(), getApprovalMode: vi.fn(), list: vi.fn(async () => []),
  },
}));

import { chatInputsApi, runsApi } from "@/services";
import { resetConversationCoordinatorsForTests, useConversationStore } from "./conversation";
import { HOME_DRAFT_KEY, useDraftStore } from "./drafts";
import { emptySnapshotFence } from "./snapshotFence";

const submit = vi.mocked(chatInputsApi.submit);
const lookup = vi.mocked(chatInputsApi.get);
type Request = Parameters<typeof chatInputsApi.submit>[0];
type Receipt = Awaited<ReturnType<typeof chatInputsApi.submit>>;

function receipt(input: Request, ownerRunId = input.runId, previousEventId: string | null = null): Receipt {
  return { sessionId: input.threadId, messageId: input.messageId, ownerRunId, previousEventId, accepted: true };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

beforeEach(() => {
  vi.clearAllMocks();
  resetConversationCoordinatorsForTests();
  isTauriMock.mockReturnValue(true);
  submit.mockReset().mockImplementation(async (input) => receipt(input));
  lookup.mockReset();
  vi.mocked(runsApi.get).mockReset().mockImplementation(async (runId) => ({
    ...terminal(runId, useConversationStore.getState().currentSessionId!, true),
    status: "running", outcome: null, version: 1, finished_at: null,
  }));
  useDraftStore.setState({ workspaces: {}, submissions: {} });
  useConversationStore.setState({
    currentSessionId: null, currentModel: "test", currentReasoningPreset: "none",
    approvalMode: "per_request", approvalModeVersion: 0, approvalModeChanging: false,
    messages: [], sessionViews: {}, historyLoading: false, historyLoadSeq: 0, syncRefreshSeq: 0,
    modelSwitching: false, modelSwitchTarget: null, editingMessage: null, pendingEditRuns: {},
    runtimeInstanceId: null, runSnapshots: {}, runFence: emptySnapshotFence(),
    stopRequestsByRun: {}, runCalibrationPhase: "ready", unreadRunOutcomeBySession: {},
  });
});

function sendDraft(text: string) {
  const key = useConversationStore.getState().currentSessionId ?? HOME_DRAFT_KEY;
  useDraftStore.getState().setText(key, text);
  const result = useConversationStore.getState().send(text);
  if (!result.accepted) throw new Error(`Local send rejected: ${result.reason}`);
  if (key === HOME_DRAFT_KEY) useDraftStore.getState().claimHome(result.sessionId);
  useDraftStore.getState().beginSubmission(result.sessionId, result.sessionId, result.messageId);
  return result;
}

function userMessages() {
  return useConversationStore.getState().messages.filter((message) => message.role === "user");
}

function terminal(runId: string, sessionId: string, inputAccepted: boolean | null): RunSnapshot {
  return {
    run_id: runId, session_id: sessionId, runtime_instance_id: "runtime-a",
    channel: "text", control_scope: "desktop_text", origin: "session_request", version: 3,
    status: "terminal", outcome: "cancelled", reason_code: "explicit_request", input_accepted: inputAccepted,
    created_at: "2026-11-29T00:00:00Z", started_at: "2026-11-29T00:00:01Z",
    finished_at: "2026-11-29T00:00:02Z",
  };
}

describe("durable user input receipts", () => {
  it("shows three inputs immediately and settles each by message ID even when they share one run", async () => {
    const gate = deferred<Receipt>();
    const owner = "server-owner";
    submit
      .mockImplementationOnce(() => gate.promise)
      .mockImplementation(async (input) => receipt(input, owner));

    const first = sendDraft("第一条");
    const second = sendDraft("第二条");
    const third = sendDraft("第三条");
    expect(userMessages().map((message) => message.id)).toEqual([first.messageId, second.messageId, third.messageId]);
    expect(userMessages().map((message) => message.blocks[0])).toMatchObject([
      { text: "第一条" }, { text: "第二条" }, { text: "第三条" },
    ]);
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(Object.keys(useDraftStore.getState().submissions)).toHaveLength(3);

    gate.resolve(receipt(submit.mock.calls[0]![0], owner));
    await Promise.all([first.completion, second.completion, third.completion]);
    expect(submit.mock.calls.map(([input]) => input.messageId)).toEqual([first.messageId, second.messageId, third.messageId]);
    expect(userMessages().map((message) => message.id)).toEqual([first.messageId, second.messageId, third.messageId]);
    expect(useDraftStore.getState().submissions).toEqual({});
    expect(useConversationStore.getState().runSnapshots[owner]).toBeDefined();
  });

  it("matches a durable push received before the HTTP acknowledgement to the optimistic message", async () => {
    const gate = deferred<Receipt>();
    submit.mockReturnValueOnce(gate.promise);
    const sent = sendDraft("补充一条");
    await vi.waitFor(() => expect(submit).toHaveBeenCalledOnce());
    const owner = sent.runId;
    useConversationStore.getState().applyRunEvents(sent.sessionId, owner, [{
      type: "input_received", run_id: owner, message_id: sent.messageId,
      previous_event_id: null, text: "补充一条", attachments: [], references: [],
    }]);
    gate.resolve(receipt(submit.mock.calls[0]![0], owner));
    await expect(sent.completion).resolves.toBe("completed");
    expect(userMessages().map((message) => message.id)).toEqual([sent.messageId]);
    expect(useDraftStore.getState().submissions[sent.messageId]).toBeUndefined();
  });

  it("recovers a lost ACK by querying the same message even after the execution stops", async () => {
    const gate = deferred<Receipt>();
    submit.mockRejectedValueOnce(new Error("connection reset"));
    lookup.mockReturnValueOnce(gate.promise);
    const sent = sendDraft("原始输入");
    await vi.waitFor(() => expect(lookup).toHaveBeenCalledWith(sent.sessionId, sent.messageId));
    useConversationStore.getState().applyRunSnapshot(terminal(sent.runId, sent.sessionId, false));
    expect(useDraftStore.getState().submissions[sent.messageId]?.text).toBe("原始输入");
    gate.resolve(receipt(submit.mock.calls[0]![0]));
    await expect(sent.completion).resolves.toBe("completed");
    expect(userMessages().map((message) => message.id)).toEqual([sent.messageId]);
    expect(useDraftStore.getState().submissions[sent.messageId]).toBeUndefined();
    expect(submit).toHaveBeenCalledTimes(1);
  });

  it("keeps an unknown input recoverable alongside the next draft when the bridge is offline", async () => {
    submit.mockRejectedValue(new Error("offline"));
    lookup.mockRejectedValue(new Error("offline"));
    const sent = sendDraft("不能丢的输入");
    useDraftStore.getState().setText(sent.sessionId, "正在编写");
    await expect(sent.completion).resolves.toBe("failed");
    expect(userMessages()).toEqual([expect.objectContaining({
      id: sent.messageId, inputDelivery: "unknown", blocks: [expect.objectContaining({ text: "不能丢的输入" })],
    })]);
    expect(useDraftStore.getState().workspaces[sent.sessionId]?.text).toBe("正在编写");
  });

  it("keeps a rejected message distinct from the draft typed after sending", async () => {
    submit.mockRejectedValueOnce({ status: 422, code: "attachment_invalid", friendly: "附件需要重新选择。" });
    const sent = sendDraft("失败的输入");
    useDraftStore.getState().setText(sent.sessionId, "新的草稿");
    await expect(sent.completion).resolves.toBe("rejected");
    expect(userMessages()).toEqual([expect.objectContaining({
      id: sent.messageId, inputDelivery: "rejected", blocks: [expect.objectContaining({ text: "失败的输入" })],
    })]);
    expect(useDraftStore.getState().workspaces[sent.sessionId]?.text).toBe("新的草稿");
    expect(useConversationStore.getState().restoreInputDraft(sent.messageId)).toBe(false);
    useDraftStore.getState().setText(sent.sessionId, "");
    expect(useConversationStore.getState().restoreInputDraft(sent.messageId)).toBe(true);
    expect(useDraftStore.getState().workspaces[sent.sessionId]?.text).toBe("失败的输入");
    expect(userMessages()).toHaveLength(0);
  });

  it("reuses the original ID and payload when a previously unknown input has no receipt", async () => {
    submit.mockRejectedValueOnce(new Error("connection reset"));
    lookup.mockRejectedValueOnce(new Error("bridge unreachable"));
    const sent = sendDraft("使用原身份重试");
    await expect(sent.completion).resolves.toBe("failed");
    const original = submit.mock.calls[0]![0];
    lookup.mockRejectedValueOnce({ status: 404 });
    await expect(useConversationStore.getState().retryInput(sent.messageId)).resolves.toBe("completed");
    expect(lookup.mock.calls).toEqual([
      [sent.sessionId, sent.messageId], [sent.sessionId, sent.messageId],
    ]);
    expect(submit.mock.calls.map(([input]) => input)).toEqual([original, original]);
    expect(userMessages()).toEqual([expect.objectContaining({ id: sent.messageId, inputDelivery: undefined })]);
    expect(useDraftStore.getState().submissions[sent.messageId]).toBeUndefined();
  });

  it("stops the owning execution after a follow-up gets a different candidate run ID", async () => {
    const first = sendDraft("原任务");
    await first.completion;
    submit.mockImplementationOnce(async (input) => receipt(input, first.runId, first.messageId));
    const next = sendDraft("补充要求");
    await next.completion;
    expect(next.runId).not.toBe(first.runId);
    vi.mocked(runsApi.cancel).mockResolvedValueOnce({
      result: "accepted", run: terminal(first.runId, first.sessionId, true),
    });
    await expect(useConversationStore.getState().stop()).resolves.toBe("accepted");
    expect(vi.mocked(runsApi.cancel).mock.calls[0]?.slice(0, 2)).toEqual([first.sessionId, first.runId]);
    expect(userMessages().map((message) => message.id)).toEqual([first.messageId, next.messageId]);
  });

  it.each([true, false, null])("a run snapshot with input_accepted=%s does not decide an individual message", async (firstInputAccepted) => {
    const gate = deferred<Receipt>();
    submit.mockReturnValueOnce(gate.promise);
    const sent = sendDraft("等待这条输入的回执");
    await vi.waitFor(() => expect(submit).toHaveBeenCalledOnce());
    useConversationStore.getState().observeRuntimeIdentity("runtime-a");
    const snapshot = terminal(sent.runId, sent.sessionId, firstInputAccepted);
    useConversationStore.getState().applyRunSnapshot({ ...snapshot, session_id: "another-session" });
    useConversationStore.getState().applyRunSnapshot({ ...snapshot, runtime_instance_id: "old-instance" });
    useConversationStore.getState().applyRunSnapshot(snapshot);
    expect(useDraftStore.getState().submissions[sent.messageId]?.text).toBe("等待这条输入的回执");
    gate.resolve(receipt(submit.mock.calls[0]![0]));
    await expect(sent.completion).resolves.toBe("completed");
    expect(useDraftStore.getState().submissions[sent.messageId]).toBeUndefined();
  });
});
