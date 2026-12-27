import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useI18n } from "../../i18n";
import { isTerminalCycle } from "../reducer";
import { runForFolder, useOptionalCycle } from "../store";
import type { CycleRunSnapshot, CycleState } from "../types";

export const CYCLE_OUTCOME_STORAGE_KEY = "sqwidix:cycle_outcome_notice_v1";

const MAX_RECORDS = 32;
const MAX_STORAGE_BYTES = 32_768;
const MAX_ID_PART_CHARS = 256;
const MAX_RUN_KEY_CHARS = MAX_ID_PART_CHARS * 3 + 16;

type TerminalKind = Extract<CycleState, "completed" | "stopped" | "error" | "crashed">;
type StoredRecord = { key: string; seq: number; kind: TerminalKind; dismissed: boolean };
type Notice = StoredRecord & { id: string };
type StorageState = { available: boolean; records: StoredRecord[]; duplicateKeys: ReadonlySet<string> };

const outcomeCopy: Record<TerminalKind, readonly [string, string]> = {
  completed: ["Cycle completed", "Цикл завершён"],
  stopped: ["Cycle stopped", "Цикл остановлен"],
  error: ["Cycle ended with an error", "Цикл завершился с ошибкой"],
  crashed: ["Cycle crashed", "Цикл аварийно завершён"],
};

function terminalKind(value: unknown): TerminalKind | null {
  if (typeof value !== "string" || !isTerminalCycle(value as CycleState)) return null;
  return value === "completed" || value === "stopped" || value === "error" || value === "crashed" ? value : null;
}

function observedNonterminal(value: unknown): boolean {
  return typeof value === "string" && !isTerminalCycle(value as CycleState) && [
    "idle", "starting", "running", "waiting_plan", "waiting_user", "waiting_permission",
    "waiting_children", "waiting_review", "stopping", "recovering",
  ].includes(value);
}

function validIdPart(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && value.length <= MAX_ID_PART_CHARS
    && value.trim().length > 0 && !/[\u0000-\u001f\u007f]/.test(value);
}

function runKey(run: CycleRunSnapshot | null): string | null {
  if (!run || !validIdPart(run.folderId) || !validIdPart(run.folderToken) || !validIdPart(run.cycle)) return null;
  return JSON.stringify([run.folderId, run.folderToken, run.cycle]) ?? "";
}

function validRunKey(value: unknown): value is string {
  if (typeof value !== "string" || value.length > MAX_RUN_KEY_CHARS) return false;
  try {
    const parts: unknown = JSON.parse(value);
    return Array.isArray(parts) && parts.length === 3 && parts.every(validIdPart) && JSON.stringify(parts) === value;
  } catch {
    return false;
  }
}

function validSeq(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function utf8Bytes(value: string): number {
  return new TextEncoder().encode(value).length;
}

function eventId(key: string, seq: number): string {
  return JSON.stringify([key, seq]) ?? "";
}

function storedRecord(value: unknown): StoredRecord | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  const kind = terminalKind(record.kind);
  const seq = validSeq(record.seq);
  if (!validRunKey(record.key) || !kind || seq === null || seq < 1 || typeof record.dismissed !== "boolean") return null;
  return { key: record.key, seq, kind, dismissed: record.dismissed };
}

function readRecords(): StorageState {
  try {
    const raw = window.localStorage.getItem(CYCLE_OUTCOME_STORAGE_KEY);
    if (raw === null) return { available: true, records: [], duplicateKeys: new Set<string>() };
    if (utf8Bytes(raw) > MAX_STORAGE_BYTES) return { available: false, records: [], duplicateKeys: new Set<string>() };
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return { available: false, records: [], duplicateKeys: new Set<string>() };
    const envelope = parsed as Record<string, unknown>;
    if (envelope.v !== 1 || !Array.isArray(envelope.records)) return { available: false, records: [], duplicateKeys: new Set<string>() };
    const records: StoredRecord[] = [];
    const seenKeys = new Set<string>();
    const duplicateKeys = new Set<string>();
    for (const item of envelope.records) {
      const record = storedRecord(item);
      if (!record) continue;
      if (seenKeys.has(record.key)) duplicateKeys.add(record.key);
      else seenKeys.add(record.key);
      records.push(record);
    }
    return { available: true, records, duplicateKeys };
  } catch {
    return { available: false, records: [], duplicateKeys: new Set<string>() };
  }
}

