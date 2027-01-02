// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { ScheduledTask } from "@/services/api/scheduledTasks";
import { formatTimestamp } from "@/components/scheduling/presentation";

const mocks = vi.hoisted(() => ({ get: vi.fn(), list: vi.fn(), remove: vi.fn(), editor: vi.fn(), history: vi.fn(), taskId: "t" as string | null }));
const stopMocks = vi.hoisted(() => ({ cancel: vi.fn(), success: vi.fn(), error: vi.fn() }));
const push = vi.hoisted(() => ({ notify: vi.fn<(event: string, payload: unknown) => void>() }));
vi.mock("@/services/pushInvalidation", () => ({
  subscribePushInvalidation: (events: string[], refresh: (event: string, payload: unknown) => void) => {
    push.notify.mockImplementation((event, payload) => {
      if (events.includes(event)) refresh(event, payload);
    });
    return () => push.notify.mockReset();
  },
}));
vi.mock("@/services/api/runs", () => ({ runsApi: { cancel: stopMocks.cancel } }));
vi.mock("sonner", () => ({ toast: { success: stopMocks.success, error: stopMocks.error } }));
vi.mock("@/lib/model-config", () => ({
  useModelCatalogStore: Object.assign(() => ({ providers: [{ label: "Test connection", models: [{ id: "custom/connection/model", label: "Readable model" }] }] }), {
    getState: () => ({ load: async () => {} }),
  }),
}));
vi.mock("./navigation", () => ({
  useScheduledNavigation: (select: (state: { taskId: string | null }) => unknown) =>
    select({ taskId: mocks.taskId }),
  openScheduledTask: vi.fn(),
  openScheduledMessage: vi.fn(),
}));
vi.mock("@/services/api/scheduledTasks", () => ({
  scheduledTasksApi: {
    get: mocks.get,
    list: mocks.list,
    remove: mocks.remove,
    history: mocks.history,
  },
}));
const defaultHistory = {
      occurrences: [
        {
          id: "run-1",
          state: "terminal",
          outcome: "skipped",
          reason_code: "task_run_in_progress",
          scheduled_at_utc: "2026-10-06T00:00:00Z",
          started_at: null,
          finished_at: null,
          session_id: null,
          run_id: null,
          user_event_id: null,
          waiting_for_approval: false,
        },
      ],
    };
const directory = vi.hoisted(() => vi.fn(async () => ({
  items: [{ session_id: "s", title: "Bound title" }],
  prev_cursor: null, next_cursor: null, watermark: "1",
})));
vi.mock("@/services/api/sessions", () => ({ sessionsApi: { directory } }));
vi.mock("./TaskEditor", () => ({
  TaskEditor: (props: { task: ScheduledTask }) => {
    mocks.editor(props.task);
    return null;
  },
}));

import { ScheduledTasksApp } from "./App";

it.each(["run_finalizing", "already_terminal", "already_requested", "accepted"])(
  "rechecks the original occurrence after %s without claiming a task mutation", async (result) => {
    vi.useFakeTimers();
    mocks.get.mockResolvedValue({ id: "t", name: "Task", status: "active", schedule: {}, request_options: { attachments: [] } });
    const active = {
      ...defaultHistory.occurrences[0], session_id: "s", run_id: "r", state: "running", outcome: null, reason_code: "",
    };
    mocks.history.mockResolvedValue({ occurrences: [active] });
    if (result === "run_finalizing") {
      stopMocks.cancel.mockRejectedValueOnce({ code: result, status: 409, friendly: "正在收尾" });
    } else {
      stopMocks.cancel.mockResolvedValueOnce({ result });
    }
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const stop = () => container.querySelector<HTMLButtonElement>('button[aria-label="取消本次执行"]')!;
    try {
      await act(async () => root.render(createElement(ScheduledTasksApp, { active: true })));
      await act(async () => { stop().click(); stop().click(); });
      expect(stopMocks.cancel).toHaveBeenCalledExactlyOnceWith("s", "r");
      expect(mocks.history).toHaveBeenCalledTimes(2);
      expect(stopMocks.success).not.toHaveBeenCalled();
      expect(stopMocks.error).not.toHaveBeenCalled();
      expect(stop().disabled).toBe(true);
      await act(async () => stop().click());
      expect(stopMocks.cancel).toHaveBeenCalledOnce();
      mocks.history.mockResolvedValue({ occurrences: [
        { ...active, id: "next", run_id: "next" },
        { ...active, state: "terminal", outcome: "completed", reason_code: "end_turn" },
      ] });
      await act(async () => vi.advanceTimersByTimeAsync(30_000));
      expect(container.textContent).toContain("执行完成");
      expect(stop().disabled).toBe(false);
    } finally {
      await act(async () => root.unmount());
    }
  },
);

