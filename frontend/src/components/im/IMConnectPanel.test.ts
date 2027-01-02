// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { IMConnectPanel } from "./IMConnectPanel";

const mock = vi.hoisted(() => ({
  providers: vi.fn(), emit: vi.fn(), directory: vi.fn(), bind: vi.fn(), unbind: vi.fn(), create: vi.fn(),
}));
vi.mock("@/stores/sessions", () => ({ refreshIMProviders: mock.providers, emitSessionsChanged: mock.emit }));
vi.mock("@/services", () => ({
  imApi: { bindSession: mock.bind, unbindProvider: mock.unbind },
  sessionsApi: { directory: mock.directory, create: mock.create },
}));
vi.mock("@/lib/active-chat-session", () => ({
  subscribeActiveChatSession: (receive: (id: string) => void) => {
    receive("last");
    return () => {};
  },
}));
vi.mock("@/lib/settings/navigation", () => ({ openSettings: vi.fn() }));

const provider = {
  im_type: "qq", bind_id: "account", bind_id_masked: "acc…", status: "active",
  binding_status: "bound", session_id: "bound",
};
const rows = [
  { session_id: "bound", title: "原会话", created_at: "2026-01-01" },
  { session_id: "last", title: "上次会话", created_at: "2026-01-02" },
  { session_id: "first", title: "最新会话", created_at: "2026-01-03" },
];
let root: Root;
let host: HTMLDivElement;
beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  vi.resetAllMocks();
  mock.providers.mockResolvedValue([provider]);
  mock.emit.mockResolvedValue([]);
  mock.directory.mockImplementation(async ({ ids }: { ids?: string[] }) => ({
    items: rows.filter((row) => (ids ?? ["first"]).includes(row.session_id)),
    prev_cursor: null, next_cursor: null, watermark: "1",
  }));
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});
async function render(active = true) {
  await act(async () => root.render(createElement(IMConnectPanel, { active })));
}
async function click(label: string) {
  const button = [...host.querySelectorAll("button")]
    .find((item) => item.getAttribute("aria-label") === label || item.textContent === label);
  expect(button, label).toBeTruthy();
  await act(async () => button!.click());
}

it("loads only bound titles until opening the picker, then preserves the off-page binding", async () => {
  await render();
  expect(mock.directory).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ ids: ["bound"], include_config: false }));
  expect(host.textContent).toContain("会话：原会话");
  await click("更换会话");
  expect(host.textContent).toContain("已选择：原会话");
  expect(host.textContent).toContain("最新会话");
  expect(mock.directory).toHaveBeenLastCalledWith(expect.objectContaining({ scope: "active", include_config: false, limit: 50 }));
  await click("最新会话");
  mock.emit.mockResolvedValue([{ ...provider, session_id: "first" }]);
  await click("绑定此会话");
  expect(mock.bind).toHaveBeenCalledExactlyOnceWith("qq", "account", "first");
  expect(mock.emit).toHaveBeenCalledExactlyOnceWith({ action: "im-bind", sessionId: "first", created: false });
  expect(mock.providers).toHaveBeenCalledOnce();
  expect(host.textContent).toContain("会话：最新会话");
});

it("signals a new session when the binding wizard creates it", async () => {
  mock.create.mockResolvedValue({ session_id: "fresh" });
  await render();
  await click("更换会话");
  const tab = [...host.querySelectorAll("button")].find((item) => item.textContent === "新建独立会话")!;
  await act(async () => { tab.dispatchEvent(new MouseEvent("mousedown", { bubbles: true })); });
  await click("新建并绑定");
  expect(mock.create).toHaveBeenCalledOnce();
  expect(mock.bind).toHaveBeenCalledExactlyOnceWith("qq", "account", "fresh");
  expect(mock.emit).toHaveBeenCalledExactlyOnceWith({ action: "im-bind", sessionId: "fresh", created: true });
});

it("can unbind without loading choices or losing track of which provider to remove", async () => {
  await render();
  await click("解绑");
  expect(mock.unbind).toHaveBeenCalledExactlyOnceWith("qq", "account");
  expect(mock.emit).toHaveBeenCalledExactlyOnceWith({ action: "im-unbind" });
  expect(mock.providers).toHaveBeenCalledOnce();
  expect(mock.directory).toHaveBeenCalledOnce();
  expect(host.textContent).toContain("暂无已绑定的 IM");
});

it("prefers an off-page last active conversation and refuses to bind a replacement with the same id", async () => {
  mock.providers.mockResolvedValue([{ ...provider, binding_status: "unbound", session_id: null }]);
  await render(false);
  expect(mock.providers).not.toHaveBeenCalled();
  await render();
  expect(mock.directory).not.toHaveBeenCalled();
  await click("选择会话");
  expect(host.textContent).toContain("已选择：上次会话");
  mock.directory.mockResolvedValueOnce({
    items: [{ ...rows[1], created_at: "2026-12-01" }], prev_cursor: null, next_cursor: null, watermark: "2",
  });
  await click("绑定此会话");
  expect(mock.bind).not.toHaveBeenCalled();
  expect(mock.emit).not.toHaveBeenCalled();
  expect(host.textContent).toContain("所选会话已变更");
});
