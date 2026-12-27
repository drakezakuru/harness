import { lazy, Suspense } from "react";
import { useI18n } from "../../i18n";
import { isTerminalCycle } from "../reducer";
import { previewFolderToken, useOptionalCycle } from "../store";
import CycleConnectionNotice from "./ConnectionRecoveryNotice";
import { useCycleOutcomeNotice } from "./CycleOutcomeNotice";
import FindingsCard from "./FindingsCard";
import FollowupBanner from "./FollowupBanner";
import GlobalCycleRail from "./GlobalCycleRail";
import StatusCard from "./StatusCard";
import "./cycle.css";

const ContextXray = lazy(() => import("./ContextXray"));
const RewindTimeline = lazy(() => import("./RewindTimeline"));

/**
 * Full cycle inspector body rendered inside the right pane (`CycleRightPane`, W046-08/12):
 * cross-folder rail, status card (Stop/Interrupt/Resume/export), Context X-Ray, findings and rewind.
 */
export function CycleInspectorPanel({ showRewind = true }: { showRewind?: boolean } = {}) {
  const cycle = useOptionalCycle();
  const { t } = useI18n();
  if (!cycle) return null;

  const canShowRewind = showRewind && cycle.activeCycle && (cycle.engineMode === "fake"
    ? cycle.activeCycle.rewindPoints.length > 0 : isTerminalCycle(cycle.activeCycle.state));

  return (
    <div className="cy-panel cy-inspector" aria-label={t("Cycle workspace panel", "Панель цикла")}>
      <GlobalCycleRail />
      <StatusCard />
      {cycle.activeCycle && <Suspense fallback={null}><ContextXray /></Suspense>}
      <FindingsCard />
      {canShowRewind && <Suspense fallback={<p role="status">{t("Loading rewind timeline…", "Загрузка ленты отката…")}</p>}><RewindTimeline /></Suspense>}
    </div>
  );
}

/**
 * Dock-level cycle alerts: connection recovery, one passive run outcome, queued follow-ups, retry and errors.
 * The heavy cards (status, rail, X-Ray, findings, rewind) live in the right pane; the engine/network
 * pill lives in the header.
 */
export default function CyclePanel({
  folderId,
  folderName: _folderName,
  threadId = "default",
}: {
  folderId: string | null;
  folderName: string;
  threadId?: string;
}) {
  const cycle = useOptionalCycle();
  const { t } = useI18n();
  const outcomeNotice = useCycleOutcomeNotice(folderId);
  if (!cycle) return null;

  const folderToken = cycle.activeCycle?.folderToken ?? (cycle.engineMode === "fake" ? previewFolderToken(folderId ?? "local-preview") : folderId);
  const hasFollowups = Boolean(folderToken && (() => {
    const queue = cycle.followupsFor(folderToken, threadId);
    return queue.items.length > 0 || queue.frozen;
  })());
  const hasRetry = cycle.statusUnavailable && !cycle.statusLoading;
  const hasNotice = cycle.engineMode === "real" && cycle.statusUnavailable;

  if (!hasNotice && !hasFollowups && !hasRetry && !cycle.error && !outcomeNotice) return null;

  return (
    <div className="cy-panel cy-panel-dock" aria-label={t("Cycle alerts", "Уведомления цикла")}>
      <CycleConnectionNotice />
      {outcomeNotice}
      {folderToken && <FollowupBanner folderToken={folderToken} threadId={threadId} />}
      {hasRetry && <button type="button" onClick={cycle.retryStatus}>{t("Retry cycle status", "Повторить проверку статуса")}</button>}
      {cycle.error && <p className="cy-warning" role="alert">{cycle.error}</p>}
    </div>
  );
}
