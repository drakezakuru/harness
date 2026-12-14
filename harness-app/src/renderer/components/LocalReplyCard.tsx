import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { ArrowUpRight, PanelsTopLeft } from "lucide-react";
import type { useStudio } from "../studio";
import { useI18n } from "../i18n";
import { verifyHumanGesture } from "./cardGesture";

import { sanitizeCardHtml } from "./cardHtml";

type Reply = NonNullable<NonNullable<ReturnType<typeof useStudio>["thread"]>["messages"][number]["card"]>;
const colorTokens = ["--fg-primary", "--fg-muted", "--bg-card", "--border", "--brand", "--success", "--warning", "--destructive"] as const;
function frameDocument(body: string, colors: string, language: "en" | "ru") {
  const csp = "default-src 'none'; style-src 'unsafe-inline'; script-src 'none'; base-uri 'none'; form-action 'none'";
  return `<!doctype html><html lang="${language}"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${csp}"><style>
:root{${colors}background-color:var(--bg-card,Canvas);color:var(--fg-primary,CanvasText)}*{box-sizing:border-box}body{margin:0;padding:2px 6px 6px 0;background-color:var(--bg-card,Canvas);color:inherit;font:14px/1.55 system-ui,sans-serif;overflow-wrap:anywhere}body>:first-child{margin-top:0}body>:last-child{margin-bottom:0}h1,h2,h3,h4{font-size:1.02em;margin:.65em 0}p,ul,ol,blockquote,pre,table{margin:.45em 0}blockquote,table,td,th,hr{border:1px solid var(--border,GrayText)}blockquote,td,th,pre{padding:4px 8px}pre{overflow:auto}table{border-collapse:collapse}code{font-family:ui-monospace,monospace}</style></head><body>${body}</body></html>`;
}
export function LocalReplyCard({ card, summary, theme, onAction }: { card: Reply; summary: string; theme: string; onAction: (s: string) => void }) {
  const { language, t } = useI18n();
  const root = useRef<HTMLElement>(null), [colors, setColors] = useState("");
  const requireGesture = Boolean(card.requireHumanGesture);
  const body = useMemo(() => card.html.length > 64000
    ? `<p>${t("Preview omitted: card exceeds the local display limit.", "Карточка слишком большая для локального предпросмотра.")}</p>`
    : sanitizeCardHtml(card.html), [card.html, t]);
  useLayoutEffect(() => {
    if (!root.current) return;
    const cardRoot = root.current;
    const sync = () => {
      const style = getComputedStyle(cardRoot);
      const palette = colorTokens.flatMap(name => {
        const value = style.getPropertyValue(name).trim();
        // A single CSS color literal only; never interpolate arbitrary CSS into srcdoc.
        return /^(?:#[a-f\d]{3,8}|(?:rgba?|hsla?)\([\d\s.,%/+\-]+\))$/i.test(value) ? [`${name}:${value};`] : [];
      });
      setColors(palette.join(""));
    };
    sync();
    // System is a preference, not a resolved palette; the shell updates data-theme
    // independently when the OS changes appearance.
    const observer = new MutationObserver(sync);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => observer.disconnect();
  }, [theme]);
  return <article ref={root} className="hc-reply" aria-label={t(`Card: ${card.title}`, `Карточка: ${card.title}`)}>
    <div className="hc-reply-title"><PanelsTopLeft size={16} aria-hidden="true" /><strong>{card.title}</strong><span>{t("Local card", "Локальная карточка")}</span></div>
    {summary && <p className="hc-reply-summary">{summary}</p>}
    {body && <iframe title={card.title} sandbox="" referrerPolicy="no-referrer" srcDoc={frameDocument(body, colors, language)} />}
    {!!card.actions?.length && <div className="hc-reply-actions">{card.actions.map((action, i) =>
      <button type="button" disabled={!action.payload.trim() || action.payload.trim().length > 20000} key={`${i}:${action.label}`}
        data-requires-human-gesture={requireGesture || action.requiresHumanGesture ? "true" : undefined}
        onClick={e => {
          if ((requireGesture || action.requiresHumanGesture) && !verifyHumanGesture(e.nativeEvent)) return;
          onAction(action.payload);
        }}>{action.label}<ArrowUpRight size={13} aria-hidden="true" /></button>
    )}</div>}
  </article>;
}
export default LocalReplyCard;