it("refreshes quietly every 30 seconds without flashing the footer", async () => {
  vi.useFakeTimers();
  mocks.taskId = null;
  mocks.list.mockResolvedValue({ tasks: [{ id: "t", name: "Task", status: "active" }] });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => root.render(createElement(ScheduledTasksApp, { active: true })));
    const footer = () => container.querySelector('[role="status"]')?.textContent;
    expect(footer()).toBe("已显示全部");
    await act(async () => vi.advanceTimersByTimeAsync(29999));
    expect(mocks.list).toHaveBeenCalledTimes(1);
    let finish!: (value: unknown) => void;
    mocks.list.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(footer()).toBe("已显示全部");
    await act(async () => finish({ tasks: [{ id: "t", name: "Updated task", status: "paused" }] }));
    expect(container.textContent).toContain("Updated task");
    expect(footer()).toBe("已显示全部");
  } finally {
    await act(async () => root.unmount());
  }
});

it("shows readable model names, closure reason and only actual start time", async () => {
  mocks.get.mockResolvedValue({ id: "t", name: "Task", status: "active", schedule: {}, request_options: { attachments: [], model: { model_id: "custom/connection/model" } } });
  const started = "2026-10-07T06:00:01Z";
  mocks.history.mockResolvedValue({ occurrences: [{
    ...defaultHistory.occurrences[0], outcome: "interrupted", reason_code: "runtime_restarted",
    started_at: started, finished_at: "2026-10-07T08:49:21Z",
    effective_options: { model: { model_id: "custom/connection/model" } },
  }] });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => root.render(createElement(ScheduledTasksApp, { active: true })));
    expect(container.querySelector("header")?.textContent).toContain("已启用");
    expect(container.textContent).toContain("Readable model");
    expect(container.textContent).not.toContain("custom/connection/model");
    expect(container.textContent).toContain("应用关闭，本次执行已中断");
    expect(container.textContent).toContain(`开始：${formatTimestamp(started)}`);
    expect(container.textContent).not.toContain("结束：");
    expect(container.textContent).not.toContain(new Date(defaultHistory.occurrences[0].scheduled_at_utc).toLocaleString());
  } finally {
    await act(async () => root.unmount());
  }
});

let intersect: () => void;
beforeEach(() => {
  mocks.taskId = "t";
  vi.clearAllMocks();
  mocks.history.mockResolvedValue(defaultHistory);
  vi.stubGlobal("IntersectionObserver", class {
    constructor(callback: (entries: { isIntersecting: boolean }[]) => void) {
      intersect = () => callback([{ isIntersecting: true }]);
    }
    observe() {}
    disconnect() {}
  });
});

it("uses an alert dialog whose cancel preserves the task and whose confirmation removes it once", async () => {
  mocks.get.mockResolvedValue({ id: "t", name: "Task", status: "active", schedule: {}, request_options: { attachments: [] } });
  mocks.remove.mockResolvedValue({});
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const deleteButton = () => container.querySelector<HTMLButtonElement>('button[aria-label="删除"]')!;
  try {
    await act(async () => root.render(createElement(ScheduledTasksApp, { active: true })));
    await act(async () => deleteButton().click());
    let dialog = document.querySelector('[role="alertdialog"]')!;
    expect(dialog.textContent).toContain("删除定时任务");
    const cancel = [...dialog.querySelectorAll("button")].find((button) => button.textContent === "取消")!;
    expect(document.activeElement).toBe(cancel);
    await act(async () => cancel.click());
    expect(mocks.remove).not.toHaveBeenCalled();
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
    await act(async () => deleteButton().click());
    dialog = document.querySelector('[role="alertdialog"]')!;
    await act(async () => [...dialog.querySelectorAll("button")].find((button) => button.textContent === "删除")!.click());
    expect(mocks.remove).toHaveBeenCalledTimes(1);
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
  } finally {
    await act(async () => root.unmount());
  }
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.replaceChildren();
});

