import { beforeEach, describe, expect, it, vi } from "vitest";
import executionApprovalKinds from "./fixtures/execution-approval-kinds.json";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("../http", () => ({ http: { get, post } }));
import { commandRuntimeApi, type CommandApprovalRequest, type ApplicationApprovalRequest, type ComputerApprovalRequest, type MemoryApprovalRequest } from "./commandRuntime";

it("queries the execution approval kinds exercised by the Bridge route contract", async () => {
  get.mockResolvedValue({ requests: [] });
  await commandRuntimeApi.pending();
  expect(get.mock.calls.map(([url]) => url).sort()).toEqual(
    executionApprovalKinds.map((kind) => `/v1/approvals?kind=${kind}`).sort(),
  );
});

describe("command approval decision API", () => {
  beforeEach(() => { post.mockReset(); });

  const request = {
    request_id: "approval/a", session_id: "session-a", run_id: "run-a",
    kind: "command", tool_call_id: "tool-a", version: 1, status: "pending",
  } as CommandApprovalRequest;

  it.each([true, false])("returns the authoritative snapshot while retaining the once-only payload (%s)", async (allow) => {
    const decided = {
      ...request, version: 2, status: allow ? "approved" : "denied", decision_source: "user_once",
    };
    post.mockResolvedValue({ accepted: true, approval: decided });
    await expect(commandRuntimeApi.decide(request, allow)).resolves.toEqual(decided);
    expect(post).toHaveBeenCalledExactlyOnceWith("/v1/approvals/approval%2Fa/command-decision", {
      session_id: "session-a", run_id: "run-a", allow, lifetime: "once", expected_version: 1,
    });
  });

  it("preserves the structured stale error so the UI can retire the old action", async () => {
    const error = { code: "approval_request_stale", friendly: "这项授权已处理或已失效" };
    post.mockRejectedValue(error);
    await expect(commandRuntimeApi.decide(request, true)).rejects.toEqual(error);
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("routes application decisions to their owned approval endpoint", async () => {
    const application: ApplicationApprovalRequest = { ...request, kind: "desktop_application",
      details: { executable_path: "C:\\Apps\\Viewer.exe", arguments: [], working_directory: "C:\\Apps",
        lifecycle: "user_desktop", sandboxed: false } };
    post.mockResolvedValue({ accepted: true, approval: { ...application, status: "approved" } });
    await commandRuntimeApi.decide(application, true);
    expect(post).toHaveBeenCalledExactlyOnceWith("/v1/approvals/approval%2Fa/application-decision", {
      session_id: "session-a", run_id: "run-a", allow: true, lifetime: "once", expected_version: 1,
    });
  });

  it("binds a social rejection to the displayed version", async () => {
    const social = { ...request, kind: "social_comment" as const, version: 3,
      details: { account_uid: "1", bvid: "BV1", text: "test", parent_id: null, mentions: [] } };
    post.mockResolvedValue({ accepted: true, approval: { ...social, status: "denied", version: 4 } });
    await commandRuntimeApi.decide(social, false);
    expect(post).toHaveBeenCalledExactlyOnceWith("/v1/approvals/approval%2Fa/social-decision", {
      session_id: "session-a", run_id: "run-a", allow: false, lifetime: "once", expected_version: 3,
    });
  });

  const computer: ComputerApprovalRequest = {
    ...request, kind: "computer_use", can_allow_turn: true,
    details: {
      application: "DEMO", window_title: "Notes", operation: "observe",
      foreground: false, screenshot: false, actions: [],
    },
  };

  it.each([[true, "turn"], [true, "once"], [false, "once"]] as const)(
    "sends version-bound computer decisions (%s, %s)",
    async (allow, lifetime) => {
      const decided = { ...computer, status: allow ? "approved" : "denied", version: 2 };
      post.mockResolvedValue({ accepted: true, approval: decided });
      await expect(commandRuntimeApi.decide(computer, allow, lifetime)).resolves.toEqual(decided);
      expect(post).toHaveBeenCalledExactlyOnceWith("/v1/approvals/approval%2Fa/computer-decision", {
        session_id: "session-a", run_id: "run-a", allow, lifetime, expected_version: 1,
      });
    },
  );

  it("never extends a denial, a once-only request or another kind to the whole turn", async () => {
    await expect(commandRuntimeApi.decide(computer, false, "turn")).rejects.toThrow();
    await expect(commandRuntimeApi.decide({ ...computer, can_allow_turn: false }, true, "turn")).rejects.toThrow();
    await expect(commandRuntimeApi.decide(request, true, "turn")).rejects.toThrow();
    expect(post).not.toHaveBeenCalled();
  });

  it("routes a frozen memory batch through its once-only decision endpoint", async () => {
    const memory: MemoryApprovalRequest = { ...request, kind: "memory_maintenance",
      details: { batch_id: "batch", audit_id: "audit", digest: "digest", operations: [] } };
    post.mockResolvedValue({ accepted: true, approval: { ...memory, status: "approved" } });
    await commandRuntimeApi.decide(memory, true);
    expect(post).toHaveBeenCalledExactlyOnceWith("/v1/approvals/approval%2Fa/memory-decision", {
      session_id: "session-a", run_id: "run-a", allow: true, lifetime: "once", expected_version: 1,
    });
  });
});
