import { beforeEach, describe, expect, it, vi } from "vitest";

import type { SessionDirectoryChanges, SessionDirectoryPage } from "@/services/api/sessions";
import type { SessionSummary } from "@/types/meta";

const api = vi.hoisted(() => ({ directory: vi.fn(), directoryChanges: vi.fn(), list: vi.fn() }));
vi.mock("@/services", () => ({ sessionsApi: api }));

import {
  DirectoryWindow, activeDirectory, archivedDirectory, catchUpDirectories, hasDirectoryReaders,
  hasLegacyReaders, lookupSessions,
  onDirectoryChanges, resetDirectories, retireDirectoryReads,
} from "./index";

function item(session_id: string, time: number, archived = false): SessionSummary {
  return {
    session_id, title: session_id, persona: "default",
    updated_at: new Date(time).toISOString(),
    created_at: new Date(0).toISOString(),
    archived_at: archived ? new Date(100).toISOString() : null,
  };
}

function page(items: SessionSummary[], prev: string | null = null, next: string | null = null,
  watermark = "v1"): SessionDirectoryPage {
  return { items, prev_cursor: prev, next_cursor: next, watermark };
}

function changes(watermark: string, items: SessionSummary[] = [],
  removed: string[] = [], reset = false): SessionDirectoryChanges {
  return { watermark, items, removed, reset };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.resetAllMocks();
  resetDirectories();
});

