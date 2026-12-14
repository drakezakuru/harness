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
  requireHumanGesture,
}: {
  card: InteractiveCardData;
  onAction: (payload: string, action: CardActionItem) => void;
  requireHumanGesture?: boolean;
}) {
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const enforceGesture = Boolean(requireHumanGesture ?? card.requireHumanGesture);
  const safeHtml = useMemo(() => (card.html ? sanitizeCardHtml(card.html) : ""), [card.html]);
  const srcDoc = useMemo(() => {
    if (!safeHtml) return "";
    return [
      "<!doctype html><html><head><meta charset='utf-8'>",
      "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none';\">",
      "<style>body{margin:0;padding:10px;font-family:system-ui,sans-serif;font-size:12px;color:#e7ecf5;background:#121a2a;}",
      ".kpi-grid{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0;}.kpi{border:1px solid #33415f;border-radius:6px;padding:4px 8px;}",
      ".kpi-k{color:#8996b3;margin-right:6px;}button{background:#203256;color:#e7ecf5;border:1px solid #5b8cff;border-radius:6px;padding:4px 8px;cursor:pointer;margin-right:6px;}</style>",
      "</head><body>",
      safeHtml,
      "<script>document.addEventListener('click',function(e){if(!e||e.isTrusted!==true)return;",
      "var ua=typeof navigator!=='undefined'?navigator.userActivation:null;if(ua&&ua.isActive===false)return;",
      "var b=e.target&&e.target.closest&&e.target.closest('button[data-action-id]');",
      "if(b){parent.postMessage({type:'harness.card.action',id:b.getAttribute('data-action-id'),payload:b.getAttribute('data-payload')||b.getAttribute('data-action-payload')||'',isTrusted:true,userGesture:true},'*');}});</script>",
      "</body></html>",
    ].join("");
  }, [safeHtml]);

  useEffect(() => {
    const handler = (ev: MessageEvent) => {
      const data = ev.data as {
        type?: string;
        id?: string;
        payload?: string;
        isTrusted?: boolean;
        userGesture?: boolean;
      } | null;
      if (!data || (data.type !== "harness.card.action" && data.type !== "sqwidix.card.action")) return;
      if (data.isTrusted !== true || data.userGesture !== true) return;
      const frameWin = iframeRef.current?.contentWindow;
      if (frameWin && ev.source && ev.source !== frameWin) return;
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
