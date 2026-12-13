import { invoke } from "@tauri-apps/api/core";
import { isTauri } from "@/utils/tauri";

export interface ChatUiPersistence {
  lastChatSessionId: string | null;
  lastChatSessionCreatedAt?: string;
}

export const DEFAULT_CHAT_UI_PERSISTENCE: ChatUiPersistence = {
  lastChatSessionId: null,
};

function normalizeSessionId(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

export function normalizeChatUiPersistence(value: unknown): ChatUiPersistence {
  if (!value || typeof value !== "object") return DEFAULT_CHAT_UI_PERSISTENCE;
  const state = value as Partial<ChatUiPersistence>;
  const lastChatSessionId = normalizeSessionId(state.lastChatSessionId);
  const createdAt = state.lastChatSessionCreatedAt;
  return { lastChatSessionId, ...(lastChatSessionId && typeof createdAt === "string" && createdAt
    ? { lastChatSessionCreatedAt: createdAt } : {}) };
}

export async function getChatUiPersistence(): Promise<ChatUiPersistence> {
  if (!isTauri()) return DEFAULT_CHAT_UI_PERSISTENCE;
  return normalizeChatUiPersistence(await invoke("get_chat_ui_persistence"));
}

let lastWrite = Promise.resolve();

export async function setLastChatSessionId(sessionId: string | null, createdAt?: string): Promise<void> {
  if (!isTauri()) return;
  // Keep an older selection from overwriting a later creation identity or explicit New.
  const write = lastWrite.then(() => invoke<void>("set_last_chat_session_id", {
    payload: { sessionId: normalizeSessionId(sessionId), ...(sessionId && createdAt ? { createdAt } : {}) },
  }));
  lastWrite = write.catch(() => {});
  return write;
}
