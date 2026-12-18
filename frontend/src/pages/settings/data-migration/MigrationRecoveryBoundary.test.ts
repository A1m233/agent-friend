// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { MigrationRecoveryStatus } from "@/lib/dataMigration";
import { MigrationRecoveryBoundary } from "./MigrationRecoveryBoundary";
import { DataMigrationPanel } from "./DataMigrationPanel";

const mocks = vi.hoisted(() => ({
  invoke: vi.fn(),
  save: vi.fn(),
  isTauri: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
  listeners: new Map<string, () => void>(),
}));
vi.mock("@/utils/tauri", () => ({ isTauri: mocks.isTauri }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: mocks.invoke }));
vi.mock("@tauri-apps/api/event", () => ({
  listen: async (name: string, callback: () => void) => {
    mocks.listeners.set(name, callback);
    return () => mocks.listeners.delete(name);
  },
}));
vi.mock("@tauri-apps/plugin-dialog", () => ({ open: vi.fn(), save: mocks.save }));
vi.mock("sonner", () => ({ toast: { warning: mocks.warning, error: mocks.error, success: vi.fn() } }));

const read = "get_migration_recovery_status";
const retry = "retry_migration_recovery";
const restore = "restore_confirmed_migration_backup";
const ordinary: MigrationRecoveryStatus = {
  blocked: false, checking: false, reason: null, operationId: null, backup: null, restoreToken: null,
};
const ambiguous: MigrationRecoveryStatus = {
  blocked: true, checking: false, reason: "migration_legacy_unconfirmed", operationId: "op-1",
  backup: { createdAt: "2026-12-17T01:00:00Z", size: 2048, source: "local" },
  restoreToken: "original-token",
};
let host: HTMLDivElement;
let root: Root;

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class {
    observe = vi.fn(); unobserve = vi.fn(); disconnect = vi.fn();
  });
  mocks.isTauri.mockReturnValue(true);
  mocks.listeners.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const chat = () => createElement(MigrationRecoveryBoundary, { children: "正常对话" });
const render = () => act(async () => root.render(chat()));
const change = () => act(async () => mocks.listeners.get("migration://recovery-changed")!());

function button(label: string) {
  const target = [...document.querySelectorAll("button")].find((b) => b.textContent === label);
  if (!target) throw new Error(`按钮未显示 ${label}`);
  return target;
}

it("keeps the web entry independent of native checks and does not block healthy cold startup", async () => {
  mocks.isTauri.mockReturnValue(false);
  await render();
  expect(host.textContent).toBe("正常对话");
  expect(mocks.invoke).not.toHaveBeenCalled();
  await act(async () => root.render(null));
  mocks.isTauri.mockReturnValue(true);
  mocks.invoke.mockResolvedValueOnce({ ...ordinary, checking: true });
  await render();
  expect(host.textContent).toBe("正常对话");
  expect(mocks.invoke.mock.calls).toEqual([[read]]);
});

it("waits for the native decision and ignores a delayed ready response after a recovery event", async () => {
  let respond!: (result: MigrationRecoveryStatus) => void;
  mocks.invoke.mockReturnValueOnce(new Promise((resolve) => { respond = resolve; }));
  await render();
  expect(host.textContent).toBe("");
  mocks.invoke.mockResolvedValueOnce({ ...ambiguous, checking: true });
  await act(async () => mocks.listeners.get("migration://recovery-required")!());
  expect(host.textContent).toContain("正在核对上次迁移");
  expect(host.textContent).not.toContain("从此备份恢复");
  mocks.invoke.mockResolvedValueOnce({ ...ambiguous, restoreToken: null });
  await change();
  await act(async () => respond(ordinary));
  expect(host.textContent).toContain("旧版记录");
  expect(host.textContent).toContain("op-1");
  expect(host.textContent).not.toContain("从此备份恢复");
  expect(mocks.invoke.mock.calls).toEqual([[read], [read], [read]]);
});

it("reads again after a missing retry receipt without silently repeating the operation", async () => {
  mocks.invoke.mockResolvedValueOnce(ambiguous).mockRejectedValueOnce(new Error("lost response"));
  await render();
  await act(async () => button("重新核对").click());
  expect(host.textContent).toContain("暂时无法核对");
  expect(host.textContent).not.toContain("从此备份恢复");
  mocks.invoke.mockResolvedValueOnce({ ...ambiguous, reason: "migration_state_changed", restoreToken: null });
  await act(async () => button("刷新状态").click());
  expect(host.textContent).toContain("有变化");
  expect(mocks.invoke.mock.calls).toEqual([[read], [retry], [read]]);
});

