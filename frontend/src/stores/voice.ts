import { invoke } from "@tauri-apps/api/core";
import { create } from "zustand";

import { voiceApi, voiceErrorMessage } from "@/services/api/voice";
import { VoiceCallResources } from "./voiceCallResources";
import { onVoiceEvent, publishVoiceSnapshot, sendVoiceEvent, serveVoiceSnapshots, watchVoiceSnapshots } from "./voiceSync";
import type {
  StartVoiceCallRequest,
  VoiceCallActivity,
  VoiceCallBackendEvent,
  VoiceCallDiagnostic,
  VoiceCallFailureStage,
  VoiceCallSnapshot,
  VoiceCallPhase,
} from "@/services/voice/types";
import { getCommittedSettingsSnapshot, setSetting } from "@/lib/settings";
import {
  hasPermissions,
  refreshPermissions,
  subscribePermissionSnapshot,
} from "@/lib/permissions";
import { waitForFeaturePermissions } from "@/lib/permissions/featureGuard";
import { readActiveChatSession } from "@/lib/active-chat-session";
import { blockUpdateDuring } from "@/lib/app-updates/windowBlockers";
import { isTauri } from "@/utils/tauri";
import { emitSessionsChanged } from "./sessions";
import { canStartVoiceCall, isVoiceCallLive } from "./voiceStateMachine";

const EVENT_HANGUP_REQUEST = "voice://hangup-request";
const EVENT_TOGGLE_MUTE_REQUEST = "voice://toggle-mute-request";
const EVENT_CONFIRM_TUNNEL_CONSENT = "voice://confirm-tunnel-consent";
const EVENT_CANCEL_TUNNEL_CONSENT = "voice://cancel-tunnel-consent";
const EVENT_WINDOW_SHOWN = "window://shown";

interface VoiceState extends VoiceCallSnapshot {
  isOwner: boolean;
  pendingStart: StartVoiceCallRequest | null;
  requestStart: (req?: StartVoiceCallRequest) => Promise<void>;
  requestStartFromAnyWindow: (req?: StartVoiceCallRequest) => Promise<void>;
  confirmTunnelConsent: () => Promise<void>;
  requestConfirmTunnelConsent: () => Promise<void>;
  cancelTunnelConsent: () => void;
  requestCancelTunnelConsent: () => Promise<void>;
  requestHangUp: () => Promise<void>;
  hangUp: () => Promise<void>;
  requestToggleMute: () => Promise<void>;
  toggleMute: () => Promise<void>;
  resetError: () => void;
  applyRemoteSnapshot: (snapshot: VoiceCallSnapshot) => void;
}

let active: VoiceCallResources | null = null;
let startRequest = 0;
let muteRevision = 0;
let permissionIntentAbortController: AbortController | null = null;

class VoiceStartCancelled extends Error {
  constructor() {
    super("voice start cancelled");
  }
}

function initialSnapshot(): VoiceCallSnapshot {
  return {
    phase: "idle",
    activity: "idle",
    callId: null,
    sessionId: null,
    sessionCreatedAt: null,
    traceId: null,
    startedAt: null,
    durationMs: 0,
    volumeLevel: 0,
    muted: false,
    error: null,
    diagnostic: null,
  };
}

function toSnapshot(state: VoiceState): VoiceCallSnapshot {
  return {
    phase: state.phase,
    activity: state.activity,
    callId: state.callId,
    sessionId: state.sessionId,
    sessionCreatedAt: state.sessionCreatedAt,
    traceId: state.traceId,
    startedAt: state.startedAt,
    durationMs: state.durationMs,
    volumeLevel: state.volumeLevel,
    muted: state.muted,
    error: state.error,
    diagnostic: state.diagnostic,
  };
}

function phaseIsFinished(phase: VoiceCallPhase): boolean {
  return phase === "idle" || phase === "ended" || phase === "error";
}

function diagnosticMessage(error: unknown): string {
  if (typeof error === "string" && error.trim()) return error.trim();
  if (error instanceof Error) return error.message;
  const friendly = error as { code?: unknown; friendly?: unknown };
  const code = typeof friendly.code === "string" ? friendly.code : null;
  const message = typeof friendly.friendly === "string" ? friendly.friendly : null;
  return [code, message].filter(Boolean).join(": ") || "unknown";
}

