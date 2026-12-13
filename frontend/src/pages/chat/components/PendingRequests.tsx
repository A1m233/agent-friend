import { useEffect, useRef, useState } from "react";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { Button } from "@/components/ui";
import { http, friendlyErrorMessage } from "@/services/http";
import { runsApi } from "@/services/api/runs";
import type { PushEnvelope } from "@/types/push";
import { isTauri } from "@/utils/tauri";
import { openScheduledTask } from "@/pages/scheduled-tasks/navigation";

interface Receipt {
  run_id: string;
  status: string;
  input_accepted: boolean;
  input: {
    text: string;
    source?: { kind: string; task_id: string; task_name: string } | null;
    options?: { attachments?: { display_name: string }[] };
  };
}

export function PendingRequests({ sessionId }: { sessionId: string | null }) {
  return sessionId ? <SessionPendingRequests key={sessionId} sessionId={sessionId} /> : null;
}

function SessionPendingRequests({ sessionId }: { sessionId: string }) {
  const [items, setItems] = useState<Receipt[]>([]);
  const [error, setError] = useState("");
  const [cancelling, setCancelling] = useState<ReadonlySet<string>>(() => new Set());
  const pendingCancels = useRef(new Set<string>());
  const controller = useRef<{ refresh(): void; cancelled(id: string): void } | null>(null);
  useEffect(() => {
    let active = true;
    let loading = false;
    let recheck = false;
    let revision = 0;
    let timer: number | undefined;
    let subscribed = false;
    let emptyFilteredView = false;
    const visible = () => document.visibilityState !== "hidden";

    async function load() {
      window.clearTimeout(timer);
      if (!active || !visible()) return;
      if (loading) { recheck = true; return; }
      loading = true;
      recheck = false;
      const started = revision;
      try {
        const result = await http.get<unknown, { requests: Receipt[]; pendingScheduled?: boolean }>(
          `/v1/sessions/${encodeURIComponent(sessionId)}/requests?pendingScheduled=true`,
        );
        if (active && started === revision) {
          // Older Bridges return the ordinary recent-history page for this URL.
          const rows = result.requests.filter((item) => item.input.source?.kind === "scheduled_task"
            && item.status === "queued" && !item.input_accepted);
          emptyFilteredView = result.pendingScheduled === true && rows.length === 0;
          setItems(rows);
        }
      } catch {
        emptyFilteredView = false;
      } finally {
        loading = false;
        if (active && visible()) {
          if (recheck) void load();
          else timer = window.setTimeout(() => void load(), subscribed && emptyFilteredView ? 30_000 : 1_000);
        }
      }
    }
    const refresh = () => { void load(); };
    controller.current = {
      refresh,
      cancelled(id) {
        revision++;
        setItems((rows) => rows.filter((row) => row.run_id !== id));
        refresh();
      },
    };

    const unlisteners: UnlistenFn[] = [];
    if (isTauri()) {
      const events = ["session://run-changed", "session://push-reconnected"];
      // Run admission and state changes publish after the receipt observer. Close the
      // registration gap with a snapshot before adopting the longer idle interval.
      void Promise.all(events.map(async (event) => {
        const stop = await listen<PushEnvelope | null>(event, ({ payload }) => {
          if (event === "session://push-reconnected" || !payload?.session_id || payload.session_id === sessionId) refresh();
        });
        if (active) unlisteners.push(stop);
        else stop();
      })).then(() => {
        if (active) { subscribed = true; refresh(); }
      }).catch(() => { /* A visible chat keeps its one-second fallback. */ });
    }
    document.addEventListener("visibilitychange", refresh);
    refresh();
    return () => {
      active = false;
      controller.current = null;
      unlisteners.forEach((stop) => stop());
      document.removeEventListener("visibilitychange", refresh);
      window.clearTimeout(timer);
    };
  }, [sessionId]);
  async function cancel(id: string) {
    const owner = controller.current;
    if (!owner || pendingCancels.current.has(id)) return;
    pendingCancels.current.add(id);
    setCancelling(new Set(pendingCancels.current));
    setError("");
    try {
      await runsApi.cancel(sessionId, id);
      if (controller.current === owner) owner.cancelled(id);
    } catch (cause) {
      if (controller.current === owner) { setError(friendlyErrorMessage(cause)); owner.refresh(); }
    } finally {
      pendingCancels.current.delete(id);
      if (controller.current === owner) setCancelling(new Set(pendingCancels.current));
    }
  }
  if (!items.length) return null;
  return (
    <section
      aria-label="待发送请求"
      className="pointer-events-auto mx-auto mb-2 max-h-44 w-full max-w-3xl overflow-y-auto rounded-lg border border-border bg-surface p-3 text-sm"
    >
      <h2 className="mb-2 font-medium">待发送 · {items.length}</h2>
      {error && (
        <p role="alert" className="text-danger">
          {error}
        </p>
      )}
      {items.map((item, index) => (
        <div key={item.run_id} className="flex items-center gap-2 py-1">
          <span className="text-muted">{index + 1}.</span>
          <div className="min-w-0 flex-1">
            <p className="truncate">
              {item.input.text ||
                item.input.options?.attachments
                  ?.map((a) => a.display_name)
                  .join("、")}
            </p>
            {item.input.source && (
              <Button
                className="h-auto p-0 text-xs"
                variant="link"
                onClick={() => openScheduledTask(item.input.source!.task_id)}
              >
                {item.input.source.task_name}
              </Button>
            )}
          </div>
          <Button
            variant="ghost"
            size="sm"
            disabled={cancelling.has(item.run_id)}
            onClick={() => void cancel(item.run_id)}
          >
            取消
          </Button>
        </div>
      ))}
    </section>
  );
}
