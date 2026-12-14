import type { StudioMessage } from "../studio/types";

export type CheckpointStatus = "edits" | "readonly" | "active" | "rolledback";

export interface Checkpoint {
  /** Index of the first message of the step in the thread. */
  start: number;
  /** Index of the last message of the step (inclusive). */
  end: number;
  messageId: string;
  title: string;
  status: CheckpointStatus;
}

const EDIT_RE = /\b(edit|edited|write|wrote|patch|patched|apply|applied|create|created|delete|deleted|rename|renamed|replace)\b/i;

/** Group messages into steps (one per user message) and classify each. */
export function buildCheckpoints(
  messages: readonly StudioMessage[],
  opts: { running?: boolean; rolledBackAfterId?: string | null } = {},
): Checkpoint[] {
  const starts: number[] = [];
  messages.forEach((m, i) => { if (m.role === "user") starts.push(i); });
  if (starts.length === 0 && messages.length > 0) starts.push(0);
  const rolledIdx = opts.rolledBackAfterId ? messages.findIndex(m => m.id === opts.rolledBackAfterId) : -1;
  return starts.map((start, n) => {
    const end = (starts[n + 1] ?? messages.length) - 1;
    const slice = messages.slice(start, end + 1);
    let status: CheckpointStatus = slice.some(m => m.role === "tool" && EDIT_RE.test(m.text)) ? "edits" : "readonly";
    if (opts.running && n === starts.length - 1) status = "active";
    if (rolledIdx >= 0 && start > rolledIdx) status = "rolledback";
    const first = messages[start]!;
    return { start, end, messageId: first.id, title: first.text.replace(/\s+/g, " ").trim().slice(0, 80), status };
  });
}