function writeRecords(records: StoredRecord[], required?: StoredRecord): boolean {
  try {
    const seen = new Set<string>();
    const duplicateKeys = new Set<string>();
    for (const record of records) {
      if (seen.has(record.key)) duplicateKeys.add(record.key);
      else seen.add(record.key);
    }
    if (duplicateKeys.size > MAX_RECORDS) return false;

    // A duplicate group is a durable ambiguity fence, not duplicate task identities to merge
    // or evict. Bound ordinary records by unique key while preserving whole duplicate groups.
    const ordinaryKeys: string[] = [];
    for (const record of records) {
      if (!duplicateKeys.has(record.key) && !ordinaryKeys.includes(record.key)) ordinaryKeys.push(record.key);
    }
    const capacity = Math.max(0, MAX_RECORDS - duplicateKeys.size);
    const retainedKeys = capacity === 0 ? [] : ordinaryKeys.slice(-capacity);
    const retained = new Set(retainedKeys);
    while (true) {
      const bounded = records.filter(record => duplicateKeys.has(record.key) || retained.has(record.key));
      if (required && !bounded.some(record => record.key === required.key && record.seq === required.seq
        && record.kind === required.kind && record.dismissed === required.dismissed)) return false;
      const serialized = JSON.stringify({ v: 1, records: bounded }) ?? "";
      if (utf8Bytes(serialized) <= MAX_STORAGE_BYTES) {
        window.localStorage.setItem(CYCLE_OUTCOME_STORAGE_KEY, serialized);
        return true;
      }
      const oldest = retainedKeys.shift();
      if (oldest === undefined) return false;
      retained.delete(oldest);
    }
  } catch {
    return false;
  }
}

function upsert(records: StoredRecord[], next: StoredRecord): StoredRecord[] {
  return [...records.filter(record => record.key !== next.key), next];
}

/** Record a terminal baseline without presenting it as a new outcome. */
function retainBaseline(key: string, seq: number, kind: TerminalKind): void {
  const stored = readRecords();
  if (!stored.available || stored.duplicateKeys.has(key)) return;
  const previous = stored.records.find(record => record.key === key);
  if (previous && previous.seq >= seq) return;
  const next = { key, seq, kind, dismissed: false };
  writeRecords(upsert(stored.records, next), next);
}

/** Mark a fresh transition handled before making it visible. */
function retainFresh(key: string, seq: number, kind: TerminalKind): Notice | "duplicate" | null {
  const stored = readRecords();
  if (!stored.available || stored.duplicateKeys.has(key)) return null;
  const previous = stored.records.find(record => record.key === key);
  if (previous && previous.seq >= seq) return "duplicate";
  const record = { key, seq, kind, dismissed: false };
  if (!writeRecords(upsert(stored.records, record), record)) return null;
  return { ...record, id: eventId(key, seq) };
}

function persistDismissal(notice: Notice): void {
  const stored = readRecords();
  if (!stored.available || stored.duplicateKeys.has(notice.key)) return;
  const current = stored.records.find(record => record.key === notice.key);
  if (!current || current.seq !== notice.seq || current.kind !== notice.kind) return;
  const dismissed = { ...current, dismissed: true };
  writeRecords(upsert(stored.records, dismissed), dismissed);
}

export function CycleOutcomeNotice({ kind, onDismiss }: { kind: TerminalKind; onDismiss: () => void }) {
  const { t } = useI18n();
  const [english, russian] = outcomeCopy[kind];
  return (
    <div className="cy-banner" role="status" aria-live="off" data-testid="cycle-outcome-notice" data-cycle-outcome={kind}>
      <span>{t(english, russian)}</span>
      <button type="button" onClick={onDismiss}>{t("Dismiss", "Скрыть")}</button>
    </div>
  );
}

