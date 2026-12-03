import { useState } from "react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";
import type { PermissionDecision } from "../types";

export default function PermissionCard() {
  const { activeCycle, resolvePermission } = useCycle();
  const { t } = useI18n();
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  if (!activeCycle || !activeCycle.pendingPermission) return null;
  const req = activeCycle.pendingPermission;
  const isHighRisk = req.risk === "high";

  const scopes: Array<{ id: PermissionDecision; en: string; ru: string }> = isHighRisk
    ? [
        { id: "allow_once", en: "Allow once", ru: "Разрешить один раз" },
        { id: "deny", en: "Deny", ru: "Отказать" },
      ]
    : [
        { id: "allow_once", en: "Allow once", ru: "Разрешить один раз" },
        { id: "allow_session", en: "Allow session", ru: "На сессию" },
        { id: "allow_project", en: "Allow project (7d)", ru: "На проект (7 дн.)" },
        { id: "deny", en: "Deny", ru: "Отказать" },
      ];

  async function decide(decision: PermissionDecision) {
    if (busy || !activeCycle) return;
    setBusy(true);
    try {
      const ok = await resolvePermission(
        activeCycle.cycle,
        req.permission_id,
        decision,
        decision === "deny" && note.trim() ? note.trim() : undefined,
      );
      if (ok) setNote("");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section
      className="cy-card cy-permission-card"
      role="region"
      aria-label={t("Permission request", "Запрос разрешения")}
    >
      <header className="cy-card-head">
        <h3>{t("Permission required", "Требуется разрешение")}</h3>
        <span className="badge" data-risk={req.risk}>
          {req.risk}
        </span>
      </header>
      <p>
        <strong>{req.action}</strong>: {req.reason}
      </p>
      {req.files.length > 0 && (
        <ul>
          {req.files.map((f) => (
            <li key={f}>
              <code>{f}</code>
            </li>
          ))}
        </ul>
      )}
      {isHighRisk && (
        <small role="note">
          {t("Persistent scopes hidden for high-risk actions.", "Постоянные разрешения скрыты для высокорисковых действий.")}
        </small>
      )}
      <input
        type="text"
        aria-label={t("Denial note", "Комментарий к отказу")}
        placeholder={t("Optional refusal note (deny only)…", "Причина отказа (только для Отказать)…")}
        value={note}
        onChange={(e) => setNote(e.currentTarget.value)}
      />
      <div className="cy-actions">
        {scopes.map((s) => (
          <button key={s.id} type="button" disabled={busy} onClick={() => void decide(s.id)}>
            {t(s.en, s.ru)}
          </button>
        ))}
      </div>
    </section>
  );
}
