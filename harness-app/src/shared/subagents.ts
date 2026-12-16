// Subagent templates over IPC (contract 3 schema, contract 4 `subagents.list|get|save|delete`).
// Built-in roles are read-only; user templates live in `~/.sqwidix/subagents/<slug>.md` and are written by the core.
import { ContractError } from "./errors";

export const SUBAGENT_COLORS = ["teal", "violet", "orange", "blue", "pink", "green", "red", "yellow"] as const;
export type SubagentColor = (typeof SUBAGENT_COLORS)[number];

/** Same slug rule as `subagent_registry.VALID_ROLE_SLUG`. */
export const SUBAGENT_SLUG_RE = /^[a-z0-9][a-z0-9-]{0,47}$/;
export const SUBAGENT_TOOL_RE = /^[a-z][a-z0-9_.-]{0,63}$/;
export const SUBAGENT_MODEL_RE = /^(?:inherit|[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127})$/;
export const MAX_SUBAGENT_TITLE_CHARS = 80;
export const MAX_SUBAGENT_DESCRIPTION_CHARS = 500;
export const MAX_SUBAGENT_PROMPT_BYTES = 32_768;
export const MAX_SUBAGENT_TOOLS = 64;
export const MAX_SUBAGENT_JSON_BYTES = 65_536;

export interface SubagentTemplate {
  slug: string;
  title: string;
  description: string;
  color: SubagentColor | null;
  /** `inherit` or an LLM profile id. */
  model: string;
  tools: string[];
  disallowedTools: string[];
  readOnly: boolean;
  injectAgentsMd: boolean;
  prompt: string;
  builtin: boolean;
  /** A user template that explicitly overrides the built-in role with the same slug. */
  overridesBuiltin: boolean;
  enabled: boolean;
}

export interface SubagentSaveInput {
  slug: string;
  title?: string;
  description?: string;
  color: SubagentColor;
  model?: string;
  tools?: string[];
  disallowedTools?: string[];
  readOnly?: boolean;
  injectAgentsMd?: boolean;
  /** The settings toggle: a disabled template is not offered to the model for spawn. */
  enabled?: boolean;
  prompt: string;
}

export function isSubagentColor(value: unknown): value is SubagentColor {
  return typeof value === "string" && (SUBAGENT_COLORS as readonly string[]).includes(value);
}

export function parseSubagentSlug(value: unknown): string {
  if (typeof value !== "string" || !SUBAGENT_SLUG_RE.test(value)) {
    throw new ContractError("invalid_request", "invalid_param", "subagentSlug: lowercase slug [a-z0-9-] up to 48 characters expected");
  }
  return value;
}

const bad = (message: string) => new ContractError("invalid_request", "invalid_param", `subagent: ${message}`);

function text(value: unknown, field: string, max: number): string {
  if (value === undefined || value === null) return "";
  if (typeof value !== "string" || [...value].length > max || /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(value)) {
    throw bad(`${field} must be text up to ${max} characters`);
  }
  return value.trim();
}

function toolList(value: unknown, field: string): string[] {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value) || value.length > MAX_SUBAGENT_TOOLS) throw bad(`${field} must be a list of tool names`);
  const seen = new Set<string>();
  for (const tool of value) {
    if (typeof tool !== "string" || !SUBAGENT_TOOL_RE.test(tool) || seen.has(tool)) throw bad(`${field}: invalid or duplicate tool name`);
    seen.add(tool);
  }
  return [...seen];
}

function flag(value: unknown, field: string, fallback: boolean): boolean {
  if (value === undefined) return fallback;
  if (typeof value !== "boolean") throw bad(`${field} must be boolean`);
  return value;
}

