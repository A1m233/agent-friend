import { hasPendingChatInputs, useConversationStore } from "@/stores/conversation";
import { useDraftStore } from "@/stores/drafts";
import { useStartupTextStore } from "@/stores/startupTextState";
import { useVoiceInputStore } from "@/stores/voiceInput";
import { canStartVoiceInput } from "@/stores/voiceInputStateMachine";
import { voiceReadiness } from "./voiceReadiness";
import type { WindowReadiness } from "./windowGuard";

export const chatReadiness: WindowReadiness = {
  busy() {
    const { workspaces, submissions } = useDraftStore.getState();
    const chat = useConversationStore.getState();
    const { entry } = useStartupTextStore.getState();
    const { phase, latestTranscript } = useVoiceInputStore.getState();
    return Object.values(workspaces).some(({ text, attachments, references }) =>
      text.length > 0 || attachments.length > 0 || references.length > 0,
    ) || Object.keys(submissions).length > 0
      || hasPendingChatInputs()
      || !!chat.editingMessage
      || Object.keys(chat.pendingEditRuns).length > 0
      || chat.modelSwitching || chat.approvalModeChanging
      || (!!entry && entry.phase !== "received")
      || !!latestTranscript || !canStartVoiceInput(phase)
      || voiceReadiness.busy();
  },
  subscribe(check) {
    const stops = [
      useDraftStore.subscribe(check),
      useConversationStore.subscribe(check),
      useStartupTextStore.subscribe(check),
      useVoiceInputStore.subscribe(check),
      voiceReadiness.subscribe(check),
    ];
    return () => stops.forEach((stop) => stop());
  },
};
