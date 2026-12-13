import { useEffect } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { toast } from "sonner";
import { Button } from "@/components/ui";
import { ModelResponseStatus } from "./ModelResponseStatus";
import { CopyMessageButton } from "./CopyMessageButton";
import { useModelCatalogStore } from "@/lib/model-config";
import { useComposerSessionStore } from "@/stores/composerSession";
import { useConnectionStore } from "@/stores/connection";
import { useConversationStore } from "@/stores/conversation";
import { useStartupChatTargetStore } from "@/stores/startupChatTarget";
import {
  advanceStartupText, dismissStartupText, failWaitingText,
  restoreStartupDraft, startupWorkspace, useStartupTextStore, type StartupText,
} from "@/stores/startupText";
import { isTauri } from "@/utils/tauri";

type ServiceSnapshot = { service: string; phase: string; error?: { message?: string } | null };

function watchBridgeFailure(entry: StartupText) {
  let active = true;
  let events = 0;
  const apply = (snapshot: ServiceSnapshot) => {
    if (active && snapshot.service === "bridge" && ["blocked", "unavailable", "failed"].includes(snapshot.phase)) {
      failWaitingText(entry, snapshot.error?.message || "对话服务启动失败");
    }
  };
  const subscription = listen<ServiceSnapshot>("runtime-service://changed", ({ payload }) => {
    if (payload.service === "bridge") { events++; apply(payload); }
  });
  void subscription.then(async () => {
    if (!active) return;
    const before = events;
    const snapshot = await invoke<ServiceSnapshot>("get_runtime_service_snapshot", { service: "bridge" });
    if (before === events) apply(snapshot);
  }).catch(() => {});
  return () => { active = false; void subscription.then((unlisten) => unlisten()).catch(() => {}); };
}

export function useStartupTextMode() {
  const { available, entry } = useStartupTextStore();
  const { target, restoringSessionId, restoreRejected } = useStartupChatTargetStore();
  const online = useConnectionStore((state) => state.status === "online");
  const catalog = useModelCatalogStore((state) => state.catalog);
  const error = useModelCatalogStore((state) => state.error);
  const current = useConversationStore((state) => state.currentSessionId);
  const calibration = useConversationStore((state) => state.runCalibrationPhase);
  const runtime = useConversationStore((state) => state.runtimeInstanceId);
  const preparation = useComposerSessionStore();
  const resolved = target.kind === "new" ? current === null : target.kind === "existing" && target.sessionId === current;
  // A compatible older Bridge can still handle a freshly clicked normal input
  // after the original session has opened. A queued consent always stays guarded.
  const openedLegacy = !restoringSessionId && !restoreRejected && current !== null && preparation.phase === "ready"
    && preparation.configuration?.session_id === current && !preparation.configuration.read_only
    && !preparation.configuration.supports_input_target;
  const ready = (resolved || openedLegacy) && online && catalog && calibration === "ready" &&
    (target.kind === "new" || (preparation.sessionId === current && preparation.phase === "ready"));
  useEffect(() => {
    if (available && !entry && ready) useStartupTextStore.setState({ available: false });
    else if (entry?.phase === "waiting") void advanceStartupText();
  }, [available, entry, ready, online, catalog, error, calibration, runtime, preparation, target, restoringSessionId]);
  useEffect(() => {
    if (isTauri() && !online && entry?.phase === "waiting") return watchBridgeFailure(entry);
  }, [entry, online]);
  if (entry && ["waiting", "submitting", "unknown", "received"].includes(entry.phase) &&
      (entry.target === target || entry.sessionId === current)) return "locked";
  if (!resolved && available) return "unresolved";
  return available && !entry && !ready ? "queue" : undefined;
}

/** A matching ID alone is insufficient after deletion or a second New action. */
export function useStartupPresentation() {
  const entry = useStartupTextStore((state) => state.entry);
  const target = useStartupChatTargetStore((state) => state.target);
  const current = useConversationStore((state) => state.currentSessionId);
  const opening = entry?.openingCreatedAt && current === entry.sessionId
    && target.kind === "existing" && target.createdAt === entry.openingCreatedAt && target.sessionId === current;
  const visible = entry && (opening || startupWorkspace(entry, target, current));
  return { visible: visible ? entry : null, detached: !visible ? entry : null };
}

/** Pending input uses the same reply indicator as ordinary input, in its original view only. */
export function StartupTextFeedback({ entry, showWait = true, detached = false }: {
  entry: StartupText;
  showWait?: boolean;
  detached?: boolean;
}) {
  const recoverable = entry.phase === "failed";
  if (entry.phase === "waiting" || entry.phase === "submitting" || (entry.phase === "received" && !entry.reason)) {
    if (detached || !showWait) return null;
    return (
      <div data-startup-delivery={entry.phase} data-startup-reply-waiting className="py-2">
        <ModelResponseStatus label="正在准备回复…" />
      </div>
    );
  }
  return (
    <div role="status" data-startup-delivery={entry.phase}
      className="flex flex-wrap items-center justify-end gap-2 text-xs text-muted">
      <span>{detached ? "原对话 · " : ""}{entry.phase === "unknown" ? "尚未确认是否送达"
        : entry.reason ?? "消息未发送"}</span>
      {entry.phase === "unknown" && <Button size="xs" variant="link" onClick={() => {
        void useConversationStore.getState().retryInput(entry.messageId);
      }}>核对原请求</Button>}
      {recoverable && !detached && <Button size="xs" variant="link" onClick={() => {
        if (!restoreStartupDraft()) toast.info("请先保留或清空当前草稿。");
      }}>取回草稿</Button>}
      {detached && <CopyMessageButton copyText={entry.text} />}
      {(recoverable || entry.phase === "received") &&
        <Button size="xs" variant="ghost" onClick={dismissStartupText}>关闭</Button>}
    </div>
  );
}
