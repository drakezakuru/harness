// Dictionary interpolation for the Z5 screens: `msg("settings.subagents.deleted")` gives
// "Шаблон «{name}» удалён."; `fill(text, { name })` substitutes the named placeholders.
export type Params = Record<string, string | number>;

/** Replaces every `{key}` in a dictionary text. Unknown placeholders are left as they are (visible in tests). */
export function fill(text: string, params: Params): string {
  return text.replace(/\{([a-zA-Z0-9_]+)\}/g, (whole, key: string) => (key in params ? String(params[key]) : whole));
}
