/**
 * 历史会话列表 store（design §4.3/§4.4）。store = 本窗口视图缓存，bridge 为真相源。
 */

import { create } from "zustand";
import { emit, listen } from "@tauri-apps/api/event";
import { imApi, sessionsApi, type IMType, type ProviderInfo } from "@/services";
import type { SessionSummary } from "@/types/meta";
import type { WorkspaceCleanupReceipt } from "@/services/api/workspaceRecovery";
import type { DeleteArchivedResult, DeleteSessionResult, PendingDeletion } from "@/services/api/sessions";
import { isTauri } from "@/utils/tauri";
import {
  activeDirectory,
  archivedDirectory,
  catchUpDirectories,
  hasDirectoryReaders,
  lookupSessions,
  onDirectoryChanges,
  resetDirectories,
  retireDirectoryReads,
} from "./sessionDirectory";

const SESSIONS_CHANGED_EVENT = "sessions://changed";
const sessionsEventOrigin = `sessions-${Math.random().toString(36).slice(2)}`;

interface SessionsChangedPayload {
  action?: string;
  sessionId?: string;
  created?: boolean;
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
  /** 首次读取或用户明确重试。列表更新走增量同步。 */
  refresh: () => Promise<void>;
  rename: (sessionId: string, title: string) => Promise<boolean>;
  archive: (sessionId: string) => Promise<boolean>;
}

let navigationRefresh: Promise<void> | null = null;
const DIRECTORY_BATCH_MS = 40;
let notification: {
  timer: ReturnType<typeof setTimeout>;
  hint?: string;
  reconnect: boolean;
} | undefined;

export function cancelDirectoryRefresh(): void {
  if (notification) clearTimeout(notification.timer);
  notification = undefined;
}

// A continuous stream must not defer the first read. Watermarks are opaque:
// with different hints in one batch, start from each view's confirmed cursor.
export function scheduleDirectoryRefresh(hint?: string, reconnect = false): void {
  if (!hasDirectoryReaders()) return;
  if (notification) {
    if (notification.hint !== hint) notification.hint = undefined;
    notification.reconnect ||= reconnect;
    return;
  }
  notification = {
    hint, reconnect,
    timer: setTimeout(() => void refreshSessionDirectories(notification?.hint), DIRECTORY_BATCH_MS),
  };
}

/** A focus event or a command receipt also covers older queued notifications.
 * A notification arriving during this read creates a new batch. */
export function refreshSessionDirectories(hint?: string, visible = false): Promise<void> {
  const reconnect = notification?.reconnect;
  cancelDirectoryRefresh();
  if (reconnect) recheckLoadedBindings();
  if (visible || reconnect) void checkUnconfirmedDeletions();
  return catchUpDirectories(hint);
}

/** Reconnect, focus and window-shown events can request the same active list. */
export function refreshVisibleSessions(): Promise<void> {
  if (navigationRefresh) return navigationRefresh;
  const { loaded, loading, error } = activeDirectory.getVisibleSnapshot();
  const tasks = [refreshSessionDirectories(undefined, true)];
  // The active sidebar can be mounting while another view is already loaded.
  if (!loaded && !loading && !error) tasks.push(useSessionsStore.getState().refresh());
  else if (bindingRetry) void refreshIMProviders().catch(() => {});
  const read = Promise.all(tasks).then(() => {}).finally(() => {
    if (navigationRefresh === read) navigationRefresh = null;
  });
  navigationRefresh = read;
  return read;
}

type ArchivedIdentity = Pick<SessionSummary, "created_at" | "archived_at">;

interface ArchivedSessionsState {
  list: SessionSummary[];
  query: string;
  loading: boolean;
  loaded: boolean;
  error: boolean;
  pendingIds: string[];
  deletingAll: boolean;
  pendingCleanups: Record<string, WorkspaceCleanupReceipt>;
  deletionUnconfirmed: boolean;
  unconfirmedDeletions: Record<string, { operationId: string; sessionId?: string }>;
  refreshCleanups: () => Promise<void>;
  setQuery: (query: string) => void;
  refresh: () => Promise<void>;
  unarchive: (sessionId: string) => Promise<boolean>;
  remove: (sessionId: string, confirmed?: ArchivedIdentity) => Promise<boolean>;
  removeAll: () => Promise<boolean>;
}

let sessionsChangedSubscriberStarted = false;

