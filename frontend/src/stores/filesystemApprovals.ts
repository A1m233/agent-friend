import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { create } from "zustand";
import type { ApprovalTarget } from "@/services/api/commandRuntime";
import {
  filesystemApprovalsApi,
  type FilesystemApprovalRequest,
} from "@/services/api/filesystem";
import { friendlyErrorMessage } from "@/services/http";
import type { PushEnvelope } from "@/types/push";
import { isTauri } from "@/utils/tauri";
import type { ApprovalDecisionResult } from "./commandRuntime";
import { useConversationStore } from "./conversation";
import { currentBridgeOwner } from "./sessionSync/bridgeOwner";
import {
  canReconcileSnapshotAbsence,
  emptySnapshotFence,
  touchSnapshotKey,
  type SnapshotFenceState,
} from "./snapshotFence";

export type FilesystemApprovalUiStatus =
  | "pending"
  | "reviewing"
  | "aborted"
  | "timed_out"
  | "failed"
  | "submitting"
  | "approved"
  | "denied"
  | "expired"
  | "cancelled"
  | "interrupted";

export interface FilesystemApprovalEntry {
  request: FilesystemApprovalRequest;
  status: FilesystemApprovalUiStatus;
  version: number;
  recoverable: boolean;
  error?: string;
}

export interface FilesystemApprovalAttention {
  attention_id: string;
  type: "needs_filesystem_approval";
  session_id: string;
  run_id: string;
  request_ids: string[];
  status: "pending";
  version: number;
}

interface FilesystemApprovalState {
  entries: Record<string, FilesystemApprovalEntry>;
  fence: SnapshotFenceState;
  refresh: () => Promise<void>;
  merge: (request: FilesystemApprovalRequest) => void;
  finishRun: (runId: string) => void;
  decide: (target: ApprovalTarget, approved: boolean) => Promise<ApprovalDecisionResult>;
  markDisconnected: () => void;
  clear: () => void;
}

function lifecycleStatus(request: FilesystemApprovalRequest): FilesystemApprovalUiStatus {
  return request.status;
}

function mergeRequest(
  entries: Record<string, FilesystemApprovalEntry>,
  request: FilesystemApprovalRequest,
): Record<string, FilesystemApprovalEntry> {
  const existing = entries[request.request_id];
  if (existing && request.version < existing.version) return entries;
  if (
    existing
    && request.version === existing.version
    && request.status === "pending"
    && existing.status !== "pending"
    && existing.status !== "submitting"
    && !existing.recoverable
  ) {
    return entries;
  }
  const status =
    request.status === "pending" && existing?.status === "submitting" && existing.version === request.version
      ? "submitting"
      : lifecycleStatus(request);
  return {
    ...entries,
    [request.request_id]: {
      request,
      status,
      version: request.version,
      recoverable: false,
      error: existing?.version === request.version ? existing.error : undefined,
    },
  };
}

let authority = 0;

function actionable(request: FilesystemApprovalRequest): boolean {
  const run = useConversationStore.getState().runSnapshots[request.run_id];
  return currentBridgeOwner(run?.runtime_instance_id)
    && (!run || (run.session_id === request.session_id && run.status !== "terminal"));
}

