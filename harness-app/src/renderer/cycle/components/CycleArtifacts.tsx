import { useRef, useState } from "react";
import { RpcError } from "../../api";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import type { CycleRunSnapshot } from "../types";

type DiffEntry = { path: string; status: string };
export default function CycleArtifacts({ run }: { run: CycleRunSnapshot }) {
  const { client } = useCycle(), { t } = useI18n();
  const [entries, setEntries] = useState<DiffEntry[] | null>(null);
  const [format, setFormat] = useState<"markdown" | "json">("markdown");
  const [exported, setExported] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  if (!client) return null;

  function formatArtifactError(err: unknown): string {
    if (err instanceof RpcError) {
      switch (err.info.code) {
        case "confirmation_required": return t("Action was not confirmed.", "Действие не подтверждено.");
        case "folder_required":
        case "unknown_folder": return t("Choose a bound project folder first.", "Сначала выберите привязанную папку проекта.");
        case "cycle_not_found": return t("Cycle data is no longer available.", "Данные цикла недоступны.");
        default: return `${err.info.code}: ${err.message}`;
      }
    }
    return err instanceof Error ? err.message : String(err);
  }

  async function perform(work: () => Promise<void>) {
    if (pending.current) return;
    pending.current = true; setBusy(true); setError(null);
    try { await work(); }
    catch (err) { setError(formatArtifactError(err)); }
    finally { pending.current = false; setBusy(false); }
  }
  return <div className="sx-stack">
    <div className="cy-actions">
      <button type="button" disabled={busy} aria-expanded={entries !== null} onClick={() => void perform(async () => {
        if (entries !== null) { setEntries(null); return; }
        const frame = await client.invokeFrame("cycle.diff", { cycle: run.cycle }, run.folderId);
        if (!Array.isArray(frame.entries)) throw new Error(t("Invalid cycle diff response.", "Некорректный ответ с изменениями цикла."));
        const data = frame.entries.filter((entry): entry is DiffEntry => Boolean(entry && typeof entry.path === "string" && typeof entry.status === "string"));
        if (data.length !== frame.entries.length) throw new Error(t("Invalid cycle diff entries.", "Некорректные записи изменений цикла."));
        setEntries(data);
      })}>{entries === null ? t("View cycle diff", "Изменения цикла") : t("Hide cycle diff", "Скрыть изменения цикла")}</button>
      <label>{t("Export format", "Формат экспорта")} <select disabled={busy} value={format} onChange={e => setFormat(e.currentTarget.value === "json" ? "json" : "markdown")}>
        <option value="markdown">Markdown</option><option value="json">JSON</option>
      </select></label>
      <button type="button" disabled={busy} onClick={() => void perform(async () => {
        setExported(null);
        const frame = await client.confirmedFrame("cycle.export", { cycle: run.cycle, exportFormat: format }, run.folderId);
        if (frame === null) return;
        if (typeof frame.content !== "string") throw new Error(t("Invalid cycle export response.", "Некорректный ответ на экспорт цикла."));
        setExported(frame.content);
      })}>{t("Export cycle", "Экспорт цикла")}</button>
    </div>
    {busy && <p role="status">{t("Working…", "Выполнение…")}</p>}
    {error && <p role="alert">{error}</p>}
    {entries && <div className="sx-card" role="region" aria-label={t("Cycle file changes", "Изменения файлов цикла")}>
      {entries.length ? <ul>{entries.map(entry => <li key={entry.path}><code>{entry.path}</code> · {entry.status}</li>)}</ul> : <p>{t("No cycle file changes reported.", "Нет сведений об изменениях файлов цикла.")}</p>}
    </div>}
    {exported !== null && <details open>
      <summary>{t("Redacted cycle export saved by desktop", "Очищенный отчёт цикла сохранён приложением")}</summary>
      <label>{t("Cycle export content", "Содержимое отчёта цикла")}<textarea className="sx-s-input" rows={5} readOnly value={exported} /></label>
    </details>}
  </div>;
}
