import type { TabId } from "../studio/types";

export type CycleTabKind = "cycle-status" | "cycle-plan" | "cycle-diff" | "cycle-rewind";

export function cycleTabId(kind: CycleTabKind, cycleId: string): TabId {
  return `${kind}:${encodeURIComponent(cycleId)}` as TabId;
}

export function cycleAgentTabId(cycleId: string, childId: string): TabId {
  return `cycle-agent:${encodeURIComponent(cycleId)}:${encodeURIComponent(childId)}` as TabId;
}

function decode(value: string): string {
  try { return decodeURIComponent(value); } catch { return value; }
}

export function cycleIdFromTab(tabId: string, kind: CycleTabKind): string | null {
  const prefix = `${kind}:`;
  return tabId.startsWith(prefix) ? decode(tabId.slice(prefix.length)) : null;
}

export function cycleAgentFromTab(tabId: string): { cycleId: string | null; childId: string } | null {
  if (!tabId.startsWith("cycle-agent:")) return null;
  const value = tabId.slice("cycle-agent:".length);
  const separator = value.indexOf(":");
  if (separator < 0) return { cycleId: null, childId: decode(value) };
  return { cycleId: decode(value.slice(0, separator)), childId: decode(value.slice(separator + 1)) };
}
