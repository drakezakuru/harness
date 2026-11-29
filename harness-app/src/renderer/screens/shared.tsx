// Small reusable pieces for the IDE screens: async resources, row tables and action buttons.
// Data always comes from a typed API client; the table never constructs a request itself.
import { useEffect, useRef, useState, type DependencyList, type ReactNode } from "react";

export function useResource<T>(load: () => Promise<T>, deps: DependencyList) {
  const [nonce, setNonce] = useState(0);
  const [state, setState] = useState<{ data: T | null; error: string | null; loading: boolean }>({ data: null, error: null, loading: true });
  const loadRef = useRef(load);
  loadRef.current = load;
  useEffect(() => {
    let live = true;
    setState((prev) => ({ ...prev, loading: true, error: null }));
    loadRef.current().then((data) => { if (live) setState({ data, error: null, loading: false }); })
      .catch((err) => { if (live) setState({ data: null, error: err instanceof Error ? err.message : String(err), loading: false }); });
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, nonce]);
  return { ...state, reload: () => setNonce((n) => n + 1) };
}

export function Panel({ title, children, actions }: { title: string; children: ReactNode; actions?: ReactNode }) {
  return (
    <section className="panel" aria-label={title}>
      <header className="panel-head"><h2>{title}</h2>{actions}</header>
      {children}
    </section>
  );
}

export function Rows({ rows, empty = "Нет данных" }: { rows: Array<Record<string, unknown>>; empty?: string }) {
  if (rows.length === 0) return <p className="muted">{empty}</p>;
  const keys = [...new Set(rows.flatMap((row) => Object.keys(row)))].slice(0, 6);
  return (
    <div className="table-wrap">
      <table>
        <thead><tr>{keys.map((key) => <th key={key}>{key}</th>)}</tr></thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}>{keys.map((key) => <td key={key}>{format(row[key])}</td>)}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function format(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function toRows(value: unknown): Array<Record<string, unknown>> {
  if (Array.isArray(value)) return value.filter((row) => row && typeof row === "object") as Array<Record<string, unknown>>;
  if (value && typeof value === "object") {
    const obj = value as Record<string, unknown>;
    for (const key of ["items", "tasks", "rows", "findings", "actions", "agents", "scopes", "nodes"]) {
      if (Array.isArray(obj[key])) return obj[key] as Array<Record<string, unknown>>;
    }
    return [obj];
  }
  return [];
}
