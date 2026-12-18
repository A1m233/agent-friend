// @vitest-environment jsdom

import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { commandRuntimeApi, type CommandRuntimeStatus, type SandboxRecoverySnapshot } from "@/services/api/commandRuntime";
import { useCommandRuntimeStore } from "@/stores/commandRuntime";
import { PermissionPanel } from "./PermissionPanel";
import { workspaceMaintenanceApi } from "@/services/api/workspaceRecovery";

vi.mock("@/stores", () => import("@/stores/commandRuntime"));
vi.mock("@/lib/permissions", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/permissions")>(),
  usePermissionSnapshot: () => ({ items: [], activeFlow: null, refreshing: false }),
  refreshPermissions: vi.fn().mockResolvedValue({ items: [], activeFlow: null, refreshing: false }),
}));

const repairRequired: CommandRuntimeStatus = {
  platform: "windows", available: true, windows_sandbox_ready: false,
  requires_windows_sandbox_setup: true,
  sandbox_capability: { state: "repair_required", supported: true, ready: false, version: 1 },
};
let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  useCommandRuntimeStore.getState().clear();
  vi.spyOn(workspaceMaintenanceApi, "list").mockResolvedValue({
    sessions: [], cleanups: [], blockers: [],
  });
  vi.spyOn(commandRuntimeApi, "status").mockResolvedValue(repairRequired);
  container = document.createElement("div");
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function button(label: string) {
  const match = Array.from(container.querySelectorAll("button")).find((el) => el.textContent === label);
  if (!match) throw new Error(`Missing button: ${label}`);
  return match;
}

it("shows a past repair as history when the sandbox has since failed", async () => {
  vi.mocked(commandRuntimeApi.status).mockResolvedValue({
    ...repairRequired, recovery: {
      recovery_id: "previous", phase: "finished", result: "succeeded", version: 4,
      created_at: 1, updated_at: 2, deadline_at: 481, cancel_requested: false,
      blockers: [], available_actions: [],
    },
  });
  await act(async () => root.render(createElement(PermissionPanel)));
  expect(container.textContent).toContain("上次修复通过了验证");
  expect(container.textContent).not.toContain("可以重新发起命令");
  expect(button("开始准备").disabled).toBe(false);
});

it("can start sandbox repair even when the global approval query returns 422", async () => {
  const pending = vi.spyOn(commandRuntimeApi, "pending").mockRejectedValue({ status: 422 });
  vi.spyOn(commandRuntimeApi, "processes").mockResolvedValue([]);
  const setup = vi.spyOn(commandRuntimeApi, "setupWindowsSandbox").mockResolvedValue({
    recovery_id: "repair-1", phase: "finished", result: "blocked", version: 3,
    created_at: 1, updated_at: 2, deadline_at: 481, cancel_requested: false,
    blockers: [], available_actions: ["recheck"],
  });
  await expect(useCommandRuntimeStore.getState().refresh()).rejects.toMatchObject({ status: 422 });
  await act(async () => root.render(createElement(PermissionPanel)));
  expect(container.textContent).toContain("需要修复");
  expect(button("开始准备").disabled).toBe(false);
  await act(async () => button("开始准备").click());
  expect(setup).toHaveBeenCalledOnce();
  expect(pending).toHaveBeenCalledOnce();
});

it("shows a failed status read and recovers on recheck", async () => {
  vi.mocked(commandRuntimeApi.status).mockRejectedValueOnce(new Error("offline"));
  await act(async () => root.render(createElement(PermissionPanel)));
  expect(container.textContent).toContain("读取失败，可重新检测");
  expect(container.textContent).not.toContain("开始准备");
  await act(async () => button("重新检测").click());
  expect(container.textContent).not.toContain("读取失败");
  expect(button("开始准备").disabled).toBe(false);
});

it.each([
  { proof: "same", offersRestart: true, current: true, expectsRestart: true },
  { proof: "unknown", offersRestart: true, current: true, expectsRestart: false },
  { proof: undefined, offersRestart: true, current: true, expectsRestart: false },
  { proof: "same", offersRestart: false, current: true, expectsRestart: false },
  { proof: "same", offersRestart: true, current: false, expectsRestart: false },
] as const)("shows restart guidance only for a current verified blocker: %j", async ({
  proof, offersRestart, current, expectsRestart,
}) => {
  const recovery: SandboxRecoverySnapshot = {
    recovery_id: "repair", runtime_instance_id: current ? "current" : "old", phase: "finished",
    result: "blocked", version: 2, created_at: 1, updated_at: 2, deadline_at: 480,
    cancel_requested: false, available_actions: ["recheck", "export_diagnostics"],
    blockers: [{ operation_id: "setup", reason: "elevated_helper_unconfirmed", boot_proof: proof,
      available_actions: offersRestart ? ["recheck", "restart_windows", "export_diagnostics"] : ["recheck", "export_diagnostics"] }],
  };
  vi.mocked(commandRuntimeApi.status).mockResolvedValue({
    ...repairRequired, runtime_instance_id: "current", recovery,
  });
  await act(async () => root.render(createElement(PermissionPanel)));
  expect(container.textContent?.includes("电源菜单选择“重新启动”")).toBe(expectsRestart);
  expect(button("重新核对").disabled).toBe(false);
  if (!current) expect(container.textContent).toContain("上次修复受阻");
  else if (!expectsRestart) expect(container.textContent).toContain("导出诊断包");
});
