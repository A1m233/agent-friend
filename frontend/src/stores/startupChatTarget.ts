import { create } from "zustand";

/** A fresh object represents a navigation choice, even when the user selects New twice. */
export type StartupChatTarget =
  | { kind: "unresolved" }
  | { kind: "new" }
  | { kind: "existing"; sessionId: string; createdAt: string };

export const useStartupChatTargetStore = create<{
  target: StartupChatTarget;
  restoringSessionId: string | null;
  restoreRejected: boolean;
}>(() => ({
  target: { kind: "unresolved" },
  restoringSessionId: null,
  restoreRejected: false,
}));

export function selectStartupChatTarget(target: StartupChatTarget, restoringSessionId: string | null = null): void {
  useStartupChatTargetStore.setState({ target, restoringSessionId, restoreRejected: false });
}
