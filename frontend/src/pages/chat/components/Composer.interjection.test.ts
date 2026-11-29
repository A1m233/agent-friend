// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { setModelCatalogForTests } from "@/lib/model-config";
import { useConversationStore } from "@/stores/conversation";
import { useDraftStore } from "@/stores/drafts";
import { useVoiceInputStore } from "@/stores/voiceInput";
import { Composer } from "./Composer";
import { findSenderTextarea } from "./chatSenderEditor";

vi.hoisted(() => {
  Object.defineProperty(document, "adoptedStyleSheets", { value: [], configurable: true });
  CSSStyleSheet.prototype.replaceSync = () => {};
});
vi.mock("./SessionApprovalModeControl", () => ({ SessionApprovalModeControl: () => null }));
vi.mock("./ConversationModelSelector", () => ({ ConversationModelSelector: () => null }));
vi.mock("./VoiceInputAction", () => ({ VoiceInputAction: () => null }));

it("keeps the normal send action and Enter available beside the independent stop control", async () => {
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
    const stopButton = node.querySelector<HTMLButtonElement>('[aria-label="停止当前回复"]')!;
    expect(stopButton.disabled).toBe(false);
    await act(async () => textarea.dispatchEvent(new KeyboardEvent("keydown",
      { key: "Enter", bubbles: true, composed: true, cancelable: true })));
    expect(send).toHaveBeenCalledWith("补充一句", [], []);
    expect(stop).not.toHaveBeenCalled();
    await act(async () => useDraftStore.getState().setText(session, "还有一条"));
    const action = sender.shadowRoot?.querySelector(".t-chat__input__button");
    const nativeSend = action?.shadowRoot?.querySelector("button");
    expect(nativeSend?.disabled).toBe(false);
    await act(async () => nativeSend!.click());
    expect(send).toHaveBeenCalledWith("还有一条", [], []);
    await act(async () => stopButton.click());
    expect(stop).toHaveBeenCalledOnce();
    expect(send).toHaveBeenCalledTimes(2);
  } finally {
    await act(async () => root.unmount());
    node.remove();
    useConversationStore.setState(saved);
    useVoiceInputStore.setState(voice);
    setModelCatalogForTests(null);
    vi.unstubAllGlobals();
  }
});
