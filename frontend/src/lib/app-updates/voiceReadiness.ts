import { useVoiceStore } from "@/stores/voice";
import { canStartVoiceCall } from "@/stores/voiceStateMachine";
import type { WindowReadiness } from "./windowGuard";

export const voiceReadiness: WindowReadiness = {
  busy() {
    const { phase, pendingStart } = useVoiceStore.getState();
    return pendingStart !== null || !canStartVoiceCall(phase);
  },
  subscribe: (check) => useVoiceStore.subscribe(check),
};
