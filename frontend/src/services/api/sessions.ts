/**
 * 会话 meta REST（006 design §4.11）。上层（stores）只调这里，不直接碰 axios。
 * 错误已在 http 拦截器统一兜底为 FriendlyError。
 */

import { http } from "../http";
import type { WorkspaceCleanupReceipt } from "./workspaceRecovery";
import type { SessionDetail, SessionSummary } from "@/types/meta";
import type { SessionSearchResponse } from "@/types/search";
import type { ModelRuntimeConfig } from "@/lib/model-config";

interface ListSessionsOptions {
  archived?: boolean;
  q?: string;
  navigation?: boolean;
}

export type DirectoryScope = "active" | "archived" | "all";

export interface SessionDirectoryQuery {
  scope?: DirectoryScope;
  q?: string;
  limit?: number;
  cursor?: string;
  around_id?: string;
  ids?: string[];
  include_config?: boolean;
}

export interface SessionDirectoryPage {
  items: SessionSummary[];
  prev_cursor: string | null;
  next_cursor: string | null;
  watermark: string;
}

export interface SessionDirectoryChanges {
  watermark: string;
  reset: boolean;
  items: SessionSummary[];
  removed: string[];
}

interface DeleteArchivedSessionsOptions {
  q?: string;
  operationId?: string;
}

export interface DeleteSessionResult {
  operation_id?: string;
  session_id: string;
  deleted: true;
  workspace_cleanup?: WorkspaceCleanupReceipt;
}

export interface DeleteArchivedResult {
  operation_id?: string;
  deleted: number;
  session_ids: string[];
  workspace_cleanup?: Record<string, WorkspaceCleanupReceipt>;
}

export interface PendingDeletion {
  operation_id: string;
  kind: "single" | "archived";
  selection: string;
  status: "pending";
  targets: { session_id: string; phase: "selected" | "started" | "deleted" | "done" | "rejected" }[];
}

interface SearchSessionsOptions {
  messageLimit?: number;
  titleLimit?: number;
}

export type SessionApprovalMode = "per_request" | "session_auto" | "auto_review" | "full_access";

export interface SessionApprovalModeState {
  session_id: string;
  approval_mode: SessionApprovalMode;
  approval_mode_version: number;
}

export interface SessionComposerState extends SessionApprovalModeState {
  model: string;
  reasoningPreset: string;
  read_only: boolean;
  created_at?: string;
  supports_input_target?: boolean;
  supports_ordinary_input_target?: boolean;
  navigation_visible?: boolean;
}

export interface SessionPreparation {
  session_id: string;
  state: "idle" | "preparing" | "ready" | "failed";
}

export interface EnableSessionAutoForApprovalInput {
  requestId: string;
  sessionId: string;
  runId: string;
  requestVersion: number;
  modeVersion: number;
}

function sessionQuery(options?: ListSessionsOptions | DeleteArchivedSessionsOptions): string {
  const params = new URLSearchParams();
  if (options && "navigation" in options && options.navigation) params.set("navigation", "true");
  if (hasArchivedOption(options)) {
    params.set("archived", String(options.archived));
  }
  const query = options?.q?.trim();
  if (query) params.set("q", query);
  if (options && "operationId" in options && options.operationId) {
    params.set("operation_id", options.operationId);
  }
  const raw = params.toString();
  return raw ? `?${raw}` : "";
}

function hasArchivedOption(
  options: ListSessionsOptions | DeleteArchivedSessionsOptions | undefined,
): options is ListSessionsOptions & { archived: boolean } {
  return options !== undefined && "archived" in options && options.archived !== undefined;
}

function preparationPath(sessionId: string, ownerId?: string): string {
  const path = `/v1/sessions/${encodeURIComponent(sessionId)}/prepare`;
  return ownerId ? `${path}?owner_id=${encodeURIComponent(ownerId)}` : path;
}

