// Preset cards on the empty screen and the «Пресеты» group in the sidebar (mock-up `empty`).
// Kept small: this module is in the main chunk once the shell mounts it; the save dialog is lazy.
import { useState } from "react";
import { useI18n, useMessage } from "../i18n";
import { useStudio } from "../studio";
import Icon from "../components/icons";
import { describePreset, PresetFolderRequired, presetAge, usePresets, type PresetApplyResult, type PresetSummary } from "./store";

export type PresetApplyHandler = (preset: PresetSummary, result: PresetApplyResult) => void;

export interface PresetCardsProps {
  /** Called after the apply call returns: with the created core session id natively, with `session: null` in the web preview.
   *  The shell only reports the outcome — the Desktop bridge has no way to open that session yet. */
  onApply?: PresetApplyHandler;
  /** Most presets shown; default 4. */
  limit?: number;
}

export interface PresetsSidebarGroupProps {
  onApply?: PresetApplyHandler;
  /** Most presets shown; default 5. */
  limit?: number;
}

function useApply(onApply?: PresetApplyHandler) {
  const { client, folderId } = useStudio();
  const list = usePresets(client);
  const msg = useMessage();
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  async function apply(preset: PresetSummary) {
    if (busy) return;
    setBusy(preset.slug); setError(null);
    try {
      const result = await list.apply(preset.slug, folderId);
      if (result) onApply?.(preset, result);
    } catch (e) {
      setError(e instanceof PresetFolderRequired ? msg("presets.needFolder") : e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  }
  return { list, apply, busy, error };
}

export function PresetCards({ onApply, limit = 4 }: PresetCardsProps) {
  const { language } = useI18n();
  const msg = useMessage();
  const { list, apply, busy, error } = useApply(onApply);
  const items = list.items.slice(0, limit);
  if (!items.length) return null;
  return (
    <section className="sx-preset-cards sx-root" aria-label={msg("presets.title")}>
      <div className="sx-preset-cards-head"><Icon name="bookmark" size={13} />{msg("presets.title")}</div>
      <div className="sx-preset-grid">
        {items.map((preset) => (
          <button key={preset.slug} type="button" className="sx-preset-card" title={msg("presets.applyTo")}
            aria-busy={busy === preset.slug || undefined} disabled={busy !== null} onClick={() => void apply(preset)}>
            <b>{preset.name}</b>
            <span>{describePreset(preset, language)}</span>
          </button>
        ))}
      </div>
      {error && <p className="sx-preset-error" role="alert">{error}</p>}
    </section>
  );
}

export function PresetsSidebarGroup({ onApply, limit = 5 }: PresetsSidebarGroupProps) {
  const { language } = useI18n();
  const msg = useMessage();
  const { list, apply, busy, error } = useApply(onApply);
  const items = list.items.slice(0, limit);
  if (!items.length) return null;
  return (
    <div className="sx-preset-side sx-root" role="group" aria-label={msg("presets.sidebar")}>
      <div className="sx-preset-side-head"><Icon name="bookmark" size={13} />{msg("presets.sidebar")}</div>
      {items.map((preset) => (
        <button key={preset.slug} type="button" className="sx-preset-side-row" title={`${msg("presets.applyTo")}: ${preset.name}`}
          aria-busy={busy === preset.slug || undefined} disabled={busy !== null} onClick={() => void apply(preset)}>
          <span className="sx-preset-side-ico"><Icon name="bookmark" size={12} /></span>
          <span className="sx-preset-side-name">{preset.name}</span>
          <span className="sx-preset-side-age">{presetAge(preset.createdAt, language)}</span>
        </button>
      ))}
      {error && <p className="sx-preset-error" role="alert">{error}</p>}
    </div>
  );
}
