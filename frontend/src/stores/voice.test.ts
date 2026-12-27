import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const browserGlobals = vi.hoisted(() => {
  class TestCustomEvent<T = unknown> {
    detail: T;

    constructor(_type: string, init?: { detail?: T }) {
      this.detail = init?.detail as T;
    }
  }

  const testWindow = {
    __AGENT_FRIEND_SETTINGS__: undefined as unknown,
    dispatchEvent: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  };

  globalThis.window = testWindow as unknown as Window & typeof globalThis;
  globalThis.CustomEvent = TestCustomEvent as unknown as typeof CustomEvent;

  return { testWindow };
});

const tauriMocks = vi.hoisted(() => ({
  isTauri: vi.fn(() => false),
}));

const permissionMocks = vi.hoisted(() => {
  const state = { listener: null as (() => void) | null };
  return {
    state,
    hasPermissions: vi.fn(() => true),
    refreshPermissions: vi.fn(() => Promise.resolve()),
    subscribePermissionSnapshot: vi.fn((listener: () => void) => {
      state.listener = listener;
      return vi.fn();
    }),
    waitForFeaturePermissions: vi.fn(() => Promise.resolve(true)),
  };
});

const rtcMocks = vi.hoisted(() => {
  const client = {
    preflight: vi.fn(),
    prepare: vi.fn(),
    joinRoom: vi.fn(),
    startAudioCapture: vi.fn(),
    publishAudio: vi.fn(),
    joinAndPublish: vi.fn(),
    setMuted: vi.fn(),
    cleanup: vi.fn(),
  };
  return {
    client,
    createVolcRtcClient: vi.fn(() => client),
  };
});

const selected = { sessionId: "session-1", expectedSessionCreatedAt: "2026-12-01T00:00:00Z" };

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

function call(id: string) {
  return {
    callId: id, sessionId: "session-1", state: "pending", rtcAppId: "app",
    roomId: "room", userId: "user", token: "token", traceId: id,
    sessionCreatedAt: selected.expectedSessionCreatedAt,
  };
}

import { DEFAULT_SETTINGS } from "@/lib/settings";
import { hasUpdateBlocker } from "@/lib/app-updates/windowBlockers";
import { voiceApi } from "@/services/api/voice";
import { activityFromBackendEvent, startVoiceOwnerCommandListener, useVoiceStore } from "./voice";
import { invoke } from "@tauri-apps/api/core";
import { emit, listen } from "@tauri-apps/api/event";
import { subscribeLocalService, type LocalServiceSnapshot } from "@/services/runtime";

interface RtcClientOptionsForTest {
  onRemoteAudioVolume?: (event: { userId: string; volume: number }) => void;
}

interface CallEventForTest {
  type: "callback";
  callId: string;
  stage: string;
  roundId?: number;
}

vi.mock("@tauri-apps/api/event", () => ({
  emit: vi.fn(),
  listen: vi.fn(),
}));

vi.mock("@tauri-apps/api/core", () => ({
  invoke: vi.fn(),
}));

vi.mock("@/utils/tauri", () => ({
  isTauri: tauriMocks.isTauri,
}));

vi.mock("@/services/runtime", () => ({
  getLocalServiceSnapshot: vi.fn(async () => ({ hostId: "host", instanceId: "voice", revision: 1 })),
  subscribeLocalService: vi.fn(() => vi.fn()),
}));

vi.mock("@/lib/permissions", () => ({
  hasPermissions: permissionMocks.hasPermissions,
  refreshPermissions: permissionMocks.refreshPermissions,
  subscribePermissionSnapshot: permissionMocks.subscribePermissionSnapshot,
}));

vi.mock("@/lib/permissions/featureGuard", () => ({
  waitForFeaturePermissions: permissionMocks.waitForFeaturePermissions,
}));

vi.mock("@/services/api/voice", () => ({
  voiceApi: {
    startCall: vi.fn(),
    startAgent: vi.fn(),
    stopCall: vi.fn(),
    subscribeCallEvents: vi.fn(() => vi.fn()),
  },
  voiceErrorMessage: (error: unknown) => String(error),
}));

