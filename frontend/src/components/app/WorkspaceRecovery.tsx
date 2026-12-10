import { useEffect, useRef, useState } from "react";
import { create } from "zustand";
import { Button } from "@/components/ui";
import {
  isAdminRecoveryWindow, workspaceMaintenanceApi, workspaceRecoveryApi,
  type WorkspaceFailure, type WorkspaceMaintenance, type WorkspaceRecoverySnapshot,
} from "@/services/api/workspaceRecovery";
import type { ToolBlock } from "@/types/chat";
import { currentReceipt, operationKey, rememberReceipt, useOperationReceipts } from "./workspaceRecoveryReceipts";

export function offersWorkspaceRecovery(block: ToolBlock): boolean {
  if (!["exec_command", "host_process_start"].includes(block.name)
    || block.status !== "error" || !block.result || !block.toolCallId) return false;
  try {
    const result = JSON.parse(block.result);
    return result?.error === "session_workspace_usage_unavailable"
      && result.process_status === "not_started"
      && result.workspace?.reason === "access_denied"
      && result.workspace.recovery_state === "requires_confirmation";
  } catch {
    return false;
  }
}

interface Attempt {
  requestKey: string;
  submitting?: boolean;
  rejected?: "stale" | "unavailable";
  snapshot?: WorkspaceRecoverySnapshot;
  adminAction?: "preparing" | "launching" | "check";
}

// Tool cards unmount when the user folds an activity or switches chats. Keep the
// idempotency key and the operation receipt so reopening a card resumes its GET.
const useAttempts = create<Record<string, Attempt>>(() => ({}));

function withReceipt(attempt: Attempt | undefined, shared?: WorkspaceRecoverySnapshot) {
  const snapshot = currentReceipt(attempt?.snapshot, shared);
  if (!attempt || !snapshot || snapshot === attempt.snapshot) return attempt;
  const terminal = adminReceipt(snapshot) && snapshot.status !== "running" && !needsReconciliation(snapshot);
  return { ...attempt, snapshot, adminAction: terminal ? undefined : attempt.adminAction };
}

function currentAttempt(key: string) {
  const attempt = useAttempts.getState()[key];
  return withReceipt(attempt, attempt?.snapshot && useOperationReceipts.getState().receipts[operationKey(attempt.snapshot)]);
}

function ordinaryDetailVersion(local?: WorkspaceRecoverySnapshot, shared = local
  && useOperationReceipts.getState().receipts[operationKey(local)]) {
  if (local && shared && shared.version > local.version && (shared.status === "failed" || shared.status === "partial")
    && !adminReceipt(shared) && !needsReconciliation(shared)) return shared.version;
}

function saveReceipt(key: string, attempt: Attempt & { snapshot: WorkspaceRecoverySnapshot }, notify = true) {
  useAttempts.setState({ [key]: attempt });
  rememberReceipt(attempt.snapshot, notify);
}

function pendingAdminElsewhere(state: Record<string, Attempt>, key: string, snapshot?: WorkspaceRecoverySnapshot) {
  return Boolean(snapshot && Object.entries(state).some(([otherKey, other]) => otherKey !== key
    && other.adminAction && other.snapshot?.session_id === snapshot.session_id
    && other.snapshot.operation_id === snapshot.operation_id));
}

// Several cards from one activity may mount together. Share the in-flight
// catalog read, but never cache the catalog across later navigation.
const pendingCatalog = new Map<string, Promise<WorkspaceMaintenance>>();
function catalog(sessionId: string) {
  // A request started before a known operation change cannot discover its new bindings.
  const key = JSON.stringify([sessionId, useOperationReceipts.getState().changes[sessionId]?.revision ?? 0]);
  const pending = pendingCatalog.get(key);
  if (pending) return pending;
  const read = workspaceMaintenanceApi.list().finally(() => { pendingCatalog.delete(key); });
  pendingCatalog.set(key, read);
  return read;
}

type RecoveryTarget = { sessionId: string; toolCallId: string; failure?: never; available?: never }
  | { sessionId: string; toolCallId?: never; failure: WorkspaceFailure; available: boolean };

