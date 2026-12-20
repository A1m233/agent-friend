import type { MessageBlock, ToolBlock } from "@/types/chat";
import { parseCommandToolResult } from "./commandRuntimePresentation";

export type ToolActivityStatus = "running" | "done" | "warning" | "error";

export type ToolActivityCategory =
  | "search"
  | "read"
  | "write"
  | "command"
  | "skill"
  | "todo"
  | "weather"
  | "calculation"
  | "dateCalculation"
  | "conversation"
  | "message"
  | "companionship"
  | "schedule"
  | "application"
  | "computer"
  | "persona"
  | "auth"
  | "other";

export interface ToolPresentation {
  summary: string;
  category: ToolActivityCategory;
  status: ToolActivityStatus;
  standalone: boolean;
  joinable: boolean;
}

export type MessagePresentationSegment =
  | {
    kind: "block";
    block: Exclude<MessageBlock, ToolBlock>;
    startIndex: number;
    endIndex: number;
  }
  | {
    kind: "toolActivity";
    id: string;
    blocks: ToolBlock[];
    startIndex: number;
    endIndex: number;
  }
  | {
    kind: "interactiveTool";
    block: ToolBlock;
    startIndex: number;
    endIndex: number;
  };

const CATEGORY_LABELS: Record<ToolActivityCategory, string> = {
  search: "搜索",
  read: "读取内容",
  write: "修改文件",
  command: "运行命令",
  skill: "加载 Skill",
  todo: "管理待办",
  weather: "查询天气",
  calculation: "计算",
  dateCalculation: "日期计算",
  conversation: "查看会话",
  message: "发送消息",
  companionship: "自主陪伴",
  schedule: "安排时间",
  application: "打开应用",
  computer: "使用电脑",
  persona: "编辑人格",
  auth: "平台登录",
  other: "其它操作",
};

const FILESYSTEM_READ_TOOLS = new Set([
  "view_image",
  "filesystem_search",
  "filesystem_list_directory",
  "filesystem_stat",
  "filesystem_read_text",
  "filesystem_read_text_tail",
]);

const FILESYSTEM_WRITE_TOOLS = new Set([
  "filesystem_write_text",
  "filesystem_apply_patch",
  "filesystem_create_directory",
  "filesystem_copy",
  "filesystem_move",
  "filesystem_delete",
]);

function parseObject(value: string | undefined): Record<string, unknown> {
  if (!value) return {};
  try {
    const parsed: unknown = JSON.parse(value);
    return parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)
      ? parsed as Record<string, unknown>
      : {};
  } catch {
    return {};
  }
}

function asString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function normalizedText(value: string): string {
  return value.replace(/\s+/g, " ").trim();
}

function quoted(value: string): string {
  return value ? `「${normalizedText(value)}」` : "";
}

function firstString(args: Record<string, unknown>, keys: string[]): string {
  for (const key of keys) {
    const value = asString(args[key]);
    if (value) return value;
  }
  return "";
}

function queryFrom(args: Record<string, unknown>): string {
  const direct = firstString(args, ["query", "keywords", "keyword", "text"]);
  if (direct) return direct;
  const queries = args.queries;
  if (!Array.isArray(queries)) return "";
  return asString(queries.find((value) => typeof value === "string"));
}

function pathLeaf(value: string): string {
  const normalized = value.replace(/[\\/]+$/, "");
  return normalized.split(/[\\/]/).at(-1) ?? "";
}

function locatorPath(args: Record<string, unknown>): string {
  const direct = firstString(args, ["path", "target", "source"]);
  if (direct) return direct;
  const locator = args.locator;
  if (!locator || typeof locator !== "object" || Array.isArray(locator)) return "";
  return firstString(locator as Record<string, unknown>, ["path", "name"]);
}

function fileObject(args: Record<string, unknown>): string {
  const leaf = pathLeaf(locatorPath(args));
  return leaf ? quoted(leaf) : "";
}

