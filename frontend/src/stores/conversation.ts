/**
 * 当前会话 store：维护消息时间线、逐条收件回执以及运行状态。
 *
 * - `send`：按消息确认输入；桌面 push 与浏览器事件日志按运行、回复段和块投影。
 * - `openSession`：拉历史事件投影成消息，续聊用同一 session_id 作 threadId。
 * - 错误统一为 turn 状态，不暴露技术细节。
 */

import { create } from "zustand";
import { submissionsPaused } from "@/lib/app-updates/windowBlockers";
import { canSubmitToComposer, openComposerSession, resetComposerSession, useComposerSessionStore } from "./composerSession";
import { logRunStop } from "@/services/runStop/diagnostics";
import { EventType, type BaseEvent } from "@ag-ui/core";
import { setLastChatSessionId } from "@/lib/persistence/chatUi";
import { recordStartupMilestone } from "@/lib/startup-evidence";
import { selectStartupChatTarget, useStartupChatTargetStore } from "./startupChatTarget";
import { isTauri } from "@/utils/tauri";
import {
  credentialGroupForModel,
  defaultModelRuntimeConfig,
  modelOption,
  resolveDefaultConversationRuntimeConfig,
  type ModelRuntimeConfig,
} from "@/lib/model-config";
import {
  continueToolResultStream,
  editResendLatestStream,
  modelsApi,
  runsApi,
  sessionsApi,
  StreamAdmissionError,
} from "@/services";
import type {
  AttachmentDraft,
  ChatInput,
  InputReceipt,
  EditResendAttachmentInput,
  FriendlyError,
} from "@/services";
import type {
  ChatAttachment,
  ChatMessage,
  ChatTextReference,
  TextBlock,
} from "@/types/chat";
import type { SessionDetail } from "@/types/meta";
import type { TargetedChatInput } from "@/services/api/chatInputs";
import type {
  SessionApprovalMode,
  SessionApprovalModeState,
  SessionComposerState,
} from "@/services/api/sessions";
import type { PushEvent } from "@/types/push";
import type { RunOutcome, RunSnapshot } from "@/types/run";
import type { SearchNavigationTarget, SessionSearchResult } from "@/types/search";
import { applyTimelineEvent, placeReceivedMessage, retainLiveSegments } from "./chatTimeline";
import { appendTimelineRow } from "./messageReplacements";
import { updateRunRows } from "./timelineLookup";
import { createWebRunObserver } from "./chatInputTransport";
import { createChatInputDelivery, inputConflict, type PendingInput } from "./chatInputDelivery";
import { applyAguiEvent } from "./conversationReducer";
import { continuationRecoveryMode } from "./taskRecovery";
import { useSessionsStore } from "./sessions";
import {
  draftKey,
  editDraftKey,
  HOME_DRAFT_KEY,
  type DraftAttachmentState,
  useDraftStore,
} from "./drafts";
import { createStreamUpdateScheduler } from "./streamUpdateScheduler";
import { createRunEventQueue } from "./sessionSync/runEventQueue";
import { currentBridgeOwner } from "./sessionSync/bridgeOwner";
import { createSessionDetailReads } from "./sessionDetailReads";
import { createSessionHistoryPages } from "./sessionHistoryPages";
import { findMessageAnchorIndex } from "./messageNavigation";
import { createRunCancellation, type StopRequestOutcome, type StopRequestPhase } from "./runCancellation";
import {
  createApprovalModeRefresher,
  type ApprovalModeRefreshOptions,
} from "./approvalModeRefresh";
import { useRuntimeCredentialStore } from "./runtimeCredentials";
import {
  addMissingTerminalSegment,
  isSessionBusy,
  sessionActiveRun,
  sessionRunPresentation,
  type RunCalibrationPhase,
} from "./runPresentation";
import {
  canReconcileSnapshotAbsence,
  emptySnapshotFence,
  pruneSnapshotFence,
  touchSnapshotKey,
  type SnapshotFenceState,
} from "./snapshotFence";

/** 前端本地网络/HTTP 失败兜底；RUN_ERROR 用 bridge 按错误码清洗后的文案。 */
const FRIENDLY_FALLBACK = "这轮回答中断了，没有生成完整回复。请稍后重试。";

function withObservedTerminalTimestamp(event: BaseEvent): BaseEvent {
  if (event.type !== EventType.RUN_FINISHED && event.type !== EventType.RUN_ERROR) return event;
  if (typeof event.timestamp === "number" && Number.isFinite(event.timestamp)) return event;
  return { ...event, timestamp: Date.now() };
}

function withObservedPushTerminalTimestamp(event: PushEvent): PushEvent {
  if (event.type !== "done") return event;
  if (typeof event.timestamp === "number" && Number.isFinite(event.timestamp)) return event;
  return { ...event, timestamp: Date.now() };
}

function markMessageTerminal(
  message: ChatMessage,
  status: Exclude<ChatMessage["status"], "streaming">,
  updates: Partial<ChatMessage> = {},
): ChatMessage {
  return {
    ...message,
    ...updates,
    status,
    createdAt: new Date().toISOString(),
  };
}

export function runtimeCredentialGroupForModel(
  model: string,
): ReturnType<typeof credentialGroupForModel> {
  return credentialGroupForModel(model);
}

interface RunTransport {
  sessionId: string;
  controller: AbortController;
}

const activeTransports = new Map<string, RunTransport>();
const HOME_VIEW_KEY = "__agent_friend_home__";
const MAX_IDLE_SESSION_VIEWS = 20;
const MAX_RUN_SNAPSHOTS = 512;
let openSessionToken = 0;
let detailRefreshSeq = 0;
let runtimeGeneration = 0;
const historyPages = createSessionHistoryPages();
const olderReads = new Map<string, Promise<boolean>>();
const detailReads = createSessionDetailReads(
  (sessionId) => sessionsApi.get(sessionId),
  (sessionId) => { void useConversationStore.getState().refreshCurrentSession(sessionId); },
);
let appliedDetails = new WeakSet<SessionDetail>();
const runCredentials = new Map<string, NonNullable<PendingInput["credential"]>>();
let modelMutationSeq = 0;
let approvalModeMutationSeq = 0;

function findRunAssistantIndex(messages: readonly ChatMessage[], runId: string): number {
  for (let index = messages.length - 1; index >= 0; index -= 1) {
    const message = messages[index];
    if (message?.role === "assistant" && message.runId === runId) return index;
  }
  return -1;
}
let searchNavigationToken = 0;
let runCalibrationSeq = 0;

type OpenSessionFailureMode = "message" | "home" | "previous";

interface OpenSessionOptions {
  verifiedComposer?: SessionComposerState;
  expectedCreatedAt?: string;
  /** First durable input of a newly created desktop conversation. */
  firstInput?: { receipt: InputReceipt; message: ChatMessage };
  /** 自动恢复失败时用 home，手动打开失败时沿用 message。 */
  failureMode?: OpenSessionFailureMode;
  /** 自动恢复读取的是已有持久化指针，不需要重复写入。 */
  remember?: boolean;
  /** 归档搜索结果允许作为不在普通侧栏列表中的当前会话查看。 */
  detached?: boolean;
  /** 搜索跳转在历史加载期间就保持可见，用于抑制首次自动滚底。 */
  searchTarget?: SearchNavigationTarget;
}

export interface EditingMessageDescriptor {
  sessionId: string;
  messageId: string;
  draftKey: string;
  originalText: string;
  originalAttachments: ChatAttachment[];
  originalReferences?: ChatTextReference[];
  phase: "editing";
}

export interface ConversationState {
  readOnlySessionIds: Record<string, boolean>;
  currentSessionId: string | null;
  currentModel: string | null;
  currentReasoningPreset: string | null;
  approvalMode: SessionApprovalMode;
  approvalModeVersion: number;
  approvalModeChanging: boolean;
  modelSwitching: boolean;
  modelSwitchTarget: string | null;
  editingMessage: EditingMessageDescriptor | null;
  pendingEditRuns: Record<string, string>;
  messages: ChatMessage[];
  historyLoading: boolean;
  /** 历史会话加载完成事件序号；UI 用它触发一次 post-layout 滚动校正。 */
  historyLoadSeq: number;
  /** 后台同步完成序号；UI 用它保护阅读锚点，不触发历史首次加载滚底。 */
  syncRefreshSeq: number;
  sessionViews: Record<string, SessionConversationView>;
  runSnapshots: Record<string, RunSnapshot>;
  runtimeInstanceId: string | null;
  runCalibrationPhase: RunCalibrationPhase;
  runFence: SnapshotFenceState;
  viewAccessedAt: Record<string, number>;
  stopRequestsByRun: Record<string, StopRequestPhase>;
  unreadRunOutcomeBySession: Record<string, "completed" | "failed">;
  detachedSessionId: string | null;
  searchTarget: SearchNavigationTarget | null;
  /** 开一个新会话（清空当前视图；session 在首次 send 时由 bridge 自动创建）。 */
  newSession: () => void;
  resolveNewConversationDraftRuntimeConfig: () => void;
  /** 切换到历史会话并加载其上下文。 */
  openSession: (sessionId: string, options?: OpenSessionOptions) => Promise<boolean>;
  refreshComposer: (verified?: SessionComposerState) => void;
  /** Shared message navigation for search, scheduled runs and other deep links. */
  openMessage: (sessionId: string, anchorEventUuid: string,
    options?: { query?: string; occurrence?: number; detached?: boolean; remember?: boolean }) => Promise<boolean>;
  cancelConversationFind: () => void;
  hasOlderHistory: () => boolean;
  loadOlderHistory: () => Promise<boolean>;
  loadReferenceHistory: () => Promise<boolean>;
  openSearchResult: (result: SessionSearchResult, query: string) => Promise<boolean>;
  clearSearchTarget: (token: number) => void;
  refreshCurrentSession: (sessionId: string, recoverActive?: boolean, verified?: SessionComposerState) => Promise<"applied" | "stale" | "failed">;
  invalidateBackgroundRefreshes: () => void;
  invalidateSessionDetail: (sessionId: string) => void;
  observeRuntimeIdentity: (runtimeId: string) => void;
  applyRunEvents: (sessionId: string, runId: string, events: PushEvent[]) => void;
  applyRunSnapshot: (snapshot: RunSnapshot) => void;
  calibrateRuns: (options?: { retrying: boolean }) => Promise<void>;
  markSessionViewed: (sessionId: string) => void;
  pruneCaches: () => void;
  selectModel: (modelId: string) => Promise<ModelSelectionOutcome>;
  selectRuntimeConfig: (config: ModelRuntimeConfig) => Promise<ModelSelectionOutcome>;
  setApprovalMode: (
    mode: SessionApprovalMode,
    riskAcknowledged: boolean,
  ) => Promise<ApprovalModeSelectionOutcome>;
  applyApprovalModeState: (state: SessionApprovalModeState) => void;
  refreshApprovalMode: (
    sessionId: string,
    options?: ApprovalModeRefreshOptions,
  ) => Promise<"applied" | "stale" | "failed">;
  beginEditingMessage: (messageId: string) => boolean;
  cancelEditing: () => void;
  /** 同步返回本地发送结果；completion 单独报告这条消息的收件结果。 */
  send: (
    text: string,
    attachments?: AttachmentDraft[],
    references?: ChatTextReference[],
  ) => SendStartResult;
  retryInput: (messageId: string) => Promise<SendOutcome>;
  restoreInputDraft: (messageId: string) => boolean;
  /** 编辑并重发最后一条用户消息。 */
  editResendLatest: (
    text: string,
    attachments: EditResendAttachmentInput[],
    optimisticAttachments: ChatAttachment[],
    references?: ChatTextReference[],
  ) => Promise<SendOutcome>;
  /** 不重跑工具，复用失败轮中已经完成的工具结果继续生成。 */
  continueToolResult: (messageId: string) => Promise<void>;
  /** 请求打断当前 run；终态仍由 Runtime snapshot 确认。 */
  stop: () => Promise<StopOutcome>;
}

