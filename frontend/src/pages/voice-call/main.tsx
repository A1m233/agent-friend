import "@/lib/logger";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { initializePermissionSync } from "@/lib/permissions";
import { installProductContextMenuPolicy } from "@/lib/contextMenu";
import { startUpdateWindowGuard } from "@/lib/app-updates/windowGuard";
import { voiceReadiness } from "@/lib/app-updates/voiceReadiness";
import "@/styles/index.css";
import { registerSettingsListener } from "@/lib/settings/listen";
import {
  startVoiceOwnerCommandListener,
  useVoiceStore,
} from "@/stores/voice";
import { VoiceCallApp } from "./App";

installProductContextMenuPolicy();
const stopUpdateGuard = startUpdateWindowGuard(voiceReadiness);
if (import.meta.hot) import.meta.hot.dispose(stopUpdateGuard);
const settingsReady = registerSettingsListener();
const stopCommands = startVoiceOwnerCommandListener();
if (import.meta.hot) import.meta.hot.dispose(stopCommands);

window.addEventListener("beforeunload", () => {
  if (useVoiceStore.getState().isOwner) {
    void useVoiceStore.getState().hangUp();
  }
});

void initializePermissionSync();

void settingsReady.then(() => {
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <VoiceCallApp />
    </StrictMode>,
  );
});
