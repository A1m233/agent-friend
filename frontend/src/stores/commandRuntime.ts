import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { create } from "zustand";
import {
  commandRuntimeApi,
  isActiveCommandProcess,
  type ApprovalTarget,
  type ComputerApprovalRequest,
  type ExecutionApprovalRequest,
  type MemoryApprovalRequest,
  type CommandProcessSnapshot,
  type CommandRuntimeStatus,
  type SandboxCapabilitySnapshot,
  type SandboxRecoverySnapshot,
} from "@/services/api/commandRuntime";
import { friendlyErrorMessage } from "@/services/http";
import type { PushEnvelope } from "@/types/push";
import { isTauri } from "@/utils/tauri";
import { useConversationStore } from "./conversation";
import { currentBridgeOwner } from "./sessionSync/bridgeOwner";
import {
  canReconcileSnapshotAbsence,
  emptySnapshotFence,
  touchSnapshotKey,
  type SnapshotFenceState,
} from "./snapshotFence";

export type ApprovalDecisionResult =
  | { status: "applied" | "ignored" }
  | { status: "failed" | "stale"; message: string };

interface CommandRuntimeState {
  approvals: Record<string, ExecutionApprovalRequest>;
  processes: Record<string, CommandProcessSnapshot>;
  submitting: ReadonlySet<string>;
  runtimeStatus: CommandRuntimeStatus | null;
  statusReadFailed: boolean;
  approvalFence: SnapshotFenceState;
  processFence: SnapshotFenceState;
  settingUpSandbox: boolean;
  setupError: string | null;
  refresh: () => Promise<void>;
  refreshStatus: () => Promise<void>;
  handlePush: (envelope: PushEnvelope) => void;
  finishRun: (runId: string) => void;
  decide: (
    target: ApprovalTarget,
    allow: boolean,
    lifetime?: "once" | "turn",
  ) => Promise<ApprovalDecisionResult>;
  cancel: (processId: string) => Promise<void>;
  setupWindowsSandbox: (recheck?: boolean) => Promise<CommandRuntimeStatus | null>;
  cancelSandboxRecovery: () => Promise<void>;
  markDisconnected: () => void;
  clear: () => void;
}

function validMemoryDetails(details: MemoryApprovalRequest["details"] | undefined): boolean {
  return typeof details?.batch_id === "string" && typeof details.digest === "string"
    && typeof details.audit_id === "string" && Array.isArray(details.operations)
    && details.operations.length > 0
    && details.operations.every((operation) => operation
      && ["retire", "revoke", "rewrite", "merge"].includes(operation.action)
      && ["retire", "revoke"].includes(operation.old_disposition)
      && typeof operation.reason === "string" && Array.isArray(operation.targets)
      && operation.targets.length > 0
      && operation.targets.every((target) => target && typeof target.semantic_id === "string"
        && typeof target.statement === "string" && typeof target.revision === "string")
      && (operation.replacement === null || (operation.replacement
        && typeof operation.replacement.statement === "string"
        && ["user", "agent"].includes(operation.replacement.speaker_origin))));
}

function validComputerApproval(request: Partial<ComputerApprovalRequest>): boolean {
  const details = request.details;
  return typeof request.can_allow_turn === "boolean"
    && typeof details?.application === "string" && typeof details.window_title === "string"
    && ["discover", "observe", "act"].includes(details.operation)
    && typeof details.foreground === "boolean" && typeof details.screenshot === "boolean"
    && Array.isArray(details.actions)
    && (details.operation === "act" ? details.actions.length > 0 : details.actions.length === 0)
    && details.actions.every((action) => typeof action?.type === "string" && action.type.length > 0);
}

