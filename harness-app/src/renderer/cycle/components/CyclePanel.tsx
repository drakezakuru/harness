import { lazy, Suspense } from "react";
import { useI18n } from "../../i18n";
import { isTerminalCycle } from "../reducer";
import { previewFolderToken, useOptionalCycle } from "../store";
import CycleConnectionNotice from "./ConnectionRecoveryNotice";
import EngineBadge from "./EngineBadge";
import FindingsCard from "./FindingsCard";
import FollowupBanner from "./FollowupBanner";
import GlobalCycleRail from "./GlobalCycleRail";
import PermissionCard from "./PermissionCard";
import PlanCard from "./PlanCard";
import QuestionCard from "./QuestionCard";
import StartCard from "./StartCard";
import StatusCard from "./StatusCard";
import type { PermissionMode } from "../../../shared/permissions";
import "./cycle.css";

const ContextXray = lazy(() => import("./ContextXray"));
const RewindTimeline = lazy(() => import("./RewindTimeline"));

export default function CyclePanel({
  folderId,
  folderName,
  threadId = "default",
  currentPermission = "ask",
}: {
  folderId: string | null;
  folderName: string;
  threadId?: string;
  currentPermission?: PermissionMode;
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
      <StartCard
        folderId={folderId}
        folderName={folderName}
        currentPermission={currentPermission}
      />
      <PlanCard key={`plan:${cycle.activeCycle?.cycle ?? "none"}:${cycle.activeCycle?.pendingPlan?.plan_id ?? ""}`} />
      <PermissionCard key={`permission:${cycle.activeCycle?.cycle ?? "none"}:${cycle.activeCycle?.pendingPermission?.permission_id ?? ""}`} />
      <QuestionCard key={`question:${cycle.activeCycle?.cycle ?? "none"}:${cycle.activeCycle?.pendingQuestions[0]?.question_id ?? ""}`} />
      <StatusCard />
      {cycle.activeCycle && <Suspense fallback={null}><ContextXray /></Suspense>}
      <FindingsCard />
      {showRewind && <Suspense fallback={<p role="status">{t("Loading rewind timeline…", "Загрузка ленты отката…")}</p>}><RewindTimeline /></Suspense>}
      {folderToken && <FollowupBanner folderToken={folderToken} threadId={threadId} currentPermission={currentPermission} />}
      {cycle.statusUnavailable && !cycle.statusLoading && <button type="button" onClick={cycle.retryStatus}>{t("Retry cycle status", "Повторить проверку статуса")}</button>}
      {cycle.error && <p className="cy-warning" role="alert">{cycle.error}</p>}
    </div>
  );
}
