import { create } from "zustand";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { notificationsApi } from "@/services/api/notifications";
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
  ownedAttempts: Record<string, number>;
  merge: (items: AgentNotification[]) => void;
  expand: (id: string) => void;
}

export const useNotificationStore = create<NotificationState>((set) => ({
  bubbleCandidates: [], unsettledCount: 0, expanded: {}, ready: false, ownedAttempts: {},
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

let generation = 0;
let cursor: string | undefined;
let refreshPromise: Promise<void> | null = null;
let refreshAgain = false;
let windowId = "";
const preparing = new Set<string>();
const presenting = new Set<string>();
const dismissing = new Set<string>();
const retryAfter = new Map<string, number>();

export function refreshNotifications({ recheckAfterPending = true } = {}): Promise<void> {
  if (refreshPromise) {
    if (recheckAfterPending) refreshAgain = true;
    return refreshPromise;
  }
  const token = generation;
  const promise = Promise.resolve().then(async () => {
    try {
      do {
        if (token !== generation) return;
        refreshAgain = false;
        try {
          const snapshot = await notificationsApi.snapshot(cursor);
          if (token !== generation) return;
          cursor = snapshot.cursor;
          useNotificationStore.getState().merge(snapshot.notifications);
          useNotificationStore.setState({ ready: true });
        } catch (error) {
          if (token !== generation) return;
          useNotificationStore.setState({ ready: false });
          if (import.meta.env.DEV) console.debug("notification snapshot unavailable", error);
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
  if (!store.ready || !item || !unsettled(item)
    || (item.delivery.status === "prepared" && store.ownedAttempts[id] === item.delivery.attempt)
    || preparing.has(id) || (retryAfter.get(id) ?? 0) > Date.now()) return;
  if (!windowId) windowId = crypto.randomUUID();
  const token = generation;
  preparing.add(id);
  try {
    const result = await notificationsApi.prepare(id, item.version, windowId);
    if (token === generation) {
      useNotificationStore.getState().merge([result.notification]);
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
    preparing.delete(id);
  }
}

/** Called only after DOM visibility AND a current native layout confirmation. */
export async function recordNotificationPresented(
  id: string, text: string, truncated: boolean,
): Promise<void> {
  const item = getNotificationRecord(id);
  if (!useNotificationStore.getState().ready || !item || item.delivery.status !== "prepared" || retiredWorkspaceNotice(item)
    || useNotificationStore.getState().ownedAttempts[id] !== item.delivery.attempt
    || presenting.has(id) || (retryAfter.get(`present:${id}`) ?? 0) > Date.now()) return;
  const token = generation;
  presenting.add(id);
  try {
    const result = await notificationsApi.presented(id, item.delivery.attempt, text, truncated);
    if (token !== generation) return;
    useNotificationStore.getState().merge([result.notification]);
  } catch (error) {
    if (token !== generation) return;
    retryAfter.set(`present:${id}`, Date.now() + RETRY_MS);
    if (import.meta.env.DEV) console.debug("notification presentation receipt deferred", error);
    await refreshNotifications();
  } finally {
    presenting.delete(id);
  }
}

export async function dismissNotification(id: string): Promise<void> {
  let item = getNotificationRecord(id);
  if (!item || dismissing.has(id)) return;
  dismissing.add(id);
  const token = generation;
  try {
    for (let attempt = 0; attempt < 3; attempt += 1) {
      try {
        const result = await notificationsApi.dismiss(id, item.version);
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
  } finally { dismissing.delete(id); }
}

/** Only the bubble entry starts this owner; other windows never acknowledge presentation. */
export function startNotificationSubscriber(): () => void {
  if (!isTauri()) return () => {};
  const token = ++generation;
  cursor = undefined;
  refreshPromise = null;
  windowId = crypto.randomUUID();
  const unlisteners: UnlistenFn[] = [];
  let stopped = false;
  void (async () => {
    for (const [eventName, callback] of [
      ["notification://changed", (event: { payload: PushEnvelope }) => {
        if (event.payload.notification) useNotificationStore.getState().merge([event.payload.notification]);
        else void refreshNotifications();
      }],
      ["notification://push-reconnected", () => { void refreshNotifications(); }],
      ["settings://changed", () => { void refreshNotifications(); }],
    ] as const) {
      const unlisten = await listen<PushEnvelope>(eventName, (event) => {
        if (!stopped && token === generation) callback(event);
      });
      if (stopped) { unlisten(); return; }
      unlisteners.push(unlisten);
    }
    await refreshNotifications();
  })().catch((error) => console.warn("notification subscription unavailable", error));
  let timer: ReturnType<typeof setTimeout>;
  let scheduledDelay: number | undefined;
  function schedule(): void {
    if (stopped || generation !== token) return;
    // Old Bridges return full snapshots. Keep their original retry cadence.
    const { ready, unsettledCount } = useNotificationStore.getState();
    const delay = cursor && ready && !unsettledCount
      ? IDLE_SYNC_MS : RETRY_MS;
    if (scheduledDelay === delay) return;
    clearTimeout(timer);
    scheduledDelay = delay;
    timer = setTimeout(() => {
      scheduledDelay = undefined;
      void refreshNotifications({ recheckAfterPending: false }).then(() => {
        if (stopped || generation !== token) return;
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
  return () => {
    stopped = true;
    generation += 1;
    clearTimeout(timer);
    unsubscribe();
    unlisteners.forEach((unlisten) => unlisten());
    useNotificationStore.setState({ ready: false, ownedAttempts: {} });
  };
}

export function resetNotificationsForTests(): void {
  generation += 1;
  cursor = undefined;
  records.clear();
  refreshPromise = null;
  windowId = "";
  preparing.clear(); presenting.clear(); dismissing.clear(); retryAfter.clear();
  useNotificationStore.setState({ bubbleCandidates: [], unsettledCount: 0, expanded: {}, ready: false, ownedAttempts: {} });
}
