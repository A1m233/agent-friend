// @vitest-environment jsdom
import { act, createElement, Fragment } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { setModelCatalogForTests } from "@/lib/model-config";
import { useConversationStore } from "@/stores/conversation";
import { useDraftStore } from "@/stores/drafts";
import { useVoiceInputStore } from "@/stores/voiceInput";
import { Composer } from "./Composer";
import { findSenderTextarea } from "./chatSenderEditor";
import { StartupTextFeedback, useStartupPresentation, useStartupTextMode } from "./StartupTextStatus";
import { selectStartupChatTarget } from "@/stores/startupChatTarget";
import { useStartupTextStore } from "@/stores/startupText";
import { HOME_DRAFT_KEY } from "@/stores/drafts";
import { useConnectionStore } from "@/stores/connection";
import { sessionsApi } from "@/services/api/sessions";
import * as sessionUsage from "@/services/sessionUsage";

vi.hoisted(() => {
  Object.defineProperty(document, "adoptedStyleSheets", { value: [], configurable: true });
  CSSStyleSheet.prototype.replaceSync = () => {};
});
vi.mock("./SessionApprovalModeControl", () => ({ SessionApprovalModeControl: () => null }));
vi.mock("./ConversationModelSelector", () => ({ ConversationModelSelector: () => null }));
const voiceAction = vi.hoisted(() => vi.fn((_props: { onToggle: () => void }) => null));
vi.mock("./VoiceInputAction", () => ({ VoiceInputAction: voiceAction }));

