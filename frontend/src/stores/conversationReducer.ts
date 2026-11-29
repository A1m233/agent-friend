/**
 * AG-UI 事件 → 领域消息（{@link ChatMessage}）的投影（纯函数，核心逻辑）。
 *
 * 将一次回复段的事件累积进有序块列表：
 * 文本段（被工具调用打断会成多段）、工具调用卡片、（预留）思考块。
 *
 * 设计见 010 design §3.5 / §4.3；事件结构见 006 encoders。纯函数便于单测，
 * 时间线按段、文本 item 和工具调用身份选择事件所属的消息。
 */

import {
  EventType,
  type BaseEvent,
  type CustomEvent,
  type RunErrorEvent,
  type RunFinishedEvent,
  type TextMessageContentEvent,
  type TextMessageStartEvent,
  type ThinkingTextMessageContentEvent,
  type ToolCallArgsEvent,
  type ToolCallResultEvent,
  type ToolCallStartEvent,
} from "@ag-ui/core";
import type {
  ChatMessage,
  CompactionBlock,
  MessageBlock,
  ModelResponseProgress,
  TextBlock,
  ThinkingBlock,
  ToolBlock,
} from "@/types/chat";
import type { PushEvent } from "@/types/push";
import { applyAssistantPhase, setAssistantItem, updateAssistantItemPhase } from "./assistantPhase";
import { parseRunErrorRecovery } from "./taskRecovery";
import { applyAssistantContent } from "./assistantContent";
import { toolImagesOf } from "./toolImages";
import { applyAssistantImage } from "./assistantImages";

/** 工具结果里 bridge 用此前缀表达 is_error（006 encoders：无专用字段，约定前缀）。 */
export const TOOL_ERROR_PREFIX = "[error] ";

function eventTimestampIso(value: unknown): string | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  const time = new Date(value);
  return Number.isNaN(time.getTime()) ? null : time.toISOString();
}

