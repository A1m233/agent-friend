import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const listeners = vi.hoisted(() => new Map<string, (event: { payload: unknown }) => void>());
vi.mock("@tauri-apps/api/event", () => ({
  emit: vi.fn(async (name: string, payload: unknown) => listeners.get(name)?.({ payload })),
  listen: vi.fn(async (name: string, callback: (event: { payload: unknown }) => void) => {
    listeners.set(name, callback);
    return () => listeners.delete(name);
  }),
}));
vi.mock("@/utils/tauri", () => ({ isTauri: vi.fn(() => false) }));
vi.mock("@/services", () => ({
  imApi: { listProviders: vi.fn() },
  sessionsApi: {
    directory: vi.fn(),
    directoryChanges: vi.fn(),
    archive: vi.fn(),
    delete: vi.fn(),
    deletionResult: vi.fn(),
    pendingDeletions: vi.fn(),
    get: vi.fn(),
    getApprovalMode: vi.fn(),
    list: vi.fn(),
  },
  runsApi: { list: vi.fn() },
}));
vi.mock("@/lib/persistence/chatUi", () => ({ setLastChatSessionId: vi.fn(async () => {}) }));

import { imApi, runsApi, sessionsApi, type ProviderInfo } from "@/services";
import { isTauri } from "@/utils/tauri";
import type { SessionSummary } from "@/types/meta";
import { useConnectionStore } from "./connection";
import { resetConversationCoordinatorsForTests, useConversationStore } from "./conversation";
import {
  handleDirectoryChangedForSync,
  handlePushReconnectedForSync,
  handleSessionChangedForSync,
  resetSessionSyncForTests,
  startSessionSyncSubscriber,
} from "./sessionSync";
import { catchUpDirectories } from "./sessionDirectory";
import {
  emitSessionsChanged,
  refreshIMProviders,
  refreshVisibleSessions,
  resetSessionDirectoryReads,
  startSessionsChangedSubscriber,
  useArchivedSessionsStore,
  useSessionsStore,
} from "./sessions";

function row(id: string, title = id): SessionSummary {
  return {
    session_id: id, title, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T01:00:00Z",
    model: "test", persona: "default",
  };
}

const archived = { ...row("a"), archived_at: "2026-01-02T00:00:00Z" };

function page(items: SessionSummary[], watermark = "base") {
  return { watermark, items, prev_cursor: null, next_cursor: null };
}

function change(watermark: string, items: SessionSummary[] = [], removed: string[] = []) {
  return { items, removed, reset: false, watermark };
}

function hint(watermark: string, runtime_instance_id = "first") {
  return { watermark, runtime_instance_id };
}

function bound(session_id: string, binding_status: ProviderInfo["binding_status"] = "bound"): ProviderInfo {
  return {
    im_type: "qq", bind_id: session_id, bind_id_masked: "…", status: "active", session_id,
    binding_status, controls_capability: "unknown",
  };
}

