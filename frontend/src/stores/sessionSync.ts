import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { runsApi } from "@/services";
import type { PushEnvelope } from "@/types/push";
import { currentBridgeOwner } from "./sessionSync/bridgeOwner";
import { isTauri } from "@/utils/tauri";
import { observeWebChatRun, runEventQueue, stopWebChatObservation, useConversationStore } from "./conversation";
import { isSessionBusy } from "./runPresentation";
import { useConnectionStore } from "./connection";
import { useCommandRuntimeStore } from "./commandRuntime";
import { useFilesystemApprovalsStore } from "./filesystemApprovals";
import { hasLegacyReaders } from "./sessionDirectory";
import { cancelDirectoryRefresh, retireSessionDirectoryReads, scheduleDirectoryRefresh } from "./sessions";

const DETAIL_DEBOUNCE_MS = 80;

let generation = 0;
const highestRevision = new Map<string, number>();
const highestApprovalModeRevision = new Map<string, number>();
const pendingDetail = new Map<string, number>();
let detailTimer: ReturnType<typeof setTimeout> | null = null;
interface RuntimeReattachState {
  owner: string | null;
  buffered: PushEnvelope[];
  result?: Promise<void>;
}

const runtimeReattachments = new Map<string, RuntimeReattachState>();
const RETRY_DELAYS = [300, 1200, 4000];
let retryTimer: ReturnType<typeof setTimeout> | undefined;
let calibration: Promise<void> | undefined;

function resetRuntimeReads(owner?: string) {
  for (const [id, pending] of runtimeReattachments) {
    if (!owner || owner !== pending.owner) runtimeReattachments.delete(id);
  }
  highestRevision.clear();
  highestApprovalModeRevision.clear();
  pendingDetail.clear();
  cancelDirectoryRefresh();
  if (detailTimer !== null) clearTimeout(detailTimer);
  detailTimer = null;
}

function resetSync() {
  calibration = undefined;
  clearTimeout(retryTimer);
  resetRuntimeReads();
  runEventQueue.clear();
}

function acceptsEnvelope(env: PushEnvelope): boolean {
  const incoming = env.runtime_instance_id ?? env.run?.runtime_instance_id;
  if (env.run?.runtime_instance_id && env.run.runtime_instance_id !== incoming) return false;
  return currentBridgeOwner(incoming);
}

function applyRunChangedEnvelope(env: PushEnvelope): void {
  if (env.kind !== "run_changed" || !env.run) return;
  const store = useConversationStore.getState();
  if (env.session_id !== env.run.session_id || (env.run_id && env.run_id !== env.run.run_id)) return;
  if (store.runSnapshots[env.run.run_id] === env.run) return;
  store.applyRunSnapshot(env.run);
  if (useConversationStore.getState().runSnapshots[env.run.run_id] !== env.run) return;
  if (env.run.status === "terminal") {
    useCommandRuntimeStore.getState().finishRun(env.run.run_id);
    useFilesystemApprovalsStore.getState().finishRun(env.run.run_id);
  }
  if (
    env.run.status === "terminal"
    && useConversationStore.getState().currentSessionId === env.run.session_id
    && !isSessionBusy(useConversationStore.getState(), env.run.session_id)
  ) {
    void useConversationStore.getState().refreshCurrentSession(env.run.session_id);
  }
}

function applyRunEventEnvelope(env: PushEnvelope, allowReattach: boolean): void {
  if (
    env.kind !== "run_event"
    || env.presentation !== "conversation"
    || !env.session_id
    || !env.run_id
    || env.events.length === 0
  ) return;
  const state = useConversationStore.getState();
  if (state.currentSessionId !== env.session_id && !state.sessionViews[env.session_id]) {
    // There is no projection to receive this delta. The first open must replay
    // it from the owner's journal instead of skipping a cursor we never applied.
    return;
  }
  const owner = state.runtimeInstanceId;
  const eventRuntimeId = env.runtime_instance_id ?? owner;
  if (owner && eventRuntimeId !== owner) {
    if (allowReattach) void reattachSessionRuntimeForSync(env.session_id, generation, env);
    return;
  }
  if (state.runSnapshots[env.run_id]?.status === "terminal") return;
  if (eventRuntimeId && !owner) state.observeRuntimeIdentity(eventRuntimeId);
  const seq = env.run_event_seq;
  const eventSeq = Number.isSafeInteger(seq) && (seq ?? 0) > 0 ? seq! : 0;
  if (eventRuntimeId && allowReattach
    && eventSeq > runEventQueue.queued(env.session_id, env.run_id, eventRuntimeId) + 1) {
    void reattachSessionRuntimeForSync(env.session_id, generation, env);
    return;
  }
  runEventQueue.enqueue(env.session_id, env.run_id, eventRuntimeId, env.events, eventSeq);
}

