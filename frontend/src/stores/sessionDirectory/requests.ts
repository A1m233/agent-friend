import { sessionsApi } from "@/services";
import type {
  DirectoryScope,
  SessionDirectoryChanges,
  SessionDirectoryPage,
  SessionDirectoryQuery,
} from "@/services/api/sessions";
import type { SessionSummary } from "@/types/meta";

export type ScopeOptions = { scope?: DirectoryScope; include_config?: boolean };
export type Page = Omit<SessionDirectoryPage, "watermark"> & { watermark: string | null };
export const PAGE_SIZE = 50;
const MAX_IDS = 100;

export function inScope(item: SessionSummary, scope: DirectoryScope) {
  return scope === "all" || Boolean(item.archived_at) === (scope === "archived");
}

// Date.parse rounds the Python timestamp to milliseconds. Preserve the remainder
// for simultaneous rows; otherwise sorting a live update can invert a page seam.
function micros(value: string): number {
  const fraction = /\.(\d+)/.exec(value)?.[1] ?? "";
  return Date.parse(value) * 1000 + Number(fraction.padEnd(6, "0").slice(3, 6));
}

export function orderRows(a: SessionSummary, b: SessionSummary): number {
  const difference = micros(b.updated_at) - micros(a.updated_at);
  if (difference || a.session_id === b.session_id) return difference;
  return a.session_id < b.session_id ? -1 : 1;
}

export function hasStatus(error: unknown, status: number) {
  return typeof error === "object" && error !== null && "status" in error && error.status === status;
}

async function legacyPage(params: SessionDirectoryQuery): Promise<Page> {
  const read = (archived: boolean) => sessionsApi.list({
    ...(!params.include_config && { navigation: true }),
    ...(archived && { archived: true }),
    ...(params.q !== undefined && { q: params.q }),
  });
  let items = params.scope === "all"
    ? (await Promise.all([read(false), read(true)])).flat().sort(orderRows)
    : await read(params.scope === "archived");
  if (params.ids) {
    const ids = new Set(params.ids);
    items = items.filter(row => ids.has(row.session_id));
  }
  return { items, prev_cursor: null, next_cursor: null, watermark: null };
}

export async function requestPage(params: SessionDirectoryQuery, legacyIds = params.ids): Promise<Page> {
  if (typeof sessionsApi.directory === "function") {
    try {
      return await sessionsApi.directory(params);
    } catch (error) {
      // Only an old service lacking the route should cause a full-list read.
      if (!hasStatus(error, 404)) throw error;
    }
  }
  return legacyPage({ ...params, ids: legacyIds });
}

const reads = new Map<string, Promise<SessionDirectoryChanges>>();
const listeners = new Set<(changes: SessionDirectoryChanges) => void>();
const announced = new WeakSet<SessionDirectoryChanges>();

export function onDirectoryChanges(listener: (changes: SessionDirectoryChanges) => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function announce(changes: SessionDirectoryChanges) {
  if (announced.has(changes)) return;
  announced.add(changes);
  for (const listener of listeners) listener(changes);
}

export function forgetRequests() {
  reads.clear();
}

export function requestChanges(after: string) {
  const pending = reads.get(after);
  if (pending) return pending;
  const read = sessionsApi.directoryChanges(after);
  reads.set(after, read);
  // Share one read across the views of this notification. A later signal
  // may already be newer than the server snapshot of an unfinished request.
  queueMicrotask(() => {
    if (reads.get(after) === read) reads.delete(after);
  });
  return read;
}

export async function readIds(
  ids: string[],
  { scope = "active", include_config = true }: ScopeOptions,
  isCurrent?: () => boolean,
) {
  const unique = [...new Set(ids)];
  const items: SessionSummary[] = [];
  let after: string | null = null;
  for (let start = 0; start < unique.length; start += MAX_IDS) {
    if (isCurrent && !isCurrent()) break;
    const batch = unique.slice(start, start + MAX_IDS);
    const params = { scope, include_config, ids: batch, limit: batch.length };
    // A legacy list already covers all the explicit targets in one read.
    const page = await requestPage(params, unique);
    if (page.watermark === null) return { items: page.items, after: null };
    // The earliest watermark also covers mutations racing later batches.
    if (start === 0) after = page.watermark;
    items.push(...page.items);
  }
  return { items, after };
}

export async function lookupSessions(ids: string[], options: ScopeOptions = {}) {
  return (await readIds(ids, options)).items;
}
