import { beforeEach, describe, expect, it, vi } from "vitest";
import { EventType, type BaseEvent } from "@ag-ui/core";
import { STOP_FEEDBACK } from "@/pages/chat/components/stopFeedback";

// These tests exercise conversation mutation/transport. Composer loading and its
// real API coordination are covered independently in composerSession.test.ts.
vi.mock("./composerSession", () => ({
  openComposerSession: vi.fn(), resetComposerSession: vi.fn(),
  useComposerSessionStore: { getState: () => ({ sessionId: null, phase: "idle" }) },
}));

const { isTauriMock } = vi.hoisted(() => ({
  isTauriMock: vi.fn(() => false),
}));

vi.mock("@/utils/tauri", () => ({ isTauri: isTauriMock }));

// Ordinary inputs receive a short acknowledgement. Execution events arrive through push or the run journal.
vi.mock("@/services", () => ({
  StreamAdmissionError: class StreamAdmissionError extends Error {},
  continueToolResultStream: vi.fn(),
  editResendLatestStream: vi.fn(),
  modelsApi: { validate: vi.fn() },
  chatInputsApi: { submit: vi.fn(), get: vi.fn(), targetedReceipt: vi.fn() },
  runsApi: {
    events: vi.fn(),
    get: vi.fn(async (runId: string) => ({
      run_id: runId,
      session_id: "",
      status: "terminal",
      outcome: "completed",
      reason_code: "",
      channel: "text",
      origin: "ag_ui",
      control_scope: "desktop_text",
      created_at: "2026-07-25T00:00:00Z",
      started_at: "2026-07-25T00:00:00Z",
      finished_at: "2026-07-25T00:00:01Z",
      version: 3,
    })),
    list: vi.fn(async () => ({ runs: [] })),
    cancel: vi.fn(),
  },
  sessionsApi: {
    composer: vi.fn(async (id: string) => ({ session_id: id, read_only: false })),
    get: vi.fn(),
    getOlder: vi.fn(),
    getApprovalMode: vi.fn(),
    switchModel: vi.fn(),
    updateRuntimeConfig: vi.fn(),
    updateApprovalMode: vi.fn(),
  },
}));

vi.mock("@/lib/persistence/chatUi", () => ({
  setLastChatSessionId: vi.fn(() => Promise.resolve()),
}));

import { setLastChatSessionId } from "@/lib/persistence/chatUi";
import { selectStartupChatTarget, useStartupChatTargetStore } from "./startupChatTarget";
import { setModelCatalogForTests, type ModelCatalog } from "@/lib/model-config";
import {
  continueToolResultStream,
  editResendLatestStream,
  modelsApi,
  chatInputsApi,
  runsApi,
  sessionsApi,
  StreamAdmissionError,
} from "@/services";
import type { SessionDetail } from "@/types/meta";
import type { SessionApprovalModeState } from "@/services/api/sessions";
import type { PushEvent } from "@/types/push";
import type { CancelRunResponse, RunEventJournalResponse, RunSnapshot } from "@/types/run";
import type { SessionMessageSearchResult } from "@/types/search";
import { reserveSubmissions } from "@/lib/app-updates/windowBlockers";
import {
  useConversationStore,
  hasPendingChatInputs,
  messageHasConversationContent,
  resetConversationCoordinatorsForTests,
  type SendStartResult,
} from "./conversation";
import { HOME_DRAFT_KEY, useDraftStore } from "./drafts";
import { openComposerSession } from "./composerSession";
import { useRuntimeCredentialStore } from "./runtimeCredentials";
import { emptySnapshotFence } from "./snapshotFence";
import { isSessionBusy, sessionActiveRun, sessionRunPresentation } from "./runPresentation";
import { buildMessagePresentationSegments } from "@/pages/chat/components/toolActivityPresentation";

const mockSubmit = vi.mocked(chatInputsApi.submit);
const mockReceipt = vi.mocked(chatInputsApi.targetedReceipt);
const mockJournal = vi.mocked(runsApi.events);

type SubmittedInput = Parameters<typeof chatInputsApi.submit>[0];
type InputReceipt = Awaited<ReturnType<typeof chatInputsApi.submit>>;

function inputReceipt(input: SubmittedInput, ownerRunId = input.runId): InputReceipt {
  return { sessionId: input.threadId, sessionCreatedAt: "2026-07-25T00:00:00Z",
    messageId: input.messageId, ownerRunId, accepted: true, previousEventId: null };
}

function verifiedComposer(sessionId: string) {
  // openComposerSession is mocked above. Supply its confirmed creation identity before sending.
  selectStartupChatTarget({ kind: "existing", sessionId, createdAt: "2026-07-25T00:00:00Z" });
}

function accepted(result: SendStartResult) {
  if (!result.accepted) throw new Error(`Unexpected local rejection: ${result.reason}`);
  return result;
}

function journal(runId: string, events: PushEvent[], afterSeq = 0): RunEventJournalResponse {
  const sessionId = useConversationStore.getState().runSnapshots[runId]?.session_id;
  if (!sessionId) throw new Error(`Unknown run ${runId}`);
  return {
    runtime_instance_id: "runtime-a", run_id: runId, session_id: sessionId,
    first_seq: 1, next_seq: events.length + 1, truncated: false, gap_before_requested_seq: false,
    events: events.map((event, index) => ({ event, event_seq: index + 1 })).filter((row) => row.event_seq > afterSeq),
  };
}

function replyEvents(runId: string, userId: string, text: string): PushEvent[] {
  const owner = { run_id: runId, reply_to_user_message_id: userId, assistant_segment_id: `segment-${userId}` };
  return [
    { type: "assistant_segment_started", ...owner },
    { type: "text_delta", ...owner, message_id: `block-${userId}`, text },
    { type: "done", ...owner, stop_reason: "end_turn" },
  ];
}
const mockRunGet = vi.mocked(runsApi.get);
const mockRunList = vi.mocked(runsApi.list);
const mockRunCancel = vi.mocked(runsApi.cancel);
const mockEditStream = vi.mocked(editResendLatestStream);
const mockContinueStream = vi.mocked(continueToolResultStream);
const mockGet = vi.mocked(sessionsApi.get);
const mockUpdateRuntimeConfig = vi.mocked(sessionsApi.updateRuntimeConfig);
const mockGetApprovalMode = vi.mocked(sessionsApi.getApprovalMode);
const mockUpdateApprovalMode = vi.mocked(sessionsApi.updateApprovalMode);
const mockValidateModel = vi.mocked(modelsApi.validate);
const mockSetLastChatSessionId = vi.mocked(setLastChatSessionId);

/** 技术细节特征：HTTP 状态码 / 英文异常字样等——拟人文案里**不应**出现任何一项。 */
const TECH_LEAK = /http|error|exception|status|\b[1-5]\d{2}\b|undefined|null|stack/i;

const KIMI_REASONING_CATALOG: ModelCatalog = {
  schemaVersion: 1,
  catalogRevision: "test-kimi-reasoning",
  providers: [{
    id: "kimi",
    label: "Kimi",
    credentialGroup: "kimi",
    defaultChatModel: "kimi/kimi-k2.6",
    defaultMemoryModel: "kimi/kimi-k2.6",
    models: [{
      id: "kimi/kimi-k2.6",
      label: "Kimi K2.6",
      routeId: "kimi:test",
      transportProfile: "openai-compatible",
      processingProfile: "text-only-v1",
      capabilities: {
        inputModalities: ["text"],
        acceptedMediaTypes: [],
        maxAttachmentBytes: 0,
        maxTotalAttachmentBytes: 0,
        maxAttachmentsPerTurn: 0,
        attachments: false,
        toolCalling: true,
        parallelToolCalls: true,
        structuredOutput: false,
        multimodalToolResults: false,
      },
      reasoning: {
        control: "toggle",
        defaultPreset: "on",
        presets: [
          { id: "off", label: "关闭" },
          { id: "on", label: "开启" },
        ],
      },
    }],
  }],
};

function ev(e: Record<string, unknown>): BaseEvent {
  return e as unknown as BaseEvent;
}