export const sessionsApi = {
  create(): Promise<{
    session_id: string;
    persona: string;
    model: string;
    reasoningPreset: string;
    channel: string;
  }> {
    return http.post<unknown, {
      session_id: string;
      persona: string;
      model: string;
      reasoningPreset: string;
      channel: string;
    }>(
      "/v1/sessions",
      { channel: "text" },
    );
  },
  /** 列出历史会话（GET /v1/sessions）。 */
  list(options?: ListSessionsOptions): Promise<SessionSummary[]> {
    return http.get<unknown, SessionSummary[]>(`/v1/sessions${sessionQuery(options)}`);
  },

  directory(params: SessionDirectoryQuery): Promise<SessionDirectoryPage> {
    return http.post<unknown, SessionDirectoryPage>("/v1/session-directory/page", params);
  },

  directoryChanges(after: string): Promise<SessionDirectoryChanges> {
    return http.get<unknown, SessionDirectoryChanges>(
      `/v1/session-directory/changes?after=${encodeURIComponent(after)}`,
    );
  },

  search(query: string, options?: SearchSessionsOptions): Promise<SessionSearchResponse> {
    const params = new URLSearchParams({ q: query.trim() });
    if (options?.messageLimit !== undefined) {
      params.set("message_limit", String(options.messageLimit));
    }
    if (options?.titleLimit !== undefined) {
      params.set("title_limit", String(options.titleLimit));
    }
    return http.get<unknown, SessionSearchResponse>(
      `/v1/sessions/search?${params.toString()}`,
    );
  },

  searchText(sessionId: string, signal: AbortSignal) {
    return http.get<unknown, Array<{ anchor: string; text: string; role: "user" | "assistant" }>>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/search-text`, { signal },
    );
  },

  /** 单个会话详情只取当前有效事件，避免重复传输原始事件流。 */
  async get(sessionId: string): Promise<SessionDetail> {
    const url = `/v1/sessions/${encodeURIComponent(sessionId)}/history?turn_limit=10`;
    try {
      return await http.get<unknown, SessionDetail>(url);
    } catch (error) {
      // The latest page has no cursor to invalidate. A concurrent append or
      // rewrite can race its index read; retry once against the new history.
      // Older pages must still fail so their owner can reset the old epoch.
      if (!error || typeof error !== "object" || !("code" in error)
        || error.code !== "history_changed") throw error;
      return http.get<unknown, SessionDetail>(url);
    }
  },

  getOlder(sessionId: string, before: string, epoch: string): Promise<SessionDetail> {
    const query = new URLSearchParams({ turn_limit: "30", before, history_epoch: epoch });
    return http.get<unknown, SessionDetail>(`/v1/sessions/${encodeURIComponent(sessionId)}/history?${query}`);
  },

  composer(sessionId: string, signal?: AbortSignal): Promise<SessionComposerState> {
    return http.get<unknown, SessionComposerState>(`/v1/sessions/${encodeURIComponent(sessionId)}/composer`, { signal });
  },

  prepare(sessionId: string, signal?: AbortSignal, ownerId?: string): Promise<SessionPreparation> {
    return http.post<unknown, SessionPreparation>(preparationPath(sessionId, ownerId), {}, { signal });
  },

  preparation(sessionId: string, signal?: AbortSignal): Promise<SessionPreparation> {
    return http.get<unknown, SessionPreparation>(preparationPath(sessionId), { signal });
  },

  cancelPreparation(sessionId: string, ownerId?: string): Promise<SessionPreparation> {
    return http.delete<unknown, SessionPreparation>(preparationPath(sessionId, ownerId));
  },

  getApprovalMode(sessionId: string): Promise<SessionApprovalModeState> {
    return http.get<unknown, SessionApprovalModeState>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/approval-mode`,
    );
  },

  updateApprovalMode(
    sessionId: string,
    mode: SessionApprovalMode,
    expectedVersion: number,
    riskAcknowledged: boolean,
  ): Promise<SessionApprovalModeState> {
    return http.put<unknown, SessionApprovalModeState>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/approval-mode`,
      {
        mode,
        expected_version: expectedVersion,
        risk_acknowledged: riskAcknowledged,
      },
    );
  },

  enableSessionAutoForApproval(
    input: EnableSessionAutoForApprovalInput,
  ): Promise<SessionApprovalModeState & { accepted: true }> {
    return http.post<unknown, SessionApprovalModeState & { accepted: true }>(
      `/v1/approvals/${encodeURIComponent(input.requestId)}/enable-session-auto`,
      {
        session_id: input.sessionId,
        run_id: input.runId,
        expected_request_version: input.requestVersion,
        expected_mode_version: input.modeVersion,
        risk_acknowledged: true,
      },
    );
  },

  switchModel(sessionId: string, model: string): Promise<{ session_id: string; model: string }> {
    return http.post<unknown, { session_id: string; model: string }>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/model`,
      { model },
    );
  },

  updateRuntimeConfig(
    sessionId: string,
    config: ModelRuntimeConfig,
  ): Promise<{ sessionId: string; runtimeConfig: ModelRuntimeConfig }> {
    return http.patch<unknown, { sessionId: string; runtimeConfig: ModelRuntimeConfig }>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/runtime-config`,
      config,
    );
  },

  rename(sessionId: string, title: string): Promise<SessionSummary> {
    return http.patch<unknown, SessionSummary>(`/v1/sessions/${sessionId}`, { title });
  },

  archive(sessionId: string): Promise<SessionSummary> {
    return http.patch<unknown, SessionSummary>(`/v1/sessions/${sessionId}`, { archived: true });
  },

  unarchive(sessionId: string): Promise<SessionSummary> {
    return http.patch<unknown, SessionSummary>(`/v1/sessions/${sessionId}`, { archived: false });
  },

  delete(sessionId: string, operationId?: string): Promise<DeleteSessionResult> {
    return http.delete<unknown, DeleteSessionResult>(
      `/v1/sessions/${encodeURIComponent(sessionId)}${sessionQuery({ operationId })}`,
    );
  },

  pendingDeletions(kind: PendingDeletion["kind"], selection: string) {
    const query = new URLSearchParams({ kind, selection });
    return http.get<unknown, { operations: PendingDeletion[] }>(`/v1/session-deletions?${query}`);
  },

  deletionResult(operationId: string) {
    return http.get<unknown, PendingDeletion | DeleteSessionResult | DeleteArchivedResult>(
      `/v1/session-deletions/${encodeURIComponent(operationId)}`,
    );
  },

  workspaceCleanup(sessionId: string) {
    return http.get<unknown, { session_id: string; workspace_cleanup: WorkspaceCleanupReceipt }>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/workspace-cleanup`,
    );
  },

  deleteArchived(
    options?: DeleteArchivedSessionsOptions,
  ): Promise<DeleteArchivedResult> {
    return http.delete<unknown, DeleteArchivedResult>(
      `/v1/sessions/archived${sessionQuery(options)}`,
    );
  },
};
