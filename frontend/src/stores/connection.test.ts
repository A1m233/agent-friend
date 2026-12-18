// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { checkHealth } from "@/services";
import { subscribeLocalService, type LocalServiceSnapshot } from "@/services/runtime";
import { startConnectionMonitor, useConnectionStore } from "./connection";

vi.mock("@/services", () => ({ checkHealth: vi.fn() }));
vi.mock("@/services/runtime", () => ({ subscribeLocalService: vi.fn() }));

const ready: LocalServiceSnapshot = {
  service: "bridge", hostId: "owner", generation: 1, revision: 2, instanceId: "A",
  phase: "ready", desired: true, recovering: false, operationId: "first", error: null, lastError: null,
};
const next: LocalServiceSnapshot = { ...ready, instanceId: "B", generation: 2, revision: 4 };
const check = vi.mocked(checkHealth);
const state = useConnectionStore.getState;
let publish!: (snapshot: LocalServiceSnapshot) => void;
let stop: () => void;

beforeEach(() => {
  vi.useFakeTimers();
  vi.resetAllMocks();
  useConnectionStore.setState(useConnectionStore.getInitialState(), true);
  vi.mocked(subscribeLocalService).mockImplementation((service, onSnapshot) => {
    if (service === "bridge") publish = onSnapshot;
    return vi.fn();
  });
});

afterEach(() => {
  stop();
  vi.useRealTimers();
});

it("allows one probe to await native startup and preserves a single health loop across focus events", async () => {
  let finish!: (ok: boolean) => void;
  check.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; })).mockResolvedValue(true);
  stop = startConnectionMonitor();
  publish({ ...ready, revision: 1, instanceId: null, phase: "starting" });
  publish(ready);
  window.dispatchEvent(new Event("focus"));
  await vi.advanceTimersByTimeAsync(6_000);
  expect(check).toHaveBeenCalledOnce();
  expect(state().status).toBe("unknown");
  finish(true);
  await vi.advanceTimersByTimeAsync(0);
  expect(state().status).toBe("online");
  await vi.advanceTimersByTimeAsync(3_000);
  expect(check).toHaveBeenCalledTimes(2);
  stop();
  window.dispatchEvent(new Event("focus"));
  await vi.advanceTimersByTimeAsync(6_000);
  expect(check).toHaveBeenCalledTimes(2);
});

it("ignores delayed health responses after replacement, including when stop was missed", async () => {
  let late!: (ok: boolean) => void;
  check.mockReturnValueOnce(new Promise((resolve) => { late = resolve; })).mockResolvedValueOnce(false);
  stop = startConnectionMonitor();
  publish(ready);
  publish(next);
  await vi.advanceTimersByTimeAsync(0);
  expect(state().status).toBe("offline");
  late(true);
  await vi.advanceTimersByTimeAsync(0);
  expect(state().status).toBe("offline");
  expect(state().bridge?.instanceId).toBe("B");
  check.mockResolvedValueOnce(true);
  window.dispatchEvent(new Event("online"));
  await vi.advanceTimersByTimeAsync(0);
  expect(state().status).toBe("online");
});

it("does not promote a live port to online when the supervisor has blocked that process", async () => {
  check.mockResolvedValue(true);
  stop = startConnectionMonitor();
  publish(ready);
  await vi.advanceTimersByTimeAsync(0);
  expect(state().status).toBe("online");
  publish({ ...ready, revision: 3, phase: "blocked" });
  await vi.advanceTimersByTimeAsync(3_000);
  expect(state().status).toBe("offline");
  publish(next);
  await vi.advanceTimersByTimeAsync(0);
  expect(state().status).toBe("online");
});