vi.mock("@/services/voice/rtcClient", () => ({
  createVolcRtcClient: rtcMocks.createVolcRtcClient,
}));

function resetVoiceStore(): void {
  useVoiceStore.setState({
    phase: "idle",
    activity: "idle",
    callId: null,
    sessionId: null,
    traceId: null,
    startedAt: null,
    durationMs: 0,
    volumeLevel: 0,
    muted: false,
    error: null,
    diagnostic: null,
    isOwner: false,
    pendingStart: null,
    sessionCreatedAt: null,
  });
}

describe("voice store", () => {
  afterEach(async () => {
    if (useVoiceStore.getState().isOwner) await useVoiceStore.getState().hangUp();
    vi.restoreAllMocks();
  });
  beforeEach(() => {
    vi.clearAllMocks();
    tauriMocks.isTauri.mockReturnValue(false);
    permissionMocks.hasPermissions.mockReturnValue(true);
    permissionMocks.waitForFeaturePermissions.mockResolvedValue(true);
    rtcMocks.client.preflight.mockResolvedValue(undefined);
    rtcMocks.client.prepare.mockResolvedValue(undefined);
    rtcMocks.client.joinRoom.mockResolvedValue(undefined);
    rtcMocks.client.startAudioCapture.mockResolvedValue(undefined);
    rtcMocks.client.publishAudio.mockResolvedValue(undefined);
    rtcMocks.client.cleanup.mockResolvedValue(undefined);
    rtcMocks.client.setMuted.mockResolvedValue(undefined);
    vi.mocked(voiceApi.stopCall).mockResolvedValue("ended");
    browserGlobals.testWindow.__AGENT_FRIEND_SETTINGS__ = {
      ...DEFAULT_SETTINGS,
      voiceTunnelConsentAccepted: false,
    };
    resetVoiceStore();
  });

  it("拨号前读取 settings 快照，未同意公网穿透时进入确认态", async () => {
    await useVoiceStore.getState().requestStart(selected);

    expect(useVoiceStore.getState().phase).toBe("confirming_tunnel");
    expect(useVoiceStore.getState().isOwner).toBe(true);
    expect(useVoiceStore.getState().pendingStart).toMatchObject(selected);
    expect(voiceApi.startCall).not.toHaveBeenCalled();
  });

  it("缺少会话身份不能退成新通话，只有明确新建才继续", async () => {
    const store = useVoiceStore.getState();
    for (const req of [{ sessionId: selected.sessionId }, { newSession: false }]) {
      await store.requestStart(req);
      expect(useVoiceStore.getState()).toMatchObject({ phase: "error", isOwner: false });
    }
    await store.requestStart({ newSession: true });
    expect(useVoiceStore.getState()).toMatchObject({
      phase: "confirming_tunnel", pendingStart: { newSession: true },
    });
    expect(voiceApi.startCall).not.toHaveBeenCalled();
  });

  it("迟到的隧道确认不能消费另一笔拨号请求", async () => {
    const pending = deferred<void>();
    const store = useVoiceStore.getState();
    tauriMocks.isTauri.mockReturnValue(true);
    vi.mocked(emit).mockResolvedValue();
    vi.mocked(invoke).mockImplementation(async (name) =>
      name === "set_setting" ? pending.promise : undefined);
    await store.requestStart(selected);
    const confirming = store.confirmTunnelConsent();
    store.cancelTunnelConsent();
    browserGlobals.testWindow.__AGENT_FRIEND_SETTINGS__ = { ...DEFAULT_SETTINGS, voiceTunnelConsentAccepted: false };
    await store.requestStart({ ...selected, sessionId: "b" });
    pending.resolve();
    await confirming;
    expect(useVoiceStore.getState()).toMatchObject({
      phase: "confirming_tunnel", pendingStart: { sessionId: "b" },
    });
    expect(voiceApi.startCall).not.toHaveBeenCalled();
  });

  it("麦克风未授权时先进入统一权限 flow，完成后再检查隐私确认", async () => {
    let resolvePermission!: (granted: boolean) => void;
    const permission = new Promise<boolean>((resolve) => {
      resolvePermission = resolve;
    });
    permissionMocks.hasPermissions.mockReturnValueOnce(false).mockReturnValue(true);
    permissionMocks.waitForFeaturePermissions.mockReturnValueOnce(permission);

    await useVoiceStore.getState().requestStart(selected);

    expect(useVoiceStore.getState().phase).toBe("waiting_permission_flow");
    expect(useVoiceStore.getState().pendingStart).toMatchObject(selected);
    expect(voiceApi.startCall).not.toHaveBeenCalled();
    expect(permissionMocks.waitForFeaturePermissions).toHaveBeenCalledWith(
      expect.objectContaining({
        reason: "feature_fallback",
        permissionIds: ["microphone"],
        sourceWindow: "voice-call",
      }),
      expect.any(AbortSignal),
    );

    resolvePermission(true);
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();

    expect(useVoiceStore.getState().phase).toBe("confirming_tunnel");
    expect(voiceApi.startCall).not.toHaveBeenCalled();
  });

  it("统一状态报告麦克风撤销时安全结束正在进行的通话", async () => {
    useVoiceStore.setState({
      phase: "active",
      isOwner: true,
      callId: "call-1",
      sessionId: "session-1",
      traceId: "trace-1",
    });
    permissionMocks.hasPermissions.mockReturnValue(false);

    permissionMocks.state.listener?.();

    expect(useVoiceStore.getState().phase).toBe("ended");
    expect(useVoiceStore.getState().callId).toBeNull();
  });

  it("非 owner 窗口发起通话时通过 command 暂存 start intent 并打开语音窗口", async () => {
    tauriMocks.isTauri.mockReturnValue(true);
    vi.mocked(invoke).mockResolvedValue(undefined);
    vi.mocked(emit).mockResolvedValue(undefined);

    const starting = useVoiceStore.getState().requestStartFromAnyWindow(selected);
    expect(hasUpdateBlocker()).toBe(true);
    await starting;
    expect(hasUpdateBlocker()).toBe(false);

    expect(invoke).toHaveBeenCalledWith("open_voice_call_with_start", {
      req: selected,
    });
    expect(emit).not.toHaveBeenCalledWith(
      "voice://start-request",
      expect.objectContaining({ sessionId: "session-1" }),
    );
  });

  it("语音窗口 owner ready 后消费 pending start 并进入公网穿透确认", async () => {
    tauriMocks.isTauri.mockReturnValue(true);
    vi.mocked(invoke).mockImplementation(async (command) => {
      if (command === "consume_pending_voice_start") return selected;
      return undefined;
    });

    const stop = startVoiceOwnerCommandListener();
    await vi.waitFor(() => expect(useVoiceStore.getState().phase).toBe("confirming_tunnel"));
    stop();

    expect(invoke).toHaveBeenCalledWith("consume_pending_voice_start");
    expect(useVoiceStore.getState().phase).toBe("confirming_tunnel");
    expect(useVoiceStore.getState().pendingStart).toMatchObject(selected);
    expect(voiceApi.startCall).not.toHaveBeenCalled();
  });

  it("旧控制不影响新通话，挂断和隧道释放始终携带原身份", async () => {
    const ready: LocalServiceSnapshot = {
      service: "voice", hostId: "host", instanceId: "voice", phase: "ready", revision: 2,
      generation: 1, operationId: null, desired: true, recovering: false, error: null, lastError: null,
    };
    browserGlobals.testWindow.__AGENT_FRIEND_SETTINGS__ = { ...DEFAULT_SETTINGS, voiceTunnelConsentAccepted: true };
    tauriMocks.isTauri.mockReturnValue(true);
    vi.mocked(emit).mockResolvedValue();
    vi.mocked(invoke).mockImplementation(async (command) => command === "prepare_voice_runtime" ? ready : undefined);
    vi.mocked(voiceApi.startCall).mockResolvedValueOnce(call("b"));
    vi.mocked(voiceApi.startAgent).mockResolvedValue(undefined);
    const stop = startVoiceOwnerCommandListener();
    try {
      await useVoiceStore.getState().requestStart({ ...selected, traceId: "b" });
      expect(invoke).toHaveBeenCalledWith("prepare_voice_runtime", {
        requestId: "b", expected: expect.objectContaining({ instanceId: "voice", revision: 1 }),
      });
      expect(voiceApi.startCall).toHaveBeenCalledWith(expect.objectContaining({
        ...selected, traceId: "b", expectedVoiceInstanceId: ready.instanceId,
      }));
      const hangup = vi.mocked(listen).mock.calls.find(([event]) => event === "voice://hangup-request")![1];
      hangup({ event: "voice://hangup-request", id: 1, payload: { callId: "a", traceId: "a" } });
      hangup({ event: "voice://hangup-request", id: 2, payload: {} });
      const observe = vi.mocked(subscribeLocalService).mock.calls[0]![1];
      observe({ ...ready, phase: "blocked", revision: 3 });
      expect(useVoiceStore.getState().phase).toBe("active");
      observe({ ...ready, instanceId: "changed", revision: 4 });
      expect(useVoiceStore.getState().phase).toBe("ended");
      await vi.waitFor(() => expect(invoke).toHaveBeenCalledWith("stop_voice_tunnel", { requestId: "b" }));
      expect(voiceApi.stopCall).not.toHaveBeenCalled();
      expect(voiceApi.startCall).toHaveBeenCalledTimes(1);
    } finally {
      stop();
    }
  });

  it("挂断时立即进入结束态，不等待后端断连完成", async () => {
    let resolveStop!: () => void;
    vi.mocked(voiceApi.stopCall).mockReturnValue(
      new Promise<string>((resolve) => {
        resolveStop = () => resolve("ended");
      }),
    );
    useVoiceStore.setState({
      phase: "active",
      callId: "call-1",
      sessionId: "session-1",
      traceId: "trace-1",
      startedAt: Date.now(),
      durationMs: 1200,
      volumeLevel: 42,
      muted: true,
      isOwner: true,
    });

    const hangUp = useVoiceStore.getState().hangUp();

    expect(useVoiceStore.getState().phase).toBe("ended");
    expect(useVoiceStore.getState().callId).toBeNull();
    expect(useVoiceStore.getState().traceId).toBeNull();
    expect(useVoiceStore.getState().volumeLevel).toBe(0);
    expect(useVoiceStore.getState().muted).toBe(false);

    resolveStop();
    await hangUp;
    expect(voiceApi.stopCall).toHaveBeenCalledWith("call-1");
  });

  it("旧通话的停止回执迟到，只能清理旧 RTC", async () => {
    browserGlobals.testWindow.__AGENT_FRIEND_SETTINGS__ = {
      ...DEFAULT_SETTINGS, voiceTunnelConsentAccepted: true,
    };
    const stop = deferred<string>();
    const cleanupA = vi.fn().mockResolvedValue(undefined);
    const cleanupB = vi.fn().mockResolvedValue(undefined);
    rtcMocks.createVolcRtcClient
      .mockReturnValueOnce({ ...rtcMocks.client, cleanup: cleanupA })
      .mockReturnValueOnce({ ...rtcMocks.client, cleanup: cleanupB });
    vi.mocked(voiceApi.startCall).mockResolvedValueOnce(call("a")).mockResolvedValueOnce(call("b"));
    vi.mocked(voiceApi.startAgent).mockResolvedValue(undefined);
    vi.mocked(voiceApi.stopCall).mockReturnValueOnce(stop.promise);
    const store = useVoiceStore.getState();
    await store.requestStart(selected);
    const stopping = store.hangUp();
    await store.requestStart(selected);
    stop.resolve("ended");
    await stopping;
    expect(useVoiceStore.getState()).toMatchObject({ phase: "active", callId: "b" });
    expect(cleanupA).toHaveBeenCalledTimes(1);
    expect(cleanupB).not.toHaveBeenCalled();
    await store.toggleMute();
    expect(rtcMocks.client.setMuted).toHaveBeenCalledWith(true);
  });

  it("挂断后才完成的麦克风预检不能再发起通话", async () => {
    browserGlobals.testWindow.__AGENT_FRIEND_SETTINGS__ = {
      ...DEFAULT_SETTINGS, voiceTunnelConsentAccepted: true,
    };
    const preflight = deferred<void>();
    rtcMocks.client.preflight.mockReturnValueOnce(preflight.promise);
    const store = useVoiceStore.getState();
    const starting = store.requestStart(selected);
    await vi.waitFor(() => expect(rtcMocks.client.preflight).toHaveBeenCalledOnce());
    await store.hangUp();
    preflight.resolve();
    await starting;
    expect(voiceApi.startCall).not.toHaveBeenCalled();
    expect(useVoiceStore.getState().phase).toBe("ended");
  });

  it("请求创建后挂断，迟到的通话 ID 必须精确停止一次", async () => {
    browserGlobals.testWindow.__AGENT_FRIEND_SETTINGS__ = {
      ...DEFAULT_SETTINGS, voiceTunnelConsentAccepted: true,
    };
    const started = deferred<ReturnType<typeof call>>();
    vi.mocked(voiceApi.startCall).mockReturnValueOnce(started.promise);
    const store = useVoiceStore.getState();
    const starting = store.requestStart(selected);
    await vi.waitFor(() => expect(voiceApi.startCall).toHaveBeenCalledOnce());
    const stopping = store.hangUp();
    started.resolve(call("a"));
    await Promise.all([starting, stopping]);
    expect(voiceApi.stopCall).toHaveBeenCalledExactlyOnceWith("a");
    expect(voiceApi.startAgent).not.toHaveBeenCalled();
    expect(useVoiceStore.getState().phase).toBe("ended");
  });

  it("保留 Tauri runtime 准备失败的字符串诊断和准确阶段", async () => {
    tauriMocks.isTauri.mockReturnValue(true);
    browserGlobals.testWindow.__AGENT_FRIEND_SETTINGS__ = {
      ...DEFAULT_SETTINGS,
      voiceTunnelConsentAccepted: true,
    };
    vi.mocked(invoke).mockImplementation(async (command) => {
      if (command === "prepare_voice_runtime") {
        throw "tunnel_start_failed: cloudflared exited";
      }
      return undefined;
    });

    await useVoiceStore.getState().requestStart(selected);

    expect(useVoiceStore.getState().phase).toBe("error");
    expect(useVoiceStore.getState().diagnostic).toEqual({
      stage: "runtime_prepare",
      message: "tunnel_start_failed: cloudflared exited",
    });
    expect(voiceApi.startCall).not.toHaveBeenCalled();
  });

  it("joinRoom 后并行触发 startAgent，不等待 publishAudio 完成", async () => {
    browserGlobals.testWindow.__AGENT_FRIEND_SETTINGS__ = {
      ...DEFAULT_SETTINGS,
      voiceTunnelConsentAccepted: true,
    };
    const order: string[] = [];
    vi.mocked(voiceApi.startCall).mockImplementation(async () => {
      order.push("startCall");
      return {
        callId: "call-1",
        sessionId: "session-1",
        sessionCreatedAt: selected.expectedSessionCreatedAt,
        state: "pending",
        rtcAppId: "app",
        roomId: "room",
        userId: "user",
        token: "token",
        traceId: "trace-1",
      };
    });
    vi.mocked(voiceApi.startAgent).mockImplementation(async () => {
      order.push("startAgent");
    });
    rtcMocks.client.preflight.mockImplementation(async () => {
      order.push("preflight");
    });
    rtcMocks.client.prepare.mockImplementation(async () => {
      order.push("prepare");
    });
    rtcMocks.client.joinRoom.mockImplementation(async () => {
      order.push("joinRoom");
    });
    rtcMocks.client.startAudioCapture.mockImplementation(async () => {
      order.push("startAudioCapture");
    });
    rtcMocks.client.publishAudio.mockImplementation(async () => {
      order.push("publishAudio");
    });

    await useVoiceStore.getState().requestStart(selected);

    expect(order).toEqual([
      "preflight",
      "startCall",
      "prepare",
      "joinRoom",
      "startAgent",
      "startAudioCapture",
      "publishAudio",
    ]);
    expect(useVoiceStore.getState().phase).toBe("active");
    expect(useVoiceStore.getState().traceId).toBe("trace-1");
    expect(voiceApi.startCall).toHaveBeenCalledWith(
      expect.objectContaining({ traceId: expect.any(String), deferStart: true }),
    );
  });

  it("按后端 roundId 记录每轮第一次远端非零音量", async () => {
    browserGlobals.testWindow.__AGENT_FRIEND_SETTINGS__ = {
      ...DEFAULT_SETTINGS,
      voiceTunnelConsentAccepted: true,
    };
    const infoSpy = vi.spyOn(console, "info").mockImplementation(() => {});
    let callEventHandler: ((event: Parameters<Parameters<typeof voiceApi.subscribeCallEvents>[1]>[0]) => void) | null =
      null;
    vi.mocked(voiceApi.subscribeCallEvents).mockImplementation((_callId, onEvent) => {
      callEventHandler = onEvent;
      return vi.fn();
    });
    vi.mocked(voiceApi.startCall).mockResolvedValue({
      callId: "call-1",
      sessionId: "session-1",
      sessionCreatedAt: selected.expectedSessionCreatedAt,
      state: "pending",
      rtcAppId: "app",
      roomId: "room",
      userId: "user",
      token: "token",
      traceId: "trace-1",
    });
    vi.mocked(voiceApi.startAgent).mockResolvedValue(undefined);

    await useVoiceStore.getState().requestStart(selected);

    const createRtcClientMock = rtcMocks.createVolcRtcClient as unknown as {
      mock: { calls: Array<[RtcClientOptionsForTest]> };
    };
    const options = createRtcClientMock.mock.calls[0]?.[0];
    expect(options).toBeDefined();
    const emitCallEvent = (event: CallEventForTest) => {
      (callEventHandler as ((event: CallEventForTest) => void) | null)?.(event);
    };
    emitCallEvent({
      type: "callback",
      callId: "call-1",
      stage: "answering",
      roundId: 1,
    });
    options?.onRemoteAudioVolume?.({ userId: "bot-1", volume: 12 });
    options?.onRemoteAudioVolume?.({ userId: "bot-1", volume: 15 });
    emitCallEvent({
      type: "callback",
      callId: "call-1",
      stage: "answerFinish",
      roundId: 1,
    });
    emitCallEvent({
      type: "callback",
      callId: "call-1",
      stage: "answering",
      roundId: 2,
    });
    options?.onRemoteAudioVolume?.({ userId: "bot-1", volume: 18 });

    const remoteVolumeLogs = infoSpy.mock.calls
      .map(([message]) => String(message))
      .filter((message) => message.includes("event=frontend_first_remote_audio_volume"));
    expect(remoteVolumeLogs).toHaveLength(2);
    expect(remoteVolumeLogs[0]).toContain("roundId=1");
    expect(remoteVolumeLogs[1]).toContain("roundId=2");
  });

  it("用户侧字幕即使未标记 definite 也会把 UI 从播放态切回理解态", () => {
    expect(
      activityFromBackendEvent({
        type: "callback",
        callId: "call-1",
        stage: "subtitle",
        speaker: "user",
        definite: false,
        textLen: 4,
      }),
    ).toBe("user_detected");
  });

  it("空的 bot 字幕不会把 UI 切到播放态", () => {
    expect(
      activityFromBackendEvent({
        type: "callback",
        callId: "call-1",
        stage: "subtitle",
        speaker: "bot",
        definite: true,
        textLen: 0,
      }),
    ).toBeNull();
  });

  it("有内容的 bot 字幕会把 UI 切到播放态", () => {
    expect(
      activityFromBackendEvent({
        type: "callback",
        callId: "call-1",
        stage: "subtitle",
        speaker: "bot",
        definite: true,
        textLen: 4,
      }),
    ).toBe("speaking");
  });
});