function lastMessage() {
  const { messages } = useConversationStore.getState();
  return messages[messages.length - 1];
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function finishAcceptedSend(result: SendStartResult) {
  expect(result.accepted).toBe(true);
  if (!result.accepted) throw new Error(`send rejected: ${result.reason}`);
  return result.completion;
}

function sessionDetail(sessionId: string, content: string, model = "test"): SessionDetail {
  return {
    session_id: sessionId,
    title: sessionId,
    persona: "default",
    model,
    events: [
      {
        type: "assistant_message",
        uuid: `${sessionId}:assistant`,
        ts: "2026-06-10T00:00:00Z",
        payload: { content, partial: false },
      },
    ],
  };
}

function historyPage(ids: string[], cursor: string | null): SessionDetail {
  return {
    session_id: "paged", title: "paged", persona: "default", model: "test", revision: 1,
    history_epoch: "initial", history_cursor: cursor,
    active_events: ids.flatMap((id) => [
      { type: "user_message", uuid: `${id}:user`, ts: "2026-09-10T00:00:00Z", payload: { content: id } },
      { type: "assistant_message", uuid: `${id}:assistant`, ts: "2026-09-10T00:00:01Z", payload: { content: `reply ${id}` } },
    ]),
  };
}

it("loads earlier complete turns and preserves them through a latest-page refresh", async () => {
  mockGet.mockResolvedValue(historyPage(["new"], "new:user"));
  await useConversationStore.getState().openSession("paged");
  expect(useConversationStore.getState().hasOlderHistory()).toBe(true);
  vi.mocked(sessionsApi.getOlder).mockResolvedValue(historyPage(["old"], null));
  expect(await useConversationStore.getState().loadOlderHistory()).toBe(true);
  expect(useConversationStore.getState().messages.map((m) => m.id)).toEqual([
    "old:user", "old:assistant", "new:user", "new:assistant",
  ]);
  expect(useConversationStore.getState().hasOlderHistory()).toBe(false);
  await useConversationStore.getState().refreshCurrentSession("paged");
  expect(useConversationStore.getState().messages).toHaveLength(4);
});

it("preserves server recovery eligibility while loading older history", async () => {
  const latest = historyPage(["new"], "new:user");
  latest.recovery = { sourceRunId: "failed", rootRunId: "failed" };
  latest.active_events!.push({ type: "run_error", uuid: "error", ts: "2026-09-10T00:00:02Z",
    meta: { run_id: "failed" }, payload: { recoverable: true, message: "failure" } });
  mockGet.mockResolvedValue(latest);
  await useConversationStore.getState().openSession("paged");
  expect(lastMessage().canContinue).toBe(true);
  vi.mocked(sessionsApi.getOlder).mockResolvedValue(historyPage(["old"], null));
  expect(await useConversationStore.getState().loadOlderHistory()).toBe(true);
  expect(lastMessage().canContinue).toBe(true);
});

it("keeps each paged assistant turn intact through prepend, refresh and live replay", async () => {
  const richPage = (id: string, cursor: string | null): SessionDetail => {
    const detail = historyPage([id], cursor);
    detail.active_events!.splice(1, 0,
      ...[1, 2].flatMap((index) => [
        { type: "tool_call_request", uuid: `${id}:request:${index}`, ts: "2026-09-10T00:00:00Z",
          meta: { run_id: `${id}:run` }, payload: { event_tool_call_id: `${id}:tool:${index}`,
            tool_name: "recall_past_chats", args: { query: `query ${index}` } } },
        { type: "tool_call_result", uuid: `${id}:result:${index}`, ts: "2026-09-10T00:00:00Z",
          meta: { run_id: `${id}:run` }, payload: { event_tool_call_id: `${id}:tool:${index}`,
            content: `result ${index}` } },
      ]));
    detail.active_events!.at(-1)!.meta = { run_id: `${id}:run` };
    return detail;
  };
  const latest = richPage("new", "new:user");
  mockGet.mockResolvedValue(latest);
  await useConversationStore.getState().openSession("paged");
  expect(useConversationStore.getState().messages).toHaveLength(2);
  const latestAssistantId = lastMessage().id;
  vi.mocked(sessionsApi.getOlder).mockResolvedValue(richPage("old", null));
  expect(await useConversationStore.getState().loadOlderHistory()).toBe(true);
  mockGet.mockResolvedValue({ ...latest });
  expect(await useConversationStore.getState().refreshCurrentSession("paged")).toBe("applied");
  const assistants = useConversationStore.getState().messages.filter((message) => message.role === "assistant");
  expect(assistants).toHaveLength(2);
  for (const message of assistants) {
    expect(message.blocks.map((block) => block.kind)).toEqual(["tool", "tool", "text"]);
    const segments = buildMessagePresentationSegments(message.blocks);
    expect(segments).toHaveLength(2);
    expect(segments[0]).toMatchObject({ kind: "toolActivity", blocks: [{ status: "done" }, { status: "done" }] });
  }
  useConversationStore.getState().applyRunEvents("paged", "new:run", [
    { type: "text_delta", message_id: "new:recovered", text: "recovered final" },
    { type: "done" },
  ]);
  expect(useConversationStore.getState().messages).toHaveLength(4);
  expect(lastMessage().id).toBe(latestAssistantId);
  expect(lastMessage().blocks.filter((block) => block.kind === "tool")).toHaveLength(2);
  expect(lastMessage().blocks.at(-1)).toMatchObject({ kind: "text", text: "recovered final" });
});

it("counts attachment-only assistant messages as conversation content", () => {
  const message = { id: "delivery", role: "assistant" as const, status: "complete" as const,
    createdAt: "2026-11-05T02:01:00Z", blocks: [], attachments: [
      { assetId: "a".repeat(64), displayName: "picture.png", kind: "image" as const,
        mediaType: "image/png", sizeBytes: 80 },
    ] };
  expect(messageHasConversationContent(message)).toBe(true);
  expect(messageHasConversationContent({ ...message, attachments: [] })).toBe(false);
});

describe("paged reference history", () => {
  it("uses one preceding page per lookup and stops when history is exhausted", async () => {
    mockGet.mockResolvedValue(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    vi.mocked(sessionsApi.getOlder).mockResolvedValueOnce(historyPage(["middle"], "middle:user"))
      .mockResolvedValueOnce(historyPage(["old"], null));
    expect(await useConversationStore.getState().loadReferenceHistory()).toBe(true);
    expect(sessionsApi.getOlder).toHaveBeenCalledExactlyOnceWith("paged", "new:user", "initial");
    expect(useConversationStore.getState().messages.map((message) => message.id)).toEqual([
      "middle:user", "middle:assistant", "new:user", "new:assistant",
    ]);
    expect(await useConversationStore.getState().loadReferenceHistory()).toBe(true);
    expect(await useConversationStore.getState().loadReferenceHistory()).toBe(false);
    expect(sessionsApi.getOlder).toHaveBeenCalledTimes(2);
  });

  it.each(["same cursor", "duplicate page", "changed epoch"])("rejects %s without replacing visible turns", async (failure) => {
    const latest = historyPage(["new"], "new:user");
    mockGet.mockResolvedValue(latest);
    await useConversationStore.getState().openSession("paged");
    const before = useConversationStore.getState().messages;
    const badPage = failure === "same cursor" ? historyPage(["old"], "new:user")
      : failure === "duplicate page" ? historyPage(["new"], "other:user")
      : { ...historyPage(["old"], null), history_epoch: "rewritten" };
    vi.mocked(sessionsApi.getOlder).mockResolvedValue(badPage);
    expect(await useConversationStore.getState().loadReferenceHistory()).toBe(false);
    expect(sessionsApi.getOlder).toHaveBeenCalledOnce();
    expect(useConversationStore.getState().messages).toBe(before);
  });
});

describe("shared message navigation", () => {
  it("cancels an in-conversation occurrence waiting for a live turn without loading an obsolete page", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    useConversationStore.setState({ runSnapshots: { busy: runSnapshot("busy", "paged", "running", 2) } });
    const navigation = useConversationStore.getState().openMessage("paged", "old:user", { query: "old", occurrence: 0 });
    expect(useConversationStore.getState().searchTarget?.loading).toBe(true);
    useConversationStore.getState().cancelConversationFind();
    expect(await navigation).toBe(false);
    expect(sessionsApi.getOlder).not.toHaveBeenCalled();
    expect(useConversationStore.getState().searchTarget).toBeNull();
  });
  it("keeps an older search pending while runtime reattachment calibrates active runs", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("other", "other"));
    await useConversationStore.getState().openSession("other");
    const latest = deferred<SessionDetail>();
    const runList = deferred<{ runs: RunSnapshot[] }>();
    mockGet.mockReturnValueOnce(latest.promise);
    mockRunList.mockReturnValueOnce(runList.promise);
    vi.mocked(sessionsApi.getOlder).mockResolvedValueOnce(historyPage(["old"], null));
    const opening = useConversationStore.getState().openMessage("paged", "old:user");
    const calibrating = useConversationStore.getState().calibrateRuns();
    latest.resolve(historyPage(["new"], "new:user"));
    await vi.waitFor(() => expect(useConversationStore.getState().historyLoading).toBe(false));
    const pendingWhileCalibrating = useConversationStore.getState().searchTarget?.loading;
    runList.resolve({ runs: [] });
    await calibrating;
    expect(await opening).toBe(true);
    expect(pendingWhileCalibrating).toBe(true);
    expect(sessionsApi.getOlder).toHaveBeenCalledExactlyOnceWith("paged", "new:user", "initial");
    expect(useConversationStore.getState().messages[0].id).toBe("old:user");
  });

  it("abandons a search waiting on calibration when the user leaves its session", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    const runList = deferred<{ runs: RunSnapshot[] }>();
    mockRunList.mockReturnValueOnce(runList.promise);
    const calibrating = useConversationStore.getState().calibrateRuns();
    const opening = useConversationStore.getState().openMessage("paged", "old:user");
    expect(useConversationStore.getState().searchTarget?.loading).toBe(true);
    mockGet.mockResolvedValueOnce(sessionDetail("other", "other"));
    await useConversationStore.getState().openSession("other");
    expect(await opening).toBe(false);
    runList.resolve({ runs: [] });
    await calibrating;
    expect(useConversationStore.getState().currentSessionId).toBe("other");
    expect(useConversationStore.getState().searchTarget).toBeNull();
    expect(sessionsApi.getOlder).not.toHaveBeenCalled();
  });

  it.each(["newer target", "runtime change"])("abandons a calibration wait after %s", async (cause) => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    useConversationStore.getState().observeRuntimeIdentity("before");
    const runList = deferred<{ runs: RunSnapshot[] }>();
    mockRunList.mockReturnValueOnce(runList.promise);
    const calibrating = useConversationStore.getState().calibrateRuns();
    const opening = useConversationStore.getState().openMessage("paged", "old:user");
    if (cause === "newer target") {
      expect(await useConversationStore.getState().openMessage("paged", "new:user")).toBe(true);
    } else useConversationStore.getState().observeRuntimeIdentity("after");
    expect(await opening).toBe(false);
    runList.resolve({ runs: [] });
    await calibrating;
    expect(sessionsApi.getOlder).not.toHaveBeenCalled();
    if (cause === "newer target") {
      expect(useConversationStore.getState().searchTarget).toMatchObject({ anchorEventUuid: "new:user", loading: false });
    } else expect(useConversationStore.getState().searchTarget).toBeNull();
  });

  it.each(["running", "degraded"])("retains the %s protection after navigation waits for calibration", async (outcome) => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    const runList = deferred<{ runs: RunSnapshot[] }>();
    mockRunList.mockReturnValueOnce(runList.promise);
    const calibrating = useConversationStore.getState().calibrateRuns();
    const opening = useConversationStore.getState().openMessage("paged", "old:user");
    expect(useConversationStore.getState().searchTarget?.loading).toBe(true);
    if (outcome === "running") runList.resolve({ runs: [runSnapshot("busy", "paged", "running", 2)] });
    else runList.reject(new Error("offline"));
    await calibrating;
    await opening;
    expect(useConversationStore.getState().searchTarget?.loading).toBe(false);
    expect(sessionsApi.getOlder).not.toHaveBeenCalled();
  });

  it("retries a page withheld by calibration that starts while the request is pending", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    const older = deferred<SessionDetail>();
    vi.mocked(sessionsApi.getOlder).mockReturnValueOnce(older.promise)
      .mockResolvedValueOnce(historyPage(["old"], null));
    const opening = useConversationStore.getState().openMessage("paged", "old:user");
    const runList = deferred<{ runs: RunSnapshot[] }>();
    mockRunList.mockReturnValueOnce(runList.promise);
    const calibrating = useConversationStore.getState().calibrateRuns();
    older.resolve(historyPage(["old"], null));
    await Promise.resolve();
    await Promise.resolve();
    expect(useConversationStore.getState().searchTarget?.loading).toBe(true);
    runList.resolve({ runs: [] });
    await calibrating;
    expect(await opening).toBe(true);
    expect(sessionsApi.getOlder).toHaveBeenCalledTimes(2);
    expect(useConversationStore.getState().messages[0].id).toBe("old:user");
  });

  it("loads an uncached cross-session search target after its asynchronous latest page", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("other", "other"));
    await useConversationStore.getState().openSession("other");
    const latest = deferred<SessionDetail>();
    mockGet.mockReturnValueOnce(latest.promise);
    vi.mocked(sessionsApi.getOlder).mockResolvedValueOnce(historyPage(["middle"], "middle:user"))
      .mockResolvedValueOnce(historyPage(["old"], null));
    const opening = useConversationStore.getState().openMessage("paged", "old:user", { query: "old" });
    expect(useConversationStore.getState()).toMatchObject({ currentSessionId: "paged", historyLoading: true,
      searchTarget: { anchorEventUuid: "old:user", loading: true } });
    latest.resolve(historyPage(["new"], "new:user"));
    expect(await opening).toBe(true);
    expect(sessionsApi.getOlder).toHaveBeenCalledTimes(2);
    expect(useConversationStore.getState().messages[0].id).toBe("old:user");
    expect(useConversationStore.getState().searchTarget).toMatchObject({ anchorEventUuid: "old:user", loading: false });
  });

  it("uses the same paged navigation for a search hit outside the current loaded window", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    vi.mocked(sessionsApi.getOlder).mockResolvedValueOnce(historyPage(["old"], "old:user"));
    const result: SessionMessageSearchResult = {
      result_id: "message:paged:old:user", kind: "message", session_id: "paged", session_title: "paged",
      archived: false, role: "user", occurred_at: "2026-09-10T00:00:00Z",
      anchor_event_uuid: "old:user", matched_field: "content", segments: [{ text: "old", matched: true }],
    };
    expect(await useConversationStore.getState().openSearchResult(result, "old")).toBe(true);
    expect(sessionsApi.getOlder).toHaveBeenCalledOnce();
    expect(useConversationStore.getState().searchTarget).toMatchObject({
      anchorEventUuid: "old:user", query: "old", loading: false,
    });
  });

  it("locates an already loaded anchor without reading or replacing the current view", async () => {
    mockGet.mockResolvedValue(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    const messages = useConversationStore.getState().messages;
    mockGet.mockClear();
    await useConversationStore.getState().openMessage("paged", "new:user");
    expect(mockGet).not.toHaveBeenCalled();
    expect(sessionsApi.getOlder).not.toHaveBeenCalled();
    expect(useConversationStore.getState().messages).toBe(messages);
    expect(useConversationStore.getState().searchTarget).toMatchObject({
      anchorEventUuid: "new:user", loading: false,
    });
  });

  it("restores a cached session containing the target without refetching history", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    mockGet.mockResolvedValueOnce(sessionDetail("other", "other"));
    await useConversationStore.getState().openSession("other");
    mockGet.mockClear();
    await useConversationStore.getState().openMessage("paged", "new:assistant");
    expect(mockGet).not.toHaveBeenCalled();
    expect(useConversationStore.getState().historyLoading).toBe(false);
    expect(useConversationStore.getState().currentSessionId).toBe("paged");
    expect(useConversationStore.getState().searchTarget?.anchorEventUuid).toBe("new:assistant");
  });

  it("keeps a target pending and stops paging once its complete turn is loaded", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    const older = deferred<SessionDetail>();
    vi.mocked(sessionsApi.getOlder).mockReturnValueOnce(older.promise);
    const opening = useConversationStore.getState().openMessage("paged", "old:assistant");
    await vi.waitFor(() => expect(sessionsApi.getOlder).toHaveBeenCalledOnce());
    expect(useConversationStore.getState().searchTarget?.loading).toBe(true);
    older.resolve(historyPage(["old"], "old:user"));
    expect(await opening).toBe(true);
    expect(sessionsApi.getOlder).toHaveBeenCalledExactlyOnceWith("paged", "new:user", "initial");
    expect(useConversationStore.getState().hasOlderHistory()).toBe(true);
    expect(useConversationStore.getState().messages.map((m) => m.id)).toEqual([
      "old:user", "old:assistant", "new:user", "new:assistant",
    ]);
    expect(useConversationStore.getState().searchTarget?.loading).toBe(false);
  });

  it("lets a newer target share a pending page without an older target stealing focus", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    const older = deferred<SessionDetail>();
    vi.mocked(sessionsApi.getOlder).mockReturnValueOnce(older.promise);
    const first = useConversationStore.getState().openMessage("paged", "old:user");
    const second = useConversationStore.getState().openMessage("paged", "old:assistant");
    older.resolve(historyPage(["old"], null));
    expect(await first).toBe(false);
    expect(await second).toBe(true);
    expect(sessionsApi.getOlder).toHaveBeenCalledOnce();
    expect(useConversationStore.getState().searchTarget).toMatchObject({
      anchorEventUuid: "old:assistant", loading: false,
    });
  });

  it("discards a pending page after leaving the session", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    await useConversationStore.getState().openSession("paged");
    const older = deferred<SessionDetail>();
    vi.mocked(sessionsApi.getOlder).mockReturnValueOnce(older.promise);
    const opening = useConversationStore.getState().openMessage("paged", "old:user");
    mockGet.mockResolvedValueOnce(sessionDetail("other", "other"));
    await useConversationStore.getState().openSession("other");
    older.resolve(historyPage(["old"], null));
    expect(await opening).toBe(false);
    expect(useConversationStore.getState().currentSessionId).toBe("other");
    expect(firstText()).toBe("other");
    expect(useConversationStore.getState().searchTarget).toBeNull();
  });

  it("settles missing anchors at the end of history without a full-history fallback", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    vi.mocked(sessionsApi.getOlder).mockResolvedValueOnce(historyPage(["middle"], "middle:user"))
      .mockResolvedValueOnce(historyPage(["old"], null));
    await useConversationStore.getState().openMessage("paged", "deleted");
    expect(sessionsApi.getOlder).toHaveBeenCalledTimes(2);
    expect(useConversationStore.getState().searchTarget).toMatchObject({ anchorEventUuid: "deleted", loading: false });
  });

  it("settles a failed older-page request without losing visible messages", async () => {
    mockGet.mockResolvedValueOnce(historyPage(["new"], "new:user"));
    vi.mocked(sessionsApi.getOlder).mockRejectedValueOnce(new Error("offline"));
    await useConversationStore.getState().openMessage("paged", "old:user");
    expect(useConversationStore.getState().messages).toHaveLength(2);
    expect(useConversationStore.getState().searchTarget?.loading).toBe(false);
  });
});

function runSnapshot(
  runId: string,
  sessionId: string,
  status: RunSnapshot["status"],
  version: number,
  outcome: RunSnapshot["outcome"] = null,
): RunSnapshot {
  return {
    run_id: runId,
    session_id: sessionId,
    status,
    outcome,
    reason_code: "",
    channel: "text",
    origin: "ag_ui",
    control_scope: "desktop_text",
    created_at: "2026-07-25T00:00:00Z",
    started_at: "2026-07-25T00:00:00Z",
    finished_at: status === "terminal" ? "2026-07-25T00:00:01Z" : null,
    version,
  };
}

function keepDesktopRunActive() {
  isTauriMock.mockReturnValue(true);
  mockRunGet.mockImplementation(async (runId) => {
    const sessionId = useConversationStore.getState().runSnapshots[runId]?.session_id
      ?? useConversationStore.getState().currentSessionId!;
    return runSnapshot(runId, sessionId, "running", 1);
  });
}

function firstText() {
  const block = useConversationStore.getState().messages[0]?.blocks[0];
  return block?.kind === "text" ? block.text : "";
}

function messageTexts() {
  return useConversationStore
    .getState()
    .messages.map((message) =>
      message.blocks
        .filter((block) => block.kind === "text")
        .map((block) => (block.kind === "text" ? block.text : ""))
        .join("\n\n"),
    );
}

beforeEach(() => {
  vi.clearAllMocks();
  resetConversationCoordinatorsForTests();
  isTauriMock.mockReturnValue(false);
  mockGet.mockReset();
  vi.mocked(sessionsApi.getOlder).mockReset();
  mockGetApprovalMode.mockReset();
  mockUpdateApprovalMode.mockReset();
  mockRunCancel.mockReset();
  mockRunList.mockReset().mockResolvedValue({ runs: [] });
  mockSubmit.mockReset().mockImplementation(async (input) => inputReceipt(input));
  mockReceipt.mockReset().mockRejectedValue({ status: 404 });
  mockJournal.mockReset().mockImplementation(async (runId) => journal(runId, []));
  vi.stubGlobal("window", {
    __AGENT_FRIEND_SETTINGS__: {
      chatModel: { provider: "kimi", model: "kimi/kimi-k2.5" },
    },
  });
  useConversationStore.setState({
    currentSessionId: null,
    currentModel: "kimi/kimi-k2.5",
    currentReasoningPreset: "none",
    approvalMode: "per_request",
    approvalModeVersion: 0,
    approvalModeChanging: false,
    messages: [],
    historyLoading: false,
    historyLoadSeq: 0,
    syncRefreshSeq: 0,
    modelSwitching: false,
    modelSwitchTarget: null,
    editingMessage: null,
    pendingEditRuns: {},
    sessionViews: {},
    runSnapshots: {},
    runtimeInstanceId: null,
    runCalibrationPhase: "ready",
    runFence: emptySnapshotFence(),
    viewAccessedAt: {},
    stopRequestsByRun: {},
    unreadRunOutcomeBySession: {},
    detachedSessionId: null,
    searchTarget: null,
  });
  useConversationStore.getState().newSession();
  mockRunGet.mockImplementation(async (runId) => {
    const current = useConversationStore.getState().runSnapshots[runId];
    return runSnapshot(
      runId,
      current?.session_id ?? useConversationStore.getState().currentSessionId ?? "",
      "terminal",
      Math.max(3, (current?.version ?? 0) + 1),
      "completed",
    );
  });
  useDraftStore.setState({ workspaces: {}, submissions: {} });
  useRuntimeCredentialStore.setState({ groups: [], error: null, loading: false });
  setModelCatalogForTests(null);
  mockSetLastChatSessionId.mockClear();
  mockValidateModel.mockImplementation(async (configOrModel) => {
    const runtimeConfig = typeof configOrModel === "string"
      ? { model: configOrModel, reasoningPreset: "none" }
      : configOrModel;
    return { model: runtimeConfig.model, available: true, runtimeConfig };
  });
  mockUpdateRuntimeConfig.mockImplementation(async (sessionId, runtimeConfig) => ({
    sessionId,
    runtimeConfig,
  }));
  mockGetApprovalMode.mockImplementation(async (sessionId) => ({
    session_id: sessionId,
    approval_mode: "per_request",
    approval_mode_version: 0,
  }));
  mockUpdateApprovalMode.mockImplementation(async (sessionId, mode, expectedVersion) => ({
    session_id: sessionId,
    approval_mode: mode,
    approval_mode_version: expectedVersion + 1,
  }));
});

