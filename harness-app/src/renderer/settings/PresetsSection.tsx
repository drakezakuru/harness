// Settings → Пресеты сессий (W046-04): list, apply into the current folder, delete; save the current task as a preset.
// Rename and export have no IPC operation in 0.1.4.6 (contract 4: `presets.list|show|save|apply|delete`; the CLI
// has `export`/`import` only), so they are not offered here — see the zone report, "outside my ownership".
import { useState } from "react";
import { useI18n, useMessage } from "../i18n";
import { useStudio } from "../studio";
import { describePreset, PresetFolderRequired, usePresets, type PresetSummary } from "../presets/store";
import { ImportPresetDialog, SavePresetDialog } from "../presets";
import Icon from "../components/icons";
import { fill } from "./ui/i18n";

export default function PresetsSection() {
  const { language, t } = useI18n();
  const msg = useMessage();
  const { client, folderId } = useStudio();
  const presets = usePresets(client);
  const [saving, setSaving] = useState(false);
  const [importing, setImporting] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ text: string; error?: boolean } | null>(null);

  async function run(preset: PresetSummary, action: "apply" | "delete") {
    if (busy) return;
    setBusy(preset.slug); setNotice(null);
    try {
      if (action === "apply") {
        const result = await presets.apply(preset.slug, folderId);
        // Truthful in both modes: the core creates the session natively; the web preview has no core.
        if (result) setNotice({ text: [msg(result.session ? "presets.applied" : "presets.previewApplied"), ...result.warnings].join(" ") });
      } else if (await presets.remove(preset.slug)) {
        setNotice({ text: fill(msg("presets.deleted"), { name: preset.name }) });
      }
    } catch (e) {
      setNotice({ text: e instanceof PresetFolderRequired ? msg("presets.needFolder") : e instanceof Error ? e.message : String(e), error: true });
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="sx-presets-page">
      <h1 className="sx-h1">{msg("presets.title")}</h1>
      <p className="sx-lead">{msg("presets.lead")}</p>
      <div className="sx-tools">
        <span className="sx-scope"><Icon name="folder" size={14} />{msg("settings.common.thisComputer")}</span>
        <span className="sx-tools-r">
          <button type="button" className="sx-icon-btn" title={msg("settings.common.refresh")} aria-label={msg("settings.common.refresh")} onClick={() => void presets.reload()}>
            <Icon name="refresh" />
          </button>
          <button type="button" className="sx-btn sx-btn-s" onClick={() => setImporting(true)}>
            <Icon name="folder" size={14} />{t("Import…", "Импорт…")}
          </button>
          <button type="button" className="sx-btn sx-btn-p" onClick={() => setSaving(true)}>
            <Icon name="bookmark" size={14} />{msg("presets.saveCurrent")}
          </button>
        </span>
      </div>
      {presets.status === "loading" && !presets.items.length && <p className="sx-muted" role="status">{msg("presets.loading")}</p>}
      {presets.error && <p className="sx-error" role="alert">{presets.error}</p>}
      {notice && <p className={notice.error ? "sx-error" : "sx-muted"} role={notice.error ? "alert" : "status"}>{notice.text}</p>}
      {presets.items.length > 0 ? (
        <div className="sx-group" role="list" aria-label={msg("presets.title")}>
          {presets.items.map((preset) => (
            <div className="sx-row" role="listitem" key={preset.slug} data-slug={preset.slug}>
              <span className="sx-row-ico"><Icon name="bookmark" /></span>
              <div className="sx-row-text">
                <div className="sx-row-title">{preset.name}</div>
                <div className="sx-row-desc">{describePreset(preset, language)}</div>
              </div>
              <div className="sx-row-control">
                <button type="button" className="sx-btn sx-btn-s" disabled={busy !== null} title={msg("presets.applyTo")}
                  aria-label={`${msg("presets.apply")}: ${preset.name}`} onClick={() => void run(preset, "apply")}>{msg("presets.apply")}</button>
                <button type="button" className="sx-icon-btn" disabled={busy !== null} title={msg("settings.common.delete")}
                  aria-label={fill(msg("settings.common.deleteNamed"), { name: preset.name })} onClick={() => void run(preset, "delete")}>
                  <Icon name="trash" />
                </button>
              </div>
            </div>
          ))}
        </div>
      ) : presets.status === "ready" && (
        <div className="sx-group sx-empty-row">{msg("presets.empty")}</div>
      )}
      <SavePresetDialog open={saving} onClose={() => setSaving(false)} sessionId={null} />
      <ImportPresetDialog
        open={importing}
        demo={presets.demo}
        onClose={() => setImporting(false)}
        onChooseArchive={presets.chooseArchive}
        onImport={presets.importArchive}
        onImported={(res) => setNotice({ text: t(`Imported ${res.preset.name}.`, `Импортирован «${res.preset.name}».`) })}
      />
    </div>
  );
}