describe("session directory", () => {
  it("bounds retained rows in both directions across ten thousand sessions", async () => {
    const view = new DirectoryWindow();
    api.directory.mockImplementation(async ({ cursor = "0", limit }) => {
      const offset = Number(cursor);
      expect(limit).toBe(50);
      return page(
        Array.from({ length: limit }, (_, i) => item(String(offset + i), 10_000 - offset - i)),
        offset > 0 ? String(offset - limit) : null,
        offset + limit < 10_000 ? String(offset + limit) : null,
      );
    });
    await view.refresh();
    for (let n = 1; n < 200; n++) {
      await view.loadNext();
      const { items } = view.getSnapshot();
      expect(items.length).toBeLessThanOrEqual(250);
      expect(items.at(-1)?.session_id).toBe(String((n + 1) * 50 - 1));
    }
    expect(view.getSnapshot().hasNext).toBe(false);
    while (view.getSnapshot().hasPrev) await view.loadPrev();
    expect(view.getSnapshot().items[0].session_id).toBe("0");
    expect(api.directory).toHaveBeenCalledTimes(395);
    expect(api.list).not.toHaveBeenCalled();
  });

  it("combines one change read across scopes, suppresses duplicate hints and retains unrelated rows", async () => {
    const onChanged = vi.fn();
    const unsubscribe = onDirectoryChanges(onChanged);
    const renderArchive = vi.fn();
    const stop = archivedDirectory.subscribe(renderArchive);
    try {
      const a = item("a", 1);
      const b = item("b", 2);
      api.directory.mockResolvedValueOnce(page([b, a])).mockResolvedValueOnce(page([]));
      await Promise.all([activeDirectory.refresh(), archivedDirectory.refresh()]);
      renderArchive.mockClear();
      api.directoryChanges.mockResolvedValueOnce(changes("v2", [item("a", 3)]));
      await catchUpDirectories("v2");
      await catchUpDirectories("v2");
      expect(api.directoryChanges).toHaveBeenCalledTimes(1);
      expect(onChanged).toHaveBeenCalledTimes(1);
      expect(archivedDirectory.getSnapshot().watermark).toBe("v2");
      expect(renderArchive).not.toHaveBeenCalled();
      expect(activeDirectory.getSnapshot().items).toEqual([item("a", 3), b]);
      expect(activeDirectory.getSnapshot().items[1]).toBe(b);
      const archived = item("a", 3, true);
      api.directoryChanges.mockResolvedValueOnce(changes("v3", [archived]));
      await catchUpDirectories("v3");
      expect(activeDirectory.getSnapshot().items).toEqual([b]);
      expect(archivedDirectory.getSnapshot().items).toEqual([archived]);
      api.directoryChanges.mockResolvedValueOnce(changes("v4", [], ["a"]));
      await catchUpDirectories("v4");
      expect(archivedDirectory.getSnapshot().items).toEqual([]);
      expect(api.directory).toHaveBeenCalledTimes(2);
      expect(api.list).not.toHaveBeenCalled();
    } finally {
      unsubscribe();
      stop();
    }
  });

  it("keeps the first stable neighbour when the anchor moves, and repairs an expired cursor", async () => {
    const view = new DirectoryWindow();
    const old = [item("a", 9), item("b", 8), item("c", 7)];
    api.directory.mockResolvedValueOnce(page(old, "p", "n"));
    await view.refresh();
    view.setAnchor("b");
    api.directoryChanges.mockResolvedValueOnce(changes("v2", [item("b", 15)]));
    api.directory.mockResolvedValueOnce(page([old[0], old[2]], "p2", "n2", "v2"));
    await view.catchUp();
    expect(api.directory).toHaveBeenLastCalledWith(expect.objectContaining({ around_id: "c" }));
    expect(view.getSnapshot().items).toEqual([old[0], old[2]]);
    view.setAnchor("a");
    api.directory.mockRejectedValueOnce({ status: 409 }).mockRejectedValueOnce({ status: 409 })
      .mockResolvedValueOnce(page([old[2]], "p3", null, "restored"));
    await view.loadNext();
    expect(api.directory).toHaveBeenNthCalledWith(3, expect.objectContaining({ cursor: "n2" }));
    expect(api.directory).toHaveBeenLastCalledWith(expect.objectContaining({ around_id: "c" }));
    expect(view.getSnapshot()).toMatchObject({ items: [old[2]], watermark: "restored", error: false });
  });

  it("reorders a current conversation locally without invalidating a cursor-bound edge", async () => {
    const view = new DirectoryWindow();
    const old = [item("a", 9), item("b", 8), item("c", 7)];
    api.directory.mockResolvedValueOnce(page(old, null, "older"));
    await view.refresh();
    api.directoryChanges.mockResolvedValueOnce(changes("v2", [item("b", 11)]));
    await view.catchUp("v2");
    expect(view.getSnapshot().items).toEqual([item("b", 11), old[0], old[2]]);
    expect(view.getSnapshot().hasNext).toBe(true);
    expect(api.directory).toHaveBeenCalledTimes(1);
    api.directoryChanges.mockResolvedValueOnce(changes("v3", [item("c", 12)]));
    api.directory.mockResolvedValueOnce(page(
      [item("c", 12), item("b", 11), old[0]], null, "new-edge", "v3",
    ));
    await view.catchUp("v3");
    api.directory.mockResolvedValueOnce(page([item("d", 5)], "top", null, "v3"));
    await view.loadNext();
    expect(api.directory).toHaveBeenLastCalledWith(expect.objectContaining({ cursor: "new-edge" }));
  });

  it("rechecks filtered change candidates by id without repeating a full search", async () => {
    const view = new DirectoryWindow({ q: "strasse" });
    const street = { ...item("s", 1), title: "Straße" };
    api.directory.mockResolvedValueOnce(page([street]));
    await view.refresh();
    api.directoryChanges.mockResolvedValueOnce(changes("v2", [item("a", 11)]));
    api.directory.mockResolvedValueOnce(page([], null, null, "v2"));
    await view.catchUp();
    expect(api.directory).toHaveBeenLastCalledWith(expect.objectContaining({ q: "strasse", ids: ["a"] }));
    expect(view.getSnapshot().items).toEqual([street]);
    api.directoryChanges.mockResolvedValueOnce(changes("v3", [item("s", 12)]));
    api.directory.mockResolvedValueOnce(page([], null, null, "v3"));
    await view.catchUp();
    expect(view.getSnapshot().items).toEqual([]);
    expect(api.directory).toHaveBeenCalledTimes(3);
  });

  it("keeps the visible anchor on bridge replacement and ignores retired reads", async () => {
    const old = [item("a", 10), item("b", 9)];
    api.directory.mockResolvedValueOnce(page(old, "p", "n"));
    await activeDirectory.refresh();
    activeDirectory.setAnchor("b");
    const stale = deferred<SessionDirectoryPage>();
    api.directory.mockReturnValueOnce(stale.promise);
    const read = activeDirectory.loadNext();
    retireDirectoryReads();
    stale.resolve(page([item("c", 8)], "p2"));
    await read;
    expect(activeDirectory.getSnapshot()).toMatchObject({ items: old, loading: false, watermark: "v1" });
    api.directoryChanges.mockResolvedValueOnce(changes("new", [], [], true));
    api.directory.mockResolvedValueOnce(page([old[1]], null, null, "new"));
    await catchUpDirectories();
    expect(api.directory).toHaveBeenLastCalledWith(expect.objectContaining({ around_id: "b" }));
    expect(activeDirectory.getSnapshot().items).toEqual([old[1]]);
  });

  it("serializes page edge requests behind in-flight reconciliation", async () => {
    const view = new DirectoryWindow();
    api.directory.mockResolvedValueOnce(page([item("a", 1)], null, "n"))
      .mockResolvedValueOnce(page([item("b", 0)], "p"));
    await view.refresh();
    const pending = deferred<SessionDirectoryChanges>();
    api.directoryChanges.mockReturnValueOnce(pending.promise);
    const sync = view.catchUp();
    const read = view.loadNext();
    pending.resolve(changes("v1"));
    await Promise.all([read, sync]);
    expect(api.directory).toHaveBeenCalledTimes(2);
    expect(view.getSnapshot()).toMatchObject({
      hasNext: false, loading: false, items: [item("a", 1), item("b", 0)],
    });
  });

  it("does not treat an appended page as proof the previous page is up to date", async () => {
    const view = new DirectoryWindow();
    const old = item("a", 11);
    const other = item("b", 9);
    api.directory.mockResolvedValueOnce(page([old], null, "n"))
      .mockResolvedValueOnce(page([other], "p", null, "v2"));
    await view.refresh();
    const renamed = { ...old, title: "new" };
    api.directoryChanges.mockResolvedValueOnce(changes("v2", [renamed]));
    await view.loadNext();
    expect(api.directoryChanges).toHaveBeenCalledWith("v1");
    expect(view.getSnapshot().items).toEqual([renamed, other]);
  });

  it("coalesces the last notification received during a read and rejects old runtime replies", async () => {
    const first = deferred<SessionDirectoryPage>();
    const next = deferred<SessionDirectoryChanges>();
    api.directory.mockReturnValueOnce(first.promise);
    const pending = activeDirectory.refresh();
    const second = catchUpDirectories("v2");
    api.directoryChanges.mockReturnValueOnce(next.promise)
      .mockResolvedValueOnce(changes("v3", [item("a", 3)]));
    first.resolve(page([]));
    await vi.waitFor(() => expect(api.directoryChanges).toHaveBeenCalledTimes(1));
    const third = catchUpDirectories("v3");
    const fourth = catchUpDirectories("v3");
    next.resolve(changes("v2", [item("a", 2)]));
    await Promise.all([pending, second, third, fourth]);
    expect(api.directoryChanges).toHaveBeenCalledTimes(2);
    expect(activeDirectory.getSnapshot().items).toEqual([item("a", 3)]);
    const stale = deferred<SessionDirectoryChanges>();
    api.directoryChanges.mockReturnValueOnce(stale.promise);
    const previous = catchUpDirectories("v4");
    resetDirectories();
    api.directory.mockResolvedValueOnce(page([item("correct", 100)], null, null, "new:1"));
    await activeDirectory.refresh();
    stale.resolve(changes("v4", [item("wrong", 12)]));
    await previous;
    expect(activeDirectory.getSnapshot().items).toEqual([item("correct", 100)]);
  });

  it("keeps current search results through late replies and failed retries", async () => {
    const view = new DirectoryWindow({ scope: "archived" });
    const older = deferred<SessionDirectoryPage>();
    api.directory.mockReturnValueOnce(older.promise)
      .mockResolvedValueOnce(page([item("new", 1, true)]));
    const oldRead = view.refresh("old");
    await view.refresh("new");
    older.resolve(page([item("old", 2, true)]));
    await oldRead;
    expect(view.getSnapshot().items[0].session_id).toBe("new");
    api.directoryChanges.mockResolvedValueOnce(changes("v2", [item("newer", 3, true)]));
    api.directory.mockRejectedValueOnce({ status: 503 });
    await view.catchUp();
    expect(api.list).not.toHaveBeenCalled();
    expect(view.getSnapshot()).toMatchObject({
      query: "new", items: [item("new", 1, true)], watermark: "v1", error: true,
    });
  });

  it("point reads are deduplicated, bounded and never load a full list", async () => {
    const ids = Array.from({ length: 211 }, (_, i) => String(i));
    api.directory.mockImplementation(async ({ ids, limit, include_config }) => {
      expect(limit).toBe(ids.length);
      expect(limit).toBeLessThanOrEqual(100);
      expect(include_config).toBe(true);
      return page((ids as string[]).map(id => item(id, 10)));
    });
    expect(await lookupSessions([])).toEqual([]);
    expect((await lookupSessions([...ids, ...ids])).map(row => row.session_id)).toEqual(ids);
    expect(api.directory).toHaveBeenCalledTimes(3);
    const view = new DirectoryWindow({ ids: ["a", "b"], include_config: true });
    await view.refresh();
    api.directoryChanges.mockResolvedValueOnce(changes("v2", [item("unrelated", 1)]));
    await view.catchUp();
    expect(api.directory).toHaveBeenCalledTimes(4);
    api.directoryChanges.mockResolvedValueOnce(changes("v3", [item("a", 2)], ["b"]));
    await view.catchUp();
    expect(api.directory).toHaveBeenLastCalledWith(expect.objectContaining({ ids: ["a"] }));
    expect(view.getSnapshot().items).toEqual([item("a", 10)]);
  });

  it("only requests the legacy listing for an unsupported route", async () => {
    const view = new DirectoryWindow({ scope: "all" });
    api.directory.mockRejectedValueOnce({ status: 500 }).mockRejectedValueOnce({ status: 404 });
    await view.refresh();
    expect(api.list).not.toHaveBeenCalled();
    expect(view.getSnapshot().error).toBe(true);
    api.list.mockResolvedValueOnce([item("a", 1)]).mockResolvedValueOnce([item("b", 2, true)]);
    await view.refresh();
    expect(view.getSnapshot()).toMatchObject({
      watermark: null, hasNext: false, items: [item("b", 2, true), item("a", 1)], error: false,
    });
  });

  it("can reconnect to an older bridge without silently disabling later content notifications", async () => {
    expect(hasDirectoryReaders()).toBe(false);
    api.directory.mockResolvedValueOnce(page([item("a", 1)]))
      .mockRejectedValueOnce({ status: 404 });
    const pending = activeDirectory.refresh();
    expect(hasDirectoryReaders()).toBe(true);
    await pending;
    expect(hasLegacyReaders()).toBe(false);
    retireDirectoryReads();
    api.directoryChanges.mockRejectedValueOnce({ status: 404 });
    api.list.mockResolvedValueOnce([item("b", 10)]);
    await catchUpDirectories();
    expect(api.directory).toHaveBeenCalledTimes(2);
    expect(hasLegacyReaders()).toBe(true);
    expect(activeDirectory.getSnapshot()).toMatchObject({
      items: [item("b", 10)], watermark: null, error: false, loaded: true,
    });
  });

  it("reuses one legacy read when an old bridge cannot batch requested ids", async () => {
    const ids = Array.from({ length: 205 }, (_, i) => String(i));
    api.directory.mockRejectedValueOnce({ status: 404 });
    api.list.mockResolvedValueOnce([item("0", 3), item("unrelated", 2), item("204", 1)]);
    expect(await lookupSessions(ids)).toEqual([item("0", 3), item("204", 1)]);
    expect(api.list).toHaveBeenCalledTimes(1);
  });

  it("stops scheduling target batches once the requesting view is retired", async () => {
    const ids = Array.from({ length: 205 }, (_, i) => String(i));
    const view = new DirectoryWindow({ ids });
    const first = deferred<SessionDirectoryPage>();
    api.directory.mockReturnValueOnce(first.promise);
    const read = view.refresh();
    view.retire();
    first.resolve(page([item("0", 3)]));
    await read;
    expect(api.directory).toHaveBeenCalledTimes(1);
    expect(view.getSnapshot()).toMatchObject({ items: [], watermark: null, error: true });
  });
});
