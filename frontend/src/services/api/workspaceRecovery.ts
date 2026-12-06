import { invoke } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { isTauri } from "@/utils/tauri";
import { http } from "@/services/http";

export interface WorkspaceRecoverySnapshot {
  operation_id: string;
  session_id: string;
  status: "running" | "verified" | "blocked" | "partial" | "failed" | "cancelled";
  phase: string;
  version: number;
  error_code?: string;
  usage_status?: "compliant" | "exceeded" | "unknown";
  admin_recovery_available?: boolean;
  admin_request_id?: string;
}

export function isAdminRecoveryWindow(): boolean {
  if (!isTauri()) return false;
  try {
    return getCurrentWindow().label === "chat";
  } catch {
    return false;
  }
}

function recoveries(sessionId: string): string {
  return `/v1/sessions/${encodeURIComponent(sessionId)}/workspace-recoveries`;
}

export const workspaceRecoveryApi = {
  start(sessionId: string, toolCallId: string, requestKey: string) {
    return http.post<unknown, WorkspaceRecoverySnapshot>(recoveries(sessionId), {
      tool_call_id: toolCallId,
      request_key: requestKey,
    });
  },
  get(sessionId: string, operationId: string, signal: AbortSignal) {
    return http.get<unknown, WorkspaceRecoverySnapshot>(
      `${recoveries(sessionId)}/${encodeURIComponent(operationId)}`, { signal },
    );
  },
  async adminAvailable(): Promise<boolean> {
    if (!isAdminRecoveryWindow()) return false;
    const result = await invoke<{ available: boolean; error_code: string | null }>("get_workspace_admin_recovery_availability");
    return result?.available === true;
  },
  async prepareAdmin(sessionId: string, operationId: string, requestKey: string) {
    if (!isAdminRecoveryWindow()) throw new Error("workspace_admin_chat_required");
    return http.post<unknown, WorkspaceRecoverySnapshot>(
      `${recoveries(sessionId)}/${encodeURIComponent(operationId)}/admin-request`,
      { request_key: requestKey },
    );
  },
  async launchAdmin(requestId: string) {
    if (!isAdminRecoveryWindow()) throw new Error("workspace_admin_chat_required");
    if (!/^[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}$/.test(requestId)) {
      throw new Error("workspace_admin_invalid_request_id");
    }
    await invoke("start_workspace_admin_recovery", { requestId });
  },
};