describe("conversation store · session approval mode", () => {
  it("starts fresh chats in automatic review and sends that choice on the first turn", async () => {
    setModelCatalogForTests(KIMI_REASONING_CATALOG);
    window.__AGENT_FRIEND_SETTINGS__ = { chatModel: { provider: "kimi", model: "kimi/kimi-k2.6" } };
    useConversationStore.setState({ currentSessionId: "previous-chat", sessionViews: {} });
    useConversationStore.getState().newSession();
    expect(useConversationStore.getState().approvalMode).toBe("auto_review");
    await finishAcceptedSend(useConversationStore.getState().send("hello"));
    expect(mockSubmit).toHaveBeenCalledWith(
      expect.objectContaining({ initialApprovalMode: "auto_review" }),
    );
  });

  it("stages the risky mode before the first message and bootstraps it with the run", async () => {

    await expect(
      useConversationStore.getState().setApprovalMode("session_auto", true),
    ).resolves.toEqual({ status: "applied", mode: "session_auto", version: 0 });
    expect(mockUpdateApprovalMode).not.toHaveBeenCalled();

    await finishAcceptedSend(useConversationStore.getState().send("hello"));

    expect(mockSubmit).toHaveBeenCalledWith(
      expect.objectContaining({ initialApprovalMode: "session_auto" }),
    );
    expect(mockGetApprovalMode).not.toHaveBeenCalled();
    expect(useConversationStore.getState()).toMatchObject({
      approvalMode: "session_auto",
      approvalModeVersion: 1,
    });
  });

  it("does not stage the risky mode without a fresh acknowledgement", async () => {
    await expect(
      useConversationStore.getState().setApprovalMode("session_auto", false),
    ).resolves.toEqual({
      status: "failed",
      error: {
        friendly: "进入本会话无需授权前必须重新确认风险。",
        code: "approval_risk_acknowledgement_required",
      },
    });
    expect(useConversationStore.getState().approvalMode).toBe("per_request");
  });

  it("restores the persisted risky mode when opening a session", async () => {
    mockGet.mockResolvedValueOnce({
      ...sessionDetail("sid-mode", "history"),
      approval_mode: "session_auto",
      approval_mode_version: 4,
    });

    await useConversationStore.getState().openSession("sid-mode");

    expect(useConversationStore.getState()).toMatchObject({
      approvalMode: "session_auto",
      approvalModeVersion: 4,
    });
  });

  it("uses the current version and explicit acknowledgement when enabling", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-mode", "history"));
    await useConversationStore.getState().openSession("sid-mode");
    mockUpdateApprovalMode.mockResolvedValueOnce({
      session_id: "sid-mode",
      approval_mode: "session_auto",
      approval_mode_version: 1,
    });

    const result = await useConversationStore.getState().setApprovalMode("session_auto", true);

    expect(result).toEqual({ status: "applied", mode: "session_auto", version: 1 });
    expect(mockUpdateApprovalMode).toHaveBeenCalledWith(
      "sid-mode",
      "session_auto",
      0,
      true,
    );
    expect(useConversationStore.getState().approvalMode).toBe("session_auto");
  });

  it("refreshes only the approval mode while a run is active", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-mode", "history"));
    await useConversationStore.getState().openSession("sid-mode");
    useConversationStore.setState({
      runSnapshots: { active: runSnapshot("active", "sid-mode", "running", 2) },
    });
    mockGetApprovalMode.mockResolvedValueOnce({
      session_id: "sid-mode",
      approval_mode: "session_auto",
      approval_mode_version: 3,
    });

    await expect(
      useConversationStore.getState().refreshApprovalMode("sid-mode"),
    ).resolves.toBe("applied");
    expect(useConversationStore.getState()).toMatchObject({
      approvalMode: "session_auto",
      approvalModeVersion: 3,
    });
    expect(isSessionBusy(useConversationStore.getState(), "sid-mode")).toBe(true);
  });

  it("refreshes a cached active session without loading its history again", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-mode", "history"));
    await useConversationStore.getState().openSession("sid-mode");
    useConversationStore.setState({
      runSnapshots: { active: runSnapshot("active", "sid-mode", "running", 2) },
    });
    mockGet.mockClear();
    mockGetApprovalMode.mockClear();
    mockGetApprovalMode.mockResolvedValueOnce({
      session_id: "sid-mode", approval_mode: "session_auto", approval_mode_version: 3,
    });
    await useConversationStore.getState().openSession("sid-mode");
    expect(mockGet).not.toHaveBeenCalled();
    expect(mockGetApprovalMode).toHaveBeenCalledExactlyOnceWith("sid-mode");
    expect(useConversationStore.getState().approvalModeVersion).toBe(3);
  });

  it("keeps a newer mode when the opening history response arrives later", async () => {
    const history = deferred<SessionDetail>();
    mockGet.mockReturnValueOnce(history.promise);
    mockGetApprovalMode.mockResolvedValueOnce({
      session_id: "sid-mode", approval_mode: "session_auto", approval_mode_version: 5,
    });
    const opening = useConversationStore.getState().openSession("sid-mode");
    await Promise.resolve();
    expect(useConversationStore.getState().approvalModeVersion).toBe(5);
    history.resolve({
      ...sessionDetail("sid-mode", "loaded history"),
      approval_mode: "per_request", approval_mode_version: 4,
    });
    await opening;
    expect(firstText()).toBe("loaded history");
    expect(useConversationStore.getState()).toMatchObject({
      approvalMode: "session_auto", approvalModeVersion: 5,
    });
    expect(useConversationStore.getState().sessionViews["sid-mode"]).toMatchObject({
      approvalMode: "session_auto", approvalModeVersion: 5,
    });
  });

  it.each([
    { approval_mode: "per_request" as const, approval_mode_version: 4 },
    { approval_mode: "per_request" as const, approval_mode_version: 5 },
    { approval_mode: "per_request" as const },
    { approval_mode_version: 6 },
    {},
  ])("keeps the mode/version pair during old or incomplete detail refresh: %j", async (fields) => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-mode", "history"));
    await useConversationStore.getState().openSession("sid-mode");
    const history = deferred<SessionDetail>();
    mockGet.mockReturnValueOnce(history.promise);
    const refreshing = useConversationStore.getState().refreshCurrentSession("sid-mode");
    useConversationStore.getState().applyApprovalModeState({
      session_id: "sid-mode", approval_mode: "session_auto", approval_mode_version: 5,
    });
    history.resolve({ ...sessionDetail("sid-mode", "updated history"), revision: 10, ...fields });
    expect(await refreshing).toBe("applied");
    expect(firstText()).toBe("updated history");
    expect(useConversationStore.getState()).toMatchObject({
      approvalMode: "session_auto", approvalModeVersion: 5,
    });
  });

  it("uses the highest same-session version even when only the current state knows it", () => {
    useConversationStore.setState({
      currentSessionId: "sid-mode", sessionViews: {},
      approvalMode: "session_auto", approvalModeVersion: 5,
    });
    useConversationStore.getState().applyApprovalModeState({
      session_id: "sid-mode", approval_mode: "per_request", approval_mode_version: 4,
    });
    expect(useConversationStore.getState()).toMatchObject({
      approvalMode: "session_auto", approvalModeVersion: 5,
    });
  });

  it("does not let an older GET overwrite a successful mode mutation", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-mode", "history"));
    await useConversationStore.getState().openSession("sid-mode");
    const oldRead = deferred<SessionApprovalModeState>();
    mockGetApprovalMode.mockReturnValueOnce(oldRead.promise);
    const reading = useConversationStore.getState().refreshApprovalMode("sid-mode");
    mockUpdateApprovalMode.mockResolvedValueOnce({
      session_id: "sid-mode", approval_mode: "session_auto", approval_mode_version: 5,
    });
    await useConversationStore.getState().setApprovalMode("session_auto", true);
    oldRead.resolve({
      session_id: "sid-mode", approval_mode: "per_request", approval_mode_version: 4,
    });
    await reading;
    expect(useConversationStore.getState()).toMatchObject({
      approvalMode: "session_auto", approvalModeVersion: 5,
    });
  });

  it("invalidates a pending read when a mode mutation fails", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-mode", "history"));
    await useConversationStore.getState().openSession("sid-mode");
    const oldRead = deferred<SessionApprovalModeState>();
    mockGetApprovalMode.mockClear();
    mockGetApprovalMode.mockReturnValueOnce(oldRead.promise).mockResolvedValueOnce({
      session_id: "sid-mode", approval_mode: "session_auto", approval_mode_version: 5,
    });
    const reading = useConversationStore.getState().refreshApprovalMode("sid-mode");
    mockUpdateApprovalMode.mockRejectedValueOnce(new Error("conflict"));
    const mutation = useConversationStore.getState().setApprovalMode("session_auto", true);
    await Promise.resolve();
    expect(mockGetApprovalMode).toHaveBeenCalledTimes(1);
    oldRead.resolve({
      session_id: "sid-mode", approval_mode: "per_request", approval_mode_version: 4,
    });
    expect((await mutation).status).toBe("failed");
    await reading;
    expect(mockGetApprovalMode).toHaveBeenCalledTimes(2);
    expect(useConversationStore.getState().approvalModeVersion).toBe(5);
  });
});

