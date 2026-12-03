import rulesJson from "../shared/redaction-rules.json";

const REPLACEMENT = rulesJson.replacement ?? "[секрет вырезан]";

interface CompiledRule {
  re: RegExp;
  replace?: string;
}

const COMPILED_RULES: CompiledRule[] = (rulesJson.patterns ?? []).map((p) => {
  const ruleFlags: readonly string[] = p.flags ?? [];
  const flags = "g" + (ruleFlags.includes("IGNORECASE") ? "i" : "");
  return {
    re: new RegExp(p.regex, flags),
    ...(p.replace ? { replace: p.replace.replace(/\\1/g, "$1") } : {}),
  };
});

/** Redacts secrets, tokens, PEM blocks, URI userinfo, JWTs, cookies, and explicit secret literals from text. */
export function redactText(text: string, extras: readonly (string | undefined)[] = []): string {
  if (!text) return text;
  let out = text;
  for (const literal of extras) {
    if (literal && literal.length >= 4) {
      out = out.split(literal).join(REPLACEMENT);
    }
  }
  for (const rule of COMPILED_RULES) {
    out = out.replace(rule.re, rule.replace ?? REPLACEMENT);
  }
  return out;
}

export function redactValue<T>(value: T, extras: readonly (string | undefined)[] = []): T {
  if (typeof value === "string") {
    return redactText(value, extras) as unknown as T;
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactValue(item, extras)) as unknown as T;
  }
  if (value !== null && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      out[k] = redactValue(v, extras);
    }
    return out as T;
  }
  return value;
}
