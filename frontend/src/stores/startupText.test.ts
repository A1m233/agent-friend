import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setModelCatalogForTests } from "@/lib/model-config";
import { chatInputsApi, type ChatInput, type InputReceipt, runsApi } from "@/services";
import { sessionsApi, type SessionComposerState } from "@/services/api/sessions";
import { http } from "@/services/http";
import type { SessionDetail } from "@/types/meta";
import { openComposerSession, resetComposerSession, useComposerSessionStore } from "./composerSession";
import { useConnectionStore } from "./connection";
import { resetConversationCoordinatorsForTests, useConversationStore } from "./conversation";
import { HOME_DRAFT_KEY, useDraftStore } from "./drafts";
import { selectStartupChatTarget } from "./startupChatTarget";
import { advanceStartupText, dismissStartupText, failWaitingText, queueStartupText, restoreStartupDraft, useStartupTextStore } from "./startupText";
import { useVoiceStore } from "./voice";

const { desktop } = vi.hoisted(() => ({ desktop: vi.fn(() => false) }));
vi.mock("@/utils/tauri", () => ({ isTauri: desktop }));

const model = "kimi/test";
const original = "2026-12-12T07:08:09.123456+00:00";
const config: SessionComposerState = { session_id: "original", model, reasoningPreset: "none", read_only: false,
  created_at: original, navigation_visible: true, supports_input_target: true, approval_mode: "per_request", approval_mode_version: 0 };

function receipt(input: ChatInput): InputReceipt {
  return { sessionId: input.threadId, messageId: input.messageId, ownerRunId: input.runId, accepted: true, previousEventId: null };
}

function chooseOriginal() {
  selectStartupChatTarget({ kind: "existing", sessionId: "original", createdAt: original });
  useConversationStore.setState({ currentSessionId: "original" });
}

function later<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { resolve, reject, promise };
}

beforeEach(() => {
  desktop.mockReturnValue(true);
  resetConversationCoordinatorsForTests();
  useConversationStore.setState({ ...useConversationStore.getInitialState(), runCalibrationPhase: "ready",
    currentModel: model, currentReasoningPreset: "none" });
  useDraftStore.setState(useDraftStore.getInitialState());
  useStartupTextStore.setState(useStartupTextStore.getInitialState());
  useVoiceStore.setState({ sessionId: null, sessionCreatedAt: null, phase: "idle" });
  useConnectionStore.setState({ status: "online" });
  setModelCatalogForTests({ schemaVersion: 1, catalogRevision: "startup-test",
    providers: [{ id: "kimi", label: "Kimi", credentialGroup: null, defaultChatModel: model, defaultMemoryModel: model,
      models: [{ id: model, label: "test", routeId: "test", transportProfile: "test", processingProfile: "test",
        capabilities: { inputModalities: ["text"], acceptedMediaTypes: [], maxAttachmentBytes: 0, maxTotalAttachmentBytes: 0,
          maxAttachmentsPerTurn: 0, attachments: false, toolCalling: false, parallelToolCalls: false,
          structuredOutput: false, multimodalToolResults: false } }] }] });
  vi.spyOn(runsApi, "get").mockRejectedValue({ status: 404 });
  vi.spyOn(sessionsApi, "composer").mockResolvedValue(config);
  vi.spyOn(sessionsApi, "cancelPreparation").mockImplementation(async id => ({ session_id: id, state: "idle" as const }));
  chooseOriginal();
});
afterEach(async () => { await resetComposerSession(); vi.restoreAllMocks(); });