interface SessionConversationView {
  /** Verified creation identity, independent from the history paging epoch. */
  createdAt?: string;
  messages: ChatMessage[];
  currentModel: string | null;
  currentReasoningPreset: string | null;
  approvalMode: SessionApprovalMode;
  approvalModeVersion: number;
  historyLoading: boolean;
  historyLoadSeq: number;
  syncRefreshSeq: number;
  revision: number;
}

export type SendOutcome = "completed" | "failed" | "interrupted" | "rejected";

export type { StopRequestPhase } from "./runCancellation";

export type StopOutcome = StopRequestOutcome | "already-pending" | "no-session"
  | "no-active-run" | "not-controllable" | "state-changed" | "failed";

export type SendStartResult =
  | {
      accepted: false;
      reason:
        | "empty"
        | "busy"
        | "history-loading"
        | "read-only"
        | "model-switching"
        | "model-unavailable"
        | "editing";
    }
  | {
      accepted: true;
      sessionId: string;
      runId: string;
      messageId: string;
      completion: Promise<SendOutcome>;
    };

export type ModelSelectionOutcome =
  | { status: "applied"; model: string; reasoningPreset: string }
  | { status: "stale" }
  | { status: "failed"; error: FriendlyError };

export type ApprovalModeSelectionOutcome =
  | { status: "applied"; mode: SessionApprovalMode; version: number }
  | { status: "stale" }
  | { status: "failed"; error: FriendlyError };

function asFriendlyError(error: unknown): FriendlyError {
  if (error && typeof error === "object" && "friendly" in error) {
    const friendly = (error as { friendly?: unknown }).friendly;
    const code = (error as { code?: unknown }).code;
    if (typeof friendly === "string") {
      return { friendly, code: typeof code === "string" ? code : undefined };
    }
  }
  return { friendly: "模型没能切换成功，稍后再试试？", code: "unknown" };
}

function asApprovalModeFriendlyError(error: unknown): FriendlyError {
  if (error && typeof error === "object" && "friendly" in error) {
    const friendly = (error as { friendly?: unknown }).friendly;
    const code = (error as { code?: unknown }).code;
    if (typeof friendly === "string") {
      return { friendly, code: typeof code === "string" ? code : undefined };
    }
  }
  return { friendly: "授权模式没有切换，请稍后重试。", code: "unknown" };
}

function newId(): string {
  return crypto.randomUUID();
}

function optimisticRunSnapshot(
  runId: string,
  sessionId: string,
  createdAt: string,
): RunSnapshot {
  return {
    run_id: runId,
    session_id: sessionId,
    status: "queued",
    outcome: null,
    reason_code: "",
    channel: "text",
    origin: "ag_ui",
    control_scope: "desktop_text",
    created_at: createdAt,
    started_at: null,
    finished_at: null,
    version: 0,
    input_accepted: null,
  };
}

export function userMessage(
  text: string,
  createdAt = new Date().toISOString(),
  attachments: ChatAttachment[] = [],
  id = newId(),
  references: ChatTextReference[] = [],
): ChatMessage {
  const block: TextBlock = { kind: "text", mid: id, text };
  return {
    id,
    role: "user",
    createdAt,
    blocks: text ? [block] : [],
    attachments,
    references,
    status: "complete",
  };
}

function assistantErrorMessage(error: string): ChatMessage {
  return {
    id: newId(),
    role: "assistant",
    createdAt: new Date().toISOString(),
    blocks: [],
    status: "error",
    error,
  };
}

function messageText(message: ChatMessage): string {
  return message.blocks
    .filter((block) => block.kind === "text")
    .map((block) => (block.kind === "text" ? block.text : ""))
    .join("\n\n");
}

function projectSessionDetail(detail: SessionDetail) {
  detail = historyPages.accept(detail);
  let messages = historyPages.rows(detail);
  for (const pending of pendingInputs.values()) {
    // Startup previews are attached to the exact navigation target by startupText.
    if (pending.origin === "startup" || pending.input.threadId !== detail.session_id || !matchesSelection(pending)) continue;
    const index = messages.findIndex((m) => m.id === pending.input.messageId);
    if (index < 0) {
      messages = [...messages, pending.userMessage];
    } else {
      // History alone has no request fingerprint. Verify the original before settling its draft.
      const existing = messages[index];
      if (existing.inputStatus === "applied" && existing.runId) {
        delivery.observeAdoption(existing.id, detail.session_id, existing.runId);
      }
      messages = messages.slice();
      messages[index] = pending.userMessage;
      queueMicrotask(() => delivery.reconcile(pending));
    }
  }
  const store = useConversationStore.getState();
  const live = store.sessionViews[detail.session_id]?.messages;
  const active = new Set(Object.values(store.runSnapshots)
    .filter((run) => run.session_id === detail.session_id && run.status !== "terminal").map((run) => run.run_id));
  return live && active.size ? retainLiveSegments(messages, live, active) : messages;
}

export function messageHasConversationContent(message: ChatMessage): boolean {
  return Boolean(message.error || message.attachments?.length) || message.blocks.some((block) => {
    if (block.kind === "text" || block.kind === "thinking") return Boolean(block.text.trim());
    return true;
  });
}

function terminalStatusForOutcome(outcome: RunOutcome | null): ChatMessage["status"] {
  if (outcome === "completed") return "complete";
  if (outcome === "failed") return "error";
  return "interrupted";
}

function terminalizeRunMessage(
  message: ChatMessage,
  snapshot: RunSnapshot,
): ChatMessage {
  if (message.role !== "assistant" || message.runId !== snapshot.run_id) return message;
  if (message.segmentClosed) return message;
  const outcome = snapshot.outcome;
  if (message.status !== "streaming") {
    return {
      ...message,
      sourceRunId: snapshot.source_run_id ?? message.sourceRunId,
      rootRunId: snapshot.root_run_id ?? message.rootRunId,
      runOutcome: outcome ?? message.runOutcome,
      runStartedAt: snapshot.started_at ?? message.runStartedAt,
      runFinishedAt: snapshot.finished_at ?? undefined,
      runStatus: undefined,
    };
  }
  const status = terminalStatusForOutcome(outcome);
  return {
    ...message,
    sourceRunId: snapshot.source_run_id ?? message.sourceRunId,
    rootRunId: snapshot.root_run_id ?? message.rootRunId,
    status,
    runOutcome: outcome ?? undefined,
    runStartedAt: snapshot.started_at ?? message.runStartedAt,
    runFinishedAt: snapshot.finished_at ?? undefined,
    createdAt: snapshot.finished_at ?? message.createdAt,
    ...(status === "error" && !message.error
      ? { error: FRIENDLY_FALLBACK, errorCode: snapshot.reason_code || "runtime_error" }
      : {}),
    runStatus: undefined,
  };
}

function terminalizeRunMessages(
  messages: ChatMessage[],
  snapshot: RunSnapshot,
): ChatMessage[] {
  messages = addMissingTerminalSegment(messages, snapshot.run_id, snapshot.outcome);
  return updateRunRows(messages, snapshot.run_id, message => terminalizeRunMessage(message, snapshot));
}

function hasVisibleRunMessage(messages: ChatMessage[], runId: string): boolean {
  return messages.some((message) => (
    message.role === "assistant"
    && message.runId === runId
    && messageHasConversationContent(message)
  ));
}

async function markCompletedRunUnread(snapshot: RunSnapshot): Promise<void> {
  if (snapshot.outcome !== "completed") return;
  const initial = useConversationStore.getState();
  const epoch = runtimeGeneration;
  if (initial.currentSessionId === snapshot.session_id) return;
  let messages = initial.sessionViews[snapshot.session_id]?.messages;
  if (!messages || !hasVisibleRunMessage(messages, snapshot.run_id)) {
    try {
      const detail = await detailReads.read(snapshot.session_id);
      if (epoch !== runtimeGeneration) return;
      messages = projectSessionDetail(detail);
    } catch {
      return;
    }
  }
  const state = useConversationStore.getState();
  const latest = state.runSnapshots[snapshot.run_id];
  if (
    state.currentSessionId === snapshot.session_id
    || epoch !== runtimeGeneration
    || latest?.status !== "terminal"
    || latest.version !== snapshot.version
    || !hasVisibleRunMessage(messages, snapshot.run_id)
  ) return;
  useConversationStore.setState((current) => ({
    unreadRunOutcomeBySession: {
      ...current.unreadRunOutcomeBySession,
      [snapshot.session_id]: "completed",
    },
  }));
}

function dropOptimisticRun(runId: string): void {
  // A stream ending without a readable snapshot cannot clear a registered run's stop phase.
  if (useConversationStore.getState().runSnapshots[runId]?.version) return;
  cancellations.forget(runId);
  useConversationStore.setState((state) => {
    if (state.runSnapshots[runId]?.version !== 0) return state;
    const runSnapshots = { ...state.runSnapshots };
    const stopRequestsByRun = { ...state.stopRequestsByRun };
    delete runSnapshots[runId];
    delete stopRequestsByRun[runId];
    return {
      runSnapshots,
      stopRequestsByRun,
      runFence: pruneSnapshotFence(state.runFence, new Set(Object.keys(runSnapshots))),
    };
  });
}

function updateSessionMessages(sessionId: string, update: (messages: ChatMessage[]) => ChatMessage[], createdAt?: string) {
  useConversationStore.setState((state) => {
    // An HTTP receipt can beat both push and the first history page during restore.
    const view = state.sessionViews[sessionId] ?? (state.currentSessionId === sessionId ? currentViewSnapshot(state) : undefined);
    if (!view || (createdAt && view.createdAt && view.createdAt !== createdAt)) return state;
    const messages = update(view.messages);
    return { sessionViews: { ...state.sessionViews, [sessionId]: { ...view, messages, createdAt: createdAt ?? view.createdAt } },
      ...(state.currentSessionId === sessionId ? { messages } : {}) };
  });
}

const webRunObserver = createWebRunObserver({
  runtimeId: () => useConversationStore.getState().runtimeInstanceId,
  events: (sessionId, runId, events) => useConversationStore.getState().applyRunEvents(sessionId, runId, events),
  snapshot: (run) => useConversationStore.getState().applyRunSnapshot(run),
  gap: async (id) => { await useConversationStore.getState().refreshCurrentSession(id, true); },
});

export function observeWebChatRun(run: RunSnapshot): boolean {
  if (isTauri() || run.origin !== "human_input" || run.status === "terminal") return false;
  webRunObserver.start(run.session_id, run.run_id);
  return true;
}

export function stopWebChatObservation(): void {
  webRunObserver.clear();
}

function withReceivedInput(messages: ChatMessage[], user: ChatMessage, receipt: InputReceipt, applied = false) {
  const row = messages.find((m) => m.id === receipt.messageId) ?? user;
  return placeReceivedMessage(messages, { ...row, inputDelivery: undefined, submissionRunId: undefined,
    inputStatus: applied ? "applied" : row.inputStatus ?? "received", previousEventId: receipt.previousEventId, runId: receipt.ownerRunId });
}

function selectedCreation(sessionId: string): string | undefined {
  const target = useStartupChatTargetStore.getState().target;
  if (target.kind === "existing" && target.sessionId === sessionId) return target.createdAt;
  const config = useComposerSessionStore.getState().configuration;
  return config?.session_id === sessionId && config.supports_ordinary_input_target ? config.created_at : undefined;
}

function matchesSelection(entry: PendingInput): boolean {
  const { threadId, inputTarget } = entry.input;
  const original = inputTarget?.kind === "existing" ? inputTarget.createdAt : entry.creation?.createdAt;
  const selected = selectedCreation(threadId);
  const cached = useConversationStore.getState().sessionViews[threadId]?.createdAt;
  return !original || ((!selected || selected === original) && (!cached || cached === original));
}

