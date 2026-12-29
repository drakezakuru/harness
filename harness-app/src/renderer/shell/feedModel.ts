// Pure logic of the chat-first shell (W046-06, W046-08): access modes ↔ contract 4 approval/phase,
// A20 deadline chip (seconds|steps only), grouping of feed steps and compact durations.
import type { PermissionMode } from "../../shared/permissions";
import { isTerminalCycle } from "../cycle/reducer";
import type { ApprovalMode, CycleBudget, CyclePhase, CycleRunSnapshot, CycleSubagent, CycleSubagentStepKind, CycleToolStep } from "../cycle/types";
import type { Language } from "../i18n";

/* ---------- access mode (W046-06) ---------- */
export type AccessMode = "plan" | "careful" | "smart" | "ultra";
export const ACCESS_MODES: readonly AccessMode[] = ["plan", "careful", "smart", "ultra"];

/** Mode chip → contract 4 launch fields. Only plan changes the phase. */
export function launchForMode(mode: AccessMode): { approval: ApprovalMode; phase: CyclePhase } {
  switch (mode) {
    case "plan": return { approval: "careful", phase: "plan" };
    case "careful": return { approval: "careful", phase: "build" };
    case "smart": return { approval: "smart", phase: "build" };
    case "ultra": return { approval: "ultra", phase: "build" };
  }
}

/** Colour of the mode chip: only risky modes are tinted. */
export function modeRisk(mode: AccessMode): "none" | "mid" | "hi" {
  return mode === "ultra" ? "hi" : mode === "smart" ? "mid" : "none";
}

/** Ctrl+Shift+M: next mode in the menu order (ultra still needs the confirmation modal). */
export function nextMode(mode: AccessMode): AccessMode {
  return ACCESS_MODES[(ACCESS_MODES.indexOf(mode) + 1) % ACCESS_MODES.length]!;
}

/** Only an escalation into full access asks for confirmation (W046-07); `never` is not offered. */
export function needsFullAccessConfirm(from: AccessMode, to: AccessMode): boolean {
  return to === "ultra" && from !== "ultra";
}

export function modeFromPermission(permission: PermissionMode): AccessMode {
  return permission === "read_only" ? "plan" : permission === "full" ? "ultra" : "careful";
}
export function permissionFromMode(mode: AccessMode): PermissionMode {
  return mode === "plan" ? "read_only" : mode === "ultra" ? "full" : "ask";
}

/* ---------- deadline chip (A20) ---------- */
export type DeadlineUnit = "minutes" | "hours" | "steps";
export interface DeadlinePreset { id: string; budget: CycleBudget }
export const DEADLINE_PRESETS: readonly DeadlinePreset[] = [
  { id: "none", budget: {} },
  { id: "30m", budget: { seconds: 1800 } },
  { id: "2h", budget: { seconds: 7200 } },
  { id: "200s", budget: { steps: 200 } },
];

/** A custom deadline is time or steps — never tokens. Returns null for an invalid value. */
export function customBudget(value: number, unit: DeadlineUnit): CycleBudget | null {
  if (!Number.isFinite(value) || value <= 0 || !Number.isInteger(value)) return null;
  if (unit === "steps") return value <= 10_000 ? { steps: value } : null;
  const seconds = value * (unit === "hours" ? 3600 : 60);
  return seconds <= 86_400 ? { seconds } : null;
}

/** Keeps only the A20 keys of a budget (defensive against stale stored values). */
export function sanitizeBudget(budget: unknown): CycleBudget {
  if (!budget || typeof budget !== "object") return {};
  const raw = budget as Record<string, unknown>, out: CycleBudget = {};
  if (typeof raw.seconds === "number" && Number.isInteger(raw.seconds) && raw.seconds > 0 && raw.seconds <= 86_400) out.seconds = raw.seconds;
  if (typeof raw.steps === "number" && Number.isInteger(raw.steps) && raw.steps > 0 && raw.steps <= 10_000) out.steps = raw.steps;
  return out;
}

export function budgetLabel(budget: CycleBudget, language: Language): string {
  const ru = language === "ru";
  if (budget.steps) return ru ? `${budget.steps} ${plural(budget.steps, "шаг", "шага", "шагов")}` : `${budget.steps} steps`;
  if (budget.seconds) {
    const minutes = Math.round(budget.seconds / 60);
    if (minutes % 60 === 0) return ru ? `${minutes / 60} ч` : `${minutes / 60} h`;
    return ru ? `${minutes} мин` : `${minutes} min`;
  }
  return ru ? "без лимита" : "no limit";
}

