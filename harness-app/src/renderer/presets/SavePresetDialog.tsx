// «Сохранить как пресет» (mock-up `preset`, W046-04). Lazy chunk: loaded only when the dialog opens.
// Saves through IPC `presets.save` → `sqwidix presets save`; key material is never part of the request.
import { useId, useLayoutEffect, useRef, useState, type FormEvent } from "react";
import { MAX_PRESET_NAME_CHARS, parsePresetName, type PresetLayer } from "../../shared/presets";
import { useI18n } from "../i18n";
import { useStudio } from "../studio";
import { Icon } from "../settings/ui/icons";
import { Toggle } from "../settings/ui/controls";
import { usePresets, type PresetSummary } from "./store";
import "./presets.css";

export interface SavePresetDialogProps {
  /** Source session (`--from`); null/undefined lets the core take the newest local session. */
  sessionId?: string | null;
  /** Number of user turns in the session (1-based, the current one); omitted when unknown. */
  turn?: number;
  open: boolean;
  onClose: () => void;
  defaultName?: string;
  onSaved?: (preset: PresetSummary) => void;
}

type LayerRow = { id: PresetLayer; title: [string, string]; desc: [string, string] };
const LAYER_ROWS: readonly LayerRow[] = [
  { id: "conversation", title: ["Conversation", "Разговор"], desc: ["In full · or as a compact summary", "Полностью · или сжатым резюме"] },
  { id: "instructions", title: ["Instructions", "Инструкции"], desc: ["Role, AGENTS.md, skills, project memory", "Роль, AGENTS.md, скиллы, память проекта"] },
  { id: "settings", title: ["Settings", "Настройки"], desc: ["Model, access mode, time limit, MCP", "Модель, режим доступа, срок, MCP"] },
  { id: "files", title: ["Files", "Файлы"], desc: ["Snapshot of the working folder", "Снимок рабочей папки"] },
  { id: "desktop", title: ["View", "Вид"], desc: ["Theme, panels, language", "Тема, панели, язык"] },
];

