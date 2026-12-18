import {
  Activity,
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useState,
  type CSSProperties,
  type ReactNode,
} from "react";
import { invoke } from "@tauri-apps/api/core";
import { startConnectionMonitor } from "@/stores/connection";
import { SidebarProvider, Spinner } from "@/components/ui";
import {
  startSessionSyncSubscriber,
  startCommandRuntimeSync,
  useCommandRuntimeStore,
  startFilesystemApprovalSync,
  startRuntimeCredentialSync,
  useFilesystemApprovalsStore,
  useConnectionStore,
  useConversationStore,
} from "@/stores";
import {
  publishActiveChatSession,
  subscribeActiveChatSessionRequests,
} from "@/lib/active-chat-session";
import { HistorySidebar } from "./components/HistorySidebar";
import { useStartupChatRestore } from "./useStartupChatRestore";
import { useStartupChatTargetStore } from "@/stores/startupChatTarget";
import { useStartupTextStore } from "@/stores/startupTextState";
import { GlobalConversationSearchProvider } from "./components/GlobalConversationSearch";
import { defaultModelRuntimeConfig, useModelCatalogStore } from "@/lib/model-config";
import { startDesktopPresenceReporter } from "@/lib/desktop-presence";
import { retainSessionUsage } from "@/services/sessionUsage";
import {
  startWorkspaceNavigationSync,
  useWorkspaceNavigationStore,
} from "@/lib/workspace/navigation";
import { ChatContentSurface } from "./components/ChatContentSurface";
import { toast } from "sonner";
import { recordStartupMilestone } from "@/lib/startup-evidence";

const SettingsApp = lazy(() =>
  import("@/pages/settings/App").then((module) => ({ default: module.SettingsApp })),
);
const TodosApp = lazy(() =>
  import("@/pages/todos/App").then((module) => ({ default: module.TodosApp })),
);
const ScheduledTasksApp = lazy(() =>
  import("@/pages/scheduled-tasks/App").then((module) => ({ default: module.ScheduledTasksApp })),
);
const IMConnectPanel = lazy(() =>
  import("@/components/im/IMConnectPanel").then((module) => ({
    default: module.IMConnectPanel,
  })),
);
const MemoryInspectorApp = lazy(() =>
  import("@/pages/memory-inspector/App").then((module) => ({
    default: module.MemoryInspectorApp,
  })),
);

function activeChatSelection() {
  const { currentSessionId: sessionId } = useConversationStore.getState();
  const { target } = useStartupChatTargetStore.getState();
  const pending = useStartupTextStore.getState().entry;
  if (target.kind === "new" && !sessionId && pending?.target !== target) {
    return { sessionId, newSession: true };
  }
  const createdAt = target.kind === "existing" && target.sessionId === sessionId ? target.createdAt : undefined;
  return { sessionId, createdAt };
}

/**
 * 093 · 统一主窗口：左侧工作区导航 + 右侧平级内容 surface。
 */
