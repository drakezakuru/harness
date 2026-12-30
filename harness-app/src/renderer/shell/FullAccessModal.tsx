import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import { createPortal } from "react-dom";
import Icon from "../components/icons";
import { useI18n } from "../i18n";
import { useEscapeLayer } from "./escapeLayers";

const FOCUSABLE_SELECTOR = [
  "button:not(:disabled)",
  "input:not(:disabled)",
  "select:not(:disabled)",
  "textarea:not(:disabled)",
  "a[href]",
  "summary",
  "[tabindex]",
].join(", ");

function focusableWithin(dialog: HTMLElement): HTMLElement[] {
  return Array.from(dialog.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter((element) => {
    if (element.tabIndex < 0 || element.matches(":disabled")) return false;
    if (element.closest("[hidden], [inert]") || element.getAttribute("aria-hidden") === "true") return false;
    const style = window.getComputedStyle(element);
    return style.display !== "none" && style.visibility !== "hidden";
  });
}

function canRestoreFocus(element: HTMLElement | null): element is HTMLElement {
  if (!element || element === document.body || !element.isConnected) return false;
  if (element.closest("[inert], [hidden]") || element.matches(":disabled")) return false;
  const style = window.getComputedStyle(element);
  return style.display !== "none" && style.visibility !== "hidden";
}

function restoreFocus(opener: HTMLElement | null): void {
  if (canRestoreFocus(opener)) {
    opener.focus({ preventScroll: true });
    return;
  }
  // The menu item that invoked the modal is unmounted together with the popover: fall back to
  // the composer's persistent access-mode chip so closing always returns focus to the trigger.
  const chip = document.querySelector<HTMLElement>(".hc-composer-wrap .hc-chip-mode")
    ?? document.querySelector<HTMLElement>(".hc-chip-mode");
  if (canRestoreFocus(chip)) chip.focus({ preventScroll: true });
}

/**
 * W046-07 (mock-up `full`): confirmation modal shown only when switching into full access (`ultra` / `always`).
 * Three points, the hard-floor warning plate, the risks checkbox, Cancel and the red Enable button.
 * `never` is never offered in Desktop.
 *
 * The modal is a native top-layer `<dialog>` portaled to `document.body`: the scrim covers the whole
 * window (not the composer box), the background is inert under `showModal()`, Tab/Shift+Tab cycle
 * inside the dialog, and Cancel/Escape/Enable restore focus to the opener (the access-mode chip).
 */
export default function FullAccessModal({ open, onConfirm, onCancel, returnFocus = null }: {
  open: boolean;
  onConfirm: () => void;
  onCancel: () => void;
  returnFocus?: HTMLElement | null;
}) {
  const { t } = useI18n();
  const titleId = useId();
  const subId = useId();
  const [ack, setAck] = useState(false);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const card = useRef<HTMLDivElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const returnFocusRef = useRef<HTMLElement | null>(returnFocus);
  returnFocusRef.current = returnFocus;

  useEffect(() => {
    if (!open) setAck(false);
  }, [open]);

  useEscapeLayer("full-access-modal", open, onCancel);

  useLayoutEffect(() => {
    if (!open) return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const explicit = canRestoreFocus(returnFocusRef.current) ? returnFocusRef.current : null;
    const active = document.activeElement;
    const captured = active instanceof HTMLElement &&
      active !== document.body && active !== dialog && !dialog.contains(active) && active.isConnected
      ? active
      : null;
    openerRef.current = explicit ?? captured;
    if (typeof dialog.showModal === "function" && !dialog.open) {
      try {
        dialog.showModal();
      } catch {
        dialog.open = true;
      }
    } else if (!dialog.open) {
      dialog.open = true;
    }
    card.current?.focus({ preventScroll: true });
    return () => {
      if (dialog.open) {
        if (typeof dialog.close === "function") dialog.close();
        else dialog.open = false;
      }
      const opener = openerRef.current;
      openerRef.current = null;
      restoreFocus(opener);
    };
  }, [open]);

  function onKeyDown(event: ReactKeyboardEvent<HTMLDialogElement>) {
    if (event.key !== "Tab" || event.altKey || event.ctrlKey || event.metaKey) return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const focusable = focusableWithin(dialog);
    if (!focusable.length) {
      event.preventDefault();
      card.current?.focus({ preventScroll: true });
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    const active = document.activeElement;
    const index = active instanceof HTMLElement ? focusable.indexOf(active) : -1;
    if (index === -1) {
      const target = event.shiftKey ? focusable[focusable.length - 1] : focusable[0];
      target?.focus({ preventScroll: true });
      return;
    }
    const delta = event.shiftKey ? -1 : 1;
    focusable[(index + delta + focusable.length) % focusable.length]?.focus({ preventScroll: true });
  }

  if (!open) return null;

  return createPortal(
    <dialog
      ref={dialogRef}
      className="sq-fullaccess-dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={subId}
      onCancel={(event) => { event.preventDefault(); onCancel(); }}
      onKeyDown={onKeyDown}
    >
      <div
        className="sq-scrim"
        data-testid="full-access-scrim"
        onClick={(e) => { if (e.target === e.currentTarget) onCancel(); }}
      >
        <div ref={card} className="sq-modal" tabIndex={-1}>
          <h3 id={titleId}>{t("Enable full access?", "Включить полный доступ?")}</h3>
          <p id={subId} className="sq-modal-sub">
            {t("The agent will ask for confirmation less often in this task.", "Агент будет реже спрашивать подтверждение в этой задаче.")}
          </p>

          {/* The three points of the mock-up `full`: what changes, as a real list. */}
          <ul className="sq-modal-list">
            <li className="sq-modal-item">
              <Icon name="folder" />
              <div>
                <b>{t("Workspace files", "Файлы рабочей папки")}</b>
                <small>{t("Create, edit and delete without asking", "Создание, правка и удаление без вопросов")}</small>
              </div>
            </li>
            <li className="sq-modal-item">
              <Icon name="term" />
              <div>
                <b>{t("Terminal commands", "Команды терминала")}</b>
                <small>{t("Run commands inside the sandbox", "Запуск команд внутри песочницы")}</small>
              </div>
            </li>
            <li className="sq-modal-item">
              <Icon name="net" />
              <div>
                <b>{t("Network", "Сеть")}</b>
                <small>{t("Stays closed unless you open it separately", "Остаётся закрытой, пока вы не откроете её отдельно")}</small>
              </div>
            </li>
          </ul>

          <div className="sq-warnbox" role="note">
            {t(
              "Writing outside the folder and to secrets stays forbidden — that hard floor cannot be turned off.",
              "Запись вне папки и в секреты по-прежнему запрещена — это жёсткий пол, его не снять.",
            )}
          </div>

          <label className="sq-modal-check">
            <input
              type="checkbox"
              checked={ack}
              onChange={(e) => setAck(e.target.checked)}
            />
            <span className="sq-check" data-on={ack || undefined} aria-hidden="true" />
            <span>{t("I understand the risks for this task", "Понимаю риски для этой задачи")}</span>
          </label>

          <div className="sq-modal-actions">
            <button type="button" className="sq-btn sq-btn-s" onClick={onCancel}>
              {t("Cancel", "Отмена")}
            </button>
            <button
              type="button"
              className="sq-btn sq-btn-d"
              disabled={!ack}
              onClick={() => { if (ack) onConfirm(); }}
            >
              {t("Enable", "Включить")}
            </button>
          </div>
        </div>
      </div>
    </dialog>,
    document.body,
  );
}
