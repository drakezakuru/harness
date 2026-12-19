import { Fragment, memo, useEffect, useId, useMemo, useRef, useState, type ChangeEvent } from "react";
import { ChevronDown, ChevronRight, FileCode2, FileDiff, FilePlus2, FolderOpen, GitCompareArrows, History, Layers, MessageSquarePlus, ShieldCheck, X } from "lucide-react";
import { useI18n } from "../i18n";
import { useOptionalCycle } from "../cycle/store";
import DiffHunkComments from "../cycle/components/DiffHunkComments";
import { useStudio, type DiffEntry, type DiffOrigin } from "../studio";
import { anchorKey, useStudioDiffDrafts, type DiffAnchor, type StudioDiffDrafts } from "./studioDiffDrafts";

type Line = { kind: "meta" | "hunk" | "context" | "del" | "add"; text: string; sourceIndex: number; old?: number; next?: number };
type Side = DiffAnchor["side"];
const PAGE_LINES = 120, PAGE_FILES = 32;
const FILE_LIMIT = 2 * 1024 * 1024;
const HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:\s|$)/;
const containsHunk = new RegExp(HUNK.source, "m");
const hunklessStatuses = new Set(["renamed", "copied", "metadata", "added", "deleted"]);

// Recover the anchor's page, never its entire prefix. Once on that page the
// reader is free to navigate away without cancelling the editor.
function usePageWindow(total: number, size: number, anchor: number) {
  const home = anchor >= 0 ? Math.floor(anchor / size) : 0;
  const [cursor, setCursor] = useState({ anchor, page: home });
  if (anchor !== cursor.anchor) setCursor({ anchor, page: anchor < 0 ? cursor.page : home });
  const page = Math.max(0, Math.min(cursor.page, Math.ceil(total / size) - 1));
  return { start: page * size, end: Math.min(total, (page + 1) * size), move: (step: number) => setCursor({anchor, page:page + step}), first: () => setCursor({anchor, page:0}) };
}

// Metadata (including binary patches and headerless snippets) has no reliable source coordinate.
function parsePatch(patch: string): Line[] {
  const lines = patch.split(/\r?\n/);
  if (lines.at(-1) === "") lines.pop();
  let old = 0, next = 0, oldLeft = 0, nextLeft = 0;
  return lines.map((text, sourceIndex): Line => {
    const header = HUNK.exec(text);
    if (header) {
      old = Number(header[1]); oldLeft = Number(header[2] ?? 1);
      next = Number(header[3]); nextLeft = Number(header[4] ?? 1);
      if (![old, next, oldLeft + old, nextLeft + next].every(Number.isSafeInteger) || (oldLeft && !old) || (nextLeft && !next)) {
        oldLeft = nextLeft = 0;
      }
      return { sourceIndex, kind: "hunk", text };
    }
    if (text.startsWith("-") && oldLeft > 0) { oldLeft--; return { sourceIndex, kind: "del", text: text.slice(1), old: old++ }; }
    if (text.startsWith("+") && nextLeft > 0) { nextLeft--; return { sourceIndex, kind: "add", text: text.slice(1), next: next++ }; }
    if (text.startsWith(" ") && oldLeft > 0 && nextLeft > 0) {
      oldLeft--; nextLeft--; return { sourceIndex, kind: "context", text: text.slice(1), old: old++, next: next++ };
    }
    if (!text.startsWith("\\")) oldLeft = nextLeft = 0;
    return { sourceIndex, kind: "meta", text };
  });
}

type Row = { full?: Line; left?: Line; right?: Line };
function splitRows(lines: Line[]): Row[] {
  const rows: Row[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i]!;
    if (line.kind === "del" || line.kind === "add") {
      const start = i;
      while (lines[i]?.kind === "del") i++;
      const plus = i;
      while (lines[i]?.kind === "add") i++;
      for (let n = 0; n < Math.max(plus - start, i - plus); n++) {
        rows.push({ left: start + n < plus ? lines[start + n] : undefined, right: plus + n < i ? lines[plus + n] : undefined });
      }
    } else {
      rows.push(line.kind === "context" ? { left: line, right: line } : { full: line });
      i++;
    }
  }
  return rows;
}