function filesystemSummary(name: string, args: Record<string, unknown>): string {
  const target = fileObject(args);
  const summaries: Record<string, string> = {
    filesystem_search: "查找本地文件",
    filesystem_list_directory: `浏览文件夹${target}`,
    filesystem_stat: `查看文件信息${target}`,
    filesystem_read_text: `读取文件${target}`,
    filesystem_read_text_tail: `读取文件末尾${target}`,
    filesystem_write_text: `写入文件${target}`,
    filesystem_apply_patch: `修改文件${target}`,
    filesystem_create_directory: `创建文件夹${target}`,
    filesystem_copy: "复制本地文件",
    filesystem_move: "移动本地文件",
    filesystem_delete: "删除本地文件",
  };
  return summaries[name] ?? "处理本地文件";
}

function summaryFor(block: ToolBlock, args: Record<string, unknown>): string {
  const query = queryFrom(args);
  switch (block.name) {
    case "view_image":
      return block.status === "done" && block.images?.length === 1
        ? "已查看一张图片"
        : "查看图片";
    case "web_search":
      return `搜索网页${quoted(query)}`;
    case "social_search":
      return `搜索平台内容${quoted(query)}`;
    case "nearby_place_search":
      return `搜索附近地点${quoted(query)}`;
    case "web_fetch":
      return "查看网页内容";
    case "social_read":
      return "查看平台内容";
    case "bilibili_interactions":
      return "查看 B 站评论互动";
    case "bilibili_comments":
      return "读取 B 站评论上下文";
    case "bilibili_reply":
      return args.mention_user ? "在 B 站 @ 用户" : "回复 B 站评论";
    case "recall_past_chats":
      return `查找过往对话${quoted(query)}`;
    case "list_conversations":
      return args.scope === "changed_since_wake" ? "查看有更新的会话" : "查看会话列表";
    case "read_conversation":
      if (args.mode === "since_wake") return "读取上次唤醒后的新消息";
      if (args.mode === "continue") return "继续读取会话消息";
      return args.mode === "latest" ? "读取会话最近消息" : "读取会话消息";
    case "send_conversation_message":
      return "向会话发送消息";
    case "schedule_next_wake":
      return "安排下次唤醒";
    case "manage_companionship":
      switch (args.action) {
        case "status": return "查看自主陪伴状态";
        case "pause_activity": return "暂停自主活动";
        case "resume_activity": return "恢复自主活动";
        case "pause_contact": return "暂停主动联系";
        case "resume_contact": return "恢复主动联系";
        default: return "管理自主陪伴";
      }
    case "scheduled_task_manage":
      switch (args.operation) {
        case "create": return "创建定时任务";
        case "list": return "查看定时任务列表";
        case "get": return "查看定时任务详情";
        case "update": return "更新定时任务";
        case "pause": return "暂停定时任务";
        case "resume": return "恢复定时任务";
        case "delete": return "删除定时任务";
        case "run_now": return "立即运行定时任务";
        case "history": return "查看定时任务运行记录";
        default: return "管理定时任务";
      }
    case "session_files":
      return args.action === "prepare" ? "准备会话附件" : "查看会话附件";
    case "inspect_tool_calls":
      return "查看工具调用记录";
    case "skill_read": {
      const skill = firstString(args, ["name", "id"]);
      return `加载 Skill${quoted(skill)}`;
    }
    case "request_filesystem_access": {
      const reason = asString(args.reason);
      return reason ? normalizedText(reason) : "处理本地文件访问";
    }
    case "exec_command": {
      const reason = asString(args.reason);
      return reason ? normalizedText(reason) : "运行本地命令";
    }
    case "host_process_start": {
      const reason = asString(args.reason);
      return reason ? normalizedText(reason) : "启动宿主进程";
    }
    case "launch_desktop_application": {
      const reason = asString(args.reason);
      return reason ? normalizedText(reason) : "打开桌面应用";
    }
    case "computer_observe": {
      const operation = !args.window_ref ? "查找桌面窗口" : args.screenshot ? "查看窗口截图和控件" : "查看窗口控件";
      return operation + quoted(asString(args.reason));
    }
    case "computer_act": {
      const count = Array.isArray(args.actions) ? ` · 共 ${args.actions.length} 项` : "";
      const operation = args.foreground === true ? "前台操作" : "后台操作";
      const result = parseObject(block.result);
      if (result.status === "failed") return `${operation}未执行${quoted(asString(args.reason))}`;
      if (result.status === "interrupted") {
        const progress = [
          `${operation}中断`,
          typeof result.sent_count === "number" && `已发出 ${result.sent_count} 项`,
          typeof result.unknown_index === "number" && `第 ${result.unknown_index} 项待核实`,
          typeof result.unattempted_count === "number" && `${result.unattempted_count} 项未执行`,
        ];
        return progress.filter(Boolean).join(" · ");
      }
      if (result.status === "dispatched" && typeof result.sent_count === "number") {
        return `${operation}已发出 ${result.sent_count} 项${quoted(asString(result.application))}`;
      }
      const title = block.status === "running" && args.foreground === true ? "将占用前台键盘和鼠标" : operation;
      return title + count + quoted(asString(args.reason));
    }
    case "write_stdin":
      return "与本地进程交互";
    case "terminate_command":
      return "终止本地命令";
    case "request_social_auth":
      return "处理平台登录";
    case "todo_manage":
      return "管理待办与提醒";
    case "datetime_calculate":
      return "日期计算";
    case "weather_query":
      return "查询天气";
    case "calculate":
      return "计算";
    case "recover_tool_result":
      return "恢复工具结果";
    case "propose_persona":
      return "整理人格修改建议";
    default:
      if (FILESYSTEM_READ_TOOLS.has(block.name) || FILESYSTEM_WRITE_TOOLS.has(block.name)) {
        return filesystemSummary(block.name, args);
      }
      return "执行一项工具操作";
  }
}