export function ChatApp() {
  useEffect(() => recordStartupMilestone("root-committed"), []);
  const status = useConnectionStore((s) => s.status);
  useStartupChatRestore(status);
  const startupTarget = useStartupChatTargetStore((state) => state.target);
  const currentSessionId = useConversationStore((s) => s.currentSessionId);
  const newSession = useConversationStore((s) => s.newSession);
  const openSession = useConversationStore((s) => s.openSession);
  const resolveNewConversationDraftRuntimeConfig = useConversationStore(
    (s) => s.resolveNewConversationDraftRuntimeConfig,
  );
  const loadModelCatalog = useModelCatalogStore((state) => state.load);
  const target = useWorkspaceNavigationStore((state) => state.target);
  const navigateWorkspace = useWorkspaceNavigationStore((state) => state.navigate);
  const visitedTargets = useWorkspaceNavigationStore((state) => state.visitedTargets);
  const chatNavigation = useWorkspaceNavigationStore((state) => state.chatNavigation);
  const settingsNavigation = useWorkspaceNavigationStore(
    (state) => state.settingsNavigation,
  );
  const [memoryInspectorEnabled, setMemoryInspectorEnabled] = useState(import.meta.env.DEV);
  const startNewConversation = useCallback(() => {
    navigateWorkspace("chat");
    newSession();
  }, [navigateWorkspace, newSession]);

  useEffect(() => {
    if (status === "online") {
      void loadModelCatalog().then(resolveNewConversationDraftRuntimeConfig).then(() => {
        if (useModelCatalogStore.getState().catalog) recordStartupMilestone("models-ready");
      });
    }
  }, [loadModelCatalog, resolveNewConversationDraftRuntimeConfig, status]);

  useEffect(startConnectionMonitor, []);

  useEffect(() => startSessionSyncSubscriber(), []);
  useEffect(() => startRuntimeCredentialSync(), []);
  useEffect(() => startWorkspaceNavigationSync(), []);

  useEffect(() => {
    const request = chatNavigation?.chat;
    if (request?.newConversation) {
      startNewConversation();
      const selected = request.onboardingModel;
      if (selected) {
        void useConversationStore.getState().selectRuntimeConfig({
          model: selected.model,
          reasoningPreset: selected.reasoningPreset ?? defaultModelRuntimeConfig(selected.model).reasoningPreset,
        }).then((result) => {
          if (result.status === "failed") toast.error(result.error.friendly);
        });
      }
    } else if (request?.sessionId) {
      void openSession(request.sessionId, { failureMode: "previous" }).then((opened) => {
        if (!opened && useWorkspaceNavigationStore.getState().chatNavigation === chatNavigation) {
          toast.error("暂时无法打开这条提醒对应的会话，请稍后再试。");
        }
      });
    }
  }, [chatNavigation, startNewConversation, openSession]);

  useEffect(() => {
    void invoke<{ memoryInspector: boolean }>("get_local_capabilities")
      .then((capabilities) => setMemoryInspectorEnabled(capabilities.memoryInspector))
      .catch(() => setMemoryInspectorEnabled(false));
  }, []);

  useEffect(() => {
    if (status !== "online") {
      useFilesystemApprovalsStore.getState().markDisconnected();
      useCommandRuntimeStore.getState().markDisconnected();
      return;
    }
    const stopFilesystem = startFilesystemApprovalSync();
    const stopCommands = startCommandRuntimeSync();
    return () => {
      stopFilesystem();
      stopCommands();
    };
  }, [status]);

  useEffect(() => subscribeActiveChatSessionRequests(activeChatSelection), []);

  useEffect(() => {
    void publishActiveChatSession(activeChatSelection());
  }, [currentSessionId, startupTarget]);

  useEffect(
    () => status === "online" ? retainSessionUsage(currentSessionId) : undefined,
    [currentSessionId, status],
  );

  useEffect(
    () => startDesktopPresenceReporter(
      () => useConversationStore.getState().currentSessionId,
    ),
    [],
  );

  return (
    <SidebarProvider
      className="h-screen bg-bg text-fg"
      style={{ "--sidebar-width": "15rem" } as CSSProperties}
    >
      <GlobalConversationSearchProvider>
        <HistorySidebar
          memoryInspectorEnabled={memoryInspectorEnabled}
          onNewConversation={startNewConversation}
        />
        <div className="relative min-w-0 flex-1 overflow-hidden bg-bg text-fg">
          <WorkspaceSurface active={target === "chat"} startupTarget={startupTarget}>
            <ChatContentSurface active={target === "chat"} />
          </WorkspaceSurface>
          {visitedTargets.includes("settings") ? (
            <WorkspaceSurface active={target === "settings"}>
              <SettingsApp navigation={settingsNavigation} />
            </WorkspaceSurface>
          ) : null}
          {visitedTargets.includes("todos") ? (
            <WorkspaceSurface active={target === "todos"}>
              <TodosApp active={target === "todos"} />
            </WorkspaceSurface>
          ) : null}
          {visitedTargets.includes("scheduled-tasks") ? (
            <WorkspaceSurface active={target === "scheduled-tasks"}>
              <ScheduledTasksApp active={target === "scheduled-tasks"} />
            </WorkspaceSurface>
          ) : null}
          {visitedTargets.includes("im-connect") ? (
            <WorkspaceSurface active={target === "im-connect"}>
              <IMConnectPanel active={target === "im-connect"} />
            </WorkspaceSurface>
          ) : null}
          {memoryInspectorEnabled && visitedTargets.includes("memory-inspector") ? (
            <WorkspaceSurface active={target === "memory-inspector"}>
              <MemoryInspectorApp />
            </WorkspaceSurface>
          ) : null}
        </div>
      </GlobalConversationSearchProvider>
    </SidebarProvider>
  );
}

function WorkspaceSurface({
  active,
  children,
  startupTarget,
}: {
  active: boolean;
  startupTarget?: ReturnType<typeof useStartupChatTargetStore.getState>["target"];
  children: ReactNode;
}) {
  return (
    <Activity mode={active ? "visible" : "hidden"}>
      <section className="absolute inset-0 min-h-0 min-w-0 overflow-hidden"
        data-startup-target={startupTarget?.kind}
        data-startup-target-session-id={startupTarget?.kind === "existing" ? startupTarget.sessionId : undefined}>
        <Suspense fallback={<WorkspaceSurfaceLoading />}>{children}</Suspense>
      </section>
    </Activity>
  );
}

function WorkspaceSurfaceLoading() {
  return (
    <div className="flex h-full items-center justify-center text-muted" role="status">
      <Spinner />
      <span className="ml-2 text-sm">正在打开...</span>
    </div>
  );
}
