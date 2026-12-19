// Subagent template editor (mock-up `editor`, W046-14). Lazy chunk. Writes through `subagents.save`
// (native confirmation in main, then `sqwidix subagents save --json` → subagent_registry.save_template).
import { useId, useMemo, useState, type FormEvent } from "react";
import { MAX_SUBAGENT_DESCRIPTION_CHARS, MAX_SUBAGENT_TITLE_CHARS, parseSubagentSaveInput, SUBAGENT_MODEL_RE } from "../../shared/subagents";
import { useMessage, type MessageKey } from "../i18n";
import { useStudio } from "../studio";
import {
  categoryRisk, isColor, NEVER_GRANTABLE_TOOLS, slugFor, SUBAGENT_COLORS, TOOL_CATEGORIES, toolsOf,
  type SubagentColor, type SubagentSource, type SubagentTemplate,
} from "./subagentModel";
import Icon from "../components/icons";
import SquidAvatar from "../components/SquidAvatar";
import { Checkbox, SettingGroup, SettingRow, Toggle } from "./ui/controls";

const COLOR_KEYS: Record<SubagentColor, MessageKey> = {
  teal: "settings.editor.color.teal", violet: "settings.editor.color.violet", orange: "settings.editor.color.orange", blue: "settings.editor.color.blue",
  pink: "settings.editor.color.pink", green: "settings.editor.color.green", red: "settings.editor.color.red", yellow: "settings.editor.color.yellow",
};
const DEFAULT_TOOLS = ["read", "grep", "search_text", "code_search", "search_files", "code_map"];