function categoryFor(name: string): ToolActivityCategory {
  if (["web_search", "social_search", "nearby_place_search", "recall_past_chats"].includes(name)) return "search";
  if (["web_fetch", "social_read", "bilibili_comments", "bilibili_interactions", "session_files", "inspect_tool_calls", "recover_tool_result"].includes(name)) return "read";
  if (name === "read_conversation" || name === "list_conversations") return "conversation";
  if (name === "send_conversation_message") return "message";
  if (name === "manage_companionship") return "companionship";
  if (name === "schedule_next_wake" || name === "scheduled_task_manage") return "schedule";
  if (name === "launch_desktop_application") return "application";
  if (name === "computer_observe" || name === "computer_act") return "computer";
  if (name === "propose_persona") return "persona";
  if (name === "request_social_auth") return "auth";
  if (FILESYSTEM_READ_TOOLS.has(name)) return "read";
  if (name === "bilibili_reply") return "message";
  if (FILESYSTEM_WRITE_TOOLS.has(name) || name === "request_filesystem_access") return "write";
  if (["exec_command", "host_process_start", "write_stdin", "terminate_command"].includes(name)) return "command";
  if (name === "skill_read") return "skill";
  if (name === "todo_manage") return "todo";
  if (name === "weather_query") return "weather";
  if (name === "calculate") return "calculation";
  if (name === "datetime_calculate") return "dateCalculation";
  return "other";
}

function filesystemStatus(block: ToolBlock): ToolActivityStatus | null {
  if (block.name !== "request_filesystem_access") return null;
  const status = asString(parseObject(block.result).status);
  if (["denied", "expired", "cancelled", "unavailable", "partially_granted"].includes(status)) {
    return "warning";
  }
  return status === "granted" ? "done" : null;
}

