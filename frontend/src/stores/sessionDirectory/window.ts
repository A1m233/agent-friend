import type { DirectoryScope, SessionDirectoryChanges } from "@/services/api/sessions";
import type { SessionSummary } from "@/types/meta";

import {
  announce, hasStatus, inScope, orderRows, PAGE_SIZE,
  readIds, requestChanges, requestPage, type Page, type ScopeOptions,
} from "./requests";

const MAX_PAGES = 5;

export interface DirectorySnapshot {
  items: SessionSummary[];
  query: string;
  hasPrev: boolean;
  hasNext: boolean;
  loading: boolean;
  loaded: boolean;
  error: boolean;
}

function empty(query: string): DirectorySnapshot {
  return {
    items: [], query, hasPrev: false, hasNext: false,
    loading: false, loaded: false, error: false,
  };
}

interface Flight {
  done: Promise<void>;
  wake: boolean;
  hint?: string;
  edge?: "next" | "prev";
}

type Operation = "refresh" | "prev" | "next" | "changes";

/** A bounded slice of one query. Cursor and change watermarks have independent lifetimes. */
export class DirectoryWindow {
  private readonly scope: DirectoryScope;
  private readonly config: boolean;
  private readonly ids?: Set<string>;
  private readonly listeners = new Set<() => void>();
  private snapshot: DirectorySnapshot;
  private watermark: string | null = null;
  private pages: Page[] = [];
  private anchor: string | null = null;
  private flight?: Flight;

  constructor(options: ScopeOptions & { q?: string; ids?: string[] } = {}) {
    this.scope = options.scope ?? "active";
    this.config = options.include_config ?? false;
    this.ids = options.ids && new Set(options.ids);
    this.snapshot = empty(options.q ?? "");
  }

  getSnapshot = () => ({ ...this.snapshot, watermark: this.watermark });
  getVisibleSnapshot = () => this.snapshot;

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  setAnchor = (id: string | null) => { this.anchor = id; };

  retire() {
    if (!this.flight) return;
    this.flight = undefined;
    if (this.snapshot.loading) {
      this.publish({ ...this.snapshot, loading: false, error: !this.snapshot.loaded });
    }
  }

  reset = () => {
    this.flight = undefined;
    this.pages = [];
    this.anchor = null;
    this.watermark = null;
    this.publish(empty(this.snapshot.query));
  };

  refresh = (query = this.snapshot.query) => {
    if (query !== this.snapshot.query) {
      this.pages = [];
      this.anchor = null;
      this.watermark = null;
      this.snapshot = empty(query);
    }
    return this.start("refresh");
  };

  loadNext = () => this.more("next");
  loadPrev = () => this.more("prev");

  catchUp = (hint?: string): Promise<void> => {
    const { watermark } = this;
    const { loaded } = this.snapshot;
    if (hint && watermark === hint && !this.snapshot.error) return Promise.resolve();
    if (this.flight) {
      // Never drop a notification that arrives after a page/change query started.
      if (!hint || hint !== this.flight.hint) {
        this.flight.wake = true;
        this.flight.hint = hint;
      }
      return this.flight.done;
    }
    return this.start(loaded && watermark ? "changes" : "refresh", hint);
  };

  private more(direction: "prev" | "next") {
    const available = direction === "next" ? this.snapshot.hasNext : this.snapshot.hasPrev;
    if (this.flight) {
      if (available && !this.snapshot.loading) this.flight.edge = direction;
      return this.flight.done;
    }
    return available ? this.start(direction) : Promise.resolve();
  }

  private start(operation: Operation, hint?: string) {
    const flight: Flight = { done: Promise.resolve(), wake: false, hint };
    this.flight = flight;
    flight.done = this.drain(flight, operation);
    return flight.done;
  }

  private async drain(flight: Flight, operation: Operation) {
    if (operation !== "changes") this.publish({ ...this.snapshot, loading: true, error: false });
    while (this.flight === flight) {
      try {
        const after = this.watermark;
        if (operation === "changes" && after) {
          const change = await requestChanges(after);
          if (this.flight !== flight) return;
          announce(change);
          await this.reconcile(flight, this.pages, change);
        } else if (this.ids) {
          await this.reloadTargets(flight, this.ids);
        } else if (operation === "next" || operation === "prev") {
          await this.extend(flight, operation);
        } else {
          await this.rebase(flight);
        }
      } catch (error) {
        if (this.flight !== flight) return;
        // A replacement bridge may predate directory changes. Probe its page
        // capability before falling back to the legacy listing.
        if (operation === "changes" && this.watermark && hasStatus(error, 404)) {
          operation = "refresh";
          continue;
        }
        this.publish({ ...this.snapshot, loading: false, error: true });
      }
      if (this.flight !== flight) return;
      if (flight.edge) {
        const direction = flight.edge;
        flight.edge = undefined;
        if (direction === "next" ? this.snapshot.hasNext : this.snapshot.hasPrev) {
          operation = direction;
          this.publish({ ...this.snapshot, loading: true });
          continue;
        }
      }
      if (!flight.wake || (flight.hint && flight.hint === this.watermark)) {
        this.flight = undefined;
        return;
      }
      flight.wake = false;
      operation = "changes";
    }
  }