it("releases the draft pin on session, workspace, voice and bridge changes without clearing text", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  const saved = useConversationStore.getState();
  const connection = useConnectionStore.getState();
  const voice = useVoiceInputStore.getState();
  useConversationStore.setState({ currentSessionId: "one", currentModel: "test-model", runCalibrationPhase: "ready" });
  useConnectionStore.setState({ status: "online" });
  useVoiceInputStore.setState({ prewarm: vi.fn() });
  vi.spyOn(document, "hasFocus").mockReturnValue(true);
  const release = vi.fn();
  const retain = vi.spyOn(sessionUsage, "retainSessionUsage").mockReturnValue(release);
  const prepare = vi.spyOn(sessionsApi, "prepare").mockImplementation(async id => ({ session_id: id, state: "preparing" as const }));
  vi.spyOn(sessionsApi, "cancelPreparation").mockImplementation(async id => ({ session_id: id, state: "idle" as const }));
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  const render = (active: boolean, disabled = false) =>
    act(async () => root.render(createElement(Composer, { draftUsageCreatedAt: active ? "created" : undefined, disabled })));
  const input = (text: string) => act(async () => {
    const textarea = findSenderTextarea(node.querySelector<HTMLElement>("t-chat-sender")!)!;
    textarea.value = text;
    textarea.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true }));
  });
  try {
    await render(true);
    expect(prepare).not.toHaveBeenCalled();
    await input("保留原文");
    expect(retain).toHaveBeenCalledExactlyOnceWith("one", "draft");
    await act(async () => useConversationStore.setState({ currentSessionId: "two" }));
    expect(release).toHaveBeenCalledOnce();
    expect(useDraftStore.getState().workspaces.one?.text).toBe("保留原文");
    await input("新的草稿");
    expect(retain).toHaveBeenLastCalledWith("two", "draft");
    await render(false);
    expect(release).toHaveBeenCalledTimes(2);
    await render(true);
    expect(prepare).toHaveBeenCalledTimes(2);
    await input("继续编辑");
    await render(true, true);
    expect(release).toHaveBeenCalledTimes(3);
    await render(true);
    await input("离线前");
    await act(async () => useConnectionStore.setState({ status: "offline" }));
    expect(release).toHaveBeenCalledTimes(4);
    await act(async () => useConnectionStore.setState({ status: "online" }));
    expect(prepare).toHaveBeenCalledTimes(4);
    expect(useDraftStore.getState().workspaces.two?.text).toBe("离线前");
  } finally {
    await act(async () => root.unmount());
    node.remove();
    useConversationStore.setState(saved);
    useConnectionStore.setState(connection);
    useVoiceInputStore.setState(voice);
    useDraftStore.setState(useDraftStore.getInitialState());
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it("defers speculative speech until the bridge is online and the chat is visible", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  const connection = useConnectionStore.getState();
  const voice = useVoiceInputStore.getState();
  const prewarm = vi.fn();
  const start = vi.fn();
  useConnectionStore.setState({ status: "unknown" });
  useVoiceInputStore.setState({ prewarm, start });
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  const show = (state: DocumentVisibilityState) => {
    visibility.mockReturnValue(state);
    document.dispatchEvent(new Event("visibilitychange"));
  };
  try {
    await act(async () => root.render(createElement(Composer)));
    const sender = node.querySelector<HTMLElement>("t-chat-sender")!;
    const focus = () => sender.dispatchEvent(new FocusEvent("focusin", { bubbles: true }));
    focus();
    expect(prewarm).not.toHaveBeenCalled();
    await act(async () => voiceAction.mock.lastCall![0].onToggle());
    expect(start).toHaveBeenCalledOnce();

    show("hidden");
    await act(async () => useConnectionStore.setState({ status: "online" }));
    focus();
    vi.advanceTimersByTime(25_000);
    expect(prewarm).not.toHaveBeenCalled();
    const idleTimers = vi.getTimerCount();
    show("visible");
    expect(prewarm).toHaveBeenCalledExactlyOnceWith("composer_active");
    vi.advanceTimersByTime(10_000);
    focus();
    expect(prewarm).toHaveBeenLastCalledWith("composer_focus");
    vi.advanceTimersByTime(15_000);
    expect(prewarm).toHaveBeenLastCalledWith("composer_renew");
    prewarm.mockClear();
    vi.advanceTimersByTime(6 * 25_000);
    expect(prewarm).toHaveBeenCalledTimes(5);
    expect(vi.getTimerCount()).toBe(idleTimers);
    focus();
    expect(vi.getTimerCount()).toBe(idleTimers + 1);
    prewarm.mockClear();
    show("hidden");
    vi.advanceTimersByTime(25_000);
    expect(prewarm).not.toHaveBeenCalled();
    show("visible");
    expect(prewarm).toHaveBeenCalledExactlyOnceWith("composer_active");
    await act(async () => useConnectionStore.setState({ status: "offline" }));
    prewarm.mockClear();
    focus();
    vi.advanceTimersByTime(25_000);
    expect(prewarm).not.toHaveBeenCalled();
    await act(async () => useConnectionStore.setState({ status: "online" }));
    expect(prewarm).toHaveBeenCalledExactlyOnceWith("composer_active");
    await act(async () => root.render(null));
    show("hidden");
    show("visible");
    vi.advanceTimersByTime(25_000);
    expect(prewarm).toHaveBeenCalledOnce();
  } finally {
    await act(async () => root.unmount());
    node.remove();
    useConnectionStore.setState(connection);
    useVoiceInputStore.setState(voice);
    visibility.mockRestore();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});

it("keeps an unresolved home draft editable and shows only the ordinary wait after sending", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  const saved = useConversationStore.getState();
  const voice = useVoiceInputStore.getState();
  const send = vi.fn();
  useVoiceInputStore.setState({ prewarm: vi.fn() });
  useConversationStore.setState({ currentSessionId: null, runCalibrationPhase: "ready", send });
  const connection = useConnectionStore.getState();
  useConnectionStore.setState({ status: "online" });
  selectStartupChatTarget({ kind: "unresolved" });
  setModelCatalogForTests({ schemaVersion: 1, catalogRevision: "ready", providers: [] });
  useDraftStore.getState().setText(HOME_DRAFT_KEY, "打开之后的第一句话");
  function Surface() {
    const startupMode = useStartupTextMode();
    const sendUnavailable = useConnectionStore((state) => state.status !== "online");
    const { visible, detached } = useStartupPresentation();
    return createElement(Fragment, null, visible && createElement(StartupTextFeedback, { entry: visible }),
      detached && createElement(StartupTextFeedback, { entry: detached, detached: true }),
      createElement(Composer, { sendUnavailable, startupMode }));
  }
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  try {
    await act(async () => root.render(createElement(Surface)));
    const textarea = findSenderTextarea(node.querySelector<HTMLElement>("t-chat-sender")!)!;
    const pressEnter = () => textarea.dispatchEvent(new KeyboardEvent("keydown",
      { key: "Enter", bubbles: true, composed: true, cancelable: true }));
    expect(textarea.disabled).toBe(false);
    await act(async () => { pressEnter(); });
    expect(useStartupTextStore.getState().entry).toBe(null);
    expect(send).not.toHaveBeenCalled();
    await act(async () => {
      useConnectionStore.setState({ status: "offline" });
      setModelCatalogForTests(null);
      selectStartupChatTarget({ kind: "new" });
    });
    await act(async () => { pressEnter(); pressEnter(); });
    const waiting = node.querySelector('[data-startup-delivery="waiting"]')!;
    expect(waiting.textContent).toContain("正在准备回复");
    expect(waiting.textContent).not.toContain("待发送");
    expect(waiting.querySelector("button")).toBeNull();
    const original = useStartupTextStore.getState().entry;
    expect(original?.preview.blocks[0]).toMatchObject({ text: "打开之后的第一句话" });
    expect(useDraftStore.getState().workspaces[HOME_DRAFT_KEY]?.text).toBe("");
    await act(async () => { selectStartupChatTarget({ kind: "new" }); });
    expect(node.querySelector("[data-startup-delivery]")).toBeNull();
    expect(node.textContent).not.toContain("取消原对话发送");
    expect(useStartupTextStore.getState().entry).toBe(original);
    expect(send).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
    node.remove();
    useConversationStore.setState(saved);
    useConnectionStore.setState(connection);
    useDraftStore.setState(useDraftStore.getInitialState());
    useVoiceInputStore.setState(voice);
    selectStartupChatTarget({ kind: "unresolved" });
    useStartupTextStore.setState(useStartupTextStore.getInitialState());
    vi.unstubAllGlobals();
  }
});