function commandStatus(block: ToolBlock): ToolActivityStatus | null {
  if (!["exec_command", "host_process_start", "terminate_command"].includes(block.name)) return null;
  const result = parseCommandToolResult(block.result);
  if (block.name === "terminate_command") {
    if (result.status === "runtime_lost") return "error";
    if (["cancelled", "exited", "timed_out"].includes(result.status ?? "")) return "done";
    return null;
  }
  if (result.sandboxDenied || result.status === "runtime_lost" || result.status === "timed_out") {
    return "error";
  }
  if (result.status === "cancelled") return "warning";
  if (result.status === "running") return "running";
  if (result.status === "exited") {
    return result.exitCode === 0 ? "done" : "error";
  }
  if (["approval_denied", "approval_expired", "approval_cancelled"].includes(result.error)) {
    return "warning";
  }
  return null;
}

function statusFor(block: ToolBlock): ToolActivityStatus {
  if (block.status === "running") return "running";
  const filesystem = filesystemStatus(block);
  if (filesystem) return filesystem;
  const command = commandStatus(block);
  if (command) return command;
  return block.status === "error" ? "error" : "done";
}

export function toolPresentation(block: ToolBlock): ToolPresentation {
  const status = statusFor(block);
  const standalone = block.name === "request_social_auth";
  return {
    summary: summaryFor(block, parseObject(block.args)),
    category: categoryFor(block.name),
    status,
    standalone,
    joinable: !standalone,
  };
}

export function toolActivityStatus(blocks: ToolBlock[]): ToolActivityStatus {
  const statuses = blocks.map((block) => toolPresentation(block).status);
  if (statuses.includes("running")) return "running";
  if (statuses.includes("error")) return "error";
  if (statuses.includes("warning")) return "warning";
  return "done";
}

export function toolActivitySummary(blocks: ToolBlock[], live = true): string {
  if (blocks.length === 0) return "工具活动";
  if (blocks.length === 1) return toolPresentation(blocks[0]).summary;
  if (live) {
    const foreground = blocks.find((block) => block.name === "computer_act"
      && block.status === "running" && parseObject(block.args).foreground === true);
    if (foreground) return toolPresentation(foreground).summary;
  }
  const status = toolActivityStatus(blocks);
  const categories = [...new Set(blocks.map((block) => toolPresentation(block).category))];
  const visible = categories.slice(0, 3).map((category) => CATEGORY_LABELS[category]);
  const suffix = categories.length > visible.length ? " 等" : "";
  const actions = `${visible.join("、")}${suffix}`;
  if (status === "running") {
    return live
      ? `正在执行 ${blocks.length} 个步骤：${actions}`
      : `执行 ${blocks.length} 个步骤：${actions}`;
  }
  return `执行了 ${blocks.length} 个步骤：${actions}`;
}

export function buildMessagePresentationSegments(
  blocks: MessageBlock[],
): MessagePresentationSegment[] {
  const segments: MessagePresentationSegment[] = [];
  let pending: ToolBlock[] = [];
  let pendingStart = -1;

  const flush = (endIndex: number) => {
    if (pending.length === 0) return;
    segments.push({
      kind: "toolActivity",
      id: `tool-activity:${pending[0].toolCallId}`,
      blocks: pending,
      startIndex: pendingStart,
      endIndex,
    });
    pending = [];
    pendingStart = -1;
  };

  blocks.forEach((block, index) => {
    if (block.kind !== "tool") {
      flush(index - 1);
      segments.push({ kind: "block", block, startIndex: index, endIndex: index });
      return;
    }

    const presentation = toolPresentation(block);
    if (presentation.standalone) {
      flush(index - 1);
      segments.push({
        kind: "interactiveTool",
        block,
        startIndex: index,
        endIndex: index,
      });
      return;
    }

    if (!presentation.joinable) {
      flush(index - 1);
      segments.push({
        kind: "toolActivity",
        id: `tool-activity:${block.toolCallId}`,
        blocks: [block],
        startIndex: index,
        endIndex: index,
      });
      return;
    }

    if (pending.length === 0) pendingStart = index;
    pending.push(block);
  });

  flush(blocks.length - 1);
  return segments;
}