  private publish(snapshot: DirectorySnapshot) {
    this.snapshot = snapshot;
    for (const listener of this.listeners) listener();
  }

  private commit(flight: Flight, pages: Page[], watermark: string | null) {
    if (this.flight !== flight) return;
    const previous = this.snapshot;
    // Progress across unrelated rows is internal bookkeeping. Do not publish
    // it to the visible list or wake virtual rows for another view's change.
    this.watermark = watermark;
    if (pages === this.pages && !previous.error && !previous.loading) return;
    const items = pages === this.pages ? previous.items : pages.flatMap(page => page.items);
    this.pages = pages;
    this.publish({
      query: previous.query, items, loaded: true, loading: false, error: false,
      hasPrev: Boolean(pages[0]?.prev_cursor), hasNext: Boolean(pages.at(-1)?.next_cursor),
    });
  }

  private params() {
    return {
      scope: this.scope, limit: PAGE_SIZE, include_config: this.config,
      ...(this.snapshot.query || this.scope === "archived" ? { q: this.snapshot.query } : {}),
    };
  }

  private async rebase(flight: Flight, unstable?: Set<string>) {
    // A moving or removed anchor cannot define the old viewport. Prefer a nearby
    // surviving identity; only fall back to the newest page after bounded retries.
    const { items, hasPrev } = this.snapshot;
    const anchor = this.anchor ?? (hasPrev ? items[0]?.session_id : null);
    if (anchor) {
      const pos = items.findIndex(item => item.session_id === anchor);
      const candidates = [anchor, items[pos + 1]?.session_id, items[pos - 1]?.session_id];
      for (const id of candidates) {
        if (!id || unstable?.has(id)) continue;
        try {
          const page = await requestPage({ ...this.params(), around_id: id });
          this.commit(flight, [page], page.watermark);
          return;
        } catch (error) {
          if (this.flight !== flight) return;
          if (!hasStatus(error, 409)) throw error;
        }
      }
    }
    const page = await requestPage(this.params());
    this.commit(flight, [page], page.watermark);
  }

  private async extend(flight: Flight, direction: "prev" | "next") {
    const next = direction === "next";
    const cursor = next ? this.pages.at(-1)?.next_cursor : this.pages[0]?.prev_cursor;
    const after = this.watermark;
    if (!cursor || !after) return;
    let page: Page;
    try {
      page = await requestPage({ ...this.params(), cursor });
    } catch (error) {
      if (this.flight !== flight) return;
      if (!hasStatus(error, 409)) throw error;
      return this.rebase(flight);
    }
    if (this.flight !== flight) return;
    if (page.watermark === null) return this.commit(flight, [page], null);
    if (!page.items.length) return this.rebase(flight);
    const pages = next
      ? [...this.pages, page].slice(-MAX_PAGES)
      : [page, ...this.pages].slice(0, MAX_PAGES);
    if (page.watermark !== after) {
      // Reading page n+1 does not update page n. Reconcile both before advancing.
      const change = await requestChanges(after);
      if (this.flight !== flight) return;
      announce(change);
      return this.reconcile(flight, pages, change);
    }
    this.commit(flight, pages, after);
  }

  private async reloadTargets(flight: Flight, ids: Set<string>) {
    const { items, after } = await readIds([...ids], {
      scope: this.scope, include_config: this.config,
    }, () => this.flight === flight);
    this.commit(flight, [pointPage(items, after)], after);
  }

