import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AgentNotification,
  NotificationPresentationReceipt,
  PreparedNotification,
} from "@/types/notification";

const mocks = vi.hoisted(() => ({
  snapshot: vi.fn(),
  prepare: vi.fn(),
  presented: vi.fn(),
  dismiss: vi.fn(),
  invoke: vi.fn(),
  listen: vi.fn(),
  subscribe: vi.fn(),
  readService: vi.fn(),
  forRuntime: vi.fn(),
  isTauri: vi.fn(() => true),
}));

vi.mock("@/services/api/notifications", () => ({ notificationsApi: mocks }));
vi.mock("@/services/runtime", () => ({
  subscribeLocalService: mocks.subscribe,
  getLocalServiceSnapshot: mocks.readService,
}));
vi.mock("@tauri-apps/api/core", () => ({ invoke: mocks.invoke }));
vi.mock("@tauri-apps/api/event", () => ({ listen: mocks.listen }));
vi.mock("@/utils/tauri", () => ({ isTauri: mocks.isTauri }));

import {
  dismissNotification,
  getNotificationRecord,
  prepareNotification,
  recordNotificationPresented,
  refreshNotifications,
  resetNotificationsForTests,
  selectBubbleNotifications,
  startNotificationSubscriber,
  useNotificationStore,
} from "./notifications";

type Changes = Omit<Partial<AgentNotification>, "delivery"> & {
  delivery?: Partial<AgentNotification["delivery"]>;
};

function notification(id = "n1", changes: Changes = {}): AgentNotification {
  const { delivery, ...other } = changes;
  return {
    notificationId: id,
    eventKey: `reply_ready:${id}`,
    kind: "reply_ready",
    sessionId: "s1",
    runId: "r1",
    approvalId: null,
    occurrenceId: null,
    title: "整理照片",
    text: "照片整理好了，回来看看吧。",
    generationStatus: "ready",
    textSource: "generated",
    version: 1,
    createdAt: "2026-09-06T07:20:00Z",
    expiresAt: null,
    navigation: { sessionId: "s1" },
    ...other,
    delivery: {
      channel: "pet",
      status: "pending",
      attempt: 0,
      presentedAt: null,
      presentedText: null,
      truncated: false,
      dismissedAt: null,
      ...delivery,
    },
  };
}

function prepared(item: AgentNotification, attempt = 1): PreparedNotification {
  return {
    notification: { ...item, version: item.version + 1,
      delivery: { ...item.delivery, status: "prepared", attempt } },
    attempt,
    text: item.text,
    channel: "pet",
    navigation: item.navigation,
  };
}

function receipt(item: AgentNotification, playSound = true): NotificationPresentationReceipt {
  return { notification: { ...item, version: item.version + 1,
    delivery: { ...item.delivery, status: "presented", presentedAt: "2026-09-06T07:20:02Z" } }, playSound };
}

