/**
 * 历史会话列表 store（design §4.3/§4.4）。store = 本窗口视图缓存，bridge 为真相源。
 */

import { create } from "zustand";
import { emit, listen } from "@tauri-apps/api/event";
import { imApi, sessionsApi, type IMType, type ProviderInfo } from "@/services";
import type { SessionSummary } from "@/types/meta";
import type { WorkspaceCleanupReceipt } from "@/services/api/workspaceRecovery";
import { isTauri } from "@/utils/tauri";

const SESSIONS_CHANGED_EVENT = "sessions://changed";
const sessionsEventOrigin = `sessions-${Math.random().toString(36).slice(2)}`;

interface SessionsChangedPayload {
  action?: string;
  sessionId?: string;
  originId?: string;
  [key: string]: unknown;
}

interface SessionsState {
  list: SessionSummary[];
  imTypesBySession: Record<string, IMType[]>;
  loading: boolean;
  /** 至少成功拉取过一次列表；用于区分“空列表”和“还没拿到真相源”。 */
  loaded: boolean;
  /** 最近一次列表请求失败；重试开始时清除，不影响已加载的缓存。 */
  error: boolean;
  /** 从 bridge 重新拉取会话列表（新建/切换后调用刷新）。 */
  refresh: () => Promise<void>;
  rename: (sessionId: string, title: string) => Promise<boolean>;
  archive: (sessionId: string) => Promise<boolean>;
}

let refreshSeq = 0;

interface ArchivedSessionsState {
  list: SessionSummary[];
  query: string;
  loading: boolean;
  loaded: boolean;
  pendingIds: string[];
  deletingAll: boolean;
  pendingCleanups: Record<string, WorkspaceCleanupReceipt>;
  deletionUnconfirmed: boolean;
  refreshCleanups: () => Promise<void>;
  setQuery: (query: string) => void;
  refresh: () => Promise<void>;
  unarchive: (sessionId: string) => Promise<boolean>;
  remove: (sessionId: string) => Promise<boolean>;
  removeAll: () => Promise<boolean>;
}

let archivedRefreshSeq = 0;
let sessionsChangedSubscriberStarted = false;

function pendingCleanup(receipt?: WorkspaceCleanupReceipt) {
  return !receipt || receipt.reconciliation_required || receipt.pending_object
    || !["complete", "absent", "not_managed", "retained"].includes(receipt.status);
}

export const useSessionsStore = create<SessionsState>((set) => ({
  list: [],
  imTypesBySession: {},
  loading: false,
  loaded: false,
  error: false,
  async refresh() {
    const seq = refreshSeq + 1;
    refreshSeq = seq;
    set({ loading: true, error: false });
    try {
      const [list, providers] = await Promise.all([
        sessionsApi.list({ navigation: true }),
        imApi.listProviders().catch(() => null),
      ]);
      if (seq === refreshSeq) {
        set((state) => ({
          list,
          imTypesBySession:
            providers === null
              ? state.imTypesBySession
              : collectBoundIMTypesBySession(providers),
          loading: false,
          loaded: true,
          error: false,
        }));
      }
    } catch {
      // 保留旧列表，首次加载失败由列表视图提供重试入口。
      if (seq === refreshSeq) {
        set({ loading: false, error: true });
      }
    }
  },
  async rename(sessionId, title) {
    try {
      await sessionsApi.rename(sessionId, title);
      await emitSessionsChanged({ sessionId, action: "rename" });
      await useSessionsStore.getState().refresh();
      return true;
    } catch {
      return false;
    }
  },
  async archive(sessionId) {
    try {
      await sessionsApi.archive(sessionId);
      await emitSessionsChanged({ sessionId, action: "archive" });
      await useSessionsStore.getState().refresh();
      return true;
    } catch {
      return false;
    }
  },
}));

export function collectBoundIMTypesBySession(
  providers: ProviderInfo[],
): Record<string, IMType[]> {
  const result: Record<string, IMType[]> = {};
  for (const provider of providers) {
    if (provider.binding_status !== "bound" || !provider.session_id) continue;
    const types = result[provider.session_id] ?? [];
    if (!types.includes(provider.im_type)) types.push(provider.im_type);
    result[provider.session_id] = types;
  }
  return result;
}

