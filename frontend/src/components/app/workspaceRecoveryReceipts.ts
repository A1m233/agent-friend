import { create } from "zustand";
import type { WorkspaceRecoverySnapshot } from "@/services/api/workspaceRecovery";

type Receipt = WorkspaceRecoverySnapshot;

interface OperationState {
  receipts: Record<string, Receipt>;
  changes: Record<string, { revision: number; operationId: string }>;
}

export const useOperationReceipts = create<OperationState>(() => ({ receipts: {}, changes: {} }));

export function operationKey(snapshot: Receipt) {
  return JSON.stringify([snapshot.session_id, snapshot.operation_id]);
}

// Operation state is shared. Administrator eligibility belongs to the target's
// own detailed receipt and is never transferred to another card.
export function rememberReceipt(snapshot: Receipt, notify: boolean) {
  const key = operationKey(snapshot);
  useOperationReceipts.setState((state) => {
    const previous = state.receipts[key];
    if (previous && (previous.version >= snapshot.version || (previous.admin_request_id
      && snapshot.admin_request_id !== previous.admin_request_id))) return state;
    const receipt = { ...snapshot };
    delete receipt.admin_recovery_available;
    const refreshBindings = (!previous && notify) || (snapshot.status !== "running"
      && snapshot.status !== previous?.status && (notify || snapshot.status === "verified"));
    return {
      receipts: { ...state.receipts, [key]: receipt },
      changes: refreshBindings ? { ...state.changes, [snapshot.session_id]: {
        revision: (state.changes[snapshot.session_id]?.revision ?? 0) + 1,
        operationId: snapshot.operation_id,
      } } : state.changes,
    };
  });
}

export function currentReceipt(local: Receipt | undefined, shared: Receipt | undefined) {
  if (!local || !shared || operationKey(local) !== operationKey(shared)) return local;
  if (shared.version > local.version || (shared.admin_request_id
    && shared.admin_request_id !== local.admin_request_id)) return shared;
  return local;
}
