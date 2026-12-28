// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { AppUpdateSnapshot } from "@/lib/settings/appUpdates";

const mocks = vi.hoisted(() => ({
  invoke: vi.fn(), listen: vi.fn(), unlisten: vi.fn(), openUrl: vi.fn(), desktop: vi.fn(),
}));
vi.mock("@tauri-apps/api/core", () => ({ invoke: mocks.invoke }));
vi.mock("@tauri-apps/api/event", () => ({ listen: mocks.listen }));
vi.mock("@tauri-apps/plugin-opener", () => ({ openUrl: mocks.openUrl }));
vi.mock("@/utils/tauri", () => ({ isTauri: mocks.desktop }));
import { TooltipProvider } from "@/components/ui";
import { useAppUpdateStore } from "@/stores/appUpdates";
import { AppUpdateSetting } from "./AppUpdateSetting";

const available: AppUpdateSnapshot = {
  revision: 1, supported: true, currentVersion: "1.0.0", targetVersion: "1.0.1",
  phase: "available", size: 2 * 1024 * 1024, downloaded: 0, notes: "修复窗口偏移",
  url: "https://github.com/A1m233/agent-friend/releases/tag/v1.0.1",
  lastCheckedAt: "2026-12-01T01:00:00Z", autoUpdate: false, notify: true, reason: null,
  manualPending: false, lastResult: null,
};
let container: HTMLDivElement;
let root: Root;
let changed: (event: { payload: AppUpdateSnapshot }) => void;

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  mocks.desktop.mockReturnValue(true);
  mocks.invoke.mockResolvedValue(available);
  mocks.openUrl.mockResolvedValue(undefined);
  mocks.listen.mockImplementation(async (_name, handler) => {
    changed = handler;
    return mocks.unlisten;
  });
  useAppUpdateStore.setState({ snapshot: null, pending: null, error: null });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
});

async function render() {
  await act(async () => root.render(createElement(TooltipProvider, null, createElement(AppUpdateSetting))));
}
function button(label: string) {
  const found = [...container.querySelectorAll("button")].find((item) =>
    item.textContent === label || item.getAttribute("aria-label") === label,
  );
  if (!found) throw new Error("Missing " + label);
  return found;
}
async function push(changes: Partial<AppUpdateSnapshot>) {
  await act(async () => changed({ payload: { ...available, ...changes } }));
}

it("subscribes before the first read and ignores late reads and older events", async () => {
  let finish!: (snapshot: AppUpdateSnapshot) => void;
  mocks.invoke.mockReturnValueOnce(new Promise<AppUpdateSnapshot>((resolve) => { finish = resolve; }));
  await render();
  expect(mocks.listen).toHaveBeenCalledWith("app-update://changed", expect.any(Function));
  expect(mocks.listen.mock.invocationCallOrder[0]).toBeLessThan(mocks.invoke.mock.invocationCallOrder[0]);
  await push({ revision: 3, phase: "downloading", downloaded: 1024 * 1024 });
  await act(async () => finish(available));
  await push({ revision: 2 });
  expect(container.textContent).toContain("50% · 1.0 MiB / 2.0 MiB");
  expect(button("下载后更新并重启").disabled).toBe(false);
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  expect(mocks.invoke.mock.calls).toEqual([["get_app_update_status"], ["get_app_update_status"]]);
  expect(container.textContent).toContain("50%");
});

it("uses the host's current speed and ETA only while downloading, retaining bytes across interruptions", async () => {
  await render();
  const progress = { downloaded: 1024 * 1024, bytesPerSecond: 512 * 1024, remainingSeconds: 2 };
  await push({ ...progress, revision: 2, phase: "downloading" });
  expect(container.textContent).toContain("512.0 KiB/s · 预计还需 2 秒");
  await push({ ...progress, revision: 3, phase: "waiting", reason: "download_stalled" });
  expect(container.textContent).toContain("下载已暂停 50% · 1.0 MiB / 2.0 MiB");
  expect(container.textContent).toContain("下载暂时没有进展");
  expect(container.textContent).not.toMatch(/KiB\/s|预计还需|等待安装/);
  await push({ ...progress, revision: 4, phase: "downloading", bytesPerSecond: 0 });
  expect(container.textContent).not.toMatch(/KiB\/s|预计还需/);
  await push({ ...progress, revision: 5, phase: "downloading", bytesPerSecond: 256, remainingSeconds: 4096 });
  expect(container.textContent).toContain("256 B/s · 预计还需 1 小时 9 分钟");
  await push({ ...progress, revision: 6, phase: "downloading", remainingSeconds: null });
  expect(container.textContent).toContain("512.0 KiB/s");
  expect(container.textContent).not.toContain("预计还需");
});

