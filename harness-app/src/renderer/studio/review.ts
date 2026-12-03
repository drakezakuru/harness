import { importedRows } from "./importedPatch";
import { useEffect, useRef, useState } from "react";
import { NAME_RE } from "../../shared/contract";
import type { CliFrame, InvokeResult } from "../../shared/ipc";
import type { DesktopClient } from "../api/client";
import { copy, CopyError, errorCopy, textFor, type Copy } from "../i18n";
import type { Approval, DiffEntry, DiffOrigin } from "./types";

const example: DiffEntry[] = [
  { path: "docs/welcome.md", status: "modified", unified_diff: "--- a/docs/welcome.md\n+++ b/docs/welcome.md\n@@ -1,3 +1,4 @@\n # Workspace\n-Start here.\n+Open a local review.\n+Leave a note on a changed line.\n End of guide.\n" },
  { path: "design/tokens.css", status: "conflict", unified_diff: "--- a/design/tokens.css\n+++ b/design/tokens.css\n@@ -1 +1 @@\n-.shell { padding: 4px; }\n+.shell { padding: 8px; }\n" },
];
const empty = {origin:"none" as DiffOrigin, rows:[] as DiffEntry[], rollback:null as string|null};
const actionable = new Set(["added", "modified", "deleted"]);
export type Ask = (source: Approval["source"], title: Copy, detail: Copy, work: () => void | Promise<void>, inspect?: () => void) => void;
type ReadOp = "sync.preview" | "sync.diff";
type WriteOp = "sync.apply" | "sync.rollback";

function lines(...items: Copy[]) {
  return copy(items.map(item => textFor(item, "en")).join("\n"), items.map(item => textFor(item, "ru")).join("\n"));
}
function asError(message: ReturnType<typeof copy>) { return new CopyError(message.en, message.ru); }
const rollbackLabel = (id: string) => copy(`Rollback ID: ${id}`, `Точка отката: ${id}`);
const failed = (op: string) => copy(`${op} did not complete.`, `Операция ${op} не завершена.`);
const strings = (value: unknown): string[] => Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
function cliDiagnostics(result: InvokeResult, frame?: CliFrame) {
  return [...new Set([...strings(frame?.errors), result.error?.message].filter((v): v is string => !!v))];
}
function succeeded(result: InvokeResult) {
  return result.ok && !result.error && (result.exitCode === undefined || result.exitCode === 0);
}
function parseEntries(frame: CliFrame): DiffEntry[] {
  if (!Array.isArray(frame.entries)) throw new CopyError("The diff result does not contain a file list.", "В результате diff нет списка файлов.");
  return frame.entries.flatMap(row => row && typeof row.path === "string" && typeof row.status === "string" ? [{
    path: row.path, status: row.status,
    unified_diff: typeof row.unified_diff === "string" ? row.unified_diff : undefined,
    identity: JSON.stringify([row.local_sha256, row.remote_sha256, row.base_sha256, row.local_mode, row.remote_mode]),
  }] : []);
}

// The CLI can emit a usable receipt and diagnostics even on a nonzero exit. Conversely,
// a zero exit alone does not mean every selected path was applied (skips/conflict copies).
function mutationIssue(result: InvokeResult, frame: CliFrame, files?: string[]): Copy | null {
  const apply = files !== undefined;
  const reported = new Set(strings(frame.applied));
  const accounted = !apply || (Array.isArray(frame.applied) && frame.applied.length === files.length && files.every(path => reported.has(path)));
  const exceptions = [["skipped", copy("Skipped:", "Пропущены:")], ["conflicts", copy("Conflicts:", "Конфликты:")],
    ["conflict_copies", copy("Conflict copies:", "Копии конфликтующих файлов:")]] as const;
  const affected = exceptions.flatMap(([key, label]) => {
    const paths = strings(frame[key]);
    return paths.length ? [label, ...paths] : [];
  });
  const clean = ["errors", ...exceptions.map(([key]) => key)].every(key =>
    frame[key] === undefined || (Array.isArray(frame[key]) && frame[key].length === 0));
  if (succeeded(result) && frame.status === (apply ? "complete" : "rolled_back") && clean && accounted) return null;
  const partial = frame.status === "partial" || result.exitCode === 1 || result.error?.category === "partial";
  return lines(apply
    ? (partial ? copy("Local changes were only partially applied.", "Локальные изменения применены лишь частично.") : copy("The CLI did not confirm that all selected changes were applied.", "CLI не подтвердил применение всех выбранных изменений."))
    : (partial ? copy("Local files were only partially restored.", "Локальные файлы восстановлены лишь частично.") : copy("The CLI did not confirm that local files were restored.", "CLI не подтвердил восстановление локальных файлов.")),
    ...(typeof frame.status === "string" ? [copy(`CLI status: ${frame.status}`, `Статус CLI: ${frame.status}`)] : []),
    ...affected, ...cliDiagnostics(result, frame));
}