describe("conversation store · cancel lifecycle", () => {
  it("does not let a late settlement read overwrite the original result or stop its successor", async () => {
    const chat = () => useConversationStore.getState();
    const lookup = deferred<RunSnapshot>();
    const run = { ...runSnapshot("old", "s", "running", 2), runtime_instance_id: "owner" };
    useConversationStore.setState({ currentSessionId: "s" });
    chat().applyRunSnapshot(run);
    mockRunCancel.mockRejectedValueOnce({ status: 409, code: "run_finalizing" });
    mockRunGet.mockReturnValueOnce(lookup.promise);
    const stopped = chat().stop();
    await vi.waitFor(() => expect(mockRunGet).toHaveBeenCalledExactlyOnceWith("old"));
    expect(sessionRunPresentation(chat(), "s")).toMatchObject({
      stopPhase: "finalizing", canStop: false, busy: true,
    });
    await expect(chat().stop()).resolves.toBe("finalizing");
    const finished = runSnapshot("old", "s", "terminal", 3, "completed");
    chat().applyRunSnapshot(finished);
    const successor = runSnapshot("next", "s", "running", 1);
    chat().applyRunSnapshot(successor);
    lookup.resolve(runSnapshot("old", "s", "terminal", 4, "cancelled"));
    await stopped;
    chat().applyRunSnapshot(runSnapshot("old", "s", "terminal", 5, "cancelled"));
    expect(mockRunCancel).toHaveBeenCalledExactlyOnceWith("s", "old", "owner");
    expect(chat().runSnapshots.old).toEqual(finished);
    expect(sessionRunPresentation(chat(), "s")).toMatchObject({ run: successor, canStop: true });
    expect(chat().stopRequestsByRun).toEqual({});
  });

  it("releases a finalizing marker after a fresh calibration no longer lists the old execution", async () => {
    const chat = () => useConversationStore.getState();
    const stale = deferred<{ runs: RunSnapshot[] }>();
    mockRunList.mockReturnValueOnce(stale.promise);
    useConversationStore.setState({ currentSessionId: "s" });
    chat().applyRunSnapshot(runSnapshot("old", "s", "running", 2));
    const pending = chat().calibrateRuns();
    mockRunCancel.mockRejectedValueOnce({ status: 409, code: "run_finalizing" });
    mockRunGet.mockRejectedValueOnce({ code: "network" });
    await expect(chat().stop()).resolves.toBe("finalizing");
    stale.resolve({ runs: [] });
    await pending;
    expect(chat().stopRequestsByRun.old).toBe("finalizing");
    const successor = runSnapshot("next", "s", "running", 1);
    mockRunList.mockResolvedValueOnce({ runs: [successor] });
    await chat().calibrateRuns();
    expect(chat().runSnapshots.old).toBeUndefined();
    expect(chat().stopRequestsByRun).toEqual({});
    expect(sessionActiveRun(chat(), "s")).toEqual(successor);
    expect(mockRunCancel).toHaveBeenCalledOnce();
  });

  it.each([
    ["run_finalizing", false],
    ["run_finalizing", true],
    ["already_terminal", false],
  ] as const)("keeps an open continuation stream intact on %s (failed final read %s)", async (result, failedRead) => {
    const chat = () => useConversationStore.getState();
    mockGet.mockResolvedValue({
      session_id: "s", title: "task", persona: "default", model: "test",
      recovery: { sourceRunId: "failed", rootRunId: "failed" },
      events: [
        { type: "user_message", uuid: "user", ts: "2026-09-16T00:00:00Z", payload: { content: "finish" } },
        { type: "run_error", uuid: "error", ts: "2026-09-16T00:00:01Z",
          meta: { run_id: "failed" }, payload: { recoverable: true, message: "failed" } },
      ],
    });
    const release = deferred<void>();
    mockContinueStream.mockImplementation(async function* () {
      await release.promise;
      yield ev({ type: EventType.RUN_FINISHED });
    });
    await chat().openSession("s");
    const continuation = chat().continueToolResult(lastMessage().id);
    const [, runId, options] = mockContinueStream.mock.calls[0];
    const terminal = runSnapshot(runId, "s", "terminal", 4, "completed");
    if (result === "run_finalizing") {
      mockRunCancel.mockRejectedValueOnce({ status: 409, code: result });
      mockRunGet.mockResolvedValueOnce(runSnapshot(runId, "s", "running", 3));
    } else {
      mockRunCancel.mockResolvedValueOnce({ result: "already_terminal", run: terminal });
    }
    try {
      await expect(chat().stop()).resolves.toBe(result === "run_finalizing" ? "finalizing" : "already-terminal");
      expect(options?.signal?.aborted).toBe(false);
      expect(mockRunCancel).toHaveBeenCalledOnce();
      if (result === "already_terminal") expect(chat().runSnapshots[runId]).toEqual(terminal);
    } finally {
      if (failedRead) mockRunGet.mockRejectedValueOnce({ code: "network" });
      else mockRunGet.mockResolvedValueOnce(terminal);
      release.resolve();
      await continuation;
    }
    if (failedRead) {
      expect(sessionRunPresentation(chat(), "s")).toMatchObject({ stopPhase: "finalizing", canStop: false });
      await expect(chat().stop()).resolves.toBe("finalizing");
      expect(mockRunCancel).toHaveBeenCalledOnce();
      chat().applyRunSnapshot(terminal);
    }
    expect(chat().runSnapshots[runId]).toEqual(terminal);
    expect(chat().stopRequestsByRun).toEqual({});
  });

  it("reports the reason and feedback when stop cannot issue a request", async () => {
    const log = vi.spyOn(console, "info").mockImplementation(() => {});
    try {
      for (const [sessionId, calibration, scope, expected] of [
        [null, "ready", null, "no-session"],
        ["s", "ready", null, "no-active-run"],
        ["s", "calibrating", null, "state-changed"],
        ["s", "ready", "voice", "not-controllable"],
      ] as const) {
        useConversationStore.setState({
          currentSessionId: sessionId, runCalibrationPhase: calibration, stopRequestsByRun: {},
          runSnapshots: scope ? { r: { ...runSnapshot("r", "s", "running", 1), control_scope: scope } } : {},
        });
        const outcome = await useConversationStore.getState().stop();
        expect(outcome).toBe(expected);
        expect(STOP_FEEDBACK[outcome]).toBeTruthy();
        expect(log).toHaveBeenLastCalledWith("[run-stop]", expect.objectContaining({ event: "decision", result: expected }));
      }
      expect(mockRunCancel).not.toHaveBeenCalled();
      expect(STOP_FEEDBACK.accepted).toBeNull();
    } finally { log.mockRestore(); }
  });

  it("targets the accepted owner run once and remains busy until its terminal snapshot", async () => {
    keepDesktopRunActive();
    const cancelGate = deferred<CancelRunResponse>();
    mockRunCancel.mockReturnValueOnce(cancelGate.promise);
    const send = accepted(useConversationStore.getState().send("请停下来"));
    await send.completion;
    useConversationStore.getState().applyRunSnapshot(runSnapshot(send.runId, send.sessionId, "running", 2));
    useConversationStore.getState().applyRunEvents(send.sessionId, send.runId, replyEvents(send.runId, send.messageId, "正在工作").slice(0, 2));

    const stop = useConversationStore.getState().stop();
    expect(useConversationStore.getState().stopRequestsByRun[send.runId]).toBe("requesting");
    await expect(useConversationStore.getState().stop()).resolves.toBe("already-pending");
    expect(mockRunCancel).toHaveBeenCalledTimes(1);
    cancelGate.resolve({ result: "accepted", run: runSnapshot(send.runId, send.sessionId, "running", 3) });
    await expect(stop).resolves.toBe("accepted");
    expect(useConversationStore.getState().stopRequestsByRun[send.runId]).toBe("accepted");
    expect(isSessionBusy(useConversationStore.getState(), send.sessionId)).toBe(true);

    useConversationStore.getState().applyRunSnapshot(runSnapshot(send.runId, send.sessionId, "terminal", 4, "cancelled"));
    expect(useConversationStore.getState().stopRequestsByRun[send.runId]).toBeUndefined();
    expect(sessionActiveRun(useConversationStore.getState(), send.sessionId)).toBeNull();
    expect(lastMessage().status).toBe("interrupted");
  });

  it("keeps an accepted input when execution later ends as interrupted", async () => {
    keepDesktopRunActive();
    const send = accepted(useConversationStore.getState().send("主动停止"));
    await expect(send.completion).resolves.toBe("completed");
    useConversationStore.getState().applyRunEvents(send.sessionId, send.runId, replyEvents(send.runId, send.messageId, "部分输出").slice(0, 2));
    useConversationStore.getState().applyRunSnapshot(runSnapshot(send.runId, send.sessionId, "terminal", 3, "cancelled"));
    expect(useConversationStore.getState().messages.find((message) => message.id === send.messageId)).toBeDefined();
    expect(lastMessage().status).toBe("interrupted");
    expect(lastMessage().error).toBeUndefined();
  });

  it("取消 API 失败时保留意图，缺失的校准列表不代表拒绝", async () => {
    useConversationStore.setState({
      currentSessionId: "sid-cancel-failed",
      runSnapshots: {
        "run-cancel-failed": runSnapshot(
          "run-cancel-failed",
          "sid-cancel-failed",
          "running",
          2,
        ),
      },
    });
    mockRunCancel.mockRejectedValueOnce(new Error("bridge offline"));

    await expect(useConversationStore.getState().stop()).resolves.toBe("pending");

    expect(useConversationStore.getState().stopRequestsByRun).toEqual({ "run-cancel-failed": "requesting" });
    mockRunCancel.mockRejectedValueOnce({ code: "run_not_found" });
    await useConversationStore.getState().calibrateRuns();
    expect(mockRunList).toHaveBeenCalledWith(true);
    expect(useConversationStore.getState().runSnapshots["run-cancel-failed"].status).toBe("running");
  });

  it("明确 runtime 身份失效后不再声称取消意图仍被保留", async () => {
    useConversationStore.setState({
      currentSessionId: "sid-old-runtime",
      runSnapshots: {
        "run-old-runtime": {
          ...runSnapshot("run-old-runtime", "sid-old-runtime", "running", 2),
          runtime_instance_id: "runtime-old",
        },
      },
    });
    mockRunCancel.mockRejectedValueOnce({ code: "run_runtime_mismatch" });
    await expect(useConversationStore.getState().stop()).resolves.toBe("state-changed");
    expect(useConversationStore.getState().stopRequestsByRun).toEqual({});
    expect(mockRunList).toHaveBeenCalledWith(true);
  });

  it("ignores a stale running snapshot after a terminal push", async () => {
    const stalePull = deferred<RunSnapshot>();
    mockRunGet.mockReturnValueOnce(stalePull.promise);
    const send = accepted(useConversationStore.getState().send("测试终态竞态"));
    await send.completion;
    await vi.waitFor(() => expect(mockRunGet).toHaveBeenCalledWith(send.runId));
    useConversationStore.getState().applyRunSnapshot(runSnapshot(send.runId, send.sessionId, "terminal", 4, "cancelled"));
    stalePull.resolve(runSnapshot(send.runId, send.sessionId, "running", 3));
    await stalePull.promise;
    await Promise.resolve();
    expect(useConversationStore.getState().runSnapshots[send.runId].version).toBe(4);
    expect(isSessionBusy(useConversationStore.getState(), send.sessionId)).toBe(false);
  });

  it("终态先于取消响应到达时不会被旧响应重新写回取消中", async () => {
    const cancelGate = deferred<CancelRunResponse>();
    mockRunCancel.mockReturnValueOnce(cancelGate.promise);
    useConversationStore.setState({
      currentSessionId: "sid-race",
      runSnapshots: {
        "run-race": runSnapshot("run-race", "sid-race", "running", 2),
      },
    });

    const stopPromise = useConversationStore.getState().stop();
    useConversationStore.getState().applyRunSnapshot(
      runSnapshot("run-race", "sid-race", "terminal", 3, "cancelled"),
    );
    cancelGate.resolve({
      result: "accepted",
      run: runSnapshot("run-race", "sid-race", "running", 2),
    });

    await expect(stopPromise).resolves.toBe("accepted");
    expect(useConversationStore.getState().runSnapshots["run-race"].status).toBe("terminal");
    expect(sessionActiveRun(useConversationStore.getState(), "sid-race")).toBeNull();
    expect(useConversationStore.getState().stopRequestsByRun["run-race"]).toBeUndefined();
    expect(isSessionBusy(useConversationStore.getState(), "sid-race")).toBe(false);
  });

  it("低版本 terminal 不会中断更高版本的同 run 或清除取消请求", () => {
    useConversationStore.setState({
      currentSessionId: "sid-versioned",
      runSnapshots: {
        "run-versioned": runSnapshot("run-versioned", "sid-versioned", "running", 4),
      },
      stopRequestsByRun: { "run-versioned": "accepted" },
    });

    useConversationStore.getState().applyRunSnapshot(
      runSnapshot("run-versioned", "sid-versioned", "terminal", 3, "cancelled"),
    );

    expect(sessionActiveRun(useConversationStore.getState(), "sid-versioned")?.run_id)
      .toBe("run-versioned");
    expect(useConversationStore.getState().stopRequestsByRun["run-versioned"])
      .toBe("accepted");
  });
});

it("vetoes a prepared update before posting a new message and resumes after release", async () => {
  const veto = vi.fn();
  const resume = reserveSubmissions(performance.now() + 25_000, veto);
  try {
    expect(useConversationStore.getState().send("新消息")).toEqual({ accepted: false, reason: "busy" });
    expect(veto).toHaveBeenCalledOnce();
    expect(mockSubmit).not.toHaveBeenCalled();
    expect(hasPendingChatInputs()).toBe(false);
  } finally {
    resume();
  }
  keepDesktopRunActive();
  await finishAcceptedSend(useConversationStore.getState().send("新消息"));
  expect(mockSubmit).toHaveBeenCalledOnce();
});

describe("conversation store · presentation ownership", () => {
  it("renders a single desktop reply from push without opening an execution observer", async () => {
    keepDesktopRunActive();
    const send = accepted(useConversationStore.getState().send("只显示一次"));
    expect(hasPendingChatInputs()).toBe(true);
    await expect(send.completion).resolves.toBe("completed");
    expect(hasPendingChatInputs()).toBe(false);
    useConversationStore.getState().applyRunEvents(send.sessionId, send.runId, replyEvents(send.runId, send.messageId, "由 run_event 投影"));
    expect(messageTexts().filter(Boolean)).toEqual(["只显示一次", "由 run_event 投影"]);
    expect(useConversationStore.getState().messages.filter((message) => message.role === "assistant")).toHaveLength(1);
    expect(mockJournal).not.toHaveBeenCalled();
  });
});

