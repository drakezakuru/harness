import type { Observation } from "./shift";

// A bounded sample is never reported as a complete pass. No selectors, code,
// label text or URLs from the goal/document enter the persisted observations.
const MAX_BUTTONS = 128;
const BUTTONS = 'button, [role="button"], summary, input[type="button"], input[type="submit"], input[type="reset"], input[type="image"]';
const HIDDEN = '[hidden], [inert], [aria-hidden="true"], dialog:not([open])';
const unavailable = (): Observation[] => (["language", "labels", "layout"] as const).map(id => ({ id, status: "skip", detail: "studio-unavailable" }));

const styleOf = (el: Element) => el.ownerDocument.defaultView!.getComputedStyle(el);
const visibleHere = (style: CSSStyleDeclaration) => style.visibility !== "hidden" && style.visibility !== "collapse";
function excluded(el: Element, style: CSSStyleDeclaration): boolean {
  return el.matches(HIDDEN) || style.display === "none" || style.contentVisibility === "hidden" || style.opacity === "0";
}

function rendered(el: Element, checkOwnVisibility = true): boolean {
  for (let current: Element | null = el; current; current = current.parentElement) {
    const style = styleOf(current);
    // CSS visibility is inherited, but a descendant can explicitly restore it.
    if (excluded(current, style) || (current === el && checkOwnVisibility && !visibleHere(style))) return false;
    // In a closed disclosure only the first direct summary is interactive.
    const parent: Element | null = current.parentElement;
    if (parent?.matches("details:not([open])") && parent.querySelector(":scope > summary") !== current) return false;
  }
  return true;
}

// A modal has a different set of controls. Never use it to resolve a shell
// failure; document language and horizontal span remain measurable.
function modalActive(doc: Document): boolean {
  return Array.from(doc.querySelectorAll('dialog:modal, dialog[open][aria-modal="true"], [role="dialog"][aria-modal="true"], [role="alertdialog"][aria-modal="true"]'))
    .some(el => rendered(el));
}

// Name-presence heuristic, not an accessibility-tree audit. Count names, never
// return them. In particular, hidden/decorative descendants cannot name icons.
function contentNames(el: Element, includeHidden = false): boolean {
  const style = styleOf(el);
  if (el.matches("script, style, template, iframe") || (!includeHidden && excluded(el, style))) return false;
  const visible = includeHidden || visibleHere(style);
  if (visible && (el.getAttribute("aria-label")?.trim() || (el.localName === "img" && el.getAttribute("alt")?.trim()))) return true;
  for (const child of el.childNodes) {
    if (visible && child.nodeType === 3 && /\S/u.test(child.nodeValue ?? "")) return true;
    if (child.nodeType === 1 && contentNames(child as Element, includeHidden)) return true;
  }
  return false;
}

function hasButtonName(el: Element, surface: Element): boolean {
  const refs = el.getAttribute("aria-labelledby")?.trim().split(/\s+/);
  if (refs?.length) {
    const targets = refs.map(id => el.ownerDocument.getElementById(id)).filter(target => target && surface.contains(target));
    // A directly referenced hidden label is a legitimate name source.
    if (targets.length) return targets.some(target => target && contentNames(target, !rendered(target)));
  }
  if (el.localName === "button" || el.localName === "input") {
    const control = el as HTMLButtonElement | HTMLInputElement;
    if (control.labels && Array.from(control.labels).some(label => surface.contains(label) && contentNames(label, !rendered(label)))) return true;
  }
  if (el.localName === "input") {
    const input = el as HTMLInputElement;
    if (input.type === "image" && input.alt.trim()) return true;
    if ((input.type === "submit" || input.type === "reset") && !input.hasAttribute("value")) return true; // UA-supplied default.
    if (input.type !== "image" && input.value.trim()) return true;
  }
  return contentNames(el) || !!el.getAttribute("title")?.trim();
}

function labelCheck(surface: Element): Observation {
  // Unlike querySelectorAll, the walk stops before materializing an unbounded
  // button list. Never enter previews/templates or closed/hidden subtrees.
  const { NodeFilter } = surface.ownerDocument.defaultView!;
  const walker = surface.ownerDocument.createTreeWalker(surface, NodeFilter.SHOW_ELEMENT, { acceptNode(node) {
    const el = node as Element;
    if (el.matches(`iframe, template, script, style, ${HIDDEN}`)) return NodeFilter.FILTER_REJECT;
    return el.matches(BUTTONS) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
  } });
  let seen = 0, named = 0, candidates = 0, limited = false;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (candidates++ >= MAX_BUTTONS) { limited = true; break; }
    const el = node as Element;
    if (el.matches(":disabled") || el.closest('[aria-disabled="true"]') || !rendered(el)) continue;
    const box = el.getBoundingClientRect();
    if (!(box.width > 0 && box.height > 0)) continue; // No rendered box; jsdom alone cannot prove visibility.
    seen++;
    if (hasButtonName(el, surface)) named++;
  }
  if (!seen && !limited) return { id: "labels", status: "skip", detail: "no-buttons" };
  return { id: "labels", status: named < seen ? "fail" : limited ? "skip" : "pass", detail: `named:${named}/${seen}${limited ? ":limited" : ""}` };
}

export function collectChecks(doc: Document): Observation[] {
  if (!doc.defaultView || doc.visibilityState === "hidden") return unavailable();
  const surface = Array.from(doc.querySelectorAll(".studio-shell")).find(el => rendered(el, false));
  if (!surface) return unavailable();
  const lang = doc.documentElement.lang.toLowerCase();
  const supported = lang === "en" || lang === "ru";
  const scroller = doc.scrollingElement ?? doc.documentElement;
  const viewport = doc.documentElement.clientWidth, width = scroller.scrollWidth;
  const measured = [viewport, width].every(n => Number.isSafeInteger(n) && n > 0 && n <= 0x7fffffff);
  return [
    { id: "language", status: supported ? "pass" : "fail", detail: supported ? lang : lang ? "unsupported" : "missing" },
    modalActive(doc) ? { id: "labels", status: "skip", detail: "modal-active" } : labelCheck(surface),
    measured ? { id: "layout", status: width > viewport ? "fail" : "pass", detail: `width:${width}/${viewport}` }
      : { id: "layout", status: "skip", detail: "unmeasured" },
  ];
}
