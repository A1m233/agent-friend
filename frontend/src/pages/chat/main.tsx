import "@/lib/logger";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { initializePermissionSync } from "@/lib/permissions";
import "@/styles/index.css";
// tdesign-chat 散件样式（仅对话窗加载；桌宠窗不引）。
import "@tdesign-react/chat/es/style/index.js";
import { AppToaster } from "@/components/app/AppToaster";
import { installProductContextMenuPolicy } from "@/lib/contextMenu";
import { startUpdateWindowGuard } from "@/lib/app-updates/windowGuard";
import { chatReadiness } from "@/lib/app-updates/windowReadiness";
import { registerSettingsListener } from "@/lib/settings/listen";
import { startSessionsChangedSubscriber } from "@/stores";
import { startVoiceStateSubscriber } from "@/stores/voice";
import { ChatApp } from "./App";
import { MigrationRecoveryBoundary } from "@/pages/settings/data-migration/MigrationRecoveryBoundary";
import { recordStartupMilestone } from "@/lib/startup-evidence";
import "./layout.css";

recordStartupMilestone("module-loaded");
installProductContextMenuPolicy();
const stopUpdateGuard = startUpdateWindowGuard(chatReadiness);
if (import.meta.hot) import.meta.hot.dispose(stopUpdateGuard);
const settingsReady = registerSettingsListener();
startSessionsChangedSubscriber();
const stopVoiceState = startVoiceStateSubscriber();
if (import.meta.hot) import.meta.hot.dispose(stopVoiceState);

void initializePermissionSync();

void settingsReady.then(() => {
  recordStartupMilestone("settings-ready");
  createRoot(document.getElementById("root")!).render(
    <MigrationRecoveryBoundary>
      <StrictMode>
        <ChatApp />
        <AppToaster />
      </StrictMode>
    </MigrationRecoveryBoundary>,
  );
});
