import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ArrowUpRight, PanelsTopLeft } from "lucide-react";
import type { useStudio } from "../studio";
import { useI18n } from "../i18n";
import { CARD_IFRAME_SANDBOX, verifyHumanGesture } from "./cardGesture";

type Reply = NonNullable<NonNullable<ReturnType<typeof useStudio>["thread"]>["messages"][number]["card"]>;
const tags = new Set("p div span strong b em i ul ol li code pre blockquote br hr h1 h2 h3 h4 table thead tbody tr th td del".split(" "));
const drop = new Set("script style link meta base img svg math iframe frame object embed video audio source template form input button select textarea canvas noscript".split(" "));
const escapeText = (s: string) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

function passiveMarkup(raw: string, t: ReturnType<typeof useI18n>["t"]): string {
  if (raw.length > 64000) return `<p>${t("Preview omitted: card exceeds the local display limit.", "Карточка слишком большая для локального предпросмотра.")}</p>`;
  // Template contents are inert. Serialize only text and a closed set of passive tags;
  // no source node, attribute, resource URL, SVG namespace or style enters the frame.
  const template = document.createElement("template");
  template.innerHTML = raw;
  function serialize(node: Node, depth: number): string {
    if (node.nodeType === Node.TEXT_NODE) return escapeText(node.textContent ?? "");
    if (node.nodeType !== Node.ELEMENT_NODE) return "";
    const el = node as Element, tag = el.localName;
    if (drop.has(tag) || el.namespaceURI !== "http://www.w3.org/1999/xhtml") return "";
    if (depth > 64) return t("[Nested content omitted]", "[Вложенное содержимое скрыто]");
    const children = Array.from(el.childNodes, child => serialize(child, depth + 1)).join("");
    if (!tags.has(tag)) return children;
    return tag === "br" || tag === "hr" ? `<${tag}>` : `<${tag}>${children}</${tag}>`;
  }
  return Array.from(template.content.childNodes, node => serialize(node, 0)).join("");
}
const colorTokens = ["--fg-primary", "--fg-muted", "--bg-card", "--border", "--brand", "--success", "--warning", "--destructive"] as const;
function frameDocument(body: string, colors: string, language: "en" | "ru", interactive = false) {
  const csp = interactive
    ? "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
    : "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'";
  const script = interactive
    ? "<script>document.addEventListener('click',function(e){if(!e||e.isTrusted!==true)return;var ua=typeof navigator!=='undefined'?navigator.userActivation:null;if(ua&&ua.isActive===false)return;var b=e.target&&e.target.closest&&e.target.closest('button[data-action-id]');if(b){parent.postMessage({type:'sqwidix.card.action',id:b.getAttribute('data-action-id'),payload:b.getAttribute('data-action-payload')||'',isTrusted:true,userGesture:true},'*');}});</script>"
    : "";
  return `<!doctype html><html lang="${language}"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${csp}"><style>
:root{${colors}background-color:var(--bg-card,Canvas);color:var(--fg-primary,CanvasText)}*{box-sizing:border-box}body{margin:0;padding:2px 6px 6px 0;background-color:var(--bg-card,Canvas);color:inherit;font:14px/1.55 system-ui,sans-serif;overflow-wrap:anywhere}body>:first-child{margin-top:0}body>:last-child{margin-bottom:0}h1,h2,h3,h4{font-size:1.02em;margin:.65em 0}p,ul,ol,blockquote,pre,table{margin:.45em 0}blockquote,table,td,th,hr{border:1px solid var(--border,GrayText)}blockquote,td,th,pre{padding:4px 8px}pre{overflow:auto}table{border-collapse:collapse}code{font-family:ui-monospace,monospace}</style></head><body>${body}${script}</body></html>`;
}
export function LocalReplyCard({ card, summary, theme, onAction }: { card: Reply; summary: string; theme: string; onAction: (s: string) => void }) {
  const { language, t } = useI18n();
  const root = useRef<HTMLElement>(null), frameRef = useRef<HTMLIFrameElement>(null), [colors, setColors] = useState("");
  const interactive = Boolean(card.interactive);
  const requireGesture = Boolean(card.requireHumanGesture);
  const body = useMemo(() => passiveMarkup(card.html, t), [card.html, t]);
  useEffect(() => {
    if (!interactive) return;
    const onMessage = (ev: MessageEvent) => {
      const data = ev.data as { type?: string; payload?: string; isTrusted?: boolean; userGesture?: boolean } | null;
      if (!data || (data.type !== "sqwidix.card.action" && data.type !== "harness.card.action")) return;
      if (data.isTrusted !== true || data.userGesture !== true) return;
      const frameWin = frameRef.current?.contentWindow;
      if (frameWin && ev.source && ev.source !== frameWin) return;
      const payload = String(data.payload ?? "").trim();
      if (payload && payload.length <= 20000) onAction(payload);
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [interactive, onAction]);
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
    {body && <iframe ref={frameRef} title={card.title} sandbox={interactive ? CARD_IFRAME_SANDBOX : ""} referrerPolicy="no-referrer" srcDoc={frameDocument(body, colors, language, interactive)} />}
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
