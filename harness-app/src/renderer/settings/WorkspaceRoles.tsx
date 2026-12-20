// Project (workspace) roles kept from the 0.1.4.5 settings: the folder's role files (`roles/`, `.harness/roles/`)
// and saving a new read-only workspace override through `roles.save`. They are files of the project, not the
// launch form: contract 4 `cycle.start` has no role field. User templates live in «Субагенты» (IPC `subagents.*`).
import { useState } from "react";
import { useI18n, useMessage } from "../i18n";
import { displayError, SettingsInventoryStatus, useSettingsItems, type NativeSettingsScope } from "./nativeSettings";
import { SettingGroup, SettingRow } from "./ui/controls";

export interface LocalRoleEntry {
  name: string;
  description: string;
  model: string;
  readOnly: boolean;
  injectAgentsMd: boolean;
  prompt: string;
}

const NO_ROLES: LocalRoleEntry[] = [];
export default function WorkspaceRoles({ scope }: { scope: NativeSettingsScope }) {
  const { t } = useI18n();
  const msg = useMessage();
  const inventory = useSettingsItems(scope, "subagents", NO_ROLES);
  const [selected, setSelected] = useState("");
  const [savedNames, setSavedNames] = useState<string[]>([]);
  const role = inventory.items.find(row => row.name === selected) ?? inventory.items[0];
  const names = new Set([...inventory.items.map(row => row.name), ...savedNames]);
  return <div className="sx-stack">
    <SettingsInventoryStatus {...inventory} empty={!inventory.items.length} />
    {role && <SettingGroup label={msg("settings.roles.files")}>
      <SettingRow title={role.description || role.name}
        description={`${role.readOnly ? t("Read-only", "Только чтение") : t("Allows edits", "Разрешает правки")} · ${role.model || t("Inherits model", "Наследует модель")} · ${role.injectAgentsMd ? t("Includes AGENTS.md", "Подключает AGENTS.md") : t("Does not include AGENTS.md", "Не подключает AGENTS.md")}`}>
        <select className="sx-s-input sx-role-select" aria-label={msg("settings.roles.file")} value={role.name} onChange={e => setSelected(e.currentTarget.value)}>
          {inventory.items.map(row => <option key={row.name}>{row.name}</option>)}
        </select>
      </SettingRow>
    </SettingGroup>}
    {scope.folderId && !inventory.loading && !inventory.error && <NativeRoleEditor key={role?.name ?? "new"} scope={scope} role={role} names={names} onSaved={name => setSavedNames(prev => [...prev, name])} />}
  </div>;
}

// Workspace roles have metadata the inventory does not expose. Save a new, explicit workspace
// override rather than silently rewriting the source role (and dropping unexposed fields).
function NativeRoleEditor({ scope, role, names, onSaved }: { scope: NativeSettingsScope; role?: LocalRoleEntry; names: ReadonlySet<string>; onSaved: (name: string) => void }) {
  const { t } = useI18n();
  const msg = useMessage();
  const [name, setName] = useState("");
  const [prompt, setPrompt] = useState(role?.prompt ?? "");
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<{ text: string; error?: boolean } | null>(null);
  const slug = name.trim();
  const valid = /^[a-z0-9][a-z0-9-]{0,47}$/.test(slug) && !names.has(slug) && Boolean(prompt.trim());
  async function save() {
    if (!valid || !scope.folderId || busy) return;
    setFeedback(null); setBusy(true);
    try {
      const roleMarkdown = ["---", `name: ${slug}`, "license: MIT", `description: ${JSON.stringify(role?.description ?? "")}`, "read_only: true",
        "can_ask_user: false", "can_spawn: false", `model: ${role?.model ? JSON.stringify(role.model) : "null"}`, "---", prompt.trim(), ""].join("\n");
      const frame = await scope.client.confirmedFrame("roles.save", { role: slug, roleMarkdown }, scope.folderId);
      if (frame === null) return;
      if (frame.saved !== true) throw new Error(t("The desktop did not confirm the role was saved.", "Приложение не подтвердило сохранение роли."));
      onSaved(slug);
      setName("");
      setFeedback({ text: t("Workspace role saved. Reopen this section to refresh the list.", "Роль проекта сохранена. Откройте раздел заново, чтобы обновить список.") });
    } catch (err) { setFeedback({ text: displayError(err), error: true }); }
    finally { setBusy(false); }
  }
  return <SettingGroup label={msg("settings.roles.new")} className="sx-role-editor">
    <SettingRow title={msg("settings.roles.newTitle")} description={msg("settings.roles.newHint")}>
      <input type="text" className="sx-s-input" aria-label={t("Workspace role name", "Имя роли проекта")} value={name} disabled={busy} onChange={e => setName(e.currentTarget.value)} />
    </SettingRow>
    <div className="sx-role-prompt-row">
      <div className="sx-row-title">{t("Role prompt", "Промпт роли")}</div>
      <textarea rows={4} className="sx-s-input sx-role-prompt" aria-label={t("Role prompt", "Промпт роли")} value={prompt} disabled={busy} onChange={e => setPrompt(e.currentTarget.value)} />
    </div>
    <SettingRow>
      <button type="button" className="sx-btn sx-btn-s" disabled={busy || !valid} onClick={() => void save()}>{t("Save role", "Сохранить роль")}</button>
    </SettingRow>
    {feedback && <p className={feedback.error ? "sx-error" : "sx-muted"} role={feedback.error ? "alert" : "status"}>{feedback.text}</p>}
  </SettingGroup>;
}
