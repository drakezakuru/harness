// Diff viewer shared by Preview (what leaves the PC) and Download (what the agents changed). Conflicts are visible
// and never applied blindly: the owner picks the paths explicitly before apply() crosses the guarded IPC boundary.
import { useState } from "react";
import { useWorkspace, type DiffEntry } from "../workspace";

const STATUS: Record<string, string> = { conflict: "конфликт", modified: "изменён", added: "добавлен", deleted: "удалён", same: "без изменений" };

export function DiffViewer({ title }: { title: string }) {
  const { diff, stagingId, apply, refreshDiff, loading } = useWorkspace();
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const rows = diff.filter((entry) => typeof entry.path === "string");
  const toggle = (path: string) => setSelected((prev) => {
    const next = new Set(prev);
    if (next.has(path)) next.delete(path); else next.add(path);
    return next;
  });
  const applyable = rows.filter((row) => row.status !== "conflict").map((row) => String(row.path));

  return (
    <section className="diff-viewer" aria-label={title}>
      <header className="panel-head">
        <h2>{title}</h2>
        <span className="muted">{rows.length} файлов{stagingId ? ` · ${stagingId}` : ""}</span>
      </header>
      {rows.length === 0 && <p className="muted">Нет изменений. Выберите папку и нажмите «Preview».</p>}
      <ul className="diff-list">
        {rows.map((entry: DiffEntry) => {
          const path = String(entry.path);
          const conflict = entry.status === "conflict";
          return (
            <li key={path} className={`diff-entry ${conflict ? "conflict" : ""}`}>
              <label>
                <input type="checkbox" checked={selected.has(path)} onChange={() => toggle(path)} aria-label={`выбрать ${path}`} />
                <span className="diff-path">{path}</span>
                <span className="status">{STATUS[entry.status ?? ""] ?? (entry.status ?? "сверено")}</span>
              </label>
              {typeof entry.unified_diff === "string" && entry.unified_diff && <pre>{entry.unified_diff}</pre>}
            </li>
          );
        })}
      </ul>
      <div className="panel-actions">
        <button type="button" disabled={loading || applyable.length === 0}
          onClick={() => void apply([...selected].filter((p) => applyable.includes(p)))}>
          Применить выбранные
        </button>
        <button type="button" disabled={loading || !stagingId} onClick={() => stagingId && void refreshDiff(stagingId)}>Обновить diff</button>
      </div>
    </section>
  );
}
