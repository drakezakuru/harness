// W049-10: Safe preset archive import dialog (IPC 5 `presets.import`).
// Never accepts arbitrary paths from renderer: the archive is picked natively in main (`preset.chooseArchive`)
// and imported only after native owner confirmation (`confirm.request`).
import { useId, useLayoutEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type SyntheticEvent } from "react";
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

const FOCUSABLE_SELECTOR = [
  "button:not(:disabled)",
  "input:not(:disabled)",
  "select:not(:disabled)",
  "textarea:not(:disabled)",
  "a[href]",
  "summary",
  "[tabindex]",
].join(", ");

function isImeKey(event: { isComposing: boolean; keyCode: number }): boolean {
  // Some IMEs clear isComposing before delivering the key that commits a candidate.
  return event.isComposing || event.keyCode === 229;
}

function focusableWithin(dialog: HTMLDialogElement): HTMLElement[] {
  return Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter((el) => {
    if (el.tabIndex < 0 || el.matches(":disabled")) return false;
    if (el.closest("[hidden], [inert]") || el.getAttribute("aria-hidden") === "true") return false;
    const style = window.getComputedStyle(el);
    return style.display !== "none" && style.visibility !== "hidden";
  });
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
  const titleId = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const chooseRef = useRef<HTMLButtonElement>(null);
  const importRef = useRef<HTMLButtonElement>(null);
  const closingRef = useRef(false);
  const closeRequestedRef = useRef(false);
  const imeEscapeRef = useRef(false);
  const sessionRef = useRef(0);
  const inFlightRef = useRef(false);
  const returnFocusRef = useRef<HTMLElement | null>(null);
  const parkedFocusRef = useRef<HTMLElement | null>(null);
  const [archive, setArchive] = useState<PresetArchiveChoice | null>(null);
  const [trust, setTrust] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useLayoutEffect(() => {
    if (!open) {
      inFlightRef.current = false;
      setBusy(false);
      return;
    }
    const dialog = dialogRef.current;
    if (!dialog) return;
    sessionRef.current += 1;
    // A reopened dialog always starts a fresh session: a stale picker/import promise from a previous
    // open must neither keep controls disabled nor clear this session's busy/inFlight state.
    inFlightRef.current = false;
    setBusy(false);
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closingRef.current = false;
    closeRequestedRef.current = false;
    imeEscapeRef.current = false;
    if (typeof dialog.showModal === "function") {
      if (!dialog.open) dialog.showModal();
    } else {
      dialog.open = true;
    }
    const entry = chooseRef.current && !chooseRef.current.disabled
      ? chooseRef.current
      : closeRef.current ?? dialog;
    entry.focus({ preventScroll: true });
    return () => {
      sessionRef.current += 1;
      inFlightRef.current = false;
      closingRef.current = true;
      parkedFocusRef.current = null;
      returnFocusRef.current = null;
      if (dialog.open) {
        if (typeof dialog.close === "function") dialog.close();
        else dialog.open = false;
      }
      // Restore only to a still-mounted, interactive opener (the Settings Import trigger).
      // If Settings itself is gone, leave focus on the document rather than a detached node.
      if (
        opener &&
        opener !== document.body &&
        opener.isConnected &&
        !opener.closest("[inert], [hidden]") &&
        !opener.matches(":disabled")
      ) {
        opener.focus({ preventScroll: true });
      }
    };
  }, [open]);

  // While `busy` disables the active Choose/trust/Import controls, Chromium blurs the focused control
  // to <body>, outside the top-layer modal. Park focus on the dialog itself (or an enabled in-modal
  // control) so the pending native picker cannot drop containment or the Tab loop. When the promise
  // settles, restore only if focus is still parked/lost; never steal a deliberate in-modal focus move.
  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!open || !dialog || !dialog.open) {
      parkedFocusRef.current = null;
      returnFocusRef.current = null;
      return;
    }
    if (busy) {
      const active = document.activeElement;
      if (!returnFocusRef.current) {
        returnFocusRef.current =
          active instanceof HTMLElement &&
          active !== dialog &&
          active.isConnected &&
          dialog.contains(active) &&
          active.tabIndex >= 0 &&
          !active.matches(":disabled")
            ? active
            : chooseRef.current;
      }
      const activeIsValid =
        active instanceof HTMLElement &&
        active.isConnected &&
        dialog.contains(active) &&
        (active === dialog || (active.tabIndex >= 0 && !active.matches(":disabled")));
      if (!activeIsValid) {
        dialog.focus({ preventScroll: true });
        if (document.activeElement !== dialog) {
          const fallback = closeRef.current && closeRef.current.isConnected && !closeRef.current.disabled
            ? closeRef.current
            : null;
          fallback?.focus({ preventScroll: true });
        }
        const parked = document.activeElement;
        parkedFocusRef.current = parked instanceof HTMLElement && dialog.contains(parked) ? parked : null;
      } else if (active === dialog) {
        parkedFocusRef.current = dialog;
      } else {
        parkedFocusRef.current = null;
      }
      return;
    }
    const parked = parkedFocusRef.current;
    parkedFocusRef.current = null;
    const origin = returnFocusRef.current;
    returnFocusRef.current = null;
    if (!parked) return;
    const active = document.activeElement;
    const activeIsValidControl =
      active instanceof HTMLElement &&
      active.isConnected &&
      dialog.contains(active) &&
      (active === dialog || (active.tabIndex >= 0 && !active.matches(":disabled")));
    // Focus stayed parked/lost (including body/background) or the user chose another valid control.
    if (active !== parked && activeIsValidControl) return;
    const target =
      origin && origin.isConnected && dialog.contains(origin) && origin.tabIndex >= 0 && !origin.matches(":disabled")
        ? origin
        : chooseRef.current && chooseRef.current.isConnected && !chooseRef.current.matches(":disabled")
          ? chooseRef.current
          : closeRef.current && closeRef.current.isConnected && !closeRef.current.matches(":disabled")
            ? closeRef.current
            : dialog;
    target.focus({ preventScroll: true });
  }, [busy, open]);

  if (!open) return null;

  function resetAndClose() {
    sessionRef.current += 1;
    inFlightRef.current = false;
    setBusy(false);
    setArchive(null);
    setTrust(false);
    setError(null);
    onClose();
  }

  function requestClose() {
    if (closeRequestedRef.current) return;
    closeRequestedRef.current = true;
    resetAndClose();
  }

  function rememberReturnFocus(fallback: HTMLButtonElement | null) {
    const dialog = dialogRef.current;
    const active = document.activeElement;
    const activeIsControl =
      active instanceof HTMLElement &&
      active !== dialog &&
      active.isConnected &&
      Boolean(dialog?.contains(active)) &&
      active.tabIndex >= 0 &&
      !active.matches(":disabled");
    returnFocusRef.current = activeIsControl ? active : fallback;
  }

  async function pick() {
    if (busy || demo || inFlightRef.current) return;
    inFlightRef.current = true;
    const session = sessionRef.current;
    rememberReturnFocus(chooseRef.current);
    setBusy(true);
    setError(null);
    try {
      const choice = await onChooseArchive();
      if (session !== sessionRef.current || !dialogRef.current?.open) return;
      if (choice) {
        setArchive(choice);
        // A new native selection is a different archive: never carry --trust from the previous one.
        setTrust(false);
      }
    } catch (e) {
      if (session === sessionRef.current && dialogRef.current?.open) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (session === sessionRef.current) {
        inFlightRef.current = false;
        setBusy(false);
      }
    }
  }

  async function confirmImport() {
    if (!archive || busy || demo || inFlightRef.current) return;
    inFlightRef.current = true;
    const session = sessionRef.current;
    rememberReturnFocus(importRef.current);
    setBusy(true);
    setError(null);
    try {
      const result = await onImport(archive.archiveId, trust);
      if (session !== sessionRef.current) return;
      if (result) {
        onImported(result);
        requestClose();
      }
    } catch (e) {
      if (session === sessionRef.current && dialogRef.current?.open) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (session === sessionRef.current) {
        inFlightRef.current = false;
        setBusy(false);
      }
    }
  }

  function onDialogCancel(event: SyntheticEvent<HTMLDialogElement>) {
    if (event.target !== event.currentTarget) return;
    event.preventDefault();
    if (imeEscapeRef.current) {
      imeEscapeRef.current = false;
      return;
    }
    requestClose();
  }

  function onDialogClose(event: SyntheticEvent<HTMLDialogElement>) {
    if (event.target !== event.currentTarget || closingRef.current) return;
    // A stale close event from a previous close/reopen cycle arrives while open again.
    if (event.currentTarget.open) return;
    requestClose();
  }

  function onDialogKeyDown(event: ReactKeyboardEvent<HTMLDialogElement>) {
    if (event.key === "Escape") {
      // Native `cancel` owns close; record IME composition so Escape can cancel it without closing us.
      imeEscapeRef.current = isImeKey(event.nativeEvent);
      return;
    }
    if (event.key !== "Tab" || event.altKey || event.ctrlKey || event.metaKey) return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const focusable = focusableWithin(dialog);
    if (!focusable.length) {
      event.preventDefault();
      dialog.focus({ preventScroll: true });
      return;
    }
    const first = focusable[0]!;
    const last = focusable[focusable.length - 1]!;
    const active = document.activeElement;
    if (event.shiftKey) {
      if (active === first || active === dialog || !dialog.contains(active)) {
        event.preventDefault();
        event.stopPropagation();
        last.focus({ preventScroll: true });
      }
    } else if (active === last || active === dialog || !dialog.contains(active)) {
      event.preventDefault();
      event.stopPropagation();
      first.focus({ preventScroll: true });
    }
  }

  const sizeKb = archive ? Math.max(1, Math.round(archive.sizeBytes / 1024)) : 0;

  return (
    <dialog
      ref={dialogRef}
      className="sx-modal sx-root"
      data-escape-owner="import-preset-dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      tabIndex={-1}
      onCancel={onDialogCancel}
      onClose={onDialogClose}
      onKeyDown={onDialogKeyDown}
      onKeyUp={(event) => { if (event.key === "Escape") imeEscapeRef.current = false; }}
      onCompositionEnd={() => { imeEscapeRef.current = false; }}
      onClick={(event) => { if (event.target === event.currentTarget) requestClose(); }}
    >
      <div className="sx-modal-body">
        <div className="sx-modal-head">
          <h3 id={titleId}>{t("Import preset from archive", "Импорт пресета из архива")}</h3>
          <button ref={closeRef} type="button" className="sx-icon-btn" aria-label={t("Close", "Закрыть")} onClick={requestClose}>×</button>
        </div>
        <p className="sx-modal-sub">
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
            <button ref={chooseRef} type="button" className="sx-btn sx-btn-s" disabled={busy || demo} onClick={() => void pick()}>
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
        <div className="sx-modal-acts">
          <button type="button" className="sx-btn sx-btn-s" onClick={requestClose}>{t("Cancel", "Отмена")}</button>
          <button ref={importRef} type="button" className="sx-btn sx-btn-p" disabled={!archive || busy || demo} onClick={() => void confirmImport()}>
            {t("Import preset", "Импортировать пресет")}
          </button>
        </div>
      </div>
    </dialog>
  );
}
