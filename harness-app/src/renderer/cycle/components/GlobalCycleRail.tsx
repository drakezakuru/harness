import { useI18n } from "../../i18n";
import { useCycle } from "../store";

export default function GlobalCycleRail() {
  const { runs, stopCycle, stopAllCycles } = useCycle();
  const { t } = useI18n();
  const activeRuns = runs.filter((r) => !["stopped", "completed", "error", "crashed"].includes(r.state));

  if (runs.length === 0) return null;

  return (
    <aside
      className="cy-global-rail"
      aria-label={t("Active cycles across folders", "Активные циклы по папкам")}
    >
      <div className="cy-rail-head">
        <strong>{t("Cycles", "Циклы")}</strong>
        {activeRuns.length > 0 && (
          <button type="button" onClick={() => void stopAllCycles()}>
            {t("Stop all", "Стоп всех")}
          </button>
        )}
      </div>
      <ul>
        {runs.map((r) => {
          const running = !["stopped", "completed", "error", "crashed"].includes(r.state);
          return (
            <li key={r.cycle} data-folder={r.folderId}>
              <span>
                <strong>{r.folderName}</strong> · {r.state} (step {r.step})
              </span>
              {running && (
                <button type="button" onClick={() => void stopCycle(r.cycle, "graceful")}>
                  {t("Stop", "Стоп")}
                </button>
              )}
            </li>
          );
        })}
      </ul>
    </aside>
  );
}