async function restoreWithPendingSend() {
  const page = later<SessionDetail>();
  const reply = later<InputReceipt>();
  const history = vi.spyOn(sessionsApi, "get").mockReturnValue(page.promise);
  const submit = vi.spyOn(chatInputsApi, "submit").mockReturnValue(reply.promise);
  vi.spyOn(sessionsApi, "getApprovalMode").mockResolvedValue(config);
  vi.spyOn(sessionsApi, "preparation").mockResolvedValue({ session_id: "original", state: "ready" });
  expect(queueStartupText("新消息", "original")).toBe(true);
  const opening = useConversationStore.getState().openSession("original", { remember: false, verifiedComposer: config });
  expect(history).toHaveBeenCalledOnce();
  await advanceStartupText();
  expect(submit).toHaveBeenCalledOnce();
  const input = submit.mock.calls[0]![0];
  const previous = { type: "user_message", uuid: "before", ts: original, payload: { content: "旧消息" } };
  const ack = { ...receipt(input), sessionCreatedAt: original, previousEventId: previous.uuid };
  return { page, reply, history, opening, previous, input, ack };
}

describe("startup text consent and durable delivery", () => {
  it.each(["accepted", "rejected", "recreated"])("reads the first page only once while a startup POST is pending (%s)", async (outcome) => {
    const { page, reply, history, opening, previous, input, ack } = await restoreWithPendingSend();
    page.resolve({ session_id: "original", active_events: [previous] });
    expect(await opening).toBe(true);
    expect(history).toHaveBeenCalledOnce();
    expect(useConversationStore.getState().messages.map(row => row.id)).toEqual(["before"]);
    expect(useStartupTextStore.getState().entry).toMatchObject({
      phase: "submitting", preview: { id: input.messageId, blocks: [{ text: input.text }] },
    });
    if (outcome === "accepted") {
      reply.resolve(ack);
      await vi.waitFor(() => expect(useStartupTextStore.getState().entry).toBeNull());
      expect(useConversationStore.getState().messages.map(row => row.id)).toEqual(["before", input.messageId]);
    } else {
      if (outcome === "recreated") {
        selectStartupChatTarget({ kind: "existing", sessionId: input.threadId, createdAt: original.replace("456", "457") });
      }
      reply.reject({ status: 409 });
      await vi.waitFor(() => expect(useStartupTextStore.getState().entry?.phase).toBe("failed"));
      expect(useConversationStore.getState().messages.map(row => row.id)).toEqual(["before"]);
      if (outcome === "recreated") {
        expect(restoreStartupDraft()).toBe(false);
        expect(useStartupTextStore.getState().entry?.text).toBe(input.text);
        chooseOriginal();
      }
      expect(restoreStartupDraft()).toBe(true);
      expect(useDraftStore.getState().workspaces.original?.text).toBe(input.text);
    }
    expect(history).toHaveBeenCalledOnce();
  });

  it.each(["HTTP", "push"])("refreshes an in-flight history page once after actual %s confirmation", async (source) => {
    const { page, reply, history, opening, previous, input, ack } = await restoreWithPendingSend();
    if (source === "push") {
      useConversationStore.getState().applyRunEvents(input.threadId, input.runId, [{
        type: "input_received", message_id: input.messageId, run_id: input.runId, text: input.text,
      }]);
    } else reply.resolve(ack);
    await vi.waitFor(() => expect(useStartupTextStore.getState().entry).toBeNull());
    expect(useConversationStore.getState().messages.map(row => row.id)).toEqual([input.messageId]);
    history.mockResolvedValue({ session_id: "original", active_events: [previous, {
      type: "user_message", uuid: input.messageId, ts: original, payload: { content: input.text },
      meta: { run_id: input.runId, input_status: "received" },
    }] });
    page.resolve({ session_id: "original", active_events: [previous] });
    expect(await opening).toBe(true);
    reply.resolve(ack);
    expect(history).toHaveBeenCalledTimes(2);
    expect(useConversationStore.getState().messages.map(row => row.id)).toEqual(["before", input.messageId]);
  });

  it("lets a queued send start recovery and observes it without a speculative POST", async () => {
    const reply = later<InputReceipt>();
    const submit = vi.spyOn(chatInputsApi, "submit").mockReturnValue(reply.promise);
    const prepare = vi.spyOn(sessionsApi, "prepare").mockResolvedValue({ session_id: "original", state: "preparing" });
    const poll = vi.spyOn(sessionsApi, "preparation").mockResolvedValue({ session_id: "original", state: "ready" });
    expect(queueStartupText("第一条", "original")).toBe(true);
    openComposerSession("original", vi.fn(), config);
    await vi.waitFor(() => expect(useComposerSessionStore.getState().phase).toBe("preparing"));
    expect(prepare).not.toHaveBeenCalled();
    await advanceStartupText();
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    expect(poll).not.toHaveBeenCalled();
    reply.resolve(receipt(submit.mock.calls[0]![0]));
    await vi.waitFor(() => expect(useComposerSessionStore.getState().phase).toBe("ready"));
    expect(poll).toHaveBeenCalledTimes(1);
    expect(prepare).not.toHaveBeenCalled();
    expect(submit).toHaveBeenCalledTimes(1);
  });

  it("does not hold preparation for another session or a recreated target", async () => {
    const prepare = vi.spyOn(sessionsApi, "prepare").mockImplementation(async id => ({ session_id: id, state: "ready" as const }));
    expect(queueStartupText("只发给原会话", "original")).toBe(true);
    openComposerSession("other", vi.fn(), { ...config, session_id: "other" });
    await vi.waitFor(() => expect(useComposerSessionStore.getState().phase).toBe("ready"));
    openComposerSession("original", vi.fn(), { ...config, created_at: "2026-12-13T07:08:09+00:00" });
    await vi.waitFor(() => expect(useComposerSessionStore.getState().phase).toBe("ready"));
    expect(prepare.mock.calls.map(([sessionId]) => sessionId)).toEqual(["other", "original"]);
    expect(useStartupTextStore.getState().entry?.phase).toBe("waiting");
  });

  it("resumes optional preparation after a failed send only for the still-open composer", async () => {
    const prepare = vi.spyOn(sessionsApi, "prepare").mockImplementation(async id => ({ session_id: id, state: "ready" as const }));
    const poll = vi.spyOn(sessionsApi, "preparation").mockResolvedValue({ session_id: "original", state: "idle" });
    expect(queueStartupText("第一条", "original")).toBe(true);
    openComposerSession("original", vi.fn(), config);
    await vi.waitFor(() => expect(useComposerSessionStore.getState().phase).toBe("preparing"));
    await resetComposerSession();
    openComposerSession("original", vi.fn(), config);
    await vi.waitFor(() => expect(useComposerSessionStore.getState().phase).toBe("preparing"));
    expect(prepare).not.toHaveBeenCalled();
    failWaitingText(useStartupTextStore.getState().entry!, "未发送");
    await vi.waitFor(() => expect(useComposerSessionStore.getState().phase).toBe("ready"));
    expect(poll).toHaveBeenCalledTimes(1);
    expect(prepare).toHaveBeenCalledTimes(1);
    expect(useStartupTextStore.getState().entry).toMatchObject({ phase: "failed", text: "第一条" });
  });

  it("only releases a pending message after a confirmed failure, even with an in-flight target check", async () => {
    const submit = vi.spyOn(chatInputsApi, "submit");
    selectStartupChatTarget({ kind: "unresolved" });
    expect(queueStartupText("原文", "original")).toBe(false);
    chooseOriginal();
    expect(queueStartupText("原文", "original")).toBe(true);
    expect(queueStartupText("原文", "original")).toBe(false);
    const gate = later<SessionComposerState>();
    vi.mocked(sessionsApi.composer).mockReturnValueOnce(gate.promise);
    const checking = advanceStartupText();
    useDraftStore.getState().setText("original", "新草稿");
    const originalInput = useStartupTextStore.getState().entry!;
    dismissStartupText();
    expect(restoreStartupDraft()).toBe(false);
    expect(useStartupTextStore.getState().entry).toBe(originalInput);
    failWaitingText(originalInput, "对话服务启动失败");
    gate.resolve(config);
    await checking;
    expect(submit).not.toHaveBeenCalled();
    expect(useConversationStore.getState().runSnapshots).toEqual({});
    expect(restoreStartupDraft()).toBe(false);
    expect(useDraftStore.getState().workspaces.original?.text).toBe("新草稿");
    useDraftStore.getState().setText("original", "");
    expect(restoreStartupDraft()).toBe(true);
    expect(useDraftStore.getState().workspaces.original?.text).toBe("原文");
  });

  it("delivers once to the frozen target after navigation, while optional preparation is pending", async () => {
    const reply = later<InputReceipt>();
    const submit = vi.spyOn(chatInputsApi, "submit").mockReturnValue(reply.promise);
    const lookup = vi.spyOn(chatInputsApi, "targetedReceipt");
    useConnectionStore.setState({ status: "offline" });
    useComposerSessionStore.setState({ sessionId: "original", configuration: config, phase: "preparing" });
    expect(queueStartupText("原文", "original")).toBe(true);
    const ids = useStartupTextStore.getState().entry!;
    await advanceStartupText();
    expect(submit).not.toHaveBeenCalled();
    useConversationStore.setState({ currentSessionId: "other" });
    useDraftStore.getState().setText("other", "新的草稿");
    useConnectionStore.setState({ status: "online" });
    await Promise.all([advanceStartupText(), advanceStartupText()]);
    expect(sessionsApi.composer).not.toHaveBeenCalled();
    dismissStartupText();
    expect(restoreStartupDraft()).toBe(false);
    expect(useStartupTextStore.getState().entry?.phase).toBe("submitting");
    expect(submit).toHaveBeenCalledTimes(1);
    const input = submit.mock.calls[0]![0];
    expect(input).toMatchObject({ text: "原文", threadId: "original", runId: ids.runId, messageId: ids.messageId,
      inputTarget: { kind: "existing", createdAt: original } });
    useConversationStore.getState().applyRunEvents("original", input.runId, [{
      type: "input_received", message_id: input.messageId, run_id: input.runId, text: input.text,
    }]);
    expect(useStartupTextStore.getState().entry).toBeNull();
    reply.reject({ status: 503 });
    await Promise.resolve();
    expect(lookup).not.toHaveBeenCalled();
    expect(submit).toHaveBeenCalledOnce();
    expect(useConversationStore.getState().currentSessionId).toBe("other");
    expect(useDraftStore.getState().workspaces.other?.text).toBe("新的草稿");
  });

  it.each(["recreated", "readonly", "legacy", "hidden", "voice"])("preserves the text when the target is %s", async (situation) => {
    const submit = vi.spyOn(chatInputsApi, "submit");
    expect(queueStartupText("保留", "original")).toBe(true);
    vi.mocked(sessionsApi.composer).mockResolvedValue({ ...config,
      created_at: situation === "recreated" ? original.replace("456", "457") : original,
      read_only: situation === "readonly", supports_input_target: situation !== "legacy", navigation_visible: situation !== "hidden" });
    if (situation === "voice") useVoiceStore.setState({ sessionId: "original", phase: "dialing" });
    await advanceStartupText();
    expect(submit).not.toHaveBeenCalled();
    expect(useStartupTextStore.getState().entry).toMatchObject({ phase: "failed", text: "保留" });
  });

  it("shares the original restore read and keeps the draft if startup fails", async () => {
    selectStartupChatTarget({ kind: "existing", sessionId: "original", createdAt: original }, "original");
    const submit = vi.spyOn(chatInputsApi, "submit");
    expect(queueStartupText("等恢复", "original")).toBe(true);
    await advanceStartupText();
    expect(sessionsApi.composer).not.toHaveBeenCalled();
    failWaitingText(useStartupTextStore.getState().entry!, "安装完整性验证失败");
    chooseOriginal();
    await advanceStartupText();
    expect(submit).not.toHaveBeenCalled();
    expect(restoreStartupDraft()).toBe(true);
    expect(useDraftStore.getState().workspaces.original?.text).toBe("等恢复");
  });

  it.each(["HTTP", "push"])("keeps a confirmed new conversation usable when the first history read fails after %s", async (source) => {
    selectStartupChatTarget({ kind: "new" });
    useConversationStore.setState({ currentSessionId: null });
    const post = later<InputReceipt>();
    const submit = vi.spyOn(chatInputsApi, "submit").mockReturnValue(post.promise);
    const page = later<Awaited<ReturnType<typeof sessionsApi.get>>>();
    const history = vi.spyOn(sessionsApi, "get").mockReturnValue(page.promise);
    vi.spyOn(sessionsApi, "prepare").mockImplementation(async (id) => ({ session_id: id, state: "ready" as const }));
    vi.spyOn(sessionsApi, "getApprovalMode").mockImplementation(async (id) => ({ ...config, session_id: id }));
    expect(queueStartupText("第一句", HOME_DRAFT_KEY)).toBe(true);
    const entry = useStartupTextStore.getState().entry!;
    vi.mocked(sessionsApi.composer).mockResolvedValue({ ...config, session_id: entry.sessionId });
    await advanceStartupText();
    await vi.waitFor(() => expect(submit).toHaveBeenCalledOnce());
    const ack = { ...receipt(submit.mock.calls[0]![0]), sessionCreatedAt: original };
    if (source === "push") {
      vi.spyOn(chatInputsApi, "targetedReceipt").mockResolvedValue(ack);
      useConversationStore.getState().applyRunEvents(entry.sessionId, entry.runId, [{
        type: "input_received", message_id: entry.messageId, run_id: entry.runId, text: entry.text,
      }]);
    } else post.resolve(ack);
    await vi.waitFor(() => expect(history).toHaveBeenCalledOnce());
    expect(useComposerSessionStore.getState().phase).toBe("ready");
    const beforePage = useStartupTextStore.getState().entry;
    const owner = { run_id: ack.ownerRunId, reply_to_user_message_id: entry.messageId, assistant_segment_id: "answer" };
    useConversationStore.getState().applyRunEvents(entry.sessionId, ack.ownerRunId, [
      { type: "assistant_segment_started", ...owner },
      { type: "text_delta", ...owner, message_id: "block", text: "已开始" },
    ]);
    page.reject({ code: "history_changed", status: 409 });
    post.resolve(ack);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(useStartupTextStore.getState().entry).toBeNull();
    expect(beforePage).toBeNull();
    const chat = useConversationStore.getState();
    expect(chat.currentSessionId).toBe(entry.sessionId);
    expect(chat.historyLoading).toBe(false);
    expect(chat.messages).toMatchObject([{
      role: "user", id: entry.messageId, runId: ack.ownerRunId, inputStatus: "received",
    }, { role: "assistant", assistantSegmentId: "answer", blocks: [{ kind: "text", text: "已开始" }] }]);
    expect(chat.messages[0]?.inputDelivery).toBeUndefined();
    expect(submit).toHaveBeenCalledOnce();
    expect(sessionsApi.composer).toHaveBeenCalledOnce();
  });

  it("keeps the new view and its draft when the previous explicitly new target receives a delayed ACK", async () => {
    const reply = later<InputReceipt>();
    const submit = vi.spyOn(chatInputsApi, "submit").mockReturnValue(reply.promise);
    const open = vi.spyOn(useConversationStore.getState(), "openSession");
    selectStartupChatTarget({ kind: "new" });
    useConversationStore.setState({ currentSessionId: null });
    expect(queueStartupText("第一份", HOME_DRAFT_KEY)).toBe(true);
    await advanceStartupText();
    selectStartupChatTarget({ kind: "new" });
    useDraftStore.getState().setText(HOME_DRAFT_KEY, "另一份");
    reply.resolve(receipt(submit.mock.calls[0]![0]));
    await vi.waitFor(() => expect(useStartupTextStore.getState().entry).toBeNull());
    expect(open).not.toHaveBeenCalled();
    expect(useDraftStore.getState().workspaces[HOME_DRAFT_KEY]?.text).toBe("另一份");
  });

  it("does not move a later draft into a recreated session when push confirms new input before HTTP", async () => {
    const reply = later<InputReceipt>();
    const submit = vi.spyOn(chatInputsApi, "submit").mockReturnValue(reply.promise);
    const lookup = vi.spyOn(chatInputsApi, "targetedReceipt").mockImplementation(async (input) => ({
      ...receipt(input), sessionCreatedAt: original,
    }));
    const open = vi.spyOn(useConversationStore.getState(), "openSession");
    selectStartupChatTarget({ kind: "new" });
    useConversationStore.setState({ currentSessionId: null });
    expect(queueStartupText("开新对话", HOME_DRAFT_KEY)).toBe(true);
    const ids = useStartupTextStore.getState().entry!;
    vi.mocked(sessionsApi.composer).mockResolvedValue({
      ...config, session_id: ids.sessionId, created_at: original.replace("456", "457"),
    });
    await advanceStartupText();
    useDraftStore.getState().setText(HOME_DRAFT_KEY, "稍后继续");
    useConversationStore.getState().applyRunEvents(ids.sessionId, ids.runId, [{
      type: "input_received", message_id: ids.messageId, run_id: ids.runId, text: ids.text,
    }]);
    await vi.waitFor(() => expect(useStartupTextStore.getState().entry).toMatchObject({
      phase: "received", reason: "已收件，暂时无法打开原对话",
    }));
    reply.resolve(receipt(submit.mock.calls[0]![0]));
    expect(lookup).toHaveBeenCalledOnce();
    expect(submit).toHaveBeenCalledOnce();
    expect(open).not.toHaveBeenCalled();
    expect(useDraftStore.getState().workspaces[HOME_DRAFT_KEY]?.text).toBe("稍后继续");
  });

  it("resubmits the same guarded input after a missing receipt for an existing session", async () => {
    expect(queueStartupText("保留原文", "original")).toBe(true);
    const { sessionId, messageId, runId } = useStartupTextStore.getState().entry!;
    const post = vi.spyOn(http, "post")
      .mockRejectedValueOnce({ status: 503 })
      .mockRejectedValueOnce({ status: 404, code: "input_not_found" })
      .mockResolvedValueOnce({
        accepted: true, sessionId, messageId, ownerRunId: runId, sessionCreatedAt: original, previousEventId: null,
      });

    await advanceStartupText();
    await vi.waitFor(() => expect(useStartupTextStore.getState().entry).toBeNull());
    expect(post.mock.calls.map(([path]) => path)).toEqual([
      "/ag-ui/input/targeted", "/ag-ui/input/targeted/receipt", "/ag-ui/input/targeted",
    ]);
    const body = post.mock.calls[0]![1];
    expect(body).toMatchObject({
      threadId: "original", runId, messages: [{ id: messageId, content: "保留原文" }],
      forwardedProps: { inputTarget: { kind: "existing", createdAt: original } },
    });
    expect(post.mock.calls.map(([, data]) => data)).toEqual([body, body, body]);
  });

  it("submits a queued startup text once without requiring or scheduling a warm-up", async () => {
    const submit = vi.spyOn(chatInputsApi, "submit").mockImplementation(async input => ({
      ...receipt(input), sessionCreatedAt: original,
    }));
    const prepare = vi.spyOn(sessionsApi, "prepare").mockResolvedValue({ session_id: "original", state: "preparing" });
    const poll = vi.spyOn(sessionsApi, "preparation").mockResolvedValue({ session_id: "original", state: "idle" });
    expect(queueStartupText("准备中", "original")).toBe(true);
    useConversationStore.getState().refreshComposer({ ...config, supports_ordinary_input_target: true });
    expect(useComposerSessionStore.getState().phase).toBe("configured");
    await Promise.all([advanceStartupText(), advanceStartupText()]);
    await vi.waitFor(() => expect(useStartupTextStore.getState().entry).toBeNull());
    expect(submit).toHaveBeenCalledOnce();
    expect(submit.mock.calls[0]![0].inputTarget).toEqual({ kind: "existing", createdAt: original });
    expect(prepare).not.toHaveBeenCalled();
    expect(poll).not.toHaveBeenCalled();
  });

  it("does not enable receipt for a recreated session even when ordinary input is supported", () => {
    useConversationStore.getState().refreshComposer({ ...config, supports_ordinary_input_target: true,
      created_at: original.replace("456", "457") });
    expect(useComposerSessionStore.getState().phase).toBe("failed");
    expect(useConversationStore.getState().send("原会话")).toEqual({ accepted: false, reason: "history-loading" });
  });

  it("keeps an explicitly opened archive writable after idle expiry, without making it a startup target", async () => {
    vi.useFakeTimers();
    try {
      selectStartupChatTarget({ kind: "unresolved" });
      const submit = vi.spyOn(chatInputsApi, "submit").mockImplementation(async input => ({
        ...receipt(input), sessionCreatedAt: original,
      }));
      const prepare = vi.spyOn(sessionsApi, "prepare").mockResolvedValue({ session_id: "original", state: "failed" });
      const poll = vi.spyOn(sessionsApi, "preparation").mockResolvedValue({ session_id: "original", state: "idle" });
      useConversationStore.getState().refreshComposer({ ...config, navigation_visible: false, supports_ordinary_input_target: true });
      await vi.advanceTimersByTimeAsync(20 * 60_000);
      expect(queueStartupText("不能自动发送", "original")).toBe(false);
      const result = useConversationStore.getState().send("继续聊");
      if (!result.accepted) throw new Error("expected local acceptance");
      await expect(result.completion).resolves.toBe("completed");
      expect(submit).toHaveBeenCalledOnce();
      expect(submit.mock.calls[0]![0]).toMatchObject({ text: "继续聊", threadId: "original",
        inputTarget: { kind: "existing", purpose: "ordinary", createdAt: original } });
      expect(prepare).not.toHaveBeenCalled();
      expect(poll).not.toHaveBeenCalled();
    } finally { vi.useRealTimers(); }
  });

  it("keeps the complete ordinary request on the guarded route while a draft expires", async () => {
    useConversationStore.getState().refreshComposer({ ...config, supports_ordinary_input_target: true });
    expect(useComposerSessionStore.getState().phase).toBe("configured");
    const post = vi.spyOn(http, "post")
      .mockRejectedValueOnce({ status: 503 })
      .mockRejectedValueOnce({ status: 404, code: "input_not_found" })
      .mockImplementationOnce(async (_path, data) => {
        const req = data as { runId: string; messages: { id: string }[] };
        return { accepted: true, sessionId: "original", sessionCreatedAt: original,
          ownerRunId: req.runId, messageId: req.messages[0].id, previousEventId: null };
      });
    const result = useConversationStore.getState().send("我补充一下", [{
      draftId: "p", expiresAt: original, contentUrl: "draft://p",
      attachment: { assetId: "file", kind: "document", mediaType: "text/plain", displayName: "file.txt",
        sizeBytes: 1, sha256: "sha" },
    }], [{
      referenceId: "q", quotedText: "原文", availability: "available", sourceRole: "user",
      source: { kind: "session_message", messageEventUuid: "src", textBlockId: "t", externalSourceKey: null },
      locator: { kind: "whole_message", coordinateSpace: null, start: null, end: null },
    }]);
    if (!result.accepted) throw new Error("expected local acceptance");
    await expect(result.completion).resolves.toBe("completed");
    expect(post.mock.calls.map(([path]) => path)).toEqual([
      "/ag-ui/input/targeted", "/ag-ui/input/targeted/receipt", "/ag-ui/input/targeted",
    ]);
    const body = post.mock.calls[0]![1];
    expect(body).toMatchObject({
      threadId: "original", runId: result.runId, messages: [{
        id: result.messageId, content: [{ type: "document", source: { value: "draft://p" } }, { text: "我补充一下" }],
      }],
      forwardedProps: {
        inputTarget: { kind: "existing", createdAt: original, purpose: "ordinary" },
        quotedTextReferences: [{ reference_id: "q", quoted_text: "原文", source: { message_event_uuid: "src" } }],
      },
    });
    expect(post.mock.calls.map(([, data]) => data)).toEqual([body, body, body]);
  });

  it("uses only guarded routes and never recreates a new session after an unknown receipt", async () => {
    selectStartupChatTarget({ kind: "new" });
    useConversationStore.setState({ currentSessionId: null });
    const post = vi.spyOn(http, "post").mockRejectedValueOnce({ status: 503 }).mockRejectedValue({ status: 404 });
    expect(queueStartupText("新建", HOME_DRAFT_KEY)).toBe(true);
    const ids = useStartupTextStore.getState().entry!;
    await advanceStartupText();
    await vi.waitFor(() => expect(useStartupTextStore.getState().entry?.phase).toBe("unknown"));
    await useConversationStore.getState().retryInput(ids.messageId);
    expect(post.mock.calls.map(([path]) => path)).toEqual([
      "/ag-ui/input/targeted", "/ag-ui/input/targeted/receipt", "/ag-ui/input/targeted/receipt",
    ]);
    const body = post.mock.calls[0]![1];
    expect(body).toMatchObject({ threadId: ids.sessionId, runId: ids.runId, forwardedProps: { inputTarget: { kind: "new" } } });
    expect(post.mock.calls.every(([, data]) => JSON.stringify(data) === JSON.stringify(body))).toBe(true);
  });

  it("checks voice ownership again before re-posting after a negative receipt", async () => {
    const post = vi.spyOn(http, "post").mockRejectedValueOnce({ status: 503 }).mockRejectedValueOnce({ status: 503 });
    const sent = useConversationStore.getState().send("重新核对");
    if (!sent.accepted) throw new Error("expected local acceptance");
    await expect(sent.completion).resolves.toBe("failed");
    post.mockRejectedValueOnce({ status: 404, code: "input_not_found" });
    useVoiceStore.setState({ sessionId: "original", sessionCreatedAt: original, phase: "dialing" });
    await expect(useConversationStore.getState().retryInput(sent.messageId)).resolves.toBe("failed");
    expect(post).toHaveBeenCalledTimes(3);

    // A call from a different incarnation with the same session ID does not own this target.
    useVoiceStore.setState({ sessionCreatedAt: "another" });
    post.mockRejectedValueOnce({ status: 404, code: "input_not_found" }).mockResolvedValueOnce({
      accepted: true, sessionId: sent.sessionId, messageId: sent.messageId,
      ownerRunId: sent.runId, sessionCreatedAt: original, previousEventId: null,
    });
    await expect(useConversationStore.getState().retryInput(sent.messageId)).resolves.toBe("completed");
    expect(post.mock.calls.map(([path]) => path)).toEqual([
      "/ag-ui/input/targeted", "/ag-ui/input/targeted/receipt", "/ag-ui/input/targeted/receipt",
      "/ag-ui/input/targeted/receipt", "/ag-ui/input/targeted",
    ]);
  });

  it("keeps the original text when an old Bridge does not implement guarded submission", async () => {
    selectStartupChatTarget({ kind: "new" });
    useConversationStore.setState({ currentSessionId: null });
    const post = vi.spyOn(http, "post").mockRejectedValue({ status: 404 });
    expect(queueStartupText("旧服务保留原文", HOME_DRAFT_KEY)).toBe(true);
    await advanceStartupText();
    await vi.waitFor(() => expect(useStartupTextStore.getState().entry?.phase).toBe("failed"));
    expect(restoreStartupDraft()).toBe(true);
    expect(useDraftStore.getState().workspaces[HOME_DRAFT_KEY]?.text).toBe("旧服务保留原文");
    expect(post.mock.calls.map(([path]) => path)).toEqual(["/ag-ui/input/targeted"]);
  });
});
