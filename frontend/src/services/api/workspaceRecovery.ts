import { http } from "@/services/http";

export interface WorkspaceSession {
  session_id: string;
  session_title: string | null;
  origin_kind: string | null;
}

export interface WorkspaceCleanupReceipt {
  status: string;
  error?: string | null;
  pending_object?: boolean;
  reconciliation_required?: boolean;
}

export interface WorkspaceCleanupCase extends WorkspaceCleanupReceipt {
  case_id: string;
  session_id: string | null;
  session_title: string | null;
  can_retain: boolean;
  can_retry_cleanup: boolean;
}

export interface WorkspaceBlocker {
  kind: "host" | "writer" | "maintenance" | "cleanup";
  operation_id: string;
  state: string;
  action: "recheck" | "restart_system";
  session_id: string | null;
}

export interface WorkspaceMaintenance {
  sessions: WorkspaceSession[];
  cleanups: WorkspaceCleanupCase[];
  blockers: WorkspaceBlocker[];
}

const maintenance = "/v1/workspace-maintenance";

export const workspaceMaintenanceApi = {
  list(signal?: AbortSignal) {
    return http.get<unknown, WorkspaceMaintenance>(maintenance, { signal });
  },
  resolveCleanup(caseId: string, action: "retain" | "retry_cleanup") {
    return http.post<unknown, WorkspaceCleanupReceipt>(
      `${maintenance}/cleanups/${encodeURIComponent(caseId)}`, { action },
    );
  },
  recheck() {
    return http.post<unknown, { blockers: WorkspaceBlocker[] }>(`${maintenance}/recheck`, {});
  },
};