function validApproval(value: unknown): value is ExecutionApprovalRequest {
  const item = value as Partial<ExecutionApprovalRequest> | undefined;
  return item != null
    && typeof item.request_id === "string"
    && typeof item.session_id === "string"
    && typeof item.run_id === "string"
    && typeof item.tool_call_id === "string"
    && typeof item.version === "number"
    && ((item.kind === "command" && typeof item.details?.cmd === "string")
      || (item.kind === "computer_use" && validComputerApproval(item))
      || (item.kind === "memory_maintenance" && validMemoryDetails(item.details))
      || (item.kind === "social_comment" && typeof item.details?.text === "string" && typeof item.details.account_uid === "string" && typeof item.details.bvid === "string" && Array.isArray(item.details.mentions))
      || (item.kind === "desktop_application" && typeof item.details?.executable_path === "string"
        && Array.isArray(item.details.arguments)
        && typeof item.details.working_directory === "string"
        && item.details.lifecycle === "user_desktop"));
}

function validProcess(value: unknown): value is CommandProcessSnapshot {
  const item = value as Partial<CommandProcessSnapshot> | undefined;
  return typeof item?.process_id === "string"
    && typeof item.session_id === "string"
    && typeof item.run_id === "string"
    && typeof item.tool_call_id === "string"
    && typeof item.status === "string"
    && typeof item.version === "number";
}

function validSandboxCapability(value: unknown): value is SandboxCapabilitySnapshot {
  const item = value as Partial<SandboxCapabilitySnapshot> | undefined;
  return typeof item?.state === "string"
    && typeof item.supported === "boolean"
    && typeof item.ready === "boolean"
    && typeof item.version === "number";
}

export function preferNewerCommandRuntimeStatus(
  current: CommandRuntimeStatus | null,
  incoming: CommandRuntimeStatus,
): CommandRuntimeStatus {
  if (!current) return incoming;
  if (current.runtime_instance_id && incoming.runtime_instance_id
    && current.runtime_instance_id !== incoming.runtime_instance_id) return incoming;
  const capability = current.sandbox_capability.version > incoming.sandbox_capability.version
    ? current.sandbox_capability : incoming.sandbox_capability;
  let recovery = incoming.recovery ?? incoming.sandbox_capability.recovery;
  const previous = current.recovery ?? current.sandbox_capability.recovery;
  if (previous && recovery && (previous.recovery_id === recovery.recovery_id
    ? previous.version > recovery.version
    : capability === current.sandbox_capability && capability !== incoming.sandbox_capability)) {
    recovery = previous;
  }
  return {
    ...incoming,
    ...(recovery ? { recovery } : {}),
    sandbox_capability: capability,
    windows_sandbox_ready: capability.ready,
    requires_windows_sandbox_setup: capability.supported && !capability.ready,
  };
}

let statusReadSequence = 0;
let recoveryActionEpoch = 0;
let recoveryRequestKey: string | null = null;
const retiredRuntimeInstances = new Set<string>();

function recovering(status: CommandRuntimeStatus | null): boolean {
  const recovery = status?.recovery ?? status?.sandbox_capability.recovery;
  return recovery ? recovery.result === null : status?.sandbox_capability.state === "setting_up";
}

function withRecovery(status: CommandRuntimeStatus | null, recovery: SandboxRecoverySnapshot): CommandRuntimeStatus | null {
  if (!status || (recovery.runtime_instance_id && status.runtime_instance_id
    && recovery.runtime_instance_id !== status.runtime_instance_id)) return status;
  const previous = status.recovery;
  if (previous?.recovery_id === recovery.recovery_id && previous.version > recovery.version) return status;
  return { ...status, recovery };
}

let authority = 0;

function actionable(request: ExecutionApprovalRequest) {
  const run = useConversationStore.getState().runSnapshots[request.run_id];
  return currentBridgeOwner(run?.runtime_instance_id)
    && (!run || (run.session_id === request.session_id && run.status !== "terminal"));
}

