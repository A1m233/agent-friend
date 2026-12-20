// @vitest-environment jsdom

import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CommandProcessSnapshot } from "@/services/api/commandRuntime";
import type { ToolBlock } from "@/types/chat";
import { useCommandRuntimeStore } from "@/stores/commandRuntime";
import { useConversationStore } from "@/stores/conversation";
import { ToolCard } from "./ToolCard";

(
  globalThis as typeof globalThis & {
    IS_REACT_ACT_ENVIRONMENT?: boolean;
  }
).IS_REACT_ACT_ENVIRONMENT = true;

const command: ToolBlock = {
  kind: "tool", toolCallId: "command", name: "host_process_start",
  args: JSON.stringify({ argv: ["fixture"] }), status: "done",
};

const exited: CommandProcessSnapshot = {
  process_id: "proc_fixture", tool_call_id: "command", session_id: "session-a", run_id: "run-a",
  mode: "buffered", started_at: "2026-08-24T00:00:00Z", status: "exited",
  execution_result: "exited", resource_state: "unverified", phase: "finished",
  exit_code: 0, sandbox_denied: false, version: 2,
  output_seq: 0, dropped_bytes: 0, stdout: "", stderr: "", pty: "",
};

describe("ToolCard", () => {
  let container: HTMLDivElement;
  let root: Root;
  const originalResizeObserver = globalThis.ResizeObserver;

  beforeEach(() => {
    useCommandRuntimeStore.getState().clear();
    globalThis.ResizeObserver = class ResizeObserverStub implements ResizeObserver {
      readonly observe = () => undefined;
      readonly unobserve = () => undefined;
      readonly disconnect = () => undefined;
    };
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    globalThis.ResizeObserver = originalResizeObserver;
    useConversationStore.setState({ currentSessionId: null, runSnapshots: {} });
  });

  it.each([false, true])("bounds parameters and results independently in both layouts (embedded=%s)", async (embedded) => {
    const block: ToolBlock = {
      kind: "tool",
      toolCallId: "search",
      name: "web_search",
      args: JSON.stringify({ query: "Codex" }),
      result: JSON.stringify({ results: ["one", "two"] }),
      status: "done",
    };

    await act(async () => root.render(createElement(ToolCard, { block, embedded })));
    if (!embedded) await act(async () => container.querySelector<HTMLButtonElement>("button")!.click());

    const parameters = container.querySelector('section[aria-label="参数"]');
    const result = container.querySelector('section[aria-label="结果"]');
    expect(parameters).not.toBeNull();
    expect(result).not.toBeNull();
    expect(parameters?.textContent).toContain("Codex");
    expect(result?.textContent).toContain("one");
    expect(result?.querySelector("pre")?.textContent).toContain(
      '{\n  "results": [\n    "one",\n    "two"\n  ]\n}',
    );

    const scrollAreas = [...container.querySelectorAll('[data-slot="scroll-area"]')];
    expect(scrollAreas).toHaveLength(2);
    for (const scrollArea of scrollAreas) {
      expect(scrollArea.classList.contains("max-h-52")).toBe(true);
      const viewport = scrollArea.querySelector('[data-slot="scroll-area-viewport"]');
      expect(viewport?.classList.contains("max-h-52")).toBe(true);
      expect(viewport?.classList.contains("overscroll-auto")).toBe(true);
      expect(viewport?.classList.contains("overscroll-contain")).toBe(false);
    }
  });

  it("keeps a computer dispatch receipt separate from confirmation of the user goal", async () => {
    const block: ToolBlock = {
      kind: "tool", toolCallId: "act", name: "computer_act", status: "done",
      args: JSON.stringify({ actions: [{ type: "press_key", key: "tab" }] }),
      result: JSON.stringify({ status: "dispatched", effects: ["unverifiable"], sent_count: 1 }),
    };
    await act(async () => root.render(createElement(ToolCard, { block })));
    expect(container.textContent).toContain("已返回操作回执");
    expect(container.textContent).not.toContain("已完成");
  });

  it.each(["accepted", "unknown"])("keeps application %s separate from command controls", async (status) => {
    const block: ToolBlock = {
      kind: "tool", toolCallId: "launch", name: "launch_desktop_application",
      args: JSON.stringify({ executable_path: "C:\\Apps\\MuMuPlayer.exe" }),
      result: JSON.stringify({ status }), status: status === "accepted" ? "done" : "error",
    };
    await act(async () => root.render(createElement(ToolCard, { block })));
    expect(container.textContent).toContain("打开桌面应用");
    expect(container.textContent).toContain(status === "accepted" ? "已提交打开请求" : "启动结果未知");
    expect(container.textContent).toContain(status === "accepted" ? "仍需检查" : "不要直接重复启动");
    expect(container.querySelector("button")).toBeNull();
    expect(container.textContent).not.toContain("已完成");
  });

  it("announces disclosure before expanding a standalone tool card", async () => {
    const block: ToolBlock = {
      kind: "tool",
      toolCallId: "search",
      name: "web_search",
      args: JSON.stringify({ query: "Codex" }),
      result: "search result",
      status: "done",
    };
    const onDisclosureChange = vi.fn(() => {
      expect(container.textContent).not.toContain("search result");
    });
    await act(async () => root.render(createElement(ToolCard, {
      block,
      onDisclosureChange,
    })));

    await act(async () => (container.querySelector("button") as HTMLButtonElement).click());

    expect(onDisclosureChange).toHaveBeenCalledOnce();
    expect(container.textContent).toContain("search result");
  });

  it("renders filesystem read content as text with paging metadata", async () => {
    const block: ToolBlock = {
      kind: "tool",
      toolCallId: "read",
      name: "filesystem_read_text",
      args: JSON.stringify({ relative_path: "notes.md" }),
      result: JSON.stringify({
        ok: true,
        path: "notes.md",
        content: "first\nsecond\n",
        encoding: "utf-8",
        start_line: 1,
        start_column: 0,
        end_line: 2,
        end_column: 7,
        total_lines: 4,
        truncated: true,
        next_start_line: 3,
        next_start_column: 0,
      }),
      status: "done",
    };

    await act(async () => root.render(createElement(ToolCard, { block, embedded: true })));

    const result = container.querySelector('section[aria-label="结果"]');
    expect(result?.querySelector("pre")?.textContent).toBe("first\nsecond\n");
    expect(result?.textContent).toContain("notes.md · UTF-8");
    expect(result?.textContent).toContain("已截断；下一段从第 3 行开始");
    expect(result?.textContent).not.toContain('"content"');
    expect(result?.textContent).not.toContain("\\n");
  });

  it.each([
    ["exec_command", "session_workspace_usage_unavailable"],
    ["host_process_start", "session_workspace_quota_exceeded"],
    ["session_files", "session_workspace_access_denied_recoverable"],
  ])("keeps historical %s failures readable without offering retired maintenance", async (name, error) => {
    useConversationStore.setState({ currentSessionId: "session-a" });
    const block: ToolBlock = {
      ...command, name, status: "error",
      result: JSON.stringify({
        error, message: "请到设置核对并恢复访问。", process_status: "not_started",
        workspace: { reason: "access_denied", recovery_state: "requires_confirmation" },
      }),
    };
    await act(async () => root.render(createElement(ToolCard, { block })));
    expect(container.textContent).toContain(name === "session_files" ? "未创建附件副本" : "命令未启动");
    expect(container.textContent).toContain("当时");
    expect(container.textContent).not.toContain("恢复访问");
    expect(container.textContent).not.toContain("查看会话工作区");
    expect(container.querySelector('[aria-label="工作区恢复"]')).toBeNull();
    if (name === "session_files") {
      await act(async () => container.querySelector<HTMLButtonElement>("button")!.click());
      expect(container.querySelector('section[aria-label="结果"]')?.textContent).toContain(error);
    }
  });

  it("distinguishes an actual root denial from a retired count failure with the same code", async () => {
    const block: ToolBlock = {
      ...command, status: "error",
      result: JSON.stringify({
        error: "session_workspace_usage_unavailable", process_status: "not_started",
        message: "会话工作目录访问被拒绝。", workspace: { reason: "access_denied" },
      }),
    };
    await act(async () => root.render(createElement(ToolCard, { block })));
    expect(container.textContent).toContain("会话工作目录访问被拒绝");
    expect(container.textContent).not.toContain("用量");
    expect(container.textContent).not.toContain("查看会话工作区");
  });

  it.each(["session_files", "exec_command"])("keeps the pending maintenance link for %s", async (name) => {
    const block: ToolBlock = {
      ...command, name, status: "error",
      result: JSON.stringify({ error: "workspace_maintenance_pending", message: "维护尚未结清。" }),
    };
    await act(async () => root.render(createElement(ToolCard, { block })));
    expect(container.textContent).toContain("维护尚未结清");
    expect(container.textContent).toContain("查看会话工作区");
  });

  it("separates root exit from live resource confirmation while stopping", async () => {
    const stopping: CommandProcessSnapshot = {
      ...exited, status: "stopping", phase: "stopping", exit_code: -1,
    };
    useCommandRuntimeStore.setState({ processes: { proc_fixture: stopping } });
    await act(async () => root.render(createElement(ToolCard, {
      block: { ...command, status: "running" },
    })));
    expect(container.textContent).toContain("主进程已退出，资源释放待核实");
    expect(container.querySelector("button")).toBeNull();
  });

  it("updates only the resource evidence of a persisted exit for the same operation", async () => {
    useConversationStore.setState({ currentSessionId: exited.session_id });
    const block = { ...command, result: JSON.stringify({ ...exited, stdout: "saved output" }) };
    await act(async () => root.render(createElement(ToolCard, { block })));
    expect(container.textContent).toContain("退出码 0");
    expect(container.textContent).toContain("主进程已退出，记录时尚未确认资源释放");
    const closed: CommandProcessSnapshot = { ...exited, resource_state: "closed", version: 3 };
    for (const other of [
      { ...closed, process_id: "proc_other" },
      { ...closed, session_id: "session-b" },
      { ...closed, tool_call_id: "another" },
    ]) {
      await act(async () => useCommandRuntimeStore.setState({
        processes: { [other.process_id]: other },
      }));
      expect(container.textContent).toContain("记录时尚未确认资源释放");
    }
    await act(async () => useCommandRuntimeStore.setState({
      processes: { proc_fixture: closed },
    }));
    expect(container.textContent).not.toContain("尚未确认");
    expect(container.textContent).toContain("资源已释放");
    expect(container.textContent).toContain("saved output");
    expect(container.querySelector("button")).toBeNull();
  });

  it("shows the nested historical exit without reviving a stop action", async () => {
    useConversationStore.setState({
      currentSessionId: exited.session_id,
      runSnapshots: {
        "run-a": {
          session_id: exited.session_id, run_id: exited.run_id, status: "running",
          created_at: exited.started_at, started_at: exited.started_at, finished_at: null,
          channel: "text", outcome: null, reason_code: "", origin: null, control_scope: null, version: 1,
        },
      },
    });
    useCommandRuntimeStore.setState({
      processes: {
        proc_fixture: {
          ...exited, status: "running", phase: "running", exit_code: null,
          resource_state: "active", execution_result: "unknown", version: 1,
        },
      },
    });
    const block: ToolBlock = {
      ...command, status: "error",
      result: JSON.stringify({
        status: "failed", error: "process_termination_unconfirmed", message: "等待超时",
        process: { ...exited, status: "stopping", phase: "stopping", exit_code: -1 },
      }),
    };
    await act(async () => root.render(createElement(ToolCard, { block })));
    expect(container.textContent).toContain("等待超时");
    expect(container.textContent).toContain("主进程已退出，记录时尚未确认资源释放");
    expect(container.textContent).not.toContain("正在停止");
    expect(container.querySelector("button")).toBeNull();
  });

  it("treats a saved streaming start as historical without a matching process", async () => {
    const block: ToolBlock = {
      ...command, args: JSON.stringify({ mode: "streaming" }),
      result: JSON.stringify({ status: "running", process_id: "proc_fixture" }),
    };
    await act(async () => root.render(createElement(ToolCard, { block })));
    expect(container.textContent).toContain("记录时运行中");
    expect(container.querySelector("button")).toBeNull();
  });

  it("does not infer resource release or a pending cleanup from a legacy exit code", async () => {
    const block = { ...command, result: JSON.stringify({ status: "exited", exit_code: 0 }) };
    await act(async () => root.render(createElement(ToolCard, { block })));
    expect(container.textContent).toContain("退出码 0");
    expect(container.textContent).not.toContain("资源");
  });

  it("labels an agent-requested command termination without changing the card layout", async () => {
    useCommandRuntimeStore.setState({
      processes: {
        proc_fixture: {
          process_id: "proc_fixture",
          session_id: "session-a",
          run_id: "run-a",
          tool_call_id: "command",
          mode: "streaming",
          status: "cancelled",
          started_at: "2026-08-24T00:00:00Z",
          finished_at: "2026-08-24T00:00:01Z",
          duration_seconds: 1,
          output_seq: 0,
          dropped_bytes: 0,
          exit_code: 1,
          sandbox_denied: false,
          terminal_reason: "agent_requested",
          sandbox_type: "windows",
          version: 2,
          stdout: "",
          stderr: "",
          pty: "",
        },
      },
    });
    const block: ToolBlock = {
      kind: "tool",
      toolCallId: "command",
      name: "exec_command",
      args: JSON.stringify({ mode: "streaming" }),
      result: JSON.stringify({ status: "running", process_id: "proc_fixture" }),
      status: "done",
    };

    await act(async () => root.render(createElement(ToolCard, { block, embedded: true })));

    expect(container.textContent).toContain("Agent 已终止");
    expect(container.textContent).not.toContain("交互式进程运行中");
  });
});