function pendingCleanup(receipt?: WorkspaceCleanupReceipt) {
  return !receipt || receipt.reconciliation_required || receipt.pending_object
    || !["complete", "absent", "not_managed", "retained"].includes(receipt.status);
}

export const useSessionsStore = create<SessionsState>(() => ({
  list: [],
  imTypesBySession: {},
  loading: false,
  loaded: false,
  error: false,
  refresh() {
    if (bindingRetry || !useSessionsStore.getState().loaded) void refreshIMProviders().catch(() => {});
    return activeDirectory.refresh();
  },
  async rename(sessionId, title) {
    try {
      await sessionsApi.rename(sessionId, title);
      await emitSessionsChanged({ sessionId, action: "rename" });
      await refreshSessionDirectories();
      return true;
    } catch {
      return false;
    }
  },
  async archive(sessionId) {
    try {
      await sessionsApi.archive(sessionId);
      await emitSessionsChanged({ sessionId, action: "archive" });
      await refreshSessionDirectories();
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
  error: false,
  pendingIds: [],
  deletingAll: false,
  pendingCleanups: {},
  deletionUnconfirmed: false,
  unconfirmedDeletions: {},
  async refreshCleanups() {
    const generation = directoryGeneration;
    for (const { operationId, sessionId } of Object.values(get().unconfirmedDeletions)) {
      try {
        const result = await sessionsApi.deletionResult(operationId);
        if (generation !== directoryGeneration) return;
        if ("status" in result || get().unconfirmedDeletions[deletionKey(sessionId)]?.operationId !== operationId) continue;
        acceptDeletionReceipt(sessionId, operationId, result);
        forgetDeletion(sessionId, operationId);
      } catch (error) {
        if (generation !== directoryGeneration) return;
        if (deletionRejected(error)) forgetDeletion(sessionId, operationId);
        // A missing operation can also mean its original request is still in transit.
      }
    }
    for (const [sessionId, previous] of Object.entries(get().pendingCleanups)) {
      try {
        const result = await sessionsApi.workspaceCleanup(sessionId);
        if (generation !== directoryGeneration) return;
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
    const query = get().query;
    await archivedDirectory.refresh(query);
    const state = get();
    if (state.query === query && !state.loading && !state.error) await checkUnconfirmedDeletions();
  },
  async unarchive(sessionId) {
    setPending(sessionId, true);
    try {
      await sessionsApi.unarchive(sessionId);
      await emitSessionsChanged({ sessionId, action: "unarchive" });
      await refreshSessionDirectories();
      return true;
    } catch {
      return false;
    } finally {
      setPending(sessionId, false);
    }
  },
  async remove(sessionId, confirmed) {
    if (get().pendingIds.includes(sessionId) || get().deletingAll) return false;
    setPending(sessionId, true);
    try {
      return await submitDeletion(sessionId, confirmed);
    } finally {
      setPending(sessionId, false);
    }
  },
  async removeAll() {
    if (get().deletingAll || get().pendingIds.length) return false;
    set({ deletingAll: true });
    try {
      return await submitDeletion();
    } finally {
      set({ deletingAll: false });
    }
  },
}));

// List progress cannot prove that a lost deletion reply completed. Reconcile
// only the existing operation IDs, never issue a second deletion during sync.
let cleanupRead: Promise<void> | undefined;
function checkUnconfirmedDeletions() {
  const state = useArchivedSessionsStore.getState();
  if (!state.deletionUnconfirmed || state.deletingAll || state.pendingIds.length) return;
  if (cleanupRead) return cleanupRead;
  const read = state.refreshCleanups().finally(() => {
    if (read === cleanupRead) cleanupRead = undefined;
  });
  cleanupRead = read;
  return read;
}

async function submitDeletion(sessionId?: string, confirmed?: ArchivedIdentity): Promise<boolean> {
  let operationId: string | undefined;
  const generation = directoryGeneration;
  try {
    operationId = await deletionOperation(sessionId);
    if (confirmed) {
      // The confirmation dialog can outlive its page. Recheck the selected
      // identity, including archived_at, without expanding the deletion scope.
      const current = sessionId && typeof sessionsApi.directory === "function"
        ? (await lookupSessions([sessionId], { scope: "archived", include_config: false }).catch(() => []))[0]
        : useArchivedSessionsStore.getState().list.find((session) => session.session_id === sessionId);
      if (!current || current.session_id !== sessionId || current.created_at !== confirmed.created_at
        || current.archived_at !== confirmed.archived_at) return false;
    }
    if (generation !== directoryGeneration) return false;
    const result = sessionId === undefined
      ? await sessionsApi.deleteArchived({ operationId })
      : await sessionsApi.delete(sessionId, operationId);
    acceptDeletionReceipt(sessionId, operationId, result);
  } catch (error) {
    if (operationId && deletionRejected(error)) forgetDeletion(sessionId, operationId);
    else rememberUnconfirmed(sessionId, operationId);
    await refreshSessionDirectories();
    return false;
  }
  forgetDeletion(sessionId, operationId);
  await emitSessionsChanged(sessionId === undefined
    ? { action: "delete-archived" } : { sessionId, action: "delete" });
  await refreshSessionDirectories();
  return true;
}

function deletionKey(sessionId?: string) {
  return sessionId === undefined ? "archived" : `session:${sessionId}`;
}

async function deletionOperation(sessionId?: string): Promise<string> {
  const known = useArchivedSessionsStore.getState().unconfirmedDeletions[deletionKey(sessionId)];
  if (known) return known.operationId;
  // A reopened settings window can discover unfinished work from the bridge journal.
  const kind: PendingDeletion["kind"] = sessionId === undefined ? "archived" : "single";
  const selection = sessionId ?? "";
  const { operations } = await sessionsApi.pendingDeletions(kind, selection);
  if (operations.length === 0) return crypto.randomUUID();
  const [operation] = operations;
  if (operations.length !== 1 || operation.kind !== kind || operation.selection !== selection
    || operation.status !== "pending" || !operation.operation_id) throw new Error("deletion_scope_mismatch");
  return operation.operation_id;
}

function rememberUnconfirmed(sessionId: string | undefined, operationId: string | undefined) {
  useArchivedSessionsStore.setState((state) => ({
    deletionUnconfirmed: true,
    unconfirmedDeletions: operationId
      ? { ...state.unconfirmedDeletions, [deletionKey(sessionId)]: { operationId, sessionId } }
      : state.unconfirmedDeletions,
  }));
}

function forgetDeletion(sessionId: string | undefined, operationId: string) {
  useArchivedSessionsStore.setState((state) => {
    const key = deletionKey(sessionId);
    const known = state.unconfirmedDeletions[key];
    if (known && known.operationId !== operationId) return state;
    const unconfirmedDeletions = { ...state.unconfirmedDeletions };
    delete unconfirmedDeletions[key];
    return { unconfirmedDeletions, deletionUnconfirmed: Object.keys(unconfirmedDeletions).length > 0 };
  });
}

function deletionRejected(error: unknown): boolean {
  return typeof error === "object" && error !== null && "code" in error && error.code === "deletion_rejected";
}

function acceptDeletionReceipt(
  sessionId: string | undefined,
  operationId: string,
  result: DeleteArchivedResult | DeleteSessionResult,
) {
  if (result.operation_id !== undefined && result.operation_id !== operationId) {
    throw new Error("deletion_operation_mismatch");
  }
  if (sessionId === undefined && "session_ids" in result && result.deleted === result.session_ids.length
    && result.deleted === new Set(result.session_ids).size) {
    recordCleanups(result.session_ids, result.workspace_cleanup ?? {});
  } else if (sessionId !== undefined && "session_id" in result && result.deleted === true && result.session_id === sessionId) {
    recordCleanups([sessionId], result.workspace_cleanup ? { [sessionId]: result.workspace_cleanup } : {});
  } else throw new Error("delete_identity_mismatch");
}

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

// Controller snapshots contain only the retained page window. Keep the previous
// confirmed rows through a temporary disconnect or a failed first read after reset.
activeDirectory.subscribe(() => {
  const { loaded, items, loading, error } = activeDirectory.getVisibleSnapshot();
  useSessionsStore.setState({ loading, error, ...(loaded && { list: items, loaded }) });
});

archivedDirectory.subscribe(() => {
  const { loaded, items, loading, error, query } = archivedDirectory.getVisibleSnapshot();
  // A new search can be waiting for its debounce timer while the old request settles.
  if (query !== useArchivedSessionsStore.getState().query) return;
  useArchivedSessionsStore.setState({ loading, error, ...(loaded && { list: items, loaded }) });
});

let directoryGeneration = 0;
let bindingFlight: Promise<ProviderInfo[]> | undefined;
let bindingRetry = false;
// Only IM targets survive page eviction. Null means their identity has not
// appeared in a navigation page yet, or a removal has been confirmed.
let bindingTargets = new Map<string, string | null>();

/** One read for the IM panel and the sidebar. An explicit change invalidates a
 * pending older response; a temporary error never implies that a badge is gone. */
export async function refreshIMProviders(changed = false): Promise<ProviderInfo[]> {
  if (!changed && bindingFlight) return bindingFlight;
  const flight: Promise<ProviderInfo[]> = imApi.listProviders().then((providers) => {
    if (bindingFlight !== flight) throw new DOMException("Superseded IM read", "AbortError");
    const targets = new Map<string, string | null>();
    for (const provider of providers) {
      if (provider.session_id && provider.binding_status !== "unbound") {
        targets.set(provider.session_id, bindingTargets.get(provider.session_id) ?? null);
      }
    }
    bindingTargets = targets;
    const imTypesBySession = collectBoundIMTypesBySession(providers);
    const previous = useSessionsStore.getState().imTypesBySession;
    let dirty = Object.keys(previous).length !== Object.keys(imTypesBySession).length;
    for (const [id, types] of Object.entries(imTypesBySession)) {
      const old = previous[id];
      if (old?.length === types.length && old.every((type, i) => type === types[i])) imTypesBySession[id] = old;
      else dirty = true;
    }
    if (dirty) useSessionsStore.setState({ imTypesBySession });
    return providers;
  });
  bindingFlight = flight;
  try {
    const providers = await flight;
    if (bindingFlight === flight) bindingRetry = false;
    return providers;
  } catch (error) {
    if (bindingFlight === flight) bindingRetry = true;
    throw error;
  } finally {
    if (bindingFlight === flight) bindingFlight = undefined;
  }
}

onDirectoryChanges(({ removed, items, reset }) => {
  if (!bindingTargets.size) return;
  const { imTypesBySession, list } = useSessionsStore.getState();
  let check = reset;
  for (const id of removed) {
    if (!bindingTargets.has(id)) continue;
    bindingTargets.set(id, null);
    if (imTypesBySession[id]) check = true;
  }
  let identities: Map<string, string> | undefined;
  for (const item of items) {
    const id = item.session_id;
    if (!bindingTargets.has(id)) continue;
    let previous = bindingTargets.get(id);
    if (!previous) {
      identities ??= new Map(list.map(row => [row.session_id, row.created_at]));
      previous = identities.get(id);
    }
    if (previous ? previous !== item.created_at : !imTypesBySession[id]) check = true;
    bindingTargets.set(id, item.created_at);
  }
  if (check) void refreshIMProviders(true).catch(() => {});
});

export function resetSessionDirectoryReads(): void {
  cancelDirectoryRefresh();
  directoryGeneration++;
  bindingFlight = undefined;
  cleanupRead = undefined;
  navigationRefresh = null;
  bindingTargets.clear();
  bindingRetry = false;
  resetDirectories();
}

export function retireSessionDirectoryReads(): void {
  directoryGeneration++;
  bindingFlight = undefined;
  cleanupRead = undefined;
  navigationRefresh = null;
  retireDirectoryReads();
}

function bindingChanged(payload: SessionsChangedPayload | null | undefined): boolean {
  return payload?.action === "im-bind" || payload?.action === "im-unbind";
}

function recheckLoadedBindings(changed = false): void {
  const { loaded, loading } = useSessionsStore.getState();
  if (loaded || loading) void refreshIMProviders(changed).catch(() => {});
}

function handleSessionsChanged(payload: SessionsChangedPayload | null | undefined): void {
  if (payload?.originId === sessionsEventOrigin) return;
  if (bindingChanged(payload)) recheckLoadedBindings(true);
  if (payload?.action !== "im-unbind" && (payload?.action !== "im-bind" || payload.created !== false)) {
    void refreshSessionDirectories();
  }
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
): Promise<ProviderInfo[] | undefined> {
  const eventPayload = { ...payload, originId: sessionsEventOrigin };
  const providers = bindingChanged(eventPayload) ? refreshIMProviders(true).catch(() => undefined) : undefined;
  // The binding wizard can create a new target in this same window.
  if (payload.action === "im-bind" && payload.created !== false) void refreshSessionDirectories();
  if (isTauri()) {
    await emit(SESSIONS_CHANGED_EVENT, eventPayload).catch(() => {});
  }
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent(SESSIONS_CHANGED_EVENT, { detail: eventPayload }));
  }
  return providers;
}
