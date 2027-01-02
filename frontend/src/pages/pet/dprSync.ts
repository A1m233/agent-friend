import { capturePetRenderSync, getPetRenderRevision } from "@/pet/renderClock/drawable";

// Page lifetime and sequence are business ordering, independent of diagnostics.
let sequence = 0;

export function startDprSync(
  readDpr: () => number,
  send: (
    dpr: number, version: { pageStartedAt: number; sequence: number }, appliedRevision?: number,
  ) => Promise<unknown>,
): () => void {
  let stopped = false;
  const report = () => {
    const dpr = readDpr();
    if (!Number.isFinite(dpr) || dpr <= 0) return;
    const sync = capturePetRenderSync();
    void send(dpr, { pageStartedAt: performance.timeOrigin, sequence: ++sequence }, sync?.appliedRevision)
      .then(state => {
        if (!stopped && sync?.accept(state)) {
          console.info("[pet] reconciled render state", {
            reported: sync.appliedRevision, revision: getPetRenderRevision(),
          });
        }
      })
      .catch(() => { /* The next report retries the current value. */ });
  };
  report();
  // Recover even if a DPR-change report failed or the display observer missed it.
  const timer = setInterval(report, 2000);
  return () => { stopped = true; clearInterval(timer); };
}