describe("conversation store · 错误状态兜底 (AC-M3.4)", () => {
  it("offers recovery when receipt lookup fails without exposing transport details", async () => {
    mockSubmit.mockRejectedValue(new Error("POST input failed: http 503"));
    mockReceipt.mockRejectedValue(new Error("GET receipt failed: http 503"));
    const send = accepted(useConversationStore.getState().send("在吗"));
    await expect(send.completion).resolves.toBe("failed");
    const user = useConversationStore.getState().messages.find((message) => message.id === send.messageId)!;
    expect(user.inputDelivery).toBe("unknown");
    expect(hasPendingChatInputs()).toBe(true);
    expect(user.error ?? "").not.toMatch(TECH_LEAK);
    expect(user.blocks).toMatchObject([{ kind: "text", text: "在吗" }]);
  });

  it("uses the friendly error text and code from the authoritative execution", async () => {
    keepDesktopRunActive();
    const send = accepted(useConversationStore.getState().send("hi"));
    await send.completion;
    const message = "模型服务这会儿过载了，这轮没有生成完整回答。稍后可以重试。";
    useConversationStore.getState().applyRunEvents(send.sessionId, send.runId, [
      ...replyEvents(send.runId, send.messageId, "正在查询").slice(0, 2),
      { type: "run_error", message, code: "rate_limit", assistant_segment_id: `segment-${send.messageId}` },
    ]);
    useConversationStore.getState().applyRunSnapshot({
      ...runSnapshot(send.runId, send.sessionId, "terminal", 3, "failed"), reason_code: "rate_limit",
    });
    expect(lastMessage()).toMatchObject({ status: "error", error: message, errorCode: "rate_limit" });
    expect(lastMessage().error!).not.toMatch(TECH_LEAK);
  });

  it("auth_failed uses the revision captured before the request", async () => {
    setModelCatalogForTests({
      schemaVersion: 1,
      catalogRevision: "test",
      providers: [{
        id: "deepseek",
        label: "DeepSeek",
        credentialGroup: "deepseek",
        defaultChatModel: "deepseek/deepseek-v4-flash",
        defaultMemoryModel: "deepseek/deepseek-v4-pro",
        models: [{
          id: "deepseek/deepseek-v4-flash",
          label: "DeepSeek Flash",
          routeId: "deepseek:test",
          transportProfile: "openai-compatible",
          processingProfile: "text-only-v1",
          capabilities: {
            inputModalities: ["text"],
            acceptedMediaTypes: [],
            maxAttachmentBytes: 0,
            maxTotalAttachmentBytes: 0,
            maxAttachmentsPerTurn: 0,
            attachments: false,
            toolCalling: true,
            parallelToolCalls: true,
            structuredOutput: false,
            multimodalToolResults: false,
            reasoningReplay: false,
          },
        }],
      }],
    });
    const reportAuthFailure = vi
      .fn()
      .mockResolvedValue({ group: "deepseek", validation: "invalid" });
    useRuntimeCredentialStore.setState({
      groups: [
        {
          group: "deepseek",
          items: [],
          configured: true,
          partiallyConfigured: false,
          missingRequiredFields: [],
          validation: "valid",
          credentialRevision: "revision-at-request-start",
          effect: "restartBridge",
          operation: { phase: "idle", persisted: true, applied: true },
        },
      ],
      reportAuthFailure,
    });
    useConversationStore.setState({ currentModel: "deepseek/deepseek-v4-flash" });
    keepDesktopRunActive();
    const send = accepted(useConversationStore.getState().send("hi"));
    await send.completion;
    useRuntimeCredentialStore.setState((state) => ({ groups: state.groups.map((group) => ({
      ...group, credentialRevision: "revision-after-input",
    })) }));
    useConversationStore.getState().applyRunSnapshot({
      ...runSnapshot(send.runId, send.sessionId, "terminal", 3, "failed"), reason_code: "auth_failed",
    });

    expect(reportAuthFailure).toHaveBeenCalledWith(
      "deepseek",
      "revision-at-request-start",
    );
  });

  it("历史会话加载失败 → 拟人兜底，不漏技术细节", async () => {
    mockGet.mockRejectedValue({ friendly: "x", code: "network" });

    await useConversationStore.getState().openSession("sid-1");

    const m = lastMessage();
    expect(m.status).toBe("error");
    expect(m.error!).not.toMatch(TECH_LEAK);
  });

  it("自动恢复历史会话失败时回到首页态", async () => {
    mockGet.mockRejectedValue({ friendly: "x", code: "http_error" });

    const ok = await useConversationStore
      .getState()
      .openSession("sid-missing", { failureMode: "home", remember: false });

    expect(ok).toBe(false);
    expect(useConversationStore.getState().currentSessionId).toBeNull();
    expect(useConversationStore.getState().historyLoading).toBe(false);
    expect(useConversationStore.getState().messages).toEqual([]);
    expect(mockSetLastChatSessionId).not.toHaveBeenCalled();
  });

  it("历史冲突失败解除输入锁定，再次打开成功后移除错误占位", async () => {
    mockGet.mockRejectedValueOnce({ code: "history_changed" });
    await expect(useConversationStore.getState().openSession("sid-1")).resolves.toBe(false);
    expect(useConversationStore.getState().historyLoading).toBe(false);
    expect(lastMessage().status).toBe("error");

    const retry = deferred<SessionDetail>();
    mockGet.mockReturnValueOnce(retry.promise);
    const opening = useConversationStore.getState().openSession("sid-1");
    expect(useConversationStore.getState().historyLoading).toBe(true);
    retry.resolve(sessionDetail("sid-1", "恢复的历史"));
    await expect(opening).resolves.toBe(true);
    expect(useConversationStore.getState().historyLoading).toBe(false);
    expect(firstText()).toBe("恢复的历史");
    expect(useConversationStore.getState().messages.some((message) => message.status === "error")).toBe(false);
  });

  it("进入和清空会话时同步可恢复 UI 指针", async () => {
    mockGet.mockResolvedValue(sessionDetail("sid-1", "历史消息"));

    await useConversationStore.getState().openSession("sid-1");

    expect(mockSetLastChatSessionId).toHaveBeenLastCalledWith("sid-1");

    useConversationStore.getState().newSession();

    expect(mockSetLastChatSessionId).toHaveBeenLastCalledWith(null);
  });

  it("does not navigate a confirmed first receipt to a recreated session", async () => {
    vi.mocked(sessionsApi.composer).mockResolvedValueOnce({
      session_id: "first", model: "test", reasoningPreset: "none", read_only: false,
      created_at: "replacement", supports_input_target: true, navigation_visible: true,
      approval_mode: "per_request", approval_mode_version: 0,
    });
    const opened = await useConversationStore.getState().openSession("first", { expectedCreatedAt: "original" });
    expect(opened).toBe(false);
    expect(useConversationStore.getState().currentSessionId).toBeNull();
    expect(mockGet).not.toHaveBeenCalled();
    expect(mockSetLastChatSessionId).not.toHaveBeenCalled();
  });

  it("keeps a newer new-chat choice while validating the first receipt's destination", async () => {
    const pending = deferred<Awaited<ReturnType<typeof sessionsApi.composer>>>();
    vi.mocked(sessionsApi.composer).mockReturnValueOnce(pending.promise);
    const opening = useConversationStore.getState().openSession("first", { expectedCreatedAt: "original" });
    useConversationStore.getState().newSession();
    pending.resolve({
      session_id: "first", model: "test", reasoningPreset: "none", read_only: false,
      created_at: "original", supports_input_target: true, navigation_visible: true,
      approval_mode: "per_request", approval_mode_version: 0,
    });
    expect(await opening).toBe(false);
    expect(mockGet).not.toHaveBeenCalled();
    expect(useConversationStore.getState().currentSessionId).toBeNull();
  });

  it("resumes an interrupted startup restore after opening a notification fails", async () => {
    const old = { kind: "existing", sessionId: "old", createdAt: "original" } as const;
    selectStartupChatTarget(old, "old");
    useConversationStore.setState({ currentSessionId: "old", historyLoading: true });
    mockGet.mockRejectedValueOnce(new Error("notification target gone"));
    const opened = await useConversationStore.getState().openSession("other", { failureMode: "previous" });
    expect(opened).toBe(false);
    expect(useConversationStore.getState().currentSessionId).toBe("old");
    expect(useStartupChatTargetStore.getState()).toMatchObject({ target: old, restoringSessionId: "old" });
  });

  it("从归档搜索结果打开消息时保持 detached，并提交稳定事件锚点", async () => {
    mockGet.mockResolvedValue(sessionDetail("sid-archived", "归档历史"));
    const result: SessionMessageSearchResult = {
      result_id: "message:sid-archived:a-anchor",
      kind: "message",
      session_id: "sid-archived",
      session_title: "归档对话",
      archived: true,
      role: "assistant",
      occurred_at: "2026-08-05T00:00:00Z",
      anchor_event_uuid: "a-anchor",
      matched_field: "content",
      segments: [{ text: "关键词", matched: true }],
    };

    const opened = await useConversationStore.getState().openSearchResult(result, "关键词");

    expect(opened).toBe(true);
    expect(useConversationStore.getState().currentSessionId).toBe("sid-archived");
    expect(useConversationStore.getState().detachedSessionId).toBe("sid-archived");
    expect(useConversationStore.getState().searchTarget).toMatchObject({
      sessionId: "sid-archived",
      anchorEventUuid: "a-anchor",
      query: "关键词",
    });
    expect(mockSetLastChatSessionId).not.toHaveBeenCalled();
  });

  it("搜索结果在打开失败时恢复此前会话，不用错误页覆盖它", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-current", "当前历史"));
    await useConversationStore.getState().openSession("sid-current");
    mockGet.mockRejectedValueOnce(new Error("deleted"));
    const result: SessionMessageSearchResult = {
      result_id: "message:sid-deleted:u-1",
      kind: "message",
      session_id: "sid-deleted",
      session_title: "已删除",
      archived: false,
      role: "user",
      occurred_at: "2026-08-05T00:00:00Z",
      anchor_event_uuid: "u-1",
      matched_field: "content",
      segments: [{ text: "needle", matched: true }],
    };

    const opened = await useConversationStore.getState().openSearchResult(result, "needle");

    expect(opened).toBe(false);
    expect(useConversationStore.getState().currentSessionId).toBe("sid-current");
    expect(firstText()).toBe("当前历史");
    expect(useConversationStore.getState().searchTarget).toBeNull();
  });

  it("历史会话加载期间暴露 loading，完成后复位并渲染历史消息", async () => {
    const beforeSeq = useConversationStore.getState().historyLoadSeq;
    const pending = deferred<SessionDetail>();
    mockGet.mockReturnValueOnce(pending.promise);

    const open = useConversationStore.getState().openSession("sid-1");

    expect(useConversationStore.getState().currentSessionId).toBe("sid-1");
    expect(useConversationStore.getState().historyLoading).toBe(true);
    expect(useConversationStore.getState().messages).toEqual([]);

    pending.resolve(sessionDetail("sid-1", "历史消息"));
    await open;

    expect(useConversationStore.getState().historyLoading).toBe(false);
    expect(useConversationStore.getState().historyLoadSeq).toBe(beforeSeq + 1);
    expect(firstText()).toBe("历史消息");
  });

  it("快速切换历史会话时，旧请求返回不能覆盖当前会话", async () => {
    const beforeSeq = useConversationStore.getState().historyLoadSeq;
    const slow = deferred<SessionDetail>();
    const fast = deferred<SessionDetail>();
    mockGet.mockImplementation((sessionId) =>
      sessionId === "sid-a" ? slow.promise : fast.promise,
    );

    const openA = useConversationStore.getState().openSession("sid-a");
    const openB = useConversationStore.getState().openSession("sid-b");

    fast.resolve(sessionDetail("sid-b", "B 的历史"));
    await openB;

    expect(useConversationStore.getState().currentSessionId).toBe("sid-b");
    expect(useConversationStore.getState().historyLoading).toBe(false);
    expect(useConversationStore.getState().historyLoadSeq).toBe(beforeSeq + 1);
    expect(firstText()).toBe("B 的历史");

    slow.resolve(sessionDetail("sid-a", "A 的历史"));
    await openA;

    expect(useConversationStore.getState().currentSessionId).toBe("sid-b");
    expect(useConversationStore.getState().historyLoading).toBe(false);
    expect(useConversationStore.getState().historyLoadSeq).toBe(beforeSeq + 1);
    expect(firstText()).toBe("B 的历史");
  });

  it("applies journal text to the web view and settles execution after the durable receipt", async () => {
    mockJournal.mockImplementation(async (runId, afterSeq) => {
      const input = mockSubmit.mock.calls[0]![0];
      return journal(runId, replyEvents(runId, input.messageId, "你好"), afterSeq);
    });
    const send = accepted(useConversationStore.getState().send("hi"));
    await expect(send.completion).resolves.toBe("completed");
    await vi.waitFor(() => expect(messageTexts().filter(Boolean)).toEqual(["hi", "你好"]));
    await vi.waitFor(() => expect(lastMessage().status).toBe("complete"));
    expect(mockSetLastChatSessionId).toHaveBeenCalledWith(send.sessionId);
  });

  it("updates a live assistant's displayed time to its authoritative finish time", async () => {
    keepDesktopRunActive();
    vi.useFakeTimers();
    try {
      const sentAt = "2026-08-27T01:00:00.000Z";
      const finishedAt = "2026-08-27T01:00:08.000Z";
      vi.setSystemTime(new Date(sentAt));
      const send = accepted(useConversationStore.getState().send("开始"));
      await send.completion;
      vi.setSystemTime(new Date(finishedAt));
      useConversationStore.getState().applyRunEvents(send.sessionId, send.runId, replyEvents(send.runId, send.messageId, "完成"));
      useConversationStore.getState().applyRunSnapshot({
        ...runSnapshot(send.runId, send.sessionId, "terminal", 4, "completed"), finished_at: finishedAt,
      });
      const [user, assistant] = useConversationStore.getState().messages;
      expect(user.createdAt).toBe(sentAt);
      expect(assistant.createdAt).toBe(finishedAt);
    } finally { vi.useRealTimers(); }
  });

  it("shows user text before the durable receipt and settles the send before execution finishes", async () => {
    keepDesktopRunActive();
    const gate = deferred<InputReceipt>();
    mockSubmit.mockReturnValueOnce(gate.promise);
    const send = accepted(useConversationStore.getState().send("立即发送"));
    expect(messageTexts()).toContain("立即发送");
    await vi.waitFor(() => expect(mockSubmit).toHaveBeenCalledTimes(1));
    expect(useConversationStore.getState().messages.find((m) => m.id === send.messageId)?.inputDelivery).toBe("submitting");
    gate.resolve(inputReceipt(mockSubmit.mock.calls[0]![0]));
    await expect(send.completion).resolves.toBe("completed");
    expect(isSessionBusy(useConversationStore.getState(), send.sessionId)).toBe(true);
  });

  it("rejects empty input but accepts another user message during execution", async () => {
    keepDesktopRunActive();
    expect(useConversationStore.getState().send("   ")).toEqual({ accepted: false, reason: "empty" });
    const first = accepted(useConversationStore.getState().send("第一条"));
    await first.completion;
    mockSubmit.mockImplementationOnce(async (input) => inputReceipt(input, first.runId));
    const next = accepted(useConversationStore.getState().send("第二条"));
    expect(messageTexts().filter(Boolean)).toEqual(["第一条", "第二条"]);
    await expect(next.completion).resolves.toBe("completed");
    expect(next.messageId).not.toBe(first.messageId);
    expect(mockSubmit).toHaveBeenCalledTimes(2);
  });

  it("routes interleaved execution updates to their own session views", async () => {
    keepDesktopRunActive();
    const first = accepted(useConversationStore.getState().send("A"));
    await first.completion;
    useConversationStore.getState().newSession();
    useConversationStore.setState({ currentReasoningPreset: "none" });
    const second = accepted(useConversationStore.getState().send("B"));
    await second.completion;
    expect(second.sessionId).not.toBe(first.sessionId);
    for (const [input, text] of [[second, "B reply"], [first, "A reply"]] as const) {
      useConversationStore.getState().applyRunEvents(input.sessionId, input.runId, replyEvents(input.runId, input.messageId, text));
    }
    const views = useConversationStore.getState().sessionViews;
    expect(views[first.sessionId].messages.at(-1)?.blocks).toMatchObject([{ text: "A reply" }]);
    expect(views[second.sessionId].messages.at(-1)?.blocks).toMatchObject([{ text: "B reply" }]);
    expect(messageTexts().filter(Boolean)).toEqual(["B", "B reply"]);
  });

  it("preserves a rejected input as a recoverable user message", async () => {
    mockSubmit.mockRejectedValueOnce({ status: 409, code: "target_session_archived", friendly: "会话已归档。" });
    const send = accepted(useConversationStore.getState().send("保留这条"));
    await expect(send.completion).resolves.toBe("rejected");
    expect(useConversationStore.getState().messages.find((m) => m.id === send.messageId)).toMatchObject({
      role: "user", inputDelivery: "rejected", blocks: [{ text: "保留这条" }],
    });
  });

  it("recovers a broken receipt connection using the submitted identity", async () => {
    mockSubmit.mockRejectedValue(new Error("connection reset"));
    mockReceipt.mockImplementation(async (input) => inputReceipt(input, "existing-owner"));
    const send = accepted(useConversationStore.getState().send("继续后台运行"));
    await expect(send.completion).resolves.toBe("completed");
    expect(mockReceipt).toHaveBeenCalledWith(mockSubmit.mock.calls[0]![0]);
    expect(useConversationStore.getState().messages.filter((m) => m.id === send.messageId)).toHaveLength(1);
    expect(mockSubmit).toHaveBeenCalledTimes(1);
  });

  it("打开历史会话时优先投影 active_events", async () => {
    mockGet.mockResolvedValue({
      session_id: "sid-1",
      title: "sid-1",
      persona: "default",
      model: "test",
      events: [
        {
          type: "user_message",
          uuid: "old-user",
          ts: "2026-06-10T00:00:00Z",
          payload: { content: "旧问题" },
        },
      ],
      active_events: [
        {
          type: "user_message",
          uuid: "new-user",
          ts: "2026-06-10T00:00:01Z",
          payload: { content: "新问题" },
        },
      ],
    });

    await useConversationStore.getState().openSession("sid-1");

    expect(firstText()).toBe("新问题");
  });

  it("打开历史会话时支持 active-only 详情响应", async () => {
    mockGet.mockResolvedValue({
      session_id: "sid-active-only",
      title: "sid-active-only",
      persona: "default",
      model: "test",
      active_events: [
        {
          type: "assistant_message",
          uuid: "active-assistant",
          ts: "2026-06-10T00:00:00Z",
          payload: { content: "只返回有效事件", partial: false },
        },
      ],
    });

    await useConversationStore.getState().openSession("sid-active-only");

    expect(firstText()).toBe("只返回有效事件");
  });

  it.each([false, true])("编辑重发后恢复 active projection，保护较新授权=%s", async (newerMode) => {
    mockGet
      .mockResolvedValueOnce({
        session_id: "sid-1",
        title: "sid-1",
        persona: "default",
        model: "test",
        events: [
          {
            type: "user_message",
            uuid: "old-user",
            ts: "2026-06-10T00:00:00Z",
            payload: { content: "旧问题" },
          },
          {
            type: "assistant_message",
            uuid: "old-assistant",
            ts: "2026-06-10T00:00:01Z",
            payload: { content: "旧回答", partial: false },
          },
        ],
      })
      .mockResolvedValueOnce({
        session_id: "sid-1",
        title: "sid-1",
        persona: "default",
        model: "test",
        events: [],
        ...(newerMode ? { approval_mode: "per_request" as const, approval_mode_version: 4 } : {}),
        active_events: [
          {
            type: "user_message",
            uuid: "new-user",
            ts: "2026-06-10T00:00:02Z",
            payload: { content: "新问题" },
          },
          {
            type: "assistant_message",
            uuid: "new-assistant",
            ts: "2026-06-10T00:00:03Z",
            payload: { content: "新回答", partial: false },
          },
        ],
      });
    mockEditStream.mockImplementation(async function* (_input, opts) {
      opts?.onAdmitted?.();
      if (newerMode) {
        useConversationStore.getState().applyApprovalModeState({
          session_id: "sid-1", approval_mode: "session_auto", approval_mode_version: 5,
        });
      }
      yield ev({ type: EventType.RUN_FINISHED, threadId: "sid-1", runId: "r" });
    });

    await useConversationStore.getState().openSession("sid-1");
    const oldUserId = useConversationStore.getState().messages[0]?.id;
    expect(oldUserId).toBeTruthy();
    expect(useConversationStore.getState().beginEditingMessage(oldUserId!)).toBe(true);
    await useConversationStore.getState().editResendLatest("新问题", [], []);

    expect(mockEditStream).toHaveBeenCalledWith(
      {
        sessionId: "sid-1",
        runId: expect.any(String),
        text: "新问题",
        expectedUserMessageId: "old-user",
        expectedUserContent: "旧问题",
        originalReferences: [],
        attachments: [],
      },
      expect.objectContaining({
        signal: expect.any(AbortSignal),
        onAdmitted: expect.any(Function),
      }),
    );
    expect(mockGet).toHaveBeenCalledTimes(2);
    expect(messageTexts()).toEqual(["新问题", "新回答"]);
    if (newerMode) {
      expect(useConversationStore.getState()).toMatchObject({
        approvalMode: "session_auto", approvalModeVersion: 5,
      });
      expect(useConversationStore.getState().sessionViews["sid-1"]).toMatchObject({
        approvalMode: "session_auto", approvalModeVersion: 5,
      });
    }
  });

  it("desktop 编辑重发吸收 admission 前早到的 run_event，不生成第二条助手消息", async () => {
    isTauriMock.mockReturnValue(true);
    const release = deferred<void>();
    mockGet.mockResolvedValueOnce({
      session_id: "sid-1",
      title: "sid-1",
      persona: "default",
      model: "test",
      events: [
        {
          type: "user_message",
          uuid: "old-user",
          ts: "2026-06-10T00:00:00Z",
          payload: { content: "旧问题" },
        },
        {
          type: "assistant_message",
          uuid: "old-assistant",
          ts: "2026-06-10T00:00:01Z",
          payload: { content: "旧回答", partial: false },
        },
      ],
    });
    mockRunGet.mockImplementationOnce(async (runId) =>
      runSnapshot(runId, "sid-1", "terminal", 3, "completed"),
    );
    mockEditStream.mockImplementation((input, opts) => (async function* () {
      useConversationStore.getState().applyRunSnapshot(
        runSnapshot(input.runId, input.sessionId, "running", 2),
      );
      useConversationStore.getState().applyRunEvents(input.sessionId, input.runId, [
        { type: "text_delta", text: "早到的 push 回答" },
      ]);
      opts?.onAdmitted?.();
      await release.promise;
      yield ev({
        type: EventType.RUN_FINISHED,
        threadId: input.sessionId,
        runId: input.runId,
      });
    })());

    await useConversationStore.getState().openSession("sid-1");
    expect(useConversationStore.getState().beginEditingMessage("old-user")).toBe(true);
    const resend = useConversationStore.getState().editResendLatest("新问题", [], []);
    await vi.waitFor(() => expect(mockEditStream).toHaveBeenCalledTimes(1));

    const runId = mockEditStream.mock.calls[0]![0].runId;
    const runMessages = useConversationStore
      .getState()
      .messages.filter((message) => message.runId === runId);
    expect(runMessages).toEqual([
      expect.objectContaining({
        blocks: [expect.objectContaining({ kind: "text", text: "早到的 push 回答" })],
      }),
    ]);
    expect(runMessages[0]!.id).not.toBe(`proactive:${runId}`);
    expect(messageTexts()).toEqual(["新问题", "早到的 push 回答"]);
    expect(useConversationStore.getState().runSnapshots[runId]).toMatchObject({
      status: "running",
      version: 2,
    });

    release.resolve();
    await expect(resend).resolves.toBe("completed");
    expect(useConversationStore.getState().messages.filter(
      (message) => message.runId === runId,
    )).toHaveLength(1);
  });

  it("编辑重发 RUN_ERROR 已落盘时不重复追加临时错误", async () => {
    const errorText = "模型服务这会儿过载了，这轮没有生成完整回答。稍后可以重试。";
    mockGet
      .mockResolvedValueOnce({
        session_id: "sid-1",
        title: "sid-1",
        persona: "default",
        model: "test",
        events: [
          {
            type: "user_message",
            uuid: "old-user",
            ts: "2026-06-10T00:00:00Z",
            payload: { content: "旧问题" },
          },
        ],
      })
      .mockResolvedValueOnce({
        session_id: "sid-1",
        title: "sid-1",
        persona: "default",
        model: "test",
        events: [],
        active_events: [
          {
            type: "user_message",
            uuid: "new-user",
            ts: "2026-06-10T00:00:02Z",
            payload: { content: "新问题" },
          },
          {
            type: "run_error",
            uuid: "run-error",
            ts: "2026-06-10T00:00:03Z",
            payload: { code: "rate_limit", message: errorText, recoverable: true },
          },
        ],
      });
    mockEditStream.mockImplementation(async function* (_input, opts) {
      opts?.onAdmitted?.();
      yield ev({ type: EventType.RUN_ERROR, message: errorText, code: "rate_limit" });
    });

    await useConversationStore.getState().openSession("sid-1");
    const oldUserId = useConversationStore.getState().messages[0]?.id;
    expect(useConversationStore.getState().beginEditingMessage(oldUserId!)).toBe(true);
    await useConversationStore.getState().editResendLatest("新问题", [], []);

    const errors = useConversationStore
      .getState()
      .messages.filter((message) => message.status === "error");
    expect(errors).toHaveLength(1);
    expect(errors[0].error).toBe(errorText);
    expect(errors[0].errorCode).toBe("rate_limit");
  });

  it("admission 失败时保留原消息和完整编辑 workspace", async () => {
    mockGet.mockResolvedValueOnce({
      session_id: "sid-1",
      title: "sid-1",
      persona: "default",
      model: "test",
      events: [
        {
          type: "user_message",
          uuid: "old-user",
          ts: "2026-06-10T00:00:00Z",
          payload: { content: "旧问题" },
        },
      ],
    });
    mockEditStream.mockImplementation(async function* () {
      yield* [];
      throw new StreamAdmissionError("rejected");
    });

    await useConversationStore.getState().openSession("sid-1");
    expect(useConversationStore.getState().beginEditingMessage("old-user")).toBe(true);
    const draftKey = useConversationStore.getState().editingMessage!.draftKey;
    useDraftStore.getState().setText(draftKey, "还要继续改");

    const result = await useConversationStore.getState().editResendLatest(
      "还要继续改",
      [],
      [],
    );

    expect(result).toBe("rejected");
    expect(useConversationStore.getState().editingMessage?.phase).toBe("editing");
    expect(useDraftStore.getState().workspaces[draftKey].text).toBe("还要继续改");
    expect(messageTexts()).toEqual(["旧问题"]);
    expect(isSessionBusy(useConversationStore.getState(), "sid-1")).toBe(false);
  });

  it("does not admit an edit into a replacement runtime from a delayed stream", async () => {
    mockGet.mockResolvedValue({ ...historyPage(["source"], null), session_id: "source" });
    const gate = deferred<void>();
    mockEditStream.mockImplementation((_input, opts) => (async function* () {
      await gate.promise;
      opts?.onAdmitted?.();
      yield ev({ type: EventType.RUN_FINISHED });
    })());
    const chat = () => useConversationStore.getState();
    chat().observeRuntimeIdentity("first");
    await chat().openSession("source");
    expect(chat().beginEditingMessage("source:user")).toBe(true);
    const send = chat().editResendLatest("旧操作", [], []);
    chat().observeRuntimeIdentity("replacement");
    gate.resolve();
    await send;
    expect(chat().pendingEditRuns.source).toBeUndefined();
    expect(chat().runSnapshots).toEqual({});
    expect(mockRunGet).not.toHaveBeenCalled();
    expect(chat().messages[0].id).toBe("source:user");
  });

  it.each(["accepted", "rejected"] as const)(
    "编辑等待期间可以继续输入、切换会话；迟到的 %s 响应只处理原编辑",
    async (outcome) => {
      mockGet.mockImplementation(async (id) => ({
        ...historyPage([id], null), session_id: id,
      }));
      const gate = deferred<void>();
      mockEditStream.mockImplementation((_input, opts) => (async function* () {
        await gate.promise;
        if (outcome === "rejected") throw new StreamAdmissionError("rejected");
        opts?.onAdmitted?.();
        yield ev({ type: EventType.RUN_FINISHED });
      })());
      const chat = () => useConversationStore.getState();
      const drafts = () => useDraftStore.getState();
      await chat().openSession("source");
      expect(chat().beginEditingMessage("source:user")).toBe(true);
      const editKey = chat().editingMessage!.draftKey;
      drafts().setText(editKey, "修改后提交的内容");
      const send = chat().editResendLatest("修改后提交的内容", [], []);
      expect(chat().editingMessage).toBeNull();
      drafts().setText("source", "下一条草稿");
      expect(chat().send("重复发送")).toMatchObject({ accepted: false, reason: "busy" });
      expect(chat().beginEditingMessage("source:user")).toBe(false);
      expect(await chat().openSession("destination")).toBe(true);
      drafts().setText("destination", "另一个会话的草稿");
      expect(chat().beginEditingMessage("destination:user")).toBe(true);
      gate.resolve();
      await expect(send).resolves.toBe(outcome === "rejected" ? "rejected" : "completed");
      expect(chat().currentSessionId).toBe("destination");
      expect(chat().editingMessage?.sessionId).toBe("destination");
      expect(chat().pendingEditRuns.source).toBeUndefined();
      expect(drafts().workspaces.source.text).toBe("下一条草稿");
      expect(drafts().workspaces.destination.text).toBe("另一个会话的草稿");
      if (outcome === "rejected") {
        await chat().openSession("source");
        expect(chat().beginEditingMessage("source:user")).toBe(true);
        expect(drafts().workspaces[editKey].text).toBe("修改后提交的内容");
      }
    },
  );

  it("编辑重发后立即停止时，活跃 run 不用旧 detail 覆盖新分支", async () => {
    mockGet.mockResolvedValueOnce({
      session_id: "sid-1",
      title: "sid-1",
      persona: "default",
      model: "test",
      events: [
        {
          type: "user_message",
          uuid: "old-user",
          ts: "2026-06-10T00:00:00Z",
          payload: { content: "旧问题" },
        },
        {
          type: "assistant_message",
          uuid: "old-assistant",
          ts: "2026-06-10T00:00:01Z",
          payload: { content: "旧回答", partial: false },
        },
      ],
    });

    let admittedRunId = "";
    mockEditStream.mockImplementation((input, opts) => (async function* () {
      admittedRunId = input.runId;
      opts?.onAdmitted?.();
      await new Promise<void>((_resolve, reject) => {
        const signal = opts?.signal;
        if (signal?.aborted) {
          reject(new Error("aborted"));
          return;
        }
        signal?.addEventListener("abort", () => reject(new Error("aborted")), {
          once: true,
        });
      });
      yield ev({ type: EventType.RUN_FINISHED });
    })());

    await useConversationStore.getState().openSession("sid-1");
    expect(useConversationStore.getState().beginEditingMessage("old-user")).toBe(true);
    const resend = useConversationStore.getState().editResendLatest("新问题", [], []);
    await vi.waitFor(() => expect(admittedRunId).not.toBe(""));

    mockRunCancel.mockResolvedValueOnce({
      result: "accepted",
      run: runSnapshot(admittedRunId, "sid-1", "running", 2),
    });
    mockRunGet.mockResolvedValueOnce(runSnapshot(admittedRunId, "sid-1", "running", 2));

    await expect(useConversationStore.getState().stop()).resolves.toBe("accepted");
    await expect(resend).resolves.toBe("interrupted");

    expect(mockGet).toHaveBeenCalledTimes(1);
    expect(messageTexts()).toEqual(["新问题", ""]);
    expect(lastMessage().status).toBe("interrupted");
    expect(isSessionBusy(useConversationStore.getState(), "sid-1")).toBe(true);
    expect(useConversationStore.getState().stopRequestsByRun[admittedRunId]).toBe(
      "accepted",
    );
  });
});