function runtimeMatchesEnvelope(env: PushEnvelope, expectedRuntimeId: string): boolean {
  const envelopeRuntimeId = env.runtime_instance_id ?? env.run?.runtime_instance_id ?? null;
  return envelopeRuntimeId === null || envelopeRuntimeId === expectedRuntimeId;
}

export function reattachSessionRuntimeForSync(
  sessionId: string,
  activeGeneration = generation,
  initialEnvelope?: PushEnvelope,
): Promise<void> {
  const existing = runtimeReattachments.get(sessionId);
  if (existing && existing.owner === useConversationStore.getState().runtimeInstanceId) {
    if (initialEnvelope) existing.buffered.push(initialEnvelope);
    return existing.result ?? Promise.resolve();
  }
  const state: RuntimeReattachState = {
    owner: useConversationStore.getState().runtimeInstanceId,
    buffered: initialEnvelope ? [initialEnvelope] : [],
  };
  runtimeReattachments.set(sessionId, state);
  state.result = reattach(sessionId, activeGeneration, state);
  return state.result;
}

async function reattach(sessionId: string, activeGeneration: number, state: RuntimeReattachState) {
  const current = () => activeGeneration === generation && runtimeReattachments.get(sessionId) === state
    && useConversationStore.getState().runtimeInstanceId === state.owner;
  try {
    const snapshot = await runsApi.runtimeSnapshot(sessionId);
    if (!current() || !currentBridgeOwner(snapshot.runtime.bridgeInstanceId, snapshot.runtime.supervisorGeneration)) return;
    const incomingRuntimeId = snapshot.runtime.bridgeInstanceId;
    if (!incomingRuntimeId || snapshot.runs.some((run) => run.session_id !== sessionId
      || (run.runtime_instance_id && run.runtime_instance_id !== incomingRuntimeId))) return;
    state.owner = incomingRuntimeId;
    useConversationStore.getState().observeRuntimeIdentity(incomingRuntimeId);
    for (const run of snapshot.runs) useConversationStore.getState().applyRunSnapshot(run);

    const gaps = new Map<string, number>();
    for (const run of snapshot.runs) {
      if (run.status === "terminal" || observeWebChatRun(run)) continue;
      const afterSeq = runEventQueue.applied(sessionId, run.run_id, incomingRuntimeId);
      const journal = await runsApi.events(run.run_id, afterSeq);
      if (!current()) return;
      if (journal.runtime_instance_id !== incomingRuntimeId || journal.session_id !== sessionId
        || journal.run_id !== run.run_id) return;
      if (journal.gap_before_requested_seq) {
        gaps.set(run.run_id, journal.next_seq - 1);
        runEventQueue.finish(sessionId, run.run_id);
        continue;
      }
      for (const record of [...journal.events].sort((left, right) => left.event_seq - right.event_seq)) {
        runEventQueue.enqueue(sessionId, run.run_id, incomingRuntimeId, [record.event], record.event_seq);
      }
    }
    if (!current()) return;
    if (gaps.size && useConversationStore.getState().currentSessionId === sessionId) {
      // The truncated suffix does not describe a complete projection. Keep
      // new events buffered until the durable page has actually been applied.
      const restored = await useConversationStore.getState().refreshCurrentSession(sessionId, true);
      if (!current()) return;
      if (restored === "applied") {
        for (const [id, through] of gaps) runEventQueue.recovered(sessionId, id, incomingRuntimeId, through);
        gaps.clear();
      }
    }
    for (const envelope of state.buffered.sort((left, right) => left.seq - right.seq)) {
      if (!runtimeMatchesEnvelope(envelope, incomingRuntimeId)) continue;
      if (envelope.kind === "run_changed") applyRunChangedEnvelope(envelope);
      else if (envelope.kind === "run_event" && !gaps.has(envelope.run_id ?? "")) applyRunEventEnvelope(envelope, false);
    }
  } catch (error) {
    if (!current()) return;
    if (useConversationStore.getState().currentSessionId === sessionId) {
      scheduleDetailRefresh(sessionId, undefined, activeGeneration);
    }
    if (import.meta.env.DEV) console.warn("[session-sync] runtime reattach degraded", { sessionId, error });
  } finally {
    if (runtimeReattachments.get(sessionId) === state) runtimeReattachments.delete(sessionId);
  }
}

