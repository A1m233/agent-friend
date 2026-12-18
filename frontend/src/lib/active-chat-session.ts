import { emit, listen, type UnlistenFn } from "@tauri-apps/api/event";
import { isTauri } from "@/utils/tauri";

const ACTIVE_SESSION_EVENT = "chat://active-session";
const ACTIVE_SESSION_REQUEST_EVENT = "chat://active-session-request";

export interface ActiveChatSessionPayload {
  sessionId: string | null;
  createdAt?: string;
  newSession?: boolean;
}

interface SessionResponse extends ActiveChatSessionPayload {
  requestId?: string;
}

async function broadcast<T>(name: string, payload: T): Promise<void> {
  if (isTauri()) await emit(name, payload);
  else window.dispatchEvent(new CustomEvent<T>(name, { detail: payload }));
}

async function subscribe<T>(name: string, callback: (payload: T) => void): Promise<UnlistenFn> {
  if (isTauri()) return listen<T>(name, (event) => callback(event.payload));
  const listener = (event: Event) => callback((event as CustomEvent<T>).detail);
  window.addEventListener(name, listener);
  return () => window.removeEventListener(name, listener);
}

export function publishActiveChatSession(selection: ActiveChatSessionPayload): Promise<void> {
  return broadcast(ACTIVE_SESSION_EVENT, selection).catch(() => {});
}

// A dial must obtain the chat owner's current choice. A missing reply, or a
// reply to someone else's request, never means "create a new session".
export function readActiveChatSession(): Promise<ActiveChatSessionPayload | null> {
  const requestId = crypto.randomUUID();
  return new Promise((resolve) => {
    let stop: UnlistenFn | undefined;
    let done = false;
    const finish = (selection: ActiveChatSessionPayload | null) => {
      if (done) return;
      done = true;
      clearTimeout(timeout);
      stop?.();
      resolve(selection);
    };
    const timeout = setTimeout(() => finish(null), 2000);
    void subscribe<SessionResponse>(ACTIVE_SESSION_EVENT, (selection) => {
      if (selection?.requestId === requestId) finish(selection);
    }).then((unlisten) => {
      if (done) return unlisten();
      stop = unlisten;
      return broadcast(ACTIVE_SESSION_REQUEST_EVENT, { requestId });
    }).catch(() => finish(null));
  });
}

export function subscribeActiveChatSession(
  callback: (sessionId: string | null) => void,
): () => void {
  let disposed = false;
  let stop: UnlistenFn | undefined;
  let pending: string | undefined = crypto.randomUUID();
  void subscribe<SessionResponse>(ACTIVE_SESSION_EVENT, (selection) => {
    if (disposed || (selection.requestId && selection.requestId !== pending)) return;
    pending = undefined;
    callback(selection.sessionId);
  }).then((unlisten) => {
    if (disposed) return unlisten();
    stop = unlisten;
    if (pending) return broadcast(ACTIVE_SESSION_REQUEST_EVENT, { requestId: pending });
  }).catch(() => {});
  return () => {
    disposed = true;
    stop?.();
  };
}

export function subscribeActiveChatSessionRequests(
  current: () => ActiveChatSessionPayload,
): () => void {
  let disposed = false;
  let stop: UnlistenFn | undefined;
  void subscribe<{ requestId?: string }>(ACTIVE_SESSION_REQUEST_EVENT, (req) => {
    if (!disposed) {
      void broadcast(ACTIVE_SESSION_EVENT, { ...current(), requestId: req?.requestId }).catch(() => {});
    }
  }).then((unlisten) => {
    if (disposed) unlisten();
    else stop = unlisten;
  }).catch(() => {});
  return () => {
    disposed = true;
    stop?.();
  };
}