function rejection(error: unknown): Attempt["rejected"] {
  const status = error && typeof error === "object" && "status" in error ? error.status : undefined;
  if (status === 409 || status === 404 || status === 422) return "stale";
  if (status === 503) return "unavailable";
}

function needsReconciliation(snapshot?: WorkspaceRecoverySnapshot) {
  if (snapshot?.phase === "admin_reconciliation") return true;
  return snapshot?.status === "blocked" && (
    snapshot.phase === "requires_reconciliation"
    || snapshot.error_code === "workspace_recovery_outcome_unknown"
    || snapshot.error_code === "workspace_worker_outcome_unknown"
  );
}

function adminReceipt(snapshot?: WorkspaceRecoverySnapshot): boolean {
  return Boolean(snapshot?.admin_request_id || snapshot?.phase.startsWith("admin_"));
}

function offersAdmin(snapshot?: WorkspaceRecoverySnapshot): boolean {
  return snapshot?.admin_recovery_available === true
    && (snapshot.status === "failed" || snapshot.status === "partial")
    && !adminReceipt(snapshot) && !needsReconciliation(snapshot);
}

function canRequest(attempt?: Attempt): boolean {
  if (attempt?.submitting || attempt?.adminAction || offersAdmin(attempt?.snapshot)) return false;
  const snapshot = attempt?.snapshot;
  if (!snapshot) return true;
  if (adminReceipt(snapshot)) {
    if (snapshot.phase !== "admin_complete" || !snapshot.admin_request_id
      || snapshot.usage_status === "compliant" || snapshot.usage_status === "exceeded") return false;
    return snapshot.status === "cancelled"
      || (snapshot.status === "failed" && snapshot.error_code === "workspace_admin_ticket_expired")
      || (snapshot.status === "partial" && (snapshot.error_code === "workspace_admin_outcome_unknown"
        || snapshot.error_code === "workspace_admin_host_verification_failed"));
  }
  if (snapshot.status === "running" || snapshot.status === "verified" || needsReconciliation(snapshot)) return false;
  if (snapshot.phase === "count_reconciled" || snapshot.phase === "count_not_dispatched") {
    return snapshot.error_code === "workspace_count_retry_available";
  }
  return true;
}

async function requestAdmin(key: string, target: RecoveryTarget, signal: AbortSignal) {
  const { sessionId, failure } = target;
  const previous = currentAttempt(key);
  const ordinary = previous?.snapshot;
  if (!ordinary || previous.adminAction || !offersAdmin(ordinary) || signal.aborted || !isAdminRecoveryWindow()
    || pendingAdminElsewhere(useAttempts.getState(), key, ordinary)) return;
  useAttempts.setState({ [key]: { ...previous, adminAction: "preparing" } });
  try {
    const requestKey = crypto.randomUUID();
    const prepared = await (failure
      ? workspaceMaintenanceApi.prepareAdmin(ordinary.operation_id, requestKey)
      : workspaceRecoveryApi.prepareAdmin(sessionId, ordinary.operation_id, requestKey));
    if (prepared.session_id !== sessionId || prepared.operation_id !== ordinary.operation_id
      || prepared.version <= ordinary.version || !prepared.admin_request_id) {
      throw new Error("workspace_recovery_identity_mismatch");
    }
    const current = currentAttempt(key);
    if (!current?.snapshot || current.snapshot.operation_id !== ordinary.operation_id
      || current.snapshot.version > prepared.version || (current.snapshot.admin_request_id
        && current.snapshot.admin_request_id !== prepared.admin_request_id)) return;
    const canLaunch = !signal.aborted && prepared.status === "running" && prepared.phase === "admin_prepared";
    saveReceipt(key, { ...previous, snapshot: prepared, adminAction: canLaunch ? "launching" : "check" });
    if (canLaunch) await workspaceRecoveryApi.launchAdmin(prepared.admin_request_id);
  } catch {
    // A lost reply cannot tell us whether the native request was consumed.
  } finally {
    const current = currentAttempt(key);
    if (current?.adminAction) useAttempts.setState({ [key]: { ...current, adminAction: "check" } });
  }
}

