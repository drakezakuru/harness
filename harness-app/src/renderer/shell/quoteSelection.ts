/**
 * H08-S07-06: Quote selected assistant response text into the chat composer as a markdown blockquote.
 * Scope: strictly text selection -> markdown blockquote insertion (no Design Mode / DOM inspector).
 */

export function formatMarkdownBlockquote(fragment: string): string {
  const normalized = fragment.replace(/\r\n?/g, "\n").trim();
  if (!normalized) return "";
  return normalized
    .split("\n")
    .map((line) => (line.trim().length > 0 ? `> ${line}` : ">"))
    .join("\n");
}

export function appendQuoteToDraft(currentDraft: string, fragment: string): string {
  const quote = formatMarkdownBlockquote(fragment);
  if (!quote) return currentDraft;
  if (!currentDraft.trim()) return `${quote}\n\n`;
  const trimmedEnd = currentDraft.replace(/\n+$/, "");
  return `${trimmedEnd}\n\n${quote}\n\n`;
}

export function getSelectedTextWithin(container: HTMLElement | null): string {
  if (!container || typeof window === "undefined" || typeof window.getSelection !== "function") {
    return "";
  }
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || selection.rangeCount === 0) return "";
  const range = selection.getRangeAt(0);
  const anchor = selection.anchorNode;
  const focus = selection.focusNode;
  const inside =
    container.contains(range.commonAncestorContainer) ||
    (Boolean(anchor) && container.contains(anchor) && Boolean(focus) && container.contains(focus));
  if (!inside) return "";
  return selection.toString().trim();
}
