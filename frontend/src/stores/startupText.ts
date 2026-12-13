import { modelOption, resolveDefaultConversationRuntimeConfig, useModelCatalogStore } from "@/lib/model-config";
import { sessionsApi, type SessionComposerState } from "@/services/api/sessions";
import type { InputReceipt, TargetedChatInput } from "@/services/api/chatInputs";
import { lookupInputReceipt } from "./chatInputTransport";
import { canReceiveStartupText, useComposerSessionStore } from "./composerSession";
import { useConnectionStore } from "./connection";
import { releaseRejectedStartupInput, submitStartupText, useConversationStore, userMessage } from "./conversation";
import { useStartupTextStore, type StartupText } from "./startupTextState";
import { draftKey, useDraftStore } from "./drafts";
import { sessionActiveRun } from "./runPresentation";
import { useStartupChatTargetStore, type StartupChatTarget } from "./startupChatTarget";
import { useVoiceStore } from "./voice";
import { isVoiceCallBlockingText } from "./voiceStateMachine";

export { useStartupTextStore, type StartupText };

export function startupWorkspace(entry: StartupText, current: StartupChatTarget, sessionId: string | null): string | null {
  if (entry.target.kind === "new") return !sessionId && current === entry.target ? draftKey(null) : null;
  return current.kind === "existing" && current.createdAt === entry.target.createdAt
    && current.sessionId === entry.sessionId && sessionId === entry.sessionId ? draftKey(sessionId) : null;
}

function originalWorkspace(entry: StartupText): string | null {
  return startupWorkspace(entry, useStartupChatTargetStore.getState().target, useConversationStore.getState().currentSessionId);
}

function inputConflict(sessionId: string): string | undefined {
  const chat = useConversationStore.getState();
  const voice = useVoiceStore.getState();
  if (chat.readOnlySessionIds[sessionId]) return "原会话只读";
  if (voice.sessionId === sessionId && isVoiceCallBlockingText(voice.phase)) return "原会话正在语音通话";
  if (chat.pendingEditRuns[sessionId] || chat.editingMessage?.sessionId === sessionId) return "原会话正在编辑消息";
  if (chat.currentSessionId === sessionId && (chat.modelSwitching || chat.approvalModeChanging)) return "原会话的配置正在更改";
}

export function queueStartupText(text: string, workspaceKey: string): boolean {
  const { available, entry } = useStartupTextStore.getState();
  const target = useStartupChatTargetStore.getState().target;
  const chat = useConversationStore.getState();
  const draft = useDraftStore.getState().workspaces[workspaceKey];
  if (!available || entry || !text.trim() || target.kind === "unresolved" || chat.editingMessage ||
      chat.modelSwitching || chat.approvalModeChanging || draft?.attachments.length || draft?.references.length) return false;
  if (draft?.text && draft.text !== text) return false;
  const expectedView = target.kind === "new" ? null : target.sessionId;
  if (chat.currentSessionId !== expectedView || workspaceKey !== draftKey(expectedView)) return false;
  const sessionId = expectedView ?? crypto.randomUUID();
  if (inputConflict(sessionId)) return false;
  const messageId = crypto.randomUUID();
  useStartupTextStore.setState({ entry: {
    phase: "waiting", target, sessionId, text, runId: crypto.randomUUID(), messageId,
    preview: { ...userMessage(text.trim(), new Date().toISOString(), [], messageId), inputDelivery: "submitting" },
    modelChoice: draft?.runtimeConfig ?? (target.kind === "new" && chat.currentModel && chat.currentReasoningPreset
      ? { model: chat.currentModel, reasoningPreset: chat.currentReasoningPreset } : undefined),
    approvalMode: chat.approvalMode,
  } });
  useDraftStore.getState().setText(workspaceKey, "");
  return true;
}

export function restoreStartupDraft(): boolean {
  const { entry } = useStartupTextStore.getState();
  if (entry?.phase !== "failed") return false;
  const key = originalWorkspace(entry);
  if (!key) return false;
  const draft = useDraftStore.getState();
  const current = draft.workspaces[key];
  if (current?.text || current?.attachments.length || current?.references.length) return false;
  draft.setText(key, entry.text);
  releaseRejectedStartupInput(entry.messageId);
  useStartupTextStore.setState({ entry: null });
  return true;
}

export function dismissStartupText() {
  const { entry } = useStartupTextStore.getState();
  if (entry?.phase !== "failed" && entry?.phase !== "received") return;
  releaseRejectedStartupInput(entry.messageId);
  useStartupTextStore.setState({ entry: null });
}

export function failWaitingText(entry: StartupText, reason: string) {
  if (entry.phase === "waiting" && useStartupTextStore.getState().entry === entry) {
    useStartupTextStore.setState({ entry: { ...entry, phase: "failed", reason } });
  }
}

let checking: StartupText | null = null;

