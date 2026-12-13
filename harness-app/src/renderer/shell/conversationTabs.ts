import type { CycleRunSnapshot } from "../cycle/types";
import { localModelLabel } from "../i18n";
import type { AgentStatus, DiffEntry, DiffOrigin, ResourceDraft, StudioThread } from "../studio/types";
import type { ConversationTabKey } from "../studio/types";
import type { AppInfo, PermissionMode } from "../../shared/ipc";

export const CONVERSATION_TAB_KEYS = [
  "files",
  "commits",
  "planner",
  "terminal",
  "browser",
  "usage",
  "project",
  "tasklist",
] as const satisfies readonly ConversationTabKey[];

export type ConversationTabRecord = Record<ConversationTabKey, string[]>;
export type ConversationTabsSnapshot = Partial<Record<ConversationTabKey, unknown>>;

export const CONVERSATION_TAB_LABELS: Record<ConversationTabKey, readonly [string, string]> = {
  files: ["Files", "Файлы"],
  commits: ["Commits", "Коммиты"],
  planner: ["Planner", "План"],
  terminal: ["Terminal", "Терминал"],
  browser: ["Browser", "Браузер"],
  usage: ["Usage", "Расходы"],
  project: ["Project", "Проект"],
  tasklist: ["Tasklist", "Задачи"],
};

const AGENT_STATUS_LABELS: Record<AgentStatus, readonly [string, string]> = {
  idle: ["Queued", "В очереди"],
  running: ["Working", "В работе"],
  waiting: ["Waiting", "Ожидает"],
  done: ["Done", "Завершён"],
  failed: ["Failed", "Ошибка"],
  stopped: ["Stopped", "Остановлен"],
};

type Translate = (english: string, russian: string) => string;

export function conversationTabLabel(key: ConversationTabKey, t: Translate): string {
  const [en, ru] = CONVERSATION_TAB_LABELS[key];
  return t(en, ru);
}

/** Strict plain-text sanitizer: accepts only non-empty strings, never markup or objects. */
export function sanitizeRows(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((item): item is string => typeof item === "string" && item.trim().length > 0);
}

export function emptyConversationSnapshot(): ConversationTabRecord {
  return {
    files: [],
    commits: [],
    planner: [],
    terminal: [],
    browser: [],
    usage: [],
    project: [],
    tasklist: [],
  };
}

export function normalizeSnapshot(source: unknown): ConversationTabRecord {
  const result = emptyConversationSnapshot();
  if (!source || typeof source !== "object" || Array.isArray(source)) return result;
  for (const key of CONVERSATION_TAB_KEYS) {
    if (Object.hasOwn(source, key)) {
      result[key] = sanitizeRows((source as Record<string, unknown>)[key]);
    }
  }
  return result;
}

export interface ConversationSnapshotInput {
  thread?: StudioThread | null;
  diffs?: DiffEntry[];
  diffOrigin?: DiffOrigin;
  stagingId?: string;
  rollbackId?: string | null;
  folderId?: string | null;
  folderName?: string;
  native?: boolean;
  info?: AppInfo | null;
  model?: string;
  permissionMode?: PermissionMode;
  resources?: ResourceDraft;
  activeCycle?: CycleRunSnapshot | null;
  language: "en" | "ru";
  t: Translate;
}

