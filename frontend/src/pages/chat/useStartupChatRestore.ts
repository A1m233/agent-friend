import { useEffect, useState } from "react";
import { getChatUiPersistence } from "@/lib/persistence/chatUi";
import { recordStartupMilestone } from "@/lib/startup-evidence";
import { sessionsApi } from "@/services/api/sessions";
import { friendlyErrorMessage, type FriendlyError } from "@/services/http";
import { canRetryComposerRead, COMPOSER_RETRY_DELAYS_MS, showStartupRestoreError } from "@/stores/composerSession";
import type { ConnectionStatus } from "@/stores/connection";
import { useConversationStore } from "@/stores/conversation";
import { lookupSessions } from "@/stores/sessionDirectory";
import { HOME_DRAFT_KEY, useDraftStore } from "@/stores/drafts";
import { selectStartupChatTarget, useStartupChatTargetStore, type StartupChatTarget } from "@/stores/startupChatTarget";
import { useStartupTextStore } from "@/stores/startupText";

function hasDraft(key: string): boolean {
  const draft = useDraftStore.getState().workspaces[key];
  return Boolean(draft && (draft.text || draft.references.length || draft.attachments.length || draft.runtimeConfig));
}

/** Read the remembered target before connecting. Identity and first-page reads start separately. */
export async function readStartupChatSelection(signal: AbortSignal): Promise<void> {
  const before = useStartupChatTargetStore.getState().target;
  if (before.kind !== "unresolved" || useConversationStore.getState().currentSessionId) return;
  const saved = await getChatUiPersistence();
  if (signal.aborted || before !== useStartupChatTargetStore.getState().target
      || useConversationStore.getState().currentSessionId) return;
  const id = saved.lastChatSessionId;
  if (!id) {
    selectStartupChatTarget({ kind: "new" });
    recordStartupMilestone("restore-ready");
    return;
  }
  if (hasDraft(HOME_DRAFT_KEY)) return;
  selectStartupChatTarget(saved.lastChatSessionCreatedAt
    ? { kind: "existing", sessionId: id, createdAt: saved.lastChatSessionCreatedAt }
    : { kind: "unresolved" }, id);
  useConversationStore.setState({
    currentSessionId: id, currentModel: null, currentReasoningPreset: null,
    historyLoading: true, messages: [],
  });
}

export async function restoreSelectedChat(
  id: string, target: StartupChatTarget, signal: AbortSignal,
): Promise<void> {
  const live = () => !signal.aborted && useConversationStore.getState().currentSessionId === id
    && useStartupChatTargetStore.getState().target === target
    && useStartupChatTargetStore.getState().restoringSessionId === id;
  if (!live()) return;
  const config = await sessionsApi.composer(id, signal);
  if (!live()) return;
  let visible = config.navigation_visible;
  let createdAt = config.created_at;
  if (visible === undefined && !config.read_only) {
    // Older composer responses need a separate navigation identity check.
    const [summary] = await lookupSessions([id], { include_config: false });
    if (!live()) return;
    visible = summary?.session_id === id;
    createdAt = summary?.created_at;
  }
  if (config.session_id !== id || config.read_only || visible !== true
      || (target.kind === "existing" && createdAt !== target.createdAt)) {
    throw { code: "restore_target_changed", friendly: "原对话已变更，请选择会话或新建对话。" } satisfies FriendlyError;
  }
  await useConversationStore.getState().openSession(id, {
    failureMode: "message", remember: false, verifiedComposer: config,
  });
}

export function useStartupChatRestore(status: ConnectionStatus): void {
  const { target, restoringSessionId, restoreRejected } = useStartupChatTargetStore();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void readStartupChatSelection(controller.signal).catch(() => {
      // A settings read error leaves the draft editable for an explicit destination.
    });
    return () => controller.abort();
  }, []);
  useEffect(() => {
    if (!restoringSessionId || restoreRejected || status !== "online") return;
    const id = restoringSessionId;
    const controller = new AbortController();
    let attempts = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const recover = (error: Partial<FriendlyError> | null) => {
      const selection = useStartupChatTargetStore.getState();
      if (controller.signal.aborted || selection.target !== target || selection.restoringSessionId !== id) return;
      if (canRetryComposerRead(error) && attempts < COMPOSER_RETRY_DELAYS_MS.length) {
        timer = setTimeout(run, COMPOSER_RETRY_DELAYS_MS[attempts++]);
        return;
      }
      const gone = error?.status === 404 || error?.status === 403 || error?.code === "restore_target_changed";
      if (gone) {
        if (!hasDraft(id) && useStartupTextStore.getState().entry?.sessionId !== id) {
          useConversationStore.getState().newSession();
          return;
        }
        useStartupChatTargetStore.setState({ target: { kind: "unresolved" }, restoreRejected: true });
      }
      useConversationStore.setState({ historyLoading: false });
      showStartupRestoreError(id, gone ? "原对话已变更，请选择会话或新建对话。" : friendlyErrorMessage(error),
        gone ? undefined : () => setRetry((value) => value + 1));
    };
    const run = () => { void restoreSelectedChat(id, target, controller.signal).catch(recover); };
    run();
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [restoringSessionId, restoreRejected, target, status, retry]);
}
