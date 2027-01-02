import { create } from "zustand";
import {
  canControlRequest, canInstall, canRetryDownload, getAppUpdateStatus, listenAppUpdates, runAppUpdateAction, updateReason,
  type AppUpdateAction, type AppUpdateSnapshot,
} from "@/lib/settings/appUpdates";

interface AppUpdateState {
  snapshot: AppUpdateSnapshot | null;
  pending: AppUpdateAction["action"] | null;
  error: string | null;
  refresh: () => Promise<void>;
  request: (request: AppUpdateAction) => Promise<void>;
}

// The WebView belongs to one host. Reads, action receipts and events share its revision order.
function accept(snapshot: AppUpdateSnapshot) {
  useAppUpdateStore.setState((state) =>
    state.snapshot && state.snapshot.revision >= snapshot.revision
      ? state
      : { snapshot, error: null },
  );
}

export const useAppUpdateStore = create<AppUpdateState>((set, get) => ({
  snapshot: null,
  pending: null,
  error: null,
  async refresh() {
    const before = get().snapshot;
    try {
      const snapshot = await getAppUpdateStatus();
      accept(snapshot);
      if (get().snapshot?.revision === snapshot.revision) set({ error: null });
    } catch (error) {
      if (get().snapshot === before) set({ error: updateReason(error) });
    }
  },
  async request(request) {
    const { snapshot, pending } = get();
    if (pending || !snapshot?.supported) return;
    if (request.action === "install" || request.action === "retry") {
      if (request.version !== snapshot.targetVersion) {
        set({ error: updateReason("invalid_candidate") });
        return;
      }
      if (request.action === "retry" ? !canRetryDownload(snapshot) : !canInstall(snapshot)) return;
    }
    if (request.action === "cancel" || request.action === "resume") {
      if (request.requestId !== snapshot.manualRequest?.id || request.version !== snapshot.targetVersion
        || !canControlRequest(snapshot, request.action)) {
        set({ error: "本次更新状态已变化，请查看最新进度。" });
        return;
      }
    }
    set({ pending: request.action, error: null });
    try {
      accept(await runAppUpdateAction(request));
    } catch (error) {
      // A missing receipt must never trigger a second install or flip the switch again.
      await get().refresh();
      if (request.action === "cancel" || request.action === "resume") {
        const latest = get().snapshot;
        if (latest && latest.revision > snapshot.revision
          && (latest.manualRequest?.id !== request.requestId || !canControlRequest(latest, request.action))) return;
      }
      set({ error: updateReason(error, "操作结果未确认，请核对当前状态。") });
    } finally {
      set({ pending: null });
    }
  },
}));

/** Register before reading. A focus change only re-reads the local state, never checks GitHub. */
export function startAppUpdateSync() {
  let stopped = false;
  let subscribing = false;
  let unlisten: (() => void) | undefined;
  async function sync() {
    if (subscribing) return;
    if (!unlisten) {
      subscribing = true;
      try {
        unlisten = await listenAppUpdates((snapshot) => {
          if (!stopped) accept(snapshot);
        });
      } catch {
        // A failed subscription still allows a read. Reconnect on the next focus.
      } finally {
        subscribing = false;
      }
    }
    if (stopped) unlisten?.();
    else await useAppUpdateStore.getState().refresh();
  }
  void sync();
  window.addEventListener("focus", sync);
  return () => {
    stopped = true;
    window.removeEventListener("focus", sync);
    unlisten?.();
  };
}
