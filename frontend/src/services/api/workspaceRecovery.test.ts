import { beforeEach, expect, it, vi } from "vitest";
import { workspaceMaintenanceApi, workspaceRecoveryApi } from "./workspaceRecovery";

const { get, post, invoke, windowInfo, isTauri } = vi.hoisted(() => ({
  get: vi.fn(), post: vi.fn(), invoke: vi.fn(), windowInfo: vi.fn(), isTauri: vi.fn(),
}));
vi.mock("../http", () => ({ http: { get, post } }));
vi.mock("@tauri-apps/api/core", () => ({ invoke }));
vi.mock("@tauri-apps/api/window", () => ({ getCurrentWindow: windowInfo }));
vi.mock("@/utils/tauri", () => ({ isTauri }));

const id = "3456789012344234a234123456789012";
beforeEach(() => {
  vi.resetAllMocks();
  isTauri.mockReturnValue(true);
  windowInfo.mockReturnValue({ label: "chat" });
});

it("sends only the owning call and stable request key, then reads the session-scoped operation", async () => {
  await workspaceRecoveryApi.start("session/a", "event-call-1", "request-1");
  expect(post).toHaveBeenCalledExactlyOnceWith("/v1/sessions/session%2Fa/workspace-recoveries", {
    tool_call_id: "event-call-1", request_key: "request-1",
  });
  const { signal } = new AbortController();
  await workspaceRecoveryApi.get("session/a", "operation/b", signal);
  expect(get).toHaveBeenCalledExactlyOnceWith("/v1/sessions/session%2Fa/workspace-recoveries/operation%2Fb", { signal });
});

it("prepares the same session and operation and sends only the candidate id to the native command", async () => {
  await workspaceRecoveryApi.prepareAdmin("session/a", "op/b", "request-key");
  expect(post).toHaveBeenCalledExactlyOnceWith("/v1/sessions/session%2Fa/workspace-recoveries/op%2Fb/admin-request", {
    request_key: "request-key",
  });
  await workspaceRecoveryApi.launchAdmin(id);
  expect(invoke).toHaveBeenCalledExactlyOnceWith("start_workspace_admin_recovery", { requestId: id });
});

it("checks installed capability without requesting elevation", async () => {
  invoke.mockResolvedValueOnce({ available: false, error_code: "not_installed" });
  await expect(workspaceRecoveryApi.adminAvailable()).resolves.toBe(false);
  expect(invoke).toHaveBeenCalledExactlyOnceWith("get_workspace_admin_recovery_availability");
  expect(post).not.toHaveBeenCalled();
});

it("uses only host references for maintenance and keeps inspection separate from cleanup", async () => {
  const base = "/v1/workspace-maintenance";
  const { signal } = new AbortController();
  await workspaceMaintenanceApi.list(signal);
  await workspaceMaintenanceApi.start("fault/ref", "request");
  await workspaceMaintenanceApi.get("op/ref", signal);
  await workspaceMaintenanceApi.prepareAdmin("op/ref", "admin");
  await workspaceMaintenanceApi.resolveCleanup("case/ref", "retain");
  await workspaceMaintenanceApi.recheck();
  await workspaceMaintenanceApi.recheck("original");
  expect(get.mock.calls).toEqual([[base, { signal }], [`${base}/operations/op%2Fref`, { signal }]]);
  expect(post.mock.calls).toEqual([
    [`${base}/failures/fault%2Fref/recoveries`, { request_key: "request" }],
    [`${base}/operations/op%2Fref/admin-request`, { request_key: "admin" }],
    [`${base}/cleanups/case%2Fref`, { action: "retain" }],
    [`${base}/recheck`, {}],
    [`${base}/recheck`, { session_id: "original" }],
  ]);
  expect(invoke).not.toHaveBeenCalled();
});

it.each([[false, "chat"], [true, "pet"], [true, "settings"]])("blocks preparation and UAC outside the desktop chat", async (desktop, label) => {
  isTauri.mockReturnValue(desktop);
  windowInfo.mockReturnValue({ label });
  await expect(workspaceRecoveryApi.prepareAdmin("s", "op", "key")).rejects.toThrow("workspace_admin_chat_required");
  await expect(workspaceMaintenanceApi.prepareAdmin("op", "key")).rejects.toThrow("workspace_admin_chat_required");
  await expect(workspaceRecoveryApi.launchAdmin(id)).rejects.toThrow("workspace_admin_chat_required");
  await expect(workspaceRecoveryApi.adminAvailable()).resolves.toBe(false);
  expect(post).not.toHaveBeenCalled();
  expect(invoke).not.toHaveBeenCalled();
});

it.each(["", "C:/file", "3456789012340234a234123456789012", id.toUpperCase()])("requires a fixed candidate id before native invocation", async (value) => {
  await expect(workspaceRecoveryApi.launchAdmin(value)).rejects.toThrow("workspace_admin_invalid_request_id");
  expect(invoke).not.toHaveBeenCalled();
});
