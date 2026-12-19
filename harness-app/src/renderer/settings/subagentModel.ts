// Subagent templates in the settings UI (W046-14): tool categories with risk, slug derivation,
// a tolerant row normalizer and the data source (IPC `subagents.*` or an in-memory demo in the web preview).
import { subagents as subagentsApi, type SubagentSaveInput, type SubagentTemplate } from "../api/subagents";
import type { DesktopClient } from "../api/client";
import { parseSubagentSaveInput, SUBAGENT_COLORS, SUBAGENT_SLUG_RE, type SubagentColor } from "../../shared/subagents";
import { messages, type MessageKey } from "../i18n";
import type { Language } from "../i18n";
import { fill } from "./ui/i18n";

export { SUBAGENT_COLORS };
export type { SubagentColor, SubagentTemplate };

export type ToolRisk = "write" | "network" | null;

/**
 * Fallback risk table, mirroring `subagent_registry.WRITE_TOOLS` / `NETWORK_TOOLS`. The risk sent by
 * `subagents list --json` (`tools: [{name, risk}]`) wins when the bridge passes it through.
 */
const WRITE = new Set(["write", "edit", "str_replace", "run_background", "stop_background", "mcp_call",
  "browser_click", "browser_type", "plan_write", "plan_run", "plan_split"]);
const NETWORK = new Set(["web_search", "web_fetch", "browser_open", "browser_click", "browser_type", "browser_screenshot", "mcp_call"]);

export function fallbackRisk(tool: string): ToolRisk {
  if (WRITE.has(tool)) return "write";
  if (NETWORK.has(tool)) return "network";
  return null;
}

export interface ToolCategory {
  id: string;
  labelKey: MessageKey;
  tools: readonly string[];
}

/**
 * Editor grid (mock-up `editor`, 3 columns): one checkbox per group of core tools (names are
 * `subagent_registry.known_tools()`). The first nine cells follow the mock-up row by row — read, search,
 * file list / skills, task list, write / commands, network, browser — and the core groups the mock-up
 * does not show (MCP, plan edits) follow in a fourth row rather than being folded into another checkbox.
 *
 * The mock-up's «Субагенты» cell has no checkbox here on purpose: a user template is always saved with
 * `can_spawn=false` and the core drops `spawn`/`wait_children` from its tools (`subagent_registry.py`),
 * so such a switch could never take effect. Shown read-only in the editor as «Субагенты».
 */
export const TOOL_CATEGORIES: readonly ToolCategory[] = [
  { id: "read", labelKey: "settings.tool.read", tools: ["read"] },
  { id: "search", labelKey: "settings.tool.search", tools: ["grep", "search_text", "code_search"] },
  { id: "list", labelKey: "settings.tool.list", tools: ["search_files", "code_map"] },
  { id: "skills", labelKey: "settings.tool.skills", tools: ["skill_view"] },
  { id: "todo", labelKey: "settings.tool.todo", tools: ["todo_read", "todo_write"] },
  { id: "write", labelKey: "settings.tool.write", tools: ["write", "edit", "str_replace"] },
  { id: "commands", labelKey: "settings.tool.commands", tools: ["run_background", "stop_background"] },
  { id: "network", labelKey: "settings.tool.network", tools: ["web_search", "web_fetch"] },
  { id: "browser", labelKey: "settings.tool.browser", tools: ["browser_open", "browser_screenshot", "browser_click", "browser_type"] },
  { id: "mcp", labelKey: "settings.tool.mcp", tools: ["mcp_call"] },
  { id: "plan", labelKey: "settings.tool.plan", tools: ["plan_write", "plan_run", "plan_split"] },
];

/** Tools a user template can never be granted (see the comment above): never sent, never shown as allowed. */
export const NEVER_GRANTABLE_TOOLS: readonly string[] = ["spawn", "wait_children"];