describe("conversation store · continue tool result", () => {
  it.each([
    ["context_compaction_unavailable", "compact_then_resume", "compact_then_resume"],
    ["context_compaction_unavailable", undefined, "compact_then_resume"],
    ["context_compaction_unavailable", "retry", "automatic"],
    ["rate_limit", undefined, "automatic"],
  ] as const)("continues %s / %s using %s and the stopped source run", async (code, action, mode) => {
    mockGet.mockResolvedValue({
      session_id: "sid-1", title: "task", persona: "default", model: "test",
      recovery: { sourceRunId: "failed", rootRunId: "failed" },
      events: [
        { type: "user_message", uuid: "user", ts: "2026-09-16T00:00:00Z", payload: { content: "finish" } },
        { type: "run_error", uuid: "error", ts: "2026-09-16T00:00:01Z", meta: { run_id: "failed" },
          payload: { code, recoverable: true, message: "failed", recovery_action: action } },
      ],
    });
    mockContinueStream.mockImplementation(async function* () {
      yield ev({ type: EventType.RUN_FINISHED });
    });
    await useConversationStore.getState().openSession("sid-1");
    await useConversationStore.getState().continueToolResult(lastMessage().id);
    expect(mockContinueStream).toHaveBeenCalledWith("sid-1", expect.any(String), expect.objectContaining({
      sourceRunId: "failed", recoveryMode: mode, signal: expect.any(AbortSignal),
    }));
    expect(useConversationStore.getState().messages.filter((item) => item.role === "user")).toHaveLength(1);
  });

  it("does not grant continuation to a nonrecoverable error carrying a recovery action", async () => {
    mockGet.mockResolvedValue({
      session_id: "sid-1", title: "task", persona: "default", model: "test",
      events: [
        { type: "user_message", uuid: "user", ts: "2026-09-16T00:00:00Z", payload: { content: "finish" } },
        { type: "run_error", uuid: "error", ts: "2026-09-16T00:00:01Z", meta: { run_id: "failed" },
          payload: { code: "context_compaction_unavailable", recoverable: false, message: "failed", recovery_action: "compact_then_resume" } },
      ],
    });
    await useConversationStore.getState().openSession("sid-1");
    expect(lastMessage().recoveryAction).toBe("compact_then_resume");
    expect(lastMessage().canContinue).toBe(false);
    await useConversationStore.getState().continueToolResult(lastMessage().id);
    expect(mockContinueStream).not.toHaveBeenCalled();
  });

  it("拒绝过期恢复请求后移除乐观占位，不生成第二条错误或残留忙碌状态", async () => {
    mockGet.mockResolvedValue({
      session_id: "sid-1", title: "task", persona: "default", model: "test",
      recovery: { sourceRunId: "failed", rootRunId: "failed" },
      events: [
        { type: "user_message", uuid: "user", ts: "2026-09-16T00:00:00Z", payload: { content: "finish" } },
        { type: "run_error", uuid: "error", ts: "2026-09-16T00:00:01Z",
          meta: { run_id: "failed" }, payload: { recoverable: true, message: "failed" } },
      ],
    });
    mockRunGet.mockRejectedValue(new Error("not found"));
    mockContinueStream.mockImplementation(async function* () {
      throw new StreamAdmissionError("stale source");
      yield ev({ type: EventType.RUN_FINISHED });
    });
    await useConversationStore.getState().openSession("sid-1");
    await useConversationStore.getState().continueToolResult(lastMessage().id);
    expect(useConversationStore.getState().messages.filter((m) => m.role === "assistant")).toHaveLength(1);
    expect(lastMessage().runId).toBe("failed");
    expect(isSessionBusy(useConversationStore.getState(), "sid-1")).toBe(false);
    expect(Object.keys(useConversationStore.getState().runSnapshots)).toHaveLength(0);
  });

  it("复用完成的工具结果继续生成，不插入新的用户消息", async () => {
    mockGet.mockResolvedValueOnce({
      session_id: "sid-1",
      title: "sid-1",
      persona: "default",
      model: "test",
      recovery: { sourceRunId: "legacy:run-error", rootRunId: "legacy:run-error" },
      events: [
        {
          type: "user_message",
          uuid: "user-1",
          ts: "2026-06-10T00:00:00Z",
          payload: { content: "查一下" },
        },
        {
          type: "assistant_message",
          uuid: "assistant-tool",
          ts: "2026-06-10T00:00:01Z",
          payload: { content: "", partial: false },
        },
        {
          type: "tool_call_request",
          uuid: "tool-request",
          ts: "2026-06-10T00:00:02Z",
          payload: {
            tool_call_id: "provider-call",
            event_tool_call_id: "tool-1",
            tool_name: "web_search",
            args: { query: "latest" },
          },
        },
        {
          type: "tool_call_result",
          uuid: "tool-result",
          ts: "2026-06-10T00:00:03Z",
          payload: {
            tool_call_id: "provider-call",
            event_tool_call_id: "tool-1",
            tool_name: "web_search",
            content: "saved result",
            is_error: false,
          },
        },
        {
          type: "run_error",
          uuid: "run-error",
          ts: "2026-06-10T00:00:04Z",
          payload: {
            code: "upstream_transient",
            message: "模型服务连接不稳定",
            recoverable: true,
          },
        },
      ],
    });
    mockContinueStream.mockImplementation(async function* () {
      yield ev({
        type: EventType.TEXT_MESSAGE_START,
        messageId: "continued",
        role: "assistant",
      });
      yield ev({
        type: EventType.TEXT_MESSAGE_CONTENT,
        messageId: "continued",
        delta: "根据已有结果整理完成",
      });
      yield ev({ type: EventType.RUN_FINISHED, threadId: "sid-1", runId: "r" });
    });

    await useConversationStore.getState().openSession("sid-1");
    const before = useConversationStore.getState().messages;
    const errorMessage = before.at(-1);
    expect(errorMessage?.status).toBe("error");

    await useConversationStore.getState().continueToolResult(errorMessage!.id);

    expect(mockContinueStream).toHaveBeenCalledWith(
      "sid-1",
      expect.any(String),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(useConversationStore.getState().messages.filter((m) => m.role === "user")).toHaveLength(1);
    expect(messageTexts().at(-1)).toBe("根据已有结果整理完成");
  });
});

describe("conversation store · background detail refresh", () => {
  it("refreshes external configuration independently when history refresh fails", async () => {
    useConversationStore.setState({ currentSessionId: "independent", runSnapshots: {}, runCalibrationPhase: "ready" });
    mockGet.mockRejectedValueOnce(new Error("history unavailable"));
    const refresh = useConversationStore.getState().refreshCurrentSession("independent");
    expect(openComposerSession).toHaveBeenCalledWith("independent", expect.any(Function), undefined);
    const apply = vi.mocked(openComposerSession).mock.calls.at(-1)![1];
    apply({ session_id: "independent", model: "deepseek/deepseek-chat", reasoningPreset: "none",
      read_only: false, approval_mode: "per_request", approval_mode_version: 0 });
    expect(useConversationStore.getState().currentModel).toBe("deepseek/deepseek-chat");
    expect(await refresh).toBe("failed");
    expect(useConversationStore.getState().currentModel).toBe("deepseek/deepseek-chat");
  });

  it("旧 run terminal 只结束自己，新 run 继续保持 active", () => {
    const oldRun = runSnapshot("run-old", "sid-shared", "running", 2);
    const newRun = {
      ...runSnapshot("run-new", "sid-shared", "queued", 1),
      created_at: "2026-07-25T00:00:02Z",
      started_at: null,
    };
    useConversationStore.getState().applyRunSnapshot(oldRun);
    useConversationStore.getState().applyRunSnapshot(newRun);

    useConversationStore.getState().applyRunSnapshot({
      ...oldRun,
      status: "terminal",
      outcome: "completed",
      finished_at: "2026-07-25T00:00:03Z",
      version: 3,
    });

    expect(sessionActiveRun(useConversationStore.getState(), "sid-shared")?.run_id)
      .toBe("run-new");
    expect(isSessionBusy(useConversationStore.getState(), "sid-shared")).toBe(true);
  });

  it("已知 terminal run 的迟到 conversation event 不会复活消息或 busy", () => {
    useConversationStore.setState({
      currentSessionId: "sid-late",
      sessionViews: {
        "sid-late": {
          messages: [],
          currentModel: "test",
          currentReasoningPreset: "none",
          approvalMode: "per_request",
          approvalModeVersion: 0,
          historyLoading: false,
          historyLoadSeq: 0,
          syncRefreshSeq: 0,
          revision: 0,
        },
      },
    });
    useConversationStore.getState().applyRunSnapshot(
      runSnapshot("run-late", "sid-late", "terminal", 3, "completed"),
    );

    useConversationStore.getState().applyRunEvents(
      "sid-late",
      "run-late",
      [{ type: "text_delta", text: "迟到内容" }],
    );

    expect(useConversationStore.getState().messages).toEqual([]);
    expect(isSessionBusy(useConversationStore.getState(), "sid-late")).toBe(false);
  });

  it("terminal 会立即收口同 run 的 streaming message，detail 失败也不恢复 busy", async () => {
    const message = {
      id: "assistant-active",
      role: "assistant" as const,
      runId: "run-terminal",
      createdAt: "2026-07-25T00:00:00Z",
      blocks: [],
      status: "streaming" as const,
    };
    useConversationStore.setState({
      currentSessionId: "sid-terminal",
      messages: [message],
      sessionViews: {
        "sid-terminal": {
          messages: [message],
          currentModel: "test",
          currentReasoningPreset: "none",
          approvalMode: "per_request",
          approvalModeVersion: 0,
          historyLoading: false,
          historyLoadSeq: 0,
          syncRefreshSeq: 0,
          revision: 0,
        },
      },
    });
    mockGet.mockRejectedValueOnce(new Error("detail unavailable"));

    useConversationStore.getState().applyRunSnapshot(
      runSnapshot("run-terminal", "sid-terminal", "terminal", 3, "completed"),
    );

    expect(lastMessage()).toMatchObject({ status: "complete", runOutcome: "completed" });
    expect(isSessionBusy(useConversationStore.getState(), "sid-terminal")).toBe(false);
  });

  it("后台 completed 只在该 run 产生 conversation-visible 内容时标记有新回复", async () => {
    useConversationStore.setState({ currentSessionId: "sid-current" });
    mockGet.mockResolvedValueOnce({
      session_id: "sid-visible",
      title: "visible",
      persona: "default",
      model: "test",
      active_events: [
        {
          type: "assistant_message",
          uuid: "visible-message",
          ts: "2026-07-25T00:00:01Z",
          payload: { content: "后台新回复", partial: false },
          meta: { run_id: "run-visible" },
        },
      ],
    });

    useConversationStore.getState().applyRunSnapshot(
      runSnapshot("run-visible", "sid-visible", "terminal", 3, "completed"),
    );

    await vi.waitFor(() => {
      expect(useConversationStore.getState().unreadRunOutcomeBySession["sid-visible"])
        .toBe("completed");
    });
  });

  it("隐藏完成和取消不会被归并为新回复或处理失败", async () => {
    useConversationStore.setState({ currentSessionId: "sid-current" });
    mockGet.mockResolvedValueOnce({
      session_id: "sid-hidden",
      title: "hidden",
      persona: "default",
      model: "test",
      active_events: [
        {
          type: "system_trigger",
          uuid: "hidden-trigger",
          ts: "2026-07-25T00:00:00Z",
          payload: { presentation: "none", output_visibility: "memory_only" },
          meta: { run_id: "run-hidden" },
        },
        {
          type: "assistant_message",
          uuid: "hidden-message",
          ts: "2026-07-25T00:00:01Z",
          payload: { content: "不进入桌面对话", partial: false },
          meta: { run_id: "run-hidden" },
        },
      ],
    });

    useConversationStore.getState().applyRunSnapshot(
      runSnapshot("run-hidden", "sid-hidden", "terminal", 3, "completed"),
    );
    useConversationStore.getState().applyRunSnapshot(
      runSnapshot("run-cancelled", "sid-cancelled", "terminal", 3, "cancelled"),
    );
    await Promise.resolve();

    expect(useConversationStore.getState().unreadRunOutcomeBySession["sid-hidden"])
      .toBeUndefined();
    expect(useConversationStore.getState().unreadRunOutcomeBySession["sid-cancelled"])
      .toBeUndefined();
  });

  it("先收到 external active run，再打开 detail 时仍保持 busy", async () => {
    useConversationStore.getState().applyRunSnapshot({
      run_id: "external-run",
      session_id: "sid-external",
      status: "running",
      outcome: null,
      reason_code: "",
      channel: "voice",
      origin: "openai",
      control_scope: "voice",
      created_at: "2026-07-25T00:00:00Z",
      started_at: "2026-07-25T00:00:01Z",
      finished_at: null,
      version: 2,
    });
    mockGet.mockResolvedValueOnce(sessionDetail("sid-external", "external partial"));

    await useConversationStore.getState().openSession("sid-external");

    expect(isSessionBusy(useConversationStore.getState(), "sid-external")).toBe(true);
    verifiedComposer("sid-external");
    const sent = accepted(useConversationStore.getState().send("补充信息"));
    await expect(sent.completion).resolves.toBe("completed");
    expect(mockSubmit).toHaveBeenCalledWith(expect.objectContaining({ text: "补充信息", threadId: "sid-external" }));
  });

  it("keeps an empty inner session detached from the ordinary list and refuses user writes", async () => {
    mockGet.mockResolvedValueOnce({ ...sessionDetail("inner", ""), active_events: [], events: [], read_only: true });
    expect(await useConversationStore.getState().openSession("inner")).toBe(true);
    const state = useConversationStore.getState();
    expect(state.detachedSessionId).toBe("inner");
    expect(state.readOnlySessionIds.inner).toBe(true);
    expect(state.messages).toEqual([]);
    expect(state.send("hello")).toEqual({ accepted: false, reason: "read-only" });
    expect(state.beginEditingMessage("missing")).toBe(false);
    expect(mockSubmit).not.toHaveBeenCalled();
  });

  it("重连 pull 中缺失的旧 active run 会解除 busy 并刷新当前 detail", async () => {
    useConversationStore.setState({
      currentSessionId: "sid-stale",
      runSnapshots: {
        "stale-run": runSnapshot("stale-run", "sid-stale", "running", 2),
      },
      sessionViews: {
        "sid-stale": {
          messages: [],
          currentModel: "test",
          currentReasoningPreset: "none",
          approvalMode: "per_request",
          approvalModeVersion: 0,
          historyLoading: false,
          historyLoadSeq: 0,
          syncRefreshSeq: 0,
          revision: 0,
        },
      },
    });
    mockRunList.mockResolvedValueOnce({ runs: [] });
    mockGet.mockResolvedValueOnce(sessionDetail("sid-stale", "recovered"));

    await useConversationStore.getState().calibrateRuns();

    expect(isSessionBusy(useConversationStore.getState(), "sid-stale")).toBe(false);
    expect(sessionActiveRun(useConversationStore.getState(), "sid-stale")).toBeNull();
    await vi.waitFor(() => expect(firstText()).toBe("recovered"));
  });

  it("同会话 refresh 合并读取，内容失效后只应用尾随的新结果", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-1", "initial"));
    await useConversationStore.getState().openSession("sid-1");

    const older = deferred<SessionDetail>();
    const newer = deferred<SessionDetail>();
    mockGet.mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise);
    const olderRun = useConversationStore.getState().refreshCurrentSession("sid-1");
    useConversationStore.getState().invalidateSessionDetail("sid-1");
    const newerRun = useConversationStore.getState().refreshCurrentSession("sid-1");
    expect(mockGet).toHaveBeenCalledTimes(2);
    older.resolve(sessionDetail("sid-1", "old"));
    await Promise.resolve();
    newer.resolve(sessionDetail("sid-1", "newest"));
    expect(await newerRun).toBe("applied");
    expect(await olderRun).toBe("stale");
    expect(mockGet).toHaveBeenCalledTimes(3);
    expect(firstText()).toBe("newest");
  });

  it("切换 session 后旧 refresh 返回不会污染新会话", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-1", "one"));
    await useConversationStore.getState().openSession("sid-1");
    const pending = deferred<SessionDetail>();
    mockGet.mockReturnValueOnce(pending.promise).mockResolvedValueOnce(sessionDetail("sid-2", "two"));
    const refresh = useConversationStore.getState().refreshCurrentSession("sid-1");
    await useConversationStore.getState().openSession("sid-2");
    pending.resolve(sessionDetail("sid-1", "late"));
    expect(await refresh).toBe("stale");
    expect(useConversationStore.getState().currentSessionId).toBe("sid-2");
    expect(firstText()).toBe("two");
  });

  it("open 的旧 revision 保留较新缓存并结束本次 history loading", async () => {
    mockGet.mockResolvedValueOnce({ ...sessionDetail("sid-1", "new cached"), revision: 5 });
    await useConversationStore.getState().openSession("sid-1");
    const older = deferred<SessionDetail>();
    mockGet.mockReturnValueOnce(older.promise);
    const reopening = useConversationStore.getState().openSession("sid-1");
    expect(useConversationStore.getState().historyLoading).toBe(true);
    older.resolve({ ...sessionDetail("sid-1", "old response"), revision: 4 });
    await expect(reopening).resolves.toBe(true);
    expect(firstText()).toBe("new cached");
    expect(useConversationStore.getState().historyLoading).toBe(false);
    expect(useConversationStore.getState().sessionViews["sid-1"].revision).toBe(5);
  });

  it("迟到的旧 open 不能结束另一会话导航的 loading", async () => {
    mockGet.mockResolvedValueOnce({ ...sessionDetail("sid-1", "cached"), revision: 5 });
    await useConversationStore.getState().openSession("sid-1");
    const older = deferred<SessionDetail>();
    const other = deferred<SessionDetail>();
    mockGet.mockReturnValueOnce(older.promise).mockReturnValueOnce(other.promise);
    const oldOpen = useConversationStore.getState().openSession("sid-1");
    const newOpen = useConversationStore.getState().openSession("sid-2");
    older.resolve({ ...sessionDetail("sid-1", "old response"), revision: 4 });
    await expect(oldOpen).resolves.toBe(false);
    expect(useConversationStore.getState()).toMatchObject({ currentSessionId: "sid-2", historyLoading: true });
    other.resolve(sessionDetail("sid-2", "current"));
    await expect(newOpen).resolves.toBe(true);
    expect(useConversationStore.getState().historyLoading).toBe(false);
    expect(firstText()).toBe("current");
  });

  it("streaming 时拒绝后台 detail 替换", async () => {
    useConversationStore.setState({
      currentSessionId: "sid-1",
      runSnapshots: { active: runSnapshot("active", "sid-1", "running", 2) },
    });
    expect(await useConversationStore.getState().refreshCurrentSession("sid-1")).toBe("stale");
    expect(mockGet).not.toHaveBeenCalled();
  });
});

