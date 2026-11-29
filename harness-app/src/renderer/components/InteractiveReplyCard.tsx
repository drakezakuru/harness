import { useEffect, useMemo } from "react";

export interface CardActionItem {
  id: string;
  label: string;
  type?: string;
  payload?: string;
}

export interface InteractiveCardData {
  kind?: string;
  title: string;
  summary: string;
  metrics?: Record<string, string | number>;
  actions?: CardActionItem[];
  html?: string;
}

/** Strict sanitizer: strips scripts, frames, inline event handlers and javascript: URIs. */
export function sanitizeCardHtml(raw: string): string {
  return raw
    .replace(/<script[\s\S]*?>[\s\S]*?<\/script>/gi, "")
    .replace(/<\/?(?:iframe|object|embed|form|base)[^>]*>/gi, "")
    .replace(/\son[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, "")
    .replace(/javascript\s*:/gi, "blocked:");
}

export function InteractiveReplyCard({
  card,
  onAction,
}: {
  card: InteractiveCardData;
  onAction: (payload: string, action: CardActionItem) => void;
}) {
  const safeHtml = useMemo(() => (card.html ? sanitizeCardHtml(card.html) : ""), [card.html]);
  const srcDoc = useMemo(() => {
    if (!safeHtml) return "";
    return [
      "<!doctype html><html><head><meta charset='utf-8'>",
      "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';\">",
      "<style>body{margin:0;padding:10px;font-family:system-ui,sans-serif;font-size:12px;color:#e7ecf5;background:#121a2a;}",
      ".kpi-grid{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0;}.kpi{border:1px solid #33415f;border-radius:6px;padding:4px 8px;}",
      ".kpi-k{color:#8996b3;margin-right:6px;}button{background:#203256;color:#e7ecf5;border:1px solid #5b8cff;border-radius:6px;padding:4px 8px;cursor:pointer;margin-right:6px;}</style>",
      "</head><body>",
      safeHtml,
      "<script>document.addEventListener('click',function(e){var b=e.target&&e.target.closest&&e.target.closest('button[data-action-id]');",
      "if(b){parent.postMessage({type:'harness.card.action',id:b.getAttribute('data-action-id'),payload:b.getAttribute('data-payload')||''},'*');}});</script>",
      "</body></html>",
    ].join("");
  }, [safeHtml]);

  useEffect(() => {
    const handler = (ev: MessageEvent) => {
      const data = ev.data as { type?: string; id?: string; payload?: string } | null;
      if (!data || data.type !== "harness.card.action") return;
      const found = (card.actions ?? []).find((a) => a.id === data.id);
      const payload = String(data.payload ?? found?.payload ?? "");
      if (payload) {
        onAction(payload, found ?? { id: String(data.id ?? "action"), label: "Action", payload });
      }
    };
    window.addEventListener("message", handler);
    return () => window.removeEventListener("message", handler);
  }, [card.actions, onAction]);

  return (
    <article className="reply-card" aria-label={`Карточка: ${card.title}`}>
      <div className="reply-card-head">
        <strong>{card.title}</strong>
        <span className="muted">{card.summary}</span>
      </div>
      {card.metrics && Object.keys(card.metrics).length > 0 && (
        <div className="kpi-grid">
          {Object.entries(card.metrics).map(([k, v]) => (
            <div className="kpi-tile" key={k}>
              <span className="muted">{k}</span>
              <strong>{String(v)}</strong>
            </div>
          ))}
        </div>
      )}
      {srcDoc && (
        <iframe
          className="reply-card-frame"
          title={card.title}
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          srcDoc={srcDoc}
        />
      )}
      {card.actions && card.actions.length > 0 && (
        <div className="row-actions">
          {card.actions.map((act) => (
            <button
              type="button"
              key={act.id}
              onClick={() => onAction(act.payload ?? act.label, act)}
            >
              {act.label}
            </button>
          ))}
        </div>
      )}
    </article>
  );
}
