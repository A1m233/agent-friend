import { InnerActivityIcon } from "@/components/app/InnerActivityIcon";
import { openInnerActivity } from "@/lib/open-inner-activity";
import { useCallback, useEffect, useMemo, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import {
  Brain,
  Clock3,
  ListTodo,
  Plug,
  Search,
  Settings,
  SquarePen,
} from "lucide-react";
import { useKBar } from "kbar";
import {
  ConfirmDialog,
  Input,
  Sidebar,
  SidebarContent,
  SidebarGroup,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui";
import { sessionsApi } from "@/services";
import {
  useConnectionStore,
  useConversationStore,
  useSessionsStore,
} from "@/stores";
import { activeRunsBySession } from "@/stores/runPresentation";
import { activeDirectory, useDirectoryWindow } from "@/stores/sessionDirectory";
import { SessionWindow } from "@/components/session-directory/SessionWindow";
import { isTauri } from "@/utils/tauri";
import {
  useWorkspaceNavigationStore,
  type WorkspaceTarget,
} from "@/lib/workspace/navigation";
import {
  HistorySessionRow,
  type OpenSessionActionMenu,
  type SessionActionMenuSurface,
} from "./HistorySessionRow";
import { HistorySidebarStatus } from "./HistorySidebarStatus";
import { useStartupChatTargetStore } from "@/stores/startupChatTarget";
import { refreshVisibleSessions } from "@/stores/sessions";

const WINDOW_SHOWN_EVENT = "window://shown";
const MINUTE_MS = 60 * 1000;
const NAVIGATION_BUTTON_CLASS =
  "px-2 text-sm font-normal data-[active=true]:bg-bg data-[active=true]:font-medium transition-none";

interface MissingCurrentSessionResetInput {
  sessionsLoaded: boolean;
  currentSessionId: string | null;
  sessionIds: string[];
  streaming: boolean;
  historyLoading: boolean;
  messageCount: number;
  detachedSessionId: string | null;
}

export function resolveOpenSessionActionMenu(
  current: OpenSessionActionMenu | null,
  sessionId: string,
  surface: SessionActionMenuSurface,
  open: boolean,
): OpenSessionActionMenu | null {
  if (open) return { sessionId, surface };
  return current?.sessionId === sessionId && current.surface === surface ? null : current;
}

export function shouldRequestSessionOpen({
  currentSessionId,
  targetSessionId,
  currentSessionReady,
}: {
  currentSessionId: string | null;
  targetSessionId: string;
  currentSessionReady: boolean;
}): boolean {
  return currentSessionId !== targetSessionId || !currentSessionReady;
}

export function shouldResetMissingCurrentSession({
  sessionsLoaded,
  currentSessionId,
  sessionIds,
  streaming,
  historyLoading,
  messageCount,
  detachedSessionId,
}: MissingCurrentSessionResetInput): boolean {
  if (!sessionsLoaded || !currentSessionId) return false;
  if (sessionIds.includes(currentSessionId)) return false;
  if (detachedSessionId === currentSessionId) return false;
  if (streaming || historyLoading) return false;
  return messageCount === 0;
}

export function isNewConversationNavigationActive(
  target: WorkspaceTarget,
  currentSessionId: string | null,
): boolean {
  return target === "chat" && currentSessionId === null;
}

export function isSessionNavigationActive(
  target: WorkspaceTarget,
  currentSessionId: string | null,
  sessionId: string,
): boolean {
  return target === "chat" && currentSessionId === sessionId;
}

/**
 * 历史会话侧栏：列表展示 + 切换（R-M3.4）。bridge 为真相源，列表来自 sessions store。
 * 用 shadcn Sidebar（collapsible="none" 固定面板）；会话项 = SidebarMenuButton（isActive 高亮）。
 * 外层需由 ChatApp 套 SidebarProvider。
 *
 * **18 改连接状态驱动 refresh**：原 mount-only refresh 在 dev cold start 时 bridge 还没
 * ready → fetch 失败 list 留空；之后 bridge 起来也不会重拉。改为 status === "online" 时
 * refresh，让连接 unknown→online / offline→online 转换都自动重拉历史列表。
 */
export function HistorySidebar({
  memoryInspectorEnabled,
  onNewConversation,
}: {
  memoryInspectorEnabled: boolean;
  onNewConversation: () => void;
}) {
  const list = useSessionsStore((s) => s.list);
  const directory = useDirectoryWindow(activeDirectory);
  const refresh = useSessionsStore((s) => s.refresh);
  const renameSession = useSessionsStore((s) => s.rename);
  const archiveSession = useSessionsStore((s) => s.archive);
  const sessionsLoaded = useSessionsStore((s) => s.loaded);
  const sessionsLoading = useSessionsStore((s) => s.loading);
  const sessionsError = useSessionsStore((s) => s.error);
  const status = useConnectionStore((s) => s.status);
  const currentSessionId = useConversationStore((s) => s.currentSessionId);
  const viewingInner = useConversationStore((s) => Boolean(s.currentSessionId && s.readOnlySessionIds?.[s.currentSessionId]));
  const streaming = useConversationStore((s) =>
    s.runCalibrationPhase !== "ready" || Boolean(s.currentSessionId && activeRunsBySession(s.runSnapshots).has(s.currentSessionId)),
  );
  const historyLoading = useConversationStore((s) => s.historyLoading);
  const messageCount = useConversationStore((s) => s.messages.length);
  const currentSessionViewAvailable = useConversationStore((s) =>
    Boolean(s.currentSessionId && s.sessionViews[s.currentSessionId]),
  );
  const detachedSessionId = useConversationStore((s) => s.detachedSessionId);
  const openSession = useConversationStore((s) => s.openSession);
  const newSession = useConversationStore((s) => s.newSession);
  const windowIds = useMemo(() => list.map((row) => row.session_id), [list]);
  const [renamingSession, setRenamingSession] = useState<{
    sessionId: string;
    title: string;
  } | null>(null);
  const [renameText, setRenameText] = useState("");
  const [renamePending, setRenamePending] = useState(false);
  const [archivingSession, setArchivingSession] = useState<{
    sessionId: string;
    title: string;
  } | null>(null);
  const [archivePending, setArchivePending] = useState(false);
  const [openActionMenu, setOpenActionMenu] = useState<OpenSessionActionMenu | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const restoringId = useStartupChatTargetStore((state) => state.restoringSessionId);
  const { query: searchPalette } = useKBar();
  const workspaceTarget = useWorkspaceNavigationStore((state) => state.target);
  const navigateWorkspace = useWorkspaceNavigationStore((state) => state.navigate);
  const searchShortcutLabel = /Mac|iPod|iPhone|iPad/.test(navigator.platform)
    ? "⌘+Shift+F"
    : "Ctrl+Shift+F";

  const handleOpenSession = useCallback(
    (sessionId: string) => {
      navigateWorkspace("chat");
      if (!shouldRequestSessionOpen({
        currentSessionId,
        targetSessionId: sessionId,
        currentSessionReady: restoringId !== sessionId && (currentSessionViewAvailable || historyLoading || streaming),
      })) {
        return;
      }
      void openSession(sessionId);
    },
    [
      currentSessionId,
      currentSessionViewAvailable,
      restoringId,
      historyLoading,
      navigateWorkspace,
      openSession,
      streaming,
    ],
  );

  const handleOpenRename = useCallback((sessionId: string, title: string) => {
    setRenamingSession({ sessionId, title });
    setRenameText(title);
  }, []);

  const handleSessionActionMenuOpenChange = useCallback(
    (sessionId: string, surface: SessionActionMenuSurface, open: boolean) => {
      setOpenActionMenu((current) => {
        return resolveOpenSessionActionMenu(current, sessionId, surface, open);
      });
    },
    [],
  );

  const handleConfirmRename = useCallback(() => {
    const target = renamingSession;
    const nextTitle = renameText.trim();
    if (!target || !nextTitle) return;

    setRenamePending(true);
    void renameSession(target.sessionId, nextTitle).then((ok) => {
      setRenamePending(false);
      if (ok) {
        setRenamingSession(null);
        setRenameText("");
      }
    });
  }, [renameSession, renameText, renamingSession]);

  const handleConfirmArchive = useCallback(() => {
    const target = archivingSession;
    if (!target) return;

    setArchivePending(true);
    void archiveSession(target.sessionId).then((ok) => {
      setArchivePending(false);
      if (ok) {
        if (target.sessionId === useConversationStore.getState().currentSessionId) {
          newSession();
        }
        setArchivingSession(null);
      }
    });
  }, [archiveSession, archivingSession, newSession]);

  useEffect(() => {
    if (status === "online") {
      void refreshVisibleSessions();
    }
  }, [status]);

  useEffect(() => {
    if (status !== "online") return;

    const refreshList = () => {
      const time = Date.now();
      setNow((previous) => Math.floor(previous / MINUTE_MS) === Math.floor(time / MINUTE_MS) ? previous : time);
      void refreshVisibleSessions();
    };
    const refreshListWhenVisible = () => {
      if (document.visibilityState === "visible") refreshList();
    };
    window.addEventListener("focus", refreshList);
    document.addEventListener("visibilitychange", refreshListWhenVisible);

    const unlistenShown = isTauri() ? listen(WINDOW_SHOWN_EVENT, refreshList) : null;

    return () => {
      window.removeEventListener("focus", refreshList);
      document.removeEventListener("visibilitychange", refreshListWhenVisible);
      void unlistenShown?.then((unlisten) => unlisten());
    };
  }, [status]);

  const shouldReset = useMemo(() => shouldResetMissingCurrentSession({
    sessionsLoaded, currentSessionId, sessionIds: windowIds, streaming,
    historyLoading, messageCount, detachedSessionId,
  }), [sessionsLoaded, currentSessionId, windowIds, streaming, historyLoading, messageCount, detachedSessionId]);
  useEffect(() => {
    if (!shouldReset || !currentSessionId || restoringId === currentSessionId) return;
    // Leaving the page window is not evidence of deletion. Confirm with the
    // target itself, once per membership change rather than on every page.
    const controller = new AbortController();
    const reset = () => {
      if (!controller.signal.aborted && useConversationStore.getState().currentSessionId === currentSessionId
          && !useStartupChatTargetStore.getState().restoringSessionId) newSession();
    };
    void sessionsApi.composer(currentSessionId, controller.signal).then((config) => {
      if (config.navigation_visible === false) reset();
    }).catch((error: { status?: number } | null) => {
      if (error?.status === 404) reset();
    });
    return () => controller.abort();
  }, [shouldReset, restoringId, currentSessionId, newSession]);

  useEffect(() => {
    if (list.length === 0) return;

    const updateNow = () => setNow(Date.now());
    const delayToNextMinute = MINUTE_MS - (Date.now() % MINUTE_MS);
    let interval: number | undefined;
    const timeout = window.setTimeout(() => {
      updateNow();
      interval = window.setInterval(updateNow, MINUTE_MS);
    }, delayToNextMinute);

    return () => {
      window.clearTimeout(timeout);
      if (interval !== undefined) window.clearInterval(interval);
    };
  }, [list.length]);

  return (
    <Sidebar collapsible="none" className="border-r border-border gap-1">
      <SidebarHeader>
        <SidebarMenu>
          <SidebarMenuItem>
            <SidebarMenuButton
              className="border border-border bg-bg text-muted shadow-sm hover:bg-surface hover:text-fg"
              onClick={() => searchPalette.toggle()}
            >
              <Search />
              <span className="flex min-w-0 flex-1 items-center justify-between gap-1">
                <span className="truncate">搜索全部对话</span>
                <kbd className="shrink-0 rounded border border-border bg-surface px-1.5 py-0.5 text-xs text-muted">
                  {searchShortcutLabel}
                </kbd>
              </span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              isActive={isNewConversationNavigationActive(workspaceTarget, currentSessionId)}
              className={NAVIGATION_BUTTON_CLASS}
              onClick={onNewConversation}
            >
              <SquarePen />
              <span>新对话</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton isActive={workspaceTarget === "chat" && viewingInner} className={NAVIGATION_BUTTON_CLASS} onClick={() => void openInnerActivity()}>
              <InnerActivityIcon /><span>内心活动</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              isActive={workspaceTarget === "todos"}
              className={NAVIGATION_BUTTON_CLASS}
              onClick={() => navigateWorkspace("todos")}
            >
              <ListTodo />
              <span>待办</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              isActive={workspaceTarget === "scheduled-tasks"}
              className={NAVIGATION_BUTTON_CLASS}
              onClick={() => navigateWorkspace("scheduled-tasks")}
            >
              <Clock3 />
              <span>定时任务</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              isActive={workspaceTarget === "im-connect"}
              className={NAVIGATION_BUTTON_CLASS}
              onClick={() => navigateWorkspace("im-connect")}
            >
              <Plug />
              <span>IM 接入</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          <SidebarMenuItem>
            <SidebarMenuButton
              isActive={workspaceTarget === "settings"}
              className={NAVIGATION_BUTTON_CLASS}
              onClick={() => navigateWorkspace("settings")}
            >
              <Settings />
              <span>设置</span>
            </SidebarMenuButton>
          </SidebarMenuItem>
          {memoryInspectorEnabled ? (
            <SidebarMenuItem>
              <SidebarMenuButton
                isActive={workspaceTarget === "memory-inspector"}
                className={NAVIGATION_BUTTON_CLASS}
                onClick={() => navigateWorkspace("memory-inspector")}
              >
                <Brain />
                <span>记忆面板</span>
              </SidebarMenuButton>
            </SidebarMenuItem>
          ) : null}
        </SidebarMenu>
      </SidebarHeader>
      <SidebarContent className="overflow-hidden">
        <SidebarGroup className="min-h-0 flex-1">
          <SidebarGroupLabel className="text-sm font-normal">对话</SidebarGroupLabel>
          <SessionWindow
            className="-mr-2 min-h-0 flex-1"
            aria-label="对话历史"
            items={list}
            directory={directory}
            estimateSize={36}
            sidebar
            empty={(
              <HistorySidebarStatus
                loaded={sessionsLoaded}
                loading={sessionsLoading}
                error={sessionsError}
                status={status}
                onRetry={() => void refresh()}
              />
            )}
            renderRow={(session) => (
              <HistorySessionRow
                session={session}
                now={now}
                active={isSessionNavigationActive(workspaceTarget, currentSessionId, session.session_id)}
                openMenu={openActionMenu}
                onMenuChange={handleSessionActionMenuOpenChange}
                onOpen={handleOpenSession}
                onRename={handleOpenRename}
                onArchive={setArchivingSession}
              />
            )}
          />
        </SidebarGroup>
      </SidebarContent>
      <ConfirmDialog
        open={renamingSession !== null}
        title="重命名对话"
        confirmLabel="保存"
        cancelLabel="取消"
        loading={renamePending}
        disabled={!renameText.trim()}
        onCancel={() => {
          if (renamePending) return;
          setRenamingSession(null);
          setRenameText("");
        }}
        onConfirm={handleConfirmRename}
      >
        <Input
          autoFocus
          value={renameText}
          maxLength={80}
          aria-label="对话名称"
          onChange={(event) => setRenameText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") handleConfirmRename();
          }}
        />
      </ConfirmDialog>
      <ConfirmDialog
        open={archivingSession !== null}
        title="归档对话？"
        description={
          archivingSession
            ? `“${archivingSession.title}” 会从侧栏移除，可在设置中心的已归档对话中找回。`
            : undefined
        }
        confirmLabel="归档"
        cancelLabel="取消"
        loading={archivePending}
        onCancel={() => {
          if (archivePending) return;
          setArchivingSession(null);
        }}
        onConfirm={handleConfirmArchive}
      />
    </Sidebar>
  );
}