/** Strict editor payload check (fields, lengths, palette, model, tools). Unknown fields are refused. */
export function parseSubagentSaveInput(raw: unknown): Required<SubagentSaveInput> {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) throw bad("object expected");
  const allowed = new Set(["slug", "title", "description", "color", "model", "tools", "disallowedTools", "readOnly", "injectAgentsMd", "enabled", "prompt"]);
  for (const key of Object.keys(raw)) if (!allowed.has(key)) throw bad(`unknown field ${key}`);
  const row = raw as Record<string, unknown>;
  const slug = parseSubagentSlug(row["slug"]);
  if (!isSubagentColor(row["color"])) throw bad(`color must be one of ${SUBAGENT_COLORS.join(", ")}`);
  const model = row["model"] === undefined ? "inherit" : row["model"];
  if (typeof model !== "string" || !SUBAGENT_MODEL_RE.test(model)) throw bad("model must be inherit or a profile id");
  const prompt = row["prompt"];
  if (typeof prompt !== "string" || !prompt.trim() || prompt.includes("\0") ||
      new TextEncoder().encode(prompt).length > MAX_SUBAGENT_PROMPT_BYTES) {
    throw bad(`prompt must be non-empty text up to ${MAX_SUBAGENT_PROMPT_BYTES} bytes`);
  }
  return {
    slug,
    title: text(row["title"], "title", MAX_SUBAGENT_TITLE_CHARS) || slug,
    description: text(row["description"], "description", MAX_SUBAGENT_DESCRIPTION_CHARS),
    color: row["color"],
    model,
    tools: toolList(row["tools"], "tools"),
    disallowedTools: toolList(row["disallowedTools"], "disallowedTools"),
    readOnly: flag(row["readOnly"], "readOnly", true),
    injectAgentsMd: flag(row["injectAgentsMd"], "injectAgentsMd", false),
    enabled: flag(row["enabled"], "enabled", true),
    prompt: prompt.trim(),
  };
}

/** Core stdin payload for `sqwidix subagents save --json` (contract 3 field names). */
export function subagentToCoreJson(input: Required<SubagentSaveInput>): Record<string, unknown> {
  return {
    name: input.slug,
    title: input.title,
    description: input.description,
    color: input.color,
    model: input.model,
    ...(input.tools.length ? { tools: input.tools } : {}),
    disallowed_tools: input.disallowedTools,
    read_only: input.readOnly,
    inject_agents_md: input.injectAgentsMd,
    enabled: input.enabled,
    prompt: input.prompt,
  };
}

const s = (value: unknown, max = 4000): string => (typeof value === "string" ? value.slice(0, max) : "");
/** Tool names from core JSON: plain strings or `{name, risk}` rows (`subagent_registry.template_payload`). */
const list = (value: unknown): string[] =>
  Array.isArray(value)
    ? value
        .map((v) => (typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Record<string, unknown>)["name"] : v))
        .filter((v): v is string => typeof v === "string" && SUBAGENT_TOOL_RE.test(v))
        .slice(0, 256)
    : [];

/** Whitelist one template from core JSON (`RoleSpec` fields, snake or camel case). */
export function subagentFromWire(raw: unknown): SubagentTemplate | null {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return null;
  const row = raw as Record<string, unknown>;
  const slug = s(row["slug"]) || s(row["name"]);
  if (!SUBAGENT_SLUG_RE.test(slug)) return null;
  const model = s(row["model"]);
  const builtin = row["builtin"] === true || row["source"] === "builtin" || row["source_path"] === "builtin";
  return {
    slug,
    title: s(row["title"], 200) || slug,
    description: s(row["description"], 2000),
    color: isSubagentColor(row["color"]) ? row["color"] : null,
    model: model && SUBAGENT_MODEL_RE.test(model) ? model : "inherit",
    tools: list(row["tools"]),
    disallowedTools: list(row["disallowed_tools"] ?? row["disallowedTools"]),
    readOnly: (row["read_only"] ?? row["readOnly"]) === true,
    injectAgentsMd: (row["inject_agents_md"] ?? row["injectAgentsMd"]) === true,
    prompt: s(row["prompt"], 65_536),
    builtin,
    overridesBuiltin: !builtin && (row["overrides_builtin"] === true || row["overridesBuiltin"] === true),
    enabled: row["enabled"] !== false,
  };
}
