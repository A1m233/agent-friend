import type { SessionDetail, SessionEvent } from "@/types/meta";
import { HistoryRowProjection } from "./historyRowPages";

/** Keep complete turn pages; a rewrite epoch invalidates all previously loaded pages. */
export function createSessionHistoryPages() {
  const entries = new Map<string, SessionDetail>();
  const events = (detail: SessionDetail): SessionEvent[] => detail.active_events ?? detail.events ?? [];
  const ids = new WeakMap<SessionDetail, Set<string>>();
  const projections = new WeakMap<SessionDetail, HistoryRowProjection>();
  return {
    clear() { entries.clear(); },
    discard(id: string) { entries.delete(id); },
    prune(ids: Set<string>) {
      for (const id of entries.keys()) if (!ids.has(id)) entries.delete(id);
    },
    get(id: string) { return entries.get(id); },
    hasNew(previous: SessionDetail, incoming: SessionEvent[]) {
      const known = ids.get(previous) ?? new Set(events(previous).map(event => event.uuid));
      return incoming.some(event => !known.has(event.uuid));
    },
    rows(detail: SessionDetail) {
      if (!detail.active_events && !detail.events) throw new Error("session detail is missing events");
      let projection = projections.get(detail);
      if (!projection) {
        projection = new HistoryRowProjection(detail, events(detail));
        projections.set(detail, projection);
      }
      return projection.rows;
    },
    accept(detail: SessionDetail, older = false): SessionDetail {
      const previous = entries.get(detail.session_id);
      if (previous === detail || (previous && (previous.revision ?? 0) > (detail.revision ?? 0))) return previous;
      let merged = detail;
      if (previous && detail.history_epoch !== undefined
        && previous.history_epoch === detail.history_epoch) {
        const prior = events(previous);
        const incoming = events(detail);
        if (older) {
          const seen = ids.get(previous)!;
          const prefix = incoming.filter(event => !seen.has(event.uuid));
          merged = { ...previous, active_events: [...prefix, ...prior], history_cursor: detail.history_cursor };
          const projection = projections.get(previous);
          if (projection) {
            projection.prepend(prefix);
            projections.delete(previous);
            projections.set(merged, projection);
          }
          for (const event of prefix) seen.add(event.uuid);
          ids.delete(previous);
          ids.set(merged, seen);
        } else {
          const start = prior.findIndex((event) => event.uuid === incoming[0]?.uuid);
          if (start >= 0) merged = { ...detail, active_events: [...prior.slice(0, start), ...incoming],
            history_cursor: previous.history_cursor };
        }
      }
      if (!ids.has(merged)) ids.set(merged, new Set(events(merged).map(event => event.uuid)));
      entries.set(detail.session_id, merged);
      return merged;
    },
  };
}