  private async updateTargets(flight: Flight, ids: Set<string>, change: SessionDirectoryChanges) {
    if (change.reset) return this.reloadTargets(flight, ids);
    const affected = change.items.filter(item => ids.has(item.session_id));
    const removed = change.removed.filter(id => ids.has(id));
    if (!affected.length && !removed.length) {
      return this.commit(flight, this.pages, change.watermark);
    }
    const current = new Map(this.snapshot.items.map(item => [item.session_id, item]));
    for (const id of removed) current.delete(id);
    for (const item of affected) current.delete(item.session_id);
    // A title-only target is fully described by the change batch. Only an
    // editor inheriting model settings needs to fetch live configuration.
    let rows = affected.filter(item => inScope(item, this.scope));
    if (this.config && rows.length) {
      const result = await readIds(rows.map(item => item.session_id), {
        scope: this.scope, include_config: true,
      });
      rows = result.items;
    }
    for (const item of rows) current.set(item.session_id, item);
    this.commit(flight, [pointPage([...current.values()], change.watermark)], change.watermark);
  }

  private async reconcile(flight: Flight, pages: Page[], change: SessionDirectoryChanges) {
    if (!change.reset && !change.items.length && !change.removed.length) {
      return this.commit(flight, pages, change.watermark);
    }
    if (this.ids) return this.updateTargets(flight, this.ids, change);
    if (change.reset) return this.rebase(flight);
    const updates = new Map(change.items.map(item => [item.session_id, item]));
    const removed = new Set(change.removed);
    const current = new Map<string, SessionSummary>();
    const positions = new Map<string, Page>();
    const first = pages[0].items[0];
    const last = pages.at(-1)?.items.at(-1);
    const before = Boolean(pages[0].prev_cursor);
    const after = Boolean(pages.at(-1)?.next_cursor);
    const bounded = before || after;
    let changed = false;
    let reposition = false;
    const moved = new Set<string>();
    for (const page of pages) {
      for (const item of page.items) {
        if (current.has(item.session_id)) reposition = true;
        current.set(item.session_id, item);
        positions.set(item.session_id, page);
      }
    }
    // Restrict server-side Unicode matching and configuration lookups to
    // relevant ids. A message in a different conversation must not rerun a
    // complete substring search or reload every task's model configuration.
    const ids = change.items.filter(item => inScope(item, this.scope)
      && (this.config || (this.snapshot.query.trim() && current.get(item.session_id)?.title !== item.title)))
      .map(item => item.session_id);
    if (ids.length) {
      const result = await requestPage({ ...this.params(), ids, limit: ids.length });
      if (this.flight !== flight) return;
      if (result.watermark !== change.watermark) return this.rebase(flight);
      for (const id of ids) {
        updates.delete(id);
        removed.add(id);
      }
      for (const item of result.items) {
        removed.delete(item.session_id);
        updates.set(item.session_id, item);
      }
    }
    for (const id of removed) {
      if (current.delete(id)) {
        changed = true;
        moved.add(id);
        if (bounded) reposition = true;
      }
    }
    for (const [id, item] of updates) {
      const previous = current.get(id);
      const visible = inScope(item, this.scope);
      if (!previous && !visible) continue;
      if (!previous && first && last &&
        ((before && orderRows(item, first) < 0) || (after && orderRows(item, last) > 0))) continue;
      changed = true;
      if (!visible || !previous || orderRows(previous, item) !== 0 || previous.created_at !== item.created_at) {
        moved.add(id);
        const page = positions.get(id);
        if (bounded && (!page || !visible || !canReorderInside(page, item))) reposition = true;
      }
      if (visible) current.set(id, item);
      else current.delete(id);
    }
    if (reposition || current.size > MAX_PAGES * PAGE_SIZE) return this.rebase(flight, moved);
    if (!changed) return this.commit(flight, pages, change.watermark);
    const patched = moved.size && !bounded
      ? [pointPage([...current.values()].sort(orderRows), change.watermark)]
      : pages.map(page => {
        if (!page.items.some(item => updates.has(item.session_id))) return page;
        const items = page.items.map(item => updates.get(item.session_id) ?? item);
        if (items.some(item => moved.has(item.session_id))) items.sort(orderRows);
        return { ...page, items };
      });
    this.commit(flight, patched, change.watermark);
  }
}

/** A keyset cursor points to the *old* boundary. Reusing it after moving
 * that boundary would lose later inserts in the gap left behind. */
function canReorderInside(page: Page, item: SessionSummary) {
  const first = page.items[0];
  const last = page.items[page.items.length - 1];
  if (page.prev_cursor && (item.session_id === first.session_id || orderRows(item, first) < 0)) return false;
  if (page.next_cursor && (item.session_id === last.session_id || orderRows(item, last) > 0)) return false;
  return true;
}

function pointPage(items: SessionSummary[], watermark: string | null): Page {
  return { items, watermark, prev_cursor: null, next_cursor: null };
}
