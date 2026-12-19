// Launch preferences of the composer (W046-06): the access mode and the A20 deadline chip.
// They are window preferences of the shell (not part of the backend settings contract) and persist per device.
import type { CycleBudget } from "../cycle/types";
import { sanitizeBudget, type AccessMode } from "./feedModel";

export const ACCESS_MODE_KEY = "sqwidix:shell_access_mode_v1";
export const DEADLINE_KEY = "sqwidix:shell_deadline_v1";

export function readStoredMode(): AccessMode | null {
  try {
    const raw = window.localStorage.getItem(ACCESS_MODE_KEY);
    return raw === "plan" || raw === "careful" || raw === "smart" || raw === "ultra" ? raw : null;
  } catch {
    return null;
  }
}

export function writeStoredMode(mode: AccessMode): void {
  try {
    window.localStorage.setItem(ACCESS_MODE_KEY, mode);
  } catch {
    // The mode stays usable for this window.
  }
}

export function readStoredBudget(): CycleBudget {
  try {
    return sanitizeBudget(JSON.parse(window.localStorage.getItem(DEADLINE_KEY) ?? "null"));
  } catch {
    return {};
  }
}

export function writeStoredBudget(budget: CycleBudget): void {
  try {
    window.localStorage.setItem(DEADLINE_KEY, JSON.stringify(sanitizeBudget(budget)));
  } catch {
    // The deadline stays usable for this window.
  }
}

/** Number and unit of a custom limit typed in the deadline menu («45», minutes). */
export function parseCustomLimit(value: string, unit: "minutes" | "hours" | "steps"): number | null {
  const n = Number(value.trim().replace(",", "."));
  if (!Number.isInteger(n) || n <= 0) return null;
  return unit === "steps" ? (n <= 10_000 ? n : null) : n * (unit === "hours" ? 3600 : 60) <= 86_400 ? n : null;
}
