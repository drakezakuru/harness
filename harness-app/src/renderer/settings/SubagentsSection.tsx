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

const DEFAULT_ROLES: LocalRoleEntry[] = [
  {
    name: "critic-general",
    description: "General read-only quality reviewer",
    model: "",
    readOnly: true,
    injectAgentsMd: true,
    prompt: "ROLE (critic-general): Inspect changed code read-only and emit structured findings.",
  },
  {
    name: "security-auditor",
    description: "Read-only security & injection auditor",
    model: "",
    readOnly: true,
    injectAgentsMd: true,
    prompt: "ROLE (security-auditor): Check path traversal, secret leaks, and permissions read-only.",
  },
  {
    name: "qa-engineer",
    description: "Read-only test gap & edge-case checker",
    model: "",
    readOnly: true,
    injectAgentsMd: true,
    prompt: "ROLE (qa-engineer): Identify missing regression tests and race conditions.",
  },
];

export default function SubagentsSection({
  onSaveRole, scope,
}: {
  scope?: NativeSettingsScope;
  onSaveRole?: (role: LocalRoleEntry) => Promise<void> | void;
}) {
  if (scope) return <NativeSubagents scope={scope} />;
  return <DemoSubagents initialRoles={DEFAULT_ROLES} onSaveRole={onSaveRole} />;
}

function DemoSubagents({ initialRoles, onSaveRole }: { initialRoles: LocalRoleEntry[]; onSaveRole?: (role: LocalRoleEntry) => Promise<void> | void }) {
  const { t } = useI18n();
  const [roles, setRoles] = useState(initialRoles);
  const [selectedName, setSelectedName] = useState<string>(DEFAULT_ROLES[0]!.name);
  const current = roles.find((r) => r.name === selectedName) ?? roles[0]!;
  const [draft, setDraft] = useState<LocalRoleEntry>(current);
  const [status, setStatus] = useState<string | null>(null);

  function pickRole(name: string) {
    setSelectedName(name);
    const found = roles.find((r) => r.name === name);
    if (found) setDraft(found);
    setStatus(null);
  }

  async function saveRole() {
    if (!draft.name.trim()) return;
    const cleaned: LocalRoleEntry = { ...draft, name: draft.name.trim() };
    setRoles((prev) => {
      const idx = prev.findIndex((r) => r.name === cleaned.name);
      return idx >= 0 ? prev.map((r, i) => (i === idx ? cleaned : r)) : [...prev, cleaned];
    });
    setSelectedName(cleaned.name);
    await onSaveRole?.(cleaned);
    setStatus(t("Saved role configuration.", "Конфигурация роли сохранена."));
  }

  function deleteRole(name: string) {
    setRoles((prev) => {
      const next = prev.filter((r) => r.name !== name);
      if (next.length > 0 && selectedName === name) {
        setSelectedName(next[0]!.name);
        setDraft(next[0]!);
      }
      return next;
    });
    setStatus(t("Deleted role from local list.", "Роль удалена из локального списка."));
  }

  return (
    <div className="ss-stack">
      <div className="ss-row ss-card">
        <label htmlFor="subagent-select">{t("Role", "Роль")}</label>
        <select
          id="subagent-select"
          className="ss-input"
          value={selectedName}
          onChange={(e) => pickRole(e.currentTarget.value)}
        >
          {roles.map((r) => (
            <option key={r.name} value={r.name}>
              {r.name}
            </option>
          ))}
        </select>
        <button
          type="button"
          className="ss-button"
          onClick={() => {
            const fresh: LocalRoleEntry = {
              name: `custom-role-${roles.length + 1}`,
              description: "Custom read-only subagent",
              model: "",
              readOnly: true,
              injectAgentsMd: true,
              prompt: "ROLE (custom): Inspect carefully without writing.",
            };
            setRoles((p) => [...p, fresh]);
            setSelectedName(fresh.name);
            setDraft(fresh);
          }}
        >
          {t("New role", "Новая роль")}
        </button>
      </div>

      <div className="ss-card ss-stack">
        <label>
          <span>{t("Name", "Имя")}</span>
          <input
            type="text"
            className="ss-input"
            aria-label={t("Role name", "Имя роли")}
            value={draft.name}
            onChange={(e) => setDraft({ ...draft, name: e.currentTarget.value })}
          />
        </label>
        <label>
          <span>{t("Model override", "Модель роли")}</span>
          <input
            type="text"
            className="ss-input"
            aria-label={t("Role model", "Модель роли")}
            value={draft.model}
            placeholder={t("Inherit project/main model", "Наследовать модель проекта/основную")}
            onChange={(e) => setDraft({ ...draft, model: e.currentTarget.value })}
          />
        </label>
        <label className="ss-check">
          <input
            type="checkbox"
            checked={draft.readOnly}
            onChange={(e) => setDraft({ ...draft, readOnly: e.currentTarget.checked })}
          />
          <span>{t("Read-only tools floor", "Только инструменты чтения (read-only)")}</span>
        </label>
        <label className="ss-check">
          <input
            type="checkbox"
            checked={draft.injectAgentsMd}
            onChange={(e) => setDraft({ ...draft, injectAgentsMd: e.currentTarget.checked })}
          />
          <span>{t("Inject AGENTS.md", "Подключать AGENTS.md")}</span>
        </label>
        <label>
          <span>{t("Prompt", "Промпт")}</span>
          <textarea
            rows={4}
            className="ss-input"
            aria-label={t("Role prompt", "Промпт роли")}
            value={draft.prompt}
            onChange={(e) => setDraft({ ...draft, prompt: e.currentTarget.value })}
          />
        </label>
        <div className="ss-row">
          <button type="button" className="ss-button" onClick={() => void saveRole()}>
            {t("Save role", "Сохранить роль")}
          </button>
          <button
            type="button"
            className="ss-button"
            disabled={roles.length <= 1}
            onClick={() => deleteRole(selectedName)}
          >
            {t("Delete role", "Удалить роль")}
          </button>
        </div>
        {status && (
          <p role="status" className="ss-detail">
            {status}
          </p>
        )}
      </div>
    </div>
  );
}


const NO_ROLES: LocalRoleEntry[] = [];
function NativeSubagents({ scope }: { scope: NativeSettingsScope }) {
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