export const useCommandRuntimeStore = create<CommandRuntimeState>((set, get) => ({
  approvals: {},
  processes: {},
  submitting: new Set(),
  runtimeStatus: null,
  statusReadFailed: false,
  approvalFence: emptySnapshotFence(),
  processFence: emptySnapshotFence(),
  settingUpSandbox: false,
  setupError: null,
  async refreshStatus() {
    const sequence = ++statusReadSequence;
    const previous = get().runtimeStatus;
    try {
      const status = await commandRuntimeApi.status();
      if (sequence === statusReadSequence) {
        if (status.runtime_instance_id && retiredRuntimeInstances.has(status.runtime_instance_id)) return;
        set((state) => {
          const previousId = state.runtimeStatus?.runtime_instance_id;
          if (previousId && status.runtime_instance_id && previousId !== status.runtime_instance_id) {
            retiredRuntimeInstances.add(previousId);
          }
          const runtimeStatus = preferNewerCommandRuntimeStatus(state.runtimeStatus, status);
          return { runtimeStatus, statusReadFailed: false, settingUpSandbox: recovering(runtimeStatus) };
        });
      }
    } catch (error) {
      if (sequence === statusReadSequence && get().runtimeStatus === previous) {
        set({ statusReadFailed: true });
      }
      throw error;
    }
  },
  async refresh() {
    const started = authority;
    const approvalRequestEpoch = get().approvalFence.mutationEpoch;
    const processRequestEpoch = get().processFence.mutationEpoch;
    const [approvals, processes] = await Promise.all([
      commandRuntimeApi.pending(),
      commandRuntimeApi.processes(),
      get().refreshStatus(),
    ]);
    if (started !== authority) return;
    set((state) => {
      const nextApprovals = { ...state.approvals };
      let approvalFence = state.approvalFence;
      const approvalIds = new Set<string>();
      for (const item of approvals) {
        if (!validApproval(item) || !actionable(item)) continue;
        approvalIds.add(item.request_id);
        const current = nextApprovals[item.request_id];
        const touchedDuringRequest = !canReconcileSnapshotAbsence(
          state.approvalFence,
          item.request_id,
          approvalRequestEpoch,
        );
        if (!current || item.version > current.version || (!touchedDuringRequest && item.version === current.version)) {
          nextApprovals[item.request_id] = item;
        }
        approvalFence = touchSnapshotKey(approvalFence, item.request_id);
      }
      for (const [requestId, request] of Object.entries(nextApprovals)) {
        if (
          (request.status !== "pending" && request.status !== "reviewing")
          || approvalIds.has(requestId)
          || !canReconcileSnapshotAbsence(state.approvalFence, requestId, approvalRequestEpoch)
        ) continue;
        nextApprovals[requestId] = { ...request, status: "cancelled" };
        approvalFence = touchSnapshotKey(approvalFence, requestId);
      }

      const nextProcesses = { ...state.processes };
      let processFence = state.processFence;
      const processIds = new Set(processes.map((item) => item.process_id));
      for (const item of processes) {
        const current = nextProcesses[item.process_id];
        const touchedDuringRequest = !canReconcileSnapshotAbsence(
          state.processFence,
          item.process_id,
          processRequestEpoch,
        );
        if (!current || item.version > current.version || (!touchedDuringRequest && item.version === current.version)) {
          nextProcesses[item.process_id] = item;
        }
        processFence = touchSnapshotKey(processFence, item.process_id);
      }
      for (const [processId, process] of Object.entries(nextProcesses)) {
        if (
          !isActiveCommandProcess(process)
          || processIds.has(processId)
          || !canReconcileSnapshotAbsence(state.processFence, processId, processRequestEpoch)
        ) continue;
        nextProcesses[processId] = {
          ...process,
          status: "runtime_lost",
          terminal_reason: "missing_from_authority_snapshot",
        };
        processFence = touchSnapshotKey(processFence, processId);
      }
      return {
        approvals: nextApprovals,
        processes: nextProcesses,
        approvalFence,
        processFence,
      };
    });
  },
  handlePush(envelope) {
    if (!currentBridgeOwner(envelope.runtime_instance_id)) return;
    const runtime = useConversationStore.getState().runtimeInstanceId;
    if (runtime && envelope.runtime_instance_id && runtime !== envelope.runtime_instance_id) return;
    if (envelope.kind === "approval_changed" && validApproval(envelope.approval)) {
      const request = envelope.approval;
      if (envelope.session_id !== request.session_id || (envelope.run_id && envelope.run_id !== request.run_id)) return;
      if ((request.status === "pending" || request.status === "reviewing") && !actionable(request)) return;
      set((state) => {
        const current = state.approvals[request.request_id];
        if (current && request.version <= current.version) return {};
        return {
          approvals: { ...state.approvals, [request.request_id]: request },
          approvalFence: touchSnapshotKey(state.approvalFence, request.request_id),
        };
      });
    }
    if (envelope.kind === "command_process_changed" && validProcess(envelope.command_process)) {
      const process = envelope.command_process;
      set((state) => {
        const current = state.processes[process.process_id];
        if (current && process.version <= current.version) return {};
        return {
          processes: { ...state.processes, [process.process_id]: process },
          processFence: touchSnapshotKey(state.processFence, process.process_id),
        };
      });
    }
    if (
      envelope.kind === "sandbox_capability_changed"
      && validSandboxCapability(envelope.sandbox_capability)
    ) {
      const capability = envelope.sandbox_capability;
      const currentInstance = get().runtimeStatus?.runtime_instance_id;
      if (capability.runtime_instance_id && currentInstance && capability.runtime_instance_id !== currentInstance) {
        if (!retiredRuntimeInstances.has(capability.runtime_instance_id)) void get().refreshStatus().catch(() => undefined);
        return;
      }
      set((state) => {
        const current = state.runtimeStatus?.sandbox_capability;
        if (current && current.version > capability.version) return {};
        return {
          statusReadFailed: false,
          settingUpSandbox: capability.recovery ? capability.recovery.result === null : capability.state === "setting_up",
          runtimeStatus: state.runtimeStatus
            ? {
                ...state.runtimeStatus,
                runtime_instance_id: capability.runtime_instance_id ?? state.runtimeStatus.runtime_instance_id,
                recovery: capability.recovery ?? state.runtimeStatus.recovery,
                sandbox_capability: capability,
                windows_sandbox_ready: capability.ready,
                requires_windows_sandbox_setup: !capability.ready,
              }
            : {
                available: capability.supported,
                runtime_instance_id: capability.runtime_instance_id,
                recovery: capability.recovery,
                platform: capability.supported ? "windows" : "other",
                sandbox_capability: capability,
                windows_sandbox_ready: capability.ready,
                requires_windows_sandbox_setup: capability.supported && !capability.ready,
              },
        };
      });
    }
  },
  finishRun(runId) {
    set((state) => {
      let approvalFence = state.approvalFence;
      let processFence = state.processFence;
      const approvals = Object.fromEntries(Object.entries(state.approvals).map(([key, request]) => {
        if (request.run_id !== runId || (request.status !== "pending" && request.status !== "reviewing")) return [key, request];
        approvalFence = touchSnapshotKey(approvalFence, key);
        return [key, { ...request, status: "cancelled" as const }];
      }));
      const processes = Object.fromEntries(Object.entries(state.processes).map(([key, process]) => {
        if (process.run_id !== runId || !isActiveCommandProcess(process)) return [key, process];
        processFence = touchSnapshotKey(processFence, key);
        return [
          key,
          {
            ...process,
            status: "runtime_lost" as const,
            terminal_reason: "run_terminal",
          },
        ];
      }));
      return { approvals, processes, approvalFence, processFence };
    });
  },
  async decide(target, allow, lifetime = "once") {
    const { requestId } = target;
    const request = get().approvals[requestId];
    if (!request || request.status !== "pending" || get().submitting.has(requestId) || !actionable(request)) {
      return { status: "ignored" };
    }
    // A newer push can replace the rendered card before its click is handled.
    if (request.kind !== target.kind || request.version !== target.requestVersion
      || request.session_id !== target.sessionId || request.run_id !== target.runId) {
      return { status: "stale", message: "授权请求已更新，请核对最新内容。" };
    }
    if (lifetime === "turn" && (!allow || request.kind !== "computer_use" || !request.can_allow_turn)) {
      return { status: "ignored" };
    }
    const started = authority;
    set((state) => ({
      submitting: new Set(state.submitting).add(requestId),
      approvalFence: touchSnapshotKey(state.approvalFence, requestId),
    }));
    const decidedStatus = allow ? "approved" : "denied";
    try {
      const decided = request.kind === "computer_use"
        ? await commandRuntimeApi.decide(request, allow, lifetime)
        : await commandRuntimeApi.decide(request, allow);
      if (started !== authority) return { status: "ignored" };
      if (
        !validApproval(decided)
        || decided.kind !== request.kind
        || decided.request_id !== requestId
        || decided.session_id !== request.session_id
        || decided.run_id !== request.run_id
        || decided.version <= request.version
        || decided.status !== decidedStatus
      ) {
        throw new Error("授权已提交，但返回的状态无法确认。请查看当前任务状态。");
      }
      set((state) => {
        const current = state.approvals[requestId];
        // A cleared store or a newer push must not be replaced by a late HTTP response.
        if (!current || current.version >= decided.version) return {};
        return {
          approvals: { ...state.approvals, [requestId]: decided },
          approvalFence: touchSnapshotKey(state.approvalFence, requestId),
        };
      });
      return { status: "applied" };
    } catch (error) {
      if (started !== authority) return { status: "ignored" };
      const stale = typeof error === "object" && error !== null
        && "code" in error && error.code === "approval_request_stale";
      if (stale) {
        set((state) => {
          const current = state.approvals[requestId];
          if (!current || current.version > request.version || current.status !== "pending") return {};
          // Match the existing missing-from-authority reconciliation. Keep the version
          // so a later authoritative terminal push can still replace this local state.
          return {
            approvals: { ...state.approvals, [requestId]: { ...current, status: "cancelled" } },
            approvalFence: touchSnapshotKey(state.approvalFence, requestId),
          };
        });
      }
      // A failed response can still have reached the server. Reconcile before
      // enabling a retry, without automatically submitting the decision again.
      await get().refresh().catch(() => undefined);
      if (started !== authority) return { status: "ignored" };
      const current = get().approvals[requestId];
      if (current && current.version > request.version && current.status === decidedStatus) {
        return { status: "applied" };
      }
      if (stale || (current && current.status !== "pending")) {
        return { status: "stale", message: "这项授权已处理或已失效，请查看当前任务状态。" };
      }
      return { status: "failed", message: friendlyErrorMessage(error) };
    } finally {
      if (started === authority) set((state) => {
        const next = new Set(state.submitting);
        next.delete(requestId);
        return { submitting: next };
      });
    }
  },
  async cancel(processId) {
    const process = get().processes[processId];
    if (!process || !isActiveCommandProcess(process)) return;
    await commandRuntimeApi.cancel(process);
  },
  async setupWindowsSandbox(recheck = false) {
    if (get().settingUpSandbox) return null;
    set({ settingUpSandbox: true, setupError: null });
    const epoch = recoveryActionEpoch;
    recoveryRequestKey ??= globalThis.crypto?.randomUUID?.() ?? `recovery-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    try {
      const recovery = await commandRuntimeApi.setupWindowsSandbox(recoveryRequestKey, recheck);
      if (epoch !== recoveryActionEpoch) return null;
      recoveryRequestKey = null;
      set((state) => {
        const runtimeStatus = withRecovery(state.runtimeStatus, recovery);
        return { runtimeStatus, settingUpSandbox: recovering(runtimeStatus), statusReadFailed: false };
      });
      await get().refreshStatus().catch(() => undefined);
      return get().runtimeStatus;
    } catch (error) {
      if (epoch !== recoveryActionEpoch) return null;
      set((state) => ({ setupError: friendlyErrorMessage(error), settingUpSandbox: recovering(state.runtimeStatus) }));
      await get().refreshStatus().catch(() => undefined);
      return null;
    }
  },
  async cancelSandboxRecovery() {
    const epoch = recoveryActionEpoch;
    const recovery = get().runtimeStatus?.recovery;
    if (!recovery || recovery.result !== null) return;
    try {
      const updated = await commandRuntimeApi.cancelRecovery(recovery);
      if (epoch !== recoveryActionEpoch) return;
      set((state) => {
        const runtimeStatus = withRecovery(state.runtimeStatus, updated);
        return { runtimeStatus, settingUpSandbox: recovering(runtimeStatus) };
      });
    } finally {
      if (epoch === recoveryActionEpoch) await get().refreshStatus().catch(() => undefined);
    }
  },
  markDisconnected() {
    authority += 1;
    statusReadSequence += 1;
    set((state) => ({
      submitting: new Set(),
      approvals: Object.fromEntries(
        Object.entries(state.approvals).map(([key, request]) => [
          key,
          request.status === "pending" || request.status === "reviewing" ? { ...request, status: "cancelled" as const } : request,
        ]),
      ),
      processes: Object.fromEntries(
        Object.entries(state.processes).map(([key, process]) => [
          key,
          isActiveCommandProcess(process) ? { ...process, status: "runtime_lost" as const } : process,
        ]),
      ),
    }));
  },
  clear() {
    authority += 1;
    statusReadSequence++;
    recoveryActionEpoch++;
    recoveryRequestKey = null;
    retiredRuntimeInstances.clear();
    set({
      approvals: {},
      processes: {},
      submitting: new Set(),
      runtimeStatus: null,
      statusReadFailed: false,
      approvalFence: emptySnapshotFence(),
      processFence: emptySnapshotFence(),
      settingUpSandbox: false,
      setupError: null,
    });
  },
}));

export function pendingCommandApprovalSessionIds(
  approvals: Record<string, ExecutionApprovalRequest>,
): ReadonlySet<string> {
  return new Set(
    Object.values(approvals)
      .filter((item) => item.status === "pending")
      .map((item) => item.session_id),
  );
}

export function startCommandRuntimeSync(): () => void {
  let disposed = false;
  const unlisteners: UnlistenFn[] = [];
  const refresh = () => useCommandRuntimeStore.getState().refresh().catch(() => undefined);
  const refreshWhenVisible = () => {
    if (!disposed && document.visibilityState !== "hidden") void refresh();
  };
  if (isTauri()) {
    void listen<PushEnvelope>("session://command-runtime", (event) => {
      if (disposed) return;
      useCommandRuntimeStore.getState().handlePush(event.payload);
      if (event.payload.kind === "approval_changed") void refresh();
    }).then((unlisten) => disposed ? unlisten() : unlisteners.push(unlisten));
    void listen("session://push-reconnected", () => {
      if (!disposed) void refresh();
    }).then((unlisten) => disposed ? unlisten() : unlisteners.push(unlisten));
  }
  window.addEventListener("focus", refreshWhenVisible);
  document.addEventListener("visibilitychange", refreshWhenVisible);
  void refresh();
  const recoveryPoll = window.setInterval(() => {
    if (!disposed && useCommandRuntimeStore.getState().settingUpSandbox) {
      void useCommandRuntimeStore.getState().refreshStatus().catch(() => undefined);
    }
  }, 1000);
  return () => {
    disposed = true;
    window.clearInterval(recoveryPoll);
    window.removeEventListener("focus", refreshWhenVisible);
    document.removeEventListener("visibilitychange", refreshWhenVisible);
    unlisteners.forEach((unlisten) => unlisten());
  };
}