interface DirectoryChanged {
  watermark: string;
  runtime_instance_id: string;
}

export function handleDirectoryChangedForSync(env: DirectoryChanged, activeGeneration = generation): void {
  if (activeGeneration !== generation || typeof env?.watermark !== "string" || !env.watermark
    || typeof env.runtime_instance_id !== "string" || !env.runtime_instance_id
    || !currentBridgeOwner(env.runtime_instance_id)) return;
  const owner = useConversationStore.getState().runtimeInstanceId;
  if (owner && env.runtime_instance_id !== owner) return;
  scheduleDirectoryRefresh(env.watermark);
}

function scheduleDetailRefresh(
  sessionId: string,
  revision: number | undefined,
  activeGeneration: number,
): void {
  const conversation = useConversationStore.getState();
  if (conversation.currentSessionId !== sessionId) return;
  if (isSessionBusy(conversation, sessionId)) {
    pendingDetail.set(sessionId, Math.max(pendingDetail.get(sessionId) ?? 0, revision ?? 0));
    return;
  }
  if (detailTimer !== null) clearTimeout(detailTimer);
  detailTimer = setTimeout(() => {
    detailTimer = null;
    if (activeGeneration !== generation) return;
    const state = useConversationStore.getState();
    if (state.currentSessionId !== sessionId || isSessionBusy(state, sessionId)) {
      if (state.currentSessionId === sessionId) pendingDetail.set(sessionId, revision ?? 0);
      return;
    }
    void state.refreshCurrentSession(sessionId).then(() => {
      if (activeGeneration !== generation) return;
      const latest = highestRevision.get(sessionId) ?? 0;
      if (revision !== undefined && latest > revision) {
        scheduleDetailRefresh(sessionId, latest, activeGeneration);
      }
    });
  }, DETAIL_DEBOUNCE_MS);
}

export function handleSessionChangedForSync(env: PushEnvelope, activeGeneration = generation): void {
  if (activeGeneration !== generation || !acceptsEnvelope(env)) return;
  const owner = useConversationStore.getState().runtimeInstanceId;
  if (env.runtime_instance_id && owner && env.runtime_instance_id !== owner) return;
  if (env.kind !== "session_changed" || !env.session_id) return;
  const revision = env.revision;
  if (!Number.isSafeInteger(revision) || (revision ?? 0) <= 0) return;
  if (
    env.change_kind === "metadata"
    && env.origin === "approval_mode"
    && (revision as number) > (highestApprovalModeRevision.get(env.session_id) ?? 0)
  ) {
    // Revision allocation and publication are separate: newer content may
    // arrive before an older, still relevant approval-mode invalidation.
    highestApprovalModeRevision.set(env.session_id, revision as number);
    if (useConversationStore.getState().currentSessionId === env.session_id) {
      void useConversationStore.getState().refreshApprovalMode(env.session_id, { invalidate: true });
    }
  }
  const previous = highestRevision.get(env.session_id) ?? 0;
  const state = useConversationStore.getState();
  const activeReceipt = env.origin === "prepared_message" && env.change_kind === "content"
    && state.currentSessionId === env.session_id && isSessionBusy(state, env.session_id)
    && (revision as number) > (state.sessionViews[env.session_id]?.revision ?? 0);
  if ((revision as number) <= previous && !activeReceipt) return;
  highestRevision.set(env.session_id, Math.max(previous, revision as number));
  useConversationStore.getState().invalidateSessionDetail(env.session_id);
  if (import.meta.env.DEV) {
    console.debug("[session-sync] invalidation accepted", {
      sessionId: env.session_id,
      revision,
      currentSessionId: useConversationStore.getState().currentSessionId,
      runPhase: useConversationStore.getState().runCalibrationPhase,
    });
  }
  if (hasLegacyReaders()) scheduleDirectoryRefresh();
  if (activeReceipt) {
    // This independently received row is absent from the active run's text stream.
    // The recovery read retains unsealed segments and reuses the durable message ID.
    void state.refreshCurrentSession(env.session_id, true);
    return;
  }
  scheduleDetailRefresh(env.session_id, revision as number, activeGeneration);
}

