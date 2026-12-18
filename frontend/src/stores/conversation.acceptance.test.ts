import { beforeEach, describe, expect, it, vi } from "vitest";
import type { RunSnapshot } from "@/types/run";

const { isTauriMock } = vi.hoisted(() => ({ isTauriMock: vi.fn(() => false) }));
vi.mock("@/utils/tauri", () => ({ isTauri: isTauriMock }));
vi.mock("@/lib/persistence/chatUi", () => ({ setLastChatSessionId: vi.fn(async () => undefined) }));
vi.mock("@/services", () => ({
  chatInputsApi: { submit: vi.fn(), get: vi.fn(), targetedReceipt: vi.fn() },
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
import { selectStartupChatTarget } from "./startupChatTarget";

const submit = vi.mocked(chatInputsApi.submit);
const lookup = vi.mocked(chatInputsApi.targetedReceipt);
const createdAt = "2026-11-29T00:00:00.123456+00:00";
function existing() {
  selectStartupChatTarget({ kind: "existing", sessionId: "original", createdAt });
  useConversationStore.setState({ currentSessionId: "original" });
}
type Request = Parameters<typeof chatInputsApi.submit>[0];
type Receipt = Awaited<ReturnType<typeof chatInputsApi.submit>>;

function receipt(input: Request, ownerRunId = input.runId, previousEventId: string | null = null): Receipt {
  return { sessionId: input.threadId, sessionCreatedAt: createdAt, messageId: input.messageId, ownerRunId, previousEventId, accepted: true };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.clearAllMocks();
  resetConversationCoordinatorsForTests();
  isTauriMock.mockReturnValue(true);
  submit.mockReset().mockImplementation(async (input) => receipt(input));
  lookup.mockReset().mockRejectedValue({ status: 503 });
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
    expect(submit.mock.calls.map(([input]) => input.inputTarget)).toEqual([
      { kind: "new", purpose: "ordinary" },
      { kind: "existing", purpose: "ordinary", createdAt },
      { kind: "existing", purpose: "ordinary", createdAt },
    ]);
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
      previous_event_id: null, text: "补充一条", attachments: [], references: [], session_created_at: createdAt,
    }]);
    await expect(sent.completion).resolves.toBe("completed");
    expect(lookup).not.toHaveBeenCalled();
    gate.resolve(receipt(submit.mock.calls[0]![0], owner));
    expect(userMessages().map((message) => message.id)).toEqual([sent.messageId]);
    expect(useDraftStore.getState().submissions[sent.messageId]).toBeUndefined();
  });

  it("recovers a lost ACK by querying the same message even after the execution stops", async () => {
    const gate = deferred<Receipt>();
    submit.mockRejectedValueOnce(new Error("connection reset"));
    lookup.mockReturnValueOnce(gate.promise);
    const sent = sendDraft("原始输入");
    await vi.waitFor(() => expect(lookup).toHaveBeenCalledWith(submit.mock.calls[0]![0]));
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

  it("reuses the guarded ID and payload only after confirming absence on the original session", async () => {
    existing();
    submit.mockRejectedValueOnce(new Error("connection reset"));
    lookup.mockRejectedValueOnce(new Error("bridge unreachable"));
    const sent = sendDraft("使用原身份重试");
    await expect(sent.completion).resolves.toBe("failed");
    const original = submit.mock.calls[0]![0];
    lookup.mockRejectedValueOnce({ status: 404, code: "input_not_found" });
    await expect(useConversationStore.getState().retryInput(sent.messageId)).resolves.toBe("completed");
    expect(lookup.mock.calls).toEqual([[original], [original]]);
    expect(original.inputTarget).toEqual({ purpose: "ordinary", kind: "existing", createdAt });
    expect(submit.mock.calls.map(([input]) => input)).toEqual([original, original]);
    expect(userMessages()).toEqual([expect.objectContaining({ id: sent.messageId, inputDelivery: undefined })]);
    expect(useDraftStore.getState().submissions[sent.messageId]).toBeUndefined();
  });

  it("looks up the original ordinary message after replacement and an unavailable automatic lookup", async () => {
    existing();
    useConversationStore.getState().observeRuntimeIdentity("before");
    submit.mockRejectedValueOnce({ status: 503 });
    lookup.mockRejectedValue({ status: 503 });
    const sent = sendDraft("核对原消息");
    await expect(sent.completion).resolves.toBe("failed");
    const input = submit.mock.calls[0]![0];
    useConversationStore.getState().observeRuntimeIdentity("after");
    await useConversationStore.getState().calibrateRuns();
    await vi.waitFor(() => expect(lookup).toHaveBeenCalledTimes(2));
    lookup.mockResolvedValueOnce(receipt(input));
    await expect(useConversationStore.getState().retryInput(sent.messageId)).resolves.toBe("completed");
    expect(lookup.mock.calls).toEqual([[input], [input], [input]]);
    expect(submit).toHaveBeenCalledOnce();
    expect(userMessages()[0]?.inputDelivery).toBeUndefined();
  });

  it.each([
    ["new", { status: 404, code: "input_not_found" }],
    ["existing", { status: 404 }],
    ["existing", { status: 409, code: "input_target_changed" }],
    ["existing", { status: 409, code: "request_conflict" }],
  ] as const)("retains uncertain %s receipt on failed verification %o", async (kind, failure) => {
    if (kind === "existing") existing();
    submit.mockRejectedValue({ status: 503 });
    lookup.mockRejectedValue(failure);
    const first = sendDraft("可能已送达");
    await expect(first.completion).resolves.toBe("failed");
    await expect(useConversationStore.getState().retryInput(first.messageId)).resolves.toBe("failed");
    const second = sendDraft("不能越过未确认的输入");
    await second.completion;
    expect(submit).toHaveBeenCalledOnce();
    expect(lookup.mock.calls.every(([input]) => input === submit.mock.calls[0]![0])).toBe(true);
    expect(userMessages()[0]?.inputDelivery).toBe("unknown");
    expect(useConversationStore.getState().restoreInputDraft(first.messageId)).toBe(false);
  });

  it("rechecks pending submissions without reposting on automatic calibration, even on confirmed absence", async () => {
    existing();
    submit.mockRejectedValueOnce({ status: 503 });
    lookup.mockRejectedValueOnce({ status: 503 }).mockRejectedValue({ status: 404, code: "input_not_found" });
    await sendDraft("等我确认").completion;
    await useConversationStore.getState().calibrateRuns();
    await vi.waitFor(() => expect(lookup).toHaveBeenCalledTimes(2));
    expect(submit).toHaveBeenCalledOnce();
    expect(userMessages()[0]?.inputDelivery).toBe("unknown");
  });

  it("shares an in-flight lookup between calibration and manual retry", async () => {
    existing();
    submit.mockRejectedValueOnce({ status: 503 });
    const gate = deferred<Receipt>();
    lookup.mockRejectedValueOnce({ status: 503 }).mockReturnValue(gate.promise);
    const sent = sendDraft("一份回执");
    await sent.completion;
    await useConversationStore.getState().calibrateRuns();
    const retry = useConversationStore.getState().retryInput(sent.messageId);
    gate.resolve(receipt(submit.mock.calls[0]![0]));
    await expect(retry).resolves.toBe("completed");
    expect(lookup).toHaveBeenCalledTimes(2);
    expect(submit).toHaveBeenCalledOnce();
  });

  it("does not transfer an uncertain request to a replacement with the same ID", async () => {
    existing();
    submit.mockRejectedValueOnce({ status: 503 });
    lookup.mockRejectedValueOnce({ status: 503 });
    const first = sendDraft("只交给旧会话");
    await first.completion;
    selectStartupChatTarget({ kind: "existing", sessionId: first.sessionId, createdAt: "replacement" });
    lookup.mockRejectedValueOnce({ status: 404, code: "input_not_found" });
    await expect(useConversationStore.getState().retryInput(first.messageId)).resolves.toBe("failed");
    expect(lookup).toHaveBeenLastCalledWith(submit.mock.calls[0]![0]);
    expect(submit).toHaveBeenCalledOnce();
    expect(useDraftStore.getState().submissions[first.messageId]).toBeDefined();
  });

  it("does not attach an old receipt to a cached replacement after navigating away", async () => {
    existing();
    const gate = deferred<Receipt>();
    submit.mockReturnValueOnce(gate.promise);
    const sent = sendDraft("原会话内容");
    const old = useConversationStore.getState().sessionViews[sent.sessionId];
    expect(old.createdAt).toBe(createdAt);
    selectStartupChatTarget({ kind: "new" });
    useConversationStore.setState({
      currentSessionId: null, messages: [],
      sessionViews: { [sent.sessionId]: { ...old, createdAt: "replacement", messages: [] } },
    });
    gate.resolve(receipt(submit.mock.calls[0]![0]));
    await sent.completion;
    expect(useConversationStore.getState().sessionViews[sent.sessionId]?.messages).toEqual([]);
    expect(runsApi.get).not.toHaveBeenCalled();
  });

  it("never accepts a conflicting push or steals its input adoption", async () => {
    existing();
    submit.mockRejectedValueOnce({ status: 503 });
    const sent = sendDraft("只核实这条输入");
    await sent.completion;
    useConversationStore.getState().applyRunEvents(sent.sessionId, sent.runId, [
      { type: "input_received", text: "只核实这条输入", message_id: sent.messageId, session_created_at: "other" },
      { type: "input_applied", message_ids: [sent.messageId] },
    ]);
    expect(userMessages()).toMatchObject([{ inputDelivery: "unknown" }]);
    expect(useDraftStore.getState().submissions[sent.messageId]).toBeDefined();
    await vi.waitFor(() => expect(lookup).toHaveBeenCalledTimes(2));
    lookup.mockResolvedValueOnce(receipt(submit.mock.calls[0]![0], "original-owner"));
    await useConversationStore.getState().retryInput(sent.messageId);
    expect(userMessages()).toMatchObject([{ inputStatus: "received", runId: "original-owner" }]);
    expect(submit).toHaveBeenCalledOnce();
  });

  it("does not submit the queued second message until the original creation is confirmed", async () => {
    submit.mockRejectedValueOnce({ status: 503 });
    const first = sendDraft("第一条");
    const second = sendDraft("第二条");
    await expect(first.completion).resolves.toBe("failed");
    await expect(second.completion).resolves.toBe("rejected");
    expect(submit).toHaveBeenCalledOnce();
    lookup.mockResolvedValueOnce(receipt(submit.mock.calls[0]![0]));
    await expect(useConversationStore.getState().retryInput(second.messageId)).resolves.toBe("completed");
    expect(submit.mock.calls[1]![0]).toMatchObject({
      messageId: second.messageId, inputTarget: { kind: "existing", purpose: "ordinary", createdAt },
    });
    expect(useDraftStore.getState().submissions).toEqual({});
  });

  it("retains the immutable rich request and adoption while an interjection awaits receipt", async () => {
    existing();
    const post = deferred<Receipt>();
    const ack = deferred<Receipt>();
    submit.mockReturnValueOnce(post.promise);
    lookup.mockReturnValueOnce(ack.promise);
    const attachment = {
      draftId: "draft-1", expiresAt: createdAt, contentUrl: "draft://draft-1",
      attachment: { assetId: "image", kind: "image" as const, displayName: "1.png", mediaType: "image/png", sizeBytes: 42, sha256: "hash" },
    };
    const reference = {
      referenceId: "ref", quotedText: "原文", sourceRole: "assistant" as const, availability: "available" as const,
      source: { kind: "session_message" as const, messageEventUuid: "earlier", textBlockId: "part", externalSourceKey: null },
      locator: { kind: "whole_message" as const, coordinateSpace: null, start: null, end: null },
    };
    const sent = useConversationStore.getState().send("还请看这张图", [attachment], [reference]);
    if (!sent.accepted) throw new Error("expected accepted input");
    const original = submit.mock.calls[0]![0];
    attachment.contentUrl = "draft://changed";
    reference.quotedText = "改写";
    useConversationStore.getState().applyRunEvents(sent.sessionId, "owner", [
      { type: "input_received", message_id: sent.messageId, text: original.text, session_created_at: createdAt },
      { type: "input_applied", message_ids: [sent.messageId] },
    ]);
    expect(lookup).toHaveBeenCalledWith(original);
    expect(original.attachments?.[0].contentUrl).toBe("draft://draft-1");
    expect(original.references?.[0].quotedText).toBe("原文");
    ack.resolve(receipt(original, "owner"));
    await expect(sent.completion).resolves.toBe("completed");
    expect(userMessages()).toMatchObject([{ id: sent.messageId, runId: "owner", inputStatus: "applied" }]);
    post.resolve(receipt(original, "owner"));
    expect(submit).toHaveBeenCalledOnce();
  });

  it("does not use a late POST response or a late query result to accept on the next runtime", async () => {
    existing();
    const post = deferred<Receipt>();
    const ack = deferred<Receipt>();
    submit.mockReturnValueOnce(post.promise);
    lookup.mockReturnValueOnce(ack.promise);
    useConversationStore.getState().observeRuntimeIdentity("a");
    const first = sendDraft("状态未确认");
    const input = submit.mock.calls[0]![0];
    useConversationStore.getState().observeRuntimeIdentity("b");
    post.resolve(receipt(input));
    await vi.waitFor(() => expect(lookup).toHaveBeenCalledOnce());
    useConversationStore.getState().observeRuntimeIdentity("c");
    ack.resolve(receipt(input));
    await expect(first.completion).resolves.toBe("failed");
    expect(userMessages()).toMatchObject([{ id: first.messageId, inputDelivery: "unknown" }]);
    expect(useDraftStore.getState().submissions[first.messageId]?.text).toBe(input.text);
    expect(submit).toHaveBeenCalledOnce();
  });

  it("does not wait on a disconnected POST when the new runtime can verify the message", async () => {
    existing();
    const post = deferred<Receipt>();
    submit.mockReturnValueOnce(post.promise);
    useConversationStore.getState().observeRuntimeIdentity("before");
    const sent = sendDraft("旧请求还未结束");
    lookup.mockResolvedValueOnce(receipt(submit.mock.calls[0]![0]));
    await useConversationStore.getState().calibrateRuns();
    expect(lookup).not.toHaveBeenCalled();
    useConversationStore.getState().observeRuntimeIdentity("after");
    await useConversationStore.getState().calibrateRuns();
    await vi.waitFor(() => expect(lookup).toHaveBeenCalledOnce());
    await expect(sent.completion).resolves.toBe("completed");
    post.reject({ status: 409 });
    expect(userMessages()).toMatchObject([{ id: sent.messageId, inputStatus: "received" }]);
    expect(submit).toHaveBeenCalledOnce();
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

  it("does not restart a stopped turn when checking an interjection, but allows an explicit successor", async () => {
    const first = sendDraft("主任务");
    await first.completion;
    const gate = deferred<Receipt>();
    submit.mockRejectedValueOnce({ status: 503 });
    lookup.mockReturnValueOnce(gate.promise);
    const next = sendDraft("只给当前任务的补充");
    await vi.waitFor(() => expect(lookup).toHaveBeenCalledOnce());
    vi.mocked(runsApi.cancel).mockResolvedValueOnce({
      result: "accepted", run: { ...useConversationStore.getState().runSnapshots[first.runId]!, version: 2 },
    });
    await useConversationStore.getState().stop();
    const later = sendDraft("这是新的任务");
    gate.reject({ status: 404, code: "input_not_found" });
    await expect(next.completion).resolves.toBe("rejected");
    await expect(later.completion).resolves.toBe("completed");
    expect(submit.mock.calls.map(([input]) => input.messageId)).toEqual([first.messageId, next.messageId, later.messageId]);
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