describe("conversation store · bounded caches", () => {
  it("只驱逐超出 20 个的空闲 view，保留 current、active 和非空草稿 session", () => {
    const emptyView = {
      messages: [],
      currentModel: null,
      currentReasoningPreset: null,
      approvalMode: "per_request" as const,
      approvalModeVersion: 0,
      historyLoading: false,
      historyLoadSeq: 0,
      syncRefreshSeq: 0,
      revision: 0,
    };
    const idleEntries = Object.fromEntries(
      Array.from({ length: 25 }, (_, index) => [`idle-${index}`, { ...emptyView }]),
    );
    useConversationStore.setState({
      currentSessionId: "current",
      sessionViews: {
        ...idleEntries,
        current: { ...emptyView },
        active: { ...emptyView },
        draft: { ...emptyView },
      },
      runSnapshots: {
        "run-active": runSnapshot("run-active", "active", "running", 2),
      },
      viewAccessedAt: Object.fromEntries(
        Array.from({ length: 25 }, (_, index) => [`idle-${index}`, index]),
      ),
    });
    useDraftStore.getState().setText("draft", "未发送内容");

    useConversationStore.getState().pruneCaches();

    const views = useConversationStore.getState().sessionViews;
    expect(Object.keys(views).filter((key) => key.startsWith("idle-"))).toHaveLength(20);
    expect(views.current).toBeDefined();
    expect(views.active).toBeDefined();
    expect(views.draft).toBeDefined();
  });
});

