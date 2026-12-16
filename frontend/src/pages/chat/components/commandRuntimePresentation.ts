import type {
  CommandProcessSnapshot,
  CommandProcessStatus,
  CommandRuntimeStatus,
} from "@/services/api/commandRuntime";

const SANDBOX_SETUP_ERRORS = new Set([
  "windows_sandbox_setup_required",
  "windows_sandbox_became_unavailable",
  "windows_sandbox_repair_required",
  "windows_sandbox_state_incompatible",
  "windows_sandbox_probe_failed",
  "windows_sandbox_helper_load_failed",
]);
const COMMAND_PROCESS_STATUSES = new Set<CommandProcessStatus>([
  "queued",
  "preparing",
  "starting",
  "running",
  "stopping",
  "exited",
  "cancelled",
  "timed_out",
  "runtime_lost",
]);

export interface CommandToolResultPresentation {
  error: string;
  message: string;
  historicalWorkspaceFailure?: string;
  status?: CommandProcessStatus;
  processId?: string;
  executionResult?: CommandProcessSnapshot["execution_result"];
  processStatus?: "not_started" | "unknown";
  exitCode?: number | null;
  sandboxDenied?: boolean;
  terminalReason?: string | null;
  durationSeconds?: number;
  droppedBytes?: number;
  stdout: string;
  stderr: string;
  pty: string;
  resourceState: string;
}

export function commandNeedsSandboxPreparation(
  resultError: string,
  runtimeStatus: CommandRuntimeStatus | null,
  execution: "sandboxed" | "host_user" = "sandboxed",
): boolean {
  if (execution === "host_user") return false;
  if (runtimeStatus) return runtimeStatus.requires_windows_sandbox_setup;
  return SANDBOX_SETUP_ERRORS.has(resultError);
}

export function commandExitedLabel(
  exitCode: number | null | undefined,
  sandboxDenied: boolean | undefined,
): string {
  if (sandboxDenied) return "沙箱拒绝";
  return `退出码 ${exitCode ?? "未知"}`;
}

export function commandResourceNotice(
  result: CommandToolResultPresentation,
  process: CommandProcessSnapshot | undefined,
): string {
  // A later closure for the original process can settle the recorded uncertainty.
  // An older running snapshot cannot undo an exit or a confirmed release.
  const recordedExit = result.executionResult === "exited";
  const observedExit = process?.execution_result === "exited";
  if ((observedExit && process.resource_state === "closed" && process.phase === "finished")
    || (recordedExit && result.resourceState === "closed")) {
    return "主进程已退出，资源已释放";
  }
  if (recordedExit && result.resourceState === "unverified") {
    return "主进程已退出，记录时尚未确认资源释放";
  }
  if (observedExit && process.resource_state === "unverified") {
    return "主进程已退出，资源释放待核实";
  }
  return "";
}

// The original receipt remains in history. Only the obsolete recovery guidance
// is replaced when presenting it. Root errors still use the shared legacy code.
function historicalWorkspaceFailure({ error, workspace }: Record<string, unknown>): string | undefined {
  switch (error) {
    case "session_workspace_quota_exceeded": return "当时工作区用量超过了旧版限制。";
    case "session_workspace_access_denied_recoverable": return "当时工作目录访问被拒绝。";
    case "session_workspace_scan_limit": return "当时无法核算工作区用量。";
    case "session_workspace_usage_unavailable":
      if (!workspace || typeof workspace !== "object" || !("reason" in workspace)) return;
      if (workspace.reason === "scan_limit") return "当时无法核算工作区用量。";
      if (workspace.reason === "access_denied" && "recovery_state" in workspace
        && workspace.recovery_state === "requires_confirmation") {
        return "当时无法读取部分文件，工作区用量检查未完成。";
      }
  }
}

export function parseCommandToolResult(result: string | undefined): CommandToolResultPresentation {
  let payload: Record<string, unknown> = {};
  try {
    const parsed = JSON.parse(result || "{}");
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      payload = parsed as Record<string, unknown>;
    }
  } catch {
    // Malformed or legacy results keep the card usable through empty fallbacks.
  }
  const status = typeof payload.status === "string"
      && COMMAND_PROCESS_STATUSES.has(payload.status as CommandProcessStatus)
    ? payload.status as CommandProcessStatus
    : undefined;
  const exitCode = payload.exit_code === null || typeof payload.exit_code === "number"
    ? payload.exit_code
    : undefined;
  // Buffered termination errors retain the command snapshot inside the failure receipt.
  const process = payload.status === "failed" && payload.process
    && typeof payload.process === "object" && !Array.isArray(payload.process)
    ? payload.process as Record<string, unknown> : payload;
  return {
    error: typeof payload.error === "string" ? payload.error : "",
    message: typeof payload.message === "string" ? payload.message : "",
    historicalWorkspaceFailure: historicalWorkspaceFailure(payload),
    status,
    processId: typeof process.process_id === "string" ? process.process_id : undefined,
    executionResult: process.execution_result === "exited" || process.execution_result === "not_started"
      || process.execution_result === "unknown" ? process.execution_result : undefined,
    processStatus: payload.process_status === "not_started" || payload.process_status === "unknown"
      ? payload.process_status : undefined,
    resourceState: typeof process.resource_state === "string" ? process.resource_state : "legacy_unverified",
    exitCode,
    sandboxDenied: typeof payload.sandbox_denied === "boolean"
      ? payload.sandbox_denied
      : undefined,
    terminalReason: payload.terminal_reason === null || typeof payload.terminal_reason === "string"
      ? payload.terminal_reason
      : undefined,
    durationSeconds: typeof payload.duration_seconds === "number"
      ? payload.duration_seconds
      : undefined,
    droppedBytes: typeof payload.dropped_bytes === "number" ? payload.dropped_bytes : undefined,
    stdout: typeof payload.stdout === "string" ? payload.stdout : "",
    stderr: typeof payload.stderr === "string" ? payload.stderr : "",
    pty: typeof payload.pty === "string" ? payload.pty : "",
  };
}