type Observation = { state: unknown; highSeq: number | null };
type CurrentOutcome = { key: string; kind: TerminalKind; seq: number };

/**
 * Fresh outcomes require known, matching in-memory nonterminal observations followed by higher
 * positive terminal sequences. Every cold terminal in this folder is only a baseline.
 */
export function useCycleOutcomeNotice(folderId: string | null): ReactNode {
  const cycle = useOptionalCycle();
  const runs = cycle?.runs;
  const selectedRun = runForFolder(cycle, folderId);
  const scopeFolder = selectedRun?.folderId ?? null;
  const scopedRuns = useMemo(() => scopeFolder === null || !runs ? []
    : runs.filter(run => run.folderId === scopeFolder), [runs, scopeFolder]);
  const selection = JSON.stringify(folderId) ?? "null";
  const previous = useRef<{ selection: string; runs: Map<string, Observation> } | null>(null);
  const [local, setLocal] = useState<{ selection: string; notice: Notice | null }>({ selection, notice: null });

  // Reset synchronously on folder reselection so a handled notice cannot flash on the way back.
  if (local.selection !== selection) setLocal({ selection, notice: null });

  useEffect(() => {
    const priorSelection = previous.current;
    const priorRuns = priorSelection?.selection === selection ? priorSelection.runs : new Map<string, Observation>();
    const nextRuns = new Map<string, Observation>();
    const currentOutcomes = new Map<string, CurrentOutcome>();
    const fresh: CurrentOutcome[] = [];

    for (const run of scopedRuns) {
      const key = runKey(run);
      if (!key || nextRuns.has(key)) continue;
      const prior = priorRuns.get(key);
      const currentSeq = validSeq(run.lastSeq);
      const highSeq = currentSeq === null ? prior?.highSeq ?? null
        : prior?.highSeq !== undefined && prior.highSeq !== null ? Math.max(prior.highSeq, currentSeq) : currentSeq;
      nextRuns.set(key, { state: run.state, highSeq });
      const kind = terminalKind(run.state);
      if (!kind || currentSeq === null || currentSeq < 1) continue;
      const current = { key, kind, seq: currentSeq };
      currentOutcomes.set(key, current);
      if (prior && observedNonterminal(prior.state) && prior.highSeq !== null && currentSeq > prior.highSeq) fresh.push(current);
      else if (!prior || !terminalKind(prior.state) || prior.highSeq !== currentSeq) retainBaseline(key, currentSeq, kind);
    }
    previous.current = { selection, runs: nextRuns };

    // A batch may finish more than one scoped run. Mark each handled once but coalesce to the last
    // successfully retained fresh outcome; cold/duplicate/failed candidates never replace a valid one.
    let candidate: Notice | null = null;
    for (const outcome of fresh) {
      const retained = retainFresh(outcome.key, outcome.seq, outcome.kind);
      if (retained !== null && retained !== "duplicate") candidate = retained;
    }
    const visibleOutcomes = currentOutcomes;
    setLocal(current => {
      const notice = candidate ?? current.notice;
      const currentOutcome = notice ? visibleOutcomes.get(notice.key) : undefined;
      const retained = notice && currentOutcome?.kind === notice.kind && currentOutcome.seq === notice.seq ? notice : null;
      return current.notice === retained ? current : { ...current, notice: retained };
    });
  }, [selection, scopedRuns]);

  const visible = local.selection === selection && local.notice ? scopedRuns.some(run =>
    runKey(run) === local.notice?.key && terminalKind(run.state) === local.notice.kind && run.lastSeq === local.notice.seq) : false;
  const notice = visible ? local.notice : null;
  if (!notice) return null;

  return <CycleOutcomeNotice kind={notice.kind} onDismiss={() => {
    setLocal(current => ({ ...current, notice: null }));
    persistDismissal(notice);
  }} />;
}
