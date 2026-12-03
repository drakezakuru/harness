import { useI18n } from "../i18n";
import { useStudio } from "../studio";
import { useOptionalCycle } from "../cycle/store";
import { isTerminalCycle } from "../cycle/reducer";
import { ResourcesSection } from "./ModelsPolicySection";
import { WorkspacesSection } from "./NodesOpsSection";

export default function GeneralSection() {
  const { t } = useI18n();
  const { client, openSettings } = useStudio();
  const cycle = useOptionalCycle();
  return (
    <>
      <h4 className="ss-subtitle">{t("Project folders", "Папки проектов")}</h4>
      <WorkspacesSection />
      {client && cycle && <>
        <h4 className="ss-subtitle">{t("Cycle engine", "Движок циклов")}</h4>
        <div className="ss-row ss-card">
          <div><label className="ss-check"><input type="checkbox" checked={cycle.engineMode === "real"} disabled={cycle.busy || (cycle.engineMode === "real" && cycle.runs.some(run => !isTerminalCycle(run.state)))} onChange={e => cycle.setEngineMode(e.currentTarget.checked ? "real" : "fake")} />
            <span>{t("Use real cycles", "Использовать реальные циклы")}</span></label>
            <p className="ss-detail">{t("Simulation does not call a model or run project commands. Real mode uses the local agent engine and your provider; it may change files after approval.", "Симуляция не вызывает модель и не запускает команды проекта. Реальный режим использует локальный движок и вашего провайдера; после разрешения файлы могут измениться.")}</p></div>
          <button type="button" className="ss-button" onClick={() => openSettings("model")}>{t("Configure model", "Настроить модель")}</button>
        </div>
      </>}
      <h4 className="ss-subtitle">{t("Desktop Resources", "Ресурсы приложения")}</h4>
      <ResourcesSection />
    </>
  );
}
