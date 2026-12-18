import { create } from "zustand";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { notificationsApi } from "@/services/api/notifications";
import { getLocalServiceSnapshot, subscribeLocalService } from "@/services/runtime";
import { BUBBLE_VISIBLE_TOASTS } from "@/components/pet/bubbleWindowSize";
import type { AgentNotification, NotificationKind } from "@/types/notification";
import type { PushEnvelope } from "@/types/push";
import { isTauri } from "@/utils/tauri";

const PRIORITIES: Record<NotificationKind, number> = {
  needs_action: 0, run_failed: 1, run_interrupted: 1, todo_due: 2, reply_ready: 3, ambient: 4,
};
const RETRY_MS = 5_000;
const IDLE_SYNC_MS = 30_000;
// Point lookups retain terminal revisions across push, receipt and snapshot races.
// Only immutable views are published to React.
const records = new Map<string, AgentNotification>();

export function getNotificationRecord(id: string): AgentNotification | undefined {
  return records.get(id);
}

// The Bridge retires these ledger entries. A replay from an older snapshot must
// neither occupy a visible slot nor keep delivery retries running meanwhile.
function retiredWorkspaceNotice(item: AgentNotification): boolean {
  return item.kind === "needs_action" && item.approvalId === null && item.runId === null
    && Boolean(item.sessionId) && /^workspace:[a-f0-9]{64}$/.test(item.eventKey);
}

function unsettled(item: AgentNotification | undefined): boolean {
  return (item?.delivery.status === "pending" || item?.delivery.status === "prepared")
    && !retiredWorkspaceNotice(item);
}

function bubbleCandidate(item: AgentNotification | undefined): boolean {
  return item?.generationStatus === "ready"
    && (unsettled(item) || (item.delivery.status === "presented" && !retiredWorkspaceNotice(item)));
}

function compareCandidates(a: AgentNotification, b: AgentNotification): number {
  return (PRIORITIES[a.kind] ?? 4) - (PRIORITIES[b.kind] ?? 4)
    || a.createdAt.localeCompare(b.createdAt) || a.notificationId.localeCompare(b.notificationId);
}

function mergeCandidates(
  previous: readonly AgentNotification[], changes: ReadonlyMap<string, AgentNotification | null>,
): readonly AgentNotification[] {
  if (!changes.size) return previous;
  const additions = Array.from(changes.values()).filter((item) => item !== null).sort(compareCandidates);
  const next: AgentNotification[] = [];
  let i = 0;
  for (const row of previous) {
    if (changes.has(row.notificationId)) continue;
    while (i < additions.length && compareCandidates(additions[i], row) < 0) next.push(additions[i++]);
    next.push(row);
  }
  while (i < additions.length) next.push(additions[i++]);
  return next;
}

export function selectBubbleNotifications(
  candidates: readonly AgentNotification[], closing?: ReadonlySet<string>,
): AgentNotification[] {
  const selected: AgentNotification[] = [];
  for (const item of candidates) {
    if (!closing?.has(item.notificationId)) selected.push(item);
    if (selected.length === BUBBLE_VISIBLE_TOASTS) break;
  }
  return selected;
}

interface NotificationState {
  bubbleCandidates: readonly AgentNotification[];
  unsettledCount: number;
  expanded: Record<string, boolean>;
  ready: boolean;
  deliveryGeneration: number;
  ownedAttempts: Record<string, number>;
  merge: (items: AgentNotification[]) => void;
  expand: (id: string) => void;
}

export const useNotificationStore = create<NotificationState>((set) => ({
  bubbleCandidates: [], unsettledCount: 0, expanded: {}, ready: false, ownedAttempts: {}, deliveryGeneration: 0,
  merge: (items) => set((state) => {
    const changes = new Map<string, AgentNotification | null>();
    let unsettledCount = state.unsettledCount;
    for (const item of items) {
      if (!item.notificationId || !Number.isSafeInteger(item.version)) continue;
      const previous = records.get(item.notificationId);
      if (previous && previous.version >= item.version) continue;
      records.set(item.notificationId, item);
      unsettledCount += Number(unsettled(item)) - Number(unsettled(previous));
      if (bubbleCandidate(item)) changes.set(item.notificationId, item);
      else if (bubbleCandidate(previous)) changes.set(item.notificationId, null);
    }
    const bubbleCandidates = mergeCandidates(state.bubbleCandidates, changes);
    return bubbleCandidates === state.bubbleCandidates && unsettledCount === state.unsettledCount
      ? state : { bubbleCandidates, unsettledCount };
  }),
  expand: (id) => set((state) => ({ expanded: { ...state.expanded, [id]: true } })),
}));

// A subscriber outlives a Bridge process. A delivery operation cannot.
let stopSubscriber: (() => void) | undefined;
let generation = 0;
let delivery: ReturnType<typeof notificationsApi.forRuntime> | null = null;
let cursor: string | undefined;
let pushesDuringRead: Map<string, AgentNotification> | null = null;
let refreshPromise: Promise<void> | null = null;
let refreshAgain = false;
let windowId = "";
const preparing = new Set<string>();
const presenting = new Set<string>();
const dismissing = new Set<string>();
const retryAfter = new Map<string, number>();

