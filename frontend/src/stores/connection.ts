import { create } from "zustand";
import { BRIDGE_DEFAULT_URL } from "@/constants";
import { checkHealth } from "@/services";
import { subscribeLocalService, type LocalServiceSnapshot } from "@/services/runtime";

export type ConnectionStatus = "unknown" | "online" | "offline";

interface ConnectionState {
  bridgeUrl: string;
  status: ConnectionStatus;
  bridge?: LocalServiceSnapshot;
  voice?: LocalServiceSnapshot;
}

export const useConnectionStore = create<ConnectionState>(() => ({
  bridgeUrl: BRIDGE_DEFAULT_URL,
  status: "unknown",
}));

/** One health loop per WebView. An earlier instance's /healthz must never mark its successor online. */
export function startConnectionMonitor() {
  let disposed = false;
  let sequence = 0;
  let checking = false;
  let timer: ReturnType<typeof setTimeout>;
  const schedule = () => {
    clearTimeout(timer);
    timer = setTimeout(() => void check(), 3000);
  };
  const check = async () => {
    if (disposed || checking) return;
    clearTimeout(timer);
    checking = true;
    const attempt = ++sequence;
    const ok = await checkHealth();
    if (disposed || attempt !== sequence) return;
    checking = false;
    const { bridge } = useConnectionStore.getState();
    const online = ok && (!bridge || bridge.phase === "ready");
    useConnectionStore.setState({ status: online ? "online" : "offline" });
    schedule();
  };
  const offBridge = subscribeLocalService("bridge", (bridge) => {
    const previous = useConnectionStore.getState().bridge;
    // Replace a probe only if it could already have reached a prior ready service.
    // A probe waiting for the first native startup can finish against that startup.
    if (previous?.phase === "ready" && (bridge.phase !== "ready" || bridge.instanceId !== previous.instanceId)) {
      sequence++;
      checking = false;
      schedule();
    }
    if (bridge.phase !== "ready") {
      useConnectionStore.setState({ bridge, status: bridge.phase === "starting" ? "unknown" : "offline" });
      return;
    }
    const unchanged = previous?.phase === "ready" && bridge.instanceId === previous.instanceId;
    useConnectionStore.setState(unchanged ? { bridge } : { bridge, status: "unknown" });
    if (!unchanged) void check();
  });
  const offVoice = subscribeLocalService("voice", (voice) => useConnectionStore.setState({ voice }));
  window.addEventListener("online", check);
  window.addEventListener("focus", check);
  void check();
  return () => {
    disposed = true;
    clearTimeout(timer);
    offBridge();
    offVoice();
    window.removeEventListener("online", check);
    window.removeEventListener("focus", check);
  };
}
