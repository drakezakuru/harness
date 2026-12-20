export type AttentionState = "permission_ask" | "blocked_host" | "hung" | "done" | "crash_recovery";

const NOTIFY_STATES = new Set<AttentionState>([
  "permission_ask",
  "blocked_host",
  "hung",
  "done",
  "crash_recovery",
]);

export function shouldNotifyTransition(prev: string | null, next: string): next is AttentionState {
  if (prev === next) return false;
  return NOTIFY_STATES.has(next as AttentionState);
}

export function notifyAttention(
  state: AttentionState,
  detail: string,
  onFocus?: () => void,
): boolean {
  if (typeof Notification === "undefined" || Notification.permission !== "granted") {
    return false;
  }
  const titles: Record<AttentionState, string> = {
    permission_ask: "Sqwidix — Approval needed",
    blocked_host: "Sqwidix — Outbound host blocked",
    hung: "Sqwidix — Worker appears hung",
    done: "Sqwidix — Cycle completed",
    crash_recovery: "Sqwidix — Recovered after crash",
  };
  const n = new Notification(titles[state], { body: detail.slice(0, 200) });
  if (onFocus) {
    n.onclick = () => {
      window.focus();
      onFocus();
    };
  }
  return true;
}
