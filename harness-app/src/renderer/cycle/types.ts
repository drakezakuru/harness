import type { PermissionMode } from "../../shared/permissions";
import type { ApprovalMode, CycleBudget, CycleLaunch, CyclePhase } from "../../shared/cycle-launch";
import type { SubagentColor } from "../../shared/subagents";

export type { ApprovalMode, CycleBudget, CycleLaunch, CyclePhase } from "../../shared/cycle-launch";
export type { SubagentColor } from "../../shared/subagents";

export type CycleState =
  | "idle"
  | "starting"
  | "running"
  | "waiting_plan"
  | "waiting_user"
  | "waiting_permission"
  | "waiting_children"
  | "waiting_review"
  | "stopping"
  | "stopped"
  | "completed"
  | "error"
  | "crashed"
  | "recovering";

export type CyclePresetId = "custom" | "bugfix" | "refactor" | "audit" | "migration";
export type PermissionDecision = "allow_once" | "allow_session" | "allow_project" | "deny";
export type VerificationChip = "pass" | "real_fail" | "timeout" | "infra" | "flaky";

/** Check presets (`cycle/presets.ts`) — reached from the composer through `/`. */
export interface CyclePreset {
  id: CyclePresetId;
  /** Slash name of the preset (`/bugfix`); the same in both languages. */
  slug: string;
  labelEn: string;
  labelRu: string;
  descriptionEn: string;
  descriptionRu: string;
  /** Suggested access mode; never raised above the owner's current mode. */
  recommendedPermission: PermissionMode;
  /** The preset asks for a plan first: read-only plan, owner review, then implementation. */
  planBeforeEdit: boolean;
  network: "denied" | "gate";
}

export interface CycleStage {
  id: string;
  index: number;
  total: number | null;
  title: string;
  status: "pending" | "running" | "done" | "failed" | "partial" | "aborted" | "skipped";
  summary?: string;
}

export interface QuestionOption {
  id: string;
  label: string;
  description?: string;
}

export interface PendingQuestion {
  question_id: string;
  text: string;
  options?: QuestionOption[];
  default?: string;
  why?: string;
  step: number;
  stage_id?: string | null;
  branch: string;
  source: string;
  background?: boolean;
}

export interface PendingPermissionRequest {
  permission_id: string;
  action: string;
  reason: string;
  risk: "low" | "medium" | "high";
  files: string[];
  expires_at: string;
}

export interface PlanReadyInfo {
  plan_id: string;
  summary: string;
  files_planned: string[];
  risks?: string[];
}

export interface CycleFinding {
  finding_id: string;
  severity: "critical" | "high" | "medium" | "low" | "info";
  title: string;
  reason: string;
  file?: string | null;
  line_start?: number | null;
  line_end?: number | null;
  verified_location: boolean;
  source_role: string;
  status: "open" | "fixed" | "dismissed" | "clarify";
}

/** Contract 2 `child_step.kind`. */
export type CycleSubagentStepKind = "thought" | "cmd" | "read" | "search" | "edit" | "text";

export interface CycleSubagentStep {
  kind: CycleSubagentStepKind;
  label: string;
  detail?: string;
  ms?: number;
}

export type CycleSubagentState = "running" | "completed" | "partial" | "failed" | "stopped";

export interface CycleSubagent {
  child_id: string;
  parent: string;
  role: string;
  goal: string;
  background: boolean;
  state: CycleSubagentState;
  summary?: string;
  /** Palette colour of the role template (`child_spawned.color`); null when the core sent none. */
  color?: SubagentColor | null;
  /** Model id the child runs on (`child_spawned.model`). */
  model?: string;
  /** Live feed of the child (`child_step`), newest last, capped. */
  steps: CycleSubagentStep[];
  /** Epoch ms from the envelope `ts` of `child_spawned` / `child_finished`. */
  startedAt?: number;
  finishedAt?: number;
}

/** One file change shown in the diff tab (fake-core and mock-ups; the real core answers `cycle.diff`). */
export interface CycleFileChange {
  path: string;
  status: "added" | "modified" | "deleted";
  added: number;
  removed: number;
  unified_diff?: string;
}

/** Item of the «Задачи N/M» pill. */
export interface CycleTaskItem {
  id: string;
  title: string;
  done: boolean;
  active?: boolean;
}

export interface CycleToolStep {
  step: number;
  action: string;
  phase: "started" | "completed" | "failed" | "aborted";
  note?: string;
}

export interface VerificationEvidence {
  check_id: string;
  status: VerificationChip;
  exit_code: number | null;
  error_code: string;
}

