import { create } from "zustand";
import type { ModelRuntimeConfig } from "@/lib/model-config";
import type { SessionApprovalMode } from "@/services/api/sessions";
import type { ChatMessage } from "@/types/chat";
import type { StartupChatTarget } from "./startupChatTarget";

type ConfirmedTarget = Exclude<StartupChatTarget, { kind: "unresolved" }>;

export interface StartupText {
  phase: "waiting" | "submitting" | "unknown" | "received" | "failed";
  target: ConfirmedTarget;
  sessionId: string;
  runId: string;
  messageId: string;
  text: string;
  /** Local presentation only. Never insert this into the journal or a run snapshot. */
  preview: ChatMessage;
  openingCreatedAt?: string;
  modelChoice?: ModelRuntimeConfig;
  approvalMode: SessionApprovalMode;
  reason?: string;
}

/** One in-memory consent, scoped to the desktop window's first startup. */
export const useStartupTextStore = create<{ available: boolean; entry: StartupText | null }>(() => ({
  available: true, entry: null,
}));
