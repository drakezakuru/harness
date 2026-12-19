import { useEffect, useId, useRef, useState } from "react";
import Icon from "../components/icons";
import { useI18n } from "../i18n";
import { useEscapeLayer } from "./escapeLayers";

/**
 * W046-07 (mock-up `full`): confirmation modal shown only when switching into full access (`ultra` / `always`).
 * Three points, the hard-floor warning plate, the risks checkbox, Cancel and the red Enable button.
 * `never` is never offered in Desktop.
 */
export default function FullAccessModal({ open, onConfirm, onCancel }: {
  open: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  const { t } = useI18n();
  const titleId = useId();
  const subId = useId();
  const [ack, setAck] = useState(false);
  const card = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) { setAck(false); return; }
    card.current?.focus({ preventScroll: true });
  }, [open]);

  useEscapeLayer("full-access-modal", open, onCancel);

  if (!open) return null;

  return (
    <div
      className="sq-scrim"
      data-testid="full-access-scrim"
      onClick={(e) => { if (e.target === e.currentTarget) onCancel(); }}
    >
      <div
        ref={card}
        className="sq-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={subId}
        tabIndex={-1}
      >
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
  );
}