function dismissed(item: AgentNotification): AgentNotification {
  return { ...item, version: item.version + 1,
    delivery: { ...item.delivery, status: "dismissed", dismissedAt: "2026-09-06T07:21:00Z" } };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

function ready(...items: AgentNotification[]): void {
  useNotificationStore.getState().merge(items);
  useNotificationStore.setState({ ready: true });
}

beforeEach(() => {
  resetNotificationsForTests();
  vi.clearAllMocks();
  mocks.snapshot.mockResolvedValue({ notifications: [] });
  mocks.forRuntime.mockReturnValue(mocks);
  mocks.subscribe.mockImplementation((_, notify) => {
    notify({ phase: "ready", instanceId: "A" });
    return vi.fn();
  });
  mocks.readService.mockResolvedValue({ phase: "ready", instanceId: "A" });
  mocks.invoke.mockResolvedValue(undefined);
  mocks.listen.mockResolvedValue(vi.fn());
  mocks.isTauri.mockReturnValue(true);
});

afterEach(() => {
  resetNotificationsForTests();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("notification versions and visible queue", () => {
  it.each([10, 5000])("updates the live queue without revisiting %i closed records", (count) => {
    let visits = 0;
    const history = Array.from({ length: count }, (_, i) => {
      const closed = dismissed(notification(`closed-${i}`));
      return new Proxy(closed, { get(target, key, receiver) {
        visits++;
        return Reflect.get(target, key, receiver);
      } });
    });
    const active = notification("live");
    const merge = useNotificationStore.getState().merge;
    merge([...history, active]);
    const before = useNotificationStore.getState().bubbleCandidates;
    visits = 0;
    merge([dismissed(notification("another-closed"))]);
    expect(useNotificationStore.getState().bubbleCandidates).toBe(before);
    const approval = notification("approval", { kind: "needs_action" });
    merge([approval, { ...active, version: 2, text: "new" }]);
    const next = useNotificationStore.getState().bubbleCandidates;
    expect(selectBubbleNotifications(next).map((item) => item.notificationId)).toEqual(["approval", "live"]);
    expect(selectBubbleNotifications(next, new Set(["approval"]))[0].text).toBe("new");
    expect(before).toEqual([active]);
    expect(visits).toBe(0);
    // A newer terminal revision remains authoritative even though the row left the view.
    merge([notification("closed-0")]);
    expect(getNotificationRecord("closed-0")).toBe(history[0]);
    expect(useNotificationStore.getState().bubbleCandidates).toBe(next);
    expect(useNotificationStore.getState().unsettledCount).toBe(2);
  });

  it("keeps newer terminal state when snapshots and push events arrive out of order", () => {
    const newest = notification("n1", { version: 4, delivery: { status: "dismissed" } });
    const store = useNotificationStore.getState();
    store.merge([newest]);
    store.merge([notification("n1", { version: 2 }), notification("n1", { version: 4, text: "旧文案" })]);
    store.merge([notification("bad", { version: Number.NaN })]);
    expect(getNotificationRecord("n1")).toEqual(newest);
    expect(getNotificationRecord("bad")).toBeUndefined();
    expect(selectBubbleNotifications(useNotificationStore.getState().bubbleCandidates)).toEqual([]);
  });

  it("prioritizes actionable ready notifications and leaves overflow outside the stack", () => {
    const items = [
      notification("reply"), notification("todo", { kind: "todo_due" }),
      notification("failed", { kind: "run_failed" }), notification("approval", { kind: "needs_action" }),
      notification("ambient", { kind: "ambient" }),
      notification("generating", { generationStatus: "generating" }),
      notification("expired", { generationStatus: "expired" }),
      notification("invalidated", { delivery: { status: "invalidated" } }),
    ];
    ready(...items);
    expect(selectBubbleNotifications(useNotificationStore.getState().bubbleCandidates)
      .map((item) => item.notificationId)).toEqual(["approval", "failed", "todo", "reply"]);
  });

  it("does not prepare or acknowledge before a snapshot establishes readiness", async () => {
    useNotificationStore.getState().merge([notification()]);
    await prepareNotification("n1");
    await recordNotificationPresented("n1", "文本", false);
    expect(mocks.prepare).not.toHaveBeenCalled();
    expect(mocks.presented).not.toHaveBeenCalled();
  });

  it("does not prepare or acknowledge the queued fifth notification", async () => {
    ready(...[1, 2, 3, 4, 5].map((number) => notification(`n${number}`)));
    mocks.prepare.mockImplementation(async (id: string) => prepared(getNotificationRecord(id)!));
    for (const item of selectBubbleNotifications(useNotificationStore.getState().bubbleCandidates)) {
      await prepareNotification(item.notificationId);
    }
    await recordNotificationPresented("n5", "排队文本", false);
    expect(mocks.prepare.mock.calls.map(([id]) => id)).toEqual(["n1", "n2", "n3", "n4"]);
    expect(mocks.presented).not.toHaveBeenCalled();
    expect(mocks.invoke).not.toHaveBeenCalled();
  });
});

describe("notification presentation ownership", () => {
  it("coalesces concurrent prepare requests and freezes the returned attempt", async () => {
    const item = notification();
    ready(item);
    const pending = deferred<PreparedNotification>();
    mocks.prepare.mockReturnValue(pending.promise);
    const first = prepareNotification("n1");
    await prepareNotification("n1");
    expect(mocks.prepare).toHaveBeenCalledTimes(1);
    expect(mocks.prepare).toHaveBeenCalledWith("n1", 1, expect.any(String));
    pending.resolve(prepared(item, 3));
    await first;
    await prepareNotification("n1");
    expect(mocks.prepare).toHaveBeenCalledTimes(1);
    expect(useNotificationStore.getState().ownedAttempts.n1).toBe(3);
  });

  it("does not acknowledge a recycled DOM row for another Bridge or presentation attempt", async () => {
    const item = notification();
    ready(item);
    const claimed = prepared(item, 4);
    mocks.prepare.mockResolvedValueOnce(claimed);
    await prepareNotification(item.notificationId);
    const generation = useNotificationStore.getState().deliveryGeneration;
    await recordNotificationPresented("n1", item.text, false, { generation: generation - 1, attempt: 4 });
    await recordNotificationPresented("n1", item.text, false, { generation, attempt: 3 });
    expect(mocks.presented).not.toHaveBeenCalled();
    mocks.presented.mockResolvedValueOnce(receipt(claimed.notification));
    await recordNotificationPresented("n1", item.text, false, { generation, attempt: 4 });
    expect(mocks.presented).toHaveBeenCalledExactlyOnceWith("n1", 4, item.text, false);
  });

  it("reclaims an old window's prepared item before sending its presentation receipt", async () => {
    const previous = notification("n1", { version: 5, delivery: { status: "prepared", attempt: 4 } });
    ready(previous);
    await recordNotificationPresented("n1", previous.text, false);
    expect(mocks.presented).not.toHaveBeenCalled();
    const claimed = prepared(previous, 5);
    mocks.prepare.mockResolvedValue(claimed);
    await prepareNotification("n1");
    mocks.presented.mockResolvedValue(receipt(claimed.notification, false));
    await recordNotificationPresented("n1", previous.text, false);
    expect(mocks.prepare).toHaveBeenCalledWith("n1", 5, expect.any(String));
    expect(mocks.presented).toHaveBeenCalledWith("n1", 5, previous.text, false);
    expect(mocks.invoke).not.toHaveBeenCalled();
  });

  it("records displayed text without sound even for a legacy sound-qualified receipt", async () => {
    const item = notification();
    ready(item);
    const claimed = prepared(item);
    mocks.prepare.mockResolvedValue(claimed);
    await prepareNotification("n1");
    const pending = deferred<NotificationPresentationReceipt>();
    mocks.presented.mockReturnValue(pending.promise);
    const first = recordNotificationPresented("n1", "照片整理…", true);
    await recordNotificationPresented("n1", "照片整理…", true);
    expect(mocks.presented).toHaveBeenCalledTimes(1);
    expect(mocks.presented).toHaveBeenCalledWith("n1", 1, "照片整理…", true);
    expect(mocks.invoke).not.toHaveBeenCalled();
    pending.resolve(receipt(claimed.notification));
    await first;
    await recordNotificationPresented("n1", item.text, false);
    expect(mocks.invoke).not.toHaveBeenCalled();
    expect(mocks.presented).toHaveBeenCalledTimes(1);
  });

  it("never invokes native audio from repeated presentation receipts", async () => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    const item = notification();
    ready(item);
    const claimed = prepared(item);
    mocks.prepare.mockResolvedValue(claimed);
    await prepareNotification("n1");
    mocks.presented.mockResolvedValue(receipt(claimed.notification));
    await recordNotificationPresented("n1", item.text, false);
    await recordNotificationPresented("n1", item.text, false);
    expect(mocks.invoke).not.toHaveBeenCalled();
    expect(getNotificationRecord("n1")!.delivery.status).toBe("presented");
  });

  it("dismisses once and ignores older snapshots that would reopen the notification", async () => {
    const item = notification("n1", { version: 3, delivery: { status: "presented", attempt: 1 } });
    ready(item);
    const dismissed = notification("n1", { version: 4, delivery: { status: "dismissed", attempt: 1 } });
    const pending = deferred<{ notification: AgentNotification }>();
    mocks.dismiss.mockReturnValue(pending.promise);
    const first = dismissNotification("n1");
    await dismissNotification("n1");
    pending.resolve({ notification: dismissed });
    await first;
    useNotificationStore.getState().merge([item]);
    expect(mocks.dismiss).toHaveBeenCalledExactlyOnceWith("n1", 3);
    expect(selectBubbleNotifications(useNotificationStore.getState().bubbleCandidates)).toEqual([]);
  });

  it("discards a presentation response from a previous subscriber lifetime", async () => {
    const item = notification();
    ready(item);
    const claimed = prepared(item);
    mocks.prepare.mockResolvedValue(claimed);
    await prepareNotification("n1");
    const pending = deferred<NotificationPresentationReceipt>();
    mocks.presented.mockReturnValue(pending.promise);
    const operation = recordNotificationPresented("n1", item.text, false);
    resetNotificationsForTests();
    pending.resolve(receipt(claimed.notification));
    await operation;
    expect(getNotificationRecord("n1")).toBeUndefined();
    expect(useNotificationStore.getState().bubbleCandidates).toEqual([]);
    expect(mocks.invoke).not.toHaveBeenCalled();
  });

  it("does not sound a stale presentation receipt after a newer dismissal was received", async () => {
    const item = notification();
    ready(item);
    const claimed = prepared(item);
    mocks.prepare.mockResolvedValue(claimed);
    await prepareNotification("n1");
    const pending = deferred<NotificationPresentationReceipt>();
    mocks.presented.mockReturnValue(pending.promise);
    const operation = recordNotificationPresented("n1", item.text, false);
    useNotificationStore.getState().merge([
      notification("n1", { version: 4, delivery: { status: "dismissed", attempt: 1 } }),
    ]);
    pending.resolve(receipt(claimed.notification));
    await operation;
    expect(getNotificationRecord("n1")!.delivery.status).toBe("dismissed");
    expect(mocks.invoke).not.toHaveBeenCalled();
  });

  it("does not sound when snapshot readiness was lost while a receipt was in flight", async () => {
    const item = notification();
    ready(item);
    const claimed = prepared(item);
    mocks.prepare.mockResolvedValue(claimed);
    await prepareNotification("n1");
    const pending = deferred<NotificationPresentationReceipt>();
    mocks.presented.mockReturnValue(pending.promise);
    const operation = recordNotificationPresented("n1", item.text, false);
    useNotificationStore.setState({ ready: false });
    pending.resolve(receipt(claimed.notification));
    await operation;
    expect(mocks.invoke).not.toHaveBeenCalled();
  });

  it("does not sound a presented response while the user's close request is still in flight", async () => {
    const item = notification();
    ready(item);
    const claimed = prepared(item);
    mocks.prepare.mockResolvedValue(claimed);
    await prepareNotification("n1");
    const presenting = deferred<NotificationPresentationReceipt>();
    const closing = deferred<{ notification: AgentNotification }>();
    mocks.presented.mockReturnValue(presenting.promise);
    mocks.dismiss.mockReturnValue(closing.promise);
    const presentOperation = recordNotificationPresented("n1", item.text, false);
    const closeOperation = dismissNotification("n1");
    presenting.resolve(receipt(claimed.notification, true));
    await presentOperation;
    expect(mocks.invoke).not.toHaveBeenCalled();
    closing.resolve({ notification: notification("n1", {
      version: 4, delivery: { status: "dismissed", attempt: 1 },
    }) });
    await closeOperation;
    expect(getNotificationRecord("n1")!.delivery.status).toBe("dismissed");
    expect(mocks.invoke).not.toHaveBeenCalled();
  });

  it("retries close against the newer presented version after its original version conflicts", async () => {
    vi.spyOn(console, "debug").mockImplementation(() => {});
    const waiting = notification("n1", { version: 2, delivery: { status: "prepared", attempt: 1 } });
    const presented = receipt(waiting, false).notification;
    const dismissed = notification("n1", { version: 4, delivery: { status: "dismissed", attempt: 1 } });
    ready(waiting);
    mocks.dismiss.mockRejectedValueOnce(new Error("409: notification version advanced"))
      .mockResolvedValueOnce({ notification: dismissed });
    mocks.snapshot.mockResolvedValue({ notifications: [presented] });
    await dismissNotification("n1");
    expect(mocks.dismiss.mock.calls).toEqual([["n1", 2], ["n1", 3]]);
    expect(mocks.snapshot).toHaveBeenCalledTimes(1);
    expect(getNotificationRecord("n1")).toEqual(dismissed);
    expect(selectBubbleNotifications(useNotificationStore.getState().bubbleCandidates)).toEqual([]);
    expect(mocks.invoke).not.toHaveBeenCalled();
  });
});

describe("notifications that replace a closed row", () => {
  beforeEach(() => {
    mocks.prepare.mockImplementation(async (id: string) => prepared(getNotificationRecord(id)!));
    mocks.presented.mockImplementation(async (id: string) => receipt(getNotificationRecord(id)!, true));
    mocks.dismiss.mockImplementation(async (id: string) => ({
      notification: dismissed(getNotificationRecord(id)!),
    }));
  });

  it("acknowledges every presented row without playing audio", async () => {
    ready(...["A", "B", "C", "D", "E"].map((id) => notification(id)));
    for (const id of ["A", "B", "C", "D"]) await prepareNotification(id);

    await dismissNotification("A");
    expect(mocks.dismiss).toHaveBeenCalledExactlyOnceWith("A", 2);
    await prepareNotification("E");
    for (const id of ["B", "C", "D", "E"]) {
      await recordNotificationPresented(id, `实际显示 ${id}`, false);
    }

    expect(mocks.presented.mock.calls).toEqual(["B", "C", "D", "E"]
      .map((id) => [id, 1, `实际显示 ${id}`, false]));
    expect(mocks.invoke).not.toHaveBeenCalled();
    for (const id of ["B", "C", "D", "E"]) {
      expect(getNotificationRecord(id)!.delivery.status).toBe("presented");
    }
  });

  it("keeps concurrent closes and incoming notifications independent of audio", async () => {
    ready(...["A", "B", "C", "D", "E", "F"].map((id) => notification(id)));
    const closingA = deferred<{ notification: AgentNotification }>();
    const closingB = deferred<{ notification: AgentNotification }>();
    mocks.dismiss.mockReturnValueOnce(closingA.promise).mockReturnValueOnce(closingB.promise);

    const first = dismissNotification("A");
    const second = dismissNotification("B");
    expect(mocks.dismiss.mock.calls).toEqual([["A", 1], ["B", 1]]);
    useNotificationStore.getState().merge([notification("Z", { kind: "needs_action" })]);
    closingB.resolve({ notification: dismissed(getNotificationRecord("B")!) });
    await second;
    closingA.resolve({ notification: dismissed(getNotificationRecord("A")!) });
    await first;

    for (const id of ["E", "F", "Z"]) {
      await prepareNotification(id);
      await recordNotificationPresented(id, `实际显示 ${id}`, false);
    }
    expect(mocks.presented.mock.calls.map(([id]) => id)).toEqual(["E", "F", "Z"]);
    expect(mocks.invoke).not.toHaveBeenCalled();
  });

  it("keeps delayed legacy receipts silent after close", async () => {
    ready(...["A", "B", "C", "D", "E"].map((id) => notification(id)));
    const closing = deferred<{ notification: AgentNotification }>();
    const presenting = deferred<NotificationPresentationReceipt>();
    mocks.dismiss.mockReturnValueOnce(closing.promise);
    mocks.presented.mockReturnValueOnce(presenting.promise);

    const closeOperation = dismissNotification("A");
    await prepareNotification("E");
    const claimed = getNotificationRecord("E")!;
    const presentOperation = recordNotificationPresented("E", "补位的实际显示文本…", true);
    expect(mocks.presented).toHaveBeenCalledExactlyOnceWith("E", 1, "补位的实际显示文本…", true);
    closing.resolve({ notification: dismissed(getNotificationRecord("A")!) });
    await closeOperation;
    expect(getNotificationRecord("A")!.delivery.status).toBe("dismissed");

    presenting.resolve(receipt(claimed, true));
    await presentOperation;
    expect(getNotificationRecord("E")!.delivery.status).toBe("presented");
    expect(mocks.invoke).not.toHaveBeenCalled();
  });

  it("retries the original close after a snapshot reorders the queue", async () => {
    vi.spyOn(console, "debug").mockImplementation(() => {});
    ready(...["A", "B", "C", "D", "E"].map((id) => notification(id)));
    const newerA = notification("A", { version: 2 });
    mocks.dismiss.mockRejectedValueOnce(new Error("409: notification version advanced"));
    mocks.snapshot.mockResolvedValueOnce({ notifications: [
      newerA, notification("Z", { kind: "needs_action" }),
    ] });

    await dismissNotification("A");

    expect(mocks.dismiss.mock.calls).toEqual([["A", 1], ["A", 2]]);
    expect(selectBubbleNotifications(useNotificationStore.getState().bubbleCandidates)
      .map((item) => item.notificationId)).toEqual(["Z", "B", "C", "D"]);
    for (const id of ["E", "Z", "D"]) {
      await prepareNotification(id);
      await recordNotificationPresented(id, `实际显示 ${id}`, false);
    }
    expect(mocks.presented.mock.calls.map(([id]) => id)).toEqual(["E", "Z", "D"]);
    expect(mocks.invoke).not.toHaveBeenCalled();
  });

  it("closes without a replacement sound policy", async () => {
    ready(...["A", "B", "C", "D"].map((id) => notification(id)),
      notification("E", { delivery: { status: "presented", presentedAt: "2026-09-06T07:20:02Z" } }));
    await dismissNotification("A");
    expect(mocks.dismiss).toHaveBeenCalledExactlyOnceWith("A", 1);
  });
});

describe("notification subscriber initialization", () => {
  it("removes superseded listeners and probes only the current ledger on repeated reconnects", async () => {
    vi.useFakeTimers();
    const off = vi.fn();
    const detach = vi.fn();
    mocks.listen.mockResolvedValue(off);
    mocks.subscribe.mockImplementation((_, notify) => {
      notify({ phase: "ready", instanceId: "A" });
      return detach;
    });
    mocks.snapshot.mockResolvedValue({ notifications: [], cursor: "ledger.7" });
    const first = startNotificationSubscriber();
    await vi.advanceTimersByTimeAsync(0);
    const second = startNotificationSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(0);
      first();
      expect(off).toHaveBeenCalledTimes(3);
      expect(detach).toHaveBeenCalledTimes(1);
      expect(useNotificationStore.getState().ready).toBe(true);
      const [stale, current] = mocks.listen.mock.calls.filter(([name]) => name === "notification://push-reconnected");
      stale[1]({ payload: { runtimeInstanceId: "A" } });
      mocks.subscribe.mock.calls[0][1]({ phase: "ready", instanceId: "old" });
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.snapshot).toHaveBeenCalledTimes(2);
      for (let i = 0; i < 100; i++) current[1]({ payload: { runtimeInstanceId: "A" } });
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.snapshot.mock.calls).toEqual([[undefined], [undefined], ["ledger.7"]]);
      expect(mocks.forRuntime.mock.calls).toEqual([["A"], ["A"]]);
      expect(mocks.readService).not.toHaveBeenCalled();
    } finally { second(); }
    expect(off).toHaveBeenCalledTimes(6);
    expect(detach).toHaveBeenCalledTimes(2);
    expect(vi.getTimerCount()).toBe(0);
  });

  it("holds delivery until the host confirms a ready Bridge and ignores late events from the old one", async () => {
    vi.useFakeTimers();
    mocks.subscribe.mockImplementationOnce(() => vi.fn());
    const oldSnapshot = deferred<{ notifications: AgentNotification[] }>();
    mocks.snapshot.mockReturnValueOnce(oldSnapshot.promise)
      .mockResolvedValue({ notifications: [notification("B")], cursor: "ledger.2" });
    const stop = startNotificationSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(0);
      const notify = mocks.subscribe.mock.calls[0][1];
      const events = new Map(mocks.listen.mock.calls.map(([name, callback]) => [name, callback]));
      notify({ phase: "starting", instanceId: "A" });
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.snapshot).not.toHaveBeenCalled();
      notify({ phase: "ready", instanceId: "A" });
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.snapshot).toHaveBeenCalledTimes(1);
      notify({ phase: "blocked", instanceId: "A" });
      notify({ phase: "ready", instanceId: "B" });
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.forRuntime.mock.calls).toEqual([["A"], ["B"]]);
      expect(mocks.snapshot).toHaveBeenCalledTimes(2);
      oldSnapshot.resolve({ notifications: [notification("A")] });
      const change = events.get("notification://changed")!;
      change({ payload: { runtime_instance_id: "A", notification: dismissed(notification("B")) } });
      change({ payload: { runtime_instance_id: "B", notification: notification("C") } });
      await vi.advanceTimersByTimeAsync(0);
      expect(getNotificationRecord("A")).toBeUndefined();
      expect(useNotificationStore.getState().bubbleCandidates.map((row) => row.notificationId)).toEqual(["B", "C"]);
      expect(mocks.invoke).not.toHaveBeenCalled();
    } finally { stop(); }
  });

  it("invalidates old delivery attempts and in-flight callbacks without discarding the cursor", async () => {
    vi.useFakeTimers();
    const first = deferred<PreparedNotification>();
    const second = deferred<PreparedNotification>();
    mocks.prepare.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    const item = notification();
    mocks.snapshot.mockResolvedValueOnce({ notifications: [item], cursor: "ledger.1" })
      .mockResolvedValue({ notifications: [], cursor: "ledger.1" });
    const stop = startNotificationSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(0);
      const notify = mocks.subscribe.mock.calls[0][1];
      const oldPrepare = prepareNotification("n1");
      notify({ phase: "ready", instanceId: "B" });
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.snapshot).toHaveBeenLastCalledWith("ledger.1");
      const newPrepare = prepareNotification("n1");
      first.resolve(prepared(item, 7));
      await oldPrepare;
      expect(getNotificationRecord("n1")!.version).toBe(1);
      expect(useNotificationStore.getState().ownedAttempts).toEqual({});
      // The old request's cleanup must not release the new owner's in-flight slot.
      void prepareNotification("n1");
      expect(mocks.prepare).toHaveBeenCalledTimes(2);
      const valid = prepared(item, 8);
      second.resolve(valid);
      await newPrepare;
      expect(useNotificationStore.getState().ownedAttempts.n1).toBe(8);
      const oldAck = deferred<NotificationPresentationReceipt>();
      mocks.presented.mockReturnValueOnce(oldAck.promise);
      const operation = recordNotificationPresented("n1", item.text, false);
      notify({ phase: "stopped", instanceId: null });
      oldAck.resolve(receipt(valid.notification));
      await operation;
      expect(getNotificationRecord("n1")!.delivery.status).toBe("prepared");
      expect(useNotificationStore.getState().ownedAttempts).toEqual({});
      expect(useNotificationStore.getState().ready).toBe(false);
      await dismissNotification("n1");
      expect(mocks.dismiss).not.toHaveBeenCalled();
    } finally { stop(); }
  });

  it.each(["two.1", "one.1"])("handles replaced or rewound ledger %s without losing a concurrent push", async (cursor) => {
    vi.useFakeTimers();
    const old = notification("old");
    const replaced = notification("id", { version: 9, delivery: { status: "dismissed" } });
    const current = notification("id", { version: 2 });
    const incoming = deferred<{ notifications: AgentNotification[]; cursor: string }>();
    mocks.snapshot.mockResolvedValueOnce({ notifications: [old, replaced], cursor: "one.9" })
      .mockReturnValueOnce(incoming.promise);
    const stop = startNotificationSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(0);
      mocks.subscribe.mock.calls[0][1]({ phase: "ready", instanceId: "B" });
      await vi.advanceTimersByTimeAsync(0);
      const change = mocks.listen.mock.calls.find(([event]) => event === "notification://changed")![1];
      change({ payload: { runtime_instance_id: "B", notification: current } });
      incoming.resolve({ cursor, notifications: [notification("id")] });
      await vi.advanceTimersByTimeAsync(0);
      expect(getNotificationRecord("old")).toBeUndefined();
      expect(getNotificationRecord("id")).toBe(current);
      expect(useNotificationStore.getState().bubbleCandidates).toEqual([current]);
      expect(useNotificationStore.getState().unsettledCount).toBe(1);
    } finally { stop(); }
  });

  it("does not restore an old snapshot after its subscriber has stopped", async () => {
    vi.useFakeTimers();
    const pending = deferred<{ notifications: AgentNotification[] }>();
    mocks.snapshot.mockReturnValue(pending.promise);
    const stop = startNotificationSubscriber();
    for (let tick = 0; tick < 8; tick++) await Promise.resolve();
    expect(mocks.listen.mock.calls.map(([name]) => name)).toEqual([
      "notification://changed", "notification://push-reconnected", "settings://changed",
    ]);
    expect(mocks.snapshot).toHaveBeenCalledTimes(1);
    stop();
    pending.resolve({ notifications: [notification()] });
    await refreshNotifications();
    expect(useNotificationStore.getState().ready).toBe(false);
    expect(getNotificationRecord("n1")).toBeUndefined();
    expect(useNotificationStore.getState().bubbleCandidates).toEqual([]);
    expect(mocks.prepare).not.toHaveBeenCalled();
  });
});

