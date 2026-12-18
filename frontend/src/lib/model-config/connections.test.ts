// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ invoke: vi.fn(), load: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: mocks.invoke }));
vi.mock("./index", () => ({
  useModelCatalogStore: { getState: () => ({ load: mocks.load }) },
}));
import { DEFAULT_SETTINGS, getSettingsSnapshot } from "@/lib/settings";
import { saveConnections } from "./connections";

beforeEach(() => {
  vi.resetAllMocks();
  window.__AGENT_FRIEND_SETTINGS__ = { ...DEFAULT_SETTINGS, settingsRevision: 1 };
});

afterEach(() => {
  delete window.__AGENT_FRIEND_SETTINGS__;
});

it("recovers a persisted connection and both defaults after missing a native broadcast", async () => {
  const chatModel = { provider: "custom", model: "custom/example/chat" };
  const memoryModel = { provider: "custom", model: "custom/example/memory" };
  const modelConnections = { revision: 1, connections: [] };
  const receipt = { persisted: true, applied: false };
  mocks.invoke.mockResolvedValueOnce(receipt).mockResolvedValueOnce({
    ...DEFAULT_SETTINGS, settingsRevision: 2, chatModel, memoryModel, modelConnections,
  });
  await expect(saveConnections(0, [], {})).resolves.toEqual(receipt);
  expect(mocks.invoke).toHaveBeenLastCalledWith("get_setting");
  expect(getSettingsSnapshot()).toMatchObject({ chatModel, memoryModel, modelConnections });
  expect(mocks.load).toHaveBeenCalledWith(true);
});

it("keeps the last known connection if both the save and its read-back are unavailable", async () => {
  const warning = vi.spyOn(console, "warn").mockImplementation(() => undefined);
  try {
    mocks.invoke.mockRejectedValueOnce("connection_apply_pending").mockRejectedValueOnce("offline");
    await expect(saveConnections(0, [], {})).rejects.toBe("connection_apply_pending");
    expect(getSettingsSnapshot()).toEqual(DEFAULT_SETTINGS);
    expect(mocks.invoke).toHaveBeenLastCalledWith("get_setting");
  } finally {
    warning.mockRestore();
  }
});
