import type { SocialAuthRequestSnapshot } from "@/services";
import type { ChatMessage, ModelResponseProgress, ToolBlock } from "@/types/chat";
import type { SessionRunPresentation } from "@/stores/runPresentation";
import { activeRunActivityMessage, isActiveRunMessage } from "@/stores/runPresentation";
import { timelineChanges } from "@/stores/messageReplacements";
import { timelineLookup } from "@/stores/timelineLookup";
import type { PendingApproval, RunningCommand } from "./approvalCandidates";

const ACTIVE_SOCIAL_AUTH_STATUSES = new Set<SocialAuthRequestSnapshot["status"]>([
  "pending",
  "login_in_progress",
  "authenticated",
  "continuing",
]);

const COMMAND_TOOL_NAMES = new Set(["exec_command", "host_process_start"]);

export interface SocialAuthRequestRef {
  messageId: string;
  toolCallId: string;
  requestId: string;
}

export type MessagePrimaryActivity = Extract<
  PrimaryActivityPresentation,
  { surface: "message" }
>;

export type DockPrimaryActivity = Extract<
  PrimaryActivityPresentation,
  { surface: "dock" }
>;

export type PrimaryActivityPresentation =
  | { surface: "dock"; kind: "approval"; request: PendingApproval; queuedCount: number }
  | { surface: "dock"; kind: "command"; command: RunningCommand }
  | {
      surface: "message";
      kind: "socialAuth";
      messageId: string;
      toolCallId: string;
      requestId: string;
    }
  | {
      surface: "message";
      kind: "compaction";
      messageId: string;
      activityId: string;
    }
  | { surface: "message"; kind: "tool"; messageId: string; toolCallId: string }
  | {
      surface: "message";
      kind: "model";
      messageId: string;
      status: ModelResponseProgress;
    }
  | {
      surface: "message";
      kind: "run";
      messageId: string;
      phase: Exclude<SessionRunPresentation["phase"], "idle">;
      label?: string;
    }
  | {
      surface: "dock";
      kind: "run";
      phase: Exclude<SessionRunPresentation["phase"], "idle">;
      label: string;
    }
  | { surface: "none"; kind: "none" };

export interface PrimaryActivityInput {
  currentSessionId: string | null;
  runPresentation: SessionRunPresentation;
  messages: readonly ChatMessage[];
  pendingApprovals: readonly PendingApproval[];
  runningCommands: readonly RunningCommand[];
  socialAuthSnapshots: Readonly<Record<string, SocialAuthRequestSnapshot | null>>;
  socialAuthRefs?: readonly SocialAuthRequestRef[];
}

function parseObject(value: string): Record<string, unknown> {
  if (!value) return {};
  try {
    const parsed: unknown = JSON.parse(value);
    return parsed && typeof parsed === "object" ? parsed as Record<string, unknown> : {};
  } catch {
    return {};
  }
}

export function socialAuthRequestRefs(
  messages: readonly ChatMessage[],
): SocialAuthRequestRef[] {
  const refs: SocialAuthRequestRef[] = [];
  for (const message of messages) {
    if (message.role !== "assistant") continue;
    for (const block of message.blocks) {
      if (block.kind !== "tool" || block.name !== "request_social_auth" || !block.result) continue;
      const requestId = parseObject(block.result).request_id;
      if (typeof requestId !== "string" || !requestId) continue;
      refs.push({ messageId: message.id, toolCallId: block.toolCallId, requestId });
    }
  }
  return refs;
}

/** Keep published references in message order, even when a late tool result is delivered. */
export function createSocialAuthProjection() {
  let previous: ChatMessage[] | undefined;
  let indexed = new Map<number, SocialAuthRequestRef[]>();
  let refs: SocialAuthRequestRef[] = [];
  return (rows: ChatMessage[]) => {
    const changed = previous && timelineChanges(previous, rows);
    if (changed && previous) for (let i = previous.length; i < rows.length; i++) changed.add(i);
    previous = rows;
    if (changed) {
      let dirty = false;
      for (const i of changed) {
        const next = socialAuthRequestRefs([rows[i]]);
        const known = indexed.get(i);
        if (next.length === (known?.length ?? 0) && next.every((ref, j) =>
          ref.requestId === known![j].requestId && ref.toolCallId === known![j].toolCallId && ref.messageId === known![j].messageId)) continue;
        dirty = true;
        if (next.length) indexed.set(i, next);
        else indexed.delete(i);
      }
      if (!dirty) return refs;
    } else {
      indexed = new Map();
      rows.forEach((row, i) => {
        const entries = socialAuthRequestRefs([row]);
        if (entries.length) indexed.set(i, entries);
      });
    }
    refs = [...indexed.keys()].sort((a, b) => a - b).flatMap(i => indexed.get(i)!);
    return refs;
  };
}

function activeSocialAuth(
  input: PrimaryActivityInput,
): SocialAuthRequestRef | null {
  for (const ref of input.socialAuthRefs ?? socialAuthRequestRefs(input.messages)) {
    const snapshot = input.socialAuthSnapshots[ref.requestId];
    if (!snapshot) continue;
    if (
      snapshot.sessionId === input.currentSessionId
      && ACTIVE_SOCIAL_AUTH_STATUSES.has(snapshot.status)
    ) return ref;
  }
  return null;
}

