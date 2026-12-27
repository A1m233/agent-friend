import "@/lib/logger";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { initializePermissionSync } from "@/lib/permissions";
import { installProductContextMenuPolicy } from "@/lib/contextMenu";
import { startUpdateWindowGuard } from "@/lib/app-updates/windowGuard";
import { voiceReadiness } from "@/lib/app-updates/voiceReadiness";
import "@/styles/index.css";
import { registerSettingsListener } from "@/lib/settings/listen";
import { startVoiceStateSubscriber } from "@/stores/voice";
import { PetApp } from "./App";

installProductContextMenuPolicy();
const stopUpdateGuard = startUpdateWindowGuard(voiceReadiness);
if (import.meta.hot) import.meta.hot.dispose(stopUpdateGuard);
const settingsReady = registerSettingsListener();
const stopVoiceState = startVoiceStateSubscriber();
if (import.meta.hot) import.meta.hot.dispose(stopVoiceState);

void initializePermissionSync();

void settingsReady.then(() => {
  createRoot(document.getElementById("root")!).render(
    <StrictMode>
      <PetApp />
    </StrictMode>,
  );
});