function invalidateAttempts(clearLedger: boolean): void {
  generation += 1;
  preparing.clear(); presenting.clear(); dismissing.clear(); retryAfter.clear();
  if (clearLedger) {
    records.clear();
    cursor = undefined;
  }
  useNotificationStore.setState({
    ready: false, ownedAttempts: {}, deliveryGeneration: generation,
    ...(clearLedger ? { bubbleCandidates: [], unsettledCount: 0, expanded: {} } : {}),
  });
}

function changeOwner(next: typeof delivery, clearLedger = false): void {
  delivery = next;
  refreshPromise = null;
  refreshAgain = false;
  pushesDuringRead = null;
  invalidateAttempts(clearLedger);
}

// A different ledger or a rewind makes the server return a complete snapshot.
// Keep the incremental cursor when only the Bridge process changed.
function ledgerReplaced(previous: string, next: string | undefined): boolean {
  if (!next) return true;
  const [epoch, revision] = previous.split(".");
  const [current, latest] = next.split(".");
  return epoch !== current || !/^\d+$/.test(revision) || !/^\d+$/.test(latest)
    || BigInt(latest) < BigInt(revision);
}

export function refreshNotifications({ recheckAfterPending = true } = {}): Promise<void> {
  const api = delivery;
  if (!api) return Promise.resolve();
  if (refreshPromise) {
    if (recheckAfterPending) refreshAgain = true;
    return refreshPromise;
  }
  let token = generation;
  const promise = Promise.resolve().then(async () => {
    try {
      do {
        if (token !== generation) return;
        refreshAgain = false;
        try {
          const whileReading = new Map<string, AgentNotification>();
          pushesDuringRead = whileReading;
          const snapshot = await api.snapshot(cursor);
          if (token !== generation) return;
          const reset = cursor && ledgerReplaced(cursor, snapshot.cursor);
          if (reset) {
            invalidateAttempts(true);
            token = generation;
          }
          cursor = snapshot.cursor;
          useNotificationStore.getState().merge(snapshot.notifications);
          if (reset) useNotificationStore.getState().merge([...whileReading.values()]);
          useNotificationStore.setState({ ready: true });
        } catch (error) {
          if (token !== generation) return;
          useNotificationStore.setState({ ready: false });
          if (import.meta.env.DEV) console.debug("notification snapshot unavailable", error);
        } finally {
          if (token === generation) pushesDuringRead = null;
        }
      } while (refreshAgain);
    } finally {
      if (refreshPromise === promise) refreshPromise = null;
    }
  });
  refreshPromise = promise;
  return promise;
}

/** Prepare only items selected for the visible stack; sound is owned by native push. */
export async function prepareNotification(id: string): Promise<void> {
  const store = useNotificationStore.getState();
  const item = getNotificationRecord(id);
  if (!delivery || !store.ready || !item || !unsettled(item)
    || (item.delivery.status === "prepared" && store.ownedAttempts[id] === item.delivery.attempt)
    || preparing.has(id) || (retryAfter.get(id) ?? 0) > Date.now()) return;
  if (!windowId) windowId = crypto.randomUUID();
  const token = generation;
  preparing.add(id);
  try {
    const result = await delivery.prepare(id, item.version, windowId);
    if (token === generation) {
      useNotificationStore.getState().merge([result.notification]);
      const current = getNotificationRecord(id);
      if (current?.delivery.status !== "prepared" || current.delivery.attempt !== result.attempt) return;
      useNotificationStore.setState((state) => ({
        ownedAttempts: { ...state.ownedAttempts, [id]: result.attempt },
      }));
    }
  } catch (error) {
    if (token !== generation) return;
    retryAfter.set(id, Date.now() + RETRY_MS);
    if (import.meta.env.DEV) console.debug("notification preparation deferred", error);
    await refreshNotifications();
  } finally {
    if (token === generation) preparing.delete(id);
  }
}

/** Called only after DOM visibility AND a current native layout confirmation. */
export async function recordNotificationPresented(
  id: string, text: string, truncated: boolean, rendered?: { generation: number; attempt: number },
): Promise<void> {
  const item = getNotificationRecord(id);
  if (!delivery || (rendered && (rendered.generation !== generation || rendered.attempt !== item?.delivery.attempt))) return;
  if (!useNotificationStore.getState().ready || !item || item.delivery.status !== "prepared" || retiredWorkspaceNotice(item)
    || useNotificationStore.getState().ownedAttempts[id] !== item.delivery.attempt
    || presenting.has(id) || (retryAfter.get(`present:${id}`) ?? 0) > Date.now()) return;
  const token = generation;
  presenting.add(id);
  try {
    const result = await delivery.presented(id, item.delivery.attempt, text, truncated);
    if (token !== generation) return;
    useNotificationStore.getState().merge([result.notification]);
  } catch (error) {
    if (token !== generation) return;
    retryAfter.set(`present:${id}`, Date.now() + RETRY_MS);
    if (import.meta.env.DEV) console.debug("notification presentation receipt deferred", error);
    await refreshNotifications();
  } finally {
    if (token === generation) presenting.delete(id);
  }
}