it("keeps ordinary services closed if the startup status cannot be read", async () => {
  mocks.invoke.mockRejectedValueOnce(new Error("private path"));
  await render();
  expect(host.textContent).not.toContain("正常对话");
  expect(host.textContent).not.toContain("private path");
  mocks.invoke.mockResolvedValueOnce({
    ...ordinary, blocked: true, reason: "settings_unavailable",
  });
  await act(async () => button("刷新状态").click());
  expect(host.textContent).toContain("无法读取本机设置");
  expect(host.textContent).not.toContain("从此备份恢复");
  expect(mocks.invoke.mock.calls).toEqual([[read], [read]]);
});

it("requires a new confirmation when the original backup changes and never remounts chat before restart", async () => {
  vi.useFakeTimers();
  mocks.invoke.mockResolvedValueOnce(ambiguous);
  await render();
  expect(host.textContent).not.toContain("original-token");
  expect(host.textContent).toContain("2.0 KB");
  await act(async () => button("从此备份恢复").click());
  expect(button("确认替换并重启（5）").disabled).toBe(true);
  let respond!: (status: MigrationRecoveryStatus) => void;
  mocks.invoke.mockReturnValueOnce(new Promise((resolve) => { respond = resolve; }));
  await change();
  expect(document.querySelector('[role="dialog"]')).toBeNull();
  expect(host.textContent).not.toContain("从此备份恢复");
  await act(async () => respond({ ...ambiguous, restoreToken: "current-token" }));
  expect(mocks.invoke.mock.calls).toEqual([[read], [read]]);
  await act(async () => button("从此备份恢复").click());
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  mocks.invoke.mockResolvedValueOnce(ordinary);
  await act(async () => button("确认替换并重启").click());
  await change();
  expect(host.textContent).toContain("应用即将重启");
  expect(mocks.invoke.mock.calls).toEqual([[read], [read], [restore, { restoreToken: "current-token" }]]);
});

it("never repeats a replacement after a double click, delayed event and lost response", async () => {
  vi.useFakeTimers();
  mocks.invoke.mockResolvedValueOnce(ambiguous);
  await render();
  await act(async () => button("从此备份恢复").click());
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  let reject!: (error: Error) => void;
  mocks.invoke.mockReturnValueOnce(new Promise((_, fail) => { reject = fail; }));
  const confirm = button("确认替换并重启");
  await act(async () => { confirm.click(); confirm.click(); });
  await change();
  expect(host.textContent).toContain("正在恢复备份");
  await act(async () => reject(new Error("lost response")));
  expect(host.textContent).not.toContain("从此备份恢复");
  mocks.invoke.mockResolvedValueOnce({ ...ambiguous, restoreToken: null });
  await act(async () => button("刷新状态").click());
  expect(host.textContent).not.toContain("从此备份恢复");
  expect(mocks.invoke.mock.calls).toEqual([[read], [restore, { restoreToken: "original-token" }], [read]]);
});

it.each(["failed", "pending"])("shows backup, paused jobs and export code despite %s inventory", async (state) => {
  mocks.save.mockResolvedValue("transfer-file");
  mocks.invoke.mockImplementation(async (command: string) => {
    if (command === "get_latest_migration_backup") return ambiguous.backup;
    if (command === "get_last_migration_result") {
      return { completedAt: ambiguous.backup!.createdAt, assets: [], pausedTasks: 2 };
    }
    if (command === "export_migration_package") {
      return { transferCode: "test code", restoreWarning: "runtime_failed" };
    }
    if (state === "pending") return new Promise(() => {});
    throw new Error("inventory unavailable");
  });
  await act(async () => root.render(createElement(DataMigrationPanel)));
  expect(host.textContent).toContain("2.0 KB");
  expect(host.textContent).toContain("已暂停 2 项定时任务或待办提醒");
  await act(async () => button("生成迁移包").click());
  expect(host.querySelector<HTMLInputElement>('[aria-label="迁移码"]')?.value).toBe("test code");
  expect(host.textContent).toContain("本机服务未能恢复");
  expect(mocks.error).not.toHaveBeenCalled();
});
