import { useEffect, useId, useRef, useState } from "react";
import type { DesktopClient } from "../../api/client";
import { useI18n } from "../../i18n";
import { isTerminalCycle } from "../reducer";
import { useCycle } from "../store";
import type { CycleRunSnapshot, RewindPoint } from "../types";

type Entry = { path: string; status: string; reason?: string; base_sha256?: unknown; current_sha256?: unknown;
  expected_result_sha256?: unknown; requires_resolution?: boolean };
type Choice = "keep_current" | "revert_agent";
const needsChoice = (entry: Entry) => entry.status !== "ignored" && (entry.requires_resolution === true || entry.status !== "safe");
const asEntries = (value: unknown): Entry[] => Array.isArray(value) ? value.filter((v): v is Entry => Boolean(v && typeof v.path === "string" && typeof v.status === "string")) : [];
const asPaths = (value: unknown) => Array.isArray(value) ? value.flatMap(v => typeof v === "string" ? [v] : typeof v?.path === "string" ? [v.path as string] : []) : [];
const asPoint = (value: unknown): RewindPoint | null => {
  if (!value || typeof value !== "object") return null;
  const { targetWriteSeq, step } = value as Record<string, unknown>;
  if (typeof targetWriteSeq !== "number" || !Number.isSafeInteger(targetWriteSeq) || targetWriteSeq < 0 || targetWriteSeq > 2_147_483_647 ||
      typeof step !== "number" || !Number.isSafeInteger(step) || step < 0) return null;
  return {
    id: `write-${targetWriteSeq}`, targetWriteSeq, step,
    kind: targetWriteSeq === 0 ? "before_cycle" : "write_seq",
    labelEn: targetWriteSeq === 0 ? "Before cycle" : `After write #${targetWriteSeq}`,
    labelRu: targetWriteSeq === 0 ? "До цикла" : `После записи №${targetWriteSeq}`,
  };
};

type OnSelect = { onSelectPoint?: (point: RewindPoint) => void };
type NativeScope = { client: DesktopClient; cycle: string; folder: string };
type CycleScope = Pick<CycleRunSnapshot, "cycle" | "folderId" | "folderToken" | "state" | "rewindPoints">;

