import { beforeEach, describe, expect, it, vi } from "vitest";

const browserGlobals = vi.hoisted(() => {
  const target = new EventTarget();
  class TestCustomEvent<T = unknown> extends Event {
    detail: T;

    constructor(type: string, init?: { detail?: T }) {
      super(type);
      this.detail = init?.detail as T;
    }
  }
  const testWindow = {
    addEventListener: target.addEventListener.bind(target),
    removeEventListener: target.removeEventListener.bind(target),
    dispatchEvent: target.dispatchEvent.bind(target),
  };

  globalThis.window = testWindow as unknown as Window & typeof globalThis;
  globalThis.CustomEvent = TestCustomEvent as unknown as typeof CustomEvent;

  return { testWindow };
});

vi.mock("@/services", () => ({
  imApi: {
    listProviders: vi.fn(),
  },
  sessionsApi: {
    list: vi.fn(),
    rename: vi.fn(),
    archive: vi.fn(),
    unarchive: vi.fn(),
    delete: vi.fn(),
    workspaceCleanup: vi.fn(),
    deleteArchived: vi.fn(),
    pendingDeletions: vi.fn(),
    deletionResult: vi.fn(),
  },
}));
vi.mock("@tauri-apps/api/event", () => ({
  emit: vi.fn(() => Promise.resolve()),
  listen: vi.fn(),
}));
vi.mock("@/utils/tauri", () => ({
  isTauri: () => false,
}));

import { imApi, sessionsApi } from "@/services";
import type { SessionSummary } from "@/types/meta";
import {
  collectBoundIMTypesBySession,
  emitSessionsChanged,
  refreshVisibleSessions,
  resetSessionDirectoryReads,
  startSessionsChangedSubscriber,
  useArchivedSessionsStore,
  useSessionsStore,
} from "./sessions";

const mockList = vi.mocked(sessionsApi.list);
const mockListProviders = vi.mocked(imApi.listProviders);
const mockDelete = vi.mocked(sessionsApi.delete);
const mockDeleteArchived = vi.mocked(sessionsApi.deleteArchived);
const mockUnarchive = vi.mocked(sessionsApi.unarchive);

function summary(sessionId: string): SessionSummary {
  return {
    session_id: sessionId,
    title: sessionId,
    created_at: "2026-06-26T00:00:00Z",
    updated_at: "2026-06-26T00:00:00Z",
    persona: "default",
    model: "test",
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.clearAllMocks();
  resetSessionDirectoryReads();
  mockListProviders.mockResolvedValue([]);
  vi.mocked(sessionsApi.pendingDeletions).mockResolvedValue({ operations: [] });
  useSessionsStore.setState({
    list: [],
    imTypesBySession: {},
    loading: false,
    loaded: false,
    error: false,
  });
  useArchivedSessionsStore.setState({
    list: [],
    query: "",
    loading: false,
    loaded: false,
    pendingIds: [],
    deletingAll: false,
    pendingCleanups: {},
    deletionUnconfirmed: false,
    unconfirmedDeletions: {},
  });
});