export interface CycleUsage {
  tokens_in: number;
  tokens_out: number;
  usd: number | null;
  tracked: boolean;
}

export interface BudgetWarningState {
  pct: number;
  limit_kind: string;
  threshold: number;
}

export interface RewindPoint {
  id: string;
  labelEn: string;
  labelRu: string;
  step: number;
  targetWriteSeq?: number;
  kind: "before_cycle" | "last_checkpoint" | "write_seq";
}

export interface FollowupTask {
  id: string;
  goal: string;
  createdAt: number;
}

export interface CycleSteerReceipt {
  requestId: string;
  /** Pending is local bookkeeping; only matching host events can set accepted/applied. */
  status: "pending" | "accepted" | "applied";
}

export interface ModelWaitState {
  attempt: number;
  maxAttempts: number;
  delayMs: number;
  reason: string;
  provider?: string;
  model?: string;
  fallbackTo?: string;
}

/** S134-16: the owner's last rejection, kept only until the agent moves on. */
export interface CycleUserDecision {
  kind: "permission_denied" | "plan_revise";
  step: number;
}

/** Non-owner fail-closed permission outcome (timeout/disconnect/stop); never attributed to the owner. */
export interface CyclePermissionOutcome {
  kind: "permission_timed_out" | "permission_cancelled";
  step: number;
  /** Wire `by` that caused the non-owner outcome; future non-owner values are tolerated verbatim. */
  by: string;
}

export interface CycleRunSnapshot {
  checkpointStep?: number;
  idle?: "active" | "warning" | "stalled";
  claims?: readonly import("../shell/fileClaims").FileClaimInfo[];
  suggestions?: readonly import("../components/SuggestionChips").SuggestionChip[];
  cycle: string;
  /** Opaque host attempt id; unlike session, changes on every resume. */
  generation?: string;
  folderId: string;
  folderToken: string;
  folderName: string;
  goal: string;
  /** Role of the local simulation lead (display only; real launches have no role field). */
  role?: string;
  /** Engine session id, learned from cycle.started/status; used by session preset save. */
  session?: string | null;
  /** Contract 4 launch of this run (chat-first). */
  launch?: CycleLaunch;
  approval?: ApprovalMode;
  phase?: CyclePhase;
  budget?: CycleBudget;
  model?: string;
  planBeforeEdit?: boolean;
  preset: CyclePresetId;
  permission: PermissionMode;
  network: "denied" | "gate";
  state: CycleState;
  partial: boolean;
  aborted: boolean;
  effect?: "none" | "applied" | "unknown";
  abortedStep?: number | null;
  stopReason?: string;
  step: number;
  lastSeq: number;
  stages: CycleStage[];
  activeStageId: string | null;
  steps: CycleToolStep[];
  /** In-memory receipts for this window's own steer requests; no instruction/tool text. */
  steerReceipts?: CycleSteerReceipt[];
  subagents: CycleSubagent[];
  plan?: PlanReadyInfo | null;
  pendingPlan: PlanReadyInfo | null;
  pendingQuestions: PendingQuestion[];
  pendingPermission: PendingPermissionRequest | null;
  findings: CycleFinding[];
  evidence: VerificationEvidence[];
  notChecked: string[];
  usage: CycleUsage;
  budgetWarning: BudgetWarningState | null;
  rewindPoints: RewindPoint[];
  recoveredWarning?: string | null;
  isPausedWithCheckpoint?: boolean;
  errorMessage?: string | null;
  summary?: string | null;
  limitations?: string[];
  modelWait?: ModelWaitState | null;
  lastUserDecision?: CycleUserDecision | null;
  /** Last non-owner permission outcome, cleared like the owner rejection notice when the agent moves on. */
  lastPermissionOutcome?: CyclePermissionOutcome | null;
  /** Reducer guard: the denied action's own bookkeeping `step_done` record still follows `permission.resolved`. */
  pendingPermissionBookkeeping?: boolean;
  modelsUsed: string[];
  /** Task list behind the «Задачи N/M» pill when the engine reports one (fake-core); else derived from subagents. */
  tasks?: CycleTaskItem[];
  /** File changes for fake-core mock-up runs. */
  fileChanges?: CycleFileChange[];
  /** File changes for real cycle.diff artifact, without line content. */
  cycleDiff?: CycleDiffEntry[];
}

export interface CycleDiffEntry {
  path: string;
  status: string;
  reason?: string;
  rollbackStatus?: string;
}