import { useState } from "react";
import { Check, Folder, FolderOpen, FolderPlus, Info, Monitor, Unlink } from "lucide-react";
import { textFor, useI18n, type Copy } from "../i18n";
import { useStudio } from "../studio";

function ProfileStatus({ info }: { info: ReturnType<typeof useStudio>["info"] }) {
  const { t } = useI18n();
  if (!info) return t("No data", "Нет данных");
  return info.profile === "configured" ? t("Configured", "Настроен") : t("Not configured", "Не настроен");
}

export default function NodesOpsSection() {
  const { info, native } = useStudio();
  const { t } = useI18n();
  return <>
    <h4 className="ss-subtitle">{t("Local diagnostics", "Локальная диагностика")}</h4>
    <dl className="ss-facts ss-card">
      <div><dt>{t("Environment", "Среда")}</dt><dd>{native ? t("Desktop app", "Настольное приложение") : t("Web preview", "Веб-предпросмотр")}</dd></div>
      <div><dt>{t("App version", "Версия приложения")}</dt><dd>{info?.version || t("No data", "Нет данных")}</dd></div>
      <div><dt>{t("Platform", "Платформа")}</dt><dd>{info?.platform || t("No data", "Нет данных")}</dd></div>
      <div><dt>{t("SSH profile", "Профиль SSH")}</dt><dd><ProfileStatus info={info} /></dd></div>
    </dl>
    <div className="ss-note"><Monitor size={19} aria-hidden="true" /><div><h4>{t("No remote checks", "Без удалённых проверок")}</h4>
      <p>{t("The profile shows how this device is configured, not whether it is connected to a server. The studio does not request node or service telemetry.", "Состояние профиля описывает конфигурацию на устройстве, а не связь с сервером. Телеметрия узлов и служб не запрашивается.")}</p>
    </div></div>
  </>;
}

export function WorkspacesSection() {
  const { native, info, folders, folderId, chooseFolder, forgetFolder, selectFolder } = useStudio();
  const { t, language } = useI18n();
  const [choosing, setChoosing] = useState(false);
  const [failure, setFailure] = useState<{detail?: Copy} | null>(null);

  async function choose() {
    setFailure(null); setChoosing(true);
    try { await chooseFolder(detail => setFailure({detail})); }
    catch { setFailure({}); }
    finally { setChoosing(false); }
  }
  const folderListLabel = t("Linked folders", "Привязанные папки");
  return <>
    <div className="ss-section-bar"><h4 className="ss-subtitle">{folderListLabel}</h4>
      {native && <button type="button" className="ss-button" disabled={choosing} onClick={() => void choose()}>
        <FolderPlus size={15} aria-hidden="true" />{choosing ? t("Choosing a folder…", "Выбор папки…") : t("Choose folder", "Выбрать папку")}
      </button>}
    </div>
    {failure && <p role="alert" className="ss-detail ss-picker-error">{t("Could not open the folder picker. Try again.", "Не удалось открыть выбор папки. Попробуйте ещё раз.")}{failure.detail && <> {textFor(failure.detail,language)}</>}</p>}
    {folders.length > 0 ? <ul className="ss-folder-list ss-card" aria-label={folderListLabel}>{folders.map(f => {
      const unlinkLabel = t(`Unlink ${f.name}`, `Отвязать ${f.name}`);
      return <li key={f.id}>
        <button type="button" className="ss-folder-name" aria-label={t(`Select ${f.name}`, `Выбрать ${f.name}`)} aria-pressed={folderId === f.id} onClick={() => selectFolder(f.id)}>
          <Folder size={16} aria-hidden="true" /><span>{f.name}</span>{folderId === f.id && <Check size={15} aria-hidden="true" />}
        </button>
        {native && <button type="button" className="ss-button ss-icon-button" aria-label={unlinkLabel} title={unlinkLabel}
          onClick={() => forgetFolder(f.id)}><Unlink size={15} aria-hidden="true" /></button>}
      </li>;
    })}</ul> : <div className="ss-empty ss-empty-compact"><FolderOpen size={21} aria-hidden="true" /><p>{t("No linked folders.", "Нет привязанных папок.")}</p></div>}
    {!native && <p className="ss-detail">{t("Folder selection and unlinking are available in the desktop app.", "Системный выбор и отвязка папок доступны в настольном приложении.")}</p>}
    <h4 className="ss-subtitle">{t("SSH profile", "Профиль SSH")}</h4>
    <dl className="ss-facts ss-card"><div><dt>{t("Local configuration", "Локальная конфигурация")}</dt><dd><ProfileStatus info={info} /></dd></div></dl>
    <p className="ss-footnote"><Info size={14} aria-hidden="true" />{t("Remote SSH is unavailable. The profile above shows local file configuration only.", "Подключение по SSH недоступно. Выше показано только состояние локальных файлов настроек.")}</p>
  </>;
}
