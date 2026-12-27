// Window-local. The host only learns whether this window is ready to restart.
const blockers = new Set<symbol>();
let reservation: { expires: number; veto(): void } | undefined;

export function beginUpdateBlocker(): () => void {
  const token = Symbol();
  blockers.add(token);
  reservation?.veto();
  return () => { blockers.delete(token); };
}

export function hasUpdateBlocker(): boolean {
  return blockers.size > 0;
}

export async function blockUpdateDuring<T>(operation: () => Promise<T>): Promise<T> {
  const done = beginUpdateBlocker();
  try {
    return await operation();
  } finally {
    done();
  }
}

export function reserveSubmissions(expires: number, veto: () => void): () => void {
  const current = { expires, veto };
  reservation = current;
  return () => {
    if (reservation === current) reservation = undefined;
  };
}

export function submissionsPaused(): boolean {
  if (!reservation || performance.now() >= reservation.expires) return false;
  reservation.veto();
  return true;
}
