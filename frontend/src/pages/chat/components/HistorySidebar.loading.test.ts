// @vitest-environment jsdom

import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SidebarProvider } from "@/components/ui";
import { imApi, sessionsApi, type ProviderInfo } from "@/services";
import {
  useConnectionStore, useConversationStore, useDraftStore, useFilesystemApprovalsStore, useSessionsStore,
} from "@/stores";
import { resetSessionDirectoryReads } from "@/stores/sessions";
import type { SessionDirectoryChanges } from "@/services/api/sessions";
import type { SessionSummary } from "@/types/meta";
import type { RunSnapshot } from "@/types/run";
import { HistorySidebar } from "./HistorySidebar";
import { HistorySidebarStatus } from "./HistorySidebarStatus";

vi.mock("kbar", () => ({ useKBar: () => ({ query: { toggle: vi.fn() } }) }));
vi.mock("@/utils/tauri", () => ({ isTauri: () => false }));
vi.mock("@tauri-apps/api/event", () => ({
  emit: vi.fn(async () => {}),
  listen: vi.fn(async () => () => {}),
}));
vi.mock("@/lib/persistence/chatUi", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/lib/persistence/chatUi")>(),
  getChatUiPersistence: vi.fn(async () => ({ lastChatSessionId: null })),
  setLastChatSessionId: vi.fn(async () => {}),
}));

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean })
  .IS_REACT_ACT_ENVIRONMENT = true;

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function session(): SessionSummary {
  return {
    session_id: "saved-session",
    title: "之前保存的对话",
    created_at: "2026-09-06T00:00:00Z",
    updated_at: "2026-09-06T00:00:00Z",
    persona: "default",
    model: "test",
  };
}

function running(id: string): RunSnapshot {
  return {
    run_id: id, session_id: id, status: "running", channel: "text", origin: "ag_ui",
    outcome: null, reason_code: "", control_scope: "desktop_text", version: 1,
    created_at: session().created_at, started_at: session().created_at, finished_at: null,
  };
}

