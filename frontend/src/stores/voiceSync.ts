import { emit, listen, type UnlistenFn } from "@tauri-apps/api/event";
import type { VoiceCallSnapshot } from "@/services/voice/types";
import { isTauri } from "@/utils/tauri";

const STATE = "voice://state";
const REQUEST = "voice://snapshot-request";
type VoiceUpdate = VoiceCallSnapshot & { owner: string; revision: number; replyTo?: string };
const owner = crypto.randomUUID();
let revision = 0;

export async function sendVoiceEvent<T>(name: string, payload: T) {
  if (isTauri()) await emit(name, payload).catch(() => {});
  else window.dispatchEvent(new CustomEvent(name, { detail: payload }));
}

export async function onVoiceEvent<T>(name: string, handle: (value: T) => void): Promise<UnlistenFn> {
  if (isTauri()) return listen<T>(name, ({ payload }) => handle(payload));
  const listener = (event: Event) => handle((event as CustomEvent<T>).detail);
  window.addEventListener(name, listener);
  return () => window.removeEventListener(name, listener);
}

export function publishVoiceSnapshot(snapshot: VoiceCallSnapshot, replyTo?: string) {
  void sendVoiceEvent<VoiceUpdate>(STATE, { ...snapshot, owner, revision: ++revision, replyTo });
}

export async function serveVoiceSnapshots(current: () => VoiceCallSnapshot): Promise<UnlistenFn> {
  const stop = await onVoiceEvent<{ id?: string }>(REQUEST, (request) => {
    publishVoiceSnapshot(current(), request?.id);
  });
  // Wake subscribers that loaded before this window or saw its previous owner.
  publishVoiceSnapshot(current());
  return stop;
}

export function watchVoiceSnapshots(apply: (snapshot: VoiceCallSnapshot) => void): () => void {
  let disposed = false;
  let stop: UnlistenFn | undefined;
  let pending: string | undefined;
  let provisional: { owner: string; revision: number; snapshot: VoiceCallSnapshot } | undefined;
  let currentOwner: string | undefined;
  let lastRevision = 0;
  const request = () => {
    if (disposed) return;
    pending = crypto.randomUUID();
    void sendVoiceEvent(REQUEST, { id: pending });
  };
  const receive = ({ owner: origin, revision: seq, replyTo, ...snapshot }: VoiceUpdate) => {
    if (disposed || !origin || !Number.isSafeInteger(seq)) return;
    if (replyTo && replyTo !== pending) return;
    if (origin !== currentOwner) {
      // Async events may outlive a reloaded WebView. Only a fresh reply
      // establishes which owner is entitled to replace the current state.
      if (!replyTo) {
        if (!pending || provisional?.owner !== origin) {
          provisional = { owner: origin, revision: seq, snapshot };
          request();
        } else if (seq > provisional.revision) {
          provisional = { owner: origin, revision: seq, snapshot };
        }
        return;
      }
      currentOwner = origin;
      lastRevision = 0;
    }
    if (replyTo) {
      pending = undefined;
      // A live update can overtake the first response from a verified owner.
      if (provisional?.owner === origin && provisional.revision > seq) {
        seq = provisional.revision;
        snapshot = provisional.snapshot;
      }
      provisional = undefined;
    }
    if (seq <= lastRevision) return;
    lastRevision = seq;
    apply(snapshot);
  };
  void onVoiceEvent<VoiceUpdate>(STATE, receive).then((cleanup) => {
    if (disposed) return cleanup?.();
    stop = cleanup;
    request();
  }).catch(() => {});
  window.addEventListener("focus", request);
  return () => {
    disposed = true;
    stop?.();
    window.removeEventListener("focus", request);
  };
}
