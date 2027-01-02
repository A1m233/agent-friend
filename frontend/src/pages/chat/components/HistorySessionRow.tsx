import { memo, useCallback, useRef, useState } from "react";
import { Circle, CircleAlert, Clock3, MoreVertical, ShieldAlert } from "lucide-react";
import {
  Badge,
  ContextMenu,
  ContextMenuContent,
  ContextMenuTrigger,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
  SidebarMenuAction,
  SidebarMenuButton,
  Spinner,
  TextEllipsis,
} from "@/components/ui";
import type { IMType } from "@/services";
import type { ExecutionApprovalRequest } from "@/services/api/commandRuntime";
import {
  useCommandRuntimeStore,
  useConversationStore,
  useDraftStore,
  useFilesystemApprovalsStore,
  useSessionsStore,
} from "@/stores";
import type { FilesystemApprovalEntry } from "@/stores/filesystemApprovals";
import { activeRunsBySession } from "@/stores/runPresentation";
import type { RunSnapshot } from "@/types/run";
import type { SessionSummary } from "@/types/meta";
import {
  createSessionMenuActions,
  SessionContextMenuItems,
  SessionDropdownMenuItems,
} from "./SessionActionMenuItems";

const MINUTE_MS = 60 * 1000;
const HOUR_MS = 60 * MINUTE_MS;
const DAY_MS = 24 * HOUR_MS;

export type SessionRunIndicator = "queued" | "running" | "completed" | "failed" | null;

export type SessionActionMenuSurface = "context" | "dropdown";

export interface OpenSessionActionMenu {
  sessionId: string;
  surface: SessionActionMenuSurface;
}

export function sessionRunIndicator(
  activeRun: RunSnapshot | undefined,
  unreadOutcome: "completed" | "failed" | undefined,
): SessionRunIndicator {
  if (activeRun?.status === "queued") return activeRun.origin === "human_input" ? "running" : "queued";
  if (activeRun?.status === "running") return "running";
  return unreadOutcome ?? null;
}

export function shouldShowSessionAge(
  actionVisible: boolean,
  runIndicator: SessionRunIndicator,
): boolean {
  return !actionVisible && runIndicator !== "running";
}

export function shouldClearSessionActionFocusOnOpen(clickDetail: number): boolean {
  return clickDetail > 0;
}

function formatSessionAge(input: string, now = Date.now()): string {
  const timestamp = new Date(input).getTime();
  if (!Number.isFinite(timestamp)) return "";

  const diff = Math.max(0, now - timestamp);
  if (diff < MINUTE_MS) return "刚刚";
  if (diff < HOUR_MS) return `${Math.floor(diff / MINUTE_MS)} 分钟`;
  if (diff < DAY_MS) return `${Math.floor(diff / HOUR_MS)} 小时`;
  if (diff < 30 * DAY_MS) return `${Math.floor(diff / DAY_MS)} 天`;

  return new Intl.DateTimeFormat("zh-CN", {
    month: "numeric",
    day: "numeric",
  }).format(timestamp);
}

function labelOfIMType(imType: IMType): string {
  return { qq: "QQ Bot" }[imType] ?? imType;
}

// Both stores replace the record on change. Share one index across visible
// rows and let the old index disappear with its source snapshot.
function pendingRuns<T>(pendingId: (entry: T) => string | undefined) {
  const indexes = new WeakMap<Record<string, T>, Set<string>>();
  return (snapshot: Record<string, T>, runId: string) => {
    let runs = indexes.get(snapshot);
    if (!runs) {
      runs = new Set();
      for (const entry of Object.values(snapshot)) {
        const id = pendingId(entry);
        if (id) runs.add(id);
      }
      indexes.set(snapshot, runs);
    }
    return runs.has(runId);
  };
}

const pendingFile = pendingRuns<FilesystemApprovalEntry>((entry) =>
  entry.status === "pending" || entry.status === "submitting" ? entry.request.run_id : undefined,
);
const pendingCommand = pendingRuns<ExecutionApprovalRequest>((entry) =>
  entry.status === "pending" ? entry.run_id : undefined,
);

interface HistorySessionRowProps {
  session: SessionSummary;
  active: boolean;
  now: number;
  openMenu: OpenSessionActionMenu | null;
  onMenuChange: (sessionId: string, surface: SessionActionMenuSurface, open: boolean) => void;
  onOpen: (sessionId: string) => void;
  onRename: (sessionId: string, title: string) => void;
  onArchive: (session: { sessionId: string; title: string }) => void;
}

