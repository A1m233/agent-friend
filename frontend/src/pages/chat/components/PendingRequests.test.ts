// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
const mocks = vi.hoisted(() => ({ get: vi.fn(), listen: vi.fn(), isTauri: vi.fn(), cancel: vi.fn() }));
vi.mock("@/services/http", () => ({
  http: { get: mocks.get },
  friendlyErrorMessage: String,
}));
vi.mock("@tauri-apps/api/event", () => ({ listen: mocks.listen }));
vi.mock("@/utils/tauri", () => ({ isTauri: mocks.isTauri }));
vi.mock("@/services/api/runs", () => ({ runsApi: { cancel: mocks.cancel } }));
vi.mock("@/pages/scheduled-tasks/navigation", () => ({
  openScheduledTask: vi.fn(),
}));
import { PendingRequests } from "./PendingRequests";

beforeEach(() => {
  vi.clearAllMocks();
  mocks.isTauri.mockReturnValue(false);
  mocks.listen.mockResolvedValue(vi.fn());
});
afterEach(() => { vi.restoreAllMocks(); vi.useRealTimers(); });

function scheduled(run_id: string) {
  return { run_id, status: "queued", input_accepted: false,
    input: { text: run_id, source: { kind: "scheduled_task", task_id: "t", task_name: "task" } } };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

async function mount() {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(async () => root.render(createElement(PendingRequests, { sessionId: "s" })));
  return { container, stop: async () => {
    await act(async () => root.unmount()); container.remove();
  } };
}

it("does not show another session's waiting requests while the next snapshot is loading", async () => {
  mocks.get
    .mockResolvedValueOnce({
      requests: [
        {
          run_id: "old-run",
          status: "queued",
          input_accepted: false,
          input: { text: "Old session input", source: { kind: "scheduled_task", task_id: "t", task_name: "Task" } },
        },
      ],
    })
    .mockImplementation(() => new Promise(() => {}));
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => {
      root.render(createElement(PendingRequests, { sessionId: "old" }));
    });
    expect(container.textContent).toContain("Old session input");
    await act(async () => {
      root.render(createElement(PendingRequests, { sessionId: "new" }));
    });
    expect(container.textContent).not.toContain("Old session input");
    expect(container.querySelector("button")).toBeNull();
  } finally {
    await act(async () => {
      root.unmount();
    });
    container.remove();
  }
});

it("removes a request as soon as execution starts, even before input acceptance", async () => {
  vi.useFakeTimers();
  const request = (run_id: string, status: string, input_accepted = false) => ({
    run_id, status, input_accepted, input: { text: run_id, source: { kind: "scheduled_task", task_id: "t", task_name: "Task" } },
  });
  let requests = [
    request("first-waiting", "queued"),
    request("second-waiting", "queued"),
    request("already-preparing", "running"),
    request("finished", "terminal"),
    { ...request("manual-followup", "queued"), input: { text: "真人插话", source: { kind: "desktop", task_id: "", task_name: "" } } },
  ];
  mocks.get.mockReset().mockImplementation(async () => ({ requests }));
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => root.render(createElement(PendingRequests, { sessionId: "session" })));
    expect(container.textContent).toContain("待发送 · 2");
    expect(container.textContent).toContain("first-waiting");
    expect(container.textContent).not.toContain("already-preparing");
    expect(container.textContent).not.toContain("finished");
    expect(container.textContent).not.toContain("真人插话");

    requests = [request("first-waiting", "running"), request("second-waiting", "queued")];
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(container.textContent).toContain("待发送 · 1");
    expect(container.textContent).not.toContain("first-waiting");
    expect(container.textContent).toContain("second-waiting");

    requests = [request("first-waiting", "terminal", true), request("second-waiting", "running")];
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(container.querySelector('[aria-label="待发送请求"]')).toBeNull();
  } finally {
    await act(async () => root.unmount());
    container.remove();
    vi.useRealTimers();
  }
});

