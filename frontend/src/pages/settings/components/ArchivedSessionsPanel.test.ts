// @vitest-environment jsdom

import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sessionsApi } from "@/services";
import { resetSessionDirectoryReads, useArchivedSessionsStore } from "@/stores/sessions";
import type { SessionSummary } from "@/types/meta";
import { ArchivedSessionsPanel } from "./ArchivedSessionsPanel";

vi.mock("@/utils/tauri", () => ({ isTauri: () => false }));
vi.mock("@tauri-apps/api/event", () => ({ emit: vi.fn(), listen: vi.fn() }));

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean })
  .IS_REACT_ACT_ENVIRONMENT = true;

const archived: SessionSummary = {
  session_id: "test", title: "历史会话", persona: "default",
  created_at: "2026-01-01", updated_at: "2026-03-02", archived_at: "2026-03-03",
};
const page = { items: [archived], next_cursor: "next-page", prev_cursor: null, watermark: "w1" };

describe("ArchivedSessionsPanel", () => {
  let container: HTMLDivElement;
  let root: Root;
  let initial: ReturnType<typeof useArchivedSessionsStore.getState>;

  beforeEach(() => {
    initial = useArchivedSessionsStore.getState();
    resetSessionDirectoryReads();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    vi.stubGlobal("ResizeObserver", class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
    vi.spyOn(sessionsApi, "directory").mockResolvedValue(page);
    vi.spyOn(sessionsApi, "list").mockResolvedValue([]);
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    resetSessionDirectoryReads();
    useArchivedSessionsStore.setState(initial, true);
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  async function debounce() {
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
  }

  async function mount() {
    await act(async () => root.render(createElement(ArchivedSessionsPanel)));
    await debounce();
  }

  function confirm(label: string) {
    const buttons = document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button');
    return Array.from(buttons).find((button) => button.textContent === label)!.click();
  }

  it("supports retry, searches beyond the current page and keeps delete-all independent of the page", async () => {
    vi.mocked(sessionsApi.directory).mockRejectedValueOnce(new Error("offline"));
    const removeAll = vi.fn(async () => true);
    useArchivedSessionsStore.setState({ removeAll });
    await mount();
    expect(container.textContent).toContain("已归档对话加载失败");
    await act(async () => container.querySelector<HTMLButtonElement>('[role="alert"] button')!.click());
    expect(container.textContent).toContain("历史会话");
    vi.mocked(sessionsApi.directory).mockResolvedValueOnce({
      ...page, items: [{ ...archived, session_id: "older", title: "更早的一条" }],
    });
    await act(async () => useArchivedSessionsStore.getState().setQuery("更早"));
    expect(container.textContent).not.toContain("历史会话");
    await debounce();
    expect(sessionsApi.directory).toHaveBeenLastCalledWith(expect.objectContaining({
      scope: "archived", q: "更早", limit: 50,
    }));
    expect(sessionsApi.list).not.toHaveBeenCalled();
    expect(container.textContent).toContain("更早的一条");
    await act(async () => container.querySelector<HTMLButtonElement>("header button")!.click());
    expect(removeAll).not.toHaveBeenCalled();
    await act(async () => confirm("全部删除"));
    expect(removeAll).toHaveBeenCalledWith();
  });

  it("never deletes a replacement identity after the confirmation dialog opens", async () => {
    vi.spyOn(sessionsApi, "pendingDeletions").mockResolvedValue({ operations: [] });
    vi.spyOn(sessionsApi, "delete").mockResolvedValue({ deleted: true, session_id: archived.session_id });
    await mount();
    await act(async () => container.querySelector<HTMLButtonElement>('[aria-label="删除 历史会话"]')!.click());
    const replacement = { ...archived, created_at: "2026-05-01", title: "替换后的身份" };
    vi.mocked(sessionsApi.directory).mockResolvedValue({ ...page, items: [replacement] });
    await act(async () => useArchivedSessionsStore.getState().refresh());
    await act(async () => confirm("删除"));
    expect(sessionsApi.directory).toHaveBeenLastCalledWith(expect.objectContaining({
      scope: "archived", ids: [archived.session_id],
    }));
    expect(sessionsApi.delete).not.toHaveBeenCalled();
    expect(container.textContent).toContain("替换后的身份");
  });
});