describe("HistorySidebar session loading", () => {
  let container: HTMLDivElement;
  let root: Root;
  let initialSessions: ReturnType<typeof useSessionsStore.getState>;
  let initialConnection: ReturnType<typeof useConnectionStore.getState>;
  let initialConversation: ReturnType<typeof useConversationStore.getState>;
  let initialDraft: ReturnType<typeof useDraftStore.getState>;
  let initialApproval: ReturnType<typeof useFilesystemApprovalsStore.getState>;
  let listRequest: ReturnType<typeof deferred<SessionSummary[]>>;

  beforeEach(() => {
    initialSessions = useSessionsStore.getState();
    initialConnection = useConnectionStore.getState();
    initialConversation = useConversationStore.getState();
    initialDraft = useDraftStore.getState();
    initialApproval = useFilesystemApprovalsStore.getState();
    resetSessionDirectoryReads();
    useSessionsStore.setState({
      list: [], imTypesBySession: {}, loaded: false, loading: false, error: false,
    });
    useConnectionStore.setState({ status: "unknown" });
    listRequest = deferred<SessionSummary[]>();
    vi.spyOn(sessionsApi, "directory").mockImplementation(async () => ({
      items: await listRequest.promise, watermark: "progress-1", prev_cursor: null, next_cursor: null,
    }));
    vi.spyOn(sessionsApi, "list").mockResolvedValue([]);
    vi.spyOn(imApi, "listProviders").mockResolvedValue([]);
    // jsdom supplies no media queries or layout observers; the sidebar,
    // store refresh, status component and user controls all remain real.
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: false, media: query, onchange: null,
      addListener: vi.fn(), removeListener: vi.fn(),
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    vi.stubGlobal("ResizeObserver", class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    resetSessionDirectoryReads();
    useSessionsStore.setState(initialSessions, true);
    useConnectionStore.setState(initialConnection, true);
    useConversationStore.setState(initialConversation, true);
    useDraftStore.setState(initialDraft, true);
    useFilesystemApprovalsStore.setState(initialApproval, true);
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function mount() {
    await act(async () => {
      root.render(createElement(SidebarProvider, null, createElement(HistorySidebar, {
        memoryInspectorEnabled: false,
        onNewConversation: vi.fn(),
      })));
    });
  }

  function skeletons() {
    return container.querySelectorAll('[data-slot="sidebar-menu-skeleton"]');
  }

  function expectLoading() {
    const loadingState = container.querySelector('[role="status"]');
    expect(loadingState?.getAttribute("aria-label")).toBe("正在加载会话");
    expect(loadingState?.textContent).toBe("");
    expect(skeletons()).toHaveLength(3);
    for (const skeleton of skeletons()) {
      expect(skeleton.classList.contains("*:bg-surface-hover")).toBe(true);
    }
    expect(container.textContent).not.toContain("还没有历史会话");
  }

  it("keeps a placeholder from connecting through an unfinished first list request", async () => {
    await mount();

    expectLoading();
    expect(sessionsApi.directory).not.toHaveBeenCalled();

    await act(async () => useConnectionStore.setState({ status: "online" }));

    expect(sessionsApi.directory).toHaveBeenCalledOnce();
    expect(sessionsApi.list).not.toHaveBeenCalled();
    expectLoading();

    await act(async () => listRequest.resolve([session()]));

    expect(container.textContent).toContain("之前保存的对话");
    expect(skeletons()).toHaveLength(0);
    expect(container.textContent).not.toContain("正在加载会话");
    expect(container.textContent).not.toContain("还没有历史会话");
  });

  it("does not flash an empty history on the online render before refresh starts", () => {
    const html = renderToStaticMarkup(createElement(HistorySidebarStatus, {
      status: "online", loaded: false, loading: false, error: false, onRetry: vi.fn(),
    }));

    const markup = document.createElement("template");
    markup.innerHTML = html;
    expect(markup.content.textContent).toBe("");
    expect(html).toContain('aria-label="正在加载会话"');
    expect(html).not.toContain("还没有历史会话");
    expect(html).not.toContain("会话列表加载失败");
  });

  it("shows empty history only after the first request succeeds with no sessions", async () => {
    useConnectionStore.setState({ status: "online" });
    await mount();
    expectLoading();

    await act(async () => listRequest.resolve([]));

    expect(container.textContent).toContain("还没有历史会话");
    expect(skeletons()).toHaveLength(0);
    expect(container.textContent).not.toContain("正在加载会话");
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it("retries a failed initial load through the visible retry button", async () => {
    useConnectionStore.setState({ status: "online" });
    await mount();
    await act(async () => listRequest.reject(new Error("request failed")));

    const alert = container.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain("会话列表加载失败");
    expect(container.textContent).not.toContain("还没有历史会话");
    expect(skeletons()).toHaveLength(0);
    const retry = alert?.querySelector<HTMLButtonElement>("button");
    expect(retry?.textContent).toBe("重试");

    listRequest = deferred<SessionSummary[]>();
    await act(async () => retry!.click());

    expect(sessionsApi.directory).toHaveBeenCalledTimes(2);
    expectLoading();
    expect(container.querySelector('[role="alert"]')).toBeNull();

    await act(async () => listRequest.resolve([session()]));

    expect(container.textContent).toContain("之前保存的对话");
    expect(skeletons()).toHaveLength(0);
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it("preserves existing session rows while a background refresh waits, fails and disconnects", async () => {
    useConnectionStore.setState({ status: "online" });
    await mount();
    await act(async () => listRequest.resolve([session()]));

    const backgroundRequest = deferred<SessionDirectoryChanges>();
    vi.spyOn(sessionsApi, "directoryChanges").mockReturnValue(backgroundRequest.promise);
    await act(async () => { window.dispatchEvent(new Event("focus")); });

    expect(sessionsApi.directoryChanges).toHaveBeenCalledWith("progress-1");
    expect(sessionsApi.directory).toHaveBeenCalledOnce();
    expect(useSessionsStore.getState().loading).toBe(false);
    expect(container.textContent).toContain("之前保存的对话");
    expect(skeletons()).toHaveLength(0);
    expect(container.textContent).not.toContain("正在加载会话");

    await act(async () => backgroundRequest.reject(new Error("connection lost")));

    expect(useSessionsStore.getState().error).toBe(true);
    expect(container.textContent).toContain("之前保存的对话");
    expect(container.querySelector('[role="alert"]')).toBeNull();

    await act(async () => useConnectionStore.setState({ status: "offline" }));

    expect(container.textContent).toContain("之前保存的对话");
    expect(container.textContent).not.toContain("连接恢复后将加载会话");
    expect(container.textContent).not.toContain("还没有历史会话");
  });

  it("explains an offline first load and resumes loading after reconnecting", async () => {
    useConnectionStore.setState({ status: "offline" });
    await mount();

    expect(container.querySelector('[role="status"]')?.textContent).toBe("连接恢复后将加载会话");
    expect(skeletons()).toHaveLength(0);
    expect(container.textContent).not.toContain("还没有历史会话");
    expect(sessionsApi.directory).not.toHaveBeenCalled();

    await act(async () => useConnectionStore.setState({ status: "online" }));
    expectLoading();
    await act(async () => listRequest.resolve([session()]));
    expect(container.textContent).toContain("之前保存的对话");
  });

  it("keeps an off-page current session without looking it up again for unrelated rows", async () => {
    const newSession = vi.fn();
    useConversationStore.setState({
      currentSessionId: "off-page", messages: [], runCalibrationPhase: "ready", newSession,
    });
    vi.spyOn(sessionsApi, "composer").mockResolvedValue({
      session_id: "off-page", approval_mode: "per_request", approval_mode_version: 1,
      model: "test", reasoningPreset: "", read_only: false, navigation_visible: true,
    });
    useConnectionStore.setState({ status: "online" });
    await mount();
    await act(async () => listRequest.resolve([session()]));
    expect(sessionsApi.composer).toHaveBeenCalledWith("off-page", expect.any(AbortSignal));
    await act(async () => useSessionsStore.setState({ list: [{ ...session(), title: "新的标题" }] }));
    expect(sessionsApi.composer).toHaveBeenCalledOnce();
    expect(newSession).not.toHaveBeenCalled();
    expect(useConversationStore.getState().currentSessionId).toBe("off-page");
    expect(container.textContent).toContain("新的标题");
  });

  it("opens the session list while its IM labels are still loading", async () => {
    const providers = deferred<ProviderInfo[]>();
    vi.mocked(imApi.listProviders).mockReturnValue(providers.promise);
    useConnectionStore.setState({ status: "online" });
    await mount();
    await act(async () => listRequest.resolve([session()]));

    expect(skeletons()).toHaveLength(0);
    expect(container.textContent).toContain("之前保存的对话");

    await act(async () => providers.resolve([]));

    expect(container.textContent).toContain("之前保存的对话");
    expect(skeletons()).toHaveLength(0);
    expect(container.textContent).not.toContain("正在加载会话");
  });

  it("does not rerender unrelated rows for hidden runs, drafts, approval or unread state", async () => {
    const stable = { ...session(), session_id: "unrelated" };
    const title = vi.spyOn(Object.defineProperty(stable, "title", { get: () => "另一条会话" }), "title", "get");
    const target = session();
    const id = target.session_id;
    useConnectionStore.setState({ status: "online" });
    await mount();
    await act(async () => listRequest.resolve([target, stable]));
    expect(title).toHaveBeenCalled();
    title.mockClear();

    await act(async () => useConversationStore.setState({ runSnapshots: { hidden: running("hidden") } }));
    await act(async () => {
      useDraftStore.getState().setText(id, "未发出的草稿");
      useConversationStore.setState({
        runSnapshots: { [id]: running(id) }, unreadRunOutcomeBySession: { [id]: "completed" },
      });
      useFilesystemApprovalsStore.getState().merge({
        request_id: "pending", session_id: id, run_id: id, tool_call_id: "call",
        reason: "test", items: [], actions: [], version: 1, status: "pending",
      });
    });
    expect(container.textContent).toContain("等待授权");
    expect(title).not.toHaveBeenCalled();

    await act(async () => useSessionsStore.setState({ list: [stable] }));
    expect(container.textContent).not.toContain("等待授权");
    await act(async () => useSessionsStore.setState({ list: [target, stable] }));
    expect(container.textContent).toContain("等待授权");
    await act(async () => useConversationStore.setState({ runSnapshots: {} }));
    expect(container.querySelector('[aria-label="有新回复"]')).not.toBeNull();
    expect(useDraftStore.getState().workspaces[id].text).toBe("未发出的草稿");
    await act(async () => container.querySelector<HTMLButtonElement>('[data-session-id="saved-session"] button')!.focus());
    const menu = container.querySelector<HTMLButtonElement>('[aria-label="打开 之前保存的对话 的更多操作"]')!;
    await act(async () => {
      menu.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(document.body.textContent).toContain("有未发送草稿，暂不能归档");
    await act(async () => useSessionsStore.setState({ list: [stable] }));
    expect(document.querySelector('[role="menu"]')).toBeNull();
    await act(async () => container.querySelector<HTMLButtonElement>('[data-session-id="unrelated"] button')!.focus());
    expect(container.querySelector('[aria-label="打开 另一条会话 的更多操作"]')).not.toBeNull();
  });
});