it("shares one native action between stop and send, including Enter, references and attachments", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  const session = "s";
  const send = vi.fn().mockReturnValue({ accepted: true, sessionId: session, messageId: "new", runId: "candidate", completion: Promise.resolve("completed") });
  const stop = vi.fn().mockResolvedValue("accepted");
  const saved = useConversationStore.getState();
  const voice = useVoiceInputStore.getState();
  useVoiceInputStore.setState({ prewarm: vi.fn() });
  useConversationStore.setState({ currentSessionId: session, currentModel: "test-model", send, stop,
    runSnapshots: { active: { session_id: session, run_id: "active", status: "running", channel: "text",
      control_scope: "desktop_text", input_accepted: true, outcome: null, origin: "human_input",
      created_at: "now", started_at: "now", finished_at: null, reason_code: "", version: 2 } } });
  setModelCatalogForTests({ schemaVersion: 1, catalogRevision: "test", providers: [] });
  useDraftStore.getState().setText(session, "补充一句");
  const node = document.createElement("div");
  document.body.append(node);
  const root = createRoot(node);
  try {
    await act(async () => root.render(createElement(Composer)));
    const sender = node.querySelector<HTMLElement>("t-chat-sender")!;
    const textarea = findSenderTextarea(sender)!;
    const action = sender.shadowRoot!.querySelector(".t-chat__input__button")!;
    const button = action.shadowRoot!.querySelector("button")!;
    const enter = (isComposing = false) => act(async () => {
      textarea.dispatchEvent(new KeyboardEvent("keydown",
        { key: "Enter", bubbles: true, composed: true, cancelable: true, isComposing }));
    });
    const expectAction = (label: string, disabled = false) => {
      expect(node.querySelector('[aria-label="停止当前回复"]')).toBeNull();
      expect(sender.shadowRoot!.querySelectorAll(".t-chat__input__button")).toHaveLength(1);
      expect(action.shadowRoot!.querySelector("button")).toBe(button);
      expect(button.getAttribute("aria-label")).toBe(label);
      expect(button.title).toBe(label);
      expect(button.disabled).toBe(disabled);
    };
    expectAction("发送");
    await enter(true);
    expect(send).not.toHaveBeenCalled();
    await enter();
    expect(send).toHaveBeenCalledWith("补充一句", [], []);
    expectAction("停止当前回复");
    await enter();
    await enter(true);
    expect(stop).not.toHaveBeenCalled();
    await act(async () => useDraftStore.getState().setText(session, "还有一条"));
    expectAction("发送");
    await act(async () => button.click());
    expect(send).toHaveBeenCalledWith("还有一条", [], []);
    expectAction("停止当前回复");
    await act(async () => {
      button.dispatchEvent(new MouseEvent("click", { detail: 2, bubbles: true, composed: true }));
    });
    expect(stop).not.toHaveBeenCalled();
    await act(async () => useDraftStore.getState().addAttachment(session, {
      status: "uploading", localId: "upload", file: new File(["file"], "file.txt"),
    }));
    expectAction("发送", true);
    await act(async () => useDraftStore.getState().removeAttachment(session, "upload"));
    expectAction("停止当前回复");
    await act(async () => useDraftStore.getState().addReference(session, {
      referenceId: "ref", quotedText: "旧消息", sourceRole: "assistant", availability: "available",
      source: { kind: "session_message", messageEventUuid: "message", textBlockId: "block", externalSourceKey: null },
      locator: { kind: "whole_message", coordinateSpace: null, start: null, end: null },
    }));
    expectAction("发送");
    await enter();
    expect(send).toHaveBeenCalledWith("", [], [expect.objectContaining({ referenceId: "ref" })]);
    expectAction("停止当前回复");
    await act(async () => { button.click(); button.click(); });
    expect(stop).toHaveBeenCalledOnce();
    expect(send).toHaveBeenCalledTimes(3);
    await act(async () => useConversationStore.setState({ stopRequestsByRun: { active: "requesting" } }));
    expectAction("正在停止", true);
    await act(async () => button.click());
    expect(stop).toHaveBeenCalledOnce();
    await act(async () => useConversationStore.setState({ stopRequestsByRun: {}, runSnapshots: {} }));
    expectAction("发送", true);
  } finally {
    await act(async () => root.unmount());
    node.remove();
    useConversationStore.setState(saved);
    useDraftStore.setState(useDraftStore.getInitialState());
    useVoiceInputStore.setState(voice);
    setModelCatalogForTests(null);
    vi.unstubAllGlobals();
  }
});
