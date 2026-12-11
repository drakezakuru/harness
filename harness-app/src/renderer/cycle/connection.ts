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