function acceptInput(pending: PendingInput, receipt: InputReceipt) {
  useDraftStore.getState().finishSubmission(receipt.messageId, false);
  if (!matchesSelection(pending)) {
    pending.onDelivery?.("received", undefined, receipt);
    return;
  }
  if (pending.credential && !runCredentials.has(receipt.ownerRunId)) runCredentials.set(receipt.ownerRunId, pending.credential);
  if (pending.input.runId !== receipt.ownerRunId) dropOptimisticRun(pending.input.runId);
  const adopted = pending.adoption?.epoch === runtimeGeneration && pending.adoption.runId === receipt.ownerRunId;
  updateSessionMessages(receipt.sessionId, (messages) => withReceivedInput(messages, pending.userMessage, receipt, adopted),
    receipt.sessionCreatedAt);
  detailReads.invalidate(receipt.sessionId);
  pending.onDelivery?.("received", undefined, receipt);
  if (pending.origin === "ordinary" && receipt.sessionCreatedAt && useConversationStore.getState().currentSessionId === receipt.sessionId
      && pending.input.inputTarget?.kind === "new") {
    selectStartupChatTarget({ kind: "existing", sessionId: receipt.sessionId, createdAt: receipt.sessionCreatedAt });
    rememberLastChatSession(receipt.sessionId);
  }
  const run = useConversationStore.getState().runSnapshots[receipt.ownerRunId];
  if (run?.status === "terminal") {
    settleRunCredential(run);
    refreshUnprocessedInputs(run);
    return;
  }
  if (!isTauri()) webRunObserver.start(receipt.sessionId, receipt.ownerRunId);
  else if (!useConversationStore.getState().runSnapshots[receipt.ownerRunId]?.version) {
    const epoch = runtimeGeneration;
    void runsApi.get(receipt.ownerRunId).then((run) => {
      if (epoch === runtimeGeneration && run.session_id === receipt.sessionId && run.run_id === receipt.ownerRunId) {
        useConversationStore.getState().applyRunSnapshot(run);
      }
    }).catch(() => { /* Push calibration recovers a missing initial snapshot. */ });
  }
}

function settleRunCredential(run: RunSnapshot) {
  const credential = runCredentials.get(run.run_id);
  if (credential && run.reason_code === "auth_failed") {
    void useRuntimeCredentialStore.getState().reportAuthFailure(credential.group, credential.revision).catch(() => undefined);
  }
  runCredentials.delete(run.run_id);
}

function refreshUnprocessedInputs(run: RunSnapshot) {
  const state = useConversationStore.getState();
  if (state.currentSessionId === run.session_id && state.messages.some((m) =>
    m.role === "user" && m.runId === run.run_id && (m.inputStatus === "received" || run.outcome === "failed"))) {
    void state.refreshCurrentSession(run.session_id, true);
  }
}

const delivery = createChatInputDelivery({
  matchesSelection,
  epoch: () => runtimeGeneration,
  canSubmit: (entry) => {
    const { threadId, runId } = entry.input;
    const state = useConversationStore.getState();
    return !inputConflict(state, threadId, entry.input.inputTarget)
      && !cancellations.has(runId) && state.runSnapshots[runId]?.outcome !== "cancelled";
  },
  received: acceptInput,
  changed: (entry) => {
    const { threadId, messageId, runId } = entry.input;
    if (matchesSelection(entry)) {
      updateSessionMessages(threadId, (rows) => rows.map((m) => m.id === messageId ? entry.userMessage : m));
    }
    if (entry.userMessage.inputDelivery !== "submitting") dropOptimisticRun(runId);
  },
});
const pendingInputs = delivery.pending;

export function hasPendingChatInputs(): boolean {
  return pendingInputs.size > 0;
}

function submitPreparedInput(
  input: ChatInput, userMessage: ChatMessage, onDelivery?: PendingInput["onDelivery"],
): Promise<SendOutcome> {
  const group = runtimeCredentialGroupForModel(input.modelConfig.model);
  const revision = group && useRuntimeCredentialStore.getState().groups.find((item) => item.group === group)?.credentialRevision;
  const state = useConversationStore.getState();
  const active = sessionActiveRun(state, input.threadId);
  if (!onDelivery) detailReads.invalidate(input.threadId);
  return delivery.submit({
    input, userMessage, onDelivery, origin: onDelivery ? "startup" : "ordinary",
    // An explicit successor submitted after Stop has its own intent.
    activeAtClick: active && !state.stopRequestsByRun[active.run_id] ? active.run_id : undefined,
    ...(group && revision ? { credential: { group, revision } } : {}),
  });
}

export function submitStartupText(input: TargetedChatInput,
  onDelivery: NonNullable<PendingInput["onDelivery"]>) {
  const user = userMessage(input.text, new Date().toISOString(), [], input.messageId);
  return submitPreparedInput(input, { ...user, inputDelivery: "submitting", submissionRunId: input.runId }, onDelivery);
}

export function releaseRejectedStartupInput(messageId: string) {
  const pending = pendingInputs.get(messageId);
  if (pending?.origin === "startup" && pending.userMessage.inputDelivery === "rejected") pendingInputs.delete(messageId);
}

const cancellations = createRunCancellation({
  cancel: (sessionId, runId, runtimeId) => runtimeId
    ? runsApi.cancel(sessionId, runId, runtimeId) : runsApi.cancel(sessionId, runId),
  lookup: (runId) => runsApi.get(runId),
  snapshot: (snapshot) => useConversationStore.getState().applyRunSnapshot(snapshot),
  accepted: (sessionId, runId) => {
    const transport = activeTransports.get(runId);
    if (transport?.sessionId === sessionId) transport.controller.abort();
  },
  changed: (stopRequestsByRun) => {
    for (const entry of pendingInputs.values()) {
      if (stopRequestsByRun[entry.input.runId]
          || (entry.activeAtClick && stopRequestsByRun[entry.activeAtClick])) entry.stopped = true;
    }
    useConversationStore.setState({ stopRequestsByRun });
  },
  runtimeMismatch: () => { void useConversationStore.getState().calibrateRuns(); },
});

/** Reset module-owned async coordinators as well as Zustand state between isolated tests. */
export function resetConversationCoordinatorsForTests(): void {
  runCalibrationSeq += 1;
  runEventQueue.clear();
  selectStartupChatTarget({ kind: "unresolved" });
  resetComposerSession();
  detailReads.reset(); historyPages.clear(); olderReads.clear(); appliedDetails = new WeakSet(); cancellations.reset(); delivery.clear();
  runCredentials.clear(); webRunObserver.clear(); activeTransports.clear(); runtimeGeneration += 1;
}

function hasErrorMessage(messages: ChatMessage[], error: string): boolean {
  return messages.some((message) => message.status === "error" && message.error === error);
}

function rememberLastChatSession(sessionId: string | null): void {
  const target = useStartupChatTargetStore.getState().target;
  const write = target.kind === "existing" && target.sessionId === sessionId
    ? setLastChatSessionId(sessionId, target.createdAt) : setLastChatSessionId(sessionId);
  void write.catch(() => {
    // UI 恢复状态写入失败不影响当前对话；后续有统一 telemetry 再上报。
  });
}

function acceptComposerIdentity(config: SessionComposerState): boolean {
  const target = useStartupChatTargetStore.getState().target;
  if (target.kind === "existing" && target.sessionId === config.session_id
    && target.createdAt !== config.created_at) return false;
  if (config.created_at && config.supports_input_target && config.navigation_visible && !config.read_only
    && (target.kind !== "existing" || target.sessionId !== config.session_id)) {
    selectStartupChatTarget({ kind: "existing", sessionId: config.session_id, createdAt: config.created_at });
    rememberLastChatSession(config.session_id);
  }
  return true;
}

function applyStreamEvents(message: ChatMessage, events: Parameters<typeof applyAguiEvent>[1][]) {
  return events.reduce((next, event) => applyAguiEvent(next, event), message);
}

function sessionViewKey(sessionId: string | null): string {
  return sessionId ?? HOME_VIEW_KEY;
}

function currentViewSnapshot(state: ConversationState): SessionConversationView {
  return {
    createdAt: state.sessionViews[sessionViewKey(state.currentSessionId)]?.createdAt,
    messages: state.messages,
    currentModel: state.currentModel,
    currentReasoningPreset: state.currentReasoningPreset,
    approvalMode: state.approvalMode,
    approvalModeVersion: state.approvalModeVersion,
    historyLoading: state.historyLoading,
    historyLoadSeq: state.historyLoadSeq,
    syncRefreshSeq: state.syncRefreshSeq,
    revision: state.sessionViews[sessionViewKey(state.currentSessionId)]?.revision ?? 0,
  };
}

function emptyView(): SessionConversationView {
  return {
    messages: [],
    currentModel: null,
    currentReasoningPreset: null,
    approvalMode: "per_request",
    approvalModeVersion: 0,
    historyLoading: false,
    historyLoadSeq: 0,
    syncRefreshSeq: 0,
    revision: 0,
  };
}

function newConversationDraftView(): SessionConversationView {
  const runtimeConfig = resolveDefaultConversationRuntimeConfig();
  return {
    ...emptyView(),
    approvalMode: "auto_review",
    currentModel: runtimeConfig.model,
    // 首帧时 catalog 可能尚未加载；null 表示草稿仍在等待权威默认 preset。
    currentReasoningPreset: modelOption(runtimeConfig.model)
      ? runtimeConfig.reasoningPreset
      : null,
  };
}

function viewFields(view: SessionConversationView) {
  return {
    messages: view.messages,
    currentModel: view.currentModel,
    currentReasoningPreset: view.currentReasoningPreset,
    approvalMode: view.approvalMode,
    approvalModeVersion: view.approvalModeVersion,
    historyLoading: view.historyLoading,
    historyLoadSeq: view.historyLoadSeq,
    syncRefreshSeq: view.syncRefreshSeq,
  };
}

const initialHomeView = newConversationDraftView();

/** Approval versions are independent from session content revisions. */
function approvalModeFields(
  state: ConversationState,
  sessionId: string,
  incoming: Partial<SessionApprovalModeState>,
): Pick<SessionConversationView, "approvalMode" | "approvalModeVersion"> {
  let known = state.currentSessionId === sessionId
    ? { approvalMode: state.approvalMode, approvalModeVersion: state.approvalModeVersion }
    : undefined;
  const cached = state.sessionViews[sessionId];
  if (cached && (!known || cached.approvalModeVersion > known.approvalModeVersion)) {
    known = { approvalMode: cached.approvalMode, approvalModeVersion: cached.approvalModeVersion };
  }
  if (
    incoming.approval_mode !== undefined
    && incoming.approval_mode_version !== undefined
    && (!known || incoming.approval_mode_version > known.approvalModeVersion)
  ) {
    return {
      approvalMode: incoming.approval_mode,
      approvalModeVersion: incoming.approval_mode_version,
    };
  }
  return known ?? { approvalMode: "per_request", approvalModeVersion: 0 };
}

const approvalModeRefresher = createApprovalModeRefresher({
  current: () => ({ sessionId: useConversationStore.getState().currentSessionId, openToken: openSessionToken }),
  load: (sessionId) => sessionsApi.getApprovalMode(sessionId),
  apply: (state) => useConversationStore.getState().applyApprovalModeState(state),
});