export const useFilesystemApprovalsStore = create<FilesystemApprovalState>((set, get) => ({
  entries: {},
  fence: emptySnapshotFence(),
  async refresh() {
    const started = authority;
    const requestStartEpoch = get().fence.mutationEpoch;
    const pending = await filesystemApprovalsApi.pending();
    if (authority !== started) return;
    set((state) => {
      let next = state.entries;
      let fence = state.fence;
      const activeIds = new Set<string>();
      for (const request of pending) {
        if (!actionable(request)) continue;
        activeIds.add(request.request_id);
        const current = next[request.request_id];
        const touchedDuringRequest = !canReconcileSnapshotAbsence(
          state.fence,
          request.request_id,
          requestStartEpoch,
        );
        if (current && touchedDuringRequest && request.version <= current.version) continue;
        const wasRecoverable = Boolean(next[request.request_id]?.recoverable);
        next = mergeRequest(next, request);
        fence = touchSnapshotKey(fence, request.request_id);
        const restored = next[request.request_id];
        if (wasRecoverable && restored) {
          next = {
            ...next,
            [request.request_id]: { ...restored, status: request.status, recoverable: false },
          };
        }
      }
      for (const [requestId, entry] of Object.entries(next)) {
        if (activeIds.has(requestId)) continue;
        if (!canReconcileSnapshotAbsence(state.fence, requestId, requestStartEpoch)) continue;
        if (entry.status === "pending" || entry.status === "submitting" || entry.status === "reviewing") {
          next = {
            ...next,
            [requestId]: { ...entry, status: "interrupted", recoverable: false },
          };
          fence = touchSnapshotKey(fence, requestId);
        }
      }
      return { entries: next, fence };
    });
  },
  merge(request) {
    if ((request.status === "pending" || request.status === "reviewing") && !actionable(request)) return;
    set((state) => ({
      entries: mergeRequest(state.entries, request),
      fence: touchSnapshotKey(state.fence, request.request_id),
    }));
  },
  finishRun(runId) {
    set((state) => {
      let fence = state.fence;
      const entries = Object.fromEntries(Object.entries(state.entries).map(([key, entry]) => {
        if (
          entry.request.run_id !== runId
          || (entry.status !== "pending" && entry.status !== "submitting" && entry.status !== "reviewing")
        ) return [key, entry];
        fence = touchSnapshotKey(fence, key);
        return [
          key,
          { ...entry, status: "interrupted" as const, recoverable: false },
        ];
      }));
      return { entries, fence };
    });
  },
  async decide(target, approved) {
    const { requestId } = target;
    const entry = get().entries[requestId];
    if (!entry || entry.status !== "pending" || !actionable(entry.request)) return { status: "ignored" };
    if (target.kind !== "filesystem" || entry.version !== target.requestVersion
      || entry.request.session_id !== target.sessionId || entry.request.run_id !== target.runId) {
      return { status: "stale", message: "授权请求已更新，请核对最新内容。" };
    }
    const started = authority;
    const currentSubmission = () => {
      const current = get().entries[requestId];
      return started === authority && current?.version === entry.version && current.status === "submitting"
        && current.request.run_id === entry.request.run_id && current.request.session_id === entry.request.session_id;
    };
    set((state) => ({
      entries: {
        ...state.entries,
        [requestId]: { ...entry, status: "submitting", error: undefined },
      },
      fence: touchSnapshotKey(state.fence, requestId),
    }));
    try {
      await filesystemApprovalsApi.decide(entry.request, approved);
      if (!currentSubmission()) return { status: "ignored" };
      set((state) => {
        const current = state.entries[requestId];
        if (!current || current.version > entry.version) return state;
        const status = approved ? "approved" : "denied";
        return {
          entries: {
            ...state.entries,
            [requestId]: {
              ...entry,
              request: { ...entry.request, status, version: entry.version + 1 },
              status,
              version: entry.version + 1,
              recoverable: false,
            },
          },
          fence: touchSnapshotKey(state.fence, requestId),
        };
      });
      return { status: "applied" };
    } catch (error) {
      if (!currentSubmission()) return { status: "ignored" };
      set((state) => ({
        entries: {
          ...state.entries,
          [requestId]: {
            ...entry,
            status: "interrupted",
            recoverable: false,
            error: error instanceof Error ? error.message : "授权请求已失效",
          },
        },
        fence: touchSnapshotKey(state.fence, requestId),
      }));
      if (typeof error === "object" && error !== null
        && "code" in error && error.code === "approval_request_stale") {
        await get().refresh().catch(() => undefined);
        if (started !== authority) return { status: "ignored" };
        return { status: "stale", message: "这项授权已处理或已失效，请查看当前任务状态。" };
      }
      return { status: "failed", message: friendlyErrorMessage(error) };
    }
  },
  markDisconnected() {
    authority += 1;
    set((state) => {
      let fence = state.fence;
      const entries = Object.fromEntries(
        Object.entries(state.entries).map(([requestId, entry]) => {
          if (entry.status !== "pending" && entry.status !== "submitting" && entry.status !== "reviewing") {
            return [requestId, entry];
          }
          fence = touchSnapshotKey(fence, requestId);
          return [
            requestId,
            { ...entry, status: "interrupted" as const, recoverable: true },
          ];
        }),
      );
      return { entries, fence };
    });
  },
  clear() {
    authority += 1;
    set({ entries: {}, fence: emptySnapshotFence() });
  },
}));

