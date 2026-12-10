// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  workspaceMaintenanceApi as api, workspaceRecoveryApi as chat,
  type WorkspaceMaintenance, type WorkspaceFailure,
} from "@/services/api/workspaceRecovery";
import { WorkspaceMaintenancePanel } from "./WorkspaceMaintenancePanel";

vi.mock("@/services/api/workspaceRecovery", () => ({
  workspaceMaintenanceApi: {
    list: vi.fn(), start: vi.fn(), get: vi.fn(), prepareAdmin: vi.fn(), resolveCleanup: vi.fn(), recheck: vi.fn(),
  },
  workspaceRecoveryApi: {
    start: vi.fn(), prepareAdmin: vi.fn(), launchAdmin: vi.fn(), adminAvailable: vi.fn(),
  },
  isAdminRecoveryWindow: () => true,
}));

let container: HTMLDivElement;
let root: Root;
let catalog: WorkspaceMaintenance;
let failure: WorkspaceFailure;

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  failure = {
    session_id: crypto.randomUUID(), session_title: "整理资料", origin_kind: "inner_world",
    fault_id: crypto.randomUUID(), episode_id: crypto.randomUUID(), source: "attachment", created: 1,
    operation: null, resolved: false,
  };
  catalog = { available: true, sessions: [failure], failures: [failure], cleanups: [], blockers: [] };
  vi.mocked(api.list).mockResolvedValue(catalog);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

async function mount() {
  await act(async () => root.render(createElement(WorkspaceMaintenancePanel)));
}

function button(label: string) {
  return Array.from(document.querySelectorAll("button")).find((b) => b.textContent === label);
}

async function click(label: string) {
  const target = button(label);
  expect(target, label).toBeDefined();
  await act(async () => target!.click());
}

it("shows one user maintenance action for a repeated inner-world incident without opening a chat", async () => {
  catalog.failures.push({ ...failure, fault_id: "other-call", source: "command", tool_call_id: "event" });
  vi.mocked(api.start).mockResolvedValue({
    session_id: failure.session_id, operation_id: "op", status: "verified", usage_status: "compliant",
    phase: "complete", version: 2,
  });
  await mount();
  expect(container.textContent).toContain("内心活动 · 整理资料");
  expect(container.querySelectorAll('[aria-label="工作区恢复"]')).toHaveLength(1);
  expect(api.start).not.toHaveBeenCalled();
  const start = button("恢复工作区访问")!;
  await act(async () => { start.click(); start.click(); });
  expect(api.start).toHaveBeenCalledExactlyOnceWith(failure.fault_id, expect.any(String));
  expect(chat.start).not.toHaveBeenCalled();
  expect(chat.launchAdmin).not.toHaveBeenCalled();
  expect(container.textContent).toContain("原任务没有自动重跑");
});

it("reopens an existing operation and checks eligibility without launching an administrator action", async () => {
  failure.operation = { session_id: failure.session_id, operation_id: "op", status: "failed", phase: "check", version: 4 };
  vi.mocked(api.get).mockResolvedValue({ ...failure.operation, admin_recovery_available: true });
  vi.mocked(chat.adminAvailable).mockResolvedValue(true);
  await mount();
  expect(api.get).toHaveBeenCalledExactlyOnceWith("op", expect.any(AbortSignal));
  expect(button("请求管理员恢复")).toBeDefined();
  expect(api.prepareAdmin).not.toHaveBeenCalled();
  expect(chat.launchAdmin).not.toHaveBeenCalled();
  expect(api.start).not.toHaveBeenCalled();
});

it("does not offer recovery for an episode already cleared by host inspection", async () => {
  failure.resolved = true;
  await mount();
  expect(container.textContent).toContain("访问问题已解除");
  expect(button("恢复工作区访问")).toBeUndefined();
  expect(api.start).not.toHaveBeenCalled();
});