export default function SavePresetDialog({ sessionId, turn, open, onClose, defaultName = "", onSaved }: SavePresetDialogProps) {
  const { t } = useI18n();
  const { client } = useStudio();
  const presets = usePresets(client);
  const uid = useId();
  const ref = useRef<HTMLDialogElement>(null);
  const [name, setName] = useState(defaultName);
  const current = turn !== undefined && turn > 0 ? turn : null;
  const [atTurn, setAtTurn] = useState<number | null>(current);
  const [layers, setLayers] = useState<Record<PresetLayer, boolean>>({
    conversation: true, instructions: true, settings: true, files: false, desktop: true,
  });
  const [conversationMode, setConversationMode] = useState<"full" | "summary">("full");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useLayoutEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.open = true;
    } else if (!open && dialog.open) {
      if (typeof dialog.close === "function") dialog.close(); else dialog.open = false;
    }
  }, [open]);

  let nameError: string | null = null;
  try { parsePresetName(name); } catch { nameError = name.trim() ? t(
    `Up to ${MAX_PRESET_NAME_CHARS} characters, without slashes or a leading dot or dash.`,
    `До ${MAX_PRESET_NAME_CHARS} символов, без косой черты и без точки или дефиса в начале.`) : null; }
  const chosen = LAYER_ROWS.map((row) => row.id).filter((id) => layers[id]);
  const canSave = !busy && !nameError && name.trim() !== "" && chosen.length > 0;

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!canSave) return;
    setBusy(true); setError(null);
    try {
      const saved = await presets.save({
        name: name.trim(),
        ...(sessionId ? { sessionId } : {}),
        // `--at` is the 0-based user turn; the current turn is the default and is not sent.
        ...(atTurn !== null && current !== null && atTurn < current ? { turn: atTurn - 1 } : {}),
        layers: chosen,
        ...(layers.files ? { files: "snapshot" as const } : {}),
      });
      onSaved?.(saved);
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const turns = current ? Array.from({ length: current }, (_, i) => current - i) : [];
  return (
    <dialog ref={ref} className="sx-modal sx-preset-dialog sx-root" aria-labelledby={`${uid}-t`} aria-describedby={`${uid}-d`}
      data-escape-owner="preset-dialog"
      onCancel={(e) => { e.preventDefault(); if (!busy) onClose(); }}
      onClick={(e) => { if (e.target === e.currentTarget && !busy) onClose(); }}>
      <form className="sx-modal-body" onSubmit={(e) => void submit(e)}>
        <h3 id={`${uid}-t`}>{t("Save as preset", "Сохранить как пресет")}</h3>
        <p className="sx-modal-sub" id={`${uid}-d`}>{t("A new task can start from this context in any folder.", "Новую задачу можно будет начать с этим контекстом в любой папке.")}</p>
        <div className="sx-field">
          <label htmlFor={`${uid}-name`}>{t("Name", "Название")}</label>
          <input id={`${uid}-name`} className="sx-input" value={name} maxLength={MAX_PRESET_NAME_CHARS + 10} autoFocus
            aria-invalid={nameError ? true : undefined} aria-describedby={nameError ? `${uid}-ne` : undefined}
            onChange={(e) => setName(e.currentTarget.value)} />
          {nameError && <p className="sx-field-error" id={`${uid}-ne`}>{nameError}</p>}
        </div>
        <div className="sx-field">
          <label htmlFor={`${uid}-turn`}>{t("Up to which turn", "До какого хода")}</label>
          <div className="sx-select-wrap">
            <select id={`${uid}-turn`} className="sx-input sx-select" value={atTurn ?? "current"} disabled={!current}
              onChange={(e) => setAtTurn(e.currentTarget.value === "current" ? current : Number(e.currentTarget.value))}>
              {current ? turns.map((n) => (
                <option key={n} value={n === current ? "current" : n}>
                  {n === current ? t(`Current (turn ${n} of ${current})`, `Текущий (ход ${n} из ${current})`) : t(`Turn ${n}`, `Ход ${n}`)}
                </option>
              )) : <option value="current">{t("Current", "Текущий")}</option>}
            </select>
            <Icon name="chev" size={14} className="sx-select-chev" />
          </div>
        </div>
        <div className="sx-field sx-field-tight"><span className="sx-label">{t("What to save", "Что сохранить")}</span></div>
        <div className="sx-group sx-layers" role="group" aria-label={t("What to save", "Что сохранить")}>
          {LAYER_ROWS.map((row) => (
            <div className="sx-row" key={row.id} data-layer={row.id}>
              <div className="sx-row-text">
                <div className="sx-row-title">{t(...row.title)}</div>
                <div className="sx-row-desc">{t(...row.desc)}</div>
              </div>
              <div className="sx-row-control">
                {row.id === "conversation" && (
                  <div className="sx-select-wrap sx-chip-select">
                    <select aria-label={t("Conversation mode", "Режим разговора")} value={conversationMode} disabled={!layers.conversation}
                      onChange={(e) => setConversationMode(e.currentTarget.value === "summary" ? "summary" : "full")}>
                      <option value="full">{t("in full", "полностью")}</option>
                      {/* `--conversation summary` exists in the CLI, but contract 4 (`presets.save`) has no field for it
                          yet (final report, "Needs change outside my ownership"). Offering it here would save "full"
                          while the user chose "summary", so it stays disabled until the bridge carries it. */}
                      <option value="summary" disabled>{t("summary (not available yet)", "резюме (пока недоступно)")}</option>
                    </select>
                    <Icon name="chev" size={14} className="sx-select-chev" />
                  </div>
                )}
                <Toggle checked={layers[row.id]} label={t(...row.title)}
                  onChange={(next) => setLayers((prev) => ({ ...prev, [row.id]: next }))} />
              </div>
            </div>
          ))}
        </div>
        <div className="sx-keys-note" role="note">
          <Icon name="shield" size={14} />
          <span>{t("Keys and tokens are not saved — only references like ", "Ключи и токены не сохраняются — только ссылки вида ")}<span className="sx-mono">env:NAME</span>.</span>
        </div>
        {error && <p className="sx-field-error" role="alert">{error}</p>}
        <div className="sx-modal-acts">
          <button type="button" className="sx-btn sx-btn-s" onClick={onClose} disabled={busy}>{t("Cancel", "Отмена")}</button>
          <button type="submit" className="sx-btn sx-btn-p" disabled={!canSave}>{t("Save preset", "Сохранить пресет")}</button>
        </div>
      </form>
    </dialog>
  );
}