function lastRunningCompaction(message: ChatMessage): string | null {
  for (let index = message.blocks.length - 1; index >= 0; index -= 1) {
    const block = message.blocks[index];
    if (block?.kind === "compaction" && block.status === "running") return block.activityId;
  }
  return null;
}

function lastRunningTool(
  message: ChatMessage,
  runningCommand: RunningCommand | undefined,
): ToolBlock | null {
  for (let index = message.blocks.length - 1; index >= 0; index -= 1) {
    const block = message.blocks[index];
    if (block?.kind !== "tool" || block.status !== "running") continue;
    if (block.name === "request_filesystem_access") continue;
    if (runningCommand && COMMAND_TOOL_NAMES.has(block.name)) continue;
    return block;
  }
  return null;
}

function messageRunLabel(
  presentation: SessionRunPresentation,
): string | undefined {
  if (presentation.phase === "stopping") {
    if (presentation.stopPhase === "finalizing") return "正在确认本轮结果…";
    if (presentation.stopPhase === "requesting") return "正在请求停止，等待服务确认…";
    return "正在取消当前任务，任务尚未结束…";
  }
  if (presentation.phase === "queued") return presentation.run?.origin === "human_input"
    ? "正在准备回复…" : "任务正在等待处理…";
  if (presentation.phase === "preparing") return "正在准备这轮对话…";
  if (presentation.phase === "recovering") return "正在恢复这段对话的运行状态…";
  if (presentation.run?.control_scope !== "desktop_text") {
    return "这段对话正在其他入口处理中…";
  }
  return undefined;
}

function dockRunLabel(presentation: SessionRunPresentation): string {
  return messageRunLabel(presentation) ?? "任务仍在继续…";
}

/** Before the first reply segment, keep the wait next to its own human input.
 * A candidate run may differ from the eventual owner. Never attach it by position. */
function activityAnchor({ runPresentation, currentSessionId, messages }: PrimaryActivityInput) {
  const run = runPresentation.run;
  if (!run || run.origin !== "human_input" || run.control_scope !== "desktop_text"
      || run.channel !== "text" || run.session_id !== currentSessionId) {
    return activeRunActivityMessage(messages, run?.run_id);
  }
  const tail = messages.at(-1);
  if (tail && isActiveRunMessage(tail, run.run_id)) return tail;
  const submitting = (row: ChatMessage) => row.role === "user" && !row.requestSource && !row.runId
    && row.inputDelivery === "submitting" && row.submissionRunId === run.run_id;
  // A freshly allocated local execution has no earlier assistant segment. Show
  // the user's append without forcing a cold index build before first paint.
  if (run.version === 0 && run.input_accepted === false && tail && submitting(tail)) return tail;
  const lookup = timelineLookup(messages);
  const open = lookup.last(`open:${run.run_id}`);
  if (open >= 0) return messages[open];
  const received = messages[lookup.last(`run:${run.run_id}`)];
  if (received) {
    return received.role === "user" && !received.requestSource && !received.inputDelivery
      ? received : undefined;
  }
  return messages[lookup.last("pending", i => submitting(messages[i]))];
}

export function resolvePrimaryActivity(
  input: PrimaryActivityInput,
): PrimaryActivityPresentation {
  const pendingApproval = input.pendingApprovals[0];
  if (pendingApproval) {
    return {
      surface: "dock",
      kind: "approval",
      request: pendingApproval,
      queuedCount: Math.max(0, input.pendingApprovals.length - 1),
    };
  }

  const socialAuth = activeSocialAuth(input);
  if (socialAuth) return { surface: "message", kind: "socialAuth", ...socialAuth };

  const runningCommand = input.runningCommands[0];
  if (runningCommand) {
    return { surface: "dock", kind: "command", command: runningCommand };
  }

  const message = activityAnchor(input);
  const messageId = message?.id;
  if (message?.role === "assistant") {
    const compactionId = lastRunningCompaction(message);
    if (compactionId) {
      return {
        surface: "message",
        kind: "compaction",
        messageId: message.id,
        activityId: compactionId,
      };
    }
    const tool = lastRunningTool(message, runningCommand);
    if (tool) {
      return {
        surface: "message",
        kind: "tool",
        messageId: message.id,
        toolCallId: tool.toolCallId,
      };
    }
    if (message.runStatus && !["queued", "preparing", "stopping"].includes(input.runPresentation.phase)) {
      return {
        surface: "message",
        kind: "model",
        messageId: message.id,
        status: message.runStatus,
      };
    }
  }

  if (!input.runPresentation.busy || input.runPresentation.phase === "idle") {
    return { surface: "none", kind: "none" };
  }
  if (messageId) {
    const label = message?.role === "user" && input.runPresentation.phase !== "stopping"
      ? "正在准备回复…" : messageRunLabel(input.runPresentation);
    return {
      surface: "message",
      kind: "run",
      messageId,
      phase: input.runPresentation.phase,
      ...(label ? { label } : {}),
    };
  }
  return {
    surface: "dock",
    kind: "run",
    phase: input.runPresentation.phase,
    label: dockRunLabel(input.runPresentation),
  };
}
