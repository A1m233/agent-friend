import { useEffect, useMemo, useSyncExternalStore } from "react";

import { DirectoryWindow } from "./window";
import { forgetRequests, type ScopeOptions } from "./requests";

export { lookupSessions, onDirectoryChanges } from "./requests";
export { DirectoryWindow } from "./window";

export const activeDirectory = new DirectoryWindow();
export const archivedDirectory = new DirectoryWindow({ scope: "archived" });
const consumers = new Set<DirectoryWindow>();

function readers() {
  return [activeDirectory, archivedDirectory, ...consumers].filter(view => {
    const { loaded, loading, error } = view.getVisibleSnapshot();
    return loaded || loading || error;
  });
}

export function hasDirectoryReaders() {
  return readers().length > 0;
}

export function hasLegacyReaders() {
  return readers().some(view => {
    const { loaded, watermark } = view.getSnapshot();
    return loaded && !watermark;
  });
}

export async function catchUpDirectories(hint?: string) {
  await Promise.all(readers().map(view => view.catchUp(hint)));
}

/** Fence earlier bridge replies without evicting the last confirmed view. */
export function retireDirectoryReads() {
  forgetRequests();
  for (const view of [activeDirectory, archivedDirectory, ...consumers]) view.retire();
}

export function resetDirectories() {
  forgetRequests();
  activeDirectory.reset();
  archivedDirectory.reset();
  for (const view of consumers) {
    view.reset();
    void view.refresh();
  }
}

export function useDirectoryWindow(view: DirectoryWindow) {
  const state = useSyncExternalStore(view.subscribe, view.getVisibleSnapshot);
  return {
    ...state, refresh: view.refresh, setAnchor: view.setAnchor,
    loadNext: view.loadNext, loadPrev: view.loadPrev,
  };
}

function usePicker(view: DirectoryWindow, enabled: boolean) {
  useEffect(() => {
    if (!enabled) return;
    consumers.add(view);
    void view.refresh();
    return () => {
      consumers.delete(view);
      view.reset();
    };
  }, [view, enabled]);
  return useDirectoryWindow(view);
}

export function useSessionDirectory({
  scope = "active", include_config = false, q = "", enabled = true,
}: ScopeOptions & { q?: string; enabled?: boolean } = {}) {
  const view = useMemo(
    () => new DirectoryWindow({ scope, include_config, q }), [scope, include_config, q],
  );
  return usePicker(view, enabled);
}

/** Re-rendering another task or re-reading an unchanged task page must not
 * re-query session titles. Compare the set of requested identities by value. */
export function useSessionLookup(ids: string[], {
  scope = "active", include_config = true, enabled = true,
}: ScopeOptions & { enabled?: boolean } = {}) {
  const key = useMemo(() => JSON.stringify([...new Set(ids)]), [ids]);
  const view = useMemo(
    () => new DirectoryWindow({ scope, include_config, ids: JSON.parse(key) as string[] }),
    [scope, include_config, key],
  );
  return usePicker(view, enabled && ids.length > 0);
}