function RewindControls({ onSelectPoint, points, native, onApplied }: OnSelect & {
  points: RewindPoint[]; native?: NativeScope; onApplied?: () => void;
}) {
  const { language, t } = useI18n();
  const [selected, setSelected] = useState<RewindPoint | null>(null);
  const [preview, setPreview] = useState<{ entries: Entry[]; token: string } | null>(null);
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const [result, setResult] = useState<{ applied: string[]; kept: string[]; unresolved: string[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [verifiedRollbackSeq, setVerifiedRollbackSeq] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  const uid = useId();

  const point = points.find(pt => pt.id === selected?.id);
  const rolledBackAfterId = verifiedRollbackSeq === null ? null : `write-${verifiedRollbackSeq}`;
  const params = native && point?.targetWriteSeq !== undefined ? { cycle: native.cycle, targetWriteSeq: point.targetWriteSeq } : null;
  const entries = params ? preview?.entries : undefined;
  const actionable = entries?.filter(item => item.status !== "ignored") ?? [];
  const canApply = Boolean(params && preview) && actionable.length > 0 && actionable.every(item => !needsChoice(item) || Object.hasOwn(choices, item.path));
  const digest = (value: unknown) => typeof value === "string" && value.length ? <code title={value}>{value.slice(0, 12)}</code> : value === null ? t("Not present", "Нет файла") : t("Not reported", "Не сообщено");

  async function run(work: () => Promise<void>) {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setError(null);
    try { await work(); }
    catch (err) { setError(err instanceof Error ? err.message : String(err)); }
    finally { inFlight.current = false; setBusy(false); }
  }

  return <section className="cy-card cy-rewind-timeline" role="region" aria-label={t("Rewind timeline", "Лента отката")}>
    <h4>{t("Rewind checkpoints", "Точки отката")}</h4>
    <div className="cy-row">
      {points.map(pt => <button key={pt.id} type="button" data-write-seq={pt.targetWriteSeq} data-rollback-target={rolledBackAfterId === pt.id ? "applied" : undefined}
        data-checkpoint-status={verifiedRollbackSeq !== null && pt.targetWriteSeq !== undefined && pt.targetWriteSeq > verifiedRollbackSeq ? "rolledback" : undefined} disabled={busy} aria-pressed={point?.id === pt.id}
        onClick={() => { setSelected(pt); setPreview(null); setChoices({}); setResult(null); setError(null); onSelectPoint?.(pt); }}>
        {language === "ru" ? pt.labelRu : pt.labelEn}{rolledBackAfterId === pt.id ? ` · ${t("Restored", "Восстановлено")}` : verifiedRollbackSeq !== null && pt.targetWriteSeq !== undefined && pt.targetWriteSeq > verifiedRollbackSeq ? ` · ${t("Rolled back", "Откачено")}` : ""}
      </button>)}
    </div>
    {point && <p role="status" className="sx-detail">{t(
      `Selected ${point.labelEn} (step ${point.step}) — preview rollback before applying.`,
      `Выбрано: ${point.labelRu} (шаг ${point.step}) — проверьте откат перед применением.`,
    )}</p>}
    {params && native && <button type="button" disabled={busy} onClick={() => void run(async () => {
      setPreview(null); setChoices({}); setResult(null);
      const frame = await native.client.invokeFrame("cycle.rollbackPreview", params, native.folder);
      if (frame.cycle !== params.cycle || frame.targetWriteSeq !== params.targetWriteSeq ||
          typeof frame.previewToken !== "string" || !frame.previewToken || !Array.isArray(frame.entries)) {
        throw new Error(t("Invalid rollback preview for the selected target.", "Некорректный предпросмотр выбранной точки отката."));
      }
      const data = asEntries(frame.entries);
      if (data.length !== frame.entries.length) throw new Error(t("Invalid rollback entries.", "Некорректные записи отката."));
      setPreview({ entries: data, token: frame.previewToken });
    })}>{t("Preview rollback", "Предпросмотр отката")}</button>}
    {entries && <div className="sx-stack" role="region" aria-label={t("Three-way rollback preview", "Трёхсторонний предпросмотр отката")}>
      <p className="sx-detail">{t("Rollback applies only to workspace files. It cannot undo external effects.", "Откат действует только на файлы проекта. Внешние действия не отменяются.")}</p>
      {!entries.length && <p>{t("No changes to roll back.", "Нет изменений для отката.")}</p>}
      {entries.map((item, index) => <div className="sx-card" key={item.path}>
        <strong><code>{item.path}</code></strong> · <span className="badge">{item.status}</span> {item.reason && <small>{item.reason}</small>}
        <dl>
          <div><dt>{t("Selected version", "Выбранная версия")}</dt><dd>{digest(item.base_sha256)}</dd></div>
          <div><dt>{t("Cycle result", "Результат цикла")}</dt><dd>{digest(item.expected_result_sha256)}</dd></div>
          <div><dt>{t("Current file", "Текущий файл")}</dt><dd>{digest(item.current_sha256)}</dd></div>
        </dl>
        {needsChoice(item) && <label htmlFor={`${uid}-${index}`}>{t(`Resolution for ${item.path}`, `Решение для ${item.path}`)} <select id={`${uid}-${index}`} disabled={busy}
          value={Object.hasOwn(choices, item.path) ? choices[item.path] : ""} onChange={e => {
            const value = e.currentTarget.value;
            setChoices(prev => {
              if (value === "keep_current" || value === "revert_agent") return { ...prev, [item.path]: value };
              const copy = { ...prev }; delete copy[item.path]; return copy;
            });
          }}>
          <option value="">{t("Choose a resolution", "Выберите решение")}</option>
          <option value="keep_current">{t("Keep current file", "Оставить текущий файл")}</option>
          <option value="revert_agent">{t("Restore selected version", "Восстановить выбранную версию")}</option>
        </select></label>}
      </div>)}
      {actionable.length > 0 && native && params && preview && <button type="button" disabled={!canApply || busy} onClick={() => void run(async () => {
        const resolutions = Object.fromEntries(actionable.filter(needsChoice).map(item => [item.path, choices[item.path]]));
        const applyParams = { ...params, previewToken: preview.token, ...(Object.keys(resolutions).length ? { resolutions } : {}) };
        setVerifiedRollbackSeq(null);
        let frame;
        try { frame = await native.client.confirmedFrame("cycle.rollback", applyParams, native.folder, true); }
        catch (error) { setPreview(null); setChoices({}); onApplied?.(); throw error; }
        if (frame === null) return;
        setPreview(null); setChoices({}); onApplied?.();
        const unresolved = [...new Set([...asPaths(frame.unresolved), ...asPaths(frame.conflicts)])];
        const applied = Array.isArray(frame.applied) ? asPaths(frame.applied) : [...asPaths(frame.restored), ...asPaths(frame.deleted)];
        const kept = asPaths(frame.kept);
        if (frame.cycle === params.cycle && frame.targetWriteSeq === params.targetWriteSeq && !unresolved.length && !kept.length && applied.length > 0) {
          setVerifiedRollbackSeq(params.targetWriteSeq);
        }
        setResult({ applied, kept, unresolved });
      })}>{t("Apply rollback", "Применить откат")}</button>}
    </div>}
    {busy && <p role="status">{t("Working…", "Выполнение…")}</p>}
    {error && <p role="alert">{error}</p>}
    {result && <div role={result.unresolved.length ? "alert" : "status"}>
      <p>{result.unresolved.length ? t("Rollback incomplete. Review unresolved files before retrying.", "Откат не завершён. Проверьте нерешённые файлы перед повтором.") : t("Rollback result", "Результат отката")}</p>
      <p>{t(`Applied: ${result.applied.length} · Kept: ${result.kept.length}`, `Изменено: ${result.applied.length} · Сохранено: ${result.kept.length}`)}</p>
      {result.unresolved.length > 0 && <ul>{result.unresolved.map(path => <li key={path}><code>{path}</code></li>)}</ul>}
    </div>}
  </section>;
}

function NativeRewindTimeline({ native, onSelectPoint }: OnSelect & { native: NativeScope }) {
  const { t } = useI18n();
  const invalidListing = t("Invalid rewind points response.", "Некорректный список точек отката.");
  const [revision, setRevision] = useState(0);
  const [listing, setListing] = useState<{ revision: number; points: RewindPoint[]; error?: string } | null>(null);
  const { client, cycle, folder } = native;
  useEffect(() => {
    let current = true;
    void client.invokeFrame("cycle.rewindPoints", { cycle }, folder).then(frame => {
      if (frame.cycle !== cycle || !Array.isArray(frame.points)) throw new Error(invalidListing);
      const points: RewindPoint[] = [];
      const ids = new Set<string>();
      for (const item of frame.points) {
        const point = asPoint(item);
        if (!point || ids.has(point.id)) throw new Error(invalidListing);
        ids.add(point.id);
        points.push(point);
      }
      if (current) setListing({ revision, points });
    }).catch(error => {
      if (current) setListing({ revision, points: [], error: error instanceof Error ? error.message : String(error) });
    });
    return () => { current = false; };
  }, [client, cycle, folder, invalidListing, revision]);

  const refresh = () => setRevision(n => n + 1);
  const ready = listing?.revision === revision;
  return <>
    <RewindControls native={native} points={ready ? listing.points : []} onSelectPoint={onSelectPoint} onApplied={refresh} />
    {!ready && <p role="status">{t("Loading rewind points…", "Загрузка точек отката…")}</p>}
    {ready && listing.error && <div>
      <p role="alert">{listing.error}</p>
      <button type="button" onClick={refresh}>{t("Retry rewind points", "Повторить загрузку точек отката")}</button>
    </div>}
    {ready && !listing.error && listing.points.length === 0 && <p>{t("No restorable rewind points.", "Нет доступных точек отката.")}</p>}
  </>;
}

export default function RewindTimeline({ scope, ...props }: OnSelect & { scope?: CycleScope }) {
  const cycleContext = useCycle();
  const { activeCycle, engineMode, client } = cycleContext;
  const selected = scope ?? activeCycle;
  if (!selected) return null;
  const key = JSON.stringify([selected.cycle, selected.folderId, selected.folderToken]);
  if (engineMode === "fake") return selected.rewindPoints.length > 0 ? <RewindControls key={key} points={selected.rewindPoints} {...props} /> : null;
  if (!client || !isTerminalCycle(selected.state)) return null;
  return <NativeRewindTimeline key={key} native={{ client, cycle: selected.cycle, folder: selected.folderId }} {...props} />;
}