it("appends on intersection once, retains loaded rows on refresh, and ignores an old page after navigation", async () => {
  vi.useFakeTimers();
  mocks.taskId = null;
  let names = Array.from({ length: 23 }, (_, i) => `task-${i}`);
  mocks.list.mockImplementation(async (offset: number, limit: number) => ({ tasks: names.slice(offset, offset + limit).map((name) => ({ id: name, name, status: "active" })) }));
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => root.render(createElement(ScheduledTasksApp, { active: true })));
    expect(container.textContent).toContain("task-19");
    expect(container.textContent).not.toContain("task-20");
    expect(container.textContent).not.toContain("下一页");
    await act(async () => { intersect(); intersect(); });
    expect(container.textContent).toContain("task-0");
    expect(container.textContent).toContain("task-22");
    expect(mocks.list.mock.calls.filter(([offset]) => offset === 20)).toHaveLength(1);
    expect(mocks.list.mock.calls.some(([offset]) => offset === 40)).toBe(false);
    names = ["inserted", ...names];
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(container.textContent).toContain("inserted");
    expect(container.textContent).toContain("task-22");
    let finish!: (value: unknown) => void;
    mocks.list.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    mocks.taskId = "other";
    mocks.get.mockResolvedValue({ id: "other", name: "New detail", status: "deleted", schedule: {}, request_options: { attachments: [] } });
    await act(async () => root.render(createElement(ScheduledTasksApp, { active: true })));
    await act(async () => finish({ tasks: [{ id: "stale", name: "stale list" }] }));
    expect(container.textContent).toContain("New detail");
    expect(container.textContent).not.toContain("stale list");
  } finally {
    await act(async () => root.unmount());
  }
});
it("reads only distinct task targets once across unchanged periodic refreshes", async () => {
  vi.useFakeTimers();
  mocks.taskId = null;
  mocks.list.mockResolvedValue({ tasks: ["s", "s", null].map((target_session_id, index) => ({
    id: String(index), name: String(index), status: "active", target_session_id,
  })) });
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(createElement(ScheduledTasksApp, { active: true })));
    expect(container.textContent?.match(/Bound title/g)).toHaveLength(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(directory).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      ids: ["s"], limit: 1, include_config: false, scope: "active",
    }));
  } finally {
    await act(async () => root.unmount());
  }
});
it("ignores chat traffic and unrelated approvals while rechecking a pending run on its former target", async () => {
  mocks.get.mockResolvedValue({
    id: "t", name: "Task", status: "active", target_session_id: "s", schedule: {},
    request_options: { attachments: [] },
  });
  mocks.history.mockResolvedValue({ occurrences: [{
    ...defaultHistory.occurrences[0], state: "running", session_id: "former", run_id: "r", outcome: null,
  }] });
  const root = createRoot(document.createElement("div"));
  try {
    await act(async () => root.render(createElement(ScheduledTasksApp, { active: true })));
    await act(async () => {
      push.notify("session://changed", { session_id: "s", change_kind: "content" });
      push.notify("session://changed", { session_id: "s", change_kind: "metadata" });
      push.notify("session://run-changed", { session_id: "other" });
      push.notify("session://filesystem-approval", { session_id: "other" });
      push.notify("session://command-runtime", { session_id: "other" });
    });
    expect(mocks.history).toHaveBeenCalledOnce();
    await act(async () => push.notify("session://filesystem-approval", { session_id: "former" }));
    await act(async () => push.notify("session://changed", { session_id: "s", change_kind: "archived" }));
    await act(async () => push.notify("session://push-reconnected", {}));
    expect(mocks.history).toHaveBeenCalledTimes(4);
    expect(directory).toHaveBeenCalledOnce();
  } finally {
    await act(async () => root.unmount());
  }
});

it("coalesces changes during loading and permits a failed title read to retry independently", async () => {
  mocks.taskId = null;
  let finish!: (value: unknown) => void;
  mocks.list.mockResolvedValue({ tasks: [{ id: "t", name: "Restored", status: "active", target_session_id: "s" }] })
    .mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
  directory.mockRejectedValueOnce({ status: 503 });
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(createElement(ScheduledTasksApp, { active: true })));
    await act(async () => {
      push.notify("scheduled-tasks://changed", {});
      push.notify("scheduled-tasks://changed", {});
      finish({ tasks: [] });
    });
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("Restored");
    await act(async () => [...container.querySelectorAll("button")]
      .find((button) => button.textContent === "重新加载目标会话")!.click());
    expect(container.textContent).toContain("Bound title");
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(directory).toHaveBeenCalledTimes(2);
  } finally {
    await act(async () => root.unmount());
  }
});
it("keeps the edited revision frozen when background refresh observes another writer", async () => {
  vi.useFakeTimers();
  const task: ScheduledTask = {
    notify_bound_im: false,
    id: "t",
    name: "Original",
    instruction: "hello",
    target_session_id: "s",
    revision: 1,
    schedule: { kind: "fixed_interval", interval_seconds: 3600 },
    request_options: { attachments: [], model: null, approval_mode: null },
    status: "active",
    next_fire_at_utc: null,
    pause_reason: "",
    needs_target: false,
    skill_id: null,
  };
  mocks.get.mockResolvedValue(task);
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => {
      root.render(createElement(ScheduledTasksApp, { active: true }));
    });
    expect(container.textContent).toContain(
      "该任务上一次执行尚未结束，本次已跳过",
    );
    const edit = [...container.querySelectorAll("button")].find(
      (button) => button.getAttribute("aria-label") === "编辑",
    );
    expect(edit).toBeDefined();
    await act(async () => {
      edit!.click();
    });
    expect(mocks.editor.mock.lastCall?.[0].revision).toBe(1);
    mocks.get.mockResolvedValue({
      ...task,
      name: "Changed elsewhere",
      revision: 2,
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(mocks.get).toHaveBeenCalledTimes(2);
    expect(mocks.editor.mock.lastCall?.[0].revision).toBe(1);
  } finally {
    await act(async () => {
      root.unmount();
    });
  }
});
