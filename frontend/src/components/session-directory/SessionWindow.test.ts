// @vitest-environment jsdom

import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { sessionsApi } from "@/services";
import { DirectoryWindow, useDirectoryWindow } from "@/stores/sessionDirectory";
import type { SessionSummary } from "@/types/meta";
import { SessionWindow } from "./SessionWindow";

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean })
  .IS_REACT_ACT_ENVIRONMENT = true;

function rows(start: number, count: number): SessionSummary[] {
  return Array.from({ length: count }, (_, index) => ({
    session_id: "row-" + (start + index), title: "会话 " + (start + index),
    updated_at: "2026-09-06T00:00:00Z", created_at: "2026-09-06T00:00:00Z", persona: "default",
  }));
}

const rowHeight = 30;
const height = 4 * rowHeight;
const renderRow = (item: SessionSummary) => item.title;

function DirectoryView({ directory, render = renderRow }: { directory: DirectoryWindow; render?: typeof renderRow }) {
  const state = useDirectoryWindow(directory);
  return createElement(SessionWindow, {
    directory: state, items: state.items, estimateSize: rowHeight, renderRow: render,
  });
}

describe("SessionWindow", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    // Only geometry is simulated. Keep Radix's real viewport, the virtualizer
    // and the page controller so their scroll and layout ordering is covered.
    vi.stubGlobal("ResizeObserver", class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
    vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(function (this: HTMLElement) {
      return this.hasAttribute("data-radix-scroll-area-viewport") ? height : rowHeight;
    });
    vi.spyOn(HTMLElement.prototype, "offsetWidth", "get").mockReturnValue(240);
    vi.spyOn(Element.prototype, "clientHeight", "get").mockReturnValue(height);
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function viewport() {
    return container.querySelector<HTMLDivElement>("[data-radix-scroll-area-viewport]")!;
  }

  async function scroll(y: number) {
    await act(async () => {
      viewport().scrollTop = y;
      viewport().dispatchEvent(new Event("scroll"));
    });
  }

  it.each([10, 100, 1_000, 5_000, 10_000])("bounds row work with %i sessions behind a paged API", async (count) => {
    const view = new DirectoryWindow();
    const render = vi.fn(renderRow);
    vi.spyOn(sessionsApi, "directory").mockImplementation(async (params) => {
      const limit = params?.limit ?? count;
      return {
        items: rows(0, Math.min(limit, count)), watermark: "start",
        prev_cursor: null, next_cursor: count > limit ? "next" : null,
      };
    });
    const updated = { ...rows(0, 1)[0], title: "已更名" };
    vi.spyOn(sessionsApi, "directoryChanges")
      .mockResolvedValueOnce({ items: [], removed: [], reset: false, watermark: "hidden" })
      .mockResolvedValueOnce({ items: [updated], removed: [], reset: false, watermark: "visible" });
    await view.refresh();
    await act(async () => root.render(createElement(DirectoryView, { directory: view, render })));
    expect(view.getSnapshot().items).toHaveLength(Math.min(50, count));
    expect(container.querySelectorAll("[data-session-id]")).toHaveLength(8);
    render.mockClear();
    await act(async () => view.catchUp("hidden"));
    expect(render).not.toHaveBeenCalled();
    await act(async () => view.catchUp("visible"));
    expect(container.textContent).toContain("已更名");
    expect(render).toHaveBeenCalledTimes(8);
    expect(sessionsApi.directory).toHaveBeenCalledOnce();
  });

  it("keeps the same visible row and offset when either end is evicted", async () => {
    const view = new DirectoryWindow();
    vi.spyOn(sessionsApi, "directory").mockImplementation(async (params) => {
      const start = Number(params?.cursor ?? 0);
      return {
        items: rows(start, 50), watermark: "generation:1",
        next_cursor: start < 250 ? String(start + 50) : null,
        prev_cursor: start > 0 ? String(start - 50) : null,
      };
    });
    await view.refresh();
    await act(async () => root.render(createElement(DirectoryView, { directory: view })));
    for (let end = 50; end <= 250; end += 50) {
      await scroll(end * rowHeight - height - 7);
      expect(container.querySelectorAll("[data-session-id]").length).toBeLessThanOrEqual(13);
      expect(container.textContent).toContain("会话 " + (end - 5));
    }
    expect(view.getSnapshot().items).toHaveLength(250);
    expect(view.getSnapshot().items[0].session_id).toBe("row-50");
    expect(viewport().scrollTop).toBe(200 * rowHeight - height - 7);
    await scroll(7);
    expect(view.getSnapshot().items[0].session_id).toBe("row-0");
    expect(viewport().scrollTop).toBe(50 * rowHeight + 7);
    expect(container.textContent).toContain("会话 50");
    expect(sessionsApi.directory).toHaveBeenCalledTimes(7);
  });

  it("keeps a stable neighbour on movement, pins the live top and resets a new query", async () => {
    const directory = {
      hasPrev: false, hasNext: false, loading: false, setAnchor: vi.fn(),
      loadNext: vi.fn(), loadPrev: vi.fn(),
    };
    async function show(items: SessionSummary[], queryKey = "") {
      await act(async () => root.render(createElement(SessionWindow, {
        items, directory, estimateSize: rowHeight, renderRow, queryKey,
      })));
    }
    const items = rows(1, 50);
    await show(items);
    await show([...rows(0, 1), ...items]);
    expect(viewport().scrollTop).toBe(0);
    expect(container.textContent).toContain("会话 0");
    expect(directory.setAnchor).toHaveBeenLastCalledWith(null);
    await scroll(20 * rowHeight + 9);
    expect(directory.setAnchor).toHaveBeenLastCalledWith("row-20");
    // Row 20 moves to the head. Row 21 should remain 21 pixels below the fold.
    const moved = { ...items[19], updated_at: "2026-09-06T01:00:00Z" };
    await show([moved, ...items.slice(0, 19), ...items.slice(20)]);
    expect(viewport().scrollTop).toBe(19 * rowHeight + 9);
    expect(container.textContent).toContain("会话 21");
    await show(items, "会话");
    expect(viewport().scrollTop).toBe(0);
    expect(container.textContent).toContain("会话 1");
  });

  it("fills a short viewport, preserves usable rows on failure and waits for explicit retry", async () => {
    const view = new DirectoryWindow();
    vi.spyOn(sessionsApi, "directory")
      .mockResolvedValueOnce({ items: rows(0, 2), prev_cursor: null, next_cursor: "next", watermark: "w" })
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce({ items: rows(2, 10), prev_cursor: "prev", next_cursor: null, watermark: "w" });
    await view.refresh();
    await act(async () => root.render(createElement(DirectoryView, { directory: view })));
    expect(view.getSnapshot().error).toBe(true);
    expect(container.textContent).toContain("会话 0");
    await scroll(0);
    expect(sessionsApi.directory).toHaveBeenCalledTimes(2);
    await act(async () => container.querySelector("button")!.click());
    expect(sessionsApi.directory).toHaveBeenCalledTimes(3);
    expect(view.getSnapshot().error).toBe(false);
    expect(container.textContent).toContain("会话 2");
  });
});