function approvalFromEnvelope(env: PushEnvelope): FilesystemApprovalRequest | null {
  if (env.kind !== "filesystem_approval_changed" || !env.filesystem_approval) return null;
  const approval = env.filesystem_approval as Partial<FilesystemApprovalRequest>;
  if (
    typeof approval.request_id !== "string"
    || typeof approval.session_id !== "string"
    || typeof approval.run_id !== "string"
    || typeof approval.tool_call_id !== "string"
    || !Number.isSafeInteger(approval.version)
    || !["pending", "reviewing", "approved", "denied", "expired", "cancelled", "aborted", "timed_out", "failed"].includes(
      String(approval.status),
    )
    || !Array.isArray(approval.items)
    || !Array.isArray(approval.actions)
  ) {
    return null;
  }
  return approval as FilesystemApprovalRequest;
}

export function handleFilesystemApprovalPush(env: PushEnvelope): void {
  if (!currentBridgeOwner(env.runtime_instance_id)) return;
  const runtime = useConversationStore.getState().runtimeInstanceId;
  if (runtime && env.runtime_instance_id && runtime !== env.runtime_instance_id) return;
  const approval = approvalFromEnvelope(env);
  if (approval && env.session_id === approval.session_id && (!env.run_id || env.run_id === approval.run_id)) {
    useFilesystemApprovalsStore.getState().merge(approval);
  }
}

export function startFilesystemApprovalSync(): () => void {
  let disposed = false;
  const unlisteners: UnlistenFn[] = [];
  const refresh = async () => {
    try {
      await useFilesystemApprovalsStore.getState().refresh();
    } catch {
      // Transport loss never becomes an approval decision. Connection state
      // marks cards interrupted until push/REST proves the broker still owns them.
    }
  };
  if (isTauri()) {
    void listen<PushEnvelope>("session://filesystem-approval", (event) => {
      if (!disposed) handleFilesystemApprovalPush(event.payload);
    }).then((unlisten) => disposed ? unlisten() : unlisteners.push(unlisten));
    void listen("session://push-reconnected", () => {
      if (!disposed) void refresh();
    }).then((unlisten) => disposed ? unlisten() : unlisteners.push(unlisten));
  }
  void refresh();
  const timer = window.setInterval(() => {
    if (!disposed) void refresh();
  }, isTauri() ? 5000 : 300);
  return () => {
    disposed = true;
    window.clearInterval(timer);
    unlisteners.forEach((unlisten) => unlisten());
  };
}

export function filesystemApprovalAttentions(
  entries: Record<string, FilesystemApprovalEntry>,
): FilesystemApprovalAttention[] {
  const grouped = new Map<string, FilesystemApprovalEntry[]>();
  for (const entry of Object.values(entries)) {
    if (entry.status !== "pending" && entry.status !== "submitting") continue;
    const list = grouped.get(entry.request.session_id) ?? [];
    list.push(entry);
    grouped.set(entry.request.session_id, list);
  }
  return [...grouped.entries()].map(([sessionId, sessionEntries]) => ({
    attention_id: `filesystem-approval:${sessionId}`,
    type: "needs_filesystem_approval",
    session_id: sessionId,
    run_id: sessionEntries[0].request.run_id,
    request_ids: sessionEntries.map((entry) => entry.request.request_id).sort(),
    status: "pending",
    version: Math.max(...sessionEntries.map((entry) => entry.version)),
  }));
}

export function pendingFilesystemApprovalSessionIds(
  entries: Record<string, FilesystemApprovalEntry>,
): ReadonlySet<string> {
  return new Set(filesystemApprovalAttentions(entries).map((attention) => attention.session_id));
}
