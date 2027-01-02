// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getChatUiPersistence, type ChatUiPersistence } from "@/lib/persistence/chatUi";
import { sessionsApi, type SessionComposerState } from "@/services/api/sessions";
import type { SessionSummary } from "@/types/meta";
import { useConversationStore } from "@/stores/conversation";
import { resetComposerSession, useComposerSessionStore } from "@/stores/composerSession";
import type { ConnectionStatus } from "@/stores/connection";
import { HOME_DRAFT_KEY, useDraftStore } from "@/stores/drafts";
import { selectStartupChatTarget, useStartupChatTargetStore } from "@/stores/startupChatTarget";
import { readStartupChatSelection, restoreSelectedChat, useStartupChatRestore } from "./useStartupChatRestore";

vi.mock("@/lib/persistence/chatUi", () => ({ getChatUiPersistence: vi.fn(), setLastChatSessionId: vi.fn(async () => {}) }));
vi.mock("@/lib/startup-evidence", () => ({ recordStartupMilestone: vi.fn() }));
vi.mock("@/services/api/sessions", async (load) => ({
  ...await load<typeof import("@/services/api/sessions")>(),
  sessionsApi: { composer: vi.fn(), list: vi.fn(), directory: vi.fn() },
}));

const original = "2026-12-12T08:17:12.861729+00:00";
const config: SessionComposerState = {
  session_id: "old", created_at: original, navigation_visible: true, supports_input_target: true,
  model: "test", reasoningPreset: "none", read_only: false, approval_mode: "per_request", approval_mode_version: 1,
};
const signal = () => new AbortController().signal;
const target = () => useStartupChatTargetStore.getState().target;
const open = vi.fn(async () => true);
let root: Root | undefined;

function RestoreView({ status }: { status: ConnectionStatus }) {
  useStartupChatRestore(status);
  return null;
}