/** 把一个 AG-UI 事件应用到 assistant 消息，返回新消息（不可变）。 */
export function applyAguiEvent(msg: ChatMessage, evt: BaseEvent): ChatMessage {
  switch (evt.type) {
    case EventType.TEXT_MESSAGE_START: {
      const e = evt as TextMessageStartEvent;
      if (msg.blocks.some((block) => block.kind === "text" && block.mid === e.messageId)) return msg;
      const block: TextBlock = { kind: "text", mid: e.messageId, text: "" };
      return { ...msg, status: "streaming", runStatus: undefined, blocks: [...msg.blocks, block] };
    }

    case EventType.TEXT_MESSAGE_CONTENT: {
      const e = evt as TextMessageContentEvent;
      return {
        ...msg,
        status: "streaming",
        runStatus: undefined,
        blocks: appendText(msg.blocks, e.messageId, e.delta),
      };
    }

    case EventType.TOOL_CALL_START: {
      const e = evt as ToolCallStartEvent;
      const block: ToolBlock = {
        kind: "tool",
        toolCallId: e.toolCallId,
        name: e.toolCallName,
        args: "",
        status: "running",
      };
      return { ...msg, status: "streaming", runStatus: undefined, blocks: [...msg.blocks, block] };
    }

    case EventType.TOOL_CALL_ARGS: {
      const e = evt as ToolCallArgsEvent;
      return {
        ...msg,
        blocks: patchTool(msg.blocks, e.toolCallId, (t) => ({
          ...t,
          args: t.args + e.delta,
        })),
      };
    }

    case EventType.TOOL_CALL_RESULT: {
      const e = evt as ToolCallResultEvent;
      const isError = e.content.startsWith(TOOL_ERROR_PREFIX);
      const result = isError ? e.content.slice(TOOL_ERROR_PREFIX.length) : e.content;
      return {
        ...msg,
        status: "streaming",
        runStatus: afterToolWaitingStatus(msg.runStatus),
        blocks: patchTool(msg.blocks, e.toolCallId, (t) => ({
          ...t,
          result,
          status: isError ? "error" : "done",
          ...(isError ? { images: [] } : {}),
        })),
      };
    }

    case EventType.THINKING_TEXT_MESSAGE_CONTENT: {
      // 预留：bridge 当前不发 reasoning 事件（issue 002）。结构先接上，便于后端补事件后即用。
      const e = evt as ThinkingTextMessageContentEvent;
      return { ...msg, status: "streaming", blocks: appendThinking(msg.blocks, e.delta) };
    }

    case EventType.CUSTOM: {
      const e = evt as CustomEvent;
      if (e.name === "agent_friend.assistant_image") return applyAssistantImage(msg, e.value);
      if (e.name === "agent_friend.tool_images") {
        const data = e.value as Record<string, unknown> | null;
        if (!data || typeof data.toolCallId !== "string") return msg;
        return {
          ...msg,
          blocks: patchTool(msg.blocks, data.toolCallId, (tool) => (
            tool.status === "done" ? { ...tool, images: toolImagesOf(data.images) } : tool
          )),
        };
      }
      if (e.name === "agent_friend.assistant_message_metadata") {
        const data = e.value as Record<string, unknown>;
        return applyAssistantContent(msg, data?.messageId, data?.contentParts);
      }
      if (e.name === "agent_friend.assistant_message_reset") {
        return retractAssistantItems(msg, (e.value as Record<string, unknown>)?.messageIds);
      }
      if (e.name === "agent_friend.assistant_phase") {
        const data = e.value as Record<string, unknown>;
        return applyAssistantPhase(msg, data, typeof data?.runId === "string" ? data.runId : undefined);
      }
      if (e.name === "agent_friend.assistant_message") {
        const data = e.value as Record<string, unknown>;
        return typeof data?.messageId === "string" ? {
          ...msg, blocks: setAssistantItem(msg.blocks, data.messageId, data.phase, data.itemIndex),
        } : msg;
      }
      if (e.name === "agent_friend.assistant_message_phase") {
        const data = e.value as Record<string, unknown>;
        return typeof data?.messageId === "string" ? {
          ...msg, blocks: updateAssistantItemPhase(msg.blocks, data.messageId, data.phase),
        } : msg;
      }
      if (e.name === "agent_friend.run_status") {
        const runStatus = parseRunStatus(e.value);
        return runStatus ? {
          ...msg,
          status: "streaming",
          runStatus: {
            ...runStatus,
            activityVersion: (msg.runStatus?.activityVersion ?? 0) + 1,
          },
        } : msg;
      }
      if (e.name === "agent_friend.context_compaction") {
        const progress = parseCompactionProgress(e.value, "camel");
        return progress ? applyCompactionProgress(msg, progress) : msg;
      }
      if (e.name === "agent_friend.skill_activation") {
        const block = skillActivationBlock(e.value, "caller-skill");
        return block ? appendUniqueTool(msg, block) : msg;
      }
      return msg;
    }

    case EventType.RUN_FINISHED: {
      const e = evt as RunFinishedEvent;
      return {
        ...msg,
        createdAt: eventTimestampIso(e.timestamp) ?? msg.createdAt,
        status: isInterruptedRunResult(e.result) ? "interrupted" : "complete",
        runOutcome: isCancelledRunResult(e.result) ? "cancelled" : "completed",
        runStatus: undefined,
        blocks: removeRunningCompactions(msg.blocks),
      };
    }

    case EventType.RUN_ERROR: {
      const e = evt as RunErrorEvent;
      // RUN_ERROR 是 turn 失败状态，不是 assistant 正常文本；文案由 bridge 按错误码清洗。
      return {
        ...msg,
        createdAt: eventTimestampIso(e.timestamp) ?? msg.createdAt,
        status: "error",
        error: e.message,
        errorCode: e.code,
        ...parseRunErrorRecovery(e.rawEvent, "camel"),
        runStatus: undefined,
        blocks: removeRunningCompactions(msg.blocks),
      };
    }

    default:
      // RUN_STARTED / TEXT_MESSAGE_END / TOOL_CALL_END / THINKING_* 边界事件等无需改状态。
      return msg;
  }
}