function ready(instanceId: string) {
  return {
    service: "bridge" as const, phase: "ready" as const, instanceId, desired: true, hostId: "host",
    generation: 1, revision: 5, bootGeneration: 1, operationId: null, recovering: false,
    lastError: null, error: null,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

const directory = vi.mocked(sessionsApi.directory);
const changes = vi.mocked(sessionsApi.directoryChanges);
const providers = vi.mocked(imApi.listProviders);

describe("session directory synchronization", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.resetAllMocks();
    vi.mocked(isTauri).mockReturnValue(true);
    resetConversationCoordinatorsForTests();
    resetSessionSyncForTests();
    resetSessionDirectoryReads();
    useConnectionStore.setState({ status: "online", bridge: ready("first") });
    useConversationStore.setState({ ...useConversationStore.getInitialState(), runtimeInstanceId: "first" });
    useSessionsStore.setState(useSessionsStore.getInitialState());
    useArchivedSessionsStore.setState(useArchivedSessionsStore.getInitialState());
    startSessionsChangedSubscriber();
    directory.mockImplementation(async options => page(options.scope === "archived" ? [] : [row("a")]));
    changes.mockImplementation(async after => change(after));
    providers.mockResolvedValue([bound("a")]);
    vi.mocked(sessionsApi.pendingDeletions).mockResolvedValue({ operations: [] });
    vi.mocked(runsApi.list).mockResolvedValue({ runs: [] });
  });

  afterEach(() => {
    vi.useRealTimers();
    expect(sessionsApi.list).not.toHaveBeenCalled();
  });

  it("does no list or IM work for hidden content, while reading active permissions independently", async () => {
    await useSessionsStore.getState().refresh();
    await useArchivedSessionsStore.getState().refresh();
    useConversationStore.setState({ currentSessionId: "a" });
    const event = {
      kind: "session_changed" as const, seq: 1, revision: 1, session_id: "hidden", source_kind: null,
      runtime_instance_id: "first", events: [],
    };
    for (let revision = 1; revision <= 100; revision++) handleSessionChangedForSync({ ...event, revision });
    vi.mocked(sessionsApi.getApprovalMode).mockResolvedValue({
      session_id: "a", approval_mode: "per_request", approval_mode_version: 7,
    });
    vi.mocked(sessionsApi.get).mockResolvedValue({ ...row("a"), events: [] });
    handleSessionChangedForSync({ ...event, session_id: "a", change_kind: "metadata", origin: "approval_mode" });
    await vi.advanceTimersByTimeAsync(200);
    expect(sessionsApi.getApprovalMode).toHaveBeenCalledExactlyOnceWith("a");
    expect(directory).toHaveBeenCalledTimes(2);
    expect(changes).not.toHaveBeenCalled();
    expect(providers).toHaveBeenCalledTimes(1);
  });

  it("coalesces a command, its same-window echo and duplicate directory hints across views", async () => {
    await useSessionsStore.getState().refresh();
    await useArchivedSessionsStore.getState().refresh();
    vi.mocked(sessionsApi.archive).mockResolvedValue(archived);
    changes.mockResolvedValue(change("archived", [archived]));
    handleDirectoryChangedForSync(hint("archived"));
    expect(await useSessionsStore.getState().archive("a")).toBe(true);
    handleDirectoryChangedForSync(hint("archived"));
    await vi.advanceTimersByTimeAsync(200);
    expect(changes).toHaveBeenCalledExactlyOnceWith("base");
    expect(directory).toHaveBeenCalledTimes(2);
    expect(useSessionsStore.getState().list).toEqual([]);
    expect(useArchivedSessionsStore.getState().list).toEqual([archived]);
    expect(providers).toHaveBeenCalledTimes(1);
  });

  it("keeps a bounded wait under continuous push and ignores malformed or foreign runtime hints", async () => {
    await refreshVisibleSessions();
    handleDirectoryChangedForSync(hint("", "first"));
    handleDirectoryChangedForSync(hint("other", "second"));
    await vi.advanceTimersByTimeAsync(200);
    expect(changes).not.toHaveBeenCalled();
    for (let n = 0; n < 12; n++) {
      changes.mockResolvedValue(change(String(n), [row("a", String(n))]));
      handleDirectoryChangedForSync(hint(String(n)));
      await vi.advanceTimersByTimeAsync(15);
    }
    expect(changes.mock.calls.length).toBeGreaterThan(1);
    await vi.advanceTimersByTimeAsync(200);
    expect(useSessionsStore.getState().list).toEqual([row("a", "11")]);
    expect(directory).toHaveBeenCalledTimes(1);
    expect(providers).toHaveBeenCalledTimes(1);
  });

  it("uses one catch-up when going online also wakes the sidebar and a push is queued", async () => {
    handlePushReconnectedForSync();
    await refreshVisibleSessions();
    await vi.advanceTimersByTimeAsync(100);
    expect(changes).not.toHaveBeenCalled();
    expect(providers).toHaveBeenCalledTimes(1);
    changes.mockResolvedValue(change("now", [row("a", "current")]));
    handlePushReconnectedForSync();
    handleDirectoryChangedForSync(hint("now"));
    await Promise.all([refreshVisibleSessions(), refreshVisibleSessions()]);
    await vi.advanceTimersByTimeAsync(200);
    expect(changes).toHaveBeenCalledExactlyOnceWith("base");
    expect(providers).toHaveBeenCalledTimes(2);
    expect(useSessionsStore.getState().list).toEqual([row("a", "current")]);
  });

  it("fences an old instance's in-flight response while catching up on the confirmed cursor", async () => {
    await refreshVisibleSessions();
    const previous = deferred<ReturnType<typeof change>>();
    changes.mockReturnValueOnce(previous.promise).mockResolvedValue(change("new", [row("a", "new")]));
    const stop = startSessionSyncSubscriber();
    try {
      listeners.get("session://directory-changed")!({ payload: hint("old") });
      await vi.advanceTimersByTimeAsync(200);
      expect(changes).toHaveBeenCalledExactlyOnceWith("base");
      useConnectionStore.setState({ bridge: ready("second") });
      listeners.get("session://directory-changed")!({ payload: hint("invalid", "first") });
      await vi.advanceTimersByTimeAsync(200);
      expect(changes.mock.calls).toEqual([["base"], ["base"]]);
      previous.resolve(change("old", [row("a", "old")]));
      await vi.advanceTimersByTimeAsync(0);
      expect(useSessionsStore.getState().list).toEqual([row("a", "new")]);
      expect(directory).toHaveBeenCalledTimes(1);
    } finally {
      stop();
    }
    expect(listeners.has("session://directory-changed")).toBe(false);
  });

  it("shares provider reads and updates only the affected badges after rebind and unbind", async () => {
    const waiting = deferred<ProviderInfo[]>();
    providers.mockReturnValueOnce(waiting.promise);
    const initial = refreshVisibleSessions();
    const panel = refreshIMProviders();
    waiting.resolve([bound("a"), bound("stable")]);
    await Promise.all([initial, panel]);
    const stable = useSessionsStore.getState().imTypesBySession.stable;
    expect(providers).toHaveBeenCalledTimes(1);
    providers.mockResolvedValueOnce([bound("b"), bound("stable")]);
    const updated = await emitSessionsChanged({ action: "im-bind", sessionId: "b", created: false });
    expect(updated).toEqual([bound("b"), bound("stable")]);
    expect(useSessionsStore.getState().imTypesBySession).toEqual({ b: ["qq"], stable: ["qq"] });
    expect(useSessionsStore.getState().imTypesBySession.stable).toBe(stable);
    providers.mockResolvedValueOnce([]);
    await emitSessionsChanged({ action: "im-unbind" });
    expect(providers).toHaveBeenCalledTimes(3);
    expect(changes).not.toHaveBeenCalled();
    expect(useSessionsStore.getState().imTypesBySession).toEqual({});
  });

  it("repairs a failed binding read on focus and does not repeat the provider call on later focus", async () => {
    await refreshVisibleSessions();
    providers.mockRejectedValueOnce(new Error("interrupted")).mockResolvedValue([bound("b")]);
    await emitSessionsChanged({ action: "im-bind", sessionId: "b", created: true });
    expect(changes).toHaveBeenCalledExactlyOnceWith("base");
    expect(useSessionsStore.getState().imTypesBySession).toEqual({ a: ["qq"] });
    await refreshVisibleSessions();
    expect(useSessionsStore.getState().imTypesBySession).toEqual({ b: ["qq"] });
    await refreshVisibleSessions();
    expect(providers).toHaveBeenCalledTimes(3);
    expect(directory).toHaveBeenCalledTimes(1);
  });

  it("retains last confirmed bindings on failure, discards stale replies and rechecks removed targets", async () => {
    await refreshVisibleSessions();
    const old = deferred<ProviderInfo[]>();
    providers.mockReturnValueOnce(old.promise).mockRejectedValueOnce(new Error("offline"));
    const earlier = emitSessionsChanged({ action: "im-unbind" });
    expect(await emitSessionsChanged({ action: "im-bind", sessionId: "b" })).toBeUndefined();
    old.resolve([]);
    await earlier;
    expect(useSessionsStore.getState().imTypesBySession).toEqual({ a: ["qq"] });
    changes.mockResolvedValueOnce(change("gone", [], ["a"]));
    providers.mockResolvedValueOnce([bound("a", "invalid")]);
    await catchUpDirectories();
    expect(useSessionsStore.getState().imTypesBySession).toEqual({});
    changes.mockResolvedValueOnce(change("back", [row("a")]));
    await catchUpDirectories();
    expect(useSessionsStore.getState().imTypesBySession).toEqual({ a: ["qq"] });
    expect(providers).toHaveBeenCalledTimes(5);
  });

  it("ignores stale search results before the next search request is even issued", async () => {
    const archive = useArchivedSessionsStore.getState();
    const old = deferred<ReturnType<typeof page>>();
    directory.mockReturnValueOnce(old.promise).mockResolvedValueOnce(page([archived]));
    archive.setQuery("old");
    const pending = archive.refresh();
    archive.setQuery("new");
    old.resolve(page([row("old")]));
    await pending;
    expect(useArchivedSessionsStore.getState().list).toEqual([]);
    await archive.refresh();
    expect(useArchivedSessionsStore.getState().list).toEqual([archived]);
  });

  it("checks the archived identity by ID even if the page was evicted before confirmation", async () => {
    const archive = useArchivedSessionsStore.getState();
    await archive.refresh();
    directory.mockResolvedValueOnce(page([{ ...archived, created_at: "2026-01-03T01:00:00Z" }]))
      .mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(page([archived]));
    expect(await archive.remove("a", archived)).toBe(false);
    expect(await archive.remove("a", archived)).toBe(false);
    expect(sessionsApi.delete).not.toHaveBeenCalled();
    expect(useArchivedSessionsStore.getState().deletionUnconfirmed).toBe(false);
    vi.mocked(sessionsApi.delete).mockResolvedValue({ session_id: "a", deleted: true });
    expect(await archive.remove("a", archived)).toBe(true);
    expect(sessionsApi.delete).toHaveBeenCalledExactlyOnceWith("a", expect.any(String));
    expect(directory).toHaveBeenLastCalledWith({ scope: "archived", include_config: false, ids: ["a"], limit: 1 });
  });

  it("recovers the original deletion receipt on focus without replaying the command", async () => {
    const archive = useArchivedSessionsStore.getState();
    directory.mockResolvedValue(page([archived]));
    await archive.refresh();
    vi.mocked(sessionsApi.delete).mockRejectedValueOnce(new Error("reply lost"));
    expect(await archive.remove("a", archived)).toBe(false);
    const operation = vi.mocked(sessionsApi.delete).mock.calls[0][1];
    expect(operation).toBeTruthy();
    vi.mocked(sessionsApi.deletionResult).mockResolvedValue({
      operation_id: operation, session_id: "a", deleted: true, workspace_cleanup: { status: "complete" },
    });
    await Promise.all([refreshVisibleSessions(), refreshVisibleSessions()]);
    await refreshVisibleSessions();
    expect(sessionsApi.deletionResult).toHaveBeenCalledExactlyOnceWith(operation);
    expect(sessionsApi.delete).toHaveBeenCalledTimes(1);
    expect(useArchivedSessionsStore.getState().deletionUnconfirmed).toBe(false);
  });
});
