import { error, info, warn } from "@tauri-apps/plugin-log";

const FRAME_RE =
  /\(?(?:[^()]*?\/)?([^/()\s]+\.(?:tsx?|jsx?|mjs|cjs))(?::\d+)?:\d+\)?/;
const TAURI_STALE_CALLBACK_RE =
  /^\[TAURI\] Couldn't find callback id \d+\. This might happen when the app is reloaded while Rust is running an asynchronous operation\.$/;
const TAURI_STALE_CALLBACK_THROTTLE_MS = 5_000;

// A module instance belongs to one WebView. Only the known reload warning
// shares a bucket; never retain arbitrary message text, objects or stacks.
let staleCallbacks: {
  firstAt: number;
  lastAt: number;
  count: number;
  timer?: ReturnType<typeof setTimeout>;
} | undefined;

function pickCaller(): string {
  const stack = new Error().stack ?? "";
  const lines = stack.split("\n").slice(3);
  for (const line of lines) {
    const m = FRAME_RE.exec(line);
    if (m) return m[1];
  }
  return "unknown";
}

function safeStringify(v: unknown): string {
  try {
    return JSON.stringify(v);
  } catch {
    return String(v);
  }
}

function finishStaleCallbacks() {
  const batch = staleCallbacks;
  staleCallbacks = undefined;
  if (!batch || batch.count === 1) return;
  clearTimeout(batch.timer);
  globalThis.removeEventListener?.("pagehide", finishStaleCallbacks);
  forward("warn", [
    `[TAURI] Stale callbacks including first: count=${batch.count} firstAt=${batch.firstAt} lastAt=${batch.lastAt}`,
  ]);
}

function repeatedStaleCallback(): boolean {
  const now = Date.now();
  if (staleCallbacks && (now < staleCallbacks.lastAt ||
    now - staleCallbacks.firstAt >= TAURI_STALE_CALLBACK_THROTTLE_MS)) {
    finishStaleCallbacks();
  }
  if (!staleCallbacks) {
    staleCallbacks = { firstAt: now, lastAt: now, count: 1 };
    return false;
  }
  staleCallbacks.count++;
  staleCallbacks.lastAt = now;
  if (staleCallbacks.timer === undefined) {
    const delay = TAURI_STALE_CALLBACK_THROTTLE_MS - (now - staleCallbacks.firstAt);
    staleCallbacks.timer = setTimeout(finishStaleCallbacks, delay);
    globalThis.addEventListener?.("pagehide", finishStaleCallbacks);
  }
  return true;
}

function forward(level: "info" | "warn" | "error", args: unknown[]) {
  try {
    const plain = args.length === 1 && typeof args[0] === "string" ? args[0] : undefined;
    if (level === "warn" && plain && TAURI_STALE_CALLBACK_RE.test(plain) && repeatedStaleCallback()) return;
    const message = plain ?? args.map((a) => typeof a === "string" ? a : safeStringify(a)).join(" ");
    const fn = level === "info" ? info : level === "warn" ? warn : error;
    void fn(message, { file: pickCaller() }).catch(() => {});
  } catch {
    // Serialization and IPC failures must not interrupt the caller or log recursively.
  }
}

function patch() {
  const orig = {
    info: console.info.bind(console),
    warn: console.warn.bind(console),
    error: console.error.bind(console),
  };

  console.info = (...args: unknown[]) => {
    orig.info(...args);
    forward("info", args);
  };
  console.warn = (...args: unknown[]) => {
    orig.warn(...args);
    forward("warn", args);
  };
  console.error = (...args: unknown[]) => {
    orig.error(...args);
    forward("error", args);
  };
}

const SENTINEL = Symbol.for("agent-friend.console-patched");
type PatchedConsole = typeof console & { [SENTINEL]?: boolean };

if (!(console as PatchedConsole)[SENTINEL]) {
  patch();
  (console as PatchedConsole)[SENTINEL] = true;
}