export function buildConversationSnapshot(input: ConversationSnapshotInput): ConversationTabRecord {
  const { thread, diffs = [], diffOrigin = "none", stagingId = "", rollbackId = null, folderName, native, info, model, permissionMode, resources, activeCycle, language, t } = input;
  const out = emptyConversationSnapshot();

  const fileSeen = new Set<string>();
  for (const entry of diffs) {
    const label = entry.previousPath
      ? `${entry.status}: ${entry.previousPath} -> ${entry.path}`
      : `${entry.status}: ${entry.path}`;
    if (!fileSeen.has(label)) {
      fileSeen.add(label);
      out.files.push(label);
    }
  }
  for (const planned of activeCycle?.pendingPlan?.files_planned ?? []) {
    const label = t(`planned: ${planned}`, `в плане: ${planned}`);
    if (!fileSeen.has(label)) {
      fileSeen.add(label);
      out.files.push(label);
    }
  }

  if (rollbackId) {
    out.commits.push(t(`Rollback point: ${rollbackId}`, `Точка отката: ${rollbackId}`));
  }
  if (stagingId) {
    out.commits.push(t(`Staging snapshot: ${stagingId} (${diffOrigin})`, `Снимок staging: ${stagingId} (${diffOrigin})`));
  } else if (diffOrigin !== "none") {
    out.commits.push(t(`Diff source: ${diffOrigin}`, `Источник изменений: ${diffOrigin}`));
  }
  for (const point of activeCycle?.rewindPoints ?? []) {
    out.commits.push(`#${point.step} · ${language === "ru" ? point.labelRu : point.labelEn}`);
  }

  if (thread) {
    out.planner.push(t(`Steps: ${thread.completed} / ${thread.total}`, `Шаги: ${thread.completed} / ${thread.total}`));
  }
  if (activeCycle?.pendingPlan?.summary) {
    out.planner.push(activeCycle.pendingPlan.summary);
  }
  for (const stage of activeCycle?.stages ?? []) {
    out.planner.push(`#${stage.index} [${stage.status}] ${stage.title}`);
  }
  for (const agent of thread?.agents ?? []) {
    const [en, ru] = AGENT_STATUS_LABELS[agent.status];
    out.planner.push(`${agent.name} — ${t(en, ru)}`);
  }

  for (const message of thread?.messages ?? []) {
    if (message.role !== "tool") continue;
    const duration = typeof message.seconds === "number" && Number.isFinite(message.seconds) && message.seconds >= 0
      ? t(`${message.seconds}s`, `${message.seconds} с`)
      : "";
    const parts = [message.agent, message.text, duration].filter((part): part is string => Boolean(part && part.trim()));
    if (parts.length) out.terminal.push(parts.join(" · "));
  }
  for (const step of activeCycle?.steps ?? []) {
    const note = step.note ? ` — ${step.note}` : "";
    out.terminal.push(`#${step.step} [${step.phase}] ${step.action}${note}`);
  }

  for (const message of thread?.messages ?? []) {
    if (message.role !== "card") continue;
    const parts = [message.card?.title, message.text].filter((part): part is string => Boolean(part && part.trim()));
    if (parts.length) out.browser.push(parts.join(" — "));
  }
  if (thread || info) {
    out.browser.push(t(`Interface: ${native ? "Desktop" : "Browser"}`, `Интерфейс: ${native ? "Приложение" : "Браузер"}`));
  }

  if (activeCycle?.usage) {
    const { tokens_in, tokens_out, usd, tracked } = activeCycle.usage;
    if (tracked) {
      out.usage.push(t(`Tokens: ${tokens_in} in / ${tokens_out} out`, `Токены: ${tokens_in} вх. / ${tokens_out} исх.`));
      if (usd !== null && Number.isFinite(usd)) {
        out.usage.push(t(`Estimated cost: $${usd.toFixed(4)}`, `Оценка расходов: $${usd.toFixed(4)}`));
      }
    }
  }
  if (model) {
    out.usage.push(t(`Model: ${localModelLabel(model, t)}`, `Модель: ${localModelLabel(model, t)}`));
  }
  if (resources) {
    out.usage.push(
      t(
        `Limits: ${resources.tasksMax} tasks · ${resources.memoryMaxMib} MiB · ${resources.cpuQuotaPercent}% CPU`,
        `Лимиты: ${resources.tasksMax} задач · ${resources.memoryMaxMib} МиБ · ${resources.cpuQuotaPercent}% CPU`,
      ),
    );
  }

  if (folderName) {
    out.project.push(t(`Folder: ${folderName}`, `Папка: ${folderName}`));
  }
  if (thread) {
    out.project.push(t(`Thread: ${thread.title}`, `Тред: ${thread.title}`));
    out.project.push(t(`Messages: ${thread.messages.length}`, `Сообщений: ${thread.messages.length}`));
  }
  if (permissionMode) {
    out.project.push(t(`Approval mode: ${permissionMode}`, `Режим подтверждения: ${permissionMode}`));
  }
  if (info?.platform || info?.version) {
    const meta = [info.platform, info.version].filter(Boolean).join(" · ");
    if (meta) out.project.push(t(`Runtime: ${meta}`, `Среда: ${meta}`));
  }

  for (const agent of thread?.agents ?? []) {
    const [en, ru] = AGENT_STATUS_LABELS[agent.status];
    out.tasklist.push(`${agent.name}: ${t(en, ru)}`);
  }
  for (const finding of activeCycle?.findings ?? []) {
    out.tasklist.push(`[${finding.severity} · ${finding.status}] ${finding.title}`);
  }
  for (const check of activeCycle?.evidence ?? []) {
    out.tasklist.push(`${check.check_id}: ${check.status}`);
  }

  return out;
}
