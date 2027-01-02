// @vitest-environment jsdom

import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";

import {
  catchUpDirectories, hasDirectoryReaders, hasLegacyReaders, useSessionLookup,
} from "./index";

const api = vi.hoisted(() => ({ directory: vi.fn(), directoryChanges: vi.fn(), list: vi.fn() }));
vi.mock("@/services", () => ({ sessionsApi: api }));

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean })
  .IS_REACT_ACT_ENVIRONMENT = true;

it("only tracks enabled explicit targets and skips unrelated re-renders and polling", async () => {
  const root = createRoot(document.createElement("div"));
  const render = vi.fn();
  function Target({ ids, enabled }: { ids: string[]; enabled: boolean }) {
    const lookup = useSessionLookup(ids, { enabled, include_config: false });
    render(lookup.items);
    return null;
  }
  const show = (ids: string[], enabled = true) =>
    act(async () => root.render(createElement(Target, { ids, enabled })));
  try {
    await show([]);
    await show(["a"], false);
    expect(hasDirectoryReaders()).toBe(false);
    expect(api.directory).not.toHaveBeenCalled();
    const target = { session_id: "a", title: "original" };
    api.directory.mockResolvedValueOnce({ items: [target], watermark: "v1" });
    await show(["a"]);
    await show(["a", "a"]);
    await show(["a"]);
    expect(api.directory).toHaveBeenCalledTimes(1);
    expect(hasDirectoryReaders()).toBe(true);
    expect(hasLegacyReaders()).toBe(false);

    render.mockClear();
    api.directoryChanges.mockResolvedValueOnce({
      reset: false, watermark: "v2", items: [{ session_id: "b" }], removed: [],
    });
    await act(async () => catchUpDirectories("v2"));
    expect(render).not.toHaveBeenCalled();
    expect(api.directory).toHaveBeenCalledTimes(1);

    const updated = { ...target, title: "updated" };
    api.directoryChanges.mockResolvedValueOnce({ reset: false, watermark: "v3", items: [updated], removed: [] });
    await act(async () => catchUpDirectories("v3"));
    expect(render).toHaveBeenLastCalledWith([updated]);
    expect(api.directoryChanges).toHaveBeenLastCalledWith("v2");
    expect(api.directory).toHaveBeenCalledTimes(1);

    await show(["a"], false);
    expect(hasDirectoryReaders()).toBe(false);
    api.directory.mockRejectedValueOnce({ status: 404 });
    api.list.mockResolvedValueOnce([target]);
    await show(["a"]);
    expect(hasLegacyReaders()).toBe(true);
    expect(render).toHaveBeenLastCalledWith([target]);
  } finally {
    await act(async () => root.unmount());
  }
  expect(hasDirectoryReaders()).toBe(false);
  await catchUpDirectories("v4");
  expect(api.list).toHaveBeenCalledTimes(1);
});
