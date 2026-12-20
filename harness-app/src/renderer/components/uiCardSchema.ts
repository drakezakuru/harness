import { sanitizeCardHtml } from "./cardHtml";

export type UiCardActionType = "prompt" | "open_file" | "command";

export interface UiCardAction {
  id: string;
  label: string;
  type: UiCardActionType;
  payload: string;
}

export interface UiCardPayload {
  kind: "interactive_card";
  title: string;
  summary: string;
  metrics: Record<string, string | number>;
  actions: UiCardAction[];
  html: string;
}

const ACTION_TYPES = new Set<UiCardActionType>(["prompt", "open_file", "command"]);
const ACTION_ID_RE = /^[a-zA-Z0-9_.:-]{1,128}$/;

export function parseUiCardPayload(raw: unknown): UiCardPayload | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const obj = raw as Record<string, unknown>;
  if (obj.kind !== "interactive_card") return null;
  if (typeof obj.title !== "string" || !obj.title.trim() || obj.title.length > 200) return null;
  if (typeof obj.summary !== "string" || obj.summary.length > 4000) return null;

  const metrics: Record<string, string | number> = {};
  if (obj.metrics && typeof obj.metrics === "object" && !Array.isArray(obj.metrics)) {
    for (const [k, v] of Object.entries(obj.metrics as Record<string, unknown>).slice(0, 24)) {
      if (typeof v === "string" || (typeof v === "number" && Number.isFinite(v))) {
        metrics[k.slice(0, 64)] = typeof v === "string" ? v.slice(0, 128) : v;
      }
    }
  }

  const actions: UiCardAction[] = [];
  if (Array.isArray(obj.actions)) {
    for (const item of obj.actions.slice(0, 12)) {
      if (!item || typeof item !== "object" || Array.isArray(item)) return null;
      const a = item as Record<string, unknown>;
      if (typeof a.id !== "string" || !ACTION_ID_RE.test(a.id)) return null;
      if (typeof a.label !== "string" || !a.label.trim() || a.label.length > 80) return null;
      if (typeof a.type !== "string" || !ACTION_TYPES.has(a.type as UiCardActionType)) return null;
      if (typeof a.payload !== "string" || a.payload.length > 500) return null;
      actions.push({ id: a.id, label: a.label, type: a.type as UiCardActionType, payload: a.payload });
    }
  }

  const safeHtml = typeof obj.html === "string" ? sanitizeCardHtml(obj.html, false) : "";
  return {
    kind: "interactive_card",
    title: obj.title.trim(),
    summary: obj.summary,
    metrics,
    actions,
    html: safeHtml,
  };
}