async function requestRecovery(key: string, target: RecoveryTarget) {
  const { sessionId, toolCallId, failure } = target;
  const previous = currentAttempt(key);
  if (!canRequest(previous) || ordinaryDetailVersion(useAttempts.getState()[key]?.snapshot) !== undefined) return;
  // A lost POST response does not prove the operation was never created.
  const requestKey = previous && !previous.snapshot && !previous.rejected ? previous.requestKey : crypto.randomUUID();
  useAttempts.setState({ [key]: { requestKey, submitting: true } });
  try {
    const snapshot = await (failure
      ? workspaceMaintenanceApi.start(failure.fault_id, requestKey)
      : workspaceRecoveryApi.start(sessionId, toolCallId, requestKey));
    if (snapshot.session_id !== sessionId || !snapshot.operation_id) throw new Error("recovery_identity_mismatch");
    saveReceipt(key, { requestKey, snapshot });
  } catch (error) {
    useAttempts.setState({ [key]: { requestKey, rejected: rejection(error) } });
  }
}

function outcome(attempt: Attempt | undefined, commandCard: boolean): string {
  if (attempt?.submitting) return "正在提交恢复请求。";
  if (!attempt) return "允许 AF 恢复此会话工作目录的访问权限，保留原文件并重新核算用量。";
  const snapshot = attempt.snapshot;
  if (attempt.rejected === "stale") return "恢复记录已变化或不再适用。请到系统权限中的会话工作区重新检查。";
  if (attempt.rejected === "unavailable") return "工作区维护服务暂时不可用。请在系统权限中检查执行环境后再试。";
  if (!snapshot) return "尚未确认恢复请求是否已受理。可以重新确认同一请求。";
  const nextStep = commandCard ? "可以按原参数重新发起命令。" : "原任务没有自动重跑，请回到任务中核对执行结果。";
  if (attempt.adminAction === "preparing") return "正在准备此会话的管理员恢复请求。";
  if (attempt.adminAction === "check" && !adminReceipt(snapshot)) return "管理员请求是否受理尚未核实。可以查询本次操作。";
  if (snapshot.phase === "admin_prepared") return attempt.adminAction === "launching"
    ? "请先在 Windows 提示中决定是否授权，随后在 AF 中确认本次计量范围。"
    : "管理员恢复请求已准备，是否已开始仍待核实。";
  if (snapshot.phase === "admin_awaiting_elevation") return "等待 Windows 管理员授权。授权后，请在 AF 中确认本次计量范围。";
  if (snapshot.phase === "admin_awaiting_confirmation") return "请在 AF 的确认窗口核对本次计量范围，然后选择确认或取消。";
  if (snapshot.phase === "admin_applying") return "已确认本次范围，正在恢复工作区的计量权限。";
  if (snapshot.phase === "admin_reconciliation") return "管理员恢复的结果仍待宿主核实。可以查询本次操作。";
  if (snapshot.phase === "admin_running") return "管理员恢复请求处理中，正在核对进度。";
  if (adminReceipt(snapshot)) {
    if (snapshot.status === "cancelled") return "管理员恢复已取消。";
    if (snapshot.status === "partial" && snapshot.phase === "admin_complete"
      && snapshot.error_code === "workspace_admin_outcome_unknown") {
      const history = "先前管理员操作的结果未完整记录。";
      if (snapshot.usage_status === "compliant") return `已重新核算当前工作区用量，符合限制。${history}${nextStep}`;
      if (snapshot.usage_status === "exceeded") return `已重新核算当前工作区用量，超出限制。${history}请先处理容量问题。`;
    }
    if (snapshot.status === "failed" || snapshot.status === "partial" || snapshot.status === "blocked") {
      return "管理员恢复未能完成，工作区用量尚未核实。可导出诊断。";
    }
  }
  if (offersAdmin(snapshot)) {
    return isAdminRecoveryWindow()
      ? "普通恢复后仍无法核算用量。本次仅恢复 AF 枚举此会话工作目录和读取文件属性的权限。先在 Windows 中授权，再在 AF 中确认本次范围。"
      : "普通恢复后仍有文件无法核算。可在桌面聊天窗口请求管理员恢复。";
  }
  switch (snapshot.status) {
    case "running": return "正在恢复工作区访问并核算用量。";
    case "verified":
      if (snapshot.usage_status === "compliant") return `已完整核算工作区，用量符合限制。${nextStep}`;
      if (snapshot.usage_status === "exceeded") return "已完整核算工作区，用量超过限制。请先处理容量问题。";
      return "恢复操作已结束，工作区用量尚未核实。";
    case "blocked":
      if (needsReconciliation(snapshot)) return "此前恢复操作的执行结果尚待核实。请先检查状态，暂不能重新发起恢复。";
      switch (snapshot.error_code) {
        case "workspace_in_use":
        case "workspace_unbounded_host_in_use":
        case "workspace_global_host_active":
          return "当前还有任务可能使用此工作区，请等待任务结束后再试。";
        case "workspace_worker_missing":
        case "workspace_worker_unavailable":
        case "workspace_recovery_unavailable":
        case "workspace_recovery_state_unavailable":
        case "workspace_state_unavailable":
          return "工作区恢复组件当前不可用。可在系统权限中检查执行环境，或导出诊断。";
        case "workspace_ordinary_host_required":
          return "恢复需要普通用户身份。请使用普通用户权限打开 AF 后再试。";
        default:
          return "当前无法恢复工作区访问，工作区尚未核验。";
      }
    case "partial": return "部分恢复步骤未完成，工作区访问状态仍待核验。";
    case "failed":
      if (snapshot.phase === "count_not_dispatched") {
        if (snapshot.error_code === "workspace_count_retry_available") return "此前的恢复请求在启动前中断。可以重新确认一次。";
        if (snapshot.error_code === "workspace_count_retry_exhausted") return "此前的恢复请求在启动前中断，本次操作的恢复重试次数已用尽。可导出诊断。";
        return "此前的恢复请求在启动前中断。可导出诊断。";
      }
      if (snapshot.phase === "count_reconciled") {
        if (snapshot.error_code === "workspace_count_retry_available") return "已核对此前中断的操作。工作区仍有无法读取的文件，可以再发起一次恢复。";
        if (snapshot.error_code === "workspace_count_retry_exhausted") return "工作区仍有无法读取的文件，本次操作的恢复重试次数已用尽。可导出诊断。";
        return "此前操作已结束，工作区用量仍未核实。可导出诊断。";
      }
      return "工作区恢复失败。可以再次发起恢复。";
    case "cancelled": return "本次恢复已取消。";
  }
}

