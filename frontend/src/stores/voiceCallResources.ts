import { invoke } from "@tauri-apps/api/core";
import { voiceApi } from "@/services/api/voice";
import {
  getLocalServiceSnapshot, subscribeLocalService, type LocalServiceSnapshot,
} from "@/services/runtime";
import type { RtcClient } from "@/services/voice/rtcClient";
import type { StartVoiceCallResponse, VoiceCallDiagnostic } from "@/services/voice/types";

/**
 * Retain the original resources through asynchronous stop. A second call may
 * be active by the time the first stop returns, even in the same WebView.
 */
export class VoiceCallResources {
  readonly requestId: string;
  private preparedInstanceId?: string;
  client?: RtcClient;
  creation?: Promise<StartVoiceCallResponse>;
  events?: () => void;
  duration?: ReturnType<typeof setInterval>;
  speaking?: ReturnType<typeof setTimeout>;
  private preparation?: Promise<LocalServiceSnapshot>;
  private runtimeSubscription?: () => void;
  private releasing?: Promise<VoiceCallDiagnostic | null>;
  private runtimeGone = false;

  constructor(requestId: string) {
    this.requestId = requestId;
  }

  get instanceId() {
    return this.preparedInstanceId;
  }

  async prepare(onLost: () => void) {
    const expected = await getLocalServiceSnapshot("voice");
    if (this.releasing) return;
    this.preparation = invoke<LocalServiceSnapshot>("prepare_voice_runtime", {
      requestId: this.requestId, expected,
    });
    const ready = await this.preparation;
    if (this.releasing) return;
    if (!ready?.instanceId || ready.phase !== "ready" || ready.hostId !== expected.hostId) {
      throw new Error("暂时无法确认语音服务，请稍后重试。");
    }
    this.preparedInstanceId = ready.instanceId;
    this.runtimeSubscription = subscribeLocalService("voice", (next) => {
      if (this.releasing || (next.hostId === ready.hostId && next.revision <= ready.revision)) return;
      // A blocked control channel alone does not prove the process has gone.
      const exited = next.phase === "stopped" || next.error?.code === "service_process_exited";
      if (!exited && next.hostId === ready.hostId
        && (!next.instanceId || next.instanceId === ready.instanceId)) return;
      this.runtimeGone = true;
      onLost();
    });
  }

  release(): Promise<VoiceCallDiagnostic | null> {
    if (!this.releasing) {
      if (this.duration) clearInterval(this.duration);
      if (this.speaking) clearTimeout(this.speaking);
      this.events?.();
      this.runtimeSubscription?.();
      this.releasing = this.close();
    }
    return this.releasing;
  }

  private async close(): Promise<VoiceCallDiagnostic | null> {
    let diagnostic: VoiceCallDiagnostic | null = null;
    const releaseRtc = this.client?.cleanup().catch((error) => {
      diagnostic = { stage: "rtc_cleanup", message: String(error) };
    });
    // If cancellation won while POST /calls was in flight, its response may
    // still contain a live call ID. Stop that call before releasing the tunnel.
    const call = await this.creation?.catch(() => undefined);
    if (call && !this.runtimeGone) {
      await voiceApi.stopCall(call.callId).catch((error) => {
        diagnostic = { stage: "stop_call", message: String(error) };
      });
    }
    await releaseRtc;
    if (this.preparation) {
      await this.preparation.catch(() => undefined);
      await invoke("stop_voice_tunnel", { requestId: this.requestId }).catch((error) => {
        diagnostic ??= { stage: "stop_call", message: String(error) };
      });
    }
    return diagnostic;
  }
}