export function handleRunChangedForSync(env: PushEnvelope): void {
  if (env.kind !== "run_changed" || !env.run || !acceptsEnvelope(env)) return;
  const reattaching = runtimeReattachments.get(env.run.session_id);
  if (reattaching) {
    reattaching.buffered.push(env);
    return;
  }
  const envelopeRuntimeId = env.runtime_instance_id ?? env.run.runtime_instance_id ?? null;
  const { runtimeInstanceId } = useConversationStore.getState();
  if (envelopeRuntimeId && runtimeInstanceId && envelopeRuntimeId !== runtimeInstanceId) {
    void reattachSessionRuntimeForSync(env.run.session_id, generation, env);
    return;
  }
  if (envelopeRuntimeId && runtimeInstanceId === null) useConversationStore.getState().observeRuntimeIdentity(envelopeRuntimeId);
  applyRunChangedEnvelope(env);
}

export function handleRunEventForSync(env: PushEnvelope): void {
  if (!env.session_id || !acceptsEnvelope(env)) return;
  const reattaching = runtimeReattachments.get(env.session_id);
  if (reattaching) {
    reattaching.buffered.push(env);
    return;
  }
  applyRunEventEnvelope(env, true);
}

/** Startup, explicit retry, online transitions and native reconnect share the
 * global read. It must run even before the user has selected a session. */
function calibrate(activeGeneration: number, reattachSelected: boolean, attempt = 0) {
  if (activeGeneration !== generation || calibration) return;
  clearTimeout(retryTimer);
  const retrying = attempt < RETRY_DELAYS.length;
  const flight = useConversationStore.getState().calibrateRuns({ retrying });
  calibration = flight;
  void flight.then(() => {
    if (activeGeneration !== generation || calibration !== flight) return;
    calibration = undefined;
    const chat = useConversationStore.getState();
    if (chat.runCalibrationPhase !== "ready") {
      if (retrying) retryTimer = setTimeout(() => calibrate(activeGeneration, reattachSelected, attempt + 1),
        RETRY_DELAYS[attempt]);
      else useConversationStore.setState({ runCalibrationPhase: "degraded" });
      return;
    }
    const id = chat.currentSessionId;
    if (!reattachSelected || !id) return;
    void reattachSessionRuntimeForSync(id, activeGeneration).then(() => {
      if (activeGeneration === generation) scheduleDetailRefresh(id, undefined, activeGeneration);
    });
  });
}

export function handlePushReconnectedForSync(activeGeneration = generation): void {
  if (activeGeneration !== generation) return;
  scheduleDirectoryRefresh(undefined, true);
  const chat = useConversationStore.getState();
  if (chat.currentSessionId) void chat.refreshApprovalMode(chat.currentSessionId, { invalidate: true });
  calibrate(activeGeneration, true);
}

