import { useState } from "react";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";

export default function PlanCard() {
  const { activeCycle, approvePlan, stopCycle } = useCycle();
  const { t } = useI18n();
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  if (!activeCycle || activeCycle.state !== "waiting_plan" || !activeCycle.pendingPlan) {
    return null;
  }

  const readOnly = activeCycle.permission === "read_only";
  const plan = activeCycle.pendingPlan;
  async function decide(decision: "approve" | "revise") {
    if (!activeCycle || busy) return;
    setBusy(true);
    try { await approvePlan(activeCycle.cycle, decision, decision === "revise" ? note.trim() || undefined : undefined); }
    finally { setBusy(false); }
  }

  return (
    <section className="cy-card cy-plan-card" role="region" aria-label={t("Pre-edit plan review", "План перед правками")}>
      <header className="cy-card-head">
        <h3>{t("Plan ready for approval", "План готов к утверждению")}</h3>
        <span className="badge" data-state="waiting_plan">{t("Awaiting plan approval", "Ждёт утверждения плана")}</span>
      </header>
      <p>{plan.summary}</p>
      <ul>
        {plan.files_planned.map((f) => (
          <li key={f}>
            <code>{f}</code>
          </li>
        ))}
      </ul>
      {readOnly && (
        <p className="cy-warning" role="status">
          {t("Approve disabled in read-only mode.", "Утверждение правок отключено в режиме read-only.")}
        </p>
      )}
      <input
        type="text"
        aria-label={t("Revision note", "Уточнение к плану")}
        placeholder={t("Optional feedback for revise…", "Комментарий для доработки…")}
        value={note}
        maxLength={2000}
        disabled={busy || readOnly}
        onChange={(e) => setNote(e.currentTarget.value)}
      />
      <div className="cy-actions">
        <button
          type="button"
          className="cy-primary"
          disabled={readOnly || busy}
          onClick={() => void decide("approve")}
        >
          {t("Approve edits", "Утвердить правки")}
        </button>
        <button
          type="button"
          disabled={readOnly || busy}
          onClick={() => void decide("revise")}
        >
          {t("Steer plan", "Уточнить (Steer)")}
        </button>
        <button type="button" onClick={() => void stopCycle(activeCycle.cycle, "graceful")}>
          {t("Stop", "Стоп")}
        </button>
      </div>
    </section>
  );
}