describe("sessions store", () => {
  it("shares the navigation read while focus and window visibility events overlap", async () => {
    const pending = deferred<SessionSummary[]>();
    mockList.mockReturnValueOnce(pending.promise);
    const first = refreshVisibleSessions();
    expect(refreshVisibleSessions()).toBe(first);
    pending.resolve([summary("s")]);
    await first;
    expect(mockList).toHaveBeenCalledTimes(1);
    mockList.mockResolvedValueOnce([]);
    await refreshVisibleSessions();
    expect(mockList).toHaveBeenCalledTimes(2);
  });
  it("marks the list as loaded only after a successful refresh", async () => {
    const request = deferred<SessionSummary[]>();
    mockList.mockReturnValueOnce(request.promise);

    const refresh = useSessionsStore.getState().refresh();
    expect(useSessionsStore.getState()).toMatchObject({
      list: [], loading: true, loaded: false, error: false,
    });

    request.resolve([summary("sid-1")]);
    await refresh;
    expect(useSessionsStore.getState()).toMatchObject({
      list: [summary("sid-1")], loading: false, loaded: true, error: false,
    });
  });

  it("recognizes a successfully loaded empty list", async () => {
    mockList.mockResolvedValueOnce([]);

    await useSessionsStore.getState().refresh();

    expect(useSessionsStore.getState()).toMatchObject({
      list: [], loading: false, loaded: true, error: false,
    });
  });

  it("keeps an initial failure distinct from an empty list and clears it on retry", async () => {
    mockList.mockRejectedValueOnce(new Error("offline"));

    await useSessionsStore.getState().refresh();
    expect(useSessionsStore.getState()).toMatchObject({
      list: [], loading: false, loaded: false, error: true,
    });

    const retry = deferred<SessionSummary[]>();
    mockList.mockReturnValueOnce(retry.promise);
    const refresh = useSessionsStore.getState().refresh();
    expect(useSessionsStore.getState()).toMatchObject({
      list: [], loading: true, loaded: false, error: false,
    });

    retry.resolve([summary("sid-1")]);
    await refresh;
    expect(useSessionsStore.getState()).toMatchObject({
      list: [summary("sid-1")], loading: false, loaded: true, error: false,
    });
  });

  it("projects bound IM types into the session list cache", async () => {
    mockList.mockResolvedValue([summary("sid-1")]);
    mockListProviders.mockResolvedValue([
      {
        im_type: "qq",
        bind_id: "bind-1",
        bind_id_masked: "bind…1",
        status: "active",
        binding_status: "bound",
        session_id: "sid-1",
        controls_capability: "supported",
      },
    ]);

    await useSessionsStore.getState().refresh();

    expect(useSessionsStore.getState().imTypesBySession).toEqual({ "sid-1": ["qq"] });
  });

  it("ignores unbound providers and deduplicates the same IM type", () => {
    expect(
      collectBoundIMTypesBySession([
        {
          im_type: "qq",
          bind_id: "a",
          bind_id_masked: "a",
          status: "active",
          binding_status: "bound",
          session_id: "sid-1",
          controls_capability: "supported",
        },
        {
          im_type: "qq",
          bind_id: "b",
          bind_id_masked: "b",
          status: "active",
          binding_status: "bound",
          session_id: "sid-1",
          controls_capability: "supported",
        },
        {
          im_type: "qq",
          bind_id: "c",
          bind_id_masked: "c",
          status: "active",
          binding_status: "unbound",
          session_id: null,
          controls_capability: "supported",
        },
      ]),
    ).toEqual({ "sid-1": ["qq"] });
  });

  it("keeps the loaded list and IM labels while refreshing and after failure", async () => {
    const cached = {
      list: [summary("sid-old")],
      imTypesBySession: { "sid-old": ["qq" as const] },
      loaded: true,
    };
    useSessionsStore.setState(cached);
    const request = deferred<SessionSummary[]>();
    mockList.mockReturnValueOnce(request.promise);

    const refresh = useSessionsStore.getState().refresh();
    expect(useSessionsStore.getState()).toMatchObject({
      ...cached, loading: true, error: false,
    });

    request.reject(new Error("offline"));
    await refresh;
    expect(useSessionsStore.getState()).toMatchObject({
      ...cached, loading: false, error: true,
    });
  });

  it.each(["success", "failure"] as const)(
    "ignores an obsolete %s while the latest request is still loading",
    async (outcome) => {
      const earlier = deferred<SessionSummary[]>();
      const latest = deferred<SessionSummary[]>();
      mockList.mockReturnValueOnce(earlier.promise).mockReturnValueOnce(latest.promise);

      const earlierRefresh = useSessionsStore.getState().refresh();
      const latestRefresh = useSessionsStore.getState().refresh();
      if (outcome === "success") earlier.resolve([summary("obsolete")]);
      else earlier.reject(new Error("obsolete failure"));
      await earlierRefresh;
      expect(useSessionsStore.getState()).toMatchObject({
        list: [], loading: true, loaded: false, error: false,
      });

      latest.resolve([summary("latest")]);
      await latestRefresh;
      expect(useSessionsStore.getState()).toMatchObject({
        list: [summary("latest")], loading: false, loaded: true, error: false,
      });
    },
  );

  it("does not let an obsolete success clear the latest failure", async () => {
    const earlier = deferred<SessionSummary[]>();
    mockList.mockReturnValueOnce(earlier.promise).mockRejectedValueOnce(new Error("latest failure"));

    const earlierRefresh = useSessionsStore.getState().refresh();
    await useSessionsStore.getState().refresh();
    expect(useSessionsStore.getState()).toMatchObject({
      list: [], loading: false, loaded: false, error: true,
    });

    earlier.resolve([summary("obsolete")]);
    await earlierRefresh;
    expect(useSessionsStore.getState()).toMatchObject({
      list: [], loading: false, loaded: false, error: true,
    });
  });

  it("does not let an obsolete failure replace the latest successful list", async () => {
    const earlier = deferred<SessionSummary[]>();
    mockList.mockReturnValueOnce(earlier.promise).mockResolvedValueOnce([summary("latest")]);

    const earlierRefresh = useSessionsStore.getState().refresh();
    await useSessionsStore.getState().refresh();
    earlier.reject(new Error("obsolete failure"));
    await earlierRefresh;

    expect(useSessionsStore.getState()).toMatchObject({
      list: [summary("latest")], loading: false, loaded: true, error: false,
    });
  });

  it("refreshes loaded session caches when another window emits sessions changed", async () => {
    useArchivedSessionsStore.getState().setQuery("codex");
    mockList.mockResolvedValue([summary("sid-old")]);
    await Promise.all([useSessionsStore.getState().refresh(), useArchivedSessionsStore.getState().refresh()]);
    mockList.mockClear();
    mockList.mockImplementation(async (options?: { archived?: boolean }) =>
      options?.archived ? [summary("sid-archived-new")] : [summary("sid-new")],
    );
    startSessionsChangedSubscriber();

    browserGlobals.testWindow.dispatchEvent(
      new CustomEvent("sessions://changed", {
        detail: { originId: "external-window", action: "archive" },
      }),
    );
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(mockList).toHaveBeenCalledWith({ navigation: true });
    expect(mockList).toHaveBeenCalledWith({ archived: true, q: "codex", navigation: true });
    expect(useSessionsStore.getState().list.map((s) => s.session_id)).toEqual(["sid-new"]);
    expect(useArchivedSessionsStore.getState().list.map((s) => s.session_id)).toEqual([
      "sid-archived-new",
    ]);
  });

  it("does not refresh again for sessions changed events emitted by the same window", async () => {
    mockList.mockResolvedValueOnce([summary("sid-old")]).mockResolvedValue([summary("sid-new")]);
    await useSessionsStore.getState().refresh();
    mockList.mockClear();
    startSessionsChangedSubscriber();

    await emitSessionsChanged({ action: "archive", sessionId: "sid-1" });
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(mockList).not.toHaveBeenCalled();
  });
});