function toDiagnostic(stage: VoiceCallFailureStage, error: unknown): VoiceCallDiagnostic {
  return { stage, message: diagnosticMessage(error) };
}

function makeTraceId(): string {
  const randomUuid = globalThis.crypto?.randomUUID?.();
  if (randomUuid) return randomUuid;
  return `voice-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function nowMs(): number {
  return globalThis.performance?.now?.() ?? Date.now();
}

function logVoiceLatency(
  event: string,
  fields: Record<string, string | number | boolean | null | undefined>,
): void {
  const parts = Object.entries(fields)
    .filter(([, value]) => value !== null && value !== undefined)
    .map(([key, value]) => `${key}=${String(value)}`);
  console.info(`[voice][latency] event=${event}${parts.length ? ` ${parts.join(" ")}` : ""}`);
}

function throwIfStartCancelled(resource: VoiceCallResources): void {
  if (resource !== active) throw new VoiceStartCancelled();
}

// Intent exists before a call has a phase, during selection and inter-window handoff.
async function captureTarget(req: StartVoiceCallRequest): Promise<StartVoiceCallRequest> {
  const current = await blockUpdateDuring(readActiveChatSession);
  if (current?.sessionId && current.createdAt) {
    return { ...req, sessionId: current.sessionId, expectedSessionCreatedAt: current.createdAt };
  }
  return { ...req, newSession: current?.newSession === true };
}

function validTarget(req: StartVoiceCallRequest): boolean {
  return req.newSession === true
    ? !req.sessionId && !req.expectedSessionCreatedAt
    : Boolean(req.sessionId && req.expectedSessionCreatedAt);
}

function controlTarget(state: VoiceCallSnapshot) {
  return { callId: state.callId, traceId: state.traceId };
}

export function activityFromBackendEvent(event: VoiceCallBackendEvent): VoiceCallActivity | null {
  if (event.type === "ping") return null;
  const stage = event.stage?.toLowerCase();
  const speaker = event.speaker;
  if (stage === "subtitle") {
    if (speaker === "bot" && (event.textLen ?? 0) > 0) return "speaking";
    if (speaker === "user" && (event.definite || (event.textLen ?? 0) > 0)) {
      return "user_detected";
    }
    return null;
  }
  switch (stage) {
    case "listening":
      return "listening";
    case "thinking":
      return "thinking";
    case "answering":
      return "answering";
    case "answerfinish":
      return "listening";
    default:
      return null;
  }
}

export const useVoiceStore = create<VoiceState>((set, get) => {
  const publish = () => {
    publishVoiceSnapshot(toSnapshot(get()));
  };

  const setAndPublish = (partial: Partial<VoiceState>) => {
    set(partial);
    publish();
  };

  const startInternal = async (req: StartVoiceCallRequest) => {
    const traceId = req.traceId ?? makeTraceId();
    const resource = new VoiceCallResources(traceId);
    active = resource;
    const startMs = nowMs();
    console.info("[voice] startInternal", {
      sessionId: req.sessionId ?? "(new)",
      deferStart: req.deferStart ?? true,
      traceId,
    });
    logVoiceLatency("frontend_request_start", {
      traceId,
      sessionId: req.sessionId ?? null,
    });
    setAndPublish({
      isOwner: true,
      pendingStart: null,
      phase: "preparing_runtime",
      activity: "idle",
      callId: null,
      sessionId: req.sessionId ?? null,
      sessionCreatedAt: req.expectedSessionCreatedAt ?? null,
      traceId,
      startedAt: null,
      durationMs: 0,
      volumeLevel: 0,
      muted: false,
      error: null,
      diagnostic: null,
    });

    let callId: string | null = null;
    let stage: VoiceCallFailureStage = "runtime_prepare";
    let activeAnswerRoundId: number | null = null;
    let activeAnswerRoundStartedMs: number | null = null;
    const loggedRemoteVolumeRounds = new Set<number>();

    try {
      await focusVoiceCallWindow();
      throwIfStartCancelled(resource);
      if (isTauri()) {
        await resource.prepare(() => {
          if (resource === active) void get().hangUp();
        });
        throwIfStartCancelled(resource);
      }
      stage = "preflight";
      setAndPublish({ phase: "preflighting" });
      const { createVolcRtcClient } = await import("@/services/voice/rtcClient");
      throwIfStartCancelled(resource);
      const localRtcClient = createVolcRtcClient({
        onVolume: (volumeLevel) => {
          if (active !== resource || get().muted) return;
          if (volumeLevel > 0 && get().volumeLevel <= 0) {
            logVoiceLatency("frontend_first_local_volume", {
              traceId,
              callId,
              elapsedMs: Math.round(nowMs() - startMs),
              volumeLevel,
            });
          }
          setAndPublish({ volumeLevel });
        },
        onRemoteAudioFirstFrame: (event) => {
          if (active !== resource) return;
          logVoiceLatency("frontend_remote_audio_first_frame", {
            traceId,
            callId,
            elapsedMs: Math.round(nowMs() - startMs),
            remoteUserId: event.userId ?? null,
            isScreen: event.isScreen,
          });
        },
        onRemoteAudioVolume: (event) => {
          if (active !== resource) return;
          if (activeAnswerRoundId === null) return;
          if (loggedRemoteVolumeRounds.has(activeAnswerRoundId)) return;
          loggedRemoteVolumeRounds.add(activeAnswerRoundId);
          logVoiceLatency("frontend_first_remote_audio_volume", {
            traceId,
            callId,
            roundId: activeAnswerRoundId,
            elapsedMs: Math.round(nowMs() - startMs),
            roundElapsedMs:
              activeAnswerRoundStartedMs === null
                ? null
                : Math.round(nowMs() - activeAnswerRoundStartedMs),
            remoteUserId: event.userId ?? null,
            volumeLevel: event.volume,
          });
        },
        onError: (message) => {
          if (active !== resource) return;
          setAndPublish({
            error: message,
            diagnostic: { stage, message },
          });
        },
      });
      resource.client = localRtcClient;
      await localRtcClient.preflight();
      throwIfStartCancelled(resource);
      logVoiceLatency("frontend_preflight_ok", {
        traceId,
        elapsedMs: Math.round(nowMs() - startMs),
      });

      setAndPublish({ phase: "dialing" });
      stage = "start_call";
      resource.creation = voiceApi.startCall({
        ...req, deferStart: true, traceId, expectedVoiceInstanceId: resource.instanceId,
      });
      const call = await resource.creation;
      throwIfStartCancelled(resource);
      callId = call.callId;
      if (!call.sessionCreatedAt || (req.sessionId &&
          (req.sessionId !== call.sessionId || req.expectedSessionCreatedAt !== call.sessionCreatedAt))) {
        throw new Error("原会话已经变化，请先确认会话再拨号。");
      }
      console.info("[voice] startCall ok", {
        callId: call.callId,
        sessionId: call.sessionId,
        state: call.state,
        traceId: call.traceId,
      });
      logVoiceLatency("frontend_start_call_ok", {
        traceId: call.traceId,
        callId: call.callId,
        sessionId: call.sessionId,
        elapsedMs: Math.round(nowMs() - startMs),
      });
      setAndPublish({
        phase: "joining_room",
        activity: "idle",
        callId: call.callId,
        sessionId: call.sessionId,
        sessionCreatedAt: call.sessionCreatedAt,
        traceId: call.traceId,
      });
      resource.events = voiceApi.subscribeCallEvents(
        call.callId,
        (event) => {
          const activity = activityFromBackendEvent(event);
          const current = get();
          if (resource !== active || event.callId !== call.callId || current.callId !== call.callId || phaseIsFinished(current.phase)) return;

          const stage = event.stage?.toLowerCase();
          const roundId = typeof event.roundId === "number" ? event.roundId : null;
          if (roundId !== null) {
            if (stage === "answering") {
              activeAnswerRoundId = roundId;
              activeAnswerRoundStartedMs = nowMs();
            } else if (
              stage === "subtitle" &&
              event.speaker === "bot" &&
              (event.textLen ?? 0) > 0 &&
              activeAnswerRoundId === null
            ) {
              activeAnswerRoundId = roundId;
              activeAnswerRoundStartedMs = nowMs();
            } else if (stage === "answerfinish" && activeAnswerRoundId === roundId) {
              activeAnswerRoundId = null;
              activeAnswerRoundStartedMs = null;
            }
          }

          if (!activity) return;
          if (resource.speaking) clearTimeout(resource.speaking);
          setAndPublish({ activity });
          if (activity === "speaking") {
            resource.speaking = setTimeout(() => {
              const latest = get();
              if (resource === active && latest.callId === call.callId && latest.phase === "active" && latest.activity === "speaking") {
                setAndPublish({ activity: "listening" });
              }
            }, 2500);
          }
        },
        (error) => {
          console.warn("[voice] call event stream error", { callId: call.callId, error });
        },
      );

      stage = "rtc_join";
      throwIfStartCancelled(resource);
      await localRtcClient.prepare({
        rtcAppId: call.rtcAppId,
        roomId: call.roomId,
        userId: call.userId,
        token: call.token,
      });
      throwIfStartCancelled(resource);
      await localRtcClient.joinRoom();
      throwIfStartCancelled(resource);
      logVoiceLatency("frontend_rtc_join_ok", {
        traceId: call.traceId,
        callId: call.callId,
        elapsedMs: Math.round(nowMs() - startMs),
      });

      let startAgentDone = false;
      let startAgentError: unknown = null;
      const startAgentStartedMs = nowMs();
      const startAgentPromise = (async () => {
        try {
          logVoiceLatency("frontend_start_agent_request", {
            traceId: call.traceId,
            callId: call.callId,
            elapsedMs: Math.round(nowMs() - startMs),
          });
          await voiceApi.startAgent(call.callId);
          startAgentDone = true;
          logVoiceLatency("frontend_start_agent_ok", {
            traceId: call.traceId,
            callId: call.callId,
            elapsedMs: Math.round(nowMs() - startMs),
            durationMs: Math.round(nowMs() - startAgentStartedMs),
          });
        } catch (error) {
          startAgentError = error;
        }
      })();

      setAndPublish({ phase: "preparing_microphone", activity: "idle" });
      stage = "rtc_capture";
      await localRtcClient.startAudioCapture();
      throwIfStartCancelled(resource);
      logVoiceLatency("frontend_audio_capture_ok", {
        traceId: call.traceId,
        callId: call.callId,
        elapsedMs: Math.round(nowMs() - startMs),
      });

      stage = "rtc_publish";
      await localRtcClient.publishAudio();
      throwIfStartCancelled(resource);
      console.info("[voice] rtc join/capture/publish ok", {
        callId: call.callId,
        roomId: call.roomId,
        userId: call.userId,
      });
      logVoiceLatency("frontend_rtc_publish_ok", {
        traceId: call.traceId,
        callId: call.callId,
        elapsedMs: Math.round(nowMs() - startMs),
      });

      if (!startAgentDone) setAndPublish({ phase: "connecting_agent", activity: "idle" });
      stage = "start_agent";
      await startAgentPromise;
      if (startAgentError) throw startAgentError;
      throwIfStartCancelled(resource);
      console.info("[voice] startAgent ok", { callId: call.callId });

      logVoiceLatency("frontend_ready_to_talk", {
        traceId: call.traceId,
        callId: call.callId,
        sessionId: call.sessionId,
        elapsedMs: Math.round(nowMs() - startMs),
      });
      setAndPublish({
        phase: "active",
        activity: "listening",
        startedAt: Date.now(),
        durationMs: 0,
        diagnostic: null,
      });
      resource.duration = setInterval(() => {
        const state = get();
        if (active !== resource || !state.startedAt || !isVoiceCallLive(state.phase)) return;
        setAndPublish({ durationMs: Date.now() - state.startedAt });
      }, 1000);
    } catch (error) {
      if (error instanceof VoiceStartCancelled || active !== resource) {
        await resource.release();
        return;
      }
      console.warn("[voice] failed", { stage, message: diagnosticMessage(error) });
      if (stage === "rtc_capture" || stage === "rtc_publish") void refreshPermissions("manual");
      await resource.release();
      if (active !== resource) return;
      active = null;
      setAndPublish({
        phase: "error",
        isOwner: false,
        callId: null,
        activity: "idle",
        error: error instanceof Error ? error.message : voiceErrorMessage(error),
        diagnostic: toDiagnostic(stage, error),
      });
      if (callId) await emitSessionsChanged({ action: "voice-call-failed" });
    }
  };

  return {
    ...initialSnapshot(),
    isOwner: false,
    pendingStart: null,

    async requestStart(req = {}) {
      const state = get();
      if (!canStartVoiceCall(state.phase)) {
        await focusVoiceCallWindow();
        return;
      }

      const intent = ++startRequest;
      const captured = req.sessionId || req.newSession != null ? req : await captureTarget(req);
      if (intent !== startRequest || !canStartVoiceCall(get().phase)) return;
      if (!validTarget(captured)) {
        setAndPublish({
          ...initialSnapshot(), phase: "error", isOwner: false, pendingStart: null,
          error: "尚未确认通话目标，请先打开要通话的会话或新对话，再拨号。",
        });
        return;
      }
      const withSession = { ...captured, traceId: captured.traceId ?? makeTraceId() };
      const target = {
        traceId: withSession.traceId,
        sessionId: withSession.sessionId ?? null,
        sessionCreatedAt: withSession.expectedSessionCreatedAt ?? null,
        callId: null,
      };

      if (!hasPermissions(["microphone"])) {
        permissionIntentAbortController?.abort();
        const controller = new AbortController();
        permissionIntentAbortController = controller;
        const requestId = `voice-call-${makeTraceId()}`;
        setAndPublish({
          isOwner: true,
          ...target,
          phase: "waiting_permission_flow",
          activity: "idle",
          pendingStart: withSession,
          error: null,
          diagnostic: null,
        });
        await focusVoiceCallWindow();
        if (controller.signal.aborted || get().pendingStart !== withSession) return;
        void waitForFeaturePermissions(
          {
            requestId,
            reason: "feature_fallback",
            permissionIds: ["microphone"],
            sourceWindow: "voice-call",
          },
          controller.signal,
        ).then(
          (granted) => {
            if (permissionIntentAbortController === controller) {
              permissionIntentAbortController = null;
            }
            const current = get();
            if (
              controller.signal.aborted ||
              current.phase !== "waiting_permission_flow" ||
              current.pendingStart !== withSession
            ) {
              return;
            }
            if (!granted) {
              setAndPublish({
                isOwner: false,
                phase: "error",
                pendingStart: null,
                error: "需要先处理麦克风权限",
              });
              return;
            }
            setAndPublish({ phase: "idle", pendingStart: null });
            void get().requestStart(withSession);
          },
          (error) => {
            const current = get();
            if (controller.signal.aborted || current.phase !== "waiting_permission_flow") return;
            permissionIntentAbortController = null;
            setAndPublish({
              isOwner: false,
              phase: "error",
              pendingStart: null,
              error: error instanceof Error ? error.message : String(error),
            });
          },
        );
        return;
      }

      const consentAccepted = getCommittedSettingsSnapshot().voiceTunnelConsentAccepted;
      console.info("[voice] requestStart", {
        phase: state.phase,
        consentAccepted,
        reqSessionId: req.sessionId ?? null,
        resolvedSessionId: withSession.sessionId ?? null,
      });

      if (!consentAccepted) {
        setAndPublish({
          isOwner: true,
          ...target,
          phase: "confirming_tunnel",
          activity: "idle",
          pendingStart: withSession,
          error: null,
          diagnostic: null,
        });
        await focusVoiceCallWindow();
        return;
      }

      await startInternal(withSession);
    },

    async requestStartFromAnyWindow(req = {}) {
      if (get().isOwner || !isTauri()) {
        await get().requestStart(req);
        return;
      }
      const intent = ++startRequest;
      const captured = req.sessionId || req.newSession != null ? req : await captureTarget(req);
      if (intent === startRequest) await blockUpdateDuring(() => openVoiceCallWithStart(captured));
    },

    async confirmTunnelConsent() {
      const { phase, pendingStart } = get();
      if (phase !== "confirming_tunnel" || !pendingStart) return;
      await setSetting("voiceTunnelConsentAccepted", true);
      if (get().phase !== phase || get().pendingStart !== pendingStart) return;
      setAndPublish({
        pendingStart: null,
        phase: "idle",
        activity: "idle",
        diagnostic: null,
      });
      await get().requestStart(pendingStart);
    },

    async requestConfirmTunnelConsent() {
      if (get().isOwner || !isTauri()) {
        await get().confirmTunnelConsent();
        return;
      }
      await sendVoiceEvent(EVENT_CONFIRM_TUNNEL_CONSENT, controlTarget(get()));
    },

    cancelTunnelConsent() {
      if (get().phase !== "confirming_tunnel") return;
      setAndPublish({
        isOwner: false,
        phase: "idle",
        activity: "idle",
        pendingStart: null,
        diagnostic: null,
      });
    },

    async requestCancelTunnelConsent() {
      if (get().isOwner || !isTauri()) {
        get().cancelTunnelConsent();
        return;
      }
      await sendVoiceEvent(EVENT_CANCEL_TUNNEL_CONSENT, controlTarget(get()));
    },

    async requestHangUp() {
      const state = get();
      console.info("[voice][request] hangup", {
        isOwner: state.isOwner,
        phase: state.phase,
        callId: state.callId,
      });
      if (state.isOwner) {
        await get().hangUp();
        return;
      }
      console.info("[voice][request] hangup emit-owner", {
        phase: state.phase,
        callId: state.callId,
      });
      await sendVoiceEvent(EVENT_HANGUP_REQUEST, controlTarget(get()));
    },

    async hangUp() {
      const state = get();
      if (!state.isOwner || phaseIsFinished(state.phase) || state.phase === "stopping") return;
      const intent = ++startRequest;
      permissionIntentAbortController?.abort();
      permissionIntentAbortController = null;
      const resource = active;
      active = null;
      setAndPublish({
        ...initialSnapshot(), isOwner: false, phase: "ended", pendingStart: null,
      });
      let diagnostic: VoiceCallDiagnostic | null = null;
      if (resource) diagnostic = await resource.release();
      else if (state.callId) {
        await voiceApi.stopCall(state.callId).catch((error) => {
          diagnostic = toDiagnostic("stop_call", error);
        });
      }
      if (state.callId || resource?.creation) {
        await emitSessionsChanged({ sessionId: state.sessionId, action: "voice-call-stopped" });
      }
      if (diagnostic && intent === startRequest && get().phase === "ended") setAndPublish({ diagnostic });
    },

    async requestToggleMute() {
      const state = get();
      console.info("[voice][request] toggle-mute", {
        isOwner: state.isOwner,
        phase: state.phase,
        callId: state.callId,
        muted: state.muted,
        hasRtc: Boolean(active?.client),
      });
      if (state.isOwner || !isTauri()) {
        await get().toggleMute();
        return;
      }
      console.info("[voice][request] toggle-mute emit-owner", {
        phase: state.phase,
        callId: state.callId,
        muted: state.muted,
      });
      await sendVoiceEvent(EVENT_TOGGLE_MUTE_REQUEST, controlTarget(get()));
    },

    async toggleMute() {
      const state = get();
      console.info("[voice][owner] toggleMute invoked", {
        phase: state.phase,
        callId: state.callId,
        muted: state.muted,
        hasRtc: Boolean(active?.client),
      });
      const resource = active;
      if (!isVoiceCallLive(state.phase) || !resource?.client) {
        console.info("[voice][owner] toggleMute ignored", {
          phase: state.phase,
          callId: state.callId,
          hasRtc: Boolean(active?.client),
        });
        return;
      }

      const nextMuted = !state.muted;
      setAndPublish({
        muted: nextMuted,
        volumeLevel: nextMuted ? 0 : state.volumeLevel,
        diagnostic: null,
      });
      console.info("[voice][owner] toggleMute optimistic", {
        callId: state.callId,
        nextMuted,
      });

      let failed = false;
      const operation = ++muteRevision;
      await resource.client.setMuted(nextMuted).catch((error) => {
        if (resource !== active || operation !== muteRevision) return;
        failed = true;
        const diagnostic = toDiagnostic("rtc_mute", error);
        console.warn("[voice][owner] toggleMute rtc-set failed", {
          callId: state.callId,
          nextMuted,
          diagnostic,
        });
        setAndPublish({
          muted: state.muted,
          volumeLevel: state.muted ? 0 : get().volumeLevel,
          diagnostic,
        });
      });
      if (!failed) {
        console.info("[voice][owner] toggleMute rtc-set done", {
          callId: state.callId,
          muted: nextMuted,
        });
      }
    },

    resetError() {
      if (get().phase !== "error") return;
      setAndPublish({
        phase: "idle",
        activity: "idle",
        traceId: null,
        error: null,
        diagnostic: null,
      });
    },

    applyRemoteSnapshot(snapshot) {
      if (get().isOwner) return;
      set({ ...snapshot });
    },
  };
});

export async function focusVoiceCallWindow(): Promise<void> {
  if (!isTauri()) return;
  await invoke("open_voice_call").catch(() => {});
}

subscribePermissionSnapshot(() => {
  if (hasPermissions(["microphone"])) return;
  const state = useVoiceStore.getState();
  if (
    state.isOwner &&
    state.phase !== "waiting_permission_flow" &&
    state.phase !== "confirming_tunnel" &&
    isVoiceCallLive(state.phase)
  ) {
    void state.hangUp();
  }
});

async function openVoiceCallWithStart(req: StartVoiceCallRequest): Promise<void> {
  if (!isTauri()) return;
  await invoke("open_voice_call_with_start", { req }).catch(() => {});
}

export function startVoiceStateSubscriber(): () => void {
  return watchVoiceSnapshots((snapshot) => useVoiceStore.getState().applyRemoteSnapshot(snapshot));
}

export function startVoiceOwnerCommandListener(): () => void {
  const store = useVoiceStore.getState;
  let disposed = false;
  const subscriptions: Array<Promise<() => void>> = [];
  const consumePendingVoiceStart = async () => {
    if (disposed || !isTauri()) return;
    const intent = startRequest;
    const pending = await blockUpdateDuring(() =>
      invoke<StartVoiceCallRequest | null>("consume_pending_voice_start").catch(() => null),
    );
    if (disposed || !pending || intent !== startRequest) return;
    // A queued command from an old component must never select whatever
    // happens to be open by the time the call window receives it.
    await store().requestStart({ ...pending, newSession: pending.newSession === true });
  };
  const control = (name: string, run: (state: VoiceState) => void) => {
    subscriptions.push(onVoiceEvent<ReturnType<typeof controlTarget>>(name, (target) => {
      const state = store();
      if (!disposed && state.isOwner && target?.traceId && state.traceId === target.traceId
        && state.callId === target.callId) run(state);
    }));
  };
  control(EVENT_HANGUP_REQUEST, (s) => void s.hangUp());
  control(EVENT_TOGGLE_MUTE_REQUEST, (s) => void s.toggleMute());
  control(EVENT_CONFIRM_TUNNEL_CONSENT, (s) => void s.confirmTunnelConsent());
  control(EVENT_CANCEL_TUNNEL_CONSENT, (s) => s.cancelTunnelConsent());
  subscriptions.push(serveVoiceSnapshots(() => toSnapshot(store())));
  subscriptions.push(onVoiceEvent(EVENT_WINDOW_SHOWN, () => void consumePendingVoiceStart()).then((unlisten) => {
    void consumePendingVoiceStart();
    return unlisten;
  }));
  for (const stop of subscriptions) void stop.catch((error) => console.warn("[voice] subscription failed", error));
  return () => {
    disposed = true;
    for (const stop of subscriptions) void stop.then((fn) => fn?.()).catch(() => {});
  };
}