/* ---------- russian plural ---------- */
export function plural(n: number, one: string, few: string, many: string): string {
  const a = Math.abs(n) % 100, b = a % 10;
  if (a > 10 && a < 20) return many;
  if (b === 1) return one;
  if (b >= 2 && b <= 4) return few;
  return many;
}

/* ---------- durations ---------- */
/** «4 с», «1 мин 12 с», «2 ч 5 мин» / «4s», «1m 12s». */
export function formatDuration(ms: number, language: Language): string {
  const total = Math.max(0, Math.round(ms / 1000));
  const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
  const ru = language === "ru";
  const parts: string[] = [];
  if (h) parts.push(ru ? `${h} ч` : `${h}h`);
  if (m) parts.push(ru ? `${m} мин` : `${m}m`);
  if ((!h && s) || !parts.length) parts.push(ru ? `${s} с` : `${s}s`);
  return parts.join(" ");
}

/** Sidebar age: «сейчас», «3м», «2ч», «1д» / «now», «3m», «2h», «1d». */
export function shortAge(updated: number, now: number, language: Language): string {
  const minutes = Math.floor((now - updated) / 60000);
  if (!Number.isFinite(minutes)) return "";
  const ru = language === "ru";
  if (minutes < 1) return ru ? "сейчас" : "now";
  if (minutes < 60) return ru ? `${minutes}м` : `${minutes}m`;
  if (minutes < 1440) return ru ? `${Math.floor(minutes / 60)}ч` : `${Math.floor(minutes / 60)}h`;
  return ru ? `${Math.floor(minutes / 1440)}д` : `${Math.floor(minutes / 1440)}d`;
}

/* ---------- feed steps (W046-08) ---------- */
export type FeedKind = CycleSubagentStepKind | "tool";

export function stepKind(action: string): FeedKind {
  const a = action.toLowerCase();
  if (/^(think|thought|reason)/.test(a)) return "thought";
  if (/(command|shell|bash|exec|run_|terminal)/.test(a)) return "cmd";
  if (/(search|grep|find|glob|code_search)/.test(a)) return "search";
  if (/(write|edit|patch|create_file|delete_file|apply)/.test(a)) return "edit";
  if (/(read|view|open|cat|list_dir|ls)/.test(a)) return "read";
  return "tool";
}

export interface FeedGroup {
  kind: FeedKind;
  count: number;
  details: string[];
  live: boolean;
  failed: boolean;
}

/** Consecutive steps of one kind fold into one line («Выполнил 3 команды»). */
export function groupSteps(steps: readonly CycleToolStep[]): FeedGroup[] {
  const groups: FeedGroup[] = [];
  for (const step of steps) {
    const kind = stepKind(step.action);
    const prev = groups.at(-1);
    const detail = step.note?.trim() || step.action;
    const live = step.phase === "started";
    const failed = step.phase === "failed" || step.phase === "aborted";
    if (prev && prev.kind === kind && kind !== "edit") {
      prev.count += 1; prev.details.push(detail); prev.live = live; prev.failed ||= failed;
    } else groups.push({ kind, count: 1, details: [detail], live, failed });
  }
  return groups;
}

const words = {
  cmd: { done: ["Ran", "Выполнил"], live: ["Running", "Выполняет"], unit: ["command", "commands", "команду", "команды", "команд"] },
  read: { done: ["Read", "Прочитал"], live: ["Reading", "Читает"], unit: ["file", "files", "файл", "файла", "файлов"] },
  search: { done: ["Searched", "Искал"], live: ["Searching", "Ищет"], unit: ["search", "searches", "раз", "раза", "раз"] },
  edit: { done: ["Edited", "Правит"], live: ["Editing", "Правит"], unit: ["file", "files", "файл", "файла", "файлов"] },
  tool: { done: ["Used", "Вызвал"], live: ["Using", "Вызывает"], unit: ["tool", "tools", "инструмент", "инструмента", "инструментов"] },
  thought: { done: ["Thought", "Думал"], live: ["Thinking", "Думает"], unit: ["", "", "", "", ""] },
  text: { done: ["", ""], live: ["", ""], unit: ["", "", "", "", ""] },
} as const;

/** Label of a grouped line: «Выполнил 3 команды», «Прочитал 4 файла», «Искал», «Правит». */
export function groupLabel(group: Pick<FeedGroup, "kind" | "count" | "live">, language: Language): string {
  const w = words[group.kind];
  const ru = language === "ru";
  const verb = (group.live ? w.live : w.done)[ru ? 1 : 0];
  if (group.count < 2 || group.kind === "search" || group.kind === "edit" || group.kind === "thought" || group.kind === "text") return verb;
  const u = w.unit;
  const unit = ru ? plural(group.count, u[2], u[3], u[4]) : group.count === 1 ? u[0] : u[1];
  return `${verb} ${group.count} ${unit}`;
}

