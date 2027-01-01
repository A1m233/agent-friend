import { BRIDGE_BASE_URL } from "@/constants";
import { ensureLocalServiceReady } from "@/services/runtime";

/** Voice owns a connection for the call. Drafts renew only on actual edits. */
export function retainSessionUsage(sessionId: string | null, owner: "voice" | "draft" = "voice"): () => void {
  let disposed = false;
  let source: EventSource | undefined;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let delay = 1000;
  if (sessionId !== null) {
    const connect = () => {
      void ensureLocalServiceReady("bridge").then(() => {
        if (disposed) return;
        const path = `${BRIDGE_BASE_URL}/v1/sessions/${encodeURIComponent(sessionId)}/usage`;
        source = new EventSource(owner === "draft" ? `${path}?draft=true` : path);
        if (owner === "draft") {
          source.onerror = () => {
            source?.close();
            source = undefined;
          };
        }
      }).catch(() => {
        if (!disposed && owner === "voice") {
          retry = setTimeout(connect, delay);
          delay = Math.min(delay * 2, 10_000);
        }
      });
    };
    connect();
  }
  return () => {
    disposed = true;
    clearTimeout(retry);
    source?.close();
  };
}