export const useConversationStore = create<ConversationState>((set, get) => ({
  readOnlySessionIds: {},
  currentSessionId: null,
  currentModel: initialHomeView.currentModel,
  currentReasoningPreset: initialHomeView.currentReasoningPreset,
  approvalMode: initialHomeView.approvalMode,
  approvalModeVersion: 0,
  approvalModeChanging: false,
  modelSwitching: false,
  modelSwitchTarget: null,
  editingMessage: null,
  pendingEditRuns: {},
  messages: [],
  historyLoading: false,
  historyLoadSeq: 0,
  syncRefreshSeq: 0,
  sessionViews: { [HOME_VIEW_KEY]: initialHomeView },
  runSnapshots: {},
  runtimeInstanceId: null,
  runCalibrationPhase: "calibrating",
  runFence: emptySnapshotFence(),
  viewAccessedAt: {},
  stopRequestsByRun: {},
  unreadRunOutcomeBySession: {},
  detachedSessionId: null,
  searchTarget: null,

  newSession() {
    selectStartupChatTarget({ kind: "new" });
    resetComposerSession();
    get().cancelEditing();
    openSessionToken += 1;
    detailReads.invalidateLifecycle();
    detailRefreshSeq += 1;
    modelMutationSeq += 1;
    approvalModeMutationSeq += 1;
    searchNavigationToken += 1;
    rememberLastChatSession(null);
    set((state) => {
      const previousKey = sessionViewKey(state.currentSessionId);
      const home = state.currentSessionId === null
        ? currentViewSnapshot(state)
        : state.sessionViews[HOME_VIEW_KEY] ?? newConversationDraftView();
      return {
        ...viewFields(home),
        currentSessionId: null,
        modelSwitching: false,
        modelSwitchTarget: null,
        approvalModeChanging: false,
        editingMessage: null,
        detachedSessionId: null,
        searchTarget: null,
        sessionViews: {
          ...state.sessionViews,
          [previousKey]: currentViewSnapshot(state),
          [HOME_VIEW_KEY]: home,
        },
        viewAccessedAt: { ...state.viewAccessedAt, [HOME_VIEW_KEY]: Date.now() },
      };
    });
    get().resolveNewConversationDraftRuntimeConfig();
    get().pruneCaches();
    recordStartupMilestone("restore-ready");
  },

  resolveNewConversationDraftRuntimeConfig() {
    set((state) => {
      if (
        state.currentSessionId !== null
        || state.currentModel === null
        || state.currentReasoningPreset !== null
        || modelOption(state.currentModel) === null
      ) {
        return state;
      }
      const runtimeConfig = defaultModelRuntimeConfig(state.currentModel);
      const home = {
        ...currentViewSnapshot(state),
        currentReasoningPreset: runtimeConfig.reasoningPreset,
      };
      return {
        currentReasoningPreset: runtimeConfig.reasoningPreset,
        sessionViews: { ...state.sessionViews, [HOME_VIEW_KEY]: home },
      };
    });
  },

  async openSession(sessionId, options) {
    if (!options?.searchTarget) searchNavigationToken += 1;
    get().cancelEditing();
    const failureMode = options?.failureMode ?? "message";
    const remember = options?.remember ?? true;
    const detached = options?.detached ?? false;
    const previousSessionId = get().currentSessionId;
    const previousDetachedSessionId = get().detachedSessionId;
    const previousSelection = useStartupChatTargetStore.getState();
    const token = openSessionToken + 1;
    openSessionToken = token;
    const epoch = runtimeGeneration;
    let verified = options?.verifiedComposer;
    if (options?.expectedCreatedAt) {
      try {
        verified ??= await sessionsApi.composer(sessionId);
      } catch { return false; }
      if (openSessionToken !== token || epoch !== runtimeGeneration || verified.session_id !== sessionId || verified.read_only || !verified.navigation_visible
          || verified.created_at !== options.expectedCreatedAt || !verified.supports_input_target) return false;
    }
    const first = options?.firstInput;
    if (first && (!options?.expectedCreatedAt || first.receipt.sessionCreatedAt !== options.expectedCreatedAt
      || first.receipt.sessionId !== sessionId || first.receipt.messageId !== first.message.id
      || first.message.role !== "user" || first.receipt.accepted !== true)) return false;
    selectStartupChatTarget({ kind: "unresolved" });
    detailReads.invalidateLifecycle();
    detailRefreshSeq += 1;
    modelMutationSeq += 1;
    approvalModeMutationSeq += 1;
    if (remember) rememberLastChatSession(sessionId);
    const known = get().sessionViews[sessionId];
    const createdAt = verified?.created_at ?? options?.expectedCreatedAt;
    const replaced = Boolean(known?.createdAt && createdAt && known.createdAt !== createdAt);
    if (replaced) historyPages.discard(sessionId);
    const previousView = replaced ? undefined : known;
    const cached = first ? {
      ...(previousView ?? emptyView()), createdAt, historyLoading: false,
      messages: withReceivedInput(previousView?.messages ?? [], first.message, first.receipt),
    } : previousView;
    const cachedAnchor = cached && !cached.historyLoading && options?.searchTarget
      && findMessageAnchorIndex(cached.messages, options.searchTarget.anchorEventUuid) >= 0;
    const activeRun = sessionActiveRun(get(), sessionId);
    const hasLocalInput = [...pendingInputs.values()].some((p) => p.input.threadId === sessionId);
    set((state) => ({
      ...viewFields(
        cached
          ? cached
          : { ...emptyView(), historyLoading: true },
      ),
      currentSessionId: sessionId,
      historyLoading: Boolean(!first && !(cached && (activeRun || hasLocalInput)) && !cachedAnchor),
      modelSwitching: false,
      modelSwitchTarget: null,
      approvalModeChanging: false,
      editingMessage: null,
      detachedSessionId: detached ? sessionId : null,
      searchTarget: options?.searchTarget ?? null,
      sessionViews: {
        ...state.sessionViews,
        [sessionViewKey(state.currentSessionId)]: currentViewSnapshot(state),
        ...(first && cached ? { [sessionId]: cached }
          : createdAt ? { [sessionId]: { ...(previousView ?? emptyView()), createdAt } } : {}),
      },
      viewAccessedAt: { ...state.viewAccessedAt, [sessionId]: Date.now() },
    }));
    // Only explicitly opening an existing session triggers this read. Sending a
    // first message selects an optimistic ID before the backend creates it.
    void get().refreshApprovalMode(sessionId);
    // Once the receipt and composer agree on the creation identity we already
    // have a usable view. Read back missed events without blocking interjections
    // or replacing live rows with a history error on transient read failure.
    if (first) void get().refreshCurrentSession(sessionId, true, verified);
    else get().refreshComposer(verified);
    if (first || (cached && (activeRun || hasLocalInput)) || cachedAnchor) {
      get().markSessionViewed(sessionId);
      get().pruneCaches();
      recordStartupMilestone("restore-ready");
      return true;
    }
    try {
      const detail = await detailReads.read(sessionId);
      if (detail.session_id !== sessionId) throw new Error("Session detail identity mismatch");
      if (token !== openSessionToken || get().currentSessionId !== sessionId || epoch !== runtimeGeneration) return false;
      set((state) => ({
        readOnlySessionIds: { ...state.readOnlySessionIds, [sessionId]: detail.read_only === true },
        ...(detail.read_only && state.currentSessionId === sessionId ? { detachedSessionId: sessionId } : {}),
      }));
      if (token !== openSessionToken || get().currentSessionId !== sessionId || epoch !== runtimeGeneration) return false;
      if ((get().sessionViews[sessionId]?.revision ?? 0) > (detail.revision ?? 0)) {
        set((state) => {
          if (token !== openSessionToken || state.currentSessionId !== sessionId
            || epoch !== runtimeGeneration) return state;
          const newer = state.sessionViews[sessionId];
          if (!newer) return state;
          const view = { ...newer, historyLoading: false, historyLoadSeq: state.historyLoadSeq + 1 };
          return { ...viewFields(view), sessionViews: { ...state.sessionViews, [sessionId]: view } };
        });
        if (token !== openSessionToken || get().currentSessionId !== sessionId
          || epoch !== runtimeGeneration) return false;
        get().markSessionViewed(sessionId);
        get().pruneCaches();
        recordStartupMilestone("restore-ready");
        return true;
      }
      appliedDetails.add(detail);
      set((s) => {
        const view = {
          createdAt: s.sessionViews[sessionId]?.createdAt,
          messages: projectSessionDetail(detail),
          currentModel: detail.model ?? s.currentModel,
          currentReasoningPreset: detail.model
            ? detail.reasoningPreset ?? defaultModelRuntimeConfig(detail.model).reasoningPreset
            : s.currentReasoningPreset,
          ...approvalModeFields(s, sessionId, detail),
          historyLoading: false,
          historyLoadSeq: s.historyLoadSeq + 1,
          syncRefreshSeq: s.syncRefreshSeq,
          revision: detail.revision ?? 0,
        };
        return {
          ...viewFields(view),
          sessionViews: { ...s.sessionViews, [sessionId]: view },
        };
      });
      get().markSessionViewed(sessionId);
      get().pruneCaches();
      recordStartupMilestone("restore-ready");
      return true;
    } catch {
      if (token !== openSessionToken || get().currentSessionId !== sessionId || epoch !== runtimeGeneration) return false;
      if (failureMode === "home") {
        selectStartupChatTarget({ kind: "unresolved" });
        set((s) => {
          const home = s.sessionViews[HOME_VIEW_KEY] ?? newConversationDraftView();
          return {
            ...viewFields(home),
            currentSessionId: null,
            modelSwitching: false,
            modelSwitchTarget: null,
            approvalModeChanging: false,
            editingMessage: null,
            detachedSessionId: null,
            searchTarget: null,
            historyLoadSeq: s.historyLoadSeq + 1,
          };
        });
        get().resolveNewConversationDraftRuntimeConfig();
        return false;
      }
      if (failureMode === "previous") {
        useStartupChatTargetStore.setState(previousSelection);
        if (remember) rememberLastChatSession(previousSessionId);
        set((s) => {
          const previous = s.sessionViews[sessionViewKey(previousSessionId)] ?? emptyView();
          return {
            ...viewFields(previous),
            currentSessionId: previousSessionId,
            detachedSessionId: previousDetachedSessionId,
            searchTarget: null,
            modelSwitching: false,
            modelSwitchTarget: null,
            approvalModeChanging: false,
            editingMessage: null,
            historyLoadSeq: s.historyLoadSeq + 1,
          };
        });
        if (previousSessionId && !previousSelection.restoringSessionId) get().refreshComposer();
        return false;
      }
      set((s) => ({
        historyLoading: false,
        historyLoadSeq: s.historyLoadSeq + 1,
        messages: [
          {
            id: newId(),
            role: "assistant",
            createdAt: new Date().toISOString(),
            blocks: [],
            status: "error",
            error: "这段对话我一时没翻出来，待会儿再试试？",
          },
        ],
      }));
      return false;
    }
  },

  async openMessage(sessionId, anchorEventUuid, options) {
    const token = ++searchNavigationToken;
    const epoch = runtimeGeneration;
    const target: SearchNavigationTarget = {
      token, sessionId, anchorEventUuid, query: options?.query ?? "", occurrence: options?.occurrence, loading: true,
    };
    const isCurrent = get().currentSessionId === sessionId;
    if (isCurrent && !get().historyLoading) {
      if (options?.occurrence === undefined) get().cancelEditing();
      set({ searchTarget: target,
        detachedSessionId: (options?.detached ?? get().detachedSessionId === sessionId) ? sessionId : null });
    } else {
      const opened = await get().openSession(sessionId, {
        ...options, failureMode: "previous", searchTarget: target,
      });
      if (!opened) return false;
    }
    const isCurrentTarget = () => token === searchNavigationToken
      && epoch === runtimeGeneration && get().currentSessionId === sessionId;
    const waitsForHistory = (state: ConversationState) =>
      state.runCalibrationPhase === "calibrating" || (target.occurrence !== undefined
        && state.runCalibrationPhase === "ready" && isSessionBusy(state, sessionId));
    try {
      // Preserve contiguous complete turns and stop as soon as the anchor is found.
      const visited = new Set<string>();
      while (isCurrentTarget() && findMessageAnchorIndex(get().messages, anchorEventUuid) < 0) {
        // Session reattachment can still be calibrating after its latest page
        // arrives. Keep navigation pending until run ownership is known.
        if (waitsForHistory(get())) {
          await new Promise<void>((resolve) => {
            const stop = useConversationStore.subscribe((state) => {
              if (isCurrentTarget() && waitsForHistory(state)) return;
              stop();
              resolve();
            });
          });
        }
        if (!isCurrentTarget()) break;
        const cursor = historyPages.get(sessionId)?.history_cursor;
        if (!cursor || visited.has(cursor)) break;
        if (!await get().loadOlderHistory()) {
          // Calibration may also begin while this page is in flight. The
          // busy guard withheld it; retry after calibration, without dropping it.
          if (isCurrentTarget() && waitsForHistory(get())) continue;
          break;
        }
        visited.add(cursor);
      }
      if (!isCurrentTarget()) return false;
      // The renderer reports a missing/deleted anchor using its existing feedback.
      set({ searchTarget: { ...target, loading: false } });
      return true;
    } finally {
      if (!isCurrentTarget()) get().clearSearchTarget(token);
    }
  },

  async openSearchResult(result, query) {
    const isCurrentSession = get().currentSessionId === result.session_id;

    if (result.kind === "title") {
      searchNavigationToken += 1;
      if (isCurrentSession) {
        set({
          detachedSessionId: result.archived ? result.session_id : null,
          searchTarget: null,
        });
        if (!result.archived) rememberLastChatSession(result.session_id);
        return true;
      }
      return get().openSession(result.session_id, {
        detached: result.archived,
        failureMode: "previous",
        remember: !result.archived,
      });
    }

    return get().openMessage(result.session_id, result.anchor_event_uuid, {
      query, detached: result.archived, remember: !result.archived,
    });
  },

  clearSearchTarget(token) {
    set((state) => (state.searchTarget?.token === token ? { searchTarget: null } : state));
  },
  cancelConversationFind() {
    if (get().searchTarget?.occurrence === undefined) return;
    searchNavigationToken += 1;
    set({ searchTarget: null });
  },

  refreshComposer(verified) {
    const sessionId = get().currentSessionId;
    if (!sessionId || useStartupChatTargetStore.getState().restoringSessionId === sessionId) return;
    const epoch = runtimeGeneration;
    const configMutation = modelMutationSeq;
    openComposerSession(sessionId, (config) => {
      if (get().currentSessionId !== sessionId || epoch !== runtimeGeneration) return;
      const original = get().sessionViews[sessionId]?.createdAt;
      if (!acceptComposerIdentity(config)) {
        detailRefreshSeq += 1;
        throw { status: 409, code: "target_changed", friendly: "原会话已变更，请重新选择会话。" };
      }
      const replaced = Boolean(original && config.created_at && original !== config.created_at);
      if (replaced) {
        historyPages.discard(sessionId);
        detailReads.invalidate(sessionId);
      }
      set((state) => {
        const configFields = configMutation === modelMutationSeq
          ? { currentModel: config.model, currentReasoningPreset: config.reasoningPreset }
          : {};
        const fields = replaced
          ? { ...configFields, messages: [], approvalMode: config.approval_mode, approvalModeVersion: config.approval_mode_version }
          : { ...configFields, ...approvalModeFields(state, sessionId, config) };
        return { ...fields,
          readOnlySessionIds: { ...state.readOnlySessionIds, [sessionId]: config.read_only },
          sessionViews: { ...state.sessionViews,
            [sessionId]: { ...(replaced ? emptyView() : state.sessionViews[sessionId] ?? emptyView()),
              ...fields, createdAt: config.created_at ?? original } },
        };
      });
      if (replaced) void get().refreshCurrentSession(sessionId, true, config);
    }, verified);
  },

  async refreshCurrentSession(sessionId, recoverActive = false, verified) {
    if (useStartupChatTargetStore.getState().restoringSessionId === sessionId) return "stale";
    const seq = detailRefreshSeq + 1;
    detailRefreshSeq = seq;
    const openToken = openSessionToken;
    const epoch = runtimeGeneration;
    if (get().currentSessionId !== sessionId || (!recoverActive && isSessionBusy(get(), sessionId))) return "stale";
    // External configuration changes/reconnects refresh their own lightweight
    // owner immediately, even if the display request below stalls or fails.
    get().refreshComposer(verified);
    try {
      const detail = await detailReads.read(sessionId);
      if (
        seq !== detailRefreshSeq ||
        openToken !== openSessionToken ||
        epoch !== runtimeGeneration ||
        get().currentSessionId !== sessionId ||
        (!recoverActive && isSessionBusy(get(), sessionId))
      ) {
        return "stale";
      }
      const revision = detail.revision ?? 0;
      if ((get().sessionViews[sessionId]?.revision ?? 0) > revision) return "stale";
      if (appliedDetails.has(detail)) return "stale";
      appliedDetails.add(detail);
      set((state) => {
        const view: SessionConversationView = {
          createdAt: state.sessionViews[sessionId]?.createdAt,
          messages: projectSessionDetail(detail),
          currentModel: detail.model ?? state.currentModel,
          currentReasoningPreset: detail.model
            ? detail.reasoningPreset ?? defaultModelRuntimeConfig(detail.model).reasoningPreset
            : state.currentReasoningPreset,
          ...approvalModeFields(state, sessionId, detail),
          historyLoading: false,
          historyLoadSeq: state.historyLoadSeq,
          syncRefreshSeq: state.syncRefreshSeq + 1,
          revision,
        };
        return {
          ...viewFields(view),
          sessionViews: { ...state.sessionViews, [sessionId]: view },
        };
      });
      return "applied";
    } catch {
      return seq === detailRefreshSeq && epoch === runtimeGeneration ? "failed" : "stale";
    }
  },

  invalidateBackgroundRefreshes() {
    runCalibrationSeq += 1;
    detailRefreshSeq += 1;
    detailReads.invalidateLifecycle();
    approvalModeRefresher.invalidate();
  },

  invalidateSessionDetail(sessionId) {
    detailReads.invalidate(sessionId);
  },

  observeRuntimeIdentity(runtimeId) {
    const previous = get().runtimeInstanceId;
    if (previous === runtimeId) return;
    if (previous !== null) {
      runtimeGeneration += 1;
      // A service replacement (unlike a quick view switch) owns independent reads.
      detailReads.reset();
      approvalModeRefresher.invalidate();
      modelMutationSeq += 1;
      approvalModeMutationSeq += 1;
      runEventQueue.clear();
      webRunObserver.clear();
      for (const { controller } of activeTransports.values()) controller.abort();
      activeTransports.clear();
      historyPages.clear();
      olderReads.clear();
      appliedDetails = new WeakSet();
    }
    cancellations.setRuntime(runtimeId);
    set((state) => ({
      runtimeInstanceId: runtimeId,
      ...(previous !== null ? {
        modelSwitching: false, modelSwitchTarget: null, approvalModeChanging: false, pendingEditRuns: {},
        ...(state.currentSessionId ? { approvalModeVersion: -1 } : {}),
        sessionViews: Object.fromEntries(
          Object.entries(state.sessionViews).map(([id, view]) => [id, {
            ...view, revision: 0, approvalModeVersion: id === HOME_VIEW_KEY ? view.approvalModeVersion : -1,
          }]),
        ),
      } : {}),
      runSnapshots: Object.fromEntries(Object.entries(state.runSnapshots).filter(([, run]) =>
        (!run.runtime_instance_id && previous === null) || run.runtime_instance_id === runtimeId)),
    }));
    if (previous !== null) get().refreshComposer();
  },

  applyApprovalModeState(state) {
    set((current) => {
      const sessionId = state.session_id;
      const existing = current.sessionViews[sessionId];
      const fields = approvalModeFields(current, sessionId, state);
      const nextView = existing
        ? {
            ...existing,
            ...fields,
          }
        : existing;
      return {
        sessionViews: nextView
          ? { ...current.sessionViews, [sessionId]: nextView }
          : current.sessionViews,
        ...(current.currentSessionId === sessionId
          ? {
              ...fields,
            }
          : {}),
      };
    });
  },

  refreshApprovalMode(sessionId, options) {
    return approvalModeRefresher.refresh(sessionId, options);
  },

  applyRunEvents(sessionId, runId, events) {
    if (events.length === 0) return;
    const owner = get().runSnapshots[runId];
    if (owner && owner.session_id !== sessionId) return;
    events = events.filter((event) => !event.run_id || event.run_id === runId);
    if (!events.length) return;
    detailReads.invalidate(sessionId);
    events = events.filter((event) => delivery.observeEvent(sessionId, runId, event));
    if (!events.length) return;
    set((state) => {
      const knownRun = state.runSnapshots[runId];
      if (knownRun && knownRun.session_id !== sessionId) return state;
      if (knownRun?.status === "terminal") return state;
      const activeRun = sessionActiveRun(state, sessionId);
      if (!knownRun && activeRun && activeRun.run_id !== runId
        && !events.some((e) => e.type === "input_received" || typeof e.assistant_segment_id === "string")) return state;

      const isCurrent = state.currentSessionId === sessionId;
      const existingView = state.sessionViews[sessionId];
      const view = existingView ?? (isCurrent ? currentViewSnapshot(state) : undefined);
      if (!view) return state;

      const messages = events.reduce(
        (rows, event) => applyTimelineEvent(rows, runId, withObservedPushTerminalTimestamp(event)),
        view.messages,
      );
      const nextView: SessionConversationView = { ...view, messages };

      return {
        sessionViews: { ...state.sessionViews, [sessionId]: nextView },
        ...(isCurrent ? { messages } : {}),
      };
    });
  },

  applyRunSnapshot(snapshot) {
    if (snapshot.runtime_instance_id && !get().runtimeInstanceId) {
      get().observeRuntimeIdentity(snapshot.runtime_instance_id);
    }
    if (snapshot.status === "terminal") {
      const { runtimeInstanceId, runSnapshots } = get();
      const previous = runSnapshots[snapshot.run_id];
      if (runtimeInstanceId && snapshot.runtime_instance_id && snapshot.runtime_instance_id !== runtimeInstanceId) return;
      if (previous && (previous.session_id !== snapshot.session_id || previous.version >= snapshot.version
        || previous.status === "terminal")) return;
      // A REST confirmation can arrive before the push batch's render timer.
      runEventQueue.finish(snapshot.session_id, snapshot.run_id);
    }
    let accepted = false;
    set((state) => {
      const previous = state.runSnapshots[snapshot.run_id];
      if (previous && previous.session_id !== snapshot.session_id) return state;
      if (state.runtimeInstanceId && snapshot.runtime_instance_id
        && state.runtimeInstanceId !== snapshot.runtime_instance_id) return state;
      if (previous?.status === "terminal") return state;
      if (previous && previous.version >= snapshot.version) return state;
      accepted = true;
      const terminal = snapshot.status === "terminal";
      const stopRequestsByRun = { ...state.stopRequestsByRun };
      if (terminal) delete stopRequestsByRun[snapshot.run_id];
      const view = state.sessionViews[snapshot.session_id];
      const nextView = view
        ? {
            ...view,
            messages: terminal ? terminalizeRunMessages(view.messages, snapshot)
              : snapshot.source_run_id == null && snapshot.root_run_id == null ? view.messages
              : updateRunRows(view.messages, snapshot.run_id, m => {
                  const sourceRunId = snapshot.source_run_id ?? m.sourceRunId;
                  const rootRunId = snapshot.root_run_id ?? m.rootRunId;
                  return sourceRunId === m.sourceRunId && rootRunId === m.rootRunId ? m : { ...m, sourceRunId, rootRunId };
                }),
          }
        : view;
      const isCurrent = state.currentSessionId === snapshot.session_id;
      const unreadRunOutcomeBySession = { ...state.unreadRunOutcomeBySession };
      if (terminal && !isCurrent && snapshot.outcome === "failed") {
        unreadRunOutcomeBySession[snapshot.session_id] = "failed";
      }
      const runSnapshots = { ...state.runSnapshots, [snapshot.run_id]: snapshot };
      const terminalRuns = Object.values(runSnapshots)
        .filter((run) => run.status === "terminal")
        .sort((left, right) =>
          (right.finished_at ?? right.started_at ?? right.created_at).localeCompare(
            left.finished_at ?? left.started_at ?? left.created_at,
          ),
        );
      for (const expired of terminalRuns.slice(MAX_RUN_SNAPSHOTS)) {
        delete runSnapshots[expired.run_id];
      }
      const runFence = pruneSnapshotFence(
        touchSnapshotKey(state.runFence, snapshot.run_id),
        new Set(Object.keys(runSnapshots)),
      );
      return {
        runSnapshots,
        runFence,
        stopRequestsByRun,
        unreadRunOutcomeBySession,
        sessionViews: nextView
          ? { ...state.sessionViews, [snapshot.session_id]: nextView }
          : state.sessionViews,
        ...(isCurrent && nextView ? { messages: nextView.messages } : {}),
      };
    });
    if (!accepted) return;
    if (snapshot.status === "terminal") settleRunCredential(snapshot);
    cancellations.observe(snapshot);
    if (snapshot.status === "terminal") {
      detailReads.invalidate(snapshot.session_id);
      refreshUnprocessedInputs(snapshot);
      activeTransports.delete(snapshot.run_id);
      void markCompletedRunUnread(snapshot);
    }
    get().pruneCaches();
  },

  async calibrateRuns(options) {
    cancellations.restore();
    for (const intent of cancellations.identities()) {
      const existing = get().runSnapshots[intent.runId];
      if (existing) {
        if (existing.status === "terminal") cancellations.observe(existing);
        continue;
      }
      set((state) => ({ runSnapshots: {
        ...state.runSnapshots,
        [intent.runId]: {
          ...optimisticRunSnapshot(intent.runId, intent.sessionId, new Date().toISOString()),
          runtime_instance_id: intent.runtimeId,
        },
      } }));
    }
    const calibrationSeq = runCalibrationSeq + 1;
    runCalibrationSeq = calibrationSeq;
    const requestStartEpoch = get().runFence.mutationEpoch;
    const stopsAtRequest = get().stopRequestsByRun;
    const requestRuntimeGeneration = runtimeGeneration;
    set({ runCalibrationPhase: "calibrating" });
    try {
      const response = await runsApi.list(true);
      if (calibrationSeq !== runCalibrationSeq || requestRuntimeGeneration !== runtimeGeneration) return;
      const incomingRuntimeId = response.runtime?.bridgeInstanceId
        ?? response.runs.find((run) => run.runtime_instance_id)?.runtime_instance_id;
      if (!currentBridgeOwner(incomingRuntimeId, response.runtime?.supervisorGeneration)) {
        throw new Error("stale runtime identity");
      }
      if (response.runs.some((run) => run.runtime_instance_id && run.runtime_instance_id !== incomingRuntimeId)) {
        throw new Error("inconsistent runtime identity");
      }
      if (incomingRuntimeId) get().observeRuntimeIdentity(incomingRuntimeId);
      for (const snapshot of response.runs) get().applyRunSnapshot(snapshot);
      for (const snapshot of response.runs) {
        if (snapshot.session_id === get().currentSessionId) observeWebChatRun(snapshot);
      }
      for (const pending of pendingInputs.values()) {
        if (pending.userMessage.inputDelivery === "unknown"
            || (pending.postEpoch !== undefined && pending.postEpoch !== runtimeGeneration)) {
          delivery.reconcile(pending);
        }
      }
      const returnedRunIds = new Set(response.runs.map((snapshot) => snapshot.run_id));
      const sessionsToRefresh = new Set<string>();
      const expiredFinalizations: string[] = [];
      set((state) => {
        const runSnapshots = { ...state.runSnapshots };
        const stopRequestsByRun = { ...state.stopRequestsByRun };
        for (const [runId, run] of Object.entries(runSnapshots)) {
          if (
            run.status === "terminal"
            // Only a list requested after the 409 can clear an expired read-only marker.
            || (cancellations.has(runId) && stopsAtRequest[runId] !== "finalizing")
            || (run.version === 0 && (activeTransports.has(runId) || [...pendingInputs.values()].some((p) => p.input.runId === runId)))
            || returnedRunIds.has(runId)
            || !canReconcileSnapshotAbsence(state.runFence, runId, requestStartEpoch)
          ) continue;
          delete runSnapshots[runId];
          runEventQueue.discard(runId);
          delete stopRequestsByRun[runId];
          if (stopsAtRequest[runId] === "finalizing") expiredFinalizations.push(runId);
          sessionsToRefresh.add(run.session_id);
        }
        return {
          runSnapshots,
          stopRequestsByRun,
          runCalibrationPhase: "ready",
          runFence: pruneSnapshotFence(state.runFence, new Set(Object.keys(runSnapshots))),
        };
      });
      for (const id of expiredFinalizations) cancellations.forget(id);
      void cancellations.retry();
      const currentSessionId = get().currentSessionId;
      if (currentSessionId && sessionsToRefresh.has(currentSessionId)) {
        void get().refreshCurrentSession(currentSessionId);
      }
    } catch {
      if (calibrationSeq === runCalibrationSeq && requestRuntimeGeneration === runtimeGeneration && !options?.retrying) {
        set({ runCalibrationPhase: "degraded" });
      }
    }
  },

  markSessionViewed(sessionId) {
    set((state) => {
      if (!(sessionId in state.unreadRunOutcomeBySession)) return state;
      const unreadRunOutcomeBySession = { ...state.unreadRunOutcomeBySession };
      delete unreadRunOutcomeBySession[sessionId];
      return { unreadRunOutcomeBySession };
    });
  },

  pruneCaches() {
    set((state) => {
      const draftWorkspaces = useDraftStore.getState().workspaces;
      const protectedKeys = new Set<string>([
        sessionViewKey(state.currentSessionId),
        ...Array.from(pendingInputs.values(), (pending) => pending.input.threadId),
        ...Object.values(state.runSnapshots)
          .filter((run) => run.status !== "terminal")
          .map((run) => run.session_id),
      ]);
      for (const [key, draft] of Object.entries(draftWorkspaces)) {
        if (draft.text || draft.attachments.length > 0 || draft.references.length > 0) {
          protectedKeys.add(key === HOME_DRAFT_KEY ? HOME_VIEW_KEY : key);
        }
      }
      const idleKeys = Object.keys(state.sessionViews)
        .filter((key) => !protectedKeys.has(key))
        .sort(
          (left, right) =>
            (state.viewAccessedAt[right] ?? 0) - (state.viewAccessedAt[left] ?? 0),
        );
      if (idleKeys.length <= MAX_IDLE_SESSION_VIEWS) return state;
      const evicted = new Set(idleKeys.slice(MAX_IDLE_SESSION_VIEWS));
      const sessionViews = Object.fromEntries(
        Object.entries(state.sessionViews).filter(([key]) => !evicted.has(key)),
      );
      historyPages.prune(new Set(Object.keys(sessionViews)));
      const viewAccessedAt = Object.fromEntries(
        Object.entries(state.viewAccessedAt).filter(([key]) => !evicted.has(key)),
      );
      return { sessionViews, viewAccessedAt };
    });
  },

  hasOlderHistory() {
    const id = get().currentSessionId;
    return Boolean(id && historyPages.get(id)?.history_cursor);
  },

  async loadReferenceHistory() {
    // The timeline retries lookup after each complete page, stopping at the source.
    return get().loadOlderHistory();
  },

  async loadOlderHistory() {
    const id = get().currentSessionId;
    if (!id || isSessionBusy(get(), id)) return false;
    const pending = olderReads.get(id);
    if (pending) return pending;
    const previous = historyPages.get(id);
    if (!previous?.history_cursor || previous.history_epoch === undefined) return false;
    const cursor = previous.history_cursor;
    const historyEpoch = previous.history_epoch;
    const epoch = runtimeGeneration;
    const openToken = openSessionToken;
    const read = (async () => {
      try {
        const detail = await sessionsApi.getOlder(id, cursor, historyEpoch);
        if (detail.session_id !== id) return false;
        if (get().currentSessionId !== id || runtimeGeneration !== epoch
          || openSessionToken !== openToken || isSessionBusy(get(), id)) return false;
        if (detail.history_epoch !== historyEpoch || detail.history_cursor === cursor) return false;
        if ((detail.revision ?? 0) !== (previous.revision ?? 0)) {
          await get().refreshCurrentSession(id);
          return false;
        }
        if (historyPages.get(id)?.history_epoch !== historyEpoch) return false;
        const incoming = detail.active_events ?? detail.events ?? [];
        if (detail.history_cursor && !historyPages.hasNew(previous, incoming)) return false;
        const merged = historyPages.accept(detail, true);
        const messages = projectSessionDetail(merged);
        set((state) => ({ messages, sessionViews: { ...state.sessionViews,
          [id]: { ...state.sessionViews[id]!, messages } } }));
        return true;
      } catch {
        // A rewritten cursor must never attach pages from another history epoch.
        return false;
      } finally {
        if (runtimeGeneration === epoch) olderReads.delete(id);
      }
    })();
    olderReads.set(id, read);
    return read;
  },

  async selectModel(modelId) {
    return get().selectRuntimeConfig(defaultModelRuntimeConfig(modelId));
  },

  async selectRuntimeConfig(config) {
    const current = get();
    const workspaceKey = current.editingMessage?.draftKey ?? draftKey(current.currentSessionId);
    const draftConfig = useDraftStore.getState().workspaces[workspaceKey]?.runtimeConfig;
    const effectiveModel = draftConfig?.model ?? current.currentModel;
    const effectiveReasoningPreset = effectiveModel
      ? draftConfig?.reasoningPreset ?? current.currentReasoningPreset
        ?? defaultModelRuntimeConfig(effectiveModel).reasoningPreset
      : null;
    if (
      effectiveModel !== null
      && config.model === effectiveModel
      && config.reasoningPreset === effectiveReasoningPreset
    ) {
      return {
        status: "applied",
        model: effectiveModel,
        reasoningPreset: effectiveReasoningPreset,
      };
    }
    if (
      current.currentSessionId && current.pendingEditRuns[current.currentSessionId]
    ) {
      return {
        status: "failed",
        error: { friendly: "请先结束当前操作，再切换模型。", code: "session_busy" },
      };
    }

    const seq = modelMutationSeq + 1;
    modelMutationSeq = seq;
    detailRefreshSeq += 1;
    const sessionId = current.currentSessionId;
    const deferToNextTurn = isSessionBusy(current, sessionId) || Boolean(draftConfig);
    const openToken = openSessionToken;
    set({ modelSwitching: true, modelSwitchTarget: config.model });
    try {
      const appliedConfig = sessionId && !deferToNextTurn
        ? (await sessionsApi.updateRuntimeConfig(sessionId, config)).runtimeConfig
        : (await modelsApi.validate(config)).runtimeConfig ?? config;
      if (
        seq !== modelMutationSeq ||
        openToken !== openSessionToken ||
        get().currentSessionId !== sessionId
      ) {
        return { status: "stale" };
      }
      if (deferToNextTurn) {
        useDraftStore.getState().setRuntimeConfig(workspaceKey, appliedConfig);
      } else {
        set({
          currentModel: appliedConfig.model,
          currentReasoningPreset: appliedConfig.reasoningPreset,
        });
      }
      if (!deferToNextTurn) get().refreshComposer();
      return { status: "applied", ...appliedConfig };
    } catch (error) {
      if (
        seq !== modelMutationSeq ||
        openToken !== openSessionToken ||
        get().currentSessionId !== sessionId
      ) {
        return { status: "stale" };
      }
      return { status: "failed", error: asFriendlyError(error) };
    } finally {
      if (seq === modelMutationSeq) {
        set({ modelSwitching: false, modelSwitchTarget: null });
      }
    }
  },

  async setApprovalMode(mode, riskAcknowledged) {
    const current = get();
    const sessionId = current.currentSessionId;
    if (!sessionId) {
      if (mode === "session_auto" && !riskAcknowledged) {
        return {
          status: "failed",
          error: {
            friendly: "进入本会话无需授权前必须重新确认风险。",
            code: "approval_risk_acknowledgement_required",
          },
        };
      }
      if (current.approvalMode === mode) {
        return { status: "applied", mode, version: current.approvalModeVersion };
      }
      set({ approvalMode: mode, approvalModeVersion: 0 });
      return { status: "applied", mode, version: 0 };
    }
    if (current.approvalMode === mode) {
      return { status: "applied", mode, version: current.approvalModeVersion };
    }
    const seq = approvalModeMutationSeq + 1;
    approvalModeMutationSeq = seq;
    const openToken = openSessionToken;
    set({ approvalModeChanging: true });
    try {
      const state = await sessionsApi.updateApprovalMode(
        sessionId,
        mode,
        current.approvalModeVersion,
        riskAcknowledged,
      );
      if (
        seq !== approvalModeMutationSeq
        || openToken !== openSessionToken
        || get().currentSessionId !== sessionId
      ) return { status: "stale" };
      get().applyApprovalModeState(state);
      return {
        status: "applied",
        mode: state.approval_mode,
        version: state.approval_mode_version,
      };
    } catch (error) {
      if (
        seq !== approvalModeMutationSeq
        || openToken !== openSessionToken
        || get().currentSessionId !== sessionId
      ) return { status: "stale" };
      await get().refreshApprovalMode(sessionId, { invalidate: true });
      return { status: "failed", error: asApprovalModeFriendlyError(error) };
    } finally {
      if (seq === approvalModeMutationSeq) set({ approvalModeChanging: false });
    }
  },

  beginEditingMessage(messageId) {
    const current = get();
    if (current.currentSessionId && current.readOnlySessionIds[current.currentSessionId]) return false;
    if (
      isSessionBusy(current, current.currentSessionId)
      || current.historyLoading
      || !current.currentSessionId
      || current.pendingEditRuns[current.currentSessionId]
    ) return false;
    const target = [...current.messages].reverse().find((message) => message.role === "user");
    if (!target || target.inputDelivery || target.id !== messageId) return false;
    if (current.editingMessage?.messageId === messageId) return true;

    const key = editDraftKey(current.currentSessionId, messageId);
    const initialAttachments: DraftAttachmentState[] = (target.attachments ?? []).map(
      (attachment, index) => ({
        status: "ready",
        source: "existing",
        localId: `existing:${messageId}:${index}`,
        attachment,
      }),
    );
    useDraftStore.getState().initialize(
      key,
      messageText(target),
      initialAttachments,
      [...(target.references ?? [])],
    );
    set({
      editingMessage: {
        sessionId: current.currentSessionId,
        messageId,
        draftKey: key,
        originalText: messageText(target),
        originalAttachments: [...(target.attachments ?? [])],
        originalReferences: [...(target.references ?? [])],
        phase: "editing",
      },
    });
    return true;
  },

  cancelEditing() {
    const editing = get().editingMessage;
    if (!editing) return;
    useDraftStore.getState().discard(editing.draftKey);
    set((state) => state.editingMessage?.messageId === editing.messageId
      ? { editingMessage: null }
      : state);
  },

  send(text, attachments = [], references = []) {
    if (submissionsPaused()) return { accepted: false, reason: "busy" };
    const currentId = get().currentSessionId;
    if (currentId && get().readOnlySessionIds[currentId]) return { accepted: false, reason: "read-only" };
    const trimmed = text.trim();
    if (!trimmed && attachments.length === 0 && references.length === 0) {
      return { accepted: false, reason: "empty" };
    }
    if ((currentId && get().pendingEditRuns[currentId]) || (!sessionActiveRun(get(), currentId) && get().runCalibrationPhase !== "ready")) {
      return { accepted: false, reason: "busy" };
    }
    const readiness = useComposerSessionStore.getState();
    if (get().currentSessionId && readiness.sessionId === get().currentSessionId
      && !canSubmitToComposer(readiness)) return { accepted: false, reason: "history-loading" };
    if (get().modelSwitching) return { accepted: false, reason: "model-switching" };
    if (get().editingMessage) return { accepted: false, reason: "editing" };

    let runtimeState = get();
    if (runtimeState.currentSessionId === null && runtimeState.currentModel === null) {
      const normalizedDraft = newConversationDraftView();
      set((state) => {
        if (state.currentSessionId !== null || state.currentModel !== null) return state;
        const home = {
          ...currentViewSnapshot(state),
          currentModel: normalizedDraft.currentModel,
          currentReasoningPreset: normalizedDraft.currentReasoningPreset,
        };
        return {
          currentModel: home.currentModel,
          currentReasoningPreset: home.currentReasoningPreset,
          sessionViews: { ...state.sessionViews, [HOME_VIEW_KEY]: home },
        };
      });
      runtimeState = get();
    }
    if (
      runtimeState.currentModel === null
      || runtimeState.currentReasoningPreset === null
    ) {
      return { accepted: false, reason: "model-unavailable" };
    }

    const existingSessionId = runtimeState.currentSessionId;
    const createdAt = existingSessionId ? selectedCreation(existingSessionId) : undefined;
    const sessionId = existingSessionId ?? newId();
    const runId = newId();
    const initialApprovalMode = runtimeState.approvalMode;
    const shouldBootstrapApprovalMode = (initialApprovalMode === "session_auto" || initialApprovalMode === "auto_review")
      && runtimeState.messages.length === 0;
    const initialApprovalModeVersion = shouldBootstrapApprovalMode
      ? Math.max(1, runtimeState.approvalModeVersion)
      : runtimeState.approvalModeVersion;
    const draftConfig = useDraftStore.getState().workspaces[draftKey(existingSessionId)]?.runtimeConfig;
    const active = sessionActiveRun(runtimeState, sessionId);
    const initialConfig = (!active && draftConfig) || {
      model: runtimeState.currentModel,
      reasoningPreset: runtimeState.currentReasoningPreset,
    };
    const initialModel = initialConfig.model;
    const sentAt = new Date().toISOString();
    const userMessageId = newId();
    const chatAttachments: ChatAttachment[] = attachments.map((draft) => ({
      assetId: draft.attachment.assetId,
      displayName: draft.attachment.displayName,
      kind: draft.attachment.kind,
      mediaType: draft.attachment.mediaType,
      sizeBytes: draft.attachment.sizeBytes,
    }));
    const user = { ...userMessage(trimmed, sentAt, chatAttachments, userMessageId, references),
      inputDelivery: "submitting" as const, submissionRunId: runId };
    set((s) => {
      const messages = appendTimelineRow(s.messages, user);
      const view: SessionConversationView = {
        messages,
        currentModel: initialModel,
        createdAt: createdAt ?? s.sessionViews[sessionId]?.createdAt,
        currentReasoningPreset: initialConfig.reasoningPreset,
        approvalMode: initialApprovalMode,
        approvalModeVersion: initialApprovalModeVersion,
        historyLoading: false,
        historyLoadSeq: s.historyLoadSeq,
        syncRefreshSeq: s.syncRefreshSeq,
        revision: s.sessionViews[sessionId]?.revision ?? 0,
      };
      const sessionViews = {
        ...s.sessionViews,
        [sessionId]: view,
      };
      if (s.currentSessionId === null) {
        delete sessionViews[HOME_VIEW_KEY];
      }
      return {
        currentSessionId: sessionId,
        currentModel: initialModel,
        currentReasoningPreset: initialConfig.reasoningPreset,
        approvalMode: initialApprovalMode,
        approvalModeVersion: initialApprovalModeVersion,
        messages,
        sessionViews,
        runSnapshots: active ? s.runSnapshots : {
          ...s.runSnapshots,
          [runId]: {
            ...optimisticRunSnapshot(runId, sessionId, sentAt),
            origin: "human_input",
            runtime_instance_id: runtimeState.runtimeInstanceId,
            input_accepted: false,
          },
        },
        runFence: touchSnapshotKey(s.runFence, runId),
        viewAccessedAt: { ...s.viewAccessedAt, [sessionId]: Date.now() },
      };
    });
    rememberLastChatSession(sessionId);
    const completion = submitPreparedInput(
      { threadId: sessionId, runId, messageId: userMessageId, text: trimmed,
        attachments, references, modelConfig: initialConfig,
        inputTarget: !existingSessionId ? { kind: "new", purpose: "ordinary" }
          : createdAt ? { kind: "existing", purpose: "ordinary", createdAt } : undefined,
        applyModelConfig: Boolean(existingSessionId && draftConfig && !active),
        initialApprovalMode: shouldBootstrapApprovalMode ? initialApprovalMode : undefined },
      user,
    );
    return { accepted: true, sessionId, runId, messageId: userMessageId, completion };
  },

  retryInput: delivery.retry,

  restoreInputDraft(messageId) {
    const pending = pendingInputs.get(messageId);
    if (!pending || pending.userMessage.inputDelivery !== "rejected" || !matchesSelection(pending)) return false;
    const draft = useDraftStore.getState();
    const workspace = draft.workspaces[pending.input.threadId];
    if (!draft.submissions[messageId] || workspace?.text || workspace?.attachments.length || workspace?.references.length) return false;
    draft.finishSubmission(messageId, true);
    pendingInputs.delete(messageId);
    updateSessionMessages(pending.input.threadId, (rows) => rows.filter((m) => m.id !== messageId));
    return true;
  },

  async editResendLatest(text, attachments, optimisticAttachments, references) {
    if (submissionsPaused()) return "rejected";
    const trimmed = text.trim();
    const state = get();
    const editing = state.editingMessage;
    const effectiveReferences = references ?? editing?.originalReferences ?? [];
    if (
      (!trimmed && attachments.length === 0 && effectiveReferences.length === 0) ||
      isSessionBusy(state, state.currentSessionId) ||
      state.historyLoading ||
      state.modelSwitching ||
      !state.currentSessionId ||
      state.pendingEditRuns[state.currentSessionId] ||
      !editing ||
      editing.phase !== "editing" ||
      editing.sessionId !== state.currentSessionId
    ) return "rejected";

    const latestUserIndex = [...state.messages]
      .reverse()
      .findIndex((m) => m.role === "user");
    if (latestUserIndex === -1) return "rejected";
    const targetIndex = state.messages.length - 1 - latestUserIndex;
    const target = state.messages[targetIndex];
    if (!target || target.id !== editing.messageId || target.role !== "user") {
      return "rejected";
    }

    const sessionId = state.currentSessionId;
    const runId = newId();
    const assistantId = newId();
    const sentAt = new Date().toISOString();
    const placeholder: ChatMessage = {
      id: assistantId,
      role: "assistant",
      runId,
      createdAt: sentAt,
      blocks: [],
      status: "streaming",
    };

    const admittedMessages = [
      ...state.messages.slice(0, targetIndex),
      userMessage(trimmed, sentAt, optimisticAttachments, newId(), effectiveReferences),
      placeholder,
    ];
    // Keep the submitted edit in its own workspace until admission. The
    // composer immediately returns to the session's normal, writable draft.
    const navigationAtSubmit = openSessionToken;
    const editEpoch = runtimeGeneration;
    const draftAtSubmit = useDraftStore.getState().workspaces[draftKey(sessionId)];
    set((current) => ({
      editingMessage: null,
      pendingEditRuns: { ...current.pendingEditRuns, [sessionId]: runId },
    }));
    function releaseAdmission() {
      set((current) => {
        if (current.pendingEditRuns[sessionId] !== runId) return current;
        const pendingEditRuns = { ...current.pendingEditRuns };
        delete pendingEditRuns[sessionId];
        return { pendingEditRuns };
      });
    }

    const controller = new AbortController();
    activeTransports.set(runId, { sessionId, controller });
    const projectDirectStream = !isTauri();

    const patch = (fn: (m: ChatMessage) => ChatMessage) =>
      set((s) => {
        if (editEpoch !== runtimeGeneration) return s;
        const view = s.sessionViews[sessionId];
        if (!view) return s;
        const nextMessages = view.messages.map((m) =>
          m.id === assistantId ? fn(m) : m,
        );
        return {
          sessionViews: {
            ...s.sessionViews,
            [sessionId]: { ...view, messages: nextMessages },
          },
          messages: s.currentSessionId === sessionId ? nextMessages : s.messages,
        };
      });
    const streamUpdates = projectDirectStream
      ? createStreamUpdateScheduler((events) => {
          patch((m) => applyStreamEvents(m, events));
        })
      : null;

    let admitted = false;
    let sawTerminalEvent = false;
    let outcome: SendOutcome = "completed";
    let failedError: string | null = null;
    try {
      for await (const evt of editResendLatestStream(
        {
          sessionId,
          runId,
          text: trimmed,
          expectedUserMessageId: editing.messageId,
          expectedUserContent: editing.originalText,
          originalReferences: editing.originalReferences ?? [],
          attachments,
          ...(references !== undefined ? { references: effectiveReferences } : {}),
        },
        {
          signal: controller.signal,
          onAdmitted: () => {
            if (admitted || controller.signal.aborted || editEpoch !== runtimeGeneration) return;
            admitted = true;
            useDraftStore.getState().beginSubmission(
              editing.draftKey,
              sessionId,
              runId,
            );
            set((current) => {
              const currentView = current.sessionViews[sessionId] ?? emptyView();
              const earlyRunMessageIndex = findRunAssistantIndex(currentView.messages, runId);
              const earlyRunMessage = earlyRunMessageIndex >= 0
                ? currentView.messages[earlyRunMessageIndex]
                : null;
              const nextMessages = earlyRunMessage
                ? admittedMessages.map((message) => message.id === assistantId
                    ? { ...earlyRunMessage, id: assistantId, runId, createdAt: sentAt }
                    : message)
                : admittedMessages;
              const view = { ...currentView, messages: nextMessages };
              return {
                ...(current.currentSessionId === sessionId
                  ? { messages: nextMessages }
                  : {}),
                sessionViews: {
                  ...current.sessionViews,
                  [sessionId]: view,
                },
                runSnapshots: {
                  ...current.runSnapshots,
                  [runId]: current.runSnapshots[runId]
                    ?? optimisticRunSnapshot(runId, sessionId, sentAt),
                },
                runFence: touchSnapshotKey(current.runFence, runId),
              };
            });
            releaseAdmission();
          },
        },
      )) {
        if (evt.type === EventType.RUN_FINISHED || evt.type === EventType.RUN_ERROR) {
          sawTerminalEvent = true;
        }
        streamUpdates?.enqueue(withObservedTerminalTimestamp(evt));
      }
      streamUpdates?.flush();
      const assistant = get().sessionViews[sessionId]?.messages.find(
        (m) => m.id === assistantId,
      );
      if (assistant?.status === "error") {
        failedError = assistant.error ?? FRIENDLY_FALLBACK;
        outcome = "failed";
      } else if (assistant?.status === "interrupted") {
        outcome = "interrupted";
      } else if (projectDirectStream) {
        patch((m) => (m.status === "streaming" ? markMessageTerminal(m, "complete") : m));
      }
    } catch {
      streamUpdates?.flush();
      if (!admitted) {
        outcome = "rejected";
        set((current) => editEpoch === runtimeGeneration && current.currentSessionId === sessionId && !current.editingMessage
          && openSessionToken === navigationAtSubmit
          && useDraftStore.getState().workspaces[draftKey(sessionId)] === draftAtSubmit
          ? { editingMessage: editing }
          : current);
      } else if (controller.signal.aborted) {
        outcome = "interrupted";
        patch((m) => (m.status === "streaming" ? markMessageTerminal(m, "interrupted") : m));
      } else {
        outcome = "failed";
        failedError = FRIENDLY_FALLBACK;
        patch((m) => markMessageTerminal(m, "error", { error: FRIENDLY_FALLBACK }));
      }
    } finally {
      streamUpdates?.dispose();
      activeTransports.delete(runId);
      releaseAdmission();
      if (admitted) useDraftStore.getState().finishSubmission(runId, false);
      if (admitted && editEpoch === runtimeGeneration) {
        let runStillActive = controller.signal.aborted;
        try {
          const snapshot = await runsApi.get(runId);
          if (editEpoch === runtimeGeneration) get().applyRunSnapshot(snapshot);
          runStillActive = (get().runSnapshots[runId] ?? snapshot).status !== "terminal";
        } catch {
          // run_changed / reconnect calibration remains the fallback.
          if (sawTerminalEvent) {
            dropOptimisticRun(runId);
            runStillActive = false;
          }
        }
        if (!runStillActive && editEpoch === runtimeGeneration) {
          try {
            const epoch = runtimeGeneration;
            const detail = await detailReads.read(sessionId);
            set((s) => {
              const view = s.sessionViews[sessionId] ?? emptyView();
              if (epoch !== runtimeGeneration || isSessionBusy(s, sessionId)
                || view.revision > (detail.revision ?? view.revision)) return s;
              const projected = projectSessionDetail(detail);
              appliedDetails.add(detail);
              const nextMessages = failedError
                ? hasErrorMessage(projected, failedError)
                  ? projected
                  : [...projected, assistantErrorMessage(failedError)]
                : projected;
              const nextView = {
                ...view,
                messages: nextMessages,
                currentModel: detail.model ?? view.currentModel,
                currentReasoningPreset: detail.model
                  ? detail.reasoningPreset ?? defaultModelRuntimeConfig(detail.model).reasoningPreset
                  : view.currentReasoningPreset,
                ...approvalModeFields(s, sessionId, detail),
                revision: detail.revision ?? view.revision,
                historyLoadSeq: view.historyLoadSeq + 1,
              };
              return {
                sessionViews: { ...s.sessionViews, [sessionId]: nextView },
                ...(s.currentSessionId === sessionId
                  ? {
                      ...viewFields(nextView),
                    }
                  : {}),
              };
            });
          } catch {
            // 保留乐观态 + 错误占位，避免二次失败把用户带回空白。
          }
        }
        if (editEpoch === runtimeGeneration) void useSessionsStore.getState().refresh();
      }
    }
    return editEpoch === runtimeGeneration ? outcome : "interrupted";
  },

  async continueToolResult(messageId) {
    const continuationEpoch = runtimeGeneration;
    const state = get();
    if (state.currentSessionId && state.readOnlySessionIds[state.currentSessionId]) return;
    const target = state.messages.at(-1);
    if (
      isSessionBusy(state, state.currentSessionId) ||
      state.historyLoading ||
      state.modelSwitching ||
      !state.currentSessionId ||
      state.pendingEditRuns[state.currentSessionId] ||
      target?.id !== messageId ||
      !target.canContinue || !target.runId
    ) return;

    const sessionId = state.currentSessionId;
    const runId = newId();
    const assistantId = newId();
    const placeholder: ChatMessage = {
      id: assistantId,
      role: "assistant",
      runId,
      sourceRunId: target.runId,
      rootRunId: target.rootRunId ?? target.runId,
      createdAt: new Date().toISOString(),
      blocks: [],
      status: "streaming",
    };
    const messages = appendTimelineRow(state.messages, placeholder);
    set((current) => ({
      messages,
      sessionViews: {
        ...current.sessionViews,
        [sessionId]: {
          ...(current.sessionViews[sessionId] ?? emptyView()),
          messages,
        },
      },
      runSnapshots: {
        ...current.runSnapshots,
        [runId]: optimisticRunSnapshot(runId, sessionId, placeholder.createdAt),
      },
      runFence: touchSnapshotKey(current.runFence, runId),
    }));

    const controller = new AbortController();
    activeTransports.set(runId, { sessionId, controller });
    const projectDirectStream = !isTauri();
    const patch = (fn: (m: ChatMessage) => ChatMessage) =>
      set((s) => {
        if (continuationEpoch !== runtimeGeneration) return s;
        const view = s.sessionViews[sessionId];
        if (!view) return s;
        const nextMessages = view.messages.map((m) =>
          m.id === assistantId ? fn(m) : m,
        );
        return {
          sessionViews: {
            ...s.sessionViews,
            [sessionId]: { ...view, messages: nextMessages },
          },
          messages: s.currentSessionId === sessionId ? nextMessages : s.messages,
        };
      });
    const streamUpdates = projectDirectStream
      ? createStreamUpdateScheduler((events) => {
          patch((m) => applyStreamEvents(m, events));
        })
      : null;
    let sawTerminalEvent = false;

    try {
      for await (const evt of continueToolResultStream(sessionId, runId, {
        signal: controller.signal,
        sourceRunId: target.runId,
        recoveryMode: continuationRecoveryMode(target),
      })) {
        if (evt.type === EventType.RUN_FINISHED || evt.type === EventType.RUN_ERROR) {
          sawTerminalEvent = true;
        }
        streamUpdates?.enqueue(withObservedTerminalTimestamp(evt));
      }
      streamUpdates?.flush();
      if (projectDirectStream) {
        patch((m) => (m.status === "streaming" ? markMessageTerminal(m, "complete") : m));
      }
    } catch (error) {
      streamUpdates?.flush();
      if (continuationEpoch !== runtimeGeneration) return;
      if (error instanceof StreamAdmissionError) {
        dropOptimisticRun(runId);
        set((s) => {
          const view = s.sessionViews[sessionId];
          if (!view) return s;
          const messages = view.messages.filter((m) => m.id !== assistantId);
          return { sessionViews: { ...s.sessionViews, [sessionId]: { ...view, messages } },
            ...(s.currentSessionId === sessionId ? { messages } : {}) };
        });
      } else if (controller.signal.aborted) {
        patch((m) => (m.status === "streaming" ? markMessageTerminal(m, "interrupted") : m));
      } else {
        patch((m) => markMessageTerminal(m, "error", { error: FRIENDLY_FALLBACK }));
      }
    } finally {
      streamUpdates?.dispose();
      activeTransports.delete(runId);
      if (continuationEpoch === runtimeGeneration) {
        try {
          const snapshot = await runsApi.get(runId);
          if (continuationEpoch === runtimeGeneration) get().applyRunSnapshot(snapshot);
        } catch {
          // run_changed / reconnect calibration remains the fallback.
          if (sawTerminalEvent && continuationEpoch === runtimeGeneration) dropOptimisticRun(runId);
        }
        // Admission failures produce no durable assistant entry.
        if (continuationEpoch === runtimeGeneration) await get().refreshCurrentSession(sessionId);
        if (continuationEpoch === runtimeGeneration) void useSessionsStore.getState().refresh();
      }
    }
  },

  async stop() {
    const initial = get();
    const sessionId = initial.currentSessionId;
    const presentation = sessionRunPresentation(initial, sessionId);
    const runId = presentation.run?.run_id;
    const decision = (result: StopOutcome): StopOutcome => {
      logRunStop("decision", {
        sessionId, runId, runtimeId: presentation.run?.runtime_instance_id,
        phase: presentation.phase, result,
      });
      return result;
    };
    if (!sessionId) return decision("no-session");
    if (!runId) return decision(initial.runCalibrationPhase === "ready" ? "no-active-run" : "state-changed");
    if (initial.stopRequestsByRun[runId] === "finalizing") return decision("finalizing");
    if (initial.stopRequestsByRun[runId]) return decision("already-pending");
    if (!presentation.canStop) return decision("not-controllable");
    logRunStop("decision", {
      sessionId, runId, runtimeId: presentation.run?.runtime_instance_id,
      phase: presentation.phase, result: "request_cancel",
    });

    const outcome = await cancellations.request(presentation.run!);
    if (outcome === "pending" && !cancellations.has(runId)) return decision("state-changed");
    const run = get().runSnapshots[runId];
    if (run?.status === "terminal" && get().currentSessionId === sessionId) {
      void get().refreshCurrentSession(sessionId);
    }
    return decision(outcome);
  },
}));

export const runEventQueue = createRunEventQueue((sessionId, runId, owner, events) => {
  const store = useConversationStore.getState();
  if (owner !== store.runtimeInstanceId || (store.currentSessionId !== sessionId && !store.sessionViews[sessionId])) return false;
  const run = store.runSnapshots[runId];
  if (run && (run.session_id !== sessionId || run.status === "terminal")) return false;
  store.applyRunEvents(sessionId, runId, events);
  return true;
});