/** Tool names and per-tool risk from a template row; accepts both `string[]` and `{name, risk}[]`. */
export function toolsOf(template: Pick<SubagentTemplate, "tools"> & { toolRisks?: Record<string, ToolRisk> }): Map<string, ToolRisk> {
  const out = new Map<string, ToolRisk>();
  const raw = template.tools as unknown;
  if (!Array.isArray(raw)) return out;
  for (const item of raw) {
    if (typeof item === "string") out.set(item, template.toolRisks?.[item] ?? fallbackRisk(item));
    else if (item && typeof item === "object" && typeof (item as { name?: unknown }).name === "string") {
      const { name, risk } = item as { name: string; risk?: unknown };
      out.set(name, risk === "write" || risk === "network" ? risk : risk === null ? null : fallbackRisk(name));
    }
  }
  return out;
}

export function categoryRisk(category: ToolCategory, known?: Map<string, ToolRisk>): ToolRisk {
  let network = false;
  for (const tool of category.tools) {
    // A risk the core sent wins, including its explicit `null` ("no risk"); the fallback table is only for
    // tools the core said nothing about. `??` would turn that `null` back into a guessed risk.
    const risk = known?.has(tool) ? known.get(tool)! : fallbackRisk(tool);
    if (risk === "write") return "write";
    if (risk === "network") network = true;
  }
  return network ? "network" : null;
}

const CYR: Record<string, string> = {
  а: "a", б: "b", в: "v", г: "g", д: "d", е: "e", ё: "e", ж: "zh", з: "z", и: "i", й: "y", к: "k", л: "l", м: "m", н: "n",
  о: "o", п: "p", р: "r", с: "s", т: "t", у: "u", ф: "f", х: "h", ц: "ts", ч: "ch", ш: "sh", щ: "sch", ъ: "", ы: "y", ь: "",
  э: "e", ю: "yu", я: "ya",
};

/** Lowercase slug `[a-z0-9-]{1,48}` for a new template name (Cyrillic transliterated). */
export function slugFor(name: string, taken: ReadonlySet<string> = new Set()): string {
  const base = [...name.toLowerCase()].map((ch) => CYR[ch] ?? ch).join("")
    .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40).replace(/-+$/, "") || "subagent";
  let slug = base, n = 2;
  while (taken.has(slug)) slug = `${base}-${n++}`;
  return SUBAGENT_SLUG_RE.test(slug) ? slug : "subagent";
}

const m = (key: MessageKey, language: Language) => messages[key][language];

/** Russian plural form index: 0 = one, 1 = few, 2 = many (как в «1 инструмент, 2 инструмента, 5 инструментов»). */
export function ruPluralIndex(n: number): 0 | 1 | 2 {
  const m10 = n % 10, m100 = n % 100;
  if (m10 === 1 && m100 !== 11) return 0;
  if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return 1;
  return 2;
}

const TOOL_COUNT_KEYS: readonly MessageKey[] = ["settings.editor.toolCount_one", "settings.editor.toolCount_few", "settings.editor.toolCount_many"];

/** Badge text: tool count or "read only · N" / "all tools". */
export function toolsBadge(template: SubagentTemplate, language: Language): string {
  const n = toolsOf(template).size;
  if (n === 0) return m("settings.subagents.allTools", language);
  if (template.readOnly) return fill(m("settings.editor.readOnlyCount", language), { n });
  // English has two forms (one / other); the "few" key carries the English plural as well.
  const key = language === "ru" ? TOOL_COUNT_KEYS[ruPluralIndex(n)] : (n === 1 ? TOOL_COUNT_KEYS[0] : TOOL_COUNT_KEYS[2]);
  return fill(m(key!, language), { n });
}

export interface SubagentSource {
  list(): Promise<SubagentTemplate[]>;
  get(slug: string): Promise<SubagentTemplate>;
  save(input: SubagentSaveInput & { enabled?: boolean }): Promise<SubagentTemplate | null>;
  remove(slug: string): Promise<boolean>;
  /** The enable/disable toggle can be persisted (the bridge accepts `enabled`). */
  readonly supportsEnabled: boolean;
}

/** True once `shared/subagents.ts` accepts `enabled` in a save payload (added by the integration zone). */
export function bridgeAcceptsEnabled(): boolean {
  try {
    parseSubagentSaveInput({ slug: "probe", color: "teal", prompt: "probe", enabled: false });
    return true;
  } catch {
    return false;
  }
}