it.each(["download_metered", "download_network_unknown"])(
  "requires an explicit choice to continue on %s without requesting a restart", async (reason) => {
    await render();
    await push({ revision: 2, autoUpdate: true, phase: "waiting", reason });
    expect(container.textContent).toContain("等待下载");
    expect(container.textContent).toContain("按流量计费");
    expect(container.textContent).not.toContain("立即更新并重启");
    await act(async () => button("前往 GitHub 手动下载").click());
    expect(mocks.openUrl).toHaveBeenCalledWith(available.url);
    expect(mocks.invoke).toHaveBeenCalledTimes(1);
    mocks.invoke.mockResolvedValueOnce({ ...available, autoUpdate: true, revision: 3, phase: "downloading" });
    const retry = button("使用当前网络继续下载");
    await act(async () => { retry.click(); retry.click(); });
    expect(mocks.invoke.mock.calls.slice(1)).toEqual([["app_update_action", { action: "retry", version: "1.0.1" }]]);
    expect(button("自动更新").getAttribute("aria-checked")).toBe("true");
    expect(container.textContent).not.toContain("已请求更新");
  },
);

it("resumes a pending manual download without extending permission, then requires a fresh install request", async () => {
  await render();
  await push({ revision: 2, phase: "waiting", reason: "download_offline", downloaded: 1024, manualPending: true });
  expect(container.textContent).toContain("网络已断开");
  expect(container.textContent).toContain("30 分钟");
  expect(container.textContent).toContain("重试下载不会延长");
  expect(button("检查更新").disabled).toBe(true);
  mocks.invoke.mockResolvedValueOnce({ ...available, revision: 3, phase: "downloading", manualPending: true });
  await act(async () => button("重试下载").click());
  expect(mocks.invoke).toHaveBeenLastCalledWith("app_update_action", { action: "retry", version: "1.0.1" });
  await push({ revision: 4, phase: "downloading", downloaded: 1024 * 1024 });
  expect(container.textContent).toContain("当前仅下载，安装前需要你确认");
  expect(container.textContent).not.toContain("已请求更新");
  await push({ revision: 5, phase: "ready", reason: "install_confirmation_required", downloaded: available.size! });
  expect(container.textContent).toContain("请重新确认");
  expect(container.textContent).not.toContain("已请求更新");
  await act(() => useAppUpdateStore.getState().request({ action: "retry", version: "1.0.1" }));
  expect(mocks.invoke).toHaveBeenCalledTimes(2);
  await act(async () => button("确认安装并重启").click());
  expect(mocks.invoke).toHaveBeenLastCalledWith("app_update_action", { action: "install", version: "1.0.1" });
});

it("rejects a stale transfer and never starts installation from a paused download", async () => {
  await render();
  await push({ revision: 2, phase: "waiting", reason: "download_retry", targetVersion: "1.1.0" });
  await act(() => useAppUpdateStore.getState().request({ action: "retry", version: "1.0.1" }));
  expect(container.textContent).toContain("可用版本已变化");
  await act(() => useAppUpdateStore.getState().request({ action: "install", version: "1.1.0" }));
  expect(mocks.invoke).toHaveBeenCalledTimes(1);
  expect(container.textContent).not.toContain("前往 GitHub 手动下载");
});

it("keeps proxy errors private and offers the fixed release page when no candidate is known", async () => {
  await render();
  await push({ revision: 2, phase: "waiting", reason: "update_proxy_auth" });
  expect(container.textContent).toContain("代理服务器需要登录");
  expect(button("重试下载").disabled).toBe(false);
  const failed = { phase: "failed", targetVersion: null, url: "https://example.com/private" } as const;
  await push({ ...failed, revision: 3, reason: "update_proxy_unavailable" });
  expect(container.textContent).toContain("请检查系统代理设置");
  await act(async () => button("前往 GitHub 手动下载").click());
  expect(mocks.openUrl).toHaveBeenCalledWith("https://github.com/A1m233/agent-friend/releases/latest");
  await push({ ...failed, revision: 4, reason: "https://secret@example.com:1234" });
  expect(container.textContent).not.toMatch(/secret|example\.com/);
});