export default function SubagentEditor({ source, template, taken, onClose }: {
  source: SubagentSource;
  template: SubagentTemplate | null;
  taken: ReadonlySet<string>;
  onClose: (changed: boolean) => void;
}) {
  const msg = useMessage();
  const { models } = useStudio();
  const uid = useId();
  const readOnlyView = template?.builtin === true;
  const known = useMemo(() => (template ? toolsOf(template) : new Map()), [template]);
  const [title, setTitle] = useState(template?.title ?? "");
  const [color, setColor] = useState<SubagentColor>(isColor(template?.color) ? template!.color! : "teal");
  const [model, setModel] = useState(template?.model ?? "inherit");
  const [description, setDescription] = useState(template?.description ?? "");
  const [tools, setTools] = useState<Set<string>>(() => new Set(template ? [...known.keys()] : DEFAULT_TOOLS));
  const [prompt, setPrompt] = useState(template?.prompt ?? "");
  const [injectAgentsMd, setInject] = useState(template?.injectAgentsMd ?? true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const modelOptions = useMemo(() => {
    const ids = new Set((models ?? []).filter((m) => SUBAGENT_MODEL_RE.test(m) && m !== "inherit"));
    if (model !== "inherit") ids.add(model);
    return [...ids];
  }, [models, model]);

  const toggleCategory = (tools: readonly string[], on: boolean) => setTools((prev) => {
    const next = new Set(prev);
    for (const tool of tools) { if (on) next.add(tool); else next.delete(tool); }
    return next;
  });
  const writes = TOOL_CATEGORIES.some((cat) => categoryRisk(cat, known) === "write" && cat.tools.some((tool) => tools.has(tool)));
  const name = title.trim();
  const canSave = !readOnlyView && !busy && name !== "" && prompt.trim() !== "";

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!canSave) return;
    setBusy(true); setError(null);
    try {
      const slug = template?.slug ?? slugFor(name, taken);
      const input = {
        slug, title: name, description: description.trim(), color, model,
        tools: [...tools].filter((tool) => !NEVER_GRANTABLE_TOOLS.includes(tool)).sort(),
        readOnly: !writes, injectAgentsMd, prompt,
      };
      parseSubagentSaveInput(input);
      const saved = await source.save({ ...input, ...(template ? { enabled: template.enabled !== false } : {}) });
      if (saved) onClose(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    if (!template || readOnlyView || busy) return;
    setBusy(true); setError(null);
    try {
      if (await source.remove(template.slug)) onClose(true);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const riskLabel = (risk: "write" | "network" | null) =>
    risk === "write" ? msg("settings.editor.riskWrite") : risk === "network" ? msg("settings.editor.riskNetwork") : undefined;

  return (
    <form className="sx-editor" onSubmit={(e) => void save(e)} aria-labelledby={`${uid}-crumb`}>
      <nav className="sx-crumbs" id={`${uid}-crumb`} aria-label={msg("settings.editor.breadcrumbs")}>
        <button type="button" className="sx-link sx-crumb-back" onClick={() => onClose(false)}>{msg("settings.page.subagents")}</button>
        <Icon name="right" size={14} />
        <b>{template ? template.title : msg("settings.editor.newSubagent")}</b>
      </nav>
      {readOnlyView && <p className="sx-muted" role="note">{msg("settings.editor.builtinReadOnly")}</p>}
      <fieldset className="sx-editor-fields" disabled={readOnlyView || busy}>
        <div className="sx-editor-top">
          <div className="sx-field">
            <label htmlFor={`${uid}-name`}>{msg("settings.editor.name")}</label>
            <input id={`${uid}-name`} className="sx-input" value={title} maxLength={MAX_SUBAGENT_TITLE_CHARS}
              onChange={(e) => setTitle(e.currentTarget.value)} />
          </div>
          <div className="sx-field">
            <span className="sx-label" id={`${uid}-color`}>{msg("settings.editor.color")}</span>
            <div className="sx-colors" role="radiogroup" aria-labelledby={`${uid}-color`}>
              {SUBAGENT_COLORS.map((c) => (
                <button key={c} type="button" role="radio" aria-checked={c === color} aria-label={msg(COLOR_KEYS[c])}
                  title={msg(COLOR_KEYS[c])} className="sx-color" data-on={c === color || undefined} onClick={() => setColor(c)}>
                  <SquidAvatar color={c} size={24} />
                </button>
              ))}
            </div>
          </div>
          <div className="sx-field">
            <label htmlFor={`${uid}-model`}>{msg("settings.editor.model")}</label>
            <div className="sx-select-wrap">
              <select id={`${uid}-model`} className="sx-input sx-select" value={model} onChange={(e) => setModel(e.currentTarget.value)}>
                <option value="inherit">{msg("settings.editor.modelInherit")}</option>
                {modelOptions.map((m) => <option key={m} value={m}>{m}</option>)}
              </select>
              <Icon name="chev" size={14} className="sx-select-chev" />
            </div>
          </div>
        </div>
        <div className="sx-field">
          <label htmlFor={`${uid}-desc`}>{msg("settings.editor.description")}</label>
          <p className="sx-field-hint" id={`${uid}-desc-h`}>{msg("settings.editor.descriptionHint")}</p>
          <input id={`${uid}-desc`} className="sx-input" value={description} maxLength={MAX_SUBAGENT_DESCRIPTION_CHARS}
            aria-describedby={`${uid}-desc-h`} onChange={(e) => setDescription(e.currentTarget.value)} />
        </div>
        <div className="sx-field">
          <span className="sx-label" id={`${uid}-tools`}>{msg("settings.editor.tools")}</span>
          <div className="sx-toolsgrid" role="group" aria-labelledby={`${uid}-tools`}>
            {TOOL_CATEGORIES.map((cat) => (
              <Checkbox key={cat.id} label={msg(cat.labelKey)} risk={riskLabel(categoryRisk(cat, known))}
                checked={cat.tools.some((tool) => tools.has(tool))} onChange={(on) => toggleCategory(cat.tools, on)} />
            ))}
            <Checkbox label={msg("settings.tool.spawn")} checked={false} disabled onChange={() => {}} title={msg("settings.editor.noSpawnTitle")} />
          </div>
        </div>
        <div className="sx-field">
          <label htmlFor={`${uid}-prompt`}>{msg("settings.editor.prompt")}</label>
          <textarea id={`${uid}-prompt`} className="sx-input" rows={4} value={prompt} onChange={(e) => setPrompt(e.currentTarget.value)} />
        </div>
        <SettingGroup>
          <SettingRow title={msg("settings.editor.injectAgentsMd")} description={msg("settings.editor.injectAgentsMdHint")}>
            <Toggle checked={injectAgentsMd} onChange={setInject} label={msg("settings.editor.injectAgentsMd")} disabled={readOnlyView || busy} />
          </SettingRow>
        </SettingGroup>
      </fieldset>
      {error && <p className="sx-error" role="alert">{error}</p>}
      <div className="sx-editor-acts">
        {template && !readOnlyView && (
          <button type="button" className="sx-btn sx-btn-g" onClick={() => void remove()} disabled={busy}><Icon name="trash" size={14} />{msg("settings.common.delete")}</button>
        )}
        <span className="sx-editor-acts-r">
          <button type="button" className="sx-btn sx-btn-s" onClick={() => onClose(false)} disabled={busy}>{msg("settings.common.cancel")}</button>
          {!readOnlyView && <button type="submit" className="sx-btn sx-btn-p" disabled={!canSave}>{msg("settings.common.save")}</button>}
        </span>
      </div>
    </form>
  );
}
