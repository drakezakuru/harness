const tags = new Set("p div span strong b em i ul ol li code pre blockquote br hr h1 h2 h3 h4 table thead tbody tr th td del".split(" "));
const drop = new Set("script style link meta base img svg math iframe frame object embed video audio source template form input button select textarea canvas noscript".split(" "));
const escapeText = (s: string) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

export function sanitizeCardHtml(raw: string, interactive = false): string {
  if (raw.length > 64000) return "";
  // Template contents are inert. Serialize only text and a closed set of passive tags;
  // no source node, attribute, resource URL, SVG namespace or style enters the frame.
  const template = document.createElement("template");
  template.innerHTML = raw;
  function serialize(node: Node, depth: number): string {
    if (node.nodeType === Node.TEXT_NODE) return escapeText(node.textContent ?? "");
    if (node.nodeType !== Node.ELEMENT_NODE) return "";
    const el = node as Element, tag = el.localName;
    if (depth > 64) return "";
    if (interactive && tag === "button" && el.namespaceURI === "http://www.w3.org/1999/xhtml") {
      const id = el.getAttribute("data-action-id");
      if (id && /^[a-zA-Z0-9_.:-]{1,128}$/.test(id)) return `<button type="button" data-action-id="${id}">${escapeText(el.textContent ?? "")}</button>`;
    }
    if (drop.has(tag) || el.namespaceURI !== "http://www.w3.org/1999/xhtml") return "";
    const children = Array.from(el.childNodes, child => serialize(child, depth + 1)).join("");
    if (!tags.has(tag)) return children;
    return tag === "br" || tag === "hr" ? `<${tag}>` : `<${tag}>${children}</${tag}>`;
  }
  return Array.from(template.content.childNodes, node => serialize(node, 0)).join("");
}