export async function dismissNotification(id: string): Promise<void> {
  let item = getNotificationRecord(id);
  const api = delivery;
  if (!api || !useNotificationStore.getState().ready || !item || dismissing.has(id)) return;
  dismissing.add(id);
  const token = generation;
  try {
    for (let attempt = 0; attempt < 3; attempt += 1) {
      try {
        const result = await api.dismiss(id, item.version);
        if (token === generation) useNotificationStore.getState().merge([result.notification]);
        return;
      } catch (error) {
        if (token !== generation) return;
        if (import.meta.env.DEV) console.debug("notification dismissal deferred", error);
        await refreshNotifications();
        const current = getNotificationRecord(id);
        if (token !== generation || !current || current.version <= item.version
          || ["dismissed", "invalidated"].includes(current.delivery.status)) return;
        // Preparation/presentation may advance the version while a close is in flight.
        // A newer active revision still carries the same user's close intent.
        item = current;
      }
    }
  } finally { if (token === generation) dismissing.delete(id); }
}

/** Only the bubble entry starts this owner; other windows never acknowledge presentation. */
export function startNotificationSubscriber(): () => void {
  if (!isTauri()) return () => {};
  stopSubscriber?.();
  changeOwner(null, true);
  windowId = crypto.randomUUID();
  const unlisteners: UnlistenFn[] = [];
  let stopped = false;
  let currentInstance: string | null = null;
  const recheckService = () => getLocalServiceSnapshot("bridge").catch((error) => {
    if (import.meta.env.DEV) console.debug("notification owner unavailable", error);
  });
  void (async () => {
    const handlers = {
      "notification://changed": (payload: PushEnvelope) => {
        if (!currentInstance) return;
        if (payload?.runtime_instance_id && payload.runtime_instance_id !== currentInstance) return;
        const item = payload?.notification;
        if (!item || !payload.runtime_instance_id) { void refreshNotifications(); return; }
        if (pushesDuringRead && (pushesDuringRead.get(item.notificationId)?.version ?? -1) < item.version) {
          pushesDuringRead.set(item.notificationId, item);
        }
        useNotificationStore.getState().merge([item]);
      },
      "notification://push-reconnected": (payload: { runtimeInstanceId?: string } | null) => {
        // A reconnect is a hint. Only the native supervisor can change ownership.
        if (!currentInstance || payload?.runtimeInstanceId !== currentInstance) void recheckService();
        if (!payload?.runtimeInstanceId || payload.runtimeInstanceId === currentInstance) void refreshNotifications();
      },
      "settings://changed": () => { void refreshNotifications(); },
    };
    for (const [eventName, callback] of Object.entries(handlers)) {
      try {
        const unlisten = await listen<PushEnvelope & { runtimeInstanceId?: string }>(eventName, (event) => {
          if (!stopped) callback(event.payload);
        });
        if (stopped) { unlisten(); return; }
        unlisteners.push(unlisten);
      } catch (error) {
        if (stopped) return;
        console.warn("notification subscription unavailable", eventName, error);
      }
    }
    unlisteners.push(subscribeLocalService("bridge", (snapshot) => {
      if (stopped) return;
      const next = snapshot.phase === "ready" ? snapshot.instanceId : null;
      if (currentInstance === next) return;
      currentInstance = next;
      changeOwner(next ? notificationsApi.forRuntime(next) : null, !cursor);
      if (next) void refreshNotifications();
    }));
  })().catch((error) => console.warn("notification subscription unavailable", error));
  let timer: ReturnType<typeof setTimeout>;
  let scheduledDelay: number | undefined;
  function schedule(): void {
    if (stopped) return;
    // Old Bridges return full snapshots. Keep their original retry cadence.
    const { ready, unsettledCount } = useNotificationStore.getState();
    const delay = cursor && ready && !unsettledCount
      ? IDLE_SYNC_MS : RETRY_MS;
    if (scheduledDelay === delay) return;
    clearTimeout(timer);
    scheduledDelay = delay;
    timer = setTimeout(() => {
      scheduledDelay = undefined;
      if (!currentInstance) {
        void recheckService().then(schedule);
        return;
      }
      const owner = generation;
      void refreshNotifications({ recheckAfterPending: false }).then(() => {
        if (stopped || owner !== generation) return;
        const state = useNotificationStore.getState();
        if (state.unsettledCount) {
          for (const item of selectBubbleNotifications(state.bubbleCandidates)) {
            void prepareNotification(item.notificationId);
          }
        }
        schedule();
      });
    }, delay);
  }
  const unsubscribe = useNotificationStore.subscribe(schedule);
  schedule();
  stopSubscriber = () => {
    if (stopped) return;
    stopped = true;
    stopSubscriber = undefined;
    clearTimeout(timer);
    unsubscribe();
    unlisteners.forEach((unlisten) => unlisten());
    changeOwner(null);
  };
  return stopSubscriber;
}

export function resetNotificationsForTests(): void {
  stopSubscriber?.();
  windowId = "";
  changeOwner(notificationsApi, true);
}
