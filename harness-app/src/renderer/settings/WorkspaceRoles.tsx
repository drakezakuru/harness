// Project (workspace) roles kept from the 0.1.4.5 settings: list the folder's roles and save a new read-only
// workspace override through `roles.save`. User templates live in «Субагенты» above (IPC `subagents.*`).
import { useState } from "react";
import { useI18n } from "../i18n";
import { displayError, SettingsInventoryStatus, useSettingsItems, type NativeSettingsScope } from "./nativeSettings";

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
  const inventory = useSettingsItems(scope, "subagents", NO_ROLES);
  const [selected, setSelected] = useState("");
  const [savedNames, setSavedNames] = useState<string[]>([]);
  const role = inventory.items.find(row => row.name === selected) ?? inventory.items[0];
  const names = new Set([...inventory.items.map(row => row.name), ...savedNames]);
  return <div className="ss-stack">
    <SettingsInventoryStatus {...inventory} empty={!inventory.items.length} />
    {role && <>
      <label className="ss-row ss-card"><span>{t("Role", "Роль")}</span><select className="ss-input" value={role.name} onChange={e => setSelected(e.currentTarget.value)}>
        {inventory.items.map(row => <option key={row.name}>{row.name}</option>)}
      </select></label>
    </>}
    {scope.folderId && !inventory.loading && !inventory.error && <NativeRoleEditor key={role?.name ?? "new"} scope={scope} role={role} names={names} onSaved={name => setSavedNames(prev => [...prev, name])} />}
  </div>;
}

// Workspace roles have metadata the inventory does not expose. Save a new, explicit workspace
// override rather than silently rewriting the source role (and dropping unexposed fields).
function NativeRoleEditor({ scope, role, names, onSaved }: { scope: NativeSettingsScope; role?: LocalRoleEntry; names: ReadonlySet<string>; onSaved: (name: string) => void }) {
  const { t } = useI18n();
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
  return <div className="ss-card ss-stack">
    {role && <><p className="ss-detail">{role.description}</p>
    <p className="ss-detail">{role.readOnly ? t("Read-only", "Только чтение") : t("Allows edits", "Разрешает правки")} · {role.model || t("Inherits model", "Наследует модель")} · {role.injectAgentsMd ? t("Includes AGENTS.md", "Подключает AGENTS.md") : t("Does not include AGENTS.md", "Не подключает AGENTS.md")}</p></>}
    <p className="ss-detail">{t("Use a new name to save a read-only workspace role.", "Укажите новое имя для роли проекта только для чтения.")}</p>
    <label>{t("Workspace role name", "Имя роли проекта")} <input type="text" className="ss-input" value={name} disabled={busy} onChange={e => setName(e.currentTarget.value)} /></label>
    <label>{t("Role prompt", "Промпт роли")} <textarea rows={4} className="ss-input" value={prompt} disabled={busy} onChange={e => setPrompt(e.currentTarget.value)} /></label>
    <div className="ss-row"><button type="button" className="ss-button" disabled={busy || !valid} onClick={() => void save()}>{t("Save role", "Сохранить роль")}</button></div>
    {feedback && <p role={feedback.error ? "alert" : "status"}>{feedback.text}</p>}
  </div>;
}
