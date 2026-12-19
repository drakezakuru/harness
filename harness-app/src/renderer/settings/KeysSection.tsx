// Settings → Клавиши: the shortcuts the studio shell handles (read-only reference).
import { useI18n } from "../i18n";
import { SettingGroup, SettingRow } from "./ui/controls";

const SHORTCUTS: ReadonlyArray<{ keys: string; label: [string, string]; hint: [string, string] }> = [
  { keys: "Ctrl+N", label: ["New task", "Новая задача"], hint: ["Opens an empty task", "Открывает пустую задачу"] },
  { keys: "Ctrl+K", label: ["Command palette", "Палитра команд"], hint: ["Search actions and tasks", "Поиск действий и задач"] },
  { keys: "Ctrl+,", label: ["Settings", "Настройки"], hint: ["Opens this window mode", "Открывает этот режим окна"] },
  { keys: "Ctrl+B", label: ["Sidebar", "Боковая панель"], hint: ["Show or hide the task list", "Показать или скрыть список задач"] },
  { keys: "Ctrl+J", label: ["Right panel", "Правая панель"], hint: ["Show or hide the panel", "Показать или скрыть панель"] },
  { keys: "Esc", label: ["Back", "Назад"], hint: ["Closes a menu, a dialog or the settings", "Закрывает меню, диалог или настройки"] },
];

export default function KeysSection() {
  const { t } = useI18n();
  return (
    <SettingGroup label={t("Keyboard shortcuts", "Сочетания клавиш")}>
      {SHORTCUTS.map((s) => (
        <SettingRow key={s.keys} title={t(...s.label)} description={t(...s.hint)}>
          <kbd className="sx-kbd">{s.keys}</kbd>
        </SettingRow>
      ))}
    </SettingGroup>
  );
}