export function startSessionSyncSubscriber(): () => void {
  generation += 1;
  const activeGeneration = generation;
  let stopped = false;
  const unlisteners: UnlistenFn[] = [];

  const stopConnection = useConnectionStore.subscribe((next, previous) => {
    if (activeGeneration !== generation) return;
    const chat = useConversationStore.getState();
    const bridge = next.bridge;
    const boot = bridge?.phase === "ready" ? bridge.instanceId : null;
    const replacing = boot && chat.runtimeInstanceId && chat.runtimeInstanceId !== boot;
    if (replacing || (previous.bridge?.phase === "ready" && !boot)) {
      // Do not let an old, potentially stalled request block its successor.
      calibration = undefined;
      clearTimeout(retryTimer);
      chat.invalidateBackgroundRefreshes();
      resetRuntimeReads();
      if (!boot) retireSessionDirectoryReads();
      useConversationStore.setState({ runCalibrationPhase: "calibrating" });
    }
    if (boot && chat.runtimeInstanceId !== boot) chat.observeRuntimeIdentity(boot);
    if (next.status === "online" && (previous.status !== "online" || replacing)) {
      handlePushReconnectedForSync(activeGeneration);
    }
  });
  if (isTauri()) {
    void listen<DirectoryChanged>("session://directory-changed", (event) => {
      if (!stopped) handleDirectoryChangedForSync(event.payload, activeGeneration);
    }).then((unlisten) => {
      if (stopped) unlisten();
      else unlisteners.push(unlisten);
    });
    void listen<PushEnvelope>("session://changed", (event) => {
      if (!stopped) handleSessionChangedForSync(event.payload, activeGeneration);
    }).then((unlisten) => {
      if (stopped) unlisten();
      else unlisteners.push(unlisten);
    });
    void listen("session://push-reconnected", () => {
      if (!stopped) handlePushReconnectedForSync(activeGeneration);
    }).then((unlisten) => {
      if (stopped) unlisten();
      else unlisteners.push(unlisten);
    });
    void listen<PushEnvelope>("session://run-changed", (event) => {
      if (!stopped) handleRunChangedForSync(event.payload);
    }).then((unlisten) => {
      if (stopped) unlisten();
      else unlisteners.push(unlisten);
    });
    void listen<PushEnvelope>("session://run-event", (event) => {
      if (!stopped) handleRunEventForSync(event.payload);
    }).then((unlisten) => {
      if (stopped) unlisten();
      else unlisteners.push(unlisten);
    });
  }

  const unsubscribeConversation = useConversationStore.subscribe((state, previous) => {
    if (previous.runtimeInstanceId && state.runtimeInstanceId !== previous.runtimeInstanceId) {
      resetRuntimeReads(state.runtimeInstanceId ?? undefined);
      retireSessionDirectoryReads();
      if (state.runtimeInstanceId) scheduleDirectoryRefresh(undefined, true);
      useCommandRuntimeStore.getState().markDisconnected();
      useFilesystemApprovalsStore.getState().markDisconnected();
    }
    const previousBusy = isSessionBusy(previous, previous.currentSessionId);
    const currentBusy = isSessionBusy(state, state.currentSessionId);
    if (previousBusy && !currentBusy && state.currentSessionId) {
      const revision = pendingDetail.get(state.currentSessionId);
      if (revision !== undefined) {
        pendingDetail.delete(state.currentSessionId);
        scheduleDetailRefresh(state.currentSessionId, revision, activeGeneration);
      }
    }
    if (state.currentSessionId !== previous.currentSessionId && previous.currentSessionId) {
      pendingDetail.delete(previous.currentSessionId);
    }
    if (state.currentSessionId && state.currentSessionId !== previous.currentSessionId) {
      void reattachSessionRuntimeForSync(state.currentSessionId, activeGeneration);
    }
  });

  // A desktop reload can happen while a detached run is waiting for approval.
  // Push only carries future changes, so rebuild the active-run ownership map
  // from the bridge immediately; otherwise the durable tool card says
  // "waiting for approval" while ApprovalDock has no run id to match and hides
  // its buttons until another reconnect happens.
  const { bridge } = useConnectionStore.getState();
  if (bridge?.phase === "ready" && bridge.instanceId) useConversationStore.getState().observeRuntimeIdentity(bridge.instanceId);
  const initialSessionId = useConversationStore.getState().currentSessionId;
  if (initialSessionId) {
    void useConversationStore.getState().refreshApprovalMode(initialSessionId);
  }
  calibrate(activeGeneration, isTauri());

  return () => {
    if (stopped) return;
    stopped = true;
    if (!isTauri()) stopWebChatObservation();
    generation += 1;
    unlisteners.forEach((unlisten) => unlisten());
    unsubscribeConversation();
    stopConnection();
    resetSync();
    useConversationStore.getState().invalidateBackgroundRefreshes();
  };
}

export function resetSessionSyncForTests(): void {
  generation += 1;
  resetSync();
}
