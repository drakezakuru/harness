// «Сохранить как пресет» (mock-up `preset`, W046-04). Lazy chunk: loaded only when the dialog opens.
// Saves through IPC `presets.save` → `sqwidix presets save`; key material is never part of the request.
import { useId, useLayoutEffect, useRef, useState, type FormEvent } from "react";
import { MAX_PRESET_NAME_CHARS, parsePresetName, type PresetLayer } from "../../shared/presets";
import { useMessage, type MessageKey } from "../i18n";
import { useStudio } from "../studio";
import { Icon } from "../settings/ui/icons";
import { Toggle } from "../settings/ui/controls";
import { fill } from "../settings/ui/i18n";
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

type LayerRow = { id: PresetLayer; title: MessageKey; desc: MessageKey };
const LAYER_ROWS: readonly LayerRow[] = [
  { id: "conversation", title: "presets.layer.conversationTitle", desc: "presets.layer.conversationHint" },
  { id: "instructions", title: "presets.layer.instructionsTitle", desc: "presets.layer.instructionsHint" },
  { id: "settings", title: "presets.layer.settingsTitle", desc: "presets.layer.settingsHint" },
  { id: "files", title: "presets.layer.filesTitle", desc: "presets.layer.filesHint" },
  { id: "desktop", title: "presets.layer.desktopTitle", desc: "presets.layer.desktopHint" },
];

export default function SavePresetDialog({ sessionId, turn, open, onClose, defaultName = "", onSaved }: SavePresetDialogProps) {
  const msg = useMessage();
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
  try { parsePresetName(name); } catch { nameError = name.trim() ? fill(msg("presets.dialog.nameError"), { max: MAX_PRESET_NAME_CHARS }) : null; }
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
        <h3 id={`${uid}-t`}>{msg("presets.dialog.title")}</h3>
        <p className="sx-modal-sub" id={`${uid}-d`}>{msg("presets.dialog.lead")}</p>
        <div className="sx-field">
          <label htmlFor={`${uid}-name`}>{msg("presets.dialog.name")}</label>
          <input id={`${uid}-name`} className="sx-input" value={name} maxLength={MAX_PRESET_NAME_CHARS + 10} autoFocus
            aria-invalid={nameError ? true : undefined} aria-describedby={nameError ? `${uid}-ne` : undefined}
            onChange={(e) => setName(e.currentTarget.value)} />
          {nameError && <p className="sx-field-error" id={`${uid}-ne`}>{nameError}</p>}
        </div>
        <div className="sx-field">
          <label htmlFor={`${uid}-turn`}>{msg("presets.dialog.turn")}</label>
          <div className="sx-select-wrap">
            <select id={`${uid}-turn`} className="sx-input sx-select" value={atTurn ?? "current"} disabled={!current}
              onChange={(e) => setAtTurn(e.currentTarget.value === "current" ? current : Number(e.currentTarget.value))}>
              {current ? turns.map((n) => (
                <option key={n} value={n === current ? "current" : n}>
                  {n === current ? fill(msg("presets.dialog.turnCurrent"), { n, total: current }) : fill(msg("presets.dialog.turnN"), { n })}
                </option>
              )) : <option value="current">{msg("presets.dialog.turnCurrentOnly")}</option>}
            </select>
            <Icon name="chev" size={14} className="sx-select-chev" />
          </div>
        </div>
        <div className="sx-field sx-field-tight"><span className="sx-label">{msg("presets.dialog.what")}</span></div>
        <div className="sx-group sx-layers" role="group" aria-label={msg("presets.dialog.what")}>
          {LAYER_ROWS.map((row) => (
            <div className="sx-row" key={row.id} data-layer={row.id}>
              <div className="sx-row-text">
                <div className="sx-row-title">{msg(row.title)}</div>
                <div className="sx-row-desc">{msg(row.desc)}</div>
              </div>
              <div className="sx-row-control">
                {row.id === "conversation" && (
                  <div className="sx-select-wrap sx-chip-select">
                    <select aria-label={msg("presets.dialog.conversationMode")} value={conversationMode} disabled={!layers.conversation}
                      onChange={(e) => setConversationMode(e.currentTarget.value === "summary" ? "summary" : "full")}>
                      <option value="full">{msg("presets.dialog.inFull")}</option>
                      {/* `--conversation summary` exists in the CLI, but contract 4 (`presets.save`) has no field for it
                          yet (final report, "Needs change outside my ownership"). Offering it here would save "full"
                          while the user chose "summary", so it stays disabled until the bridge carries it. */}
                      <option value="summary" disabled>{msg("presets.dialog.summaryUnavailable")}</option>
                    </select>
                    <Icon name="chev" size={14} className="sx-select-chev" />
                  </div>
                )}
                <Toggle checked={layers[row.id]} label={msg(row.title)}
                  onChange={(next) => setLayers((prev) => ({ ...prev, [row.id]: next }))} />
              </div>
            </div>
          ))}
        </div>
        <div className="sx-keys-note" role="note">
          <Icon name="shield" size={14} />
          <span>{msg("presets.dialog.keysNote")}<span className="sx-mono">env:NAME</span>.</span>
        </div>
        {error && <p className="sx-field-error" role="alert">{error}</p>}
        <div className="sx-modal-acts">
          <button type="button" className="sx-btn sx-btn-s" onClick={onClose} disabled={busy}>{msg("settings.common.cancel")}</button>
          <button type="submit" className="sx-btn sx-btn-p" disabled={!canSave}>{msg("presets.dialog.save")}</button>
        </div>
      </form>
    </dialog>
  );
}
