import { useEffect, useMemo, useRef } from "react";
import { CARD_IFRAME_SANDBOX, verifyHumanGesture } from "./cardGesture";

export { CARD_IFRAME_SANDBOX, verifyHumanGesture };

export interface CardActionItem {
  id: string;
  label: string;
  type?: string;
  payload?: string;
  requiresHumanGesture?: boolean;
}

export interface InteractiveCardData {
  kind?: string;
  title: string;
  summary: string;
  metrics?: Record<string, string | number>;
  actions?: CardActionItem[];
  html?: string;
  requireHumanGesture?: boolean;
}

export { sanitizeCardHtml } from "./cardHtml";
import { sanitizeCardHtml } from "./cardHtml";

export function InteractiveReplyCard({
  card,
  onAction,
  requireHumanGesture,
}: {
  card: InteractiveCardData;
  onAction: (payload: string, action: CardActionItem) => void;
  requireHumanGesture?: boolean;
}) {
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const enforceGesture = Boolean(requireHumanGesture ?? card.requireHumanGesture);
  const safeHtml = useMemo(() => (card.html ? sanitizeCardHtml(card.html, true) : ""), [card.html]);
  const srcDoc = useMemo(() => {
    if (!safeHtml) return "";
    const nonce = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
    return [
      "<!doctype html><html><head><meta charset='utf-8'>",
      `<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-${nonce}'; base-uri 'none'; form-action 'none';\">`,
      "<style>body{margin:0;padding:10px;font-family:system-ui,sans-serif;font-size:12px;color:#e7ecf5;background:#121a2a;}",
      ".kpi-grid{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0;}.kpi{border:1px solid #33415f;border-radius:6px;padding:4px 8px;}",
      ".kpi-k{color:#8996b3;margin-right:6px;}button{background:#203256;color:#e7ecf5;border:1px solid #5b8cff;border-radius:6px;padding:4px 8px;cursor:pointer;margin-right:6px;}</style>",
      "</head><body>",
      safeHtml,
      `<script nonce="${nonce}">document.addEventListener('click',function(e){if(!e||e.isTrusted!==true)return;`,
      "var ua=typeof navigator!=='undefined'?navigator.userActivation:null;if(ua&&ua.isActive===false)return;",
      "var b=e.target&&e.target.closest&&e.target.closest('button[data-action-id]');",
      "if(b){parent.postMessage({type:'harness.card.action',id:b.getAttribute('data-action-id')},'*');}});</script>",
      "</body></html>",
    ].join("");
  }, [safeHtml]);

  useEffect(() => {
    const handler = (ev: MessageEvent) => {
      const frameWin = iframeRef.current?.contentWindow;
      if (!frameWin || ev.source !== frameWin) return;
      const data = ev.data as { type?: string; id?: string } | null;
      if (!data || data.type !== "harness.card.action") return;
      const found = (card.actions ?? []).find(a => a.id === data.id);
      if (found) onAction(found.payload ?? found.label, found);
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
          ref={iframeRef}
          className="reply-card-frame"
          title={card.title}
          sandbox={CARD_IFRAME_SANDBOX}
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
              data-requires-human-gesture={enforceGesture || act.requiresHumanGesture ? "true" : undefined}
              onClick={(e) => {
                if ((enforceGesture || act.requiresHumanGesture) && !verifyHumanGesture(e.nativeEvent)) return;
                onAction(act.payload ?? act.label, act);
              }}
            >
              {act.label}
            </button>
          ))}
        </div>
      )}
    </article>
  );
}