async function openReceivedSession(entry: StartupText, input: TargetedChatInput, receipt?: InputReceipt) {
  const current = () => useStartupTextStore.getState().entry?.messageId === entry.messageId;
  try {
    // A native push proves receipt but need not carry the journal's creation time.
    const confirmed = receipt?.sessionCreatedAt ? receipt : await lookupInputReceipt(input);
    const createdAt = confirmed.sessionCreatedAt;
    if (!createdAt) throw new Error("missing_session_identity");
    const config = await sessionsApi.composer(entry.sessionId);
    if (!current()) return;
    if (originalWorkspace(entry)) {
      if (!canReceiveStartupText(config, { kind: "existing", sessionId: entry.sessionId, createdAt })) {
        throw new Error("session_changed");
      }
      // Keep the same bubble while navigation replaces the home view with the first page.
      useStartupTextStore.setState({ entry: { ...entry, phase: "received", openingCreatedAt: createdAt } });
      useDraftStore.getState().claimHome(entry.sessionId);
      const opened = await useConversationStore.getState().openSession(entry.sessionId, {
        expectedCreatedAt: createdAt, verifiedComposer: config, firstInput: { receipt: confirmed, message: entry.preview },
      });
      if (!current()) return;
      if (!opened && useConversationStore.getState().currentSessionId === entry.sessionId) {
        throw new Error("session_not_loaded");
      }
    }
    useStartupTextStore.setState({ entry: null });
  } catch {
    if (current()) useStartupTextStore.setState((state) => ({ entry: { ...state.entry!, phase: "received", reason: "已收件，暂时无法打开原对话" } }));
  }
}

export async function advanceStartupText() {
  const { entry } = useStartupTextStore.getState();
  if (entry?.phase !== "waiting" || checking === entry) return;
  const chat = useConversationStore.getState();
  const composer = useComposerSessionStore.getState();
  const catalog = useModelCatalogStore.getState();
  const selected = composer.sessionId === entry.sessionId;
  if (selected && composer.phase === "failed") return failWaitingText(entry, composer.error ?? "原会话准备失败");
  if (useConnectionStore.getState().status !== "online") return;
  if (!catalog.catalog && catalog.error) return failWaitingText(entry, catalog.error);
  if (chat.runCalibrationPhase === "degraded") return failWaitingText(entry, "无法确认当前运行状态");
  if (!catalog.catalog || chat.runCalibrationPhase !== "ready") return;
  checking = entry;
  try {
    let config: SessionComposerState | null = null;
    if (entry.target.kind === "existing") {
      // Reuse the foreground request. Navigation cancels it and releases this
      // submission to check its original session independently.
      if (useStartupChatTargetStore.getState().restoringSessionId === entry.sessionId) return;
      if (selected && composer.phase === "loading" && !composer.configuration) return;
      config = selected ? composer.configuration : await sessionsApi.composer(entry.sessionId);
      if (!canReceiveStartupText(config, entry.target)) return failWaitingText(entry, "无法核实原会话的身份或写入权限");
    }
    if (useStartupTextStore.getState().entry !== entry || useConnectionStore.getState().status !== "online") return;
    const latest = useConversationStore.getState();
    if (latest.runCalibrationPhase !== "ready") return;
    if (latest.runtimeInstanceId !== chat.runtimeInstanceId) {
      queueMicrotask(() => void advanceStartupText());
      return;
    }
    const conflict = inputConflict(entry.sessionId);
    if (conflict) return failWaitingText(entry, conflict);
    if (entry.target.kind === "new" && originalWorkspace(entry) && latest.approvalMode !== entry.approvalMode) {
      return failWaitingText(entry, "新对话的授权模式已更改，请重新确认发送");
    }
    const active = sessionActiveRun(latest, entry.sessionId);
    const sessionConfig = config && { model: config.model, reasoningPreset: config.reasoningPreset };
    const modelConfig = (!active && entry.modelChoice) || sessionConfig || resolveDefaultConversationRuntimeConfig();
    if (!modelOption(modelConfig.model)) return failWaitingText(entry, "原消息选择的模型不可用");
    // No await between winning this transition and handing the exact IDs to transport.
    useStartupTextStore.setState({ available: false, entry: { ...entry, phase: "submitting" } });
    const input: TargetedChatInput = {
      threadId: entry.sessionId, messageId: entry.messageId, runId: entry.runId, text: entry.text.trim(),
      inputTarget: entry.target.kind === "new" ? { kind: "new" } : { kind: "existing", createdAt: entry.target.createdAt },
      applyModelConfig: Boolean(config && !active && entry.modelChoice), modelConfig,
      initialApprovalMode: entry.target.kind === "new" ? entry.approvalMode : undefined,
    };
    void submitStartupText(input, (state, reason, receipt) => {
      const current = useStartupTextStore.getState().entry;
      if (current?.messageId !== entry.messageId) return;
      if (state === "received") {
        const workspace = originalWorkspace(entry);
        const drafts = useDraftStore.getState();
        if (!active && workspace && entry.modelChoice && drafts.workspaces[workspace]?.runtimeConfig === entry.modelChoice) {
          drafts.setRuntimeConfig(workspace, undefined);
        }
        if (entry.target.kind === "new" && workspace) {
          useStartupTextStore.setState({ entry: { ...entry, phase: "received" } });
          void openReceivedSession(entry, input, receipt);
        } else useStartupTextStore.setState({ entry: null });
      } else {
        useStartupTextStore.setState({ entry: { ...entry, phase: state === "unknown" ? "unknown" : "failed",
          reason: reason ?? "无法核实原目标或提交条件" } });
      }
    });
  } catch {
    failWaitingText(entry, "无法核实原会话的状态");
  } finally {
    if (checking === entry) checking = null;
  }
}
