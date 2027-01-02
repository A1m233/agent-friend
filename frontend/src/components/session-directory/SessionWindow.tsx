import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, type ReactNode } from "react";
import { observeElementOffset, useVirtualizer } from "@tanstack/react-virtual";
import { Button, ScrollArea, SidebarMenu, SidebarMenuItem } from "@/components/ui";
import type { SessionSummary } from "@/types/meta";
import { cn } from "@/utils/cn";

interface DirectoryPages {
  hasPrev: boolean;
  hasNext: boolean;
  loading: boolean;
  error?: boolean;
  loadPrev: () => Promise<void>;
  loadNext: () => Promise<void>;
  refresh?: () => Promise<void>;
  setAnchor: (sessionId: string | null) => void;
}

interface SessionWindowProps {
  items: readonly SessionSummary[];
  directory: DirectoryPages;
  renderRow: (item: SessionSummary) => ReactNode;
  estimateSize: number;
  className?: string;
  viewportClassName?: string;
  rowClassName?: string;
  "aria-label"?: string;
  empty?: ReactNode;
  queryKey?: string;
  sidebar?: boolean;
}

interface Anchor {
  key: string;
  updatedAt: string;
  offset: number;
}

const OVERSCAN = 4;

/** Only the current bounded page window is indexed. Rows can move, even within a page. */
export function SessionWindow({
  items, directory, renderRow, estimateSize, className, viewportClassName,
  rowClassName, "aria-label": label, empty, queryKey, sidebar = false,
}: SessionWindowProps) {
  const viewport = useRef<HTMLDivElement>(null);
  const anchors = useRef<Anchor[]>([]);
  const previousQuery = useRef(queryKey);
  const notifyOffset = useRef<((offset: number, scrolling: boolean) => void) | null>(null);
  const { setAnchor, hasPrev, hasNext, loading, error, loadPrev, loadNext } = directory;
  const keys = useMemo(() => items.map((s) => JSON.stringify([s.session_id, s.created_at])), [items]);
  const indexes = useMemo(() => new Map(keys.map((key, i) => [key, i])), [keys]);
  const getItemKey = useCallback((index: number) => keys[index], [keys]);
  const virtualizer = useVirtualizer<HTMLDivElement, HTMLElement>({
    count: items.length,
    getScrollElement: () => viewport.current,
    observeElementOffset: (instance, notify) => {
      notifyOffset.current = notify;
      return observeElementOffset(instance, notify);
    },
    getItemKey,
    estimateSize: () => estimateSize,
    overscan: OVERSCAN,
  });
  const visible = virtualizer.getVirtualItems();
  const total = virtualizer.getTotalSize();

  const remember = useCallback(() => {
    const element = viewport.current;
    if (!element || !element.clientHeight) return;
    const y = element.scrollTop;
    const first = virtualizer.getVirtualItemForOffset(y);
    if (!first || (!hasPrev && y <= 0)) {
      anchors.current = [];
      setAnchor(null);
      return;
    }
    // If a message moves the first visible row to the top, or it's archived,
    // keep a stationary neighbour at its previous pixel position instead.
    anchors.current = [first.index, first.index + 1, first.index - 1].flatMap((i) => {
      const row = virtualizer.measurementsCache[i];
      return row && items[i]
        ? [{ key: keys[i], updatedAt: items[i].updated_at, offset: y - row.start }]
        : [];
    });
    setAnchor(items[first.index]?.session_id ?? null);
  }, [hasPrev, items, keys, setAnchor, virtualizer]);

  useLayoutEffect(() => {
    const element = viewport.current;
    if (!element) return;
    // The virtualizer keeps measurements by key beyond page eviction.
    for (const key of virtualizer.itemSizeCache.keys()) {
      if (!indexes.has(String(key))) virtualizer.itemSizeCache.delete(key);
    }
    if (previousQuery.current !== queryKey) {
      previousQuery.current = queryKey;
      element.scrollTop = 0;
    } else {
      for (const anchor of anchors.current) {
        const index = indexes.get(anchor.key);
        if (index === undefined || items[index].updated_at !== anchor.updatedAt) continue;
        const row = virtualizer.measurementsCache[index];
        if (row) element.scrollTop = Math.max(0, row.start + anchor.offset);
        break;
      }
    }
    // The DOM scroll event arrives asynchronously. Update the virtual range in
    // the same layout pass so a large prepend never paints an empty viewport.
    if (virtualizer.scrollOffset !== element.scrollTop) notifyOffset.current?.(element.scrollTop, false);
    remember();
  }, [indexes, items, queryKey, remember, virtualizer]);

  const pageAtEdge = useCallback(() => {
    const element = viewport.current;
    if (!element?.clientHeight || !items.length || loading) return;
    const margin = Math.min(estimateSize * OVERSCAN, element.clientHeight / 2);
    const below = total - element.clientHeight - element.scrollTop;
    if (hasNext && below <= margin) return loadNext();
    if (hasPrev && element.scrollTop <= margin) return loadPrev();
  }, [estimateSize, hasNext, hasPrev, items.length, loadNext, loadPrev, loading, total]);

  useEffect(() => {
    if (!error) void pageAtEdge();
  }, [error, pageAtEdge, visible]);

  const Container = sidebar ? SidebarMenu : "div";
  const Row = sidebar ? SidebarMenuItem : "div";
  // Keep the first rows accessible while the real viewport is being measured.
  const rows = visible.length ? visible : items.slice(0, OVERSCAN).map((_, index) => ({ index }));
  return (
    <ScrollArea
      className={className}
      viewportRef={viewport}
      viewportClassName={cn("vertical-page-viewport", viewportClassName)}
      onViewportScroll={() => {
        remember();
        if (!error) void pageAtEdge();
      }}
      aria-label={label}
      role={label ? "region" : undefined}
    >
      {!items.length ? empty : (
        <div className="relative w-full" style={{ height: total, overflowAnchor: "none" }}>
          <Container
            className={cn("absolute inset-x-0 top-0", sidebar && "gap-0 pr-2.5")}
            style={{ transform: `translateY(${visible[0]?.start ?? 0}px)` }}
          >
            {rows.map(({ index }) => (
              <Row
                key={keys[index]}
                data-index={index}
                data-session-id={items[index].session_id}
                data-created-at={items[index].created_at}
                ref={virtualizer.measureElement}
                className={cn(sidebar && "pb-1", rowClassName)}
              >
                {renderRow(items[index])}
              </Row>
            ))}
          </Container>
        </div>
      )}
      {error && items.length > 0 && (
        <Button
          className="sticky bottom-0 w-full"
          size="sm"
          variant="outline"
          onClick={() => void (pageAtEdge() ?? directory.refresh?.())}
        >
          重新加载会话
        </Button>
      )}
    </ScrollArea>
  );
}
