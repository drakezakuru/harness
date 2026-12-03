import { useEffect, useRef, useState } from "react";
import type { ResourceDraft, Theme } from "./types";

const key = "harness.studio.preferences.v1";
const themes: readonly Theme[] = ["system", "zai-dark", "dark", "light", "zai-light"];
type Preferences = { theme: Theme; fontSize: number; codeFontSize: number; resources: ResourceDraft };
const defaults: Preferences = { theme: "zai-dark", fontSize: 14, codeFontSize: 13,
  resources: { tasksMax: 128, memoryMaxMib: 2048, cpuQuotaPercent: 100 } };
const valid = (n: unknown, min: number, max: number): n is number => typeof n === "number" && Number.isInteger(n) && n >= min && n <= max;
export function validResources(v: ResourceDraft) {
  return !!v && valid(v.tasksMax, 32, 1024) && valid(v.memoryMaxMib, 512, 6144) && valid(v.cpuQuotaPercent, 25, 400);
}
function readPreferences(): Preferences | null {
  try {
    const raw = localStorage.getItem(key);
    if (raw === null) return defaults;
    const v = JSON.parse(raw);
    if (v === null || typeof v !== "object" || Array.isArray(v)) return null;
    return {
      theme: themes.includes(v.theme) ? v.theme : defaults.theme,
      fontSize: valid(v.fontSize, 12, 18) ? v.fontSize : defaults.fontSize,
      codeFontSize: valid(v.codeFontSize, 12, 18) ? v.codeFontSize : defaults.codeFontSize,
      resources: validResources(v.resources) ? v.resources : defaults.resources,
    };
  } catch { return null; }
}
export function usePreferences() {
  const [prefs, set] = useState(() => readPreferences() ?? defaults);
  const unsaved = useRef<Partial<Preferences>>({});
  function change(patch: Partial<Preferences>): boolean {
    // Retry only on an edit; fallback values must never replace fields we couldn't read.
    unsaved.current = { ...unsaved.current, ...patch };
    const stored = readPreferences();
    if (stored === null) {
      set(current => ({ ...current, ...patch }));
      return false;
    }
    const next = { ...stored, ...unsaved.current };
    set(next);
    try { localStorage.setItem(key, JSON.stringify(next)); }
    catch { return false; }
    unsaved.current = {};
    return true;
  }
  useEffect(() => {
    const system = window.matchMedia?.("(prefers-color-scheme: dark)");
    const root = document.documentElement;
    const update = () => {
      root.dataset.theme = prefs.theme === "system" ? (system?.matches ? "zai-dark" : "zai-light") : prefs.theme;
      root.style.setProperty("--ui-font-size", `${prefs.fontSize}px`);
      root.style.setProperty("--code-font-size", `${prefs.codeFontSize}px`);
    };
    update(); system?.addEventListener("change", update);
    return () => system?.removeEventListener("change", update);
  }, [prefs]);
  return { ...prefs,
    setTheme: (theme: Theme) => { if (themes.includes(theme)) change({ theme }); },
    setFontSize: (fontSize: number) => { if (valid(fontSize, 12, 18)) change({ fontSize }); },
    setCodeFontSize: (codeFontSize: number) => { if (valid(codeFontSize, 12, 18)) change({ codeFontSize }); },
    saveResources: (resources: ResourceDraft) => validResources(resources) && change({ resources: { ...resources } }),
  };
}
