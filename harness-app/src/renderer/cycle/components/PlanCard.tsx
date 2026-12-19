import { useEffect, useState } from "react";
import Icon from "../../components/icons";
import DecisionCard from "../../shell/DecisionCard";
import { useI18n } from "../../i18n";
import { useCycle } from "../store";

type Choice = "approve";

/**
 * Plan review as a decision card in the composer area (W046-09, mock-up grammar of ZCODE-UX §5).
 *
 * Owner decision (2026-12-19): «Только план» means the engine writes the plan read-only, the owner
 * reviews it, and **Approve leaves plan mode and starts implementation** with the rights of the chosen
 * access mode. The owner can Approve (`plan.approve {decision: approve}`), ask for a revision (own
 * answer → `plan.approve {decision: revise, note}`, a new `plan.ready` follows) or Dismiss the card.
 * Nothing here hard-codes `read_only` for the plan phase: approve is always available.
 *
 * What the owner sees after a decision:
 * - approve → the line «План одобрен — перехожу к реализации» until the sidecar's `plan.approved`
 *   clears the pending plan; then the cycle continues like a normal build;
 * - revise → the line «Запрошена доработка — жду обновлённый план» while the run carries
 *   `lastUserDecision = plan_revise`; the next `plan.ready` brings the card back for the new revision;
 * - dismiss → the card hides, a line «План отклонён» offers to come back; nothing is sent.
 */
export default function PlanCard() {
  const { activeCycle, approvePlan } = useCycle();
  const { t } = useI18n();
  const [busy, setBusy] = useState(false);
  const [approvedId, setApprovedId] = useState<string | null>(null);
  const [revisedId, setRevisedId] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState<string | null>(null);
  const [showAllFiles, setShowAllFiles] = useState(false);

  const plan = activeCycle?.pendingPlan ?? null;
  const planId = plan?.plan_id ?? null;
  const awaiting = activeCycle?.state === "waiting_plan" && plan !== null;

  useEffect(() => {
    // A new plan revision (new id) is a fresh decision: the card comes back in its initial state.
    if (planId && approvedId !== null && approvedId !== planId) setApprovedId(null);
    if (planId && revisedId !== null && revisedId !== planId) setRevisedId(null);
    if (planId && dismissed !== null && dismissed !== planId) setDismissed(null);
  }, [planId, approvedId, revisedId, dismissed]);

  const run = activeCycle, cycleId = activeCycle?.cycle;
  if (!run) return null;

  const revisionSent = revisedId === planId || run.lastUserDecision?.kind === "plan_revise";
  if (revisionSent && (!awaiting || revisedId === planId)) {
    return <p className="hc-decide-note" role="status" data-testid="plan-sent">
      <span className="sq-dots" aria-hidden="true" />
      {t("Revision requested — waiting for updated plan", "Запрошена доработка — жду обновлённый план")}
    </p>;
  }

  if (!awaiting || !plan) return null;

  async function decide(decision: "approve" | "revise", note?: string) {
    if (busy || !plan) return;
    setBusy(true);
    try {
      await approvePlan(cycleId!, decision, note);
      if (decision === "approve") setApprovedId(plan.plan_id);
      else setRevisedId(plan.plan_id);
    } finally { setBusy(false); }
  }

  if (approvedId === plan.plan_id) {
    // Acknowledgement is not a sidecar event: the line stays until `plan.approved` clears the plan.
    return <p className="hc-decide-note" role="status" data-testid="plan-sent">
      <span className="sq-dots" aria-hidden="true" />
      {t("Plan approved — continuing to implementation", "План одобрен — перехожу к реализации")}
    </p>;
  }

  if (dismissed === plan.plan_id) {
    return <p className="hc-decide-note" role="status" data-testid="plan-dismissed">
      {t("Plan dismissed", "План отклонён")}
      <button type="button" className="sq-btn sq-btn-s" onClick={() => setDismissed(null)}>{t("Back to plan", "Вернуться к плану")}</button>
    </p>;
  }

  return <DecisionCard<Choice>
    label={t("Pre-edit plan review", "План перед правками")}
    tag={t("Permission required", "Требуется разрешение")}
    title={t("Implementation plan", "План реализации")}
    options={[{ id: "approve", label: t("Approve", "Одобрить"), description: t("Exit plan mode and start implementation.", "Выйти из режима плана и начать реализацию.") }]}
    initial="approve"
    onPick={() => decide("approve")}
    free={{ placeholder: t("Enter feedback to revise the plan…", "Уточните, что изменить в плане…"), submit: (value) => decide("revise", value) }}
    preview={<div className="hc-plan-preview" data-testid="plan-preview">
      <p>{plan.summary}</p>
      {plan.files_planned.length > 0 && <ul>
        {(showAllFiles ? plan.files_planned : plan.files_planned.slice(0, 6)).map((f) => <li key={f}><code>{f}</code></li>)}
        {plan.files_planned.length > 6 && (
          <li>
            <button type="button" className="sq-link-btn" onClick={() => setShowAllFiles((v) => !v)}>
              {showAllFiles
                ? t("Show fewer", "Свернуть")
                : t(`+${plan.files_planned.length - 6} more`, `+${plan.files_planned.length - 6} ещё`)}
            </button>
          </li>
        )}
      </ul>}
      {plan.risks && plan.risks.length > 0 && <p className="hc-plan-risk"><Icon name="alert" size={13} /> {plan.risks.join(" · ")}</p>}
    </div>}
    hint={<><Icon name="bulb" size={13} /> {t("Read-only plan: nothing in the folder changes until you approve", "План только для чтения: пока вы не одобрите, в папке ничего не меняется")}</>}
    secondary={{ label: t("Dismiss", "Пропустить"), run: () => setDismissed(plan.plan_id) }}
    primary={{ label: t("Approve", "Одобрить"), freeLabel: t("Revise plan", "Доработать план") }}
    busy={busy}
  />;
}
