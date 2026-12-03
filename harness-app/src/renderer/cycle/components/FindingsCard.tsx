import { useI18n } from "../../i18n";
import { useCycle } from "../store";

export default function FindingsCard() {
  const { activeCycle, triageFinding, engineMode } = useCycle();
  const { t } = useI18n();

  if (!activeCycle || activeCycle.findings.length === 0) return null;

  const isTerminal = ["stopped", "completed", "error", "crashed"].includes(activeCycle.state);
  const canTriage = engineMode === "fake" || activeCycle.state === "waiting_review";
  const canFixGeneral = canTriage && activeCycle.permission !== "read_only" && activeCycle.state !== "waiting_plan" && !isTerminal;

  return (
    <section
      className="cy-card cy-findings-card"
      role="region"
      aria-label={t("Review findings", "Находки ревью")}
    >
      <header className="cy-card-head">
        <h3>{t("Findings", "Находки")}</h3>
        <span className="badge">{activeCycle.findings.length}</span>
      </header>
      <ul className="cy-findings-list">
        {activeCycle.findings.map((f) => {
          const canFix = canFixGeneral && f.verified_location && f.status === "open";
          return (
            <li key={f.finding_id} className="cy-finding-row" data-status={f.status}>
              <div>
                <span className="badge">{f.severity}</span> <strong>{f.title}</strong>
                {f.file && (
                  <small>
                    {" "}
                    · {f.file}
                    {f.line_start ? `:${f.line_start}` : ""}
                  </small>
                )}
                <p className="ss-detail">{f.reason}</p>
              </div>
              <div className="cy-actions">
                <button
                  type="button"
                  disabled={!canFix}
                  onClick={() => void triageFinding(activeCycle.cycle, f.finding_id, "fix", `Fix ${f.finding_id}`)}
                >
                  {t("Fix", "Исправить")}
                </button>
                <button
                  type="button"
                  disabled={!canTriage || f.status !== "open"}
                  onClick={() => void triageFinding(activeCycle.cycle, f.finding_id, "dismiss")}
                >
                  {t("Dismiss", "Отклонить")}
                </button>
                <button
                  type="button"
                  disabled={!canTriage || f.status !== "open"}
                  onClick={() => void triageFinding(activeCycle.cycle, f.finding_id, "clarify")}
                >
                  {t("Clarify", "Уточнить")}
                </button>
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
