// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ invoke: vi.fn(), load: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: mocks.invoke }));
vi.mock("./index", () => ({
  useModelCatalogStore: { getState: () => ({ load: mocks.load }) },
}));
import { DEFAULT_SETTINGS, getSettingsSnapshot, type CustomConnection } from "@/lib/settings";
import { discoverModels, probeModel, saveConnections } from "./connections";

beforeEach(() => {
  vi.resetAllMocks();
  window.__AGENT_FRIEND_SETTINGS__ = { ...DEFAULT_SETTINGS, settingsRevision: 1 };
});

afterEach(() => {
  delete window.__AGENT_FRIEND_SETTINGS__;
});

const draft: CustomConnection = {
  id: "gateway",
  name: "Gateway",
  protocol: "responses",
  baseUrl: " https://example.com/v1 ",
  credentialRevision: "credential-v1",
  models: [{ id: "selected", name: "tool-model", contextWindow: 8192 }],
};

it("probes the exact saved Responses target using the opened revision and automatic transport by default", async () => {
  const result = { transport: "ws_incremental" };
  mocks.invoke.mockResolvedValueOnce(result);
  await expect(probeModel(draft, "", draft.models[0], 4, true)).resolves.toEqual(result);
  expect(mocks.invoke).toHaveBeenCalledExactlyOnceWith("inspect_model_connection", {
    payload: {
      mode: "probe",
      connectionId: draft.id,
      protocol: "responses",
      baseUrl: draft.baseUrl.trim(),
      apiKey: "",
      revision: 4,
      credentialRevision: draft.credentialRevision,
      model: draft.models[0].name,
      modelId: draft.models[0].id,
      responsesTransport: "auto",
    },
  });
});

it("sends the current draft transport without inventing a saved credential for a new connection", async () => {
  mocks.invoke.mockResolvedValueOnce({ transport: "http" });
  await probeModel({ ...draft, responsesTransport: "http" }, "draft-key", draft.models[0], 3, false);
  const { payload } = mocks.invoke.mock.calls[0][1];
  expect(payload).toMatchObject({ apiKey: "draft-key", responsesTransport: "http" });
  expect(payload).not.toHaveProperty("credentialRevision");
});

it("keeps discovery and Chat Completions probes independent of Responses transport", async () => {
  mocks.invoke.mockResolvedValueOnce({ models: [] }).mockResolvedValueOnce({});
  await discoverModels({ ...draft, responsesTransport: "http" }, "");
  await probeModel({ ...draft, protocol: "chat_completions" }, "", draft.models[0], 4, true);
  const original = { connectionId: draft.id, apiKey: "", baseUrl: draft.baseUrl.trim() };
  expect(mocks.invoke.mock.calls.map((call) => call[1].payload)).toEqual([
    { ...original, mode: "discover", protocol: "responses" },
    { ...original, mode: "probe", protocol: "chat_completions", model: "tool-model" },
  ]);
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