export function nativeSubagents(client: DesktopClient): SubagentSource {
  const api = subagentsApi(client);
  const supportsEnabled = bridgeAcceptsEnabled();
  return {
    supportsEnabled,
    list: () => api.list(),
    get: (slug) => api.get(slug),
    // `enabled` is persisted only once the core/bridge accept it (integration zone); it is never sent before.
    save: ({ enabled, ...input }) => api.save(supportsEnabled && enabled !== undefined ? ({ ...input, enabled } as SubagentSaveInput) : input),
    remove: (slug) => api.delete(slug),
  };
}

const demoRow = (row: Partial<SubagentTemplate> & Pick<SubagentTemplate, "slug" | "title">): SubagentTemplate => ({
  description: "", color: null, model: "inherit", tools: [], disallowedTools: [], readOnly: true, injectAgentsMd: false,
  prompt: "", builtin: false, overridesBuiltin: false, enabled: true, ...row,
});

/** Web preview data (no Electron bridge): the templates from the approved `subagents` mock-up. */
export const DEMO_SUBAGENTS: readonly SubagentTemplate[] = [
  demoRow({ slug: "scout", title: "Разведчик", color: "teal", readOnly: true,
    tools: ["read", "grep", "search_text", "search_files"],
    description: "Ищет по коду и докам, ничего не меняет. Возвращает пути и короткие выводы.",
    prompt: "Найди в коде всё, что относится к задаче. Ничего не меняй — верни пути и короткие выводы." }),
  demoRow({ slug: "security", title: "Безопасность", color: "violet", model: "qwen3-coder", readOnly: false, injectAgentsMd: true,
    tools: ["read", "grep", "search_text", "code_search", "search_files"],
    description: "Проверяет изменения на секреты, права файлов и выход за рабочую папку.",
    prompt: "Ты проверяешь дифф перед коммитом. Ищи: ключи и токены, права 0644 у файлов сессии, пути вне рабочей папки, отключённые проверки. Ничего не исправляй — верни список находок с файлом и строкой." }),
  demoRow({ slug: "tester", title: "Тестировщик", color: "orange", readOnly: false, enabled: false,
    tools: ["read", "grep", "search_text", "search_files", "run_background", "stop_background", "edit"],
    description: "Запускает точечные тесты и разбирает падения. Полный прогон — только на CI.",
    prompt: "Запускай только точечные тесты рядом с изменением и разбирай падения." }),
  demoRow({ slug: "general", title: "general", color: "blue", builtin: true, readOnly: false,
    description: "Универсальный помощник для многошаговых частей задачи.", prompt: "General-purpose helper." }),
];

export function demoSubagents(seed: readonly SubagentTemplate[] = DEMO_SUBAGENTS): SubagentSource {
  let rows = seed.map((row) => ({ ...row, tools: [...row.tools] }));
  return {
    supportsEnabled: true,
    async list() { return rows.map((row) => ({ ...row })); },
    async get(slug) {
      const row = rows.find((r) => r.slug === slug);
      if (!row) throw new Error(`unknown subagent ${slug}`);
      return { ...row };
    },
    async save(input) {
      const prev = rows.find((r) => r.slug === input.slug && !r.builtin);
      const row: SubagentTemplate = {
        ...(prev ?? demoRow({ slug: input.slug, title: input.slug })),
        title: input.title || input.slug, description: input.description ?? "", color: input.color, model: input.model ?? "inherit",
        tools: input.tools ?? [], readOnly: input.readOnly ?? true, injectAgentsMd: input.injectAgentsMd ?? false, prompt: input.prompt,
        enabled: input.enabled ?? prev?.enabled ?? true, builtin: false,
      };
      rows = prev ? rows.map((r) => (r === prev ? row : r)) : [row, ...rows];
      return { ...row };
    },
    async remove(slug) {
      const before = rows.length;
      rows = rows.filter((r) => r.builtin || r.slug !== slug);
      return rows.length < before;
    },
  };
}

export function isColor(value: unknown): value is SubagentColor {
  return typeof value === "string" && (SUBAGENT_COLORS as readonly string[]).includes(value);
}