export function useReview(client: DesktopClient | null, folderId: string | null, show: () => void, ask: Ask, dismiss: () => void, notify: (s:Copy) => void) {
  const [review, setReview] = useState(empty);
  const [stagingId, setId] = useState("");
  // A write can finish after the user switches folders. Store its receipt under the
  // original pair, never under the currently visible snapshot. Keep it only in memory.
  const [receipts, setReceipts] = useState<Record<string,string>>({});
  const receiptKey = JSON.stringify([folderId,stagingId]);
  const scope = useRef(0), mutating = useRef(false), original = useRef<DiffEntry[]>([]);
  useEffect(() => () => { scope.current++; }, []);
  function invalidate() { scope.current++; dismiss(); original.current = []; setReview(empty); }
  function reset() { invalidate(); setId(""); }
  function setStagingId(value:string) { if (value !== stagingId) { invalidate(); setId(value); } }
  function openExample() { invalidate(); setId(""); setReview({origin:"example", rows:example, rollback:null}); show(); }
  async function invoke(op: ReadOp | WriteOp, params: Record<string, unknown>) {
    if (!client || !folderId) throw new CopyError("Select a local folder first.", "Сначала выберите локальную папку.");
    let result: InvokeResult;
    try { result = await client.invoke(op, params, folderId); }
    catch (error) { throw asError(lines(failed(op), errorCopy(error))); }
    const matches = Array.isArray(result.frames) ? result.frames.filter(f => f?.type === op) : [];
    if (matches.length > 1) throw new CopyError(`${op}: the CLI returned more than one result.`, `${op}: CLI вернул несколько результатов.`);
    const frame = matches[0];
    if (!frame) {
      const summary = succeeded(result) ? copy(`${op}: missing result frame.`, `${op}: отсутствует кадр результата.`) : failed(op);
      throw asError(lines(summary, ...cliDiagnostics(result)));
    }
    if (params.stagingId && frame.staging_id === undefined) {
      throw new CopyError("The result does not identify its staging ID.", "В ответе не указан идентификатор staging.");
    }
    if (params.stagingId && frame.staging_id !== params.stagingId) {
      throw new CopyError("The result belongs to a different staging ID.", "Ответ относится к другому staging.");
    }
    return {result, frame};
  }
  async function read(op: ReadOp, params: Record<string, unknown>) {
    const {result, frame} = await invoke(op, params);
    if (!succeeded(result)) throw asError(lines(failed(op), ...cliDiagnostics(result, frame)));
    return frame;
  }
  function importPatch(text:string,name:string) {
    try {
      const {rows, skipped} = importedRows(text);
      reset(); setReview({origin:"patch", rows, rollback:null}); show();
      notify(skipped ? copy(`Opened ${name} · read-only · partial preview; unsupported sections: ${skipped}`,
        `Открыт ${name} · только чтение · неполный просмотр; неподдержанных разделов: ${skipped}`)
        : copy(`Opened ${name} · read-only`, `Открыт ${name} · только чтение`));
    } catch (error) { notify(errorCopy(error)); }
  }
  async function preview() {
    if (!client) { openExample(); return; }
    invalidate(); const epoch = scope.current; show();
    try { const frame = await read("sync.preview",{}); if (epoch !== scope.current) return;
      if (!Array.isArray(frame.files)) throw new CopyError("The preview result does not contain a file list.", "В результате preview нет списка файлов.");
      const rows = frame.files.flatMap(f => typeof f === "string" ? [{path:f,status:"candidate"}] : []);
      setReview({origin:"preview", rows, rollback:null});
    } catch (error) { if (epoch === scope.current) notify(errorCopy(error)); }
  }
  async function readStaging() {
    if (!client) { notify(copy("In the browser, open a .patch file or an example. Staging is available in the desktop app.", "В браузере откройте файл .patch или пример. Staging доступен в настольном приложении.")); return; }
    if (!NAME_RE.test(stagingId)) { notify(copy("Enter a staging ID: start with a Latin letter or digit; use up to 64 letters, digits, dots, hyphens or underscores.", "Введите идентификатор staging: начните с латинской буквы или цифры; допускается до 64 букв, цифр, точек, дефисов или подчёркиваний.")); return; }
    const rollback = review.origin === "staging" ? review.rollback : null;
    invalidate(); const epoch = scope.current;
    try { const rows = parseEntries(await read("sync.diff",{stagingId})); if (epoch !== scope.current) return;
      setReview({origin:"staging",rows,rollback}); show();
    } catch (error) { if (epoch === scope.current) { setReview({origin:"staging",rows:[],rollback}); notify(errorCopy(error)); } }
  }
  // Never present the old diff as current after a write. A failure to refresh is not
  // a failure of the confirmed mutation and must not hide its recovery information.
  async function refreshAfterWrite(epoch: number, rollback: string | null, outcome: Copy) {
    try {
      const rows = parseEntries(await read("sync.diff",{stagingId}));
      if (epoch === scope.current) { setReview({origin:"staging",rows,rollback}); notify(outcome); }
    } catch (error) {
      if (epoch === scope.current) notify(lines(outcome, copy("Could not refresh the staging diff.", "Не удалось обновить diff для staging."), errorCopy(error), ...(rollback ? [rollbackLabel(rollback)] : [])));
    }
  }
  function requestApply(paths:string[]) {
    if ((review.origin !== "staging" && review.origin !== "example") || mutating.current) return;
    const rows = review.rows.filter(r => actionable.has(r.status) && paths.includes(r.path));
    const files = [...new Set(rows.map(r => r.path))];
    if (!files.length) return;
    const epoch = scope.current, demo = review.origin === "example";
    const title = demo ? copy("Apply changes to the example?", "Применить изменения в примере?") : copy("Apply changes to local files?", "Применить к локальным файлам?");
    const detail = lines(demo ? copy("No files will be written to disk.", "Файлы на диске не изменятся.") : copy(`Staging ID: ${stagingId}`, `Идентификатор staging: ${stagingId}`), files.join("\n"));
    ask(demo ? "studio" : "workspace", title, detail, async () => {
      if (epoch !== scope.current || mutating.current) return;
      if (demo) { original.current = review.rows; setReview({...review,rows:review.rows.filter(r => !files.includes(r.path)),rollback:"example-undo"}); return; }
      mutating.current = true;
      try {
        // The wire contract takes paths, not a revision. Re-read before dispatch;
        // atomic checks during the write remain the responsibility of the native CLI.
        const current = parseEntries(await read("sync.diff", {stagingId}));
        if (epoch !== scope.current) return;
        const selected = new Set(files);
        const latest = current.filter(row => selected.has(row.path));
        const reviewed = new Map(rows.map(row => [row.path, row]));
        if (latest.length !== files.length || new Set(latest.map(row => row.path)).size !== files.length || latest.some(row => {
          const prev = reviewed.get(row.path);
          return !prev || prev.status !== row.status || prev.identity !== row.identity || prev.unified_diff !== row.unified_diff;
        })) {
          setReview({...review,rows:current}); show();
          notify(copy("The diff changed after review. Review the files and confirm again.", "Diff изменился после просмотра. Проверьте файлы и подтвердите ещё раз."));
          return;
        }
        const {result, frame} = await invoke("sync.apply",{stagingId,files});
        const rollback = typeof frame.rollback_id === "string" && NAME_RE.test(frame.rollback_id) ? frame.rollback_id : null;
        if (rollback) setReceipts(all => ({...all,[receiptKey]:rollback}));
        if (epoch !== scope.current) return;
        setReview({...review,rows:[],rollback});
        const issue = mutationIssue(result, frame, files);
        const noReceipt = copy("The CLI did not return a usable rollback ID.", "CLI не вернул пригодный для восстановления идентификатор отката.");
        if (issue) { notify(lines(issue, rollback ? rollbackLabel(rollback) : noReceipt)); return; }
        await refreshAfterWrite(epoch, rollback, rollback ? copy("Local changes applied.", "Локальные изменения применены.") : noReceipt);
      } catch (error) { if (epoch === scope.current) notify(errorCopy(error)); }
      finally { mutating.current = false; }
    },show);
  }
  function requestRollback() {
    const demo = review.origin === "example";
    const id = demo ? review.rollback : review.origin === "staging" ? receipts[receiptKey] : null, epoch = scope.current;
    if (!id || mutating.current) return;
    const title = demo ? copy("Undo the example changes?", "Отменить изменения примера?") : copy("Restore local files?", "Восстановить локальные файлы?");
    const detail = demo ? copy("Only the example in this window will change.", "Меняется только пример в этом окне.") : lines(copy(`Staging ID: ${stagingId}`, `Идентификатор staging: ${stagingId}`), rollbackLabel(id));
    ask(demo ? "studio" : "workspace", title, detail, async () => {
      if (epoch !== scope.current || mutating.current) return;
      if (demo) { setReview({...review,rows:original.current,rollback:null}); return; }
      mutating.current = true;
      try {
        const {result, frame} = await invoke("sync.rollback",{stagingId,rollbackId:id});
        const issue = mutationIssue(result, frame);
        if (issue) {
          if (epoch === scope.current) { setReview({...review,rows:[],rollback:id}); notify(lines(issue, rollbackLabel(id))); }
          return;
        }
        setReceipts(all => { const next={...all}; if(next[receiptKey]===id) delete next[receiptKey]; return next; });
        if (epoch !== scope.current) return;
        setReview({...review,rows:[],rollback:null});
        await refreshAfterWrite(epoch, null, copy("Local files restored.", "Локальные файлы восстановлены."));
      } catch (error) { if (epoch === scope.current) notify(lines(errorCopy(error), rollbackLabel(id))); }
      finally { mutating.current = false; }
    },show);
  }
  return {diffs:review.rows, diffOrigin:review.origin, reviewEpoch:scope.current, rollbackId:review.origin === "staging" ? receipts[receiptKey] ?? null : review.rollback, stagingId, setStagingId, openExample, importPatch, preview, readStaging, requestApply, requestRollback, reset};
}
