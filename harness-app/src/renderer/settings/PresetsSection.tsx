// Settings → Пресеты сессий (W046-04): list, apply into the current folder, delete; save the current task as a preset.
// Export/import and rename have no IPC operation in 0.1.4.6 (CLI only: `sqwidix presets export|import`), so they are not offered.
import { useState } from "react";
import { useI18n, useMessage } from "../i18n";
import { useStudio } from "../studio";
import { describePreset, PresetFolderRequired, usePresets, type PresetSummary } from "../presets/store";
import { SavePresetDialog } from "../presets";
import { Icon } from "./ui/icons";

export default function PresetsSection() {
  const { t, language } = useI18n();
  const msg = useMessage();
  const { client, folderId } = useStudio();
  const presets = usePresets(client);
  const [saving, setSaving] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ text: string; error?: boolean } | null>(null);

  async function run(preset: PresetSummary, action: "apply" | "delete") {
    if (busy) return;
    setBusy(preset.slug); setNotice(null);
    try {
      if (action === "apply") {
        const result = await presets.apply(preset.slug, folderId);
        if (result) setNotice({ text: [msg("presets.applied"), ...result.warnings].join(" ") });
      } else if (await presets.remove(preset.slug)) {
        setNotice({ text: t(`Deleted ${preset.name}.`, `Пресет «${preset.name}» удалён.`) });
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
      <p className="sx-lead">{t(
        "Saved context of a task: conversation up to a turn, instructions, settings and a file manifest. Stored locally in ~/.sqwidix/presets; keys are kept only as references.",
        "Сохранённый контекст задачи: разговор до выбранного хода, инструкции, настройки и манифест файлов. Хранятся локально в ~/.sqwidix/presets; ключи — только ссылками.")}</p>
      <div className="sx-tools">
        <span className="sx-scope"><Icon name="folder" size={14} />{t("This computer · User", "Этот компьютер · Пользователь")}</span>
        <span className="sx-tools-r">
          <button type="button" className="sx-icon-btn" title={t("Refresh", "Обновить")} aria-label={t("Refresh", "Обновить")} onClick={() => void presets.reload()}>
            <Icon name="refresh" />
          </button>
          <button type="button" className="sx-btn sx-btn-p" onClick={() => setSaving(true)}>
            <Icon name="bookmark" size={14} />{t("Save current task", "Сохранить текущую задачу")}
          </button>
        </span>
      </div>
      {presets.status === "loading" && !presets.items.length && <p className="sx-muted" role="status">{t("Loading presets…", "Загрузка пресетов…")}</p>}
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
                <button type="button" className="sx-icon-btn" disabled={busy !== null} title={t("Delete", "Удалить")}
                  aria-label={t(`Delete ${preset.name}`, `Удалить ${preset.name}`)} onClick={() => void run(preset, "delete")}>
                  <Icon name="trash" />
                </button>
              </div>
            </div>
          ))}
        </div>
      ) : presets.status === "ready" && (
        <div className="sx-group sx-empty-row">{t("No presets yet. Save a task from its ··· menu or with the button above.",
          "Пресетов пока нет. Сохраните задачу из её меню ··· или кнопкой выше.")}</div>
      )}
      <SavePresetDialog open={saving} onClose={() => setSaving(false)} sessionId={null} />
    </div>
  );
}
