import Icon from "../components/icons";
import { useI18n } from "../i18n";
import type { MenuEntry } from "./MenuPopover";

export function SlashMenu({
  entries,
  selectedIndex,
  onHover,
  onPick,
}: {
  entries: MenuEntry<string>[];
  selectedIndex: number;
  onHover: (idx: number) => void;
  onPick: (entryId: string) => void;
}) {
  const { t } = useI18n();
  return (
    <div className="sq-popover hc-composer-popover hc-slash-menu" role="listbox" aria-label={t("Commands and presets", "Команды и пресеты")}>
      <div className="hc-popover-head">{t("COMMANDS & PRESETS", "КОМАНДЫ И ПРЕСЕТЫ")}</div>
      {entries.map((entry, idx) => (
        <button
          key={entry.id}
          type="button"
          role="option"
          aria-selected={idx === selectedIndex}
          className="sq-menu-item"
          onMouseDown={(e) => e.preventDefault()}
          onMouseEnter={() => onHover(idx)}
          onClick={() => onPick(entry.id)}
        >
          {entry.icon}
          <span>
            <b>{entry.label}{entry.tail && <span className="sq-chip-lvl"> {entry.tail}</span>}</b>
            {entry.description && <small>{entry.description}</small>}
          </span>
        </button>
      ))}
      <div className="sq-menu-hint">{t("Type to filter check presets and commands", "Введите текст для поиска пресетов проверок и команд")}</div>
    </div>
  );
}

export function AtFileMenu({
  files,
  onPick,
}: {
  files: string[];
  onPick: (path: string) => void;
}) {
  const { t } = useI18n();
  return (
    <div className="sq-popover hc-composer-popover hc-at-menu" role="listbox" aria-label={t("Workspace files", "Файлы рабочей папки")}>
      <div className="hc-popover-head">{t("FILES", "ФАЙЛЫ")}</div>
      {files.map((path) => (
        <button
          key={path}
          type="button"
          role="option"
          aria-selected={false}
          className="sq-menu-item"
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => onPick(path)}
        >
          <Icon name="file" />
          <span><b>{path}</b></span>
        </button>
      ))}
    </div>
  );
}
