import { useId } from "react";
import { UUID_RE } from "../../shared/contract";
import { useOptionalCycle } from "../cycle/store";
import { useI18n } from "../i18n";
import { useModelSetup } from "../settings/modelSetup";
import { useStudio } from "../studio";

export default function FirstRunChecklist() {
  const { t } = useI18n();
  const id = useId();
  const studio = useStudio();
  const setup = useModelSetup()?.status;
  const cycle = useOptionalCycle();
  if (!studio.native || !cycle || studio.info?.operations.includes("model.get") !== true) return null;
  const folderReady = UUID_RE.test(studio.folderId ?? "");
  const real = cycle.engineMode === "real";
  const ready = folderReady && setup?.configured && setup.tested;
  if (ready && real && !cycle.statusUnavailable) return null;
  return <section className="hc-setup" aria-labelledby={id}>
    <h3 id={id}>{t("Set up your first real cycle", "Настройте первый реальный цикл")}</h3>
    <ol>
      <li><strong>{t("Choose a project folder", "Выберите папку проекта")}</strong><span>{folderReady ? t("Ready", "Готово") : t("Not selected", "Не выбрана")}</span>
        {!folderReady && <button type="button" onClick={() => void studio.chooseFolder()}>{t("Choose project folder", "Выбрать рабочую папку")}</button>}</li>
      <li><strong>{t("Save your model provider", "Сохраните провайдера модели")}</strong><span>{setup?.configured ? t("Saved", "Сохранён") : t("Not configured", "Не настроен")}</span>
        {!setup?.configured && <button type="button" onClick={() => studio.openSettings("model")}>{t("Set up provider", "Настроить провайдера")}</button>}</li>
      <li><strong>{t("Test the provider connection", "Проверьте подключение")}</strong><span>{setup?.tested ? t("Passed in this window", "Пройдена в этом окне") : t("Not verified in this window", "В этом окне не проверено")}</span>
        {!setup?.tested && <button type="button" onClick={() => studio.openSettings("model")}>{t("Open model settings", "Открыть настройки модели")}</button>}</li>
    </ol>
    {!real && <p>{t("You can stay in Simulation to explore without calling a model or changing project files.", "В режиме симуляции можно освоиться без вызова модели и изменения файлов проекта.")}</p>}
    {!real && ready && <button type="button" disabled={cycle.busy} onClick={() => cycle.setEngineMode("real")}>{t("Enable real mode", "Включить реальный режим")}</button>}
  </section>;
}