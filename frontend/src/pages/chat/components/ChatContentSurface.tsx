import { PendingRequests } from "./PendingRequests";
import { useCallback, useEffect, useRef, useState } from "react";
import type { ChatTextReference } from "@/types/chat";

import { FeedbackIcon } from "@/components/app/FeedbackIcon";
import { LinkInteractionBoundary } from "@/components/app/link-interactions/LinkInteractionBoundary";
import { Button, StatusDot } from "@/components/ui";
import { openFeedback } from "@/lib/settings/navigation";
import {
  useConnectionStore,
  useConversationStore,
} from "@/stores";
import { focusVoiceCallWindow, useVoiceStore } from "@/stores/voice";
import { isSameVoiceSession, isVoiceCallBlockingText } from "@/stores/voiceStateMachine";
import { canSubmitToComposer, retryComposerPreparation, useComposerSessionStore } from "@/stores/composerSession";
import { handlePushReconnectedForSync } from "@/stores/sessionSync";
import { CHAT_COMPOSER_FALLBACK_HEIGHT_PX, CHAT_CONTENT_CONTAINER_CLASS } from "../layout";
import { ApprovalDock } from "./ApprovalDock";
import { usePrimaryActivity } from "./activity/usePrimaryActivity";
import { Composer, type ComposerHandle } from "./Composer";
import { MessageList } from "./MessageList";
import { ConversationFind } from "./ConversationFind";
import { SessionApprovalModeController } from "./SessionApprovalModeController";
import { ServiceRecoveryNotice } from "./ServiceRecoveryNotice";
import { StartupTextFeedback, useStartupPresentation, useStartupTextMode } from "./StartupTextStatus";

/**
 * 093 · 原对话窗右侧内容的完整 surface。
 *
 * 顶层 workspace 只负责在平级 surface 之间切换；这里保留原 header、消息、
 * Composer 与局部布局层级，避免设置 / IM / Memory Inspector 侵入对话样式。
 */
export function ChatContentSurface({ active = true }: { active?: boolean }) {
  const status = useConnectionStore((state) => state.status);
  const currentSessionId = useConversationStore((state) => state.currentSessionId);
  const readOnly = useConversationStore((state) => Boolean(state.currentSessionId && state.readOnlySessionIds[state.currentSessionId]));
  const messageCount = useConversationStore((state) => state.messages.length);
  const historyLoading = useConversationStore((state) => state.historyLoading);
  const calibrationFailed = useConversationStore((state) => state.runCalibrationPhase === "degraded");
  const preparation = useComposerSessionStore();
  // New chats get a verified identity with their first receipt, without opening
  // the composer endpoint. An optimistic ID alone cannot start a warm-up.
  const createdAt = useConversationStore(state =>
    state.currentSessionId ? state.sessionViews[state.currentSessionId]?.createdAt : undefined);
  const canTrackDraft = preparation.phase === "idle" || (preparation.phase === "configured"
    && preparation.sessionId === currentSessionId && canSubmitToComposer(preparation));
  const voiceBlocksText = useVoiceStore((voice) =>
    isSameVoiceSession(voice, currentSessionId,
      preparation.sessionId === currentSessionId ? preparation.configuration?.created_at : null)
    && isVoiceCallBlockingText(voice.phase));
  const [composerHeight, setComposerHeight] = useState(CHAT_COMPOSER_FALLBACK_HEIGHT_PX);
  const composerRef = useRef<ComposerHandle>(null);
  const [referenceNavigation, setReferenceNavigation] = useState<{
    sessionId: string;
    reference: ChatTextReference;
  } | null>(null);
  const selectReference = useCallback((reference: ChatTextReference) => {
    if (currentSessionId) setReferenceNavigation({ sessionId: currentSessionId, reference });
  }, [currentSessionId]);
  const clearReferenceNavigation = useCallback(() => setReferenceNavigation(null), []);
  useEffect(clearReferenceNavigation, [currentSessionId, clearReferenceNavigation]);
  const primaryActivity = usePrimaryActivity();
  const startupMode = useStartupTextMode();
  const { visible: startup, detached } = useStartupPresentation();
  const activityRun = useConversationStore((state) => state.runSnapshots[startup?.runId ?? ""]);
  const showStartupWait = Boolean(startup && !startup.reason && startup.phase !== "failed" && startup.phase !== "unknown"
    && (primaryActivity.surface === "none" || (primaryActivity.surface === "dock" && primaryActivity.kind === "run"
      && (primaryActivity.phase === "recovering" || (activityRun && primaryActivity.phase !== "stopping")))));
  const runtimeUnavailable = status !== "online";
  const composerDisabled = voiceBlocksText;
  const preparing = Boolean(currentSessionId && preparation.sessionId === currentSessionId
    && !canSubmitToComposer(preparation));
  const sendUnavailable = runtimeUnavailable || voiceBlocksText || preparing;
  const composerDisabledReason = "语音通话中，文字输入已暂时停用";
  const preparationFailed = preparation.sessionId === currentSessionId && preparation.phase === "failed";
  const isHome = !startup && !currentSessionId && messageCount === 0 && !historyLoading;
  const focusComposer = useCallback(() => composerRef.current?.focus(), []);

  return (
    <LinkInteractionBoundary context={{ kind: "session", sessionId: currentSessionId }}>
    <SessionApprovalModeController>
      <div className="chat-content-surface relative flex h-full min-w-0 flex-1 flex-col overflow-hidden" data-connection={status} data-home={isHome}>
      {active && <ConversationFind key={currentSessionId} sessionId={currentSessionId} />}
      <div role="group" aria-label="对话窗口操作" className="absolute right-4 top-2 z-10 flex items-center gap-2">
        <Button
          size="icon-sm"
          variant="ghost"
          className="text-muted"
          title="反馈问题"
          aria-label="反馈问题"
          onClick={() =>
            void openFeedback(
              currentSessionId ? { preselectSessionId: currentSessionId } : undefined,
            )
          }
        >
          <FeedbackIcon className="size-4" />
        </Button>
        {detached && <StartupTextFeedback entry={detached} detached />}
        {!runtimeUnavailable && calibrationFailed && (
          <span role="status" className="flex items-center gap-1.5 text-xs text-muted">
            暂时无法确认运行状态
            <Button size="xs" variant="link" onClick={() => handlePushReconnectedForSync()}>重新核对</Button>
          </span>
        )}
        {runtimeUnavailable && !showStartupWait && (
          <span role="status" className="flex items-center gap-1.5 text-xs text-muted">
            <StatusDot tone={status === "offline" ? "danger" : "warning"} size="sm" />
            {status === "offline" ? "未连接" : "连接中"}
          </span>
        )}
      </div>
      <ServiceRecoveryNotice />
      {voiceBlocksText ? (
        <div className="flex min-h-12 items-center justify-between gap-2 border-b border-border bg-surface py-2 pl-4 pr-(--chat-corner-clearance) text-sm">
          <span className="text-muted">这段对话正在语音通话中</span>
          <Button size="xs" variant="outline" onClick={() => void focusVoiceCallWindow()}>
            查看通话
          </Button>
        </div>
      ) : null}
      {isHome ? (
        <HomeStart disabled={composerDisabled} disabledReason={composerDisabledReason}
          startupMode={startupMode} sendUnavailable={sendUnavailable} />
      ) : (
        <>
          <MessageList
            localEcho={startup ? {
              message: startup.preview, feedback: <StartupTextFeedback entry={startup} showWait={showStartupWait} />,
            } : undefined}
            composerHeight={composerHeight}
            onFocusComposer={focusComposer}
            primaryActivity={primaryActivity}
            referenceTarget={referenceNavigation?.sessionId === currentSessionId
              ? referenceNavigation.reference : null}
            onReferenceTargetHandled={clearReferenceNavigation}
          />
          {readOnly ? <div className="mt-3 border-t border-border px-4 py-3 text-sm text-muted">内心活动 · 只读。这里记录 AF 的自主探索，分享给你的消息会出现在普通会话中。</div> : <Composer
            ref={composerRef}
            draftUsageCreatedAt={active && canTrackDraft ? createdAt : undefined}
            disabled={composerDisabled}
            disabledReason={composerDisabledReason}
            startupMode={startupMode}
            sendUnavailable={sendUnavailable}
            preparationFeedback={preparing && currentSessionId && !runtimeUnavailable && !voiceBlocksText ? {
              reason: preparationFailed ? preparation.error ?? "会话准备失败" : "会话正在准备，暂时无法发送",
              failed: preparationFailed,
              retry: preparationFailed && preparation.canRetry ? () => retryComposerPreparation(currentSessionId) : undefined,
            } : undefined}
            onHeightChange={setComposerHeight}
            topSlot={<><PendingRequests key={currentSessionId} sessionId={currentSessionId} />{!showStartupWait && <ApprovalDock activity={primaryActivity} />}</>}
            onReferenceSelect={selectReference}
          />}
        </>
      )}
      </div>
    </SessionApprovalModeController>
    </LinkInteractionBoundary>
  );
}

function HomeStart({
  disabled,
  disabledReason,
  sendUnavailable,
  startupMode,
}: {
  disabled: boolean;
  disabledReason: string;
  sendUnavailable: boolean;
  startupMode?: "queue" | "unresolved" | "locked";
}) {
  return (
    <div className="grid min-h-0 flex-1 place-items-center">
      <div className={`${CHAT_CONTENT_CONTAINER_CLASS} -translate-y-10`}>
        <h1 className="mb-8 text-center text-xl font-medium text-fg">今天想和 AF 聊点什么？</h1>
        <Composer placement="inline" disabled={disabled} disabledReason={disabledReason}
          startupMode={startupMode} sendUnavailable={sendUnavailable} />
      </div>
    </div>
  );
}