it("recovers a missed subscription on focus without starting a network check", async () => {
  mocks.listen.mockRejectedValueOnce(new Error("unavailable"));
  await render();
  expect(container.textContent).toContain("版本 1.0.1");
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  expect(mocks.listen).toHaveBeenCalledTimes(2);
  expect(mocks.invoke.mock.calls).toEqual([["get_app_update_status"], ["get_app_update_status"]]);
  await push({ revision: 2, targetVersion: "1.1.0" });
  expect(container.textContent).toContain("版本 1.1.0");
});

it("pins a manual update to the displayed version and never submits twice", async () => {
  await render();
  expect(container.textContent).toContain("修复窗口偏移");
  expect(container.textContent).toContain("版本 1.0.1 · 2.0 MiB");
  expect(container.textContent).toContain("QQ 会短暂断开");
  mocks.invoke.mockResolvedValueOnce({ ...available, revision: 2, manualPending: true });
  const install = button("立即更新并重启");
  await act(async () => { install.click(); install.click(); });
  expect(mocks.invoke.mock.calls.slice(1)).toEqual([["app_update_action", { action: "install", version: "1.0.1" }]]);
  expect(container.textContent).toContain("已请求更新");
  await push({ revision: 3, targetVersion: "1.1.0", url: null });
  await act(() => useAppUpdateStore.getState().request({ action: "install", version: "1.0.1" }));
  expect(container.textContent).toContain("可用版本已变化");
  expect(mocks.invoke).toHaveBeenCalledTimes(2);
});

it("labels a retry only for a known target and resubmits that exact version for verification", async () => {
  await render();
  const failure = { phase: "failed", reason: "update_invalid_signature" } as const;
  await push({ ...failure, revision: 2, targetVersion: null });
  expect(container.textContent).not.toContain("重试更新并重启");
  await push({ ...failure, revision: 3 });
  expect(container.textContent).toContain("无法确认更新来源");
  expect(container.textContent).not.toContain("立即更新并重启");
  mocks.invoke.mockResolvedValueOnce({ ...available, revision: 4, manualPending: true });
  await act(async () => button("重试更新并重启").click());
  expect(mocks.invoke).toHaveBeenLastCalledWith("app_update_action", { action: "install", version: "1.0.1" });
  expect(container.textContent).not.toContain("重试更新并重启");
});

it("reflects the host preferences across settings, chat, and stale command receipts", async () => {
  await render();
  mocks.invoke.mockResolvedValueOnce({ ...available, revision: 2, autoUpdate: true });
  await act(async () => button("自动更新").click());
  expect(mocks.invoke).toHaveBeenLastCalledWith("app_update_action", { action: "set_auto_update", enabled: true });
  expect(button("自动更新").getAttribute("aria-checked")).toBe("true");
  await push({ revision: 4, autoUpdate: true, notify: false, phase: "waiting", reason: "on_battery" });
  expect(container.textContent).toContain("等待接通电源");
  expect(button("主动告知更新").getAttribute("aria-checked")).toBe("false");
  mocks.invoke.mockResolvedValueOnce({ ...available, revision: 3 });
  await act(async () => button("主动告知更新").click());
  expect(mocks.invoke).toHaveBeenLastCalledWith("app_update_action", { action: "set_notify", enabled: true });
  expect(button("主动告知更新").getAttribute("aria-checked")).toBe("false");
  expect(button("自动更新").getAttribute("aria-checked")).toBe("true");
});

it("explains blockers, keeps manual updates available while waiting, and permits opting out until handoff", async () => {
  await render();
  await push({ revision: 2, autoUpdate: true, phase: "waiting", reason: "tasks_due" });
  expect(container.textContent).toContain("未来 10 分钟内有任务或提醒");
  expect(button("立即更新并重启").disabled).toBe(false);
  await push({ revision: 3, autoUpdate: true, phase: "preparing" });
  expect(container.textContent).not.toContain("立即更新并重启");
  mocks.invoke.mockResolvedValueOnce({ ...available, revision: 4, autoUpdate: false });
  await act(async () => button("自动更新").click());
  expect(mocks.invoke).toHaveBeenLastCalledWith("app_update_action", { action: "set_auto_update", enabled: false });
  await push({ revision: 5, phase: "installing" });
  expect(button("自动更新").disabled).toBe(true);
});

