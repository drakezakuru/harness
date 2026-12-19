import { lazy, Suspense } from "react";
import { useI18n } from "../../i18n";
import { isTerminalCycle } from "../reducer";
import { previewFolderToken, useOptionalCycle } from "../store";
import CycleConnectionNotice from "./ConnectionRecoveryNotice";
import EngineBadge from "./EngineBadge";
import FindingsCard from "./FindingsCard";
import FollowupBanner from "./FollowupBanner";
import GlobalCycleRail from "./GlobalCycleRail";
import StatusCard from "./StatusCard";
import "./cycle.css";

const ContextXray = lazy(() => import("./ContextXray"));
const RewindTimeline = lazy(() => import("./RewindTimeline"));

/**
 * Cycle workspace panel: engine notice, cross-folder rail, status, X-Ray, findings and rewind.
 * The decision cards (question, permission, plan) render in the composer area (W046-09) and the
 * Start cycle form is gone (W046-05): Enter in the composer starts the cycle, the message is the goal.
 */
export default function CyclePanel({
  folderId,
  folderName,
  threadId = "default",
}: {
  folderId: string | null;
  folderName: string;
  threadId?: string;
}) {
  const cycle = useOptionalCycle();
  const { t } = useI18n();
  if (!cycle) return null;

  const folderToken = cycle.activeCycle?.folderToken ?? (cycle.engineMode === "fake" ? previewFolderToken(folderId ?? "local-preview") : folderId);
  const showRewind = cycle.activeCycle && (cycle.engineMode === "fake"
    ? cycle.activeCycle.rewindPoints.length > 0 : isTerminalCycle(cycle.activeCycle.state));

  return (
    <div className="cy-panel" aria-label={t("Cycle workspace panel", "Панель цикла")}>
      <EngineBadge />
      <GlobalCycleRail />
      <CycleConnectionNotice />
      <StatusCard />
      {cycle.activeCycle && <Suspense fallback={null}><ContextXray /></Suspense>}
      <FindingsCard />
      {showRewind && <Suspense fallback={<p role="status">{t("Loading rewind timeline…", "Загрузка ленты отката…")}</p>}><RewindTimeline /></Suspense>}
      {folderToken && <FollowupBanner folderToken={folderToken} threadId={threadId} />}
      {cycle.statusUnavailable && !cycle.statusLoading && <button type="button" onClick={cycle.retryStatus}>{t("Retry cycle status", "Повторить проверку статуса")}</button>}
      {cycle.error && <p className="cy-warning" role="alert">{cycle.error}</p>}
    </div>
  );
}