export const useArchivedSessionsStore = create<ArchivedSessionsState>((set, get) => ({
  list: [],
  query: "",
  loading: false,
  loaded: false,
  pendingIds: [],
  deletingAll: false,
  pendingCleanups: {},
  deletionUnconfirmed: false,
  async refreshCleanups() {
    for (const [sessionId, previous] of Object.entries(get().pendingCleanups)) {
      try {
        const result = await sessionsApi.workspaceCleanup(sessionId);
        if (result.session_id !== sessionId || get().pendingCleanups[sessionId] !== previous) continue;
        recordCleanups([sessionId], { [sessionId]: result.workspace_cleanup });
      } catch {
        // A missing receipt or an unavailable service cannot prove cleanup.
      }
    }
  },
  setQuery(query) {
    set({ query });
  },
  async refresh() {
    const seq = archivedRefreshSeq + 1;
    archivedRefreshSeq = seq;
    const query = get().query;
    set({ loading: true });
    try {
      const list = await sessionsApi.list({ archived: true, q: query, navigation: true });
      if (seq === archivedRefreshSeq) {
        set({ list, loading: false, loaded: true });
      }
    } catch {
      if (seq === archivedRefreshSeq) {
        set({ loading: false });
      }
    }
  },
  async unarchive(sessionId) {
    setPending(sessionId, true);
    try {
      await sessionsApi.unarchive(sessionId);
      await emitSessionsChanged({ sessionId, action: "unarchive" });
      await Promise.all([
        useArchivedSessionsStore.getState().refresh(),
        useSessionsStore.getState().refresh(),
      ]);
      return true;
    } catch {
      return false;
    } finally {
      setPending(sessionId, false);
    }
  },
  async remove(sessionId) {
    if (get().pendingIds.includes(sessionId) || get().deletingAll) return false;
    setPending(sessionId, true);
    set({ deletionUnconfirmed: false });
    try {
      const result = await sessionsApi.delete(sessionId);
      if (result.deleted !== true || result.session_id !== sessionId) throw new Error("delete_identity_mismatch");
      recordCleanups([sessionId], result.workspace_cleanup ? { [sessionId]: result.workspace_cleanup } : {});
      await emitSessionsChanged({ sessionId, action: "delete" });
      await Promise.all([
        useArchivedSessionsStore.getState().refresh(),
        useSessionsStore.getState().refresh(),
      ]);
      return true;
    } catch {
      set({ deletionUnconfirmed: true });
      await Promise.all([get().refresh(), useSessionsStore.getState().refresh()]);
      return false;
    } finally {
      setPending(sessionId, false);
    }
  },
  async removeAll() {
    if (get().deletingAll || get().pendingIds.length) return false;
    set({ deletingAll: true, deletionUnconfirmed: false });
    try {
      const result = await sessionsApi.deleteArchived();
      if (result.deleted !== result.session_ids.length) throw new Error("delete_count_mismatch");
      recordCleanups(result.session_ids, result.workspace_cleanup ?? {});
      await emitSessionsChanged({ action: "delete-archived" });
      await Promise.all([
        useArchivedSessionsStore.getState().refresh(),
        useSessionsStore.getState().refresh(),
      ]);
      return true;
    } catch {
      set({ deletionUnconfirmed: true });
      await Promise.all([get().refresh(), useSessionsStore.getState().refresh()]);
      return false;
    } finally {
      set({ deletingAll: false });
    }
  },
}));

function recordCleanups(sessionIds: string[], results: Record<string, WorkspaceCleanupReceipt>) {
  useArchivedSessionsStore.setState((state) => {
    const pendingCleanups = { ...state.pendingCleanups };
    for (const id of sessionIds) {
      const receipt = results[id];
      if (pendingCleanup(receipt)) pendingCleanups[id] = receipt ?? { status: "unavailable" };
      else delete pendingCleanups[id];
    }
    return { pendingCleanups };
  });
}

function setPending(sessionId: string, pending: boolean): void {
  useArchivedSessionsStore.setState((state) => {
    const pendingIds = new Set(state.pendingIds);
    if (pending) {
      pendingIds.add(sessionId);
    } else {
      pendingIds.delete(sessionId);
    }
    return { pendingIds: Array.from(pendingIds) };
  });
}

function invalidateLoadedSessionStores(): void {
  const tasks: Array<Promise<void>> = [];
  if (useSessionsStore.getState().loaded) {
    tasks.push(useSessionsStore.getState().refresh());
  }
  if (useArchivedSessionsStore.getState().loaded) {
    tasks.push(useArchivedSessionsStore.getState().refresh());
  }
  void Promise.all(tasks);
}

function handleSessionsChanged(payload: SessionsChangedPayload | null | undefined): void {
  if (payload?.originId === sessionsEventOrigin) return;
  invalidateLoadedSessionStores();
}

export function startSessionsChangedSubscriber(): void {
  if (sessionsChangedSubscriberStarted) return;
  sessionsChangedSubscriberStarted = true;

  if (isTauri()) {
    void listen<SessionsChangedPayload>(SESSIONS_CHANGED_EVENT, (event) => {
      handleSessionsChanged(event.payload);
    });
  }

  if (typeof window !== "undefined") {
    window.addEventListener(SESSIONS_CHANGED_EVENT, (event) => {
      handleSessionsChanged((event as CustomEvent<SessionsChangedPayload>).detail);
    });
  }
}

export async function emitSessionsChanged(
  payload: Omit<SessionsChangedPayload, "originId">,
): Promise<void> {
  const eventPayload = { ...payload, originId: sessionsEventOrigin };
  if (isTauri()) {
    await emit(SESSIONS_CHANGED_EVENT, eventPayload).catch(() => {});
  }
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent(SESSIONS_CHANGED_EVENT, { detail: eventPayload }));
  }
}
