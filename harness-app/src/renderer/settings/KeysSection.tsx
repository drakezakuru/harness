// Settings → Клавиши: the shortcuts the studio shell handles (read-only reference).
import { useMessage, type MessageKey } from "../i18n";
import { SettingGroup, SettingRow } from "./ui/controls";

const SHORTCUTS: ReadonlyArray<{ keys: string; label: MessageKey; hint: MessageKey }> = [
  { keys: "Ctrl+N", label: "settings.keys.newTask", hint: "settings.keys.newTaskHint" },
  { keys: "Ctrl+K", label: "settings.keys.palette", hint: "settings.keys.paletteHint" },
  { keys: "Ctrl+,", label: "settings.keys.settings", hint: "settings.keys.settingsHint" },
  { keys: "Ctrl+B", label: "settings.keys.sidebar", hint: "settings.keys.sidebarHint" },
  { keys: "Ctrl+J", label: "settings.keys.pane", hint: "settings.keys.paneHint" },
  { keys: "Esc", label: "settings.keys.back", hint: "settings.keys.backHint" },
];

export default function KeysSection() {
  const msg = useMessage();
  return (
    <SettingGroup label={msg("settings.keys.title")}>
      {SHORTCUTS.map((s) => (
        <SettingRow key={s.keys} title={msg(s.label)} description={msg(s.hint)}>
          <kbd className="sx-kbd">{s.keys}</kbd>
        </SettingRow>
      ))}
    </SettingGroup>
  );
}
