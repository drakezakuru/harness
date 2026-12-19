/**
 * S134-21: connection recovery phases.
 *
 * A lost local-engine connection is not reported instantly: a short grace period
 * absorbs restarts that finish fast. After the grace period the UI says it is
 * reconnecting, and only after a longer window it admits "still reconnecting"
 * and offers Retry. The cycle itself keeps running; this never stops a run.
 */
export type ConnectionPhase = "online" | "grace" | "reconnecting" | "still_reconnecting";

export const CONNECTION_GRACE_MS = 4_000;
export const CONNECTION_STILL_MS = 15_000;
export const RECONNECT_BASE_MS = 1_000;
export const RECONNECT_MAX_MS = 15_000;

export function connectionPhase(
  unavailable: boolean,
  elapsedMs: number,
  graceMs: number = CONNECTION_GRACE_MS,
  stillMs: number = CONNECTION_STILL_MS,
): ConnectionPhase {
  if (!unavailable) return "online";
  if (!Number.isFinite(elapsedMs) || elapsedMs < graceMs) return "grace";
  return elapsedMs < stillMs ? "reconnecting" : "still_reconnecting";
}

/** Bounded exponential backoff delay for retrying `cycle.status` after a disconnect (W049-05). */
export function reconnectBackoffMs(
  attempt: number,
  baseMs: number = RECONNECT_BASE_MS,
  maxMs: number = RECONNECT_MAX_MS,
): number {
  const safeAttempt = Number.isFinite(attempt) && attempt > 0 ? Math.min(Math.floor(attempt), 16) : 0;
  return Math.min(maxMs, baseMs * (2 ** safeAttempt));
}

/**
 * Tracks the highest seen `seq` per cycle so reconnected/replayed envelopes are deduplicated (W049-05).
 * Events without a numeric `seq` always pass through.
 */
export class CycleSeqDeduper {
  private readonly lastByCycle = new Map<string, number>();

  accept(cycle: string, seq: unknown): boolean {
    if (typeof seq !== "number" || !Number.isFinite(seq)) return true;
    const prev = this.lastByCycle.get(cycle);
    if (prev !== undefined && seq <= prev) return false;
    this.lastByCycle.set(cycle, seq);
    return true;
  }

  lastSeq(cycle: string): number | undefined {
    return this.lastByCycle.get(cycle);
  }

  reset(cycle?: string): void {
    if (cycle === undefined) this.lastByCycle.clear();
    else this.lastByCycle.delete(cycle);
  }
}
