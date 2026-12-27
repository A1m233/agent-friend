import { beforeEach, describe, expect, it, vi } from "vitest";
import { HOME_DRAFT_KEY, useDraftStore } from "@/stores/drafts";
import { chatReadiness } from "./windowReadiness";

const state = vi.hoisted(() => ({
  chat: { editingMessage: null as object | null, pendingEditRuns: {} },
  pendingSend: false,
  startup: { entry: null as { phase: string } | null },
  voice: { phase: "idle", pendingStart: null as object | null },
  input: { phase: "idle", latestTranscript: null as object | null },
}));
vi.mock("@/services", () => ({ releaseAttachmentDraft: vi.fn() }));
vi.mock("@/stores/conversation", () => ({
  useConversationStore: { getState: () => state.chat, subscribe: () => vi.fn() },
  hasPendingChatInputs: () => state.pendingSend,
}));
vi.mock("@/stores/startupTextState", () => ({
  useStartupTextStore: { getState: () => state.startup, subscribe: () => vi.fn() },
}));
vi.mock("@/stores/voice", () => ({
  useVoiceStore: { getState: () => state.voice, subscribe: () => vi.fn() },
}));
vi.mock("@/stores/voiceInput", () => ({
  useVoiceInputStore: { getState: () => state.input, subscribe: () => vi.fn() },
}));

describe("restart readiness of the chat window", () => {
  beforeEach(() => {
    useDraftStore.setState({ workspaces: {}, submissions: {} });
    state.chat.editingMessage = null;
    state.startup.entry = null;
    state.voice.pendingStart = null;
    state.input.latestTranscript = null;
    state.pendingSend = false;
    state.voice.phase = state.input.phase = "idle";
    expect(chatReadiness.busy()).toBe(false);
  });

  it("observes home, hidden sessions, pending submissions and uploads until release", () => {
    const drafts = useDraftStore.getState();
    const check = vi.fn();
    const release = chatReadiness.subscribe(check);
    drafts.setText(HOME_DRAFT_KEY, "hidden");
    expect(check).toHaveBeenCalledOnce();
    expect(chatReadiness.busy()).toBe(true);
    drafts.claimHome("other");
    expect(chatReadiness.busy()).toBe(true);
    drafts.beginSubmission("other", "other", "message");
    expect(chatReadiness.busy()).toBe(true);
    drafts.finishSubmission("message", false);
    expect(chatReadiness.busy()).toBe(false);
    release();
    check.mockClear();
    drafts.addAttachment("other", { status: "uploading", localId: "file", file: new File([], "x") });
    expect(check).not.toHaveBeenCalled();
    expect(chatReadiness.busy()).toBe(true);
  });

  it("protects edits and messages with an unknown receipt", () => {
    state.chat.editingMessage = {};
    expect(chatReadiness.busy()).toBe(true);
    state.chat.editingMessage = null;
    state.pendingSend = true;
    expect(chatReadiness.busy()).toBe(true);
    state.pendingSend = false;
    state.startup.entry = { phase: "unknown" };
    expect(chatReadiness.busy()).toBe(true);
    state.startup.entry.phase = "received";
    expect(chatReadiness.busy()).toBe(false);
  });

  it("protects voice call intent, permission prompts, stopping and pending transcription", () => {
    state.voice.pendingStart = {};
    expect(chatReadiness.busy()).toBe(true);
    state.voice.pendingStart = null;
    for (const phase of ["waiting_permission_flow", "confirming_tunnel", "dialing", "active", "stopping"]) {
      state.voice.phase = phase;
      expect(chatReadiness.busy()).toBe(true);
    }
    state.voice.phase = "ended";
    expect(chatReadiness.busy()).toBe(false);
    state.input.phase = "stopping";
    expect(chatReadiness.busy()).toBe(true);
    state.input.phase = "idle";
    state.input.latestTranscript = {};
    expect(chatReadiness.busy()).toBe(true);
  });
});