/** «+48» from a write note like `path +48`. */
export function editStats(detail: string): { path: string; added?: number; removed?: number } {
  const m = /^(.*?)\s+\+(\d+)(?:\s+[-−](\d+))?\s*$/.exec(detail);
  if (!m) return { path: detail };
  return { path: m[1]!, added: Number(m[2]), ...(m[3] ? { removed: Number(m[3]) } : {}) };
}

/* ---------- run state helpers ---------- */
export function waitingForDecision(run: Pick<CycleRunSnapshot, "state" | "pendingQuestions" | "pendingPermission" | "pendingPlan"> | null | undefined): boolean {
  if (!run || isTerminalCycle(run.state)) return false;
  // The state is authoritative for nonterminal runs: a run restored from `cycle.status` may carry a
  // waiting state before its pending item arrives, and flushes late items after a terminal end must
  // not hide the composer or its queue endpoint. Genuine waiting states/pending items stay blocking.
  return (
    run.state === "waiting_user" ||
    run.state === "waiting_permission" ||
    run.state === "waiting_plan" ||
    run.pendingQuestions.length > 0 ||
    Boolean(run.pendingPermission) ||
    Boolean(run.pendingPlan)
  );
}

const ROLE_NAMES: Record<string, readonly [string, string]> = {
  scout: ["Scout", "Разведчик"], explore: ["Explore", "Разведчик"], security: ["Security", "Безопасность"],
  "security-auditor": ["Security", "Безопасность"], reviewer: ["Reviewer", "Ревьюер"], lead: ["Lead", "Ведущий"],
  "qa-engineer": ["QA", "Тестировщик"], planner: ["Planner", "Планировщик"], coder: ["Coder", "Кодер"],
};
/** Display name of a subagent role (built-ins are translated, user roles are shown verbatim). */
export function roleTitle(role: string, language: Language): string {
  const known = ROLE_NAMES[role.toLowerCase()];
  if (known) return known[language === "ru" ? 1 : 0];
  return role ? role[0]!.toUpperCase() + role.slice(1) : role;
}

/* ---------- cycle feed rows (W046-08) ---------- */
export type CycleFeedRow =
  | { kind: "steps"; group: FeedGroup }
  | { kind: "subagent"; child: CycleSubagent }
  | { kind: "worked"; ms: number }
  | { kind: "decision"; what: "question" | "permission" | "plan"; count: number };

/**
 * Rows of the borderless feed of a run, in order: tool steps grouped into one-liners
 * («Думал 4 с», «Выполнил 3 команды», «Прочитал 4 файла», «Правит … +48»), then the subagents.
 * Decision lines (`Задаёт вопросы N`, `Нужно разрешение`) are rendered by the caller from the pending state.
 */
export function buildCycleFeedRows(run: Pick<CycleRunSnapshot, "steps" | "subagents">): CycleFeedRow[] {
  const rows: CycleFeedRow[] = groupSteps(run.steps).map((group) => ({ kind: "steps" as const, group }));
  for (const child of run.subagents) rows.push({ kind: "subagent", child });
  return rows;
}

/** Icon of a feed line. */
export function feedIcon(kind: FeedKind): "brain" | "cmd" | "file" | "search" | "edit" | "list" {
  switch (kind) {
    case "thought": return "brain";
    case "cmd": return "cmd";
    case "read": return "file";
    case "search": return "search";
    case "edit": return "edit";
    default: return "list";
  }
}

/** `+48 −2` of a write step note (`path +48 -2`), or null when the note carries no numbers. */
export function editDelta(note: string | undefined): { added: number; removed?: number } | null {
  const stats = editStats(note?.trim() || "");
  return stats.added !== undefined ? { added: stats.added, removed: stats.removed } : null;
}

/** State label of a subagent row (`готово`, `ошибка`, `остановлен`). */
export function subagentState(child: Pick<CycleSubagent, "state">, language: Language): string {
  const ru = language === "ru";
  switch (child.state) {
    case "failed": return ru ? "ошибка" : "failed";
    case "stopped": return ru ? "остановлен" : "stopped";
    case "partial": return ru ? "частично" : "partial";
    case "completed": return ru ? "готово" : "done";
    default: return ru ? "работает" : "running";
  }
}

/** «N файлов изменено» with Russian plural forms. */
export function filesChangedLabel(count: number, language: Language): string {
  const ru = language === "ru";
  if (ru) return `${count} ${plural(count, "файл изменён", "файла изменены", "файлов изменено")}`;
  return `${count} ${count === 1 ? "file changed" : "files changed"}`;
}