export const HistorySessionRow = memo(function HistorySessionRow({
  session, active, now, openMenu, onMenuChange, onOpen, onRename, onArchive,
}: HistorySessionRowProps) {
  const sessionId = session.session_id;
  const ageText = formatSessionAge(session.updated_at || session.created_at, now);
  const title = session.title || "新对话";
  const boundIMTypes = useSessionsStore((s) => s.imTypesBySession[sessionId]);
  const activeRun = useConversationStore((s) => activeRunsBySession(s.runSnapshots).get(sessionId));
  const unreadOutcome = useConversationStore((s) => s.unreadRunOutcomeBySession[sessionId]);
  const runIndicator = sessionRunIndicator(activeRun, unreadOutcome);
  const awaitingFile = useFilesystemApprovalsStore((s) =>
    Boolean(activeRun && pendingFile(s.entries, activeRun.run_id)),
  );
  const awaitingCommand = useCommandRuntimeStore((s) =>
    Boolean(activeRun && pendingCommand(s.approvals, activeRun.run_id)),
  );
  const awaitingApproval = awaitingFile || awaitingCommand;
  const hasDraft = useDraftStore((s) => {
    const draft = s.workspaces[sessionId];
    return Boolean(draft?.text || draft?.attachments.length || draft?.references.length);
  });
  const sessionActions = createSessionMenuActions({
    sessionId, title, hasActiveRun: Boolean(activeRun), hasDraft,
  }, {
    rename: () => onRename(sessionId, title),
    archive: () => onArchive({ sessionId, title }),
  });

  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const pointerContextMenu = useRef<string | null>(null);
  const suppressNextActionFocus = useRef(false);
  const ownMenu = openMenu?.sessionId === sessionId ? openMenu.surface : null;
  const actionVisible = Boolean(ownMenu || (!openMenu && (hovered || focused)));
  const menuAnchor = useCallback((element: HTMLDivElement | null) => {
    // Eviction can unmount a trigger without a close event from its menu.
    if (!element && ownMenu) onMenuChange(sessionId, ownMenu, false);
  }, [sessionId, ownMenu, onMenuChange]);

  return (
    <div
      ref={ownMenu ? menuAnchor : undefined}
      onPointerEnter={() => setHovered(true)}
      onPointerLeave={() => setHovered(false)}
      onFocus={() => setFocused(true)}
      onBlur={(event) => {
        const next = event.relatedTarget;
        if (next instanceof Node && event.currentTarget.contains(next)) return;
        setFocused(false);
      }}
    >
      <ContextMenu
        open={ownMenu === "context"}
        onOpenChange={(open) =>
          onMenuChange(sessionId, "context", open)
        }
      >
        <ContextMenuTrigger asChild>
          <SidebarMenuButton
            isActive={active}
            className="px-2 text-sm font-normal focus-visible:ring-inset data-[active=true]:bg-accent/10 data-[active=true]:font-medium transition-none"
            onContextMenu={(event) => {
              pointerContextMenu.current =
                event.button === 2 ? sessionId : null;
            }}
            onClick={(event) => {
              if (shouldClearSessionActionFocusOnOpen(event.detail)) {
                setFocused(false);
              }
              onOpen(sessionId);
            }}
          >
            <div className="flex min-w-0 flex-1 items-center justify-between gap-2">
              <span className="flex min-w-0 flex-1 items-center gap-2">
                <TextEllipsis
                  className="min-w-0 flex-1"
                  tooltipContentClassName="translate-x-2"
                  tooltipDelayMs={500}
                  tooltipSide="right"
                >
                  {title}
                </TextEllipsis>
                {boundIMTypes?.map((imType) => (
                  <Badge
                    key={imType}
                    variant="secondary"
                    className="px-1.5 py-0 font-normal text-muted"
                  >
                    IM · {labelOfIMType(imType)}
                  </Badge>
                ))}
              </span>
              {!actionVisible && awaitingApproval ? (
                <span
                  className="flex shrink-0 items-center gap-1 text-xs text-warning"
                  title="等待文件授权"
                >
                  <ShieldAlert className="size-3" aria-hidden="true" />
                  等待授权
                </span>
              ) : null}
              {!actionVisible && !awaitingApproval && runIndicator === "running" ? (
                <span title="正在处理" aria-label="正在处理">
                  <Spinner className="size-3 text-accent" />
                </span>
              ) : null}
              {!actionVisible && !awaitingApproval && runIndicator === "queued" ? (
                <Clock3
                  className="size-3 shrink-0 text-muted"
                  aria-label="等待处理"
                />
              ) : null}
              {!actionVisible && !awaitingApproval && runIndicator === "failed" ? (
                <CircleAlert
                  className="size-3 shrink-0 text-danger"
                  aria-label="处理失败"
                />
              ) : null}
              {!actionVisible && !awaitingApproval && runIndicator === "completed" ? (
                <Circle
                  className="size-2 shrink-0 fill-accent text-accent"
                  aria-label="有新回复"
                />
              ) : null}
              {shouldShowSessionAge(actionVisible, runIndicator) && ageText ? (
                <span
                  className="shrink-0 tabular-nums text-xs text-muted"
                  title={ageText}
                >
                  {ageText}
                </span>
              ) : null}
            </div>
          </SidebarMenuButton>
        </ContextMenuTrigger>
        <ContextMenuContent
          onCloseAutoFocus={(event) => {
            if (pointerContextMenu.current !== sessionId) return;
            pointerContextMenu.current = null;
            event.preventDefault();
            setFocused(false);
          }}
          onClick={(event) => event.stopPropagation()}
        >
          <SessionContextMenuItems actions={sessionActions} />
        </ContextMenuContent>
      </ContextMenu>
      {actionVisible ? (
        <DropdownMenu
          open={ownMenu === "dropdown"}
          onOpenChange={(open) => {
            onMenuChange(
              sessionId,
              "dropdown",
              open,
            );
            if (!open) {
              setFocused(false);
            }
          }}
        >
          <DropdownMenuTrigger asChild>
            <SidebarMenuAction
              aria-label={`打开 ${title} 的更多操作`}
              onClick={(event) => {
                event.stopPropagation();
              }}
            >
              <MoreVertical />
            </SidebarMenuAction>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            side="right"
            align="start"
            onCloseAutoFocus={(event) => {
              if (!suppressNextActionFocus.current) return;
              suppressNextActionFocus.current = false;
              event.preventDefault();
            }}
            onInteractOutside={() => {
              suppressNextActionFocus.current = true;
              setHovered(false);
              setFocused(false);
            }}
            onClick={(event) => event.stopPropagation()}
          >
            <SessionDropdownMenuItems actions={sessionActions} />
          </DropdownMenuContent>
        </DropdownMenu>
      ) : null}
    </div>
  );
});