describe("idle notification catch-up", () => {
  it.each([true, false])("coalesces reconnects during a snapshot and keeps newer pushes (cursor %s)", async (incremental) => {
    vi.useFakeTimers();
    type Snapshot = { notifications: AgentNotification[]; cursor?: string };
    const open = deferred<Snapshot>();
    const catchup = deferred<Snapshot>();
    mocks.snapshot.mockReturnValueOnce(open.promise).mockReturnValueOnce(catchup.promise);
    const stop = startNotificationSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(0);
      const events = new Map(mocks.listen.mock.calls.map(([name, callback]) => [name, callback]));
      const pushed = dismissed(notification("A"));
      events.get("notification://changed")!({ payload: { runtime_instance_id: "A", notification: pushed } });
      events.get("notification://changed")!({ payload: { kind: "notification_changed" } });
      events.get("notification://push-reconnected")!({});
      events.get("settings://changed")!({});
      expect(mocks.snapshot).toHaveBeenCalledTimes(1);
      open.resolve({ notifications: [notification("A")], cursor: incremental ? "ledger.1" : undefined });
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.snapshot.mock.calls).toEqual([[undefined], [incremental ? "ledger.1" : undefined]]);
      expect(getNotificationRecord("A")).toBe(pushed);
      const missed = notification("missed");
      catchup.resolve({ notifications: [missed], cursor: incremental ? "ledger.2" : undefined });
      await vi.advanceTimersByTimeAsync(0);
      expect(useNotificationStore.getState().bubbleCandidates).toEqual([missed]);
      expect(mocks.snapshot).toHaveBeenCalledTimes(2);
    } finally { stop(); }
  });

  it("uses the cursor for idle probes, push gaps, and newly due presentation work", async () => {
    vi.useFakeTimers();
    mocks.snapshot.mockResolvedValue({ notifications: [], cursor: "db.1" });
    const stop = startNotificationSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(29_000);
      expect(mocks.snapshot).toHaveBeenCalledTimes(1);
      const restored = notification("missed", { version: 3, delivery: { status: "dismissed" } });
      mocks.snapshot.mockResolvedValueOnce({ notifications: [restored], cursor: "db.2" })
        .mockResolvedValue({ notifications: [], cursor: "db.2" });
      await vi.advanceTimersByTimeAsync(1_000);
      expect(mocks.snapshot).toHaveBeenLastCalledWith("db.1");
      expect(getNotificationRecord("missed")).toEqual(restored);
      const active = notification("pending");
      mocks.prepare.mockResolvedValue(prepared(active));
      useNotificationStore.getState().merge([active]);
      await vi.advanceTimersByTimeAsync(5_000);
      expect(mocks.snapshot).toHaveBeenLastCalledWith("db.2");
      expect(mocks.prepare).toHaveBeenCalled();
    } finally { stop(); }
  });
  it("recovers from a server without cursors at the legacy retry interval", async () => {
    vi.useFakeTimers();
    const stop = startNotificationSubscriber();
    try {
      await vi.advanceTimersByTimeAsync(5_000);
      expect(mocks.snapshot).toHaveBeenCalledTimes(2);
      expect(mocks.snapshot).toHaveBeenLastCalledWith(undefined);
    } finally { stop(); }
  });
});