function isCancelledRunResult(value: unknown): boolean {
  if (!value || typeof value !== "object") return false;
  return (value as Record<string, unknown>).outcome === "cancelled";
}

function isInterruptedRunResult(value: unknown): boolean {
  if (!value || typeof value !== "object") return false;
  const result = value as Record<string, unknown>;
  return result.outcome === "cancelled" || result.status === "interrupted";
}

/**
 * 将桌面 push 或浏览器运行日志中的 ConversationEvent 应用到所属回复段。
 * 模型文本使用服务端 item ID；没有该 ID 的旧事件使用运行与块序号定位。
 */
export function applyPushConversationEvent(
  msg: ChatMessage,
  evt: PushEvent,
  runId: string,
): ChatMessage {
  switch (evt.type) {
    case "assistant_phase":
      return applyAssistantPhase(msg, evt, runId);
    case "assistant_image":
    case "assistant_image_start":
      return applyAssistantImage(msg, evt);
    case "assistant_message_metadata":
      return applyAssistantContent(msg, evt.message_id, evt.content_parts);
    case "assistant_message_start":
      return typeof evt.message_id === "string" ? {
        ...msg, blocks: setAssistantItem(msg.blocks, evt.message_id, evt.phase, evt.item_index),
      } : msg;
    case "assistant_message_phase":
      return typeof evt.message_id === "string" ? {
        ...msg, blocks: updateAssistantItemPhase(msg.blocks, evt.message_id, evt.phase),
      } : msg;
    case "text_delta": {
      const text = typeof evt.text === "string" ? evt.text : "";
      if (!text) return msg;
      if (typeof evt.message_id === "string") {
        const blocks = setAssistantItem(msg.blocks, evt.message_id, evt.phase, evt.item_index);
        return { ...msg, status: "streaming", runStatus: undefined,
          blocks: appendText(blocks, evt.message_id, text) };
      }
      const last = msg.blocks.at(-1);
      if (last?.kind === "text") {
        const blocks = [...msg.blocks];
        blocks[blocks.length - 1] = { ...last, text: last.text + text };
        return { ...msg, status: "streaming", runStatus: undefined, blocks };
      }
      const textIndex = msg.blocks.filter((block) => block.kind === "text").length;
      return {
        ...msg,
        status: "streaming",
        runStatus: undefined,
        blocks: [
          ...msg.blocks,
          { kind: "text", mid: `${runId}:text:${textIndex}`, text } satisfies TextBlock,
        ],
      };
    }

    case "tool_call_request": {
      const toolCallId = pushString(evt.event_tool_call_id) || pushString(evt.tool_call_id);
      if (!toolCallId) return msg;
      if (msg.blocks.some((block) => block.kind === "tool" && block.toolCallId === toolCallId)) {
        return msg;
      }
      const block: ToolBlock = {
        kind: "tool",
        toolCallId,
        name: pushString(evt.tool_name) || "tool",
        args: pushString(evt.arguments_json)
          || (evt.args === undefined ? "" : JSON.stringify(evt.args)),
        status: "running",
      };
      return { ...msg, status: "streaming", runStatus: undefined, blocks: [...msg.blocks, block] };
    }

    case "tool_call_result": {
      const toolCallId = pushString(evt.event_tool_call_id) || pushString(evt.tool_call_id);
      if (!toolCallId) return msg;
      return {
        ...msg,
        status: "streaming",
        runStatus: afterToolWaitingStatus(msg.runStatus),
        blocks: patchTool(msg.blocks, toolCallId, (tool) => ({
          ...tool,
          result: pushString(evt.text),
          status: evt.is_error === true ? "error" : "done",
          images: evt.is_error === true ? [] : toolImagesOf(evt.images),
        })),
      };
    }

    case "assistant_message_reset":
      return retractAssistantItems(msg, evt.message_ids);

    case "model_response_status": {
      const runStatus = parseRunStatus({
        phase: evt.phase,
        afterTool: evt.after_tool,
        attempt: evt.attempt,
        maxAttempts: evt.max_attempts,
      });
      return runStatus ? {
        ...msg,
        status: "streaming",
        runStatus: {
          ...runStatus,
          activityVersion: (msg.runStatus?.activityVersion ?? 0) + 1,
        },
      } : msg;
    }

    case "context_compaction_status": {
      const progress = parseCompactionProgress(evt, "snake");
      return progress ? applyCompactionProgress(msg, progress) : msg;
    }

    case "skill_activation_status": {
      const block = skillActivationBlock({
        status: evt.status,
        skillId: evt.skill_id,
        name: evt.name,
        source: evt.source,
        invocationKind: evt.invocation_kind,
        reason: evt.reason,
        errorCode: evt.error_code,
        errorMessage: evt.error_message,
        order: evt.order,
      }, `${runId}:caller-skill`);
      return block ? appendUniqueTool(msg, block) : msg;
    }

    case "run_error":
      return { ...msg, status: "error", runStatus: undefined,
        error: pushString(evt.message) || "这轮回答中断了，请稍后重试。",
        errorCode: pushString(evt.code) || undefined,
        ...parseRunErrorRecovery(evt, "snake") };

    case "done":
      return {
        ...msg,
        createdAt: eventTimestampIso(evt.timestamp) ?? msg.createdAt,
        status: evt.status === "interrupted" ? "interrupted" : evt.status === "failed" ? "error" : "complete",
        runStatus: undefined,
        blocks: removeRunningCompactions(msg.blocks),
      };

    default:
      return msg;
  }
}