async function renderConnection(status: ConnectionStatus) {
  root ??= createRoot(document.createElement("div"));
  await act(async () => root?.render(createElement(RestoreView, { status })));
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

describe("restoring the first chat destination", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    resetComposerSession();
    selectStartupChatTarget({ kind: "unresolved" });
    useConversationStore.setState({ currentSessionId: null, messages: [], openSession: open });
    useDraftStore.setState({ workspaces: {}, submissions: {} });
    vi.mocked(getChatUiPersistence).mockResolvedValue({ lastChatSessionId: "old", lastChatSessionCreatedAt: original });
    vi.mocked(sessionsApi.composer).mockResolvedValue(config);
    open.mockResolvedValue(true);
  });
  afterEach(async () => {
    await act(async () => root?.unmount());
    root = undefined;
    vi.unstubAllGlobals();
  });

  it("selects the known original offline, then opens it without a list or a second composer read", async () => {
    await readStartupChatSelection(signal());
    expect(useConversationStore.getState().currentSessionId).toBe("old");
    expect(target()).toEqual({ kind: "existing", sessionId: "old", createdAt: original });
    expect(sessionsApi.composer).not.toHaveBeenCalled();
    await restoreSelectedChat("old", target(), signal());
    expect(sessionsApi.composer).toHaveBeenCalledTimes(1);
    expect(sessionsApi.directory).not.toHaveBeenCalled();
    expect(sessionsApi.list).not.toHaveBeenCalled();
    expect(open).toHaveBeenCalledWith("old", expect.objectContaining({ verifiedComposer: config }));
  });

  it("waits for point verification of an id-only pointer", async () => {
    vi.mocked(getChatUiPersistence).mockResolvedValue({ lastChatSessionId: "old" });
    await readStartupChatSelection(signal());
    expect(target()).toEqual({ kind: "unresolved" });
    await restoreSelectedChat("old", target(), signal());
    expect(open).toHaveBeenCalledOnce();
    expect(sessionsApi.list).not.toHaveBeenCalled();
  });

  it("checks an old service's navigation and exact identity before restoring", async () => {
    const legacy = { ...config, navigation_visible: undefined, created_at: undefined, supports_input_target: undefined };
    vi.mocked(sessionsApi.composer).mockResolvedValue(legacy);
    vi.mocked(sessionsApi.directory).mockRejectedValue({ status: 404 });
    const summary: SessionSummary = { session_id: "old", title: "old", model: "test", persona: "default",
      updated_at: original, created_at: original };
    vi.mocked(sessionsApi.list).mockResolvedValueOnce([{ ...summary, created_at: "another" }])
      .mockResolvedValueOnce([summary]);
    await readStartupChatSelection(signal());
    await expect(restoreSelectedChat("old", target(), signal())).rejects.toMatchObject({ code: "restore_target_changed" });
    expect(open).not.toHaveBeenCalled();
    await restoreSelectedChat("old", target(), signal());
    expect(open).toHaveBeenCalledWith("old", expect.objectContaining({ verifiedComposer: legacy }));
    expect(sessionsApi.list).toHaveBeenCalledWith({ navigation: true });
  });

  it("verifies a missing composer navigation field by id and never enumerates on a read failure", async () => {
    const legacy = { ...config, navigation_visible: undefined, created_at: undefined };
    vi.mocked(sessionsApi.composer).mockResolvedValue(legacy);
    vi.mocked(sessionsApi.directory).mockRejectedValueOnce({ status: 503 }).mockResolvedValueOnce({
      items: [{ session_id: "old", title: "old", persona: "default", updated_at: original, created_at: original }],
      prev_cursor: null, next_cursor: null, watermark: "1",
    });
    await readStartupChatSelection(signal());
    await expect(restoreSelectedChat("old", target(), signal())).rejects.toMatchObject({ status: 503 });
    expect(open).not.toHaveBeenCalled();
    await restoreSelectedChat("old", target(), signal());
    expect(sessionsApi.directory).toHaveBeenCalledWith(expect.objectContaining({
      ids: ["old"], scope: "active", include_config: false,
    }));
    expect(sessionsApi.list).not.toHaveBeenCalled();
    expect(open).toHaveBeenCalledOnce();
  });

  it.each([
    { created_at: original.replace("729", "730") }, { read_only: true }, { navigation_visible: false },
    { session_id: "another" },
  ])("rejects a changed or non-navigable target %o", async (change) => {
    vi.mocked(sessionsApi.composer).mockResolvedValue({ ...config, ...change });
    await readStartupChatSelection(signal());
    await expect(restoreSelectedChat("old", target(), signal())).rejects.toMatchObject({ code: "restore_target_changed" });
    expect(open).not.toHaveBeenCalled();
  });

  it("lets an explicit new chat supersede pending local settings", async () => {
    const pending = deferred<ChatUiPersistence>();
    vi.mocked(getChatUiPersistence).mockReturnValue(pending.promise);
    const reading = readStartupChatSelection(signal());
    selectStartupChatTarget({ kind: "new" });
    pending.resolve({ lastChatSessionId: "old", lastChatSessionCreatedAt: original });
    await reading;
    expect(target()).toEqual({ kind: "new" });
    expect(useConversationStore.getState().currentSessionId).toBeNull();
  });

  it("a late target read cannot replace a new selection", async () => {
    await readStartupChatSelection(signal());
    const pending = deferred<SessionComposerState>();
    vi.mocked(sessionsApi.composer).mockReturnValue(pending.promise);
    const restoring = restoreSelectedChat("old", target(), signal());
    useConversationStore.setState({ currentSessionId: "selected" });
    selectStartupChatTarget({ kind: "unresolved" });
    pending.resolve(config);
    await restoring;
    expect(open).not.toHaveBeenCalled();
    expect(useConversationStore.getState().currentSessionId).toBe("selected");
  });

  it("keeps text typed before the original target is known", async () => {
    useDraftStore.getState().setText(HOME_DRAFT_KEY, "still typing");
    await readStartupChatSelection(signal());
    expect(useConversationStore.getState().currentSessionId).toBeNull();
    expect(target().kind).toBe("unresolved");
    expect(useDraftStore.getState().workspaces[HOME_DRAFT_KEY].text).toBe("still typing");
  });

  it("keeps a draft in its original view when the service reports a different creation identity", async () => {
    await renderConnection("offline");
    useDraftStore.getState().setText("old", "original draft");
    vi.mocked(sessionsApi.composer).mockResolvedValueOnce({ ...config, created_at: "recreated" });
    await renderConnection("online");
    expect(useConversationStore.getState().currentSessionId).toBe("old");
    expect(useStartupChatTargetStore.getState()).toMatchObject({ target: { kind: "unresolved" }, restoreRejected: true });
    expect(useComposerSessionStore.getState()).toMatchObject({ sessionId: "old", phase: "failed", canRetry: false });
    expect(useDraftStore.getState().workspaces.old.text).toBe("original draft");
    expect(open).not.toHaveBeenCalled();
    await renderConnection("offline");
    await renderConnection("online");
    expect(sessionsApi.composer).toHaveBeenCalledTimes(1);
  });
});
