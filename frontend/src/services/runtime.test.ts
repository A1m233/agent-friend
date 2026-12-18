import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));
vi.mock("@tauri-apps/api/event", () => ({ listen: vi.fn() }));
vi.mock("@/utils/tauri", () => ({ isTauri: vi.fn() }));

import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { isTauri } from "@/utils/tauri";
import { createHttp } from "./http";
import {
  ensureLocalServiceReady,
  getLocalServiceSnapshot,
  probeLocalService,
  resetRuntimeForTests,
  restartLocalService,
  retryLocalService,
  subscribeLocalService,
  type LocalServiceSnapshot,
} from "./runtime";

const mockInvoke = vi.mocked(invoke);
const mockListen = vi.mocked(listen);
const mockIsTauri = vi.mocked(isTauri);
const ready: LocalServiceSnapshot = {
  service: "bridge", hostId: "desktop", generation: 3, revision: 4,
  instanceId: "A", phase: "ready", operationId: "startup", desired: true,
  recovering: false, error: null, lastError: null,
};
const blocked: LocalServiceSnapshot = {
  ...ready, revision: 5, phase: "blocked",
  error: { code: "service_control_unconfirmed", message: "unreachable", retryable: true },
};
const next: LocalServiceSnapshot = {
  ...ready, generation: 4, revision: 8, instanceId: "B", operationId: "replacement",
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

describe("local service supervision", () => {
  const stop = vi.fn();
  let push!: (snapshot: LocalServiceSnapshot) => void;
  beforeEach(() => {
    vi.resetAllMocks();
    mockIsTauri.mockReturnValue(true);
    mockListen.mockImplementation(async (_, handler) => {
      push = (payload) => handler({ payload, id: 1, event: "runtime-service://changed" });
      return stop;
    });
  });

  afterEach(() => {
    resetRuntimeForTests();
  });

  it("does not start, restart or observe services in browser development", async () => {
    mockIsTauri.mockReturnValue(false);
    await ensureLocalServiceReady("bridge");
    await restartLocalService("voice");
    subscribeLocalService("bridge", vi.fn())();
    expect(mockInvoke).not.toHaveBeenCalled();
    expect(mockListen).not.toHaveBeenCalled();
  });

  it.each(["bridge", "voice"] as const)("shares only in-flight %s starts and lets the supervisor retry", async (service) => {
    const snapshot = { ...ready, service };
    const failure = { ...blocked, service };
    mockInvoke.mockResolvedValueOnce(snapshot)
      .mockRejectedValueOnce("service_control_unconfirmed")
      .mockResolvedValueOnce(failure)
      .mockResolvedValueOnce({ ...next, service });
    await Promise.all([ensureLocalServiceReady(service), ensureLocalServiceReady(service)]);
    expect(mockInvoke).toHaveBeenCalledTimes(1);
    expect(mockInvoke).toHaveBeenCalledWith("start_runtime_service", { service });
    await expect(ensureLocalServiceReady(service)).rejects.toBe("service_control_unconfirmed");
    expect(mockInvoke).toHaveBeenLastCalledWith("get_runtime_service_snapshot", { service });
    await ensureLocalServiceReady(service);
    expect(mockInvoke).toHaveBeenCalledTimes(4);
  });

  it("subscribes before reading, does not regress within an operation and shares the listener", async () => {
    const read = deferred<LocalServiceSnapshot>();
    mockInvoke.mockReturnValueOnce(read.promise);
    const first = vi.fn();
    const second = vi.fn();
    const off1 = subscribeLocalService("bridge", first);
    const off2 = subscribeLocalService("bridge", second);
    await vi.waitFor(() => expect(mockInvoke).toHaveBeenCalledTimes(1));
    expect(mockListen).toHaveBeenCalledTimes(1);
    expect(mockListen.mock.invocationCallOrder[0]).toBeLessThan(mockInvoke.mock.invocationCallOrder[0]);
    push(blocked);
    read.resolve(ready);
    await vi.waitFor(() => expect(first).toHaveBeenCalledWith(blocked));
    push(ready);
    push({ ...next, service: "voice" });
    push({ ...next, hostId: "other" });
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);
    off1();
    push(next);
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenLastCalledWith(next);
    off2();
    push({ ...next, revision: 9 });
    expect(second).toHaveBeenCalledTimes(2);
    await vi.waitFor(() => expect(stop).toHaveBeenCalledOnce());
  });

  it("still reads on subscription failure and never restores a disposed observer", async () => {
    mockListen.mockRejectedValueOnce(new Error("event unavailable"));
    mockInvoke.mockResolvedValueOnce(ready);
    const notify = vi.fn();
    const off = subscribeLocalService("bridge", notify);
    await vi.waitFor(() => expect(notify).toHaveBeenCalledWith(ready));
    off();
    const listener = deferred<() => void>();
    mockListen.mockReturnValueOnce(listener.promise);
    subscribeLocalService("bridge", notify)();
    listener.resolve(stop);
    await vi.waitFor(() => expect(stop).toHaveBeenCalledOnce());
    expect(mockInvoke).toHaveBeenCalledTimes(1);
  });

  it("does not authorize work with an old or unrecognized ready reply", async () => {
    const started = deferred<LocalServiceSnapshot>();
    mockInvoke.mockReturnValueOnce(started.promise).mockResolvedValue(next);
    const pending = ensureLocalServiceReady("bridge");
    await getLocalServiceSnapshot("bridge");
    started.resolve(ready);
    await expect(pending).rejects.toThrow();
    mockInvoke.mockResolvedValueOnce({ phase: "ready" });
    await expect(ensureLocalServiceReady("bridge")).rejects.toThrow();
  });

  it("deduplicates probes only for the original instance and never retries the failed HTTP call", async () => {
    mockInvoke.mockResolvedValueOnce(ready).mockResolvedValueOnce(blocked);
    const snapshot = await getLocalServiceSnapshot("bridge");
    await Promise.all([probeLocalService(snapshot), probeLocalService(snapshot)]);
    expect(mockInvoke).toHaveBeenCalledTimes(2);
    expect(mockInvoke).toHaveBeenLastCalledWith("probe_runtime_service", { service: "bridge", expected: ready });
    await probeLocalService(snapshot);
    expect(mockInvoke).toHaveBeenCalledTimes(2);
  });

  it("checks the failing HTTP target once without resending a mutation or probing business errors", async () => {
    mockInvoke.mockResolvedValue(ready);
    const client = createHttp();
    const adapter = vi.fn(async (config: { url?: string }) => {
      const response = config.url === "/conflict" ? { status: 409 } : undefined;
      throw { isAxiosError: true, config, response };
    });
    client.defaults.adapter = adapter;
    await expect(client.post("/mutate")).rejects.toMatchObject({ code: "network" });
    expect(mockInvoke).toHaveBeenLastCalledWith("probe_runtime_service", { service: "bridge", expected: ready });
    await expect(client.post("/conflict")).rejects.toMatchObject({ status: 409 });
    expect(adapter).toHaveBeenCalledTimes(2);
    expect(mockInvoke.mock.calls.map(([command]) => command))
      .toEqual(["start_runtime_service", "probe_runtime_service", "start_runtime_service"]);
  });

  it("shares initial reads and does not issue probes for healthy calls or repeated notifications", async () => {
    mockInvoke.mockResolvedValue(ready);
    const received = vi.fn();
    const stopAll = Array.from({ length: 50 }, () => subscribeLocalService("bridge", received));
    await vi.waitFor(() => expect(received).toHaveBeenCalledTimes(50));
    await Promise.all(Array.from({ length: 50 }, () => ensureLocalServiceReady("bridge")));
    for (let i = 0; i < 100; i++) push(ready);
    expect(received).toHaveBeenCalledTimes(50);
    expect(mockListen).toHaveBeenCalledOnce();
    expect(mockInvoke.mock.calls.map(([command]) => command))
      .toEqual(["get_runtime_service_snapshot", "start_runtime_service"]);
    stopAll.forEach((unsubscribe) => unsubscribe());
  });

  it("does not transfer a stale restart or manual recovery to the current instance", async () => {
    mockInvoke.mockResolvedValueOnce(ready).mockRejectedValueOnce("stale_service_control: changed")
      .mockResolvedValueOnce(next);
    await expect(restartLocalService("bridge")).rejects.toMatch(/stale_service_control/);
    expect(mockInvoke).toHaveBeenNthCalledWith(2, "restart_runtime_service", {
      service: "bridge", reason: "controlled_restart", expected: ready,
    });
    await expect(retryLocalService(blocked)).rejects.toThrow();
    expect(mockInvoke).toHaveBeenCalledTimes(3);
  });

  it("passes the displayed snapshot to an explicit recovery request", async () => {
    mockInvoke.mockResolvedValueOnce(blocked).mockResolvedValueOnce(next);
    await retryLocalService(await getLocalServiceSnapshot("bridge"));
    expect(mockInvoke).toHaveBeenLastCalledWith("start_runtime_service", {
      service: "bridge", expected: blocked, retry: true,
    });
  });
});