it("does not turn an unavailable catalog into a healthy empty list", async () => {
  vi.mocked(api.list).mockRejectedValueOnce({ status: 503 });
  await mount();
  expect(container.textContent).toContain("暂时无法读取工作区记录");
  expect(container.textContent).not.toContain("暂无待处理");
  expect(button("核对工作区占用")).toBeUndefined();
  await click("刷新工作区记录");
  expect(button("恢复工作区访问")).toBeDefined();
});

it("keeps an unverified receipt read-only and only rechecks resources on explicit request", async () => {
  catalog.cleanups.push({
    case_id: "unbound", session_id: null, session_title: null, status: "failed", error: "workspace_root_changed",
    can_retain: false, can_retry_cleanup: false,
  });
  catalog.blockers.push({ kind: "host", state: "unknown", operation_id: "op", session_id: null, action: "restart_system" });
  vi.mocked(api.recheck).mockResolvedValue({ blockers: catalog.blockers });
  await mount();
  expect(container.textContent).toContain("原工作区身份已变化");
  expect(container.textContent).toContain("重新启动");
  expect(button("继续清理剩余文件")).toBeUndefined();
  expect(button("保留对话")).toBeUndefined();
  expect(api.recheck).not.toHaveBeenCalled();
  await click("核对工作区占用");
  expect(api.recheck).toHaveBeenCalledExactlyOnceWith();
  expect(api.resolveCleanup).not.toHaveBeenCalled();
});

it("inspects only the selected background workspace and does not turn a missing directory into a repair", async () => {
  catalog.failures = [];
  catalog.sessions.push({ session_id: "other", session_title: "普通对话", origin_kind: null });
  vi.mocked(api.recheck).mockResolvedValue({
    blockers: [], inspection: { session_id: failure.session_id, status: "absent", reason: null },
  });
  await mount();
  expect(button("检查此工作区")?.disabled).toBe(true);
  const previous = Element.prototype.scrollIntoView;
  Element.prototype.scrollIntoView = vi.fn();
  try {
    const select = container.querySelector<HTMLElement>('[role="combobox"]')!;
    await act(async () => { select.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })); });
    const choice = [...document.querySelectorAll<HTMLElement>('[role="option"]')]
      .find((option) => option.textContent?.includes("内心活动"));
    expect(choice).toBeDefined();
    await act(async () => { choice!.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
    await click("检查此工作区");
    expect(api.recheck).toHaveBeenCalledExactlyOnceWith(failure.session_id);
    expect(container.textContent).toContain("尚未创建工作区，无需恢复");
    expect(api.start).not.toHaveBeenCalled();
    expect(api.resolveCleanup).not.toHaveBeenCalled();
  } finally {
    Element.prototype.scrollIntoView = previous;
  }
});

it.each(["retain", "retry_cleanup"] as const)("requires confirmation and uses the retained case for %s", async (action) => {
  const retain = action === "retain";
  catalog.cleanups.push({
    case_id: "case-a", session_id: "original-session", session_title: retain ? "原会话" : null,
    status: "failed", error: retain ? "session_delete_unconfirmed" : "workspace_cleanup_failed",
    can_retain: retain, can_retry_cleanup: !retain,
  });
  vi.mocked(api.resolveCleanup).mockResolvedValue({ status: retain ? "retained" : "complete" });
  await mount();
  const open = retain ? "保留对话" : "继续清理剩余文件";
  await click(open);
  expect(document.body.textContent).toContain("original-session");
  await click("取消");
  expect(api.resolveCleanup).not.toHaveBeenCalled();
  await click(open);
  vi.mocked(api.list).mockResolvedValue({ ...catalog, cleanups: [] });
  await click(retain ? "确认保留" : "确认永久清理");
  expect(api.resolveCleanup).toHaveBeenCalledExactlyOnceWith("case-a", action);
  expect(button(open)).toBeUndefined();
  expect(container.textContent).toContain(retain ? "已保留原对话" : "原工作区清理完成");
  expect(api.start).not.toHaveBeenCalled();
});
