import { beforeEach, describe, expect, it, vi } from "vitest";
import { filesystemApprovalsApi, type FilesystemApprovalRequest } from "@/services/api/filesystem";
import {
  filesystemApprovalAttentions,
  handleFilesystemApprovalPush,
  pendingFilesystemApprovalSessionIds,
  useFilesystemApprovalsStore,
} from "./filesystemApprovals";

vi.mock("@/services/api/filesystem", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/api/filesystem")>();
  return {
    ...actual,
    filesystemApprovalsApi: {
      pending: vi.fn(),
      decide: vi.fn(),
    },
  };
});

function request(
  id: string,
  sessionId: string,
  overrides: Partial<FilesystemApprovalRequest> = {},
): FilesystemApprovalRequest {
  return {
    request_id: id,
    session_id: sessionId,
    run_id: `run-${sessionId}`,
    tool_call_id: `tool-${sessionId}`,
    reason: "读取本地文件",
    version: 1,
    status: "pending",
    items: [],
    actions: [],
    ...overrides,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

describe("filesystem approvals store", () => {
  const card = {
    requestId: "one", kind: "filesystem", sessionId: "session-a", runId: "run-session-a", requestVersion: 1,
  } as const;

  beforeEach(() => {
    vi.clearAllMocks();
    useFilesystemApprovalsStore.getState().clear();
  });

  it.each(["approved", "denied", "failed", "timed_out", "aborted"] as const)(
    "accepts automatic review pushes through %s and ignores delayed reviewing events",
    (status) => {
      for (const [version, next] of [[2, "reviewing"], [3, status], [2, "reviewing"]] as const) {
        handleFilesystemApprovalPush({
          kind: "filesystem_approval_changed", session_id: "session-a",
          seq: version, source_kind: null, events: [],
          filesystem_approval: request("one", "session-a", {
            version, status: next, decision_source: "auto_review",
          }),
        });
      }
      expect(useFilesystemApprovalsStore.getState().entries.one.status).toBe(status);
      expect(useFilesystemApprovalsStore.getState().entries.one.request.status).toBe(status);
    },
  );

  it.each(["disconnect", "finish", "absent"] as const)(
    "retires a reviewing card on %s even if its final push is lost",
    async (event) => {
      const store = useFilesystemApprovalsStore.getState();
      store.merge(request("one", "session-a", { status: "reviewing", decision_source: "auto_review" }));
      if (event === "disconnect") store.markDisconnected();
      if (event === "finish") store.finishRun("run-session-a");
      if (event === "absent") {
        vi.mocked(filesystemApprovalsApi.pending).mockResolvedValue([]);
        await store.refresh();
      }
      expect(useFilesystemApprovalsStore.getState().entries.one.status).toBe("interrupted");
    },
  );

  it("restores the actual reviewing state after reconnection", async () => {
    const review = request("one", "session-a", { status: "reviewing", decision_source: "auto_review" });
    const store = useFilesystemApprovalsStore.getState();
    store.merge(review);
    store.markDisconnected();
    vi.mocked(filesystemApprovalsApi.pending).mockResolvedValue([review]);
    await store.refresh();
    expect(useFilesystemApprovalsStore.getState().entries.one.status).toBe("reviewing");
  });

  it("tracks pending approvals across background sessions", async () => {
    vi.mocked(filesystemApprovalsApi.pending).mockResolvedValue([
      request("one", "session-a"),
      request("two", "session-b"),
    ]);

    await useFilesystemApprovalsStore.getState().refresh();

    expect(
      pendingFilesystemApprovalSessionIds(useFilesystemApprovalsStore.getState().entries),
    ).toEqual(new Set(["session-a", "session-b"]));
    expect(filesystemApprovalAttentions(useFilesystemApprovalsStore.getState().entries)[0]).toEqual({
      attention_id: "filesystem-approval:session-a",
      type: "needs_filesystem_approval",
      session_id: "session-a",
      run_id: "run-session-a",
      request_ids: ["one"],
      status: "pending",
      version: 1,
    });
  });

  it("keeps a disappeared request as non-actionable history", async () => {
    vi.mocked(filesystemApprovalsApi.pending)
      .mockResolvedValueOnce([request("one", "session-a")])
      .mockResolvedValueOnce([]);

    await useFilesystemApprovalsStore.getState().refresh();
    await useFilesystemApprovalsStore.getState().refresh();

    expect(useFilesystemApprovalsStore.getState().entries.one.status).toBe("interrupted");
    expect(
      pendingFilesystemApprovalSessionIds(useFilesystemApprovalsStore.getState().entries),
    ).toEqual(new Set());
  });

  it("binds the decision to the exact broker request", async () => {
    const pending = request("one", "session-a");
    vi.mocked(filesystemApprovalsApi.pending).mockResolvedValue([pending]);
    vi.mocked(filesystemApprovalsApi.decide).mockResolvedValue();
    await useFilesystemApprovalsStore.getState().refresh();

    await useFilesystemApprovalsStore.getState().decide(card, true);

    expect(filesystemApprovalsApi.decide).toHaveBeenCalledWith(pending, true);
    expect(useFilesystemApprovalsStore.getState().entries.one.status).toBe("approved");
  });

  it.each([true, false])("does not apply a previous card to a newer version (%s)", async (allow) => {
    const store = useFilesystemApprovalsStore.getState();
    store.merge(request("one", "session-a", { version: 2 }));
    await expect(store.decide(card, allow)).resolves.toMatchObject({ status: "stale" });
    expect(filesystemApprovalsApi.decide).not.toHaveBeenCalled();
  });

  it("refreshes a stale decision without submitting the updated request", async () => {
    const store = useFilesystemApprovalsStore.getState();
    store.merge(request("one", "session-a"));
    vi.mocked(filesystemApprovalsApi.decide).mockRejectedValueOnce({ code: "approval_request_stale" });
    vi.mocked(filesystemApprovalsApi.pending).mockResolvedValueOnce([request("one", "session-a", { version: 2 })]);
    await expect(store.decide(card, false)).resolves.toMatchObject({ status: "stale" });
    expect(filesystemApprovalsApi.decide).toHaveBeenCalledTimes(1);
    expect(useFilesystemApprovalsStore.getState().entries.one).toMatchObject({ status: "pending", version: 2 });
  });

  it("a newer pending request remains actionable after an older submission", async () => {
    const store = useFilesystemApprovalsStore.getState();
    store.merge(request("one", "session-a"));
    const gate = deferred<void>();
    vi.mocked(filesystemApprovalsApi.decide).mockReturnValueOnce(gate.promise);
    const decision = store.decide(card, true);
    store.merge(request("one", "session-a", { version: 2 }));
    gate.resolve();
    await decision;
    expect(useFilesystemApprovalsStore.getState().entries.one).toMatchObject({ status: "pending", version: 2 });
  });

  it("makes pending approvals non-actionable as soon as the bridge disconnects", async () => {
    vi.mocked(filesystemApprovalsApi.pending).mockResolvedValue([request("one", "session-a")]);
    await useFilesystemApprovalsStore.getState().refresh();

    useFilesystemApprovalsStore.getState().markDisconnected();

    expect(useFilesystemApprovalsStore.getState().entries.one.status).toBe("interrupted");
    expect(
      pendingFilesystemApprovalSessionIds(useFilesystemApprovalsStore.getState().entries),
    ).toEqual(new Set());
  });

  it("never revives an unseen approval from a response started before disconnect", async () => {
    const gate = deferred<FilesystemApprovalRequest[]>();
    vi.mocked(filesystemApprovalsApi.pending).mockReturnValueOnce(gate.promise);
    const store = useFilesystemApprovalsStore.getState();
    const reading = store.refresh();
    store.markDisconnected();
    gate.resolve([request("old", "a")]);
    await reading;
    expect(useFilesystemApprovalsStore.getState().entries).toEqual({});
  });

  it("a lost decision response cannot undo a newer terminal push", async () => {
    const store = useFilesystemApprovalsStore.getState();
    store.merge(request("one", "a"));
    vi.mocked(filesystemApprovalsApi.decide).mockRejectedValueOnce(new Error("network"));
    const decision = store.decide({ ...card, sessionId: "a", runId: "run-a" }, true);
    store.merge(request("one", "a", { version: 2, status: "approved" }));
    await decision;
    expect(useFilesystemApprovalsStore.getState().entries.one.status).toBe("approved");
  });

  it("recovers a disconnected card only when REST still reports the pending broker request", async () => {
    const pending = request("one", "session-a");
    vi.mocked(filesystemApprovalsApi.pending).mockResolvedValue([pending]);
    await useFilesystemApprovalsStore.getState().refresh();
    useFilesystemApprovalsStore.getState().markDisconnected();

    await useFilesystemApprovalsStore.getState().refresh();

    expect(useFilesystemApprovalsStore.getState().entries.one.status).toBe("pending");
  });

  it("merges push lifecycle by monotonic version and never revives a terminal request", () => {
    const terminal = request("one", "session-a", { version: 2, status: "cancelled" });
    handleFilesystemApprovalPush({
      kind: "filesystem_approval_changed",
      session_id: "session-a",
      seq: 2,
      source_kind: null,
      events: [],
      filesystem_approval: terminal,
    });
    handleFilesystemApprovalPush({
      kind: "filesystem_approval_changed",
      session_id: "session-a",
      seq: 1,
      source_kind: null,
      events: [],
      filesystem_approval: request("one", "session-a"),
    });

    expect(useFilesystemApprovalsStore.getState().entries.one.status).toBe("cancelled");
    expect(useFilesystemApprovalsStore.getState().entries.one.version).toBe(2);
  });

  it("does not let an older pending response clear a newer push received in flight", async () => {
    const gate = deferred<FilesystemApprovalRequest[]>();
    vi.mocked(filesystemApprovalsApi.pending).mockReturnValueOnce(gate.promise);
    const refresh = useFilesystemApprovalsStore.getState().refresh();
    handleFilesystemApprovalPush({
      kind: "filesystem_approval_changed",
      session_id: "session-a",
      seq: 2,
      source_kind: null,
      events: [],
      filesystem_approval: request("one", "session-a", { version: 2 }),
    });
    gate.resolve([]);

    await refresh;

    expect(useFilesystemApprovalsStore.getState().entries.one).toMatchObject({
      status: "pending",
      version: 2,
    });
  });

  it("run terminal immediately removes pending filesystem actions", () => {
    useFilesystemApprovalsStore.setState({
      entries: {
        one: {
          request: request("one", "session-a"),
          status: "pending",
          version: 1,
          recoverable: false,
        },
      },
    });

    useFilesystemApprovalsStore.getState().finishRun("run-session-a");

    expect(useFilesystemApprovalsStore.getState().entries.one).toMatchObject({
      status: "interrupted",
      recoverable: false,
    });
  });
});
