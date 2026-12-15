import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import { deriveDisplayStatus, displayStatusLabel } from "../display-status";

export default function GlobalCycleRail() {
  const { runs, stopCycle, stopAllCycles } = useCycle();
  const { t, language } = useI18n();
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
          <button type="button" className="cy-danger" onClick={() => void stopAllCycles()}>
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
                <strong>{r.folderName}</strong> · {displayStatusLabel(deriveDisplayStatus(r), language)} ({t(`step ${r.step}`, `шаг ${r.step}`)})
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
