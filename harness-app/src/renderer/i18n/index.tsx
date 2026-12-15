import { messages, type MessageKey } from "./messages";
import { createContext, useCallback, useContext, useLayoutEffect, useMemo, useState, type ReactNode } from "react";

export type Language = "en" | "ru";
/** A string is verbatim data (user input, paths or CLI output); only our own copy has two forms. */
export type Copy = string | Readonly<Record<Language, string>>;
export const copy = (en: string, ru: string) => ({ en, ru });
export const textFor = (value: Copy, language: Language) => typeof value === "string" ? value : value[language];
export class CopyError extends Error {
  readonly copy: Copy;
  constructor(en: string, ru: string) { super(en); this.copy = copy(en, ru); }
}
export const errorCopy = (error: unknown): Copy => error instanceof CopyError ? error.copy : error instanceof Error ? error.message : String(error);

const storageKey = "harness.studio.language.v1";
const supported = (value: unknown): value is Language => value === "en" || value === "ru";
function initialLanguage(): Language {
  try { const saved = localStorage.getItem(storageKey); if (supported(saved)) return saved; } catch { /* Storage is optional. */ }
  return systemLanguage();
}
/** W045-13: an explicit choice wins; otherwise `ru*` system locales start in Russian, everything else in English. */
export function systemLanguage(locale?: string | null): Language {
  let value = locale;
  if (value === undefined) { try { value = typeof navigator === "undefined" ? null : navigator.language; } catch { value = null; } }
  return typeof value === "string" && /^ru(?:[-_]|$)/i.test(value.trim()) ? "ru" : "en";
}
interface I18n {
  language: Language;
  setLanguage: (language: Language) => void;
  t: (english: string, russian: string) => string;
}
const LanguageContext = createContext<I18n>({language: "en", setLanguage: () => {}, t: english => english});
export function LanguageProvider({children}: {children: ReactNode}) {
  const [language, set] = useState(initialLanguage);
  const setLanguage = useCallback((next: Language) => {
    if (!supported(next)) return;
    set(next);
    try { localStorage.setItem(storageKey, next); } catch { /* Remains usable for the current session. */ }
  }, []);
  useLayoutEffect(() => {
    document.documentElement.lang = language;
    document.title = language === "en" ? "Sqwidix — Workspace" : "Sqwidix — Рабочая область";
  }, [language]);
  const value = useMemo<I18n>(() => ({ language, setLanguage, t: (en, ru) => language === "ru" ? ru : en }), [language, setLanguage]);
  return <LanguageContext.Provider value={value}>{children}</LanguageContext.Provider>;
}
export const useI18n = () => useContext(LanguageContext);
export { messages, type MessageKey } from "./messages";
/** Dictionary lookup for shared copy (greeting, composer, cycle panel). */
export function useMessage() {
  const { language } = useI18n();
  return useCallback((key: MessageKey) => messages[key][language], [language]);
}

/** Local simulation modes have translated names. External model IDs are verbatim. */
export function localModelLabel(name: string, t: I18n["t"]): string {
  if (name === "Local review") return t("Local review", "Локальное ревью");
  if (name === "Local notes") return t("Local notes", "Локальные заметки");
  return name;
}
