import { describe, expect, it, vi } from "vitest";
import type { CancelRunResponse, RunSnapshot } from "@/types/run";
import { createRunCancellation } from "./runCancellation";

const run = (version = 1, runtimeId: string | null = "runtime-a"): RunSnapshot => ({
  run_id: "run-a", session_id: "session-a", runtime_instance_id: runtimeId,
  status: "running", outcome: null, reason_code: "", channel: "text", origin: "ag_ui",
  control_scope: "desktop_text", created_at: "2026-09-06T00:00:00Z", started_at: null,
  finished_at: null, version, input_accepted: false,
});
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((yes) => { resolve = yes; });
  return { promise, resolve };
}
function setup(storage?: () => Storage | undefined) {
  const cancel = vi.fn<(...args: [string, string, string?]) => Promise<CancelRunResponse>>();
  const lookup = vi.fn<(runId: string) => Promise<RunSnapshot>>();
  const snapshot = vi.fn(); const accepted = vi.fn(); const changed = vi.fn();
  const coordinator = createRunCancellation({ cancel, lookup, snapshot, accepted, changed, storage: storage ?? (() => undefined) });
  return { coordinator, cancel, lookup, snapshot, accepted, changed };
}

function windowStorage() {
  const values = new Map<string, string>();
  const storage: Storage = {
    get length() { return values.size; },
    key: (index) => [...values.keys()][index] ?? null,
    clear: () => values.clear(),
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, value); },
    removeItem: (key) => { values.delete(key); },
  };
  return { values, storage };
}