describe("archived sessions store", () => {
  it("asks backend for archived list with search query", async () => {
    useArchivedSessionsStore.getState().setQuery("codex");
    mockList.mockResolvedValue([summary("sid-archived")]);

    await useArchivedSessionsStore.getState().refresh();

    expect(mockList).toHaveBeenCalledWith({ archived: true, q: "codex", navigation: true });
    expect(useArchivedSessionsStore.getState().list.map((s) => s.session_id)).toEqual([
      "sid-archived",
    ]);
    expect(useArchivedSessionsStore.getState().loaded).toBe(true);
  });

  it("unarchives then refreshes archived and normal lists", async () => {
    mockUnarchive.mockResolvedValue(summary("sid-1"));
    mockList.mockResolvedValue([]);
    await Promise.all([useSessionsStore.getState().refresh(), useArchivedSessionsStore.getState().refresh()]);
    mockList.mockClear();

    const ok = await useArchivedSessionsStore.getState().unarchive("sid-1");

    expect(ok).toBe(true);
    expect(mockUnarchive).toHaveBeenCalledWith("sid-1");
    expect(mockList).toHaveBeenCalledWith({ archived: true, q: "", navigation: true });
    expect(mockList).toHaveBeenCalledWith({ navigation: true });
    expect(useArchivedSessionsStore.getState().pendingIds).toEqual([]);
  });

  it("deletes one archived session then refreshes lists", async () => {
    mockDelete.mockResolvedValue({ session_id: "sid-1", deleted: true });
    mockList.mockResolvedValue([]);
    await Promise.all([useSessionsStore.getState().refresh(), useArchivedSessionsStore.getState().refresh()]);
    mockList.mockClear();

    const ok = await useArchivedSessionsStore.getState().remove("sid-1");

    expect(ok).toBe(true);
    expect(mockDelete).toHaveBeenCalledWith("sid-1", expect.any(String));
    expect(mockList).toHaveBeenCalledWith({ archived: true, q: "", navigation: true });
    expect(mockList).toHaveBeenCalledWith({ navigation: true });
  });

  it("retains failed cleanup after logical deletion and refreshes only the matching receipt", async () => {
    const failed = { status: "failed", error: "workspace_access_denied", reconciliation_required: true };
    mockDelete.mockResolvedValue({ session_id: "a", deleted: true, workspace_cleanup: failed });
    mockList.mockResolvedValue([]);
    const archive = useArchivedSessionsStore.getState();
    expect(await archive.remove("a")).toBe(true);
    const cleanup = vi.mocked(sessionsApi.workspaceCleanup);
    cleanup.mockResolvedValueOnce({ session_id: "wrong", workspace_cleanup: { status: "complete" } })
      .mockResolvedValueOnce({ session_id: "a", workspace_cleanup: { status: "absent" } });
    await archive.refreshCleanups();
    expect(useArchivedSessionsStore.getState().pendingCleanups).toEqual({ a: failed });
    await archive.refreshCleanups();
    expect(useArchivedSessionsStore.getState().pendingCleanups).toEqual({});
    expect(mockDelete).toHaveBeenCalledOnce();
  });

  it("keeps only unresolved batch receipts and never replays a lost deletion", async () => {
    mockDeleteArchived.mockResolvedValueOnce({ deleted: 3, session_ids: ["a", "b", "c"], workspace_cleanup: {
      a: { status: "complete" }, b: { status: "partial" }, c: { status: "absent" },
    } }).mockRejectedValueOnce(new Error("lost reply"));
    mockList.mockResolvedValue([]);
    const archive = useArchivedSessionsStore.getState();
    expect(await archive.removeAll()).toBe(true);
    expect(useArchivedSessionsStore.getState().pendingCleanups).toEqual({ b: { status: "partial" } });
    expect(await archive.removeAll()).toBe(false);
    expect(useArchivedSessionsStore.getState().deletionUnconfirmed).toBe(true);
    expect(mockDeleteArchived).toHaveBeenCalledTimes(2);
  });

  it("deletes all archived sessions through backend endpoint", async () => {
    mockDeleteArchived.mockResolvedValue({ deleted: 2, session_ids: ["a", "b"] });
    mockList.mockResolvedValue([]);

    const ok = await useArchivedSessionsStore.getState().removeAll();

    expect(ok).toBe(true);
    expect(mockDeleteArchived).toHaveBeenCalledWith({ operationId: expect.any(String) });
    expect(useArchivedSessionsStore.getState().deletingAll).toBe(false);
  });

  it("reuses the original ID after a lost reply and assigns a fresh ID to the next confirmed batch", async () => {
    mockDeleteArchived.mockRejectedValueOnce(new Error("transport disconnected"))
      .mockResolvedValue({ deleted: 1, session_ids: ["old"] });
    mockList.mockResolvedValue([summary("later")]);
    const state = useArchivedSessionsStore.getState();
    expect(await state.removeAll()).toBe(false);
    const original = mockDeleteArchived.mock.calls[0][0]?.operationId;
    expect(original).toMatch(/^[\da-f-]{36}$/i);
    expect(await state.removeAll()).toBe(true);
    expect(mockDeleteArchived.mock.calls[1][0]?.operationId).toBe(original);
    expect(await state.removeAll()).toBe(true);
    expect(mockDeleteArchived.mock.calls[2][0]?.operationId).not.toBe(original);
  });

  it("recovers a single operation from the bridge after the window reopens", async () => {
    vi.mocked(sessionsApi.pendingDeletions).mockResolvedValue({ operations: [{
      kind: "single", selection: "room", status: "pending", operation_id: "old-id",
      targets: [{ session_id: "room", phase: "deleted" }],
    }] });
    mockDelete.mockResolvedValue({ session_id: "room", deleted: true, operation_id: "old-id" });
    mockList.mockResolvedValue([]);
    expect(await useArchivedSessionsStore.getState().remove("room")).toBe(true);
    expect(sessionsApi.pendingDeletions).toHaveBeenCalledWith("single", "room");
    expect(mockDelete).toHaveBeenCalledWith("room", "old-id");
  });

  it("refuses a stale confirmation dialog when the session ID has been re-created", async () => {
    const original = summary("room");
    useArchivedSessionsStore.setState({ list: [{ ...original, created_at: "2026-07-01T12:00:00Z" }] });
    expect(await useArchivedSessionsStore.getState().remove("room", original)).toBe(false);
    expect(mockDelete).not.toHaveBeenCalled();
  });

  it("only a terminally rejected selection releases its ID for a new confirmation", async () => {
    mockDeleteArchived.mockRejectedValueOnce({ status: 409, code: "session_busy" })
      .mockRejectedValueOnce({ status: 409, code: "deletion_rejected" })
      .mockResolvedValueOnce({ deleted: 0, session_ids: [] });
    mockList.mockResolvedValue([]);
    const state = useArchivedSessionsStore.getState();
    expect(await state.removeAll()).toBe(false);
    const id = mockDeleteArchived.mock.calls[0][0]?.operationId;
    expect(await state.removeAll()).toBe(false);
    expect(mockDeleteArchived.mock.calls[1][0]?.operationId).toBe(id);
    expect(await state.removeAll()).toBe(true);
    expect(mockDeleteArchived.mock.calls[2][0]?.operationId).not.toBe(id);
  });

  it("refuses an ambiguous recovery without issuing a new delete request", async () => {
    const pending = {
      kind: "single", selection: "room", status: "pending", targets: [],
    } as const;
    vi.mocked(sessionsApi.pendingDeletions).mockResolvedValue({
      operations: ["a", "b"].map(operation_id => ({ ...pending, operation_id, targets: [] })),
    });
    mockList.mockResolvedValue([]);
    expect(await useArchivedSessionsStore.getState().remove("room")).toBe(false);
    expect(mockDelete).not.toHaveBeenCalled();
  });

  it("reads the completed original receipt when checking an uncertain deletion", async () => {
    mockDelete.mockRejectedValue(new Error("timeout"));
    mockList.mockResolvedValue([]);
    const state = useArchivedSessionsStore.getState();
    expect(await state.remove("room")).toBe(false);
    const original = mockDelete.mock.calls[0][1];
    vi.mocked(sessionsApi.deletionResult).mockResolvedValue({
      session_id: "room", deleted: true, operation_id: original, workspace_cleanup: { status: "complete" },
    });
    await state.refreshCleanups();
    expect(sessionsApi.deletionResult).toHaveBeenCalledWith(original);
    expect(useArchivedSessionsStore.getState().deletionUnconfirmed).toBe(false);
    expect(mockDelete).toHaveBeenCalledTimes(1);
  });
});
