// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { isAdminRecoveryWindow, workspaceRecoveryApi, type WorkspaceRecoverySnapshot } from "@/services/api/workspaceRecovery";
import { useConversationStore } from "@/stores";
import type { ToolBlock } from "@/types/chat";
import { ToolCard } from "./ToolCard";

vi.mock("@/services/api/workspaceRecovery", () => ({
  workspaceRecoveryApi: { start: vi.fn(), get: vi.fn(), prepareAdmin: vi.fn(), launchAdmin: vi.fn(), adminAvailable: vi.fn() },
  isAdminRecoveryWindow: vi.fn(),
}));
(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const payload = {
  error: "session_workspace_usage_unavailable", process_status: "not_started",
  workspace: { reason: "access_denied", recovery_state: "requires_confirmation" },
};
const start = vi.mocked(workspaceRecoveryApi.start);
const get = vi.mocked(workspaceRecoveryApi.get);
const prepareAdmin = vi.mocked(workspaceRecoveryApi.prepareAdmin);
const launchAdmin = vi.mocked(workspaceRecoveryApi.launchAdmin);
const adminWindow = vi.mocked(isAdminRecoveryWindow);
const adminId = "3456789012344234a234123456789012";
let root: Root;
let container: HTMLDivElement;
let sessionId: string;

function snapshot(status: WorkspaceRecoverySnapshot["status"], version = 1): WorkspaceRecoverySnapshot {
  return { operation_id: "operation-a", session_id: sessionId, status, version, phase: "check" };
}
function adminSnapshot(phase: string, status: WorkspaceRecoverySnapshot["status"] = "running", version = 2) {
  return { ...snapshot(status, version), phase, admin_request_id: adminId };
}
function button(label: string) {
  return [...container.querySelectorAll("button")].find((b) => b.textContent === label);
}
async function render(result: object = payload, toolCallId = "event-tool-call") {
  const block: ToolBlock = {
    kind: "tool", name: "exec_command", status: "error", args: "{}",
    toolCallId, result: JSON.stringify(result),
  };
  await act(async () => root.render(createElement(ToolCard, { block, embedded: true })));
}
async function click(label: string) {
  const target = button(label);
  expect(target).toBeDefined();
  await act(async () => target!.click());
}

describe("workspace recovery on a command card", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.resetAllMocks();
    adminWindow.mockReturnValue(true);
    vi.mocked(workspaceRecoveryApi.adminAvailable).mockResolvedValue(true);
    sessionId = crypto.randomUUID();
    useConversationStore.setState({ currentSessionId: sessionId, readOnlySessionIds: {} });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.useRealTimers();
    useConversationStore.setState({ currentSessionId: null });
  });

  it("offers maintenance only for the confirmed denied, unstarted result", async () => {
    for (const value of [
      { ...payload, workspace: undefined },
      { ...payload, workspace: { ...payload.workspace, reason: "quota_exceeded" } },
      { ...payload, workspace: { ...payload.workspace, recovery_state: "blocked" } },
      { ...payload, process_status: "unknown" }, { ...payload, process_status: "exited" },
    ]) {
      await render(value);
      expect(button("恢复工作区访问")).toBeUndefined();
    }
    await render();
    expect(button("恢复工作区访问")).toBeDefined();
    expect(start).not.toHaveBeenCalled();
    await act(async () => useConversationStore.setState({ readOnlySessionIds: { [sessionId]: true } }));
    expect(button("恢复工作区访问")).toBeUndefined();
  });

  it("only opens UAC after an eligible ordinary failure and one explicit administrator click", async () => {
    start.mockResolvedValue({ ...snapshot("failed"), admin_recovery_available: true });
    prepareAdmin.mockResolvedValue(adminSnapshot("admin_prepared"));
    const verified = { ...adminSnapshot("admin_complete", "verified", 3), usage_status: "compliant" as const };
    get.mockResolvedValue(verified);
    await render();
    expect(button("请求管理员恢复")).toBeUndefined();
    await click("恢复工作区访问");
    expect(prepareAdmin).not.toHaveBeenCalled();
    expect(launchAdmin).not.toHaveBeenCalled();
    expect(container.textContent).toContain("仅恢复 AF 枚举此会话工作目录和读取文件属性的权限");
    expect(container.textContent).toContain("先在 Windows 中授权，再在 AF 中确认本次范围");
    const admin = button("请求管理员恢复")!;
    await act(async () => { admin.click(); admin.click(); });
    expect(prepareAdmin).toHaveBeenCalledExactlyOnceWith(sessionId, "operation-a", expect.any(String));
    expect(launchAdmin).toHaveBeenCalledExactlyOnceWith(adminId);
    await act(async () => vi.advanceTimersByTimeAsync(600));
    expect(get).toHaveBeenCalledExactlyOnceWith(sessionId, "operation-a", expect.any(AbortSignal));
    expect(container.textContent).toContain("用量符合限制");
    expect(start).toHaveBeenCalledTimes(1);
    expect(button("请求管理员恢复")).toBeUndefined();
  });

  it("uses host receipts to distinguish Windows authorization, AF confirmation, and applying while native is open", async () => {
    start.mockResolvedValue({ ...snapshot("failed"), admin_recovery_available: true });
    const prepared = adminSnapshot("admin_prepared");
    prepareAdmin.mockResolvedValue(prepared);
    let finish!: () => void;
    launchAdmin.mockImplementation(() => new Promise<void>((resolve) => { finish = resolve; }));
    get.mockResolvedValueOnce(prepared)
      .mockResolvedValueOnce(adminSnapshot("admin_awaiting_elevation", "running", 3))
      .mockResolvedValueOnce(adminSnapshot("admin_awaiting_confirmation", "running", 4))
      .mockResolvedValueOnce(adminSnapshot("admin_applying", "running", 5))
      .mockResolvedValueOnce({ ...adminSnapshot("admin_complete", "verified", 6), usage_status: "compliant" });
    await render();
    await click("恢复工作区访问");
    await click("请求管理员恢复");
    await act(async () => vi.advanceTimersByTimeAsync(500));
    expect(container.textContent).toContain("请先在 Windows 提示中决定是否授权");
    for (const text of ["等待 Windows 管理员授权", "请在 AF 的确认窗口核对本次计量范围", "正在恢复工作区的计量权限", "用量符合限制"]) {
      await act(async () => vi.advanceTimersByTimeAsync(1000));
      expect(container.textContent).toContain(text);
      expect(button("请求管理员恢复")).toBeUndefined();
    }
    await act(async () => finish());
    await act(async () => vi.advanceTimersByTimeAsync(1500));
    expect(get).toHaveBeenCalledTimes(5);
    expect(launchAdmin).toHaveBeenCalledExactlyOnceWith(adminId);
    expect(prepareAdmin).toHaveBeenCalledTimes(1);
  });

  it.each(["running", "blocked", "verified", "cancelled"] as const)("does not authorize administrator recovery for %s", async (status) => {
    start.mockResolvedValue({ ...snapshot(status), admin_recovery_available: true });
    await render();
    await click("恢复工作区访问");
    expect(button("请求管理员恢复")).toBeUndefined();
    expect(launchAdmin).not.toHaveBeenCalled();
  });

  it("shows the desktop route without a native action outside a Tauri chat", async () => {
    adminWindow.mockReturnValue(false);
    start.mockResolvedValue({ ...snapshot("partial"), admin_recovery_available: true });
    await render();
    await click("恢复工作区访问");
    expect(container.textContent).toContain("桌面聊天窗口");
    expect(button("请求管理员恢复")).toBeUndefined();
    expect(workspaceRecoveryApi.adminAvailable).not.toHaveBeenCalled();
  });

  it("does not prepare an administrator request when local availability cannot be verified", async () => {
    vi.mocked(workspaceRecoveryApi.adminAvailable).mockRejectedValue(new Error("native unavailable"));
    start.mockResolvedValue({ ...snapshot("failed"), admin_recovery_available: true });
    await render();
    await click("恢复工作区访问");
    expect(container.textContent).toContain("管理员恢复组件当前不可用");
    expect(button("请求管理员恢复")).toBeUndefined();
    expect(prepareAdmin).not.toHaveBeenCalled();
  });

  it.each(["preparation", "native"])("uses only GET after a lost %s reply, including on reopen and after cancellation", async (lost) => {
    start.mockResolvedValue({ ...snapshot("partial"), admin_recovery_available: true });
    if (lost === "preparation") prepareAdmin.mockRejectedValue(new Error("offline"));
    else {
      prepareAdmin.mockResolvedValue(adminSnapshot("admin_prepared"));
      launchAdmin.mockRejectedValue(new Error("lost native reply"));
    }
    get.mockResolvedValueOnce(adminSnapshot("admin_reconciliation", "blocked", 3))
      .mockResolvedValueOnce(adminSnapshot("admin_complete", "cancelled", 4));
    await render();
    await click("恢复工作区访问");
    await click("请求管理员恢复");
    await act(async () => vi.advanceTimersByTimeAsync(600));
    expect(container.textContent).toContain("仍待宿主核实");
    const original = sessionId;
    await act(async () => useConversationStore.setState({ currentSessionId: "another" }));
    await act(async () => useConversationStore.setState({ currentSessionId: original }));
    await click("核对恢复状态");
    await act(async () => vi.advanceTimersByTimeAsync(600));
    expect(container.textContent).toContain("管理员恢复已取消");
    expect(button("恢复工作区访问")).toBeUndefined();
    expect(button("请求管理员恢复")).toBeUndefined();
    expect(launchAdmin).toHaveBeenCalledTimes(lost === "preparation" ? 0 : 1);
    expect(prepareAdmin).toHaveBeenCalledTimes(1);
    expect(start).toHaveBeenCalledTimes(1);
  });

  it("does not open a Windows prompt after the initiating chat has unmounted", async () => {
    start.mockResolvedValue({ ...snapshot("failed"), admin_recovery_available: true });
    const prepared = adminSnapshot("admin_prepared");
    let ready!: (snapshot: WorkspaceRecoverySnapshot) => void;
    prepareAdmin.mockImplementation(() => new Promise((resolve) => { ready = resolve; }));
    await render();
    await click("恢复工作区访问");
    await click("请求管理员恢复");
    await act(async () => useConversationStore.setState({ currentSessionId: "another" }));
    await act(async () => ready(prepared));
    expect(launchAdmin).not.toHaveBeenCalled();
  });

  it.each([
    ["compliant", "符合限制", "可以按原参数重新发起命令"],
    ["exceeded", "超出限制", "请先处理容量问题"],
  ] as const)("shows newly measured %s usage separately from the interrupted administrator action", async (usage, limit, next) => {
    start.mockResolvedValue(adminSnapshot("admin_reconciliation", "blocked"));
    get.mockResolvedValue({
      ...adminSnapshot("admin_complete", "partial", 3),
      error_code: "workspace_admin_outcome_unknown", usage_status: usage,
    });
    await render();
    await click("恢复工作区访问");
    await click("核对恢复状态");
    await act(async () => vi.advanceTimersByTimeAsync(600));
    expect(container.textContent).toContain("已重新核算当前工作区用量");
    expect(container.textContent).toContain(limit);
    expect(container.textContent).toContain("先前管理员操作的结果未完整记录");
    expect(container.textContent).toContain(next);
    if (usage === "exceeded") expect(container.textContent).not.toContain("可以按原参数重新发起命令");
    expect(button("恢复工作区访问")).toBeUndefined();
    expect(button("请求管理员恢复")).toBeUndefined();
    expect(start).toHaveBeenCalledTimes(1);
    expect(launchAdmin).not.toHaveBeenCalled();
  });

  it.each([
    ["unknown", "workspace_admin_outcome_unknown"],
    ["compliant", "workspace_admin_verification_failed"],
  ] as const)("keeps the usual partial status for %s usage with %s", async (usage, code) => {
    start.mockResolvedValue({ ...adminSnapshot("admin_complete", "partial"), usage_status: usage, error_code: code });
    await render();
    await click("恢复工作区访问");
    expect(container.textContent).toContain("工作区用量尚未核实");
    expect(container.textContent).not.toContain("已重新核算");
  });

  it.each(["foreign-operation", "stale-version", "already-running"])("does not launch a %s preparation response", async (kind) => {
    start.mockResolvedValue({ ...snapshot("failed"), admin_recovery_available: true });
    let prepared = adminSnapshot("admin_prepared");
    if (kind === "foreign-operation") prepared = { ...prepared, operation_id: "another-operation" };
    if (kind === "stale-version") prepared = { ...prepared, version: 1 };
    if (kind === "already-running") prepared = adminSnapshot("admin_running");
    prepareAdmin.mockResolvedValue(prepared);
    get.mockResolvedValue(adminSnapshot("admin_complete", "cancelled", 3));
    await render();
    await click("恢复工作区访问");
    await click("请求管理员恢复");
    await act(async () => vi.advanceTimersByTimeAsync(600));
    expect(launchAdmin).not.toHaveBeenCalled();
    expect(get).toHaveBeenCalledExactlyOnceWith(sessionId, "operation-a", expect.any(AbortSignal));
    expect(button("恢复工作区访问")).toBeUndefined();
    expect(button("请求管理员恢复")).toBeUndefined();
  });

  it("starts once, ignores an old chat's response, then resumes by GET on return", async () => {
    start.mockResolvedValue(snapshot("running"));
    const originalSession = sessionId;
    const verified = { ...snapshot("verified", 2), usage_status: "compliant" as const };
    let finish!: (value: WorkspaceRecoverySnapshot) => void;
    get.mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    await render();
    const target = button("恢复工作区访问")!;
    await act(async () => { target.click(); target.click(); });
    expect(start).toHaveBeenCalledExactlyOnceWith(originalSession, "event-tool-call", expect.any(String));
    await act(async () => vi.advanceTimersByTimeAsync(550));
    expect(get).toHaveBeenCalledExactlyOnceWith(originalSession, "operation-a", expect.any(AbortSignal));
    await act(async () => useConversationStore.setState({ currentSessionId: "other-chat" }));
    await act(async () => finish(verified));
    expect(container.textContent).not.toContain("用量符合限制");
    expect(button("恢复工作区访问")).toBeDefined();
    get.mockResolvedValue(verified);
    await act(async () => useConversationStore.setState({ currentSessionId: originalSession }));
    await act(async () => vi.advanceTimersByTimeAsync(1500));
    expect(container.textContent).toContain("可以按原参数重新发起命令");
    expect(button("恢复工作区访问")).toBeUndefined();
    expect(start).toHaveBeenCalledTimes(1);
    expect(get).toHaveBeenCalledTimes(2);
    await act(async () => vi.advanceTimersByTimeAsync(5000));
    expect(get).toHaveBeenCalledTimes(2);
  });

  it("reconciles an uncertain submission with the same key and retries terminal failures with a new key", async () => {
    start.mockRejectedValueOnce(new Error("lost response")).mockResolvedValueOnce(snapshot("partial"));
    await render();
    await click("恢复工作区访问");
    await click("重新确认恢复请求");
    expect(start.mock.calls[0][2]).toBe(start.mock.calls[1][2]);
    expect(container.textContent).toContain("工作区访问状态仍待核验");
    start.mockResolvedValueOnce({ ...snapshot("blocked"), error_code: "workspace_in_use" });
    await click("恢复工作区访问");
    expect(start.mock.calls[2][2]).not.toBe(start.mock.calls[1][2]);
    expect(container.textContent).toContain("结束后再试");
  });

  it.each([
    ["workspace_unbounded_host_in_use", "等待任务结束"],
    ["workspace_worker_missing", "组件当前不可用"],
    ["workspace_recovery_unavailable", "组件当前不可用"],
    ["new_blocker", "工作区尚未核验"],
  ])("explains the reported blocker %s", async (code, message) => {
    start.mockResolvedValue({ ...snapshot("blocked"), error_code: code });
    await render();
    await click("恢复工作区访问");
    expect(container.textContent).toContain(message);
  });

  it("only queries an operation whose previous execution is unknown", async () => {
    start.mockResolvedValue({ ...snapshot("blocked"), phase: "requires_reconciliation" });
    get.mockResolvedValue({ ...snapshot("verified", 2), usage_status: "compliant" });
    await render();
    await click("恢复工作区访问");
    expect(container.textContent).toContain("执行结果尚待核实");
    expect(button("恢复工作区访问")).toBeUndefined();
    await click("核对恢复状态");
    await act(async () => vi.advanceTimersByTimeAsync(600));
    expect(container.textContent).toContain("用量符合限制");
    expect(start).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["count_reconciled", "workspace_count_retry_available", "可以再发起一次恢复", true],
    ["count_reconciled", "workspace_count_retry_exhausted", "恢复重试次数已用尽", false],
    ["count_reconciled", "workspace_count_verification_failed", "用量仍未核实", false],
    ["count_not_dispatched", "workspace_count_retry_available", "在启动前中断。可以重新确认一次", true],
    ["count_not_dispatched", "workspace_count_retry_exhausted", "在启动前中断，本次操作的恢复重试次数已用尽", false],
  ] as const)("uses the %s receipt for %s", async (phase, code, message, retryable) => {
    start.mockResolvedValue({ ...snapshot("blocked"), phase: "requires_reconciliation" });
    get.mockResolvedValue({ ...snapshot("failed", 2), phase, error_code: code });
    await render();
    await click("恢复工作区访问");
    await click("核对恢复状态");
    await act(async () => vi.advanceTimersByTimeAsync(600));
    expect(container.textContent).toContain(message);
    expect(Boolean(button("恢复工作区访问"))).toBe(retryable);
    expect(start).toHaveBeenCalledTimes(1);
    if (retryable) {
      const originalKey = start.mock.calls[0][2];
      await click("恢复工作区访问");
      expect(start).toHaveBeenCalledTimes(2);
      expect(start.mock.calls[1][2]).not.toBe(originalKey);
    }
  });

  it("recovers a failed poll by GET and does not offer a rerun when over quota", async () => {
    start.mockResolvedValue(snapshot("running"));
    get.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce({
      ...snapshot("verified", 2), usage_status: "exceeded",
    });
    await render();
    await click("恢复工作区访问");
    await act(async () => vi.advanceTimersByTimeAsync(600));
    await click("重新查询进度");
    await act(async () => vi.advanceTimersByTimeAsync(600));
    expect(get).toHaveBeenCalledTimes(2);
    expect(start).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain("用量超过限制");
    expect(container.textContent).not.toContain("可以按原参数重新发起命令");
  });
});