describe("run cancellation intent", () => {
  it("merges an existing terminal result without accepting a stop or aborting the stream", async () => {
    const { coordinator, cancel, snapshot, accepted, changed } = setup();
    const terminal = { ...run(3), status: "terminal", outcome: "completed" } as const;
    cancel.mockResolvedValueOnce({ result: "already_terminal", run: terminal });
    await expect(coordinator.request(run())).resolves.toBe("already-terminal");
    expect(snapshot).toHaveBeenCalledExactlyOnceWith(terminal);
    expect(accepted).not.toHaveBeenCalled();
    expect(changed).not.toHaveBeenCalledWith({ "run-a": "accepted" });
    expect(coordinator.has("run-a")).toBe(false);
  });

  it("switches to read-only confirmation even when a retry was queued before the 409", async () => {
    const { coordinator, cancel, lookup, snapshot, accepted, changed } = setup();
    cancel.mockRejectedValueOnce({ status: 409, code: "run_finalizing", friendly: "正在收尾" });
    lookup.mockResolvedValueOnce(run(3));
    const pending = coordinator.request(run());
    coordinator.observe(run(2));
    await expect(pending).resolves.toBe("finalizing");
    expect(changed).toHaveBeenLastCalledWith({ "run-a": "finalizing" });
    expect(lookup).toHaveBeenCalledExactlyOnceWith("run-a");
    expect(snapshot).toHaveBeenCalledExactlyOnceWith(run(3));
    coordinator.observe(run(4));
    await coordinator.retry();
    await coordinator.request(run(4));
    expect(cancel).toHaveBeenCalledOnce();
    expect(accepted).not.toHaveBeenCalled();
    coordinator.observe({ ...run(5), status: "terminal", outcome: "completed" });
    expect(coordinator.has("run-a")).toBe(false);
  });

  it("reloads a finalizing run as read-only after a failed lookup", async () => {
    const { storage } = windowStorage();
    const first = setup(() => storage);
    first.cancel.mockRejectedValueOnce({ status: 409, code: "run_finalizing" });
    first.lookup.mockRejectedValueOnce({ code: "network" });
    await first.coordinator.request(run());
    const second = setup(() => storage);
    second.coordinator.restore();
    second.coordinator.observe(run(4));
    await second.coordinator.retry();
    expect(second.changed).toHaveBeenLastCalledWith({ "run-a": "finalizing" });
    expect(second.cancel).not.toHaveBeenCalled();
    second.coordinator.observe({ ...run(5), status: "terminal" });
    expect(storage.length).toBe(0);
  });

  it.each([{ run_id: "successor" }, { session_id: "other" }, { runtime_instance_id: "runtime-b" }])(
    "rejects a mismatched finalization read %o", async (overrides) => {
      const { coordinator, cancel, lookup, snapshot, accepted } = setup();
      cancel.mockRejectedValueOnce({ status: 409, code: "run_finalizing" });
      lookup.mockResolvedValueOnce({ ...run(3), status: "terminal", ...overrides });
      await coordinator.request(run());
      expect(snapshot).not.toHaveBeenCalled();
      expect(accepted).not.toHaveBeenCalled();
      expect(coordinator.has("run-a")).toBe(true);
    },
  );

  it("retains the accepted-stop behavior for an already requested cancellation", async () => {
    const { coordinator, cancel, accepted } = setup();
    cancel.mockResolvedValueOnce({ result: "already_requested", run: run(2) });
    await expect(coordinator.request(run())).resolves.toBe("accepted");
    expect(accepted).toHaveBeenCalledExactlyOnceWith("session-a", "run-a");
  });

  it("does not publish stale terminal evidence or re-enable stopping after a newer push", async () => {
    const { coordinator, cancel, lookup, snapshot } = setup();
    const read = deferred<RunSnapshot>();
    cancel.mockRejectedValueOnce({ status: 409, code: "run_finalizing" });
    lookup.mockReturnValueOnce(read.promise);
    const pending = coordinator.request(run(3));
    await Promise.resolve();
    coordinator.observe(run(5));
    read.resolve({ ...run(4), status: "terminal", outcome: "cancelled" });
    await pending;
    expect(snapshot).not.toHaveBeenCalled();
    expect(coordinator.has("run-a")).toBe(true);
    await coordinator.retry();
    expect(cancel).toHaveBeenCalledOnce();
  });

  it("records failed attempts, retries and terminal confirmation without logging response content", async () => {
    const log = vi.spyOn(console, "info").mockImplementation(() => {});
    try {
      const { coordinator, cancel } = setup();
      cancel.mockRejectedValueOnce({ code: "network", message: "private error" })
        .mockResolvedValueOnce({ result: "accepted", run: run(2) });
      await coordinator.request(run());
      expect(log).toHaveBeenCalledWith("[run-stop]", expect.objectContaining({ event: "request_finished", reason: "network", runId: "run-a" }));
      await coordinator.retry();
      expect(log).toHaveBeenCalledWith("[run-stop]", expect.objectContaining({ event: "request_finished", result: "accepted", status: "running" }));
      expect(log.mock.calls.filter(([, fields]) => fields.event === "terminal")).toHaveLength(0);
      coordinator.observe({ ...run(3), status: "terminal", outcome: "cancelled" });
      expect(log).toHaveBeenLastCalledWith("[run-stop]", expect.objectContaining({ event: "terminal", result: "cancelled" }));
      expect(JSON.stringify(log.mock.calls)).not.toContain("private error");
    } finally { log.mockRestore(); }
  });

  it("still cancels and deduplicates when the diagnostic sink throws", async () => {
    const log = vi.spyOn(console, "info").mockImplementation(() => { throw new Error("sink failure"); });
    try {
      const gate = deferred<CancelRunResponse>();
      const { coordinator, cancel, accepted } = setup();
      cancel.mockReturnValue(gate.promise);
      const first = coordinator.request(run());
      const second = coordinator.request(run());
      expect(cancel).toHaveBeenCalledTimes(1);
      gate.resolve({ result: "accepted", run: run(2) });
      await expect(first).resolves.toBe("accepted");
      await expect(second).resolves.toBe("accepted");
      expect(accepted).toHaveBeenCalledOnce();
    } finally { log.mockRestore(); }
  });

  it("retains pre-registration 404 and retries once when registration is observed", async () => {
    const { coordinator, cancel, changed } = setup();
    cancel.mockRejectedValueOnce({ code: "run_not_found" })
      .mockResolvedValueOnce({ result: "accepted", run: run(2) });
    await expect(coordinator.request(run(0, null))).resolves.toBe("pending");
    expect(changed).toHaveBeenLastCalledWith({ "run-a": "requesting" });
    coordinator.observe(run(1));
    await coordinator.retry();
    expect(cancel).toHaveBeenCalledTimes(2);
    expect(cancel).toHaveBeenLastCalledWith("session-a", "run-a", "runtime-a");
    expect(changed).toHaveBeenLastCalledWith({ "run-a": "accepted" });
  });

  it("remembers a registration arriving during a failed cancellation flight without polling", async () => {
    const gate = deferred<CancelRunResponse>();
    const { coordinator, cancel } = setup();
    cancel.mockReturnValueOnce(gate.promise).mockRejectedValue({ code: "network" });
    const pending = coordinator.request(run(0, null));
    coordinator.observe(run(1));
    // A wrong response also leaves intent pending; the registration supplies one retry.
    gate.resolve({ result: "accepted", run: { ...run(1), session_id: "wrong" } });
    await pending;
    await Promise.resolve();
    expect(cancel).toHaveBeenCalledTimes(2);
    await Promise.resolve();
    expect(cancel).toHaveBeenCalledTimes(2);
  });

  it("terminal and runtime changes fence late cancellation responses", async () => {
    const gate = deferred<CancelRunResponse>();
    const { coordinator, cancel, snapshot, accepted, changed } = setup();
    cancel.mockReturnValueOnce(gate.promise);
    const pending = coordinator.request(run());
    coordinator.setRuntime("runtime-b");
    gate.resolve({ result: "accepted", run: run(2) });
    await pending;
    expect(snapshot).not.toHaveBeenCalled(); expect(accepted).not.toHaveBeenCalled();
    expect(changed).toHaveBeenLastCalledWith({});
  });

  it("does not apply an unrelated session response or clear intent on a network failure", async () => {
    const { coordinator, cancel, snapshot } = setup();
    cancel.mockResolvedValueOnce({ result: "accepted", run: { ...run(), session_id: "other" } })
      .mockRejectedValueOnce({ code: "network" });
    await coordinator.request(run()); await coordinator.retry();
    expect(coordinator.has("run-a")).toBe(true);
    expect(snapshot).not.toHaveBeenCalled();
    coordinator.observe({ ...run(3), status: "terminal", outcome: "cancelled" });
    expect(coordinator.has("run-a")).toBe(false);
  });

  it("restores only minimal window-scoped identity and cancellation phase", async () => {
    const { values, storage } = windowStorage();
    const first = setup(() => storage);
    first.cancel.mockRejectedValueOnce({ code: "network" });
    await first.coordinator.request(run());
    const serialized = [...values.values()][0];
    expect(JSON.parse(serialized)).toEqual([{
      runId: "run-a", sessionId: "session-a", runtimeId: "runtime-a", phase: "requesting",
    }]);
    const second = setup(() => storage);
    second.coordinator.restore();
    expect(second.coordinator.has("run-a")).toBe(true);
    expect(second.changed).toHaveBeenLastCalledWith({ "run-a": "requesting" });
    second.coordinator.setRuntime("runtime-b");
    expect(values.size).toBe(0);
  });

  it("does not retry a stored stop after the new window already knows another instance", async () => {
    const { storage } = windowStorage();
    const first = setup(() => storage);
    first.cancel.mockRejectedValueOnce(new Error("offline"));
    await first.coordinator.request(run());
    const second = setup(() => storage);
    second.coordinator.setRuntime("runtime-b");
    second.coordinator.restore();
    await second.coordinator.retry();
    expect(second.cancel).not.toHaveBeenCalled();
    expect(second.coordinator.has("run-a")).toBe(false);
  });
});
