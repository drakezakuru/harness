import { memo } from "react";
import { useI18n } from "../i18n";

export type ReviewTag = "bug" | "security" | "architecture" | "fyi";

export interface ReviewerNote {
  id: string;
  tag: ReviewTag;
  path?: string;
  message: string;
  taxonomy?: "behavioral" | "environment" | "reward-hacking";
}

export interface SwarmWorkerView {
  name: string;
  state: string;
  elapsedSec?: number;
}

export interface OverviewMetricsA20 {
  runs: number;
  acceptedPatches: number;
  elapsedSec: number;
  steps: number;
}

export const SwarmMonitorCard = memo(function SwarmMonitorCard({
  headline,
  workers,
  reviewerNotes = [],
  metrics,
  followAgent,
  onToggleFollow,
}: {
  headline?: string;
  workers: SwarmWorkerView[];
  reviewerNotes?: ReviewerNote[];
  metrics?: OverviewMetricsA20;
  followAgent?: boolean;
  onToggleFollow?: () => void;
}) {
  const { t } = useI18n();
  const stuck = workers.filter((w) => w.state === "worker_stuck" || w.state === "hung");

  return (
    <section className="si-feature hc-swarm-monitor" aria-label={t("Swarm monitor", "Монитор роя")}>
      <div className="si-section-head">
        <h3>{t("Swarm monitor", "Монитор роя")}</h3>
        {onToggleFollow && (
          <button
            type="button"
            className={`sq-btn sq-btn-s${followAgent ? " is-active" : ""}`}
            aria-pressed={Boolean(followAgent)}
            onClick={onToggleFollow}
          >
            {followAgent ? t("Following agent", "Следить: вкл") : t("Follow agent", "Следить за агентом")}
          </button>
        )}
      </div>
      {headline && <p className="si-caption">{headline}</p>}
      {stuck.length > 0 && (
        <p className="hc-swarm-alert" role="alert">
          {t(`${stuck.length} worker(s) appear hung`, `Зависло воркеров: ${stuck.length}`)}
        </p>
      )}
      {workers.length > 0 && (
        <ul className="si-cycle-files hc-swarm-workers">
          {workers.map((w) => (
            <li key={w.name} data-worker-state={w.state}>
              <strong>{w.name}</strong>
              <span className="si-count">{w.state}</span>
              {w.elapsedSec !== undefined && <small>{Math.round(w.elapsedSec)}s</small>}
            </li>
          ))}
        </ul>
      )}
      {metrics && (
        <dl className="hc-overview-a20" aria-label={t("Overview metrics (A20)", "Метрики обзора (A20)")}>
          <div><dt>{t("Runs", "Запуски")}</dt><dd>{metrics.runs}</dd></div>
          <div><dt>{t("Accepted", "Принято")}</dt><dd>{metrics.acceptedPatches}</dd></div>
          <div><dt>{t("Time", "Время")}</dt><dd>{Math.round(metrics.elapsedSec)}s</dd></div>
          <div><dt>{t("Steps", "Шаги")}</dt><dd>{metrics.steps}</dd></div>
        </dl>
      )}
      {reviewerNotes.length > 0 && (
        <div className="hc-reviewer-notes">
          <h4>{t("Reviewer notes", "Замечания Reviewer")}</h4>
          <ul>
            {reviewerNotes.map((n) => (
              <li key={n.id} data-review-tag={n.tag}>
                <span className="hc-review-tag">{n.tag}</span>
                {n.path && <code>{n.path}</code>}
                <span>{n.message}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
});

export default SwarmMonitorCard;
