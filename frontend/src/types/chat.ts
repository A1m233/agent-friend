/**
 * 对话域领域模型（前端自有，**不**直接复用 @ag-ui/core 或 tdesign-chat 的类型）。
 *
 * 这层是隔离边界：上游 AG-UI 事件经 stores/conversationReducer 投影成这里的
 * {@link ChatMessage}；下游渲染时再由 pages/chat 投影成 tdesign-chat 的内容块。
 * 将来换协议或换 UI 库都只动投影层，领域模型不动（见 010 design §4.5 / R-M2.5）。
 */

export type ChatRole = "user" | "assistant";

/** 单条消息整体状态。 */
export type MessageStatus = "streaming" | "complete" | "interrupted" | "error";

/** 工具调用卡片状态机：进行中 → 完成 / 失败（对应 R-M3.2）。 */
export type ToolStatus = "running" | "done" | "error";

export type AssistantPhase = "commentary" | "final_answer" | "unknown";
export interface AssistantPhaseState {
  mode: "native" | "legacy";
  validation: "pending" | "valid" | "missing_final" | "conflict";
}

export interface ModelResponseProgress {
  phase: "waiting" | "reasoning" | "processing" | "retrying";
  afterTool: boolean;
  attempt: number;
  maxAttempts: number;
  activityVersion: number;
}

/** 文本块：assistant 一段连续文本（markdown）。AG-UI 把被工具调用打断的两段文本
 * 视为不同 message_id，这里对应 {@link ChatMessage.blocks} 里的两个文本块。 */
export interface TextBlock {
  kind: "text";
  /** AG-UI message_id；用于把后续 delta 归位到正确的文本块。 */
  mid: string;
  text: string;
  phase?: AssistantPhase;
  itemIndex?: number;
  /** Durable evidence of an interrupted draft, not a completed model item. */
  partial?: boolean;
  /** Replayed transport deltas cannot extend a text item already sealed in history. */
  durable?: true;
  contentParts?: AssistantContentPart[];
}

export interface AssistantAnnotation {
  type: string;
  url?: string;
  title?: string;
  filename?: string;
  file_id?: string;
  container_id?: string;
  start_index?: number;
  end_index?: number;
  index?: number;
}

export interface AssistantContentPart {
  content_index: number;
  kind: "text" | "refusal";
  start: number;
  end: number;
  annotations: AssistantAnnotation[];
}

/** 工具调用块（卡片）。 */
export interface ToolBlock {
  kind: "tool";
  toolCallId: string;
  name: string;
  /** 整段 args JSON 字符串（bridge 一次性下发，见 006 encoders）。 */
  args: string;
  /** 工具结果文本；运行中为 undefined。 */
  result?: string;
  /** Validated asset snapshots from the tool result, never paths parsed from text. */
  images?: ChatAttachment[];
  status: ToolStatus;
}

/**
 * 思考块（reasoning）。**本期挂起渲染**：bridge 暂不发 reasoning 事件
 * （见 docs/issues/002），这里仅作结构预留，后端补事件后渲染层即可接上。
 */
export interface ThinkingBlock {
  kind: "thinking";
  text: string;
}

/** 到期提醒的持久化事实块；字段来自 todo_reminder session event，不经过模型。 */
export interface ReminderBlock {
  kind: "reminder";
  occurrenceId: string;
  todoId: string;
  reminderId: string;
  title: string;
  description: string;
  scheduledAtUtc: string;
  scheduledLocal: string;
  timezone: string;
  recurrence: string;
  todoStatus: string;
}

/** 上下文压缩活动；完成事实来自持久化 compaction session event。 */
export interface CompactionBlock {
  kind: "compaction";
  activityId: string;
  status: "running" | "complete";
}

export interface ImageBlock {
  kind: "image";
  mid: string;
  itemIndex: number;
  images: ChatAttachment[];
  status: "pending" | "saved" | "failed";
  errorCode?: string;
}

export type MessageBlock =
  | ImageBlock
  | TextBlock
  | ToolBlock
  | ThinkingBlock
  | ReminderBlock
  | CompactionBlock;

export interface ChatAttachment {
  assetId: string;
  displayName: string;
  kind: "image" | "document";
  mediaType: string;
  sizeBytes: number;
}

export interface ChatTextReference {
  referenceId: string;
  quotedText: string | null;
  sourceRole: "user" | "assistant" | "unknown";
  availability: "available" | "unavailable";
  source: {
    kind: "session_message" | "external_message";
    messageEventUuid: string | null;
    textBlockId: string | null;
    externalSourceKey: string | null;
  };
  locator: {
    kind: "text_range" | "whole_message";
    coordinateSpace: "rendered_text_utf16_v1" | null;
    start: number | null;
    end: number | null;
  };
}

export type RunRecoveryAction =
  | "compact_then_resume"
  | "retry"
  | "adjust_input"
  | "adjust_configuration"
  | "wait";

export type ContextRecoveryMode = "automatic" | "compact_then_resume";

/** 一条用户消息或一个助手回复段；每段可以包含多个文本块和工具调用。 */
export interface ChatMessage {
  requestSource?: { taskId: string; taskName: string; occurrenceId: string };
  messageSource?: { kind: "agent_initiated"; deliveryId: string };
  id: string;
  role: ChatRole;
  /** 产生这条 assistant 消息的 Runtime run；旧历史和 user 消息可缺失。 */
  runId?: string;
  /** The server groups assistant items into visible segments across a live user input. */
  assistantSegmentId?: string;
  segmentClosed?: boolean;
  replyToUserMessageId?: string;
  previousEventId?: string | null;
  /** Only local user messages awaiting an authoritative receipt have a delivery state. */
  inputDelivery?: "submitting" | "unknown" | "rejected";
  /** Local submission candidate only. The receipt decides the actual owner. */
  submissionRunId?: string;
  /** Explicit journal receipt/apply evidence. Legacy user messages have neither. */
  inputStatus?: "received" | "applied";
  unprocessedAtEnd?: boolean;
  sourceRunId?: string;
  rootRunId?: string;
  canContinue?: boolean;
  /** Sum of prior attempts; null means at least one execution interval is unknown. */
  priorExecutionSeconds?: number | null;
  assistantPhase?: AssistantPhaseState;
  /** Runtime terminal outcome；用于区分失败、取消、跳过、过期和拒绝。 */
  runOutcome?: import("./run").RunOutcome;
  /** Actual execution anchors, never message write/reconciliation timestamps. */
  runStartedAt?: string;
  runFinishedAt?: string;
  /**
   * 消息展示时间，ISO 字符串：user 取发送时间，assistant 取本轮回答进入终态的时间。
   * 实时 assistant 占位消息会先持有临时时间，并在完成 / 中断 / 失败时更新。
   */
  createdAt: string;
  blocks: MessageBlock[];
  attachments?: ChatAttachment[];
  references?: ChatTextReference[];
  status: MessageStatus;
  /** status==='error' 时的用户可见错误文案（不含技术细节）。 */
  error?: string;
  /** 后端错误码，用于后续 retry / 诊断入口做类型化处理。 */
  errorCode?: string;
  /** Stable backend reason and suggested action; neither grants recovery eligibility. */
  errorReason?: string;
  recoveryAction?: RunRecoveryAction;
  /** 当前 run 的瞬态模型请求状态；不参与历史持久化。 */
  runStatus?: ModelResponseProgress;
}
