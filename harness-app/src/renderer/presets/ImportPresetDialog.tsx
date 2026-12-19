// W049-10: Safe preset archive import dialog (IPC 5 `presets.import`).
// Never accepts arbitrary paths from renderer: the archive is picked natively in main (`preset.chooseArchive`)
// and imported only after native owner confirmation (`confirm.request`).
import { useState } from "react";
import { useI18n } from "../i18n";
import type { PresetArchiveChoice, PresetImportResult } from "./store";

export interface ImportPresetDialogProps {
  open: boolean;
  demo: boolean;
  onClose: () => void;
  onChooseArchive: () => Promise<PresetArchiveChoice | null>;
  onImport: (archiveId: string, trust: boolean) => Promise<PresetImportResult | null>;
  onImported: (result: PresetImportResult) => void;
}

export default function ImportPresetDialog({
  open,
  demo,
  onClose,
  onChooseArchive,
  onImport,
  onImported,
}: ImportPresetDialogProps) {
  const { t } = useI18n();
  const [archive, setArchive] = useState<PresetArchiveChoice | null>(null);
  const [trust, setTrust] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!open) return null;

  function resetAndClose() {
    setArchive(null);
    setTrust(false);
    setError(null);
    onClose();
  }

  async function pick() {
    if (busy || demo) return;
    setBusy(true);
    setError(null);
    try {
      const choice = await onChooseArchive();
      if (choice) setArchive(choice);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function confirmImport() {
    if (!archive || busy || demo) return;
    setBusy(true);
    setError(null);
    try {
      const result = await onImport(archive.archiveId, trust);
      if (result) {
        onImported(result);
        resetAndClose();
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const sizeKb = archive ? Math.max(1, Math.round(archive.sizeBytes / 1024)) : 0;

  return (
    <div className="sx-scrim sx-root" role="presentation" onClick={(e) => { if (e.target === e.currentTarget) resetAndClose(); }}>
      <div className="sx-dialog" role="dialog" aria-modal="true" aria-labelledby="import-preset-title">
        <div className="sx-dialog-head">
          <h2 id="import-preset-title">{t("Import preset from archive", "Импорт пресета из архива")}</h2>
          <button type="button" className="sx-icon-btn" aria-label={t("Close", "Закрыть")} onClick={resetAndClose}>×</button>
        </div>
        <div className="sx-dialog-body">
          <p className="sx-muted">
            {t(
              "Choose a local .tar.gz, .tgz or .tar preset archive using the system file dialog. Keys and tokens are never imported (refs_only).",
              "Выберите локальный архив пресета (.tar.gz, .tgz или .tar) через системное окно. Ключи и токены не импортируются (refs_only).",
            )}
          </p>
          {demo && (
            <p className="sx-error" role="status">
              {t("Archive import is available only in the Desktop app.", "Импорт архивов доступен только в приложении Desktop.")}
            </p>
          )}
          <div className="sx-row">
            <div className="sx-row-text">
              <div className="sx-row-title">{archive ? archive.fileName : t("No archive selected", "Архив не выбран")}</div>
              <div className="sx-row-desc">
                {archive ? `${sizeKb} KiB` : t("Maximum size: 20 MiB · SHA256SUMS verified by core", "Максимум: 20 МиБ · проверка SHA256SUMS ядром")}
              </div>
            </div>
            <div className="sx-row-control">
              <button type="button" className="sx-btn sx-btn-s" disabled={busy || demo} onClick={() => void pick()}>
                {t("Choose file…", "Выбрать файл…")}
              </button>
            </div>
          </div>
          <label className="sx-check">
            <input type="checkbox" checked={trust} disabled={busy || demo} onChange={(e) => setTrust(e.currentTarget.checked)} />
            <span className="sx-box" aria-hidden="true" />
            <span>
              {t(
                "Mark as trusted (--trust). Only enable for archives you created or verified yourself.",
                "Пометить как доверенный (--trust). Включайте только для проверенных вами архивов.",
              )}
            </span>
          </label>
          <p className="sx-muted">
            {t(
              "Imported presets stay read-only unless explicitly trusted and always require native owner confirmation.",
              "Импортированные пресеты по умолчанию доступны только для чтения и всегда требуют системного подтверждения владельца.",
            )}
          </p>
          {error && <p className="sx-error" role="alert">{error}</p>}
        </div>
        <div className="sx-dialog-foot">
          <button type="button" className="sx-btn sx-btn-s" onClick={resetAndClose}>{t("Cancel", "Отмена")}</button>
          <button type="button" className="sx-btn sx-btn-p" disabled={!archive || busy || demo} onClick={() => void confirmImport()}>
            {t("Import preset", "Импортировать пресет")}
          </button>
        </div>
      </div>
    </div>
  );
}
