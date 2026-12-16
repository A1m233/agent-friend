// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { toFriendlyError } from "@/services/http";
import { workspaceMaintenanceApi as api, type WorkspaceMaintenance } from "@/services/api/workspaceRecovery";
import { WorkspaceMaintenancePanel } from "./WorkspaceMaintenancePanel";

vi.mock("@/services/api/workspaceRecovery", () => ({
  workspaceMaintenanceApi: { list: vi.fn(), resolveCleanup: vi.fn(), recheck: vi.fn() },
}));

let container: HTMLDivElement;
let root: Root;
let catalog: WorkspaceMaintenance;

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  catalog = {
    sessions: [{ session_id: "s", session_title: "整理资料", origin_kind: "inner_world" }],
    cleanups: [], blockers: [],
  };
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

it("ignores retired counting failures even when an older host offers recovery", async () => {
  const legacy = {
    ...catalog, available: true,
    failures: [{
      ...catalog.sessions[0], fault_id: "incident", episode_id: "episode", source: "attachment",
      created: 1, operation: null, resolved: false,
    }],
  };
  vi.mocked(api.list).mockResolvedValueOnce(legacy);
  await mount();
  expect(container.textContent).toContain("暂无待处理的工作区记录");
  expect(button("检查此工作区")).toBeUndefined();
  expect(button("恢复工作区访问")).toBeUndefined();
  expect(button("请求管理员恢复")).toBeUndefined();
  expect(api.recheck).not.toHaveBeenCalled();
});

it("keeps unsettled maintenance visible until the original owner releases it", async () => {
  catalog.blockers.push({
    kind: "maintenance", state: "running", operation_id: "op", session_id: "s", action: "recheck",
  });
  await mount();
  expect(container.textContent).toContain("内心活动 · 整理资料");
  expect(container.textContent).toContain("维护操作尚未结束");
  expect(api.recheck).not.toHaveBeenCalled();
  vi.mocked(api.recheck).mockResolvedValue({ blockers: [] });
  vi.mocked(api.list).mockResolvedValue({ ...catalog, blockers: [] });
  await click("核对工作区占用");
  expect(api.recheck).toHaveBeenCalledExactlyOnceWith();
  expect(container.textContent).toContain("当前没有待核对的工作区占用");
  expect(container.textContent).not.toContain("维护操作尚未结束");
  expect(api.resolveCleanup).not.toHaveBeenCalled();
});

it("does not turn an unavailable catalog into a healthy empty list", async () => {
  vi.mocked(api.list).mockRejectedValueOnce({ status: 503 });
  await mount();
  expect(container.textContent).toContain("暂时无法读取工作区记录");
  expect(container.textContent).not.toContain("暂无待处理");
  expect(button("核对工作区占用")).toBeUndefined();
  await click("刷新工作区记录");
  expect(button("核对工作区占用")).toBeDefined();
});

it.each([
  ["busy", "工作区管理数据正在使用中，请稍后刷新工作区记录。"],
  ["incompatible", "当前版本的 AF 无法识别工作区管理数据。请保留原文件，使用兼容版本的 AF 打开。"],
])("shows catalog guidance for %s until a successful refresh", async (reason, message) => {
  const detail = { error: "workspace_state_unavailable", state_reason: reason, message };
  vi.mocked(api.list).mockRejectedValueOnce(toFriendlyError({
    isAxiosError: true, response: { status: 503, data: { detail } },
  }));
  await mount();
  expect(container.querySelector('[role="alert"]')?.textContent).toBe(message);
  expect(button("恢复工作区访问")).toBeUndefined();
  expect(button("核对工作区占用")).toBeUndefined();
  await click("刷新工作区记录");
  expect(container.textContent).not.toContain(message);
  expect(button("核对工作区占用")).toBeDefined();
  expect(api.recheck).not.toHaveBeenCalled();
});

it("keeps the catalog fallback for other failures and hides stale actions", async () => {
  await mount();
  expect(button("核对工作区占用")).toBeDefined();
  vi.mocked(api.list).mockRejectedValueOnce({
    code: "workspace_recovery_unavailable", status: 503, friendly: "other service message",
  });
  await click("刷新工作区记录");
  expect(container.textContent).toContain("暂时无法读取工作区记录");
  expect(container.textContent).not.toContain("other service message");
  expect(button("核对工作区占用")).toBeUndefined();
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

it("keeps incomplete cleanup visible without reissuing a destructive request on refresh", async () => {
  catalog.cleanups.push({
    case_id: "case-a", session_id: "deleted", session_title: null,
    status: "partial", can_retain: false, can_retry_cleanup: true,
  });
  vi.mocked(api.resolveCleanup).mockResolvedValue({ status: "partial" });
  await mount();
  await click("继续清理剩余文件");
  await click("确认永久清理");
  expect(container.textContent).toContain("仍有待核对的清理记录");
  expect(container.textContent).not.toContain("原工作区清理完成");
  await click("刷新工作区记录");
  expect(button("继续清理剩余文件")).toBeDefined();
  expect(api.resolveCleanup).toHaveBeenCalledExactlyOnceWith("case-a", "retry_cleanup");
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
});