export function WorkspaceRecovery(target: RecoveryTarget) {
  const { sessionId, toolCallId, failure } = target;
  const key = JSON.stringify([sessionId, failure?.tool_call_id ?? toolCallId ?? null, failure && !failure.tool_call_id ? failure.fault_id : null]);
  const maintenance = Boolean(failure);
  const local = useAttempts((s) => s[key]);
  const shared = useOperationReceipts((s) => local?.snapshot && s.receipts[operationKey(local.snapshot)]);
  const attempt = withReceipt(local, shared);
  // A peer can finish its GET first. The shared receipt deliberately omits
  // administrator eligibility, so finish this target's detailed GET as well.
  const detailVersion = ordinaryDetailVersion(local?.snapshot, shared);
  const otherAdmin = useAttempts((s) => pendingAdminElsewhere(s, key, attempt?.snapshot));
  const [discovering, setDiscovering] = useState(true);
  const [discoveryFailed, setDiscoveryFailed] = useState(false);
  const [resolved, setResolved] = useState(false);
  const [lookup, setLookup] = useState(0);
  // A peer can finish while this caller is waiting on a POST. Keep its catalog
  // invalidation until the local request settles, even if the reply was lost.
  const lookupDeferred = lookup > 0 && Boolean(attempt?.submitting || attempt?.adminAction);
  const [readFailed, setReadFailed] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const lifetime = useRef<AbortController | null>(null);
  const snapshot = attempt?.snapshot;
  const adminCandidate = !otherAdmin && !attempt?.adminAction && offersAdmin(snapshot) && isAdminRecoveryWindow()
    ? snapshot?.operation_id : undefined;
  const [nativeCheck, setNativeCheck] = useState<{ operationId: string; ready: boolean }>();
  const nativeReady = adminCandidate && nativeCheck?.operationId === adminCandidate ? nativeCheck.ready : undefined;
  const preparingAdmin = attempt?.adminAction === "preparing";
  const launchingAdmin = attempt?.adminAction === "launching";
  const checkAdmin = attempt?.adminAction === "check";
  const manualAdminCheck = (snapshot?.phase === "admin_prepared" && !launchingAdmin) || (checkAdmin && !adminReceipt(snapshot));
  const reconciling = needsReconciliation(snapshot) || manualAdminCheck;
  const runningId = !preparingAdmin && !reconciling && snapshot?.status === "running" ? snapshot.operation_id : undefined;
  const readId = preparingAdmin ? undefined
    : runningId ?? ((detailVersion !== undefined || checkAdmin || (reconciling && refresh > 0)) ? snapshot?.operation_id : undefined);

  useEffect(() => useOperationReceipts.subscribe((next, previous) => {
    const change = next.changes[sessionId];
    if (!change || change === previous.changes[sessionId]) return;
    const current = currentAttempt(key);
    const boundOperation = current?.snapshot?.operation_id ?? failure?.operation?.operation_id;
    if (boundOperation !== change.operationId && current?.snapshot?.status !== "verified") {
      setLookup((n) => n + 1);
    }
  }), [sessionId, key, failure?.operation?.operation_id]);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const before = useAttempts.getState()[key];
    async function discover() {
      // Another card may have confirmed that this card's admin request ended.
      // Gate the lookup on the effective receipt, retaining `before` as the write guard.
      const current = currentAttempt(key);
      if (current?.submitting || current?.adminAction || lookupDeferred
        || (!failure && lookup === 0 && current?.snapshot?.status === "running")) return;
      const useProvided = failure && lookup === 0 && (failure.operation || failure.resolved
        || !useOperationReceipts.getState().changes[sessionId]);
      const entry = useProvided ? failure : (await catalog(sessionId)).failures.find((row) =>
        row.session_id === sessionId && (failure ? row.fault_id === failure.fault_id
          : (row.source === "command" || row.source === "screenshot") && row.tool_call_id === toolCallId));
      if (signal.aborted) return;
      setResolved(Boolean(entry?.resolved));
      if (entry && !entry.operation && before?.rejected && useAttempts.getState()[key] === before) {
        useAttempts.setState((state) => {
          const next = { ...state };
          delete next[key];
          return next;
        }, true);
      }
      if (!entry?.operation || (entry.resolved && entry.operation.status !== "verified")) return;
      const retained = entry.operation;
      if (!retained.operation_id || retained.session_id !== sessionId || entry.session_id !== sessionId) {
        throw new Error("recovery_identity_mismatch");
      }
      // Catalog snapshots omit live administrator eligibility. Resolve the
      // retained receipt without submitting an ordinary or elevated action.
      const restored = retained.status === "verified" || retained.status === "cancelled"
        ? retained
        : await (failure ? workspaceMaintenanceApi.get(retained.operation_id, signal)
          : workspaceRecoveryApi.get(sessionId, retained.operation_id, signal));
      if (signal.aborted || before !== useAttempts.getState()[key]) return;
      if (restored.session_id !== sessionId || restored.operation_id !== retained.operation_id
        || restored.version < retained.version
        || (retained.admin_request_id && restored.admin_request_id !== retained.admin_request_id)) {
        throw new Error("recovery_identity_mismatch");
      }
      if (before?.snapshot?.operation_id === restored.operation_id && before.snapshot.version > restored.version) return;
      saveReceipt(key, { requestKey: before?.requestKey ?? "", snapshot: restored }, false);
    }
    void discover().then(() => {
      if (!signal.aborted) { setDiscovering(false); setDiscoveryFailed(false); }
    }, () => {
      if (!signal.aborted) { setDiscovering(false); setDiscoveryFailed(true); }
    });
    return () => controller.abort();
  }, [key, sessionId, toolCallId, failure, lookup, lookupDeferred]);

  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    return () => controller.abort();
  }, [key]);

  useEffect(() => {
    if (!adminCandidate) return;
    let active = true;
    const check = (ready: boolean) => {
      if (active) setNativeCheck({ operationId: adminCandidate, ready });
    };
    void workspaceRecoveryApi.adminAvailable().then(check, () => check(false));
    return () => { active = false; };
  }, [adminCandidate]);

  useEffect(() => {
    if (!readId) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll(operationId: string) {
      try {
        const snapshot = await (maintenance ? workspaceMaintenanceApi.get(operationId, controller.signal)
          : workspaceRecoveryApi.get(sessionId, operationId, controller.signal));
        if (controller.signal.aborted) return;
        if (snapshot.session_id !== sessionId || snapshot.operation_id !== operationId) {
          throw new Error("recovery_identity_mismatch");
        }
        const current = currentAttempt(key);
        if (current?.snapshot?.operation_id !== operationId
          || (detailVersion === undefined && current.snapshot.status !== "running"
            && !needsReconciliation(current.snapshot) && !current.adminAction)) return;
        if (current.snapshot.admin_request_id && current.snapshot.admin_request_id !== snapshot.admin_request_id) {
          throw new Error("workspace_admin_request_mismatch");
        }
        if (detailVersion !== undefined && snapshot.version < current.snapshot.version) {
          throw new Error("stale_recovery_detail");
        }
        if (snapshot.version >= current.snapshot.version) {
          const terminalAdmin = adminReceipt(snapshot) && snapshot.status !== "running" && !needsReconciliation(snapshot);
          saveReceipt(key, { ...current, snapshot, adminAction: terminalAdmin ? undefined : current.adminAction });
          setReadFailed(false);
        }
        const latestAttempt = currentAttempt(key);
        const latest = latestAttempt?.snapshot;
        if (latest?.status === "running" && (latest.phase !== "admin_prepared" || latestAttempt?.adminAction === "launching") && !needsReconciliation(latest)) {
          timer = setTimeout(() => void poll(operationId), 1000);
        }
      } catch {
        if (!controller.signal.aborted) setReadFailed(true);
      }
    }
    timer = setTimeout(() => void poll(readId), 500);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [key, readId, sessionId, refresh, maintenance, detailVersion]);

  if (discovering || discoveryFailed) {
    return (
      <section aria-label="工作区恢复" className="mt-2 space-y-2">
        <p role="status" className="text-muted">{discovering ? "正在核对工作区恢复记录。" : "暂时无法读取恢复记录，请重新查询。"}</p>
        {!discovering && <Button type="button" size="sm" variant="outline" onClick={() => {
          setDiscovering(true);
          setLookup((n) => n + 1);
        }}>重新查询恢复记录</Button>}
      </section>
    );
  }
  if (resolved && snapshot?.status !== "verified") {
    return <p role="status" className="mt-2 text-muted">此前的访问问题已解除。请单独核对当前用量和任务结果。</p>;
  }
  let statusText = outcome(attempt, !maintenance);
  if (adminCandidate && nativeReady !== true) {
    statusText = nativeReady === undefined ? "正在检查本机管理员恢复组件。" : "此安装的管理员恢复组件当前不可用。可导出诊断。";
  } else if ((runningId || reconciling || checkAdmin || detailVersion !== undefined) && readFailed) {
    statusText = "暂时无法取得恢复进度。可以重新查询本次操作。";
  } else if (detailVersion !== undefined) {
    statusText = "正在核对工作区恢复记录。";
  }
  return (
    <section aria-label="工作区恢复" className="mt-2 space-y-2">
      <p role="status" className="text-muted">{statusText}</p>
      {detailVersion === undefined && canRequest(attempt) && target.available !== false && attempt?.rejected !== "stale" && (
        <Button type="button" size="sm" variant="outline" onClick={() => {
          setReadFailed(false);
          void requestRecovery(key, target);
        }}>
          {attempt && !attempt.snapshot && !attempt.rejected ? "重新确认恢复请求" : "恢复工作区访问"}
        </Button>
      )}
      {adminCandidate && nativeReady && (
        <Button type="button" size="sm" variant="outline" onClick={() => {
          setReadFailed(false);
          if (lifetime.current) void requestAdmin(key, target, lifetime.current.signal);
        }}>
          请求管理员恢复
        </Button>
      )}
      {!preparingAdmin && (((runningId || checkAdmin || detailVersion !== undefined) && readFailed) || reconciling) && (
        <Button type="button" size="sm" variant="outline" onClick={() => {
          setReadFailed(false);
          setRefresh((n) => n + 1);
        }}>{reconciling ? "核对恢复状态" : "重新查询进度"}</Button>
      )}
    </section>
  );
}