describe("conversation store · session model selection", () => {
  it("模型目录加载后补全首帧草稿的默认 reasoning preset", () => {
    window.__AGENT_FRIEND_SETTINGS__ = {
      chatModel: { provider: "kimi", model: "kimi/kimi-k2.6" },
    };
    useConversationStore.setState({
      currentSessionId: null,
      currentModel: "kimi/kimi-k2.6",
      currentReasoningPreset: null,
      sessionViews: {},
    });
    setModelCatalogForTests(KIMI_REASONING_CATALOG);

    useConversationStore.getState().resolveNewConversationDraftRuntimeConfig();

    expect(useConversationStore.getState().currentReasoningPreset).toBe("on");
  });

  it("已打开的新对话草稿保持模型快照，下一份草稿才读取新默认值", async () => {

    useDraftStore.getState().initialize(
      HOME_DRAFT_KEY,
      "未发送草稿",
      [
        {
          status: "ready",
          source: "existing",
          localId: "attachment-1",
          attachment: {
            assetId: "asset-1",
            displayName: "notes.txt",
            kind: "document",
            mediaType: "text/plain",
            sizeBytes: 12,
          },
        },
      ],
      [
        {
          referenceId: "reference-1",
          quotedText: "保留这段引用",
          sourceRole: "assistant",
          availability: "available",
          source: {
            kind: "session_message",
            messageEventUuid: "assistant-1",
            textBlockId: "block-1",
            externalSourceKey: null,
          },
          locator: {
            kind: "whole_message",
            coordinateSpace: null,
            start: null,
            end: null,
          },
        },
      ],
    );
    const originalDraft = useDraftStore.getState().workspaces[HOME_DRAFT_KEY];
    expect(useConversationStore.getState().currentModel).toBe("kimi/kimi-k2.5");
    window.__AGENT_FRIEND_SETTINGS__ = {
      chatModel: { provider: "deepseek", model: "deepseek/deepseek-v4-flash" },
    };

    useConversationStore.getState().newSession();
    expect(useConversationStore.getState().currentModel).toBe("kimi/kimi-k2.5");
    expect(useDraftStore.getState().workspaces[HOME_DRAFT_KEY]).toEqual(originalDraft);

    await finishAcceptedSend(useConversationStore.getState().send("hello"));
    expect(mockSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        modelConfig: { model: "kimi/kimi-k2.5", reasoningPreset: "none" },
      }),
    );

    useConversationStore.getState().newSession();
    expect(useConversationStore.getState().currentModel).toBe(
      "deepseek/deepseek-v4-flash",
    );
  });

  it("新会话先校验 pending model，并把同一模型传给首次 run", async () => {

    const selection = await useConversationStore.getState().selectModel("kimi/kimi-k2.6");
    expect(selection).toEqual({
      status: "applied",
      model: "kimi/kimi-k2.6",
      reasoningPreset: "none",
    });
    expect(mockValidateModel).toHaveBeenCalledWith({
      model: "kimi/kimi-k2.6",
      reasoningPreset: "none",
    });
    expect(useConversationStore.getState().currentModel).toBe("kimi/kimi-k2.6");

    await finishAcceptedSend(useConversationStore.getState().send("hello"));
    expect(mockSubmit).toHaveBeenCalledWith(
      expect.objectContaining({
        modelConfig: { model: "kimi/kimi-k2.6", reasoningPreset: "none" },
      }),
    );
  });

  it("新会话模型校验失败时保持原 pending model", async () => {
    mockValidateModel.mockRejectedValueOnce({
      friendly: "模型凭据尚未配置",
      code: "credential_missing",
    });

    const result = await useConversationStore.getState().selectModel("kimi/kimi-k2.6");
    expect(result).toEqual({
      status: "failed",
      error: { friendly: "模型凭据尚未配置", code: "credential_missing" },
    });
    expect(useConversationStore.getState().currentModel).toBe("kimi/kimi-k2.5");
  });

  it("已有会话只在后端成功后提交 effective model", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-1", "hello", "deepseek/old"));
    await useConversationStore.getState().openSession("sid-1");
    const pending = deferred<{
      sessionId: string;
      runtimeConfig: { model: string; reasoningPreset: string };
    }>();
    mockUpdateRuntimeConfig.mockReturnValueOnce(pending.promise);

    const switching = useConversationStore.getState().selectModel("kimi/kimi-k2.6");
    expect(useConversationStore.getState().currentModel).toBe("deepseek/old");
    expect(useConversationStore.getState().modelSwitching).toBe(true);
    pending.resolve({
      sessionId: "sid-1",
      runtimeConfig: { model: "kimi/kimi-k2.6", reasoningPreset: "none" },
    });

    expect(await switching).toEqual({
      status: "applied",
      model: "kimi/kimi-k2.6",
      reasoningPreset: "none",
    });
    expect(useConversationStore.getState().currentModel).toBe("kimi/kimi-k2.6");
    expect(useConversationStore.getState().modelSwitching).toBe(false);
  });

  it("validates next-turn choices during a run without mutating its session config", async () => {
    mockGet.mockResolvedValue(sessionDetail("sid-1", "history", "deepseek/old"));
    await useConversationStore.getState().openSession("sid-1");
    useConversationStore.setState({ runSnapshots: { active: runSnapshot("active", "sid-1", "running", 2) } });
    const config = { model: "kimi/kimi-k2.6", reasoningPreset: "high" };
    expect(await useConversationStore.getState().selectRuntimeConfig(config)).toEqual({ status: "applied", ...config });
    expect(mockValidateModel).toHaveBeenCalledWith(config);
    expect(mockUpdateRuntimeConfig).not.toHaveBeenCalled();
    expect(useConversationStore.getState().currentModel).toBe("deepseek/old");
    expect(useDraftStore.getState().workspaces["sid-1"].runtimeConfig).toEqual(config);
    mockSubmit.mockImplementationOnce(async (input) => inputReceipt(input, "active"));
    verifiedComposer("sid-1");
    await finishAcceptedSend(useConversationStore.getState().send("next"));
    expect(mockUpdateRuntimeConfig).not.toHaveBeenCalled();
    expect(useConversationStore.getState().currentModel).toBe("deepseek/old");
    expect(useDraftStore.getState().workspaces["sid-1"].runtimeConfig).toEqual(config);
    expect(mockSubmit).toHaveBeenCalledWith(expect.objectContaining({ text: "next" }));
    await useConversationStore.getState().refreshCurrentSession("sid-1");
    await useConversationStore.getState().openSession("sid-2");
    await useConversationStore.getState().openSession("sid-1");
    expect(useDraftStore.getState().workspaces["sid-1"].runtimeConfig).toEqual(config);
    expect(useDraftStore.getState().workspaces["sid-2"]?.runtimeConfig).toBeUndefined();
  });

  it.each([false, true])("guards a captured draft model with the original submission and preserves later drafts (failure=%s)", async (failure) => {
    mockGet.mockResolvedValue(sessionDetail("sid-1", "history", "deepseek/old"));
    await useConversationStore.getState().openSession("sid-1");
    const config = { model: "kimi/kimi-k2.6", reasoningPreset: "high" };
    useDraftStore.getState().setRuntimeConfig("sid-1", config);
    useDraftStore.getState().setText("sid-1", "submitted");
    const applying = deferred<InputReceipt>();
    verifiedComposer("sid-1");
    mockSubmit.mockReturnValueOnce(applying.promise);
    const result = useConversationStore.getState().send("submitted");
    if (!result.accepted) throw new Error("send unexpectedly rejected");
    useDraftStore.getState().beginSubmission("sid-1", "sid-1", result.messageId);
    useDraftStore.getState().setText("sid-1", "later draft");
    expect(mockUpdateRuntimeConfig).not.toHaveBeenCalled();
    expect(mockSubmit).toHaveBeenCalledWith(expect.objectContaining({
      inputTarget: { kind: "existing", createdAt: "2026-07-25T00:00:00Z", purpose: "ordinary" },
      modelConfig: config, applyModelConfig: true,
    }));
    if (failure) applying.reject({ status: 409, code: "model_unavailable" });
    else applying.resolve(inputReceipt(mockSubmit.mock.calls[0]![0]));
    expect(await result.completion).toBe(failure ? "rejected" : "completed");
    expect(useDraftStore.getState().workspaces["sid-1"].text).toBe("later draft");
    if (failure) {
      expect(mockSubmit).toHaveBeenCalledOnce();
      expect(useDraftStore.getState().submissions[result.messageId]).toMatchObject({ runtimeConfig: config, text: "submitted" });
      expect(useConversationStore.getState().messages.find((message) => message.id === result.messageId)?.inputDelivery).toBe("rejected");
      expect(isSessionBusy(useConversationStore.getState(), "sid-1")).toBe(false);
    } else {
      expect(mockSubmit).toHaveBeenCalledWith(expect.objectContaining({ modelConfig: config }));
    }
  });

  it("does not resubmit after cancellation while checking a lost next-turn config acknowledgement", async () => {
    mockGet.mockResolvedValue(sessionDetail("sid-1", "history", "deepseek/old"));
    await useConversationStore.getState().openSession("sid-1");
    useDraftStore.getState().setRuntimeConfig("sid-1", { model: "next", reasoningPreset: "high" });
    const applying = deferred<InputReceipt>();
    verifiedComposer("sid-1");
    mockSubmit.mockRejectedValueOnce({ status: 503 });
    mockReceipt.mockReturnValueOnce(applying.promise);
    const result = useConversationStore.getState().send("hello");
    if (!result.accepted) throw new Error("send unexpectedly rejected");
    mockRunCancel.mockRejectedValueOnce(new Error("not admitted yet"));
    await useConversationStore.getState().stop();
    applying.reject({ status: 404, code: "input_not_found" });
    await result.completion;
    expect(mockSubmit).toHaveBeenCalledOnce();
    expect(mockReceipt).toHaveBeenCalledOnce();
    expect(mockUpdateRuntimeConfig).not.toHaveBeenCalled();
    expect(useConversationStore.getState().stopRequestsByRun[result.runId]).toBeUndefined();
  });

  it("连续切换的迟到响应不会覆盖最后一次选择", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-1", "hello", "deepseek/old"));
    await useConversationStore.getState().openSession("sid-1");
    const older = deferred<{
      sessionId: string;
      runtimeConfig: { model: string; reasoningPreset: string };
    }>();
    const newer = deferred<{
      sessionId: string;
      runtimeConfig: { model: string; reasoningPreset: string };
    }>();
    mockUpdateRuntimeConfig.mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise);

    const olderRun = useConversationStore.getState().selectModel("kimi/older");
    const newerRun = useConversationStore.getState().selectModel("kimi/newer");
    newer.resolve({
      sessionId: "sid-1",
      runtimeConfig: { model: "kimi/newer", reasoningPreset: "none" },
    });
    expect(await newerRun).toEqual({
      status: "applied",
      model: "kimi/newer",
      reasoningPreset: "none",
    });
    older.resolve({
      sessionId: "sid-1",
      runtimeConfig: { model: "kimi/older", reasoningPreset: "none" },
    });
    expect(await olderRun).toEqual({ status: "stale" });
    expect(useConversationStore.getState().currentModel).toBe("kimi/newer");
  });

  it("后台 refresh 同步后端模型，但旧 refresh 不覆盖进行中的切换", async () => {
    mockGet.mockResolvedValueOnce(sessionDetail("sid-1", "hello", "deepseek/old"));
    await useConversationStore.getState().openSession("sid-1");
    mockGet.mockResolvedValueOnce(sessionDetail("sid-1", "refreshed", "kimi/external"));
    expect(await useConversationStore.getState().refreshCurrentSession("sid-1")).toBe("applied");
    expect(useConversationStore.getState().currentModel).toBe("kimi/external");

    const refreshDetail = deferred<SessionDetail>();
    const switchResponse = deferred<{
      sessionId: string;
      runtimeConfig: { model: string; reasoningPreset: string };
    }>();
    mockGet.mockReturnValueOnce(refreshDetail.promise);
    mockUpdateRuntimeConfig.mockReturnValueOnce(switchResponse.promise);
    const refresh = useConversationStore.getState().refreshCurrentSession("sid-1");
    const switching = useConversationStore.getState().selectModel("kimi/final");
    refreshDetail.resolve(sessionDetail("sid-1", "late", "deepseek/stale"));
    expect(await refresh).toBe("stale");
    switchResponse.resolve({
      sessionId: "sid-1",
      runtimeConfig: { model: "kimi/final", reasoningPreset: "none" },
    });
    expect(await switching).toEqual({
      status: "applied",
      model: "kimi/final",
      reasoningPreset: "none",
    });
    expect(useConversationStore.getState().currentModel).toBe("kimi/final");
  });

  it("编辑草稿期间允许切换会话模型且不退出编辑", async () => {
    mockGet.mockResolvedValueOnce({
      session_id: "sid-1",
      title: "sid-1",
      persona: "default",
      model: "deepseek/old",
      events: [
        {
          type: "user_message",
          uuid: "user-1",
          ts: "2026-06-10T00:00:00Z",
          payload: { content: "old" },
        },
      ],
    });
    await useConversationStore.getState().openSession("sid-1");
    expect(useConversationStore.getState().beginEditingMessage("user-1")).toBe(true);

    expect(await useConversationStore.getState().selectModel("kimi/new")).toEqual({
      status: "applied",
      model: "kimi/new",
      reasoningPreset: "none",
    });
    expect(useConversationStore.getState().currentModel).toBe("kimi/new");
    expect(useConversationStore.getState().editingMessage?.messageId).toBe("user-1");
  });

  it("切换和编辑状态阻止发送", () => {
    useConversationStore.setState({ modelSwitching: true });
    expect(useConversationStore.getState().send("hello")).toEqual({
      accepted: false,
      reason: "model-switching",
    });
    useConversationStore.setState({
      modelSwitching: false,
      editingMessage: {
        sessionId: "sid-1",
        messageId: "user-1",
        draftKey: "edit:sid-1:user-1",
        originalText: "hello",
        originalAttachments: [],
        phase: "editing",
      },
    });
    expect(useConversationStore.getState().send("hello")).toEqual({
      accepted: false,
      reason: "editing",
    });
  });
});
