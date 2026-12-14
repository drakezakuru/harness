import type { PermissionMode } from "../../shared/permissions";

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

export interface CyclePreset {
  id: CyclePresetId;
  labelEn: string;
  labelRu: string;
  descriptionEn: string;
  descriptionRu: string;
  recommendedPermission: PermissionMode;
  defaultRole: string;
  planBeforeEdit: boolean;
  network: "denied" | "gate";
}

export interface CycleDraft {
  goal: string;
  preset: CyclePresetId;
  role: string;
  permission: PermissionMode;
  planBeforeEdit: boolean;
  deadlineKind: "minutes" | "until_stop";
  deadlineMinutes: number;
  network: "denied" | "gate";
  usageTracked: boolean;
  maxUsd?: number;
  skill?: string;
  slashCommand?: string;
  overrideBadge: boolean;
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

export interface CycleSubagent {
  child_id: string;
  parent: string;
  role: string;
  goal: string;
  background: boolean;
  state: "running" | "completed" | "partial" | "failed" | "stopped";
  summary?: string;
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

export interface CycleRunSnapshot {
  checkpointStep?: number;
  idle?: "active" | "warning" | "stalled";
  claims?: readonly import("../shell/fileClaims").FileClaimInfo[];
  suggestions?: readonly import("../components/SuggestionChips").SuggestionChip[];
  cycle: string;
  folderId: string;
  folderToken: string;
  folderName: string;
  goal: string;
  role?: string;
  launchDraft?: CycleDraft;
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
  subagents: CycleSubagent[];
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
  modelsUsed: string[];
}
