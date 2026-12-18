import type { PushEvent } from "@/types/push";
import { createStreamUpdateScheduler, type StreamUpdateScheduler } from "../streamUpdateScheduler";

interface Delivery {
  sessionId: string;
  owner: string | null;
  applied: number;
  queued: number;
  batch: StreamUpdateScheduler<PushEvent>;
}

/** Only a batch committed to a view advances the replay cursor. The pending
 * high-water mark deduplicates overlap while the render timer is outstanding. */
export function createRunEventQueue(apply: (
  sessionId: string, runId: string, owner: string | null, events: PushEvent[],
) => boolean) {
  // Run IDs are unique within a Bridge. Validate the session on every lookup.
  const deliveries = new Map<string, Delivery>();
  function remove(runId: string) {
    deliveries.get(runId)?.batch.dispose();
    deliveries.delete(runId);
  }
  function get(sessionId: string, runId: string, owner: string | null) {
    const current = deliveries.get(runId);
    return current?.sessionId === sessionId && current.owner === owner ? current : undefined;
  }
  function ensure(sessionId: string, runId: string, owner: string | null) {
    if (deliveries.has(runId)) return get(sessionId, runId, owner);
    const batch = createStreamUpdateScheduler<PushEvent>((items) => {
      const current = get(sessionId, runId, owner);
      if (!current || current.batch !== batch) return;
      const through = current.queued;
      if (apply(sessionId, runId, owner, items)) current.applied = through;
      else if (deliveries.get(runId) === current) remove(runId);
    });
    const delivery = { sessionId, owner, applied: 0, queued: 0, batch };
    deliveries.set(runId, delivery);
    return delivery;
  }
  return {
    applied(sessionId: string, runId: string, owner: string) {
      return get(sessionId, runId, owner)?.applied ?? 0;
    },
    queued(sessionId: string, runId: string, owner: string) {
      return get(sessionId, runId, owner)?.queued ?? 0;
    },
    enqueue(sessionId: string, runId: string, owner: string | null, events: PushEvent[], seq = 0) {
      const delivery = ensure(sessionId, runId, owner);
      if (!delivery) return;
      if (seq > 0 && seq <= delivery.queued) return;
      if (seq > 0) delivery.queued = seq;
      for (const event of events) delivery.batch.enqueue(event);
    },
    finish(sessionId: string, runId: string) {
      const current = deliveries.get(runId);
      if (current?.sessionId !== sessionId) return;
      current.batch.flush();
      remove(runId);
    },
    recovered(sessionId: string, runId: string, owner: string, through: number) {
      const delivery = ensure(sessionId, runId, owner);
      if (!delivery) return;
      delivery.applied = Math.max(through, delivery.applied);
      delivery.queued = Math.max(through, delivery.queued);
    },
    discard(runId: string) { remove(runId); },
    clear() {
      for (const delivery of deliveries.values()) delivery.batch.dispose();
      deliveries.clear();
    },
  };
}
