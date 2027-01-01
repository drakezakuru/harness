import { useI18n } from "../../i18n";
import { useOptionalStudio } from "../../studio";
import { waitingForDecision } from "../../shell/feedModel";
import { cycleTabId } from "../../shell/cycleTabs";
import { isTerminalCycle } from "../reducer";
import { useCycle } from "../store";
import { deriveDisplayStatus, displayStatusLabel } from "../display-status";

export default function GlobalCycleRail() {
  const { runs, stopCycle, stopAllCycles } = useCycle();
  const studio = useOptionalStudio();
  const { t, language } = useI18n();
  const activeRuns = runs.filter(r => !isTerminalCycle(r.state));
  const rank = (run: typeof runs[number]) => waitingForDecision(run) ? 0 : isTerminalCycle(run.state) ? 2 : 1;
  const ordered = [...runs].sort((a, b) => rank(a) - rank(b));

  if (runs.length === 0) return null;

  return (
    <aside className="cy-global-rail" aria-label={t("Active cycles across folders", "Активные циклы по папкам")}>
      <div className="cy-rail-head">
        <strong>{t("Cycles", "Циклы")}</strong>
        {activeRuns.length > 0 && (
          <button type="button" className="cy-danger" onClick={() => void stopAllCycles()}>
            {t("Stop all", "Стоп всех")}
          </button>
        )}
      </div>
      <ul>
        {ordered.map(r => {
          const running = !isTerminalCycle(r.state);
          const needsOwner = running && waitingForDecision(r);
          return (
            <li key={r.cycle} data-folder={r.folderId} data-cycle={r.cycle}>
              <div className="cy-inbox-task">
                <span><strong>{r.folderName || r.folderId}</strong> · {displayStatusLabel(deriveDisplayStatus(r), language)} ({t(`step ${r.step}`, `шаг ${r.step}`)})</span>
                <p>{r.goal}</p>
                {needsOwner && <div role="status">
                  <strong>{t("Needs your decision", "Нужно ваше решение")}</strong>
                  {r.pendingQuestions.length > 0 && <span> · {t("Questions", "Вопросы")}: {r.pendingQuestions.length} · {r.pendingQuestions[0]?.text}</span>}
                  {r.pendingPermission && <span> · {r.pendingPermission.action}</span>}
                  {r.pendingPlan && <span> · {r.pendingPlan.summary}</span>}
                </div>}
                {!running && <section aria-label={t(`Task receipt: ${r.folderName || r.cycle}`, `Итог задачи: ${r.folderName || r.cycle}`)}>
                  <p>{r.summary || r.errorMessage || t("No summary recorded", "Итоговый текст не записан")}</p>
                  <span>{r.stopReason || r.state}{r.partial && ` · ${t("Incomplete", "Неполный результат")}`}</span>
                  {r.effect === "unknown" && <p role="alert">{t("The stopped action's outcome is unknown. Review before repeating it.", "Исход прерванного действия неизвестен. Проверьте его перед повтором.")}</p>}
                  {r.evidence.map(check => <div key={check.check_id}>{check.check_id}: {check.status}{check.exit_code !== null && ` · exit ${check.exit_code}`}</div>)}
                  {r.notChecked.length > 0 && <div>{t("Not checked", "Не проверено")}: {r.notChecked.join(", ")}</div>}
                  {r.limitations?.map((line, index) => <div key={index}>{line}</div>)}
                </section>}
              </div>
              <div className="cy-actions">
                {running && studio && studio.folders.some(folder => folder.id === r.folderId) && <button type="button" onClick={() => {
                  studio.selectFolder(r.folderId);
                  studio.openTab(cycleTabId("cycle-status", r.cycle));
                }}>{needsOwner ? t("Open decision", "Открыть решение") : t("Open task", "Открыть задачу")}</button>}
                {running && <button type="button" onClick={() => void stopCycle(r.cycle, "graceful")}>{t("Stop", "Стоп")}</button>}
              </div>
            </li>
          );
        })}
      </ul>
    </aside>
  );
}
