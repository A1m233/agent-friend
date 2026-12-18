import { getSettingsSnapshot, refreshSettings, subscribeSettings } from "@/lib/settings";
import {
  syncDocumentTheme,
  type ThemeRoot,
} from "@/lib/settings/theme";
import { isTauri } from "@/utils/tauri";

export { syncDocumentTheme } from "@/lib/settings/theme";

export function syncDocumentThemeFromSettingsSnapshot(root?: ThemeRoot): void {
  syncDocumentTheme(getSettingsSnapshot().theme, root);
}

let registration: Promise<void> | null = null;
let unlistenSettings: (() => void) | null = null;
let generation = 0;

/** Release the page subscription during HMR; a disposed bootstrap cannot update a new page. */
export function unregisterSettingsListener(): void {
  generation += 1;
  unlistenSettings?.();
  unlistenSettings = null;
  registration = null;
}

/**
 * 各 HTML 入口在 createRoot() 之前等待一次，保证首屏使用当前设置。
 *
 * 监听主进程广播的 settings://changed，把"必须在 DOM 上立刻生效"的副作用
 * （theme → document.documentElement + TDesign 的 theme-mode）独立于 React 树执行。
 * 这样即使某个入口没有使用 useSetting，也能跟随全局主题变更。
 */
export function registerSettingsListener(): Promise<void> {
  if (registration) return registration;
  syncDocumentThemeFromSettingsSnapshot();
  if (!isTauri()) return Promise.resolve();
  const token = ++generation;
  const listener = subscribeSettings();
  const current = () => token === generation;
  let refreshing = false;
  const resume = () => {
    if (!current() || refreshing || (typeof document !== "undefined" && document.hidden)) return;
    refreshing = true;
    void refreshSettings(current).finally(() => { refreshing = false; });
  };
  window.addEventListener?.("focus", resume);
  window.addEventListener?.("pageshow", resume);
  if (typeof document !== "undefined") document.addEventListener("visibilitychange", resume);
  unlistenSettings = () => {
    listener.dispose();
    window.removeEventListener?.("focus", resume);
    window.removeEventListener?.("pageshow", resume);
    if (typeof document !== "undefined") document.removeEventListener("visibilitychange", resume);
  };
  registration = (async () => {
    try {
      await listener.ready;
    } catch (error) {
      console.warn("settings change subscription unavailable", error);
    }
    if (current()) await refreshSettings(current);
  })();
  return registration;
}

if (import.meta.hot) import.meta.hot.dispose(unregisterSettingsListener);