it("sleeps with an empty filtered queue, reads only this session on push, and catches up after reconnect", async () => {
  vi.useFakeTimers();
  mocks.isTauri.mockReturnValue(true);
  const empty = { requests: [], pendingScheduled: true };
  mocks.get.mockReset().mockResolvedValue(empty);
  const { container, stop } = await mount();
  try {
    const callbacks = new Map(mocks.listen.mock.calls.map(([key, cb]) => [key, cb]));
    expect(mocks.get).toHaveBeenLastCalledWith("/v1/sessions/s/requests?pendingScheduled=true");
    const initial = mocks.get.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(29_000));
    await act(async () => callbacks.get("session://run-changed")!({ payload: { session_id: "other" } }));
    expect(mocks.get).toHaveBeenCalledTimes(initial);
    const stale = deferred<typeof empty>();
    mocks.get.mockReturnValueOnce(stale.promise).mockResolvedValueOnce({
      requests: [scheduled("missed")], pendingScheduled: true,
    });
    await act(async () => callbacks.get("session://run-changed")!({ payload: { session_id: "s" } }));
    await act(async () => {
      callbacks.get("session://push-reconnected")!({ payload: null });
      callbacks.get("session://run-changed")!({ payload: { session_id: "s" } });
    });
    expect(mocks.get).toHaveBeenCalledTimes(initial + 1);
    await act(async () => stale.resolve(empty));
    expect(mocks.get).toHaveBeenCalledTimes(initial + 2);
    expect(container.textContent).toContain("missed");
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(container.querySelector("button")).toBeNull();
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(mocks.get).toHaveBeenCalledTimes(initial + 4);
  } finally { await stop(); }
});

it.each(["legacy", "unsubscribed"])("keeps the visible one-second fallback for %s and sleeps while hidden", async (mode) => {
  vi.useFakeTimers();
  mocks.isTauri.mockReturnValue(true);
  if (mode === "unsubscribed") mocks.listen.mockRejectedValueOnce(new Error("offline"));
  mocks.get.mockReset().mockResolvedValue({ requests: [], pendingScheduled: mode === "legacy" ? undefined : true });
  let visible: DocumentVisibilityState = "visible";
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visible);
  const { container, stop } = await mount();
  try {
    const before = mocks.get.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(mocks.get).toHaveBeenCalledTimes(before + 1);
    visible = "hidden";
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    await act(async () => vi.advanceTimersByTimeAsync(31_000));
    expect(mocks.get).toHaveBeenCalledTimes(before + 1);
    visible = "visible";
    mocks.get.mockResolvedValueOnce({ requests: [scheduled("restored")] });
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(container.textContent).toContain("restored");
  } finally { await stop(); }
});

it("keeps cancellation scoped to the session and prevents an earlier poll from restoring the row", async () => {
  vi.useFakeTimers();
  const row = scheduled("cancel-me");
  const pending = deferred<{ requests: typeof row[] }>();
  const latest = deferred<{ requests: typeof row[] }>();
  mocks.get.mockReset().mockResolvedValueOnce({requests: [row]})
    .mockReturnValueOnce(pending.promise).mockReturnValueOnce(latest.promise);
  mocks.cancel.mockResolvedValue({ result: "accepted" });
  const { container, stop } = await mount();
  try {
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    const cancel = Array.from(container.querySelectorAll("button")).find((b) => b.textContent === "取消")!;
    await act(async () => { cancel.click(); cancel.click(); });
    expect(mocks.cancel).toHaveBeenCalledExactlyOnceWith("s", row.run_id);
    expect(container.textContent).not.toContain(row.run_id);
    await act(async () => pending.resolve({requests: [row]}));
    expect(container.textContent).not.toContain(row.run_id);
    expect(mocks.get).toHaveBeenCalledTimes(3);
    await act(async () => latest.resolve({requests: []}));
  } finally { await stop(); }
});

it("rechecks a finalizing request without claiming cancellation or submitting again", async () => {
  vi.useFakeTimers();
  const row = scheduled("finishing");
  const successor = scheduled("successor");
  mocks.get.mockReset().mockResolvedValue({ requests: [row, successor] });
  mocks.cancel.mockRejectedValueOnce({ code: "run_finalizing", status: 409, friendly: "正在收尾" });
  const { container, stop } = await mount();
  const buttons = () => [...container.querySelectorAll("button")].filter((button) => button.textContent === "取消");
  try {
    await act(async () => buttons()[0].click());
    expect(mocks.get).toHaveBeenCalledTimes(2);
    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(buttons().map((button) => button.disabled)).toEqual([true, false]);
    await act(async () => buttons()[0].click());
    expect(mocks.cancel).toHaveBeenCalledExactlyOnceWith("s", row.run_id);
    mocks.get.mockResolvedValueOnce({ requests: [successor] });
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(container.textContent).not.toContain(row.run_id);
    expect(buttons()).toHaveLength(1);
    expect(buttons()[0].disabled).toBe(false);
  } finally { await stop(); }
});