// A small lexical accent, not an HTML highlighter: source stays escaped React text.
function Source({ text }: { text: string }) {
  if (text.length > 2048) return <code>{text}</code>;
  const tokens = text.split(/(\/\/.*|"[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*'|\b(?:import|export|from|function|const|let|return|class|type|interface|def|if|else|true|false|null|\d+)\b)/g);
  return <code>{tokens.map((token, i) => i % 2 ? <span key={i} className={`si-token-${token.startsWith("//") ? "comment" : /^["']/.test(token) ? "string" : "word"}`}>{token}</span> : token)}</code>;
}

const PatchBody = memo(function PatchBody({ entry, patch, split, drafts, filterFocused }: { entry: DiffEntry; patch: string; split: boolean; drafts: StudioDiffDrafts; filterFocused: boolean }) {
  const { path } = entry;
  const { submit } = useStudio();
  const activeCycle = useOptionalCycle()?.activeCycle ?? null;
  const { t } = useI18n();
  const validation = useId(), sideId = useId();
  const lines = useMemo(() => parsePatch(patch), [patch]);
  const rows = useMemo((): Row[] => split ? splitRows(lines) : lines.map(full => ({ full })), [split, lines]);
  const file = drafts.files.get(path), active = file?.active;
  const text = active ? file.texts.get(anchorKey(active)) ?? "" : "";
  const pathFor = (side: Side) => side === "old" ? entry.previousPath ?? path : path;
  const anchor = active && `${pathFor(active.side)}:${active.number}`;
  const comment = text.trim() ? `${anchor} — ${text.trim()}` : "";
  const tooLong = comment.length > 20000;
  const sideLabel = (side: Side) => side === "old" ? t("before", "до") : t("after", "после");
  const sourceIndex = active?.sourceIndex;
  const activeRow = useMemo(() => sourceIndex === undefined ? -1 : rows.findIndex(row =>
    row.full?.sourceIndex === sourceIndex || row.left?.sourceIndex === sourceIndex || row.right?.sourceIndex === sourceIndex), [rows, sourceIndex]);
  const page = usePageWindow(rows.length, PAGE_LINES, activeRow);
  const [showAll, setShowAll] = useState(false);
  const renderStart = showAll ? 0 : page.start;
  const renderEnd = showAll ? rows.length : page.end;
  const remaining = Math.max(0, rows.length - renderEnd);
  const nextChunk = Math.min(PAGE_LINES, remaining);

  const source = (line: Line, side: Side) => {
    const number = side === "old" ? line.old : line.next;
    if (number === undefined) {
      if (activeCycle && line.kind === "hunk") {
        const hunkLine = Number(/\+(\d+)/.exec(line.text)?.[1] ?? "1");
        return <div className={`si-patch-meta si-${line.kind}`}><span>{line.text || " "}</span><DiffHunkComments relPath={path} lineNumber={hunkLine} /></div>;
      }
      return <div className={`si-patch-meta si-${line.kind}`}>{line.text || " "}</div>;
    }
    const at = { sourceIndex: line.sourceIndex, number, side };
    return <button type="button" className={`si-line si-line-${line.kind}`} aria-label={`${pathFor(side)}:${number} · ${sideLabel(side)} · ${line.text}`}
      disabled={!drafts.canComment(entry)} onClick={() => drafts.open(entry, at)}>
      {!split && <span className="si-gutter">{line.old ?? ""}</span>}
      <span className="si-gutter">{split ? number : line.next ?? ""}</span>
      <span className="si-sign" aria-hidden="true">{line.kind === "add" ? "+" : line.kind === "del" ? "−" : " "}</span><Source text={line.text} />
    </button>;
  };
  return <div className="si-patch">
    {split && <div className="si-split-head"><span>{t("Before", "До")}</span><span>{t("After", "После")}</span></div>}
    {renderStart > 0 && <button type="button" className="si-more" onClick={() => page.move(-1)}>{t("Previous lines", "Предыдущие строки")} · {renderStart + 1}–{renderEnd} / {rows.length}</button>}
    {rows.slice(renderStart, renderEnd).map((row, i) => <Fragment key={renderStart + i}>
      {row.full ? source(row.full, row.full.kind === "del" ? "old" : "new") : <div className="si-split-row">
        {row.left ? source(row.left, "old") : <span className="si-spacer" />}
        {row.right ? source(row.right, "new") : <span className="si-spacer" />}
      </div>}
      {active && activeRow === renderStart + i && <form className="si-note" key={anchorKey(active)} onSubmit={e => {
        e.preventDefault();
        if (comment && !tooLong) {
          const target = submit(comment);
          if (target) drafts.discard(entry, active, target);
        }
      }}>
        <div className="si-row"><MessageSquarePlus size={14} /><strong>{anchor}</strong><small id={sideId}>{sideLabel(active.side)}</small>
          <button type="button" className="si-icon si-push" aria-label={t("Cancel comment", "Отменить комментарий")} onClick={() => drafts.discard(entry, active)}><X size={14} /></button></div>
        <textarea autoFocus={!filterFocused} aria-label={t(`Comment on ${anchor}`, `Комментарий к ${anchor}`)} placeholder={t("Note for the local thread…", "Заметка для локального треда…")} value={text}
          aria-invalid={tooLong || undefined} aria-describedby={tooLong ? `${sideId} ${validation}` : sideId} onChange={e => drafts.edit(entry, active, e.target.value)} />
        {tooLong && <p className="si-error" id={validation} role="status">{t("The comment, including the path and line number, must fit within 20,000 characters.", "Комментарий вместе с путём и номером строки не должен превышать 20 000 символов.")}</p>}
        <button className="si-button" type="submit" disabled={!comment || tooLong}>{t("Add comment", "Добавить комментарий")}</button>
      </form>}
    </Fragment>)}
    {remaining > 0 && <div className="si-more-bar">
      <button type="button" className="si-more" onClick={() => page.move(1)}>{t(`Show more lines (+${nextChunk})`, `Показать ещё ${nextChunk} строк`)} · {renderStart + 1}–{renderEnd} / {rows.length}</button>
      {rows.length > PAGE_LINES && <button type="button" className="si-more" onClick={() => setShowAll(true)}>{t(`Show all (${rows.length})`, `Показать всё (${rows.length})`)}</button>}
    </div>}
    {showAll && rows.length > PAGE_LINES && <button type="button" className="si-more" onClick={() => setShowAll(false)}>{t("Collapse to page", "Свернуть к странице")}</button>}
  </div>;
});

type Labels = readonly [en: string, ru: string];
const origins: Record<DiffOrigin, Labels> = {
  none: ["No snapshot", "Нет снимка"], example: ["Example snapshot · no files are changed", "Демонстрационный снимок · файлы не меняются"],
  patch: ["Local patch · read-only", "Локальный патч · только просмотр"],
  preview: ["Preview candidates · not a list of changes", "Кандидаты для предпросмотра · не список изменений"],
  staging: ["Local staging · snapshot of changes", "Локальный staging · снимок изменений"],
};
const statuses: Record<string, Labels> = {
  modified: ["Modified", "Изменён"], added: ["Added", "Добавлен"], deleted: ["Deleted", "Удалён"],
  renamed: ["Renamed", "Переименован"], copied: ["Copied", "Скопирован"], metadata: ["Metadata", "Метаданные"],
  conflict: ["Conflict", "Конфликт"], unchanged: ["Unchanged", "Без изменений"], local_only: ["Local only", "Только локально"],
};

type FilesProps = { entries: DiffEntry[]; split: boolean };

// The production owner lives above the inspector. Isolated viewer hosts can use
// the same rules with drafts scoped to their mount instead.
function LocalDraftFiles(props: FilesProps) {
  const { thread, folderId, diffOrigin, stagingId, reviewEpoch } = useStudio();
  const drafts = useStudioDiffDrafts(thread?.id ?? null, folderId, diffOrigin, stagingId, reviewEpoch, props.entries);
  return <Files key={drafts.viewEpoch} {...props} drafts={drafts} />;
}
function Files({ entries, split, drafts }: FilesProps & { drafts: StudioDiffDrafts }) {
  const { t } = useI18n();
  const { diffOrigin, stagingId, requestApply, requestRollback, rollbackId } = useStudio();
  const editable = diffOrigin === "example" || (diffOrigin === "staging" && !!stagingId.trim());
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState<Map<string, boolean>>(new Map());
  const [query, setQuery] = useState("");
  const [filterFocused, setFilterFocused] = useState(false);
  const filterInput = useRef<HTMLInputElement>(null);
  const filterCountId = useId(), hiddenSelectionId = useId();
  const showFilter = entries.length > PAGE_FILES;
  const needle = showFilter ? query.trim().toLowerCase() : "";
  const matches = useMemo(() => needle ? entries.filter(entry => entry.path.toLowerCase().includes(needle)
    || entry.previousPath?.toLowerCase().includes(needle)) : entries, [entries, needle]);
  const eligible = useMemo(() => {
    const counts = new Map<string, number>();
    for (const { path } of entries) counts.set(path, (counts.get(path) ?? 0) + 1);
    return new Set(entries.filter(e => ["added", "modified", "deleted"].includes(e.status) && counts.get(e.path) === 1).map(e => e.path));
  }, [entries]);
  // Once a row disappears/becomes a conflict, require fresh opt-in even if that path later returns.
  useEffect(() => setSelected(previous => {
    const remaining = [...previous].filter(path => eligible.has(path));
    return remaining.length === previous.size ? previous : new Set(remaining);
  }), [eligible]);
  const paths = editable ? [...selected].filter(path => eligible.has(path)) : [];
  // The filter projects the list, not the authorization scope. Never silently include
  // a filtered-out path (or silently change which selected paths would be applied).
  const matchPaths = useMemo(() => needle ? new Set(matches.map(entry => entry.path)) : null, [matches, needle]);
  const hiddenSelections = matchPaths ? paths.filter(path => !matchPaths.has(path)).length : 0;
  const canApply = paths.length > 0 && hiddenSelections === 0;
  // Look up the restored file only on mount, never per keystroke. Manual paging
  // can then reach every other file without the draft pulling the reader back.
  const [restoredFile] = useState(() => drafts.files.size ? entries.reduce((last, entry, i) => drafts.files.get(entry.path)?.active ? i : last, -1) : -1);
  const page = usePageWindow(matches.length, PAGE_FILES, restoredFile);
  function changeFilter(value: string) { setQuery(value); page.first(); }
  return <>
    <div className="si-section-head"><h3>{diffOrigin === "preview" ? t("Preview paths", "Пути для предпросмотра") : t("Files", "Файлы")}</h3>{showFilter
      ? <span className="si-count" role="status" id={filterCountId}>{t(`Files: ${matches.length} of ${entries.length}`, `Файлы: ${matches.length} из ${entries.length}`)}</span>
      : <span className="si-count">{entries.length}</span>}</div>
    {showFilter && <div className="si-staging"><label><span>{t("Filter by path", "Фильтр по пути")}</span>
      <input ref={filterInput} type="search" aria-describedby={filterCountId} value={query} placeholder={t("Current or previous path", "Текущий или прежний путь")}
        onFocus={() => setFilterFocused(true)} onBlur={() => setFilterFocused(false)} onChange={e => changeFilter(e.target.value)} /></label>
      {query && <button type="button" className="si-button" aria-label={t("Clear filter", "Очистить фильтр")} title={t("Clear filter", "Очистить фильтр")}
        onClick={() => { filterInput.current?.focus(); changeFilter(""); }}><X size={15} /></button>}
    </div>}
    {needle && !matches.length && <div className="si-empty"><strong>{t("No matching paths.", "Нет совпадающих путей.")}</strong></div>}
    {entries.length === 0 && <div className="si-empty"><FileDiff /><strong>{t("No files to review", "Нет файлов для просмотра")}</strong><p>{t("Open a local patch or choose Preview.", "Откройте локальный патч или выберите «Предпросмотр».")}</p></div>}
    {page.start > 0 && <button type="button" className="si-more" onClick={() => page.move(-1)}>{t("Previous files", "Предыдущие файлы")} · {page.start + 1}–{page.end} / {matches.length}</button>}
    <div className="si-files">{matches.slice(page.start, page.end).map((entry, i) => {
      const { path, previousPath, status } = entry;
      const patch = diffOrigin !== "preview" && entry.unified_diff;
      const metadataOnly = diffOrigin === "patch" && hunklessStatuses.has(status) && (status === "metadata" || !patch || !containsHunk.test(patch));
      const sourcePath = diffOrigin === "patch" && previousPath;
      const displayPath = sourcePath ? <span className="si-caption"><span>{t("Source path:", "Исходный путь:")}</span> <bdi title={sourcePath}>{sourcePath}</bdi><br />
        <span>{t("Destination path:", "Конечный путь:")}</span> <bdi title={path}>{path}</bdi></span> : <span>{path}</span>;
      const open = expanded.get(path) ?? (page.start + i === 0 || !!drafts.files.get(path)?.active);
      const selectable = editable && eligible.has(path);
      const statusText = diffOrigin === "preview" ? t("Candidate", "Кандидат")
        : Object.hasOwn(statuses, status) ? t(...statuses[status]!) : t(`Unknown status: ${status}`, `Неизвестный статус: ${status}`);
      return <article className="si-file" key={`${page.start + i}:${path}`}>
        <div className="si-file-head">
          <input type="checkbox" aria-label={t(`Select ${path}`, `Выбрать ${path}`)} disabled={!selectable} checked={selectable && selected.has(path)}
            onChange={e => { const checked = e.currentTarget.checked; setSelected(prev => { const next = new Set(prev); if (checked) next.add(path); else next.delete(path); return next; }); }} />
          {patch ? <button type="button" className="si-file-toggle" title={path} aria-expanded={open} onClick={() => setExpanded(old => new Map(old).set(path, !open))}>
            {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}{displayPath}</button> : <span className="si-file-path" title={path}><FileCode2 size={14} />{displayPath}</span>}
          <span className={`si-badge ${status === "conflict" ? "si-warn" : ""}`}>{statusText}</span>
        </div>
        {metadataOnly && <div className="si-patch-meta">{t("Metadata only — no lines to comment on.", "Только метаданные — нет строк для комментирования.")}</div>}
        {patch && open && <PatchBody entry={entry} patch={patch} split={split} drafts={drafts} filterFocused={filterFocused} />}
      </article>;
    })}</div>
    {page.end < matches.length && <button type="button" className="si-more" onClick={() => page.move(1)}>{t("Show more files", "Показать ещё файлы")} · {page.start + 1}–{page.end} / {matches.length}</button>}
    {hiddenSelections > 0 && <p className="si-caption" id={hiddenSelectionId}>{t(`Clear the filter to apply. Hidden selections: ${hiddenSelections}.`, `Для применения очистите фильтр. Скрыто выбранных файлов: ${hiddenSelections}.`)}</p>}
    <div className="si-actions"><button type="button" className="si-button si-primary" disabled={!canApply} aria-describedby={hiddenSelections ? hiddenSelectionId : undefined}
      onClick={() => { if (canApply) requestApply(paths); }}><ShieldCheck size={15} />{t("Apply selected", "Применить выбранное")} · {paths.length}</button>
      {editable && rollbackId && <button type="button" className="si-button" onClick={() => requestRollback()}><History size={14} />{t("Rollback", "Откатить")}</button>}
    </div>
    {editable && <p className="si-caption">{diffOrigin === "example" ? t("Confirmation demo only. No files are changed.", "Это пример подтверждения. Файлы не меняются.") : t("Applying and rolling back each require separate confirmation.", "Применение и откат требуют отдельных подтверждений.")}</p>}
  </>;
}

const errors = {
  extension: ["Choose a .patch or .diff file.", "Выберите файл .patch или .diff."],
  size: ["The file is larger than 2 MiB.", "Размер файла превышает 2 МиБ."],
  text: ["Could not read the patch as text.", "Не удалось прочитать текст патча."],
  parse: ["Could not parse the local patch.", "Не удалось разобрать локальный патч."],
  file: ["Could not read the local file.", "Не удалось прочитать локальный файл."],
  preview: ["Preview is unavailable.", "Предпросмотр недоступен."],
  staging: ["Could not read the staging snapshot.", "Не удалось прочитать снимок staging."],
} satisfies Record<string, Labels>;

export default function StudioDiffViewer() {
  const { t } = useI18n();
  const { thread, folderId, diffs, preview, readStaging, stagingId, setStagingId, diffOrigin, importPatch, diffDrafts } = useStudio();
  const [split, setSplit] = useState(false);
  const [error, setError] = useState<keyof typeof errors | null>(null);
  const reader = useRef<FileReader | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  useEffect(() => {
    setError(null);
    return () => reader.current?.abort();
  }, [thread?.id, folderId, stagingId]);
  function chooseFile(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = "";
    reader.current?.abort(); setError(null);
    if (!file) return;
    if (!/\.(patch|diff)$/i.test(file.name)) { setError("extension"); return; }
    if (file.size > FILE_LIMIT) { setError("size"); return; }
    const fileReader = new FileReader(); reader.current = fileReader;
    fileReader.onload = () => {
      if (typeof fileReader.result !== "string") { setError("text"); return; }
      try { importPatch(fileReader.result, file.name); } catch { setError("parse"); }
    };
    fileReader.onerror = () => setError("file");
    fileReader.readAsText(file);
  }
  const heading = t("Diff & Sync", "Изменения и синхронизация");
  const stagingLabel = t("Staging ID", "ID снимка staging");
  return <section className="si-view" aria-label={heading}>
    <div className="si-kicker"><GitCompareArrows size={14} />{t("CHANGE REVIEW", "ПРОСМОТР ИЗМЕНЕНИЙ")}</div><h2>{heading}</h2>
    <p className="si-lead">{t(...origins[diffOrigin])}</p>
    <p className="si-caption">{t("Remote sync is unavailable. Preview, patch import and existing snapshots are local only.", "Удалённая синхронизация недоступна. Предпросмотр, импорт патча и существующие снимки работают только локально.")}</p>
    <div className="si-tools">
      <button type="button" className="si-button" onClick={() => { reader.current?.abort(); setError(null); void preview().catch(() => setError("preview")); }}><FolderOpen size={15} />{t("Preview", "Предпросмотр")}</button>
      <button type="button" className="si-button" onClick={() => fileInput.current?.click()}><FilePlus2 size={15} />{t("Open patch", "Открыть патч")}</button>
      <input hidden type="file" ref={fileInput} accept=".patch,.diff" aria-label={t("Open a local .patch or .diff file", "Открыть локальный .patch или .diff")} onChange={chooseFile} />
    </div>
    <div className="si-staging"><label><span>{stagingLabel}</span><input placeholder={t("Local snapshot ID", "ID локального снимка")} value={stagingId} onChange={e => setStagingId(e.target.value)} /></label>
      <button type="button" className="si-button" disabled={!stagingId.trim()} onClick={() => { reader.current?.abort(); setError(null); void readStaging().catch(() => setError("staging")); }}><Layers size={14} />{t("Read staging", "Прочитать снимок")}</button></div>
    {error && <p className="si-error" role="alert">{t(...errors[error])}</p>}
    <div className="si-segments" role="group" aria-label={t("Diff view", "Вид сравнения")}>{[false, true].map(v => <button key={String(v)} type="button" aria-pressed={split === v} onClick={() => setSplit(v)}>{v ? t("Split", "Рядом") : t("Unified", "Единым списком")}</button>)}</div>
    {diffDrafts ? <Files key={diffDrafts.viewEpoch} entries={diffs} split={split} drafts={diffDrafts} /> : <LocalDraftFiles entries={diffs} split={split} />}
  </section>;
}
