import { useId, useState, type FormEvent } from "react";
import { Plus, Trash2 } from "lucide-react";
import { useI18n } from "../i18n";
import { useStudio } from "../studio";
import { useOptionalCycle } from "../cycle/store";
import { isTerminalCycle } from "../cycle/reducer";
import { ResourcesSection } from "./ModelsPolicySection";
import { WorkspacesSection } from "./NodesOpsSection";

export default function GeneralSection() {
  const { t } = useI18n();
  const { client, openSettings, backends } = useStudio();
  const cycle = useOptionalCycle();
  const uid = useId();

  const [flagName, setFlagName] = useState("");
  const [flagValue, setFlagValue] = useState("true");
  const [autoName, setAutoName] = useState("");
  const [autoSchedule, setAutoSchedule] = useState("0 9 * * 1-5");
  const [autoPrompt, setAutoPrompt] = useState("");

  function handleAddFlag(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!backends) return;
    const trimmed = flagName.trim();
    if (!trimmed) return;
    const rawVal = flagValue.trim();
    const parsed = rawVal === "true" ? true : rawVal === "false" ? false : rawVal !== "" && !Number.isNaN(Number(rawVal)) ? Number(rawVal) : rawVal;
    backends.setCustomFlag(trimmed, parsed);
    setFlagName("");
  }

  function handleAddAutomation(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!backends) return;
    const ok = backends.addScopedAutomation({
      name: autoName,
      schedule: autoSchedule,
      prompt: autoPrompt,
      enabled: true,
    });
    if (ok) {
      setAutoName("");
      setAutoPrompt("");
    }
  }

  const customFlags = backends ? Object.entries(backends.activeScope.settings.customFlags) : [];
  const automations = backends ? backends.activeScope.automations : [];

  return (
    <>
      <h4 className="sx-subtitle">{t("Project folders", "Папки проектов")}</h4>
      <WorkspacesSection />
      {client && cycle && <>
        <h4 className="sx-subtitle">{t("Cycle engine", "Движок циклов")}</h4>
        <div className="sx-s-row sx-card">
          <div><label className="sx-s-check"><input type="checkbox" checked={cycle.engineMode === "real"} disabled={cycle.busy || (cycle.engineMode === "real" && cycle.runs.some(run => !isTerminalCycle(run.state)))} onChange={e => cycle.setEngineMode(e.currentTarget.checked ? "real" : "fake")} />
            <span>{t("Use real cycles", "Использовать реальные циклы")}</span></label>
            <p className="sx-detail">{t("Simulation does not call a model or run project commands. Real mode uses the local agent engine and your provider; it may change files after approval.", "Симуляция не вызывает модель и не запускает команды проекта. Реальный режим использует локальный движок и вашего провайдера; после разрешения файлы могут измениться.")}</p></div>
          <button type="button" className="sx-button" onClick={() => openSettings("model")}>{t("Configure model", "Настроить модель")}</button>
        </div>
      </>}
      <h4 className="sx-subtitle">{t("Desktop Resources", "Ресурсы приложения")}</h4>
      <ResourcesSection />
      {backends && (
        <section aria-label={t("Backend custom flags", "Флаги бэкенда")}>
          <h4 className="sx-subtitle">
            {t("Backend flags", "Флаги бэкенда")} · {backends.activeBackend.id}
          </h4>
          <div className="sx-card sx-stack">
            <form className="sx-s-row sx-inline-form" onSubmit={handleAddFlag}>
              <input
                type="text"
                aria-label={t("Flag name", "Имя флага")}
                className="sx-s-input"
                placeholder={t("Flag name (e.g. strictSandbox)", "Имя флага (напр. strictSandbox)")}
                value={flagName}
                onChange={(e) => setFlagName(e.currentTarget.value)}
              />
              <input
                type="text"
                aria-label={t("Flag value", "Значение флага")}
                className="sx-s-input"
                placeholder="true"
                value={flagValue}
                onChange={(e) => setFlagValue(e.currentTarget.value)}
              />
              <button type="submit" className="sx-button">
                <Plus size={14} aria-hidden="true" />
                {t("Set flag", "Задать флаг")}
              </button>
            </form>
            {customFlags.length === 0 ? (
              <p className="sx-detail sx-row-pad">
                {t("No custom flags set for this backend.", "Для этого бэкенда пользовательские флаги не заданы.")}
              </p>
            ) : (
              customFlags.map(([name, value]) => (
                <div key={name} className="sx-s-row">
                  <div>
                    <strong>{name}</strong>
                    <span className="sx-tag">{String(value)}</span>
                  </div>
                  <div className="sx-s-row">
                    {typeof value === "boolean" && (
                      <button
                        type="button"
                        className="sx-button"
                        onClick={() => backends.setCustomFlag(name, !value)}
                      >
                        {value ? t("Disable flag", "Выключить") : t("Enable flag", "Включить")}
                      </button>
                    )}
                    <button
                      type="button"
                      className="sx-button sx-icon-button"
                      aria-label={t(`Remove flag ${name}`, `Удалить флаг ${name}`)}
                      onClick={() => backends.setCustomFlag(name, undefined)}
                    >
                      <Trash2 size={14} aria-hidden="true" />
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
        </section>
      )}
      {backends && (
        <section aria-label={t("Backend automations", "Автоматизации бэкенда")}>
          <h4 className="sx-subtitle">
            {t("Backend automations", "Автоматизации бэкенда")} · {backends.activeBackend.id}
          </h4>
          <div className="sx-card sx-stack">
            <form className="sx-automation-form" onSubmit={handleAddAutomation}>
              <div className="sx-backend-form-grid">
                <label className="sx-backend-field" htmlFor={`${uid}-auto-name`}>
                  <span>{t("Automation name", "Название автоматизации")}</span>
                  <input
                    id={`${uid}-auto-name`}
                    type="text"
                    aria-label={t("Automation name", "Название автоматизации")}
                    className="sx-s-input"
                    placeholder={t("Nightly review", "Ночной обзор")}
                    value={autoName}
                    onChange={(e) => setAutoName(e.currentTarget.value)}
                  />
                </label>
                <label className="sx-backend-field" htmlFor={`${uid}-auto-schedule`}>
                  <span>{t("Automation schedule", "Расписание автоматизации")}</span>
                  <input
                    id={`${uid}-auto-schedule`}
                    type="text"
                    aria-label={t("Automation schedule", "Расписание автоматизации")}
                    className="sx-s-input"
                    placeholder="0 9 * * 1-5"
                    value={autoSchedule}
                    onChange={(e) => setAutoSchedule(e.currentTarget.value)}
                  />
                </label>
                <label className="sx-backend-field" htmlFor={`${uid}-auto-prompt`}>
                  <span>{t("Automation prompt", "Промпт автоматизации")}</span>
                  <input
                    id={`${uid}-auto-prompt`}
                    type="text"
                    aria-label={t("Automation prompt", "Промпт автоматизации")}
                    className="sx-s-input"
                    placeholder={t("Summarize pending diffs", "Подвести итог изменений")}
                    value={autoPrompt}
                    onChange={(e) => setAutoPrompt(e.currentTarget.value)}
                  />
                </label>
              </div>
              <div className="sx-actions">
                <button type="submit" className="sx-button">
                  <Plus size={14} aria-hidden="true" />
                  {t("Add automation", "Добавить автоматизацию")}
                </button>
              </div>
            </form>
            {automations.length === 0 ? (
              <p className="sx-detail sx-row-pad">
                {t("No automations configured for this backend.", "Для этого бэкенда автоматизации не настроены.")}
              </p>
            ) : (
              automations.map((rule) => (
                <div key={rule.id} className="sx-s-row">
                  <div>
                    <strong>{rule.name}</strong> <span className="sx-tag">{rule.schedule}</span>
                    {rule.prompt && <p className="sx-detail">{rule.prompt}</p>}
                  </div>
                  <div className="sx-s-row">
                    <button
                      type="button"
                      className="sx-button"
                      aria-pressed={rule.enabled}
                      onClick={() => backends.toggleScopedAutomation(rule.id)}
                    >
                      {rule.enabled ? t("Automation enabled", "Включена") : t("Automation paused", "На паузе")}
                    </button>
                    <button
                      type="button"
                      className="sx-button sx-icon-button"
                      aria-label={t(`Remove automation ${rule.name}`, `Удалить автоматизацию ${rule.name}`)}
                      onClick={() => backends.removeScopedAutomation(rule.id)}
                    >
                      <Trash2 size={14} aria-hidden="true" />
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
        </section>
      )}
    </>
  );
}