it("reconciles a lost receipt with a read and never displays raw exception data", async () => {
  await render();
  mocks.invoke.mockRejectedValueOnce(new Error("private path"));
  await act(async () => button("立即更新并重启").click());
  expect(mocks.invoke.mock.calls.map(([name]) => name)).toEqual([
    "get_app_update_status", "app_update_action", "get_app_update_status",
  ]);
  expect(container.textContent).not.toContain("private path");
  expect(container.textContent).toContain("操作结果未确认");
  await push({ revision: 2, targetVersion: null, phase: "failed", reason: "update_timeout" });
  expect(container.textContent).toContain("连接超时");
  expect(container.textContent).not.toContain("已是最新版本");
  await act(async () => button("检查更新").click());
  expect(mocks.invoke).toHaveBeenLastCalledWith("app_update_action", { action: "check" });
});

it("keeps the committed preference after a rejected write, then refreshes on request", async () => {
  await render();
  mocks.invoke.mockRejectedValueOnce("data_maintenance_in_progress");
  await act(async () => button("自动更新").click());
  expect(button("自动更新").getAttribute("aria-checked")).toBe("false");
  expect(container.textContent).toContain("正在维护本机数据");
  await act(async () => button("刷新状态").click());
  expect(container.querySelector('[role="alert"]')).toBeNull();
  expect(mocks.invoke).toHaveBeenLastCalledWith("get_app_update_status");
});

it("renders notes as text and opens only the release corresponding to the displayed version", async () => {
  await render();
  await act(async () => button("在 GitHub 查看完整说明").click());
  expect(mocks.openUrl).toHaveBeenCalledWith(available.url);
  await push({ revision: 2, url: "https://example.com/", notes: "<img src='untrusted'>" });
  expect(container.querySelector("img")).toBeNull();
  expect(container.textContent).not.toContain("查看完整说明");
  await push({
    revision: 3, phase: "idle", targetVersion: null, currentVersion: "1.0.1", lastResult: {
      version: "1.0.1", fromVersion: "1.0.0", url: available.url,
      notes: "上次的变化", kind: "installed", reason: null,
    },
  });
  await act(async () => button("上次更新 · 1.0.0 → 1.0.1").click());
  expect(container.textContent).toContain("上次的变化");
});

it("fills the open last-update panel when the host recovers missing installed notes", async () => {
  const installed = {
    kind: "installed", fromVersion: "0.4.7", version: "0.5.0", reason: null, notes: "",
    url: "https://github.com/A1m233/agent-friend/releases/tag/v0.5.0",
  } as const;
  const snapshot = {
    ...available, phase: "idle", currentVersion: installed.version, targetVersion: null,
    url: null, size: null, notes: "", lastResult: installed,
  } as const;
  mocks.invoke.mockResolvedValueOnce(snapshot);
  await render();
  await act(async () => button("上次更新 · 0.4.7 → 0.5.0").click());
  expect(container.textContent).toContain("暂时没有可用的更新说明");
  await push({ ...snapshot, revision: 2, lastResult: { ...installed, notes: "现在可以在设置里更新。" } });
  expect(container.textContent).toContain("现在可以在设置里更新。");
  expect(container.textContent).not.toContain("暂时没有可用的更新说明");
  expect(mocks.invoke.mock.calls).toEqual([["get_app_update_status"]]);
});

it("keeps long release notes expandable without burying the install action", async () => {
  await render();
  const notes = "第一项\n第二项\n第三项\n第四项\n第五项";
  await push({ revision: 2, notes });
  expect(container.textContent).toContain("第一项");
  expect(container.textContent).not.toContain("第五项");
  expect(button("立即更新并重启").disabled).toBe(false);
  const toggle = container.querySelector<HTMLButtonElement>('button[aria-expanded="false"]');
  expect(toggle).toBeTruthy();
  await act(async () => toggle!.click());
  expect(container.textContent).toContain(notes);
});

it("does not offer update actions on unsupported installs or in a browser", async () => {
  mocks.invoke.mockResolvedValueOnce({ ...available, supported: false, phase: "unsupported", reason: "not_supported" });
  await render();
  expect(container.textContent).toContain("仅支持 Windows x64");
  expect(container.querySelector("button")).toBeNull();
  mocks.desktop.mockReturnValue(false);
  await render();
  expect(container.textContent).toBe("");
  expect(mocks.unlisten).toHaveBeenCalledTimes(1);
});