function afterToolWaitingStatus(
  previous: ModelResponseProgress | undefined,
): ModelResponseProgress {
  return {
    phase: "waiting",
    afterTool: true,
    attempt: 1,
    maxAttempts: 1,
    activityVersion: (previous?.activityVersion ?? 0) + 1,
  };
}

function pushString(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function parseRunStatus(value: unknown): ModelResponseProgress | null {
  if (!value || typeof value !== "object") return null;
  const candidate = value as Record<string, unknown>;
  const phase = candidate.phase;
  const afterTool = candidate.afterTool;
  const attempt = candidate.attempt;
  const maxAttempts = candidate.maxAttempts;
  if (
    (
      phase !== "waiting"
      && phase !== "reasoning"
      && phase !== "processing"
      && phase !== "retrying"
    )
    || typeof afterTool !== "boolean"
    || typeof attempt !== "number"
    || typeof maxAttempts !== "number"
  ) return null;
  return { phase, afterTool, attempt, maxAttempts, activityVersion: 0 };
}

type CompactionProgress = {
  activityId: string;
  phase: "started" | "completed" | "discarded";
};

function parseCompactionProgress(
  value: unknown,
  casing: "camel" | "snake",
): CompactionProgress | null {
  if (!value || typeof value !== "object") return null;
  const candidate = value as Record<string, unknown>;
  const activityId = pushString(
    casing === "camel" ? candidate.activityId : candidate.activity_id,
  );
  const phase = candidate.phase;
  if (
    !activityId
    || (phase !== "started" && phase !== "completed" && phase !== "discarded")
  ) return null;
  return { activityId, phase };
}

function applyCompactionProgress(
  msg: ChatMessage,
  progress: CompactionProgress,
): ChatMessage {
  if (progress.phase === "discarded") {
    return {
      ...msg,
      blocks: msg.blocks.filter((block) => (
        block.kind !== "compaction" || block.activityId !== progress.activityId
      )),
    };
  }
  const status: CompactionBlock["status"] = progress.phase === "started"
    ? "running"
    : "complete";
  const index = msg.blocks.findIndex((block) => (
    block.kind === "compaction" && block.activityId === progress.activityId
  ));
  if (index < 0) {
    return {
      ...msg,
      status: "streaming",
      blocks: [
        ...msg.blocks,
        { kind: "compaction", activityId: progress.activityId, status },
      ],
    };
  }
  const current = msg.blocks[index];
  if (current.kind !== "compaction" || current.status === status) return msg;
  const blocks = [...msg.blocks];
  blocks[index] = { ...current, status };
  return { ...msg, blocks };
}

function removeRunningCompactions(blocks: MessageBlock[]): MessageBlock[] {
  return blocks.filter((block) => block.kind !== "compaction" || block.status === "complete");
}

function skillActivationBlock(value: unknown, idPrefix: string): ToolBlock | null {
  if (!value || typeof value !== "object") return null;
  const candidate = value as Record<string, unknown>;
  const status = candidate.status;
  const skillId = pushString(candidate.skillId);
  if ((status !== "activated" && status !== "error") || !skillId) return null;
  const order = typeof candidate.order === "number" ? candidate.order : 0;
  const args = {
    id: skillId,
    name: pushString(candidate.name),
    source: pushString(candidate.source),
    invocation_kind: pushString(candidate.invocationKind) || "caller",
    reason: pushString(candidate.reason),
  };
  const errorMessage = pushString(candidate.errorMessage);
  return {
    kind: "tool",
    toolCallId: `${idPrefix}:${skillId}:${order}`,
    name: "skill_read",
    args: JSON.stringify(args),
    result: status === "activated" ? "Skill 已加载" : errorMessage || "Skill 加载失败",
    status: status === "activated" ? "done" : "error",
  };
}

function appendUniqueTool(msg: ChatMessage, block: ToolBlock): ChatMessage {
  if (msg.blocks.some((item) => item.kind === "tool" && item.toolCallId === block.toolCallId)) {
    return msg;
  }
  return { ...msg, status: "streaming", blocks: [...msg.blocks, block] };
}

function appendText(blocks: MessageBlock[], mid: string, delta: string): MessageBlock[] {
  const idx = blocks.findIndex((b) => b.kind === "text" && b.mid === mid);
  if (idx === -1) {
    // 没收到对应 START（容错）：补建一个文本块。
    return [...blocks, { kind: "text", mid, text: delta } satisfies TextBlock];
  }
  const next = [...blocks];
  const cur = next[idx] as TextBlock;
  next[idx] = { ...cur, text: cur.text + delta };
  return next;
}

function appendThinking(blocks: MessageBlock[], delta: string): MessageBlock[] {
  const last = blocks[blocks.length - 1];
  if (last && last.kind === "thinking") {
    const next = [...blocks];
    next[next.length - 1] = { ...last, text: last.text + delta };
    return next;
  }
  return [...blocks, { kind: "thinking", text: delta } satisfies ThinkingBlock];
}

function patchTool(
  blocks: MessageBlock[],
  toolCallId: string,
  fn: (t: ToolBlock) => ToolBlock,
): MessageBlock[] {
  const idx = blocks.findIndex((b) => b.kind === "tool" && b.toolCallId === toolCallId);
  if (idx === -1) return blocks;
  const next = [...blocks];
  next[idx] = fn(next[idx] as ToolBlock);
  return next;
}

/** Only retract the exact uncommitted item IDs named by the producer. */
function retractAssistantItems(msg: ChatMessage, ids: unknown): ChatMessage {
  if (!Array.isArray(ids)) return msg;
  const removed = new Set(ids.filter((id): id is string => typeof id === "string"));
  return { ...msg, blocks: msg.blocks.filter((block) => block.kind !== "text" || !removed.has(block.mid)) };
}
