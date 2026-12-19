// Read-only patch of a decision card (mock-up `approve`): the lines the engine is about to write,
// shown with the diff tones of the theme. No drafts, no comments — the owner only allows or denies.
import { useMemo } from "react";
import type { CycleFileChange } from "../cycle/types";

const HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/;
type Row = { kind: "meta" | "hunk" | "add" | "del" | "context"; text: string; number?: number };

/** Lines of a unified diff with the new-file line number of added and context lines. */
export function patchRows(patch: string): Row[] {
  const lines = patch.split(/\r?\n/);
  if (lines.at(-1) === "") lines.pop();
  let next = 0, left = 0;
  return lines.map((text): Row => {
    const header = HUNK.exec(text);
    if (header) {
      next = Number(header[3]); left = Number(header[4] ?? 1);
      return { kind: "hunk", text };
    }
    if (text.startsWith("+") && left > 0) { left--; return { kind: "add", text: text.slice(1), number: next++ }; }
    if (text.startsWith("-") && left > 0) { left--; return { kind: "del", text: text.slice(1) }; }
    if (text.startsWith(" ") && left > 0) { left--; return { kind: "context", text: text.slice(1), number: next++ }; }
    if (!text.startsWith("\\")) left = 0;
    return { kind: "meta", text };
  });
}

/** First patch of the files a permission request touches; null when the engine reported only counts. */
export default function DecisionDiff({ changes }: { changes: readonly CycleFileChange[] }) {
  const rows = useMemo(() => {
    const withPatch = changes.find(file => file.unified_diff);
    return withPatch ? patchRows(withPatch.unified_diff!) : null;
  }, [changes]);
  const file = changes.find(item => item.unified_diff) ?? changes[0];
  if (!file) return null;
  return <div className="hc-diff" aria-label="diff">
    <div className="hc-diff-head"><b>{file.path}</b>{rows ? <span className="mono">+{file.added} −{file.removed}</span> : null}</div>
    {rows
      ? <pre className="hc-diff-body" tabIndex={0}>{rows.map((row, i) => <div key={i} className={`hc-diff-line ${row.kind}`}>
          <span className="hc-diff-n">{row.number ?? ""}</span><span className="hc-diff-sign">{row.kind === "add" ? "+" : row.kind === "del" ? "−" : ""}</span>
          <span className="hc-diff-text">{row.text || " "}</span>
        </div>)}</pre>
      : <p className="hc-diff-empty">The engine reported the change without line details.</p>}
  </div>;
}
