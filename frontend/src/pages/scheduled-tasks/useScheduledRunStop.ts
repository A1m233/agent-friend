import { useEffect, useRef, useState } from "react";
import { runsApi } from "@/services/api/runs";
import { isRunFinalizing } from "@/stores/runCancellation";

/** Both scheduled views may still show the old row while the receipt catches up. */
export function useScheduledRunStop(rows: readonly { run_id: string | null; state?: string }[]) {
  const [stopping, setStopping] = useState<ReadonlySet<string>>(() => new Set());
  const sending = useRef(new Set<string>());

  useEffect(() => {
    setStopping((current) => {
      if (!current.size) return current;
      const active = new Set(rows.filter((row) => row.state !== "terminal").map((row) => row.run_id));
      const retained = new Set([...current].filter((id) => active.has(id)));
      return retained.size === current.size ? current : retained;
    });
  }, [rows]);

  async function request(sessionId: string, runId: string) {
    if (sending.current.has(runId) || stopping.has(runId)) return;
    sending.current.add(runId);
    setStopping((current) => new Set(current).add(runId));
    try {
      const response = await runsApi.cancel(sessionId, runId);
      return response.result;
    } catch (error) {
      if (isRunFinalizing(error)) return "finalizing";
      setStopping((current) => {
        const next = new Set(current);
        next.delete(runId);
        return next;
      });
      throw error;
    } finally {
      sending.current.delete(runId);
    }
  }

  return { stopping, request };
}
