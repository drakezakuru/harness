import { isPermissionMode } from "../../shared/permissions";
import { isApprovalMode, isCyclePhase, parseCycleBudget, permissionForLaunch } from "../../shared/cycle-launch";
import { isSubagentColor } from "../../shared/subagents";
import type { CycleLaunch, CycleRunSnapshot, CycleState, CycleSubagent, CycleSubagentStep, CycleTaskItem } from "./types";

type Wire = Record<string, unknown>;
export const isTerminalCycle = (state: CycleState) => ["stopped", "completed", "error", "crashed"].includes(state);
const isState = (value: unknown): value is CycleState => typeof value === "string" && [
  "idle", "starting", "running", "waiting_plan", "waiting_user", "waiting_permission", "waiting_children", "waiting_review",
  "stopping", "stopped", "completed", "error", "crashed", "recovering",
].includes(value);
const obj = (value: unknown): Wire | null => value && typeof value === "object" && !Array.isArray(value) ? value as Wire : null;
const str = (value: unknown, fallback = "") => typeof value === "string" ? value : fallback;
const num = (value: unknown, fallback = 0) => typeof value === "number" && Number.isFinite(value) ? value : fallback;
const strings = (value: unknown) => Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
const limitations = (value: unknown) => typeof value === "string" && value.trim() ? [value] : strings(value);
const objects = (value: unknown): Wire[] => Array.isArray(value) ? value.map(obj).filter((v): v is Wire => v !== null) : [];
const upsert = <T,>(list: T[], value: T, same: (item: T) => boolean): T[] => list.some(same) ? list.map(item => same(item) ? value : item) : [...list, value];

/** New projection for a contract-4 launch (chat-first). */
export function newRealRun(cycle: string, folderId: string, folderName = "", launch?: CycleLaunch): CycleRunSnapshot {
  return {
    cycle, folderId, folderToken: folderId, folderName, goal: launch?.text.trim() ?? "", role: "lead",
    session: null,
    preset: "custom", planBeforeEdit: launch?.phase === "plan",
    permission: launch ? permissionForLaunch(launch) : "ask", network: "denied",
    ...(launch ? { launch, approval: launch.approval, phase: launch.phase, budget: launch.budget ?? {}, ...(launch.model ? { model: launch.model } : {}) } : {}),
    state: "starting", partial: false, aborted: false, step: 0, lastSeq: 0, stages: [], activeStageId: null,
    steps: [], subagents: [], plan: null, pendingPlan: null, pendingQuestions: [], pendingPermission: null,
    findings: [], evidence: [], notChecked: [], usage: { tokens_in: 0, tokens_out: 0, usd: null, tracked: false },
    budgetWarning: null, rewindPoints: [], modelsUsed: [],
  };
}

function question(w: Wire): CycleRunSnapshot["pendingQuestions"][number] {
  return { question_id: str(w.question_id), text: str(w.text), step: num(w.step), branch: str(w.branch), source: str(w.source),
    options: objects(w.options).map(o => ({ id: str(o.id), label: str(o.label), description: str(o.description) || undefined })),
    default: str(w.default) || undefined, why: str(w.why) || undefined, stage_id: str(w.stage_id) || null, background: w.background === true };
}
function permission(w: Wire): CycleRunSnapshot["pendingPermission"] {
  const id = str(w.permission_id ?? w.permissionId);
  if (!id) return null;
  return { permission_id: id, action: str(w.action), reason: str(w.reason), risk: w.risk === "high" || w.risk === "low" ? w.risk : "medium",
    files: strings(w.files), expires_at: str(w.expires_at ?? w.expiresAt) };
}
function plan(w: Wire): CycleRunSnapshot["pendingPlan"] {
  return str(w.plan_id) ? { plan_id: str(w.plan_id), summary: str(w.summary), files_planned: strings(w.files_planned), risks: strings(w.risks) } : null;
}
function hasCheckpoint(w: Wire, fallback = false) {
  return typeof w.resumable === "boolean" ? w.resumable : typeof w.canResume === "boolean" ? w.canResume : Boolean(obj(w.last_checkpoint)) || fallback;
}
function stage(w: Wire): CycleRunSnapshot["stages"][number] {
  const status = w.status;
  return { id: str(w.id ?? w.stage_id), index: num(w.index), total: typeof w.total === "number" ? w.total : null, title: str(w.title ?? w.name),
    status: status === "running" || status === "done" || status === "failed" || status === "partial" || status === "aborted" || status === "skipped" ? status : "pending",
    summary: str(w.summary) || undefined };
}
function addEvidence(r: CycleRunSnapshot, w: Wire) {
  for (const ev of objects(w.evidence)) {
    const id = str(ev.check_id), status = ev.status;
    if (!id || !(status === "pass" || status === "real_fail" || status === "timeout" || status === "infra" || status === "flaky")) continue;
    r.evidence = upsert(r.evidence, { check_id: id, status, exit_code: typeof ev.exit_code === "number" ? ev.exit_code : null, error_code: str(ev.error_code) }, e => e.check_id === id);
  }
  r.notChecked = [...new Set([...r.notChecked, ...strings(w.not_checked)])];
}

// Sidecar `step` envelopes mirror every session journal record, not only model/tool turns.
// session.describe_step() normalizes `.` and any non-[a-z0-9_] character to `_` before the
// sidecar observer emits action=kind, so classification uses the same normalization and the
// live normalized journal kinds (including progress_heartbeat and breakage_report).
const normalizeStepAction = (action: string): string =>
  action.toLowerCase().replace(/[^a-z0-9_]/g, "_").slice(0, 64);

const NON_ACTION_STEP_KINDS = new Set([
  // describe_step emits `step` for journal rows with neither kind nor action.
  "step",
  // Lifecycle, context, policy and progress metadata written through session.append_step().
  "run_start", "run_resume", "agent_started", "agent_report", "zero_step_preflight", "resource_passport", "resource_admission", "resource_issuance",
  "cancel", "preset_applied", "permissions_fixed", "summary_card", "summary_card_failed",
  "progress_heartbeat", "breakage_report",
  "permission_ask", "permission_allowed", "permission_denied", "permission_prompt_user",
  "permission_rule_loaded", "permission_rule_error", "policy_allow_ignored_untrusted",
  "permission_event",
  "approval_saved", "approval_save_refused", "approval_epoch_changed",
  "approval_rejected_all", "approval_store_error", "approval_durability_unknown",
  "context_error", "context_refs", "instructions_loaded", "context_edit",
  "compaction", "compaction_summary",
  "steer_in_context", "steer_applied",
  "prefix_drift", "output_limit", "empty_reply", "goal_circuit_breaker", "goal_verify",
  "protocol_error", "tool_timeout", "repeated_action", "repeat_guard", "completion_gate_blocked",
  "workspace_trust_required",
  "background_stopped", "background_start", "background_stop", "background_complete", "background_result",
  "child_worktree_failed", "child_instructions_failed", "child_instructions_injected",
  "child_isolation_failed", "child_isolation_degraded", "delegation_decision",
  "memory", "memory_error", "image_attach_error",
  "model_switched", "model_fallback", "model_route",
  "plan_ready", "plan_approved",
  "plan_split_ready", "plan_run_finished", "plan_wave_started", "plan_wave_finished",
  "plan_zone_started", "plan_zone_finished", "plan_zone_rejected", "plan_zone_stagnant",
  "plan_zone_merge_started", "plan_zone_merged",
  "acceptance_opened", "acceptance_closed", "acceptance_revision", "acceptance_stagnant",
  "acceptance_evidence_rejected", "acceptance_finish_blocked",
  "path_rule_injected", "path_rule_deduped", "path_rule_error",
  "restore", "edit_and_resend",
  "todo_write", "sprint", "floor_denied",
  "edit_failed", "system_reminder", "auto_commit",
  "tool_intent", "turn_interrupted",
]);

// sidecar._review_cycle() checks verification through _confirm_handler("verify <check_id>",
// "Run trusted local verification") after the run finished. Its denial is not followed by a
// denied-action `step_done` record, so it must not consume the next repair action as bookkeeping.
const isReviewVerificationRequest = (request: CycleRunSnapshot["pendingPermission"]): boolean =>
  request !== null && request.reason === "Run trusted local verification" && request.action.startsWith("verify ");

const MAX_CHILD_STEPS = 200;
const CHILD_KINDS = new Set(["thought", "cmd", "read", "search", "edit", "text"]);
function childStep(w: Wire): CycleSubagentStep {
  const kind = CHILD_KINDS.has(str(w.kind)) ? str(w.kind) as CycleSubagentStep["kind"] : "text";
  return { kind, label: str(w.label), ...(str(w.detail) ? { detail: str(w.detail) } : {}),
    ...(typeof w.ms === "number" && Number.isFinite(w.ms) && w.ms >= 0 ? { ms: w.ms } : {}) };
}
function childState(value: unknown): CycleSubagent["state"] {
  if (value === "failed" || value === "error" || value === "crashed") return "failed";
  if (value === "stopped" || value === "cancelled" || value === "canceled" || value === "interrupted") return "stopped";
  if (value === "partial") return "partial";
  return "completed";
}

export function projectCycleEvent(previous: CycleRunSnapshot, w: Wire): CycleRunSnapshot {
  // Generation is the host attempt, not the engine session (which can change within a plan/build run).
  if (previous.generation && w.generation !== undefined && w.generation !== previous.generation) return previous;
  const seq = w.seq === undefined ? previous.lastSeq : num(w.seq, -1);
  if (w.seq !== undefined && (!Number.isSafeInteger(seq) || seq <= previous.lastSeq)) return previous;
  // A late lifecycle update cannot reopen a terminal cycle; explicit resume resets the projection.
  if (isTerminalCycle(previous.state) && w.event !== "checkpoint") return previous;
  const r = { ...previous, generation: str(w.generation) || previous.generation, lastSeq: seq, step: num(w.step, previous.step) };
  const end = (state: CycleState, reason: string, partial: boolean) => {
    r.state = state; r.stopReason = reason; r.partial = partial;
    r.pendingPlan = null; r.pendingQuestions = []; r.pendingPermission = null;
    r.lastUserDecision = null;
    r.lastPermissionOutcome = null;
    r.pendingPermissionBookkeeping = false;
  };
  const unblocked = (): CycleState => r.pendingQuestions.some(q => !q.background) ? "waiting_user" : r.pendingPermission ? "waiting_permission" : r.pendingPlan ? "waiting_plan" : "running";
  switch (w.event) {
    case "cycle.started": case "cycle.resumed": case "cycle.recovered":
      r.state = "running"; r.goal = str(w.goal, r.goal);
      if (str(w.session)) r.session = str(w.session);
      r.lastUserDecision = null;
      r.lastPermissionOutcome = null;
      r.pendingPermissionBookkeeping = false;
      if (isPermissionMode(w.permission)) r.permission = w.permission;
      if (Array.isArray(w.stages)) r.stages = objects(w.stages).map(stage).filter(s => s.id);
      if (w.event === "cycle.recovered") r.recoveredWarning = str(w.warning) || null;
      break;
    case "steer.accepted": case "steer.applied": {
      const requestId = str(w.request_id);
      if (!requestId) break;
      r.steerReceipts = r.steerReceipts?.map(receipt => receipt.requestId === requestId && receipt.status !== "applied"
        ? { ...receipt, status: w.event === "steer.applied" ? "applied" : "accepted" }
        : receipt);
      break;
    }
    case "plan.ready": r.plan = plan(w); r.pendingPlan = r.plan; r.state = "waiting_plan"; break;
    case "plan.approved": {
      const applies = !w.plan_id || r.pendingPlan?.plan_id === w.plan_id;
      if (applies) {
        r.pendingPlan = null;
        if (w.decision === "revise") r.lastUserDecision = { kind: "plan_revise", step: r.step };
        else if (w.decision === "approve") r.lastUserDecision = null;
        if (w.decision === "revise" || w.decision === "approve") {
          r.lastPermissionOutcome = null;
          r.pendingPermissionBookkeeping = false;
        }
      }
      r.state = unblocked(); break;
    }
    case "plan.revised": case "plan.revise": case "plan.resolved":
      if (!w.plan_id || r.pendingPlan?.plan_id === w.plan_id) r.pendingPlan = null;
      r.state = unblocked(); break;
    case "question": {
      const q = question(w);
      if (q.question_id) r.pendingQuestions = upsert(r.pendingQuestions, q, item => item.question_id === q.question_id);
      if (!q.background) r.state = "waiting_user";
      break;
    }
    case "question.answered": r.pendingQuestions = r.pendingQuestions.filter(q => q.question_id !== w.question_id); r.lastUserDecision = null; r.lastPermissionOutcome = null; r.pendingPermissionBookkeeping = false; r.state = unblocked(); break;
    case "permission.request": r.pendingPermission = permission(w); r.pendingPermissionBookkeeping = false; r.state = "waiting_permission"; break;
    case "permission.resolved": {
      const request = r.pendingPermission;
      if (!request || request.permission_id === w.permission_id) {
        r.pendingPermission = null;
        const by = w.by;
        // Legacy constructors omitted `by`; explicit owner and absent-by keep owner attribution.
        const owner = by === undefined || by === "owner";
        if (w.decision === "deny") {
          if (owner) {
            r.lastUserDecision = { kind: "permission_denied", step: r.step };
            r.lastPermissionOutcome = null;
          } else {
            r.lastUserDecision = null;
            r.lastPermissionOutcome = {
              kind: by === "timeout" ? "permission_timed_out" : "permission_cancelled",
              step: r.step,
              by: typeof by === "string" ? by : "unknown",
            };
          }
          // A normal denied action appends its own `_done_step` record next as a `step_done`
          // envelope; consume exactly that bookkeeping step, not the agent's next real action.
          r.pendingPermissionBookkeeping = !isReviewVerificationRequest(request);
        } else if (w.decision !== undefined) {
          r.lastUserDecision = null;
          r.lastPermissionOutcome = null;
          r.pendingPermissionBookkeeping = false;
        }
      }
      r.state = unblocked(); break;
    }
    case "stage.started": case "stage.finished": {
      const s = stage({ ...obj(w.stage), stage_id: w.stage_id, status: w.event === "stage.started" ? "running" : w.status, summary: w.summary });
      if (s.id) { r.stages = upsert(r.stages, s, item => item.id === s.id); r.activeStageId = s.id; }
      addEvidence(r, w); break;
    }
    case "step": case "step.aborted": {
      if (!r.modelWait?.fallbackTo) r.modelWait = null;
      const phase = w.event === "step.aborted" ? "aborted" : w.phase;
      const action = str(w.action);
      const normalizedAction = normalizeStepAction(action);
      // Permission rejection notices survive the denied action's own bookkeeping `step_done`
      // record and later journal metadata; only the next real tool/model action clears them.
      const metadata = w.event === "step" && NON_ACTION_STEP_KINDS.has(normalizedAction);
      const deniedBookkeeping = w.event === "step" && phase === "completed"
        && normalizedAction === "step_done" && r.pendingPermissionBookkeeping === true;
      if (r.pendingPermissionBookkeeping) {
        if (deniedBookkeeping) r.pendingPermissionBookkeeping = false;
        else if (!metadata && r.step > (r.lastPermissionOutcome?.step ?? r.lastUserDecision?.step ?? r.step - 1)) {
          r.pendingPermissionBookkeeping = false;
        }
      }
      if (!metadata && !deniedBookkeeping) {
        if (r.lastUserDecision && r.step > r.lastUserDecision.step) r.lastUserDecision = null;
        if (r.lastPermissionOutcome && r.step > r.lastPermissionOutcome.step) r.lastPermissionOutcome = null;
      }
      if (phase === "started" || phase === "completed" || phase === "failed" || phase === "aborted") {
        r.steps = [...r.steps, { step: r.step, action, phase, note: str(w.note ?? w.reason) || undefined }];
      }
      if (w.event === "step.aborted") r.aborted = true;
      break;
    }
    case "child.started": case "child.finished": {
      const id = str(w.child_id);
      if (id) {
        const p = r.subagents.find(c => c.child_id === id);
        const state = w.event === "child.started" ? "running" : w.status === "failed" || w.status === "stopped" || w.status === "partial" ? w.status : "completed";
        r.subagents = upsert(r.subagents, { ...p, child_id: id, parent: str(w.parent, p?.parent), goal: str(w.goal, p?.goal), role: str(w.role, p?.role), background: p?.background ?? Boolean(w.background), state, summary: str(w.summary) || undefined, steps: p?.steps ?? [] }, c => c.child_id === id);
      }
      if (r.state === "waiting_children" && r.subagents.every(c => c.state !== "running")) r.state = unblocked();
      break;
    }
    case "child_spawned": case "child_step": case "child_finished": {
      const id = str(w.child_id);
      if (!id) break;
      const p = r.subagents.find(c => c.child_id === id);
      const base: CycleSubagent = p ?? { child_id: id, parent: str(w.parent, "root"), role: str(w.role), goal: str(w.goal), background: false, state: "running", steps: [] };
      const at = Date.parse(str(w.ts));
      let next: CycleSubagent;
      if (w.event === "child_spawned") {
        next = { ...base, parent: str(w.parent, base.parent), role: str(w.role, base.role), goal: str(w.goal, base.goal),
          color: isSubagentColor(w.color) ? w.color : base.color ?? null, model: str(w.model) || base.model, state: "running",
          ...(Number.isFinite(at) ? { startedAt: at } : {}) };
      } else if (w.event === "child_step") {
        next = { ...base, steps: [...base.steps, childStep(w)].slice(-MAX_CHILD_STEPS) };
      } else {
        next = { ...base, state: childState(w.state), summary: str(w.summary) || base.summary, ...(Number.isFinite(at) ? { finishedAt: at } : {}) };
      }
      r.subagents = upsert(r.subagents, next, c => c.child_id === id);
      if (r.state === "waiting_children" && r.subagents.every(c => c.state !== "running")) r.state = unblocked();
      break;
    }
    case "waiting_children": r.state = "waiting_children"; break;
    case "todo.updated": {
      const items = Array.isArray(w.items) ? w.items : [];
      r.tasks = items.flatMap((raw, idx) => {
        if (!raw || typeof raw !== "object") return [];
        const rec = raw as Record<string, unknown>;
        const title = str(rec.content);
        if (!title) return [];
        const status = str(rec.status);
        return [{ id: `todo-${idx}`, title, done: status === "completed", active: status === "in_progress" }];
      });
      break;
    }
    case "provider.retry":
      r.modelWait = {
        attempt: num(w.attempt),
        maxAttempts: num(w.max_attempts),
        delayMs: num(w.delay_ms),
        reason: str(w.reason),
        provider: str(w.provider) || undefined,
        model: str(w.model) || undefined,
      };
      break;
    case "provider.fallback":
      r.modelWait = {
        attempt: 0,
        maxAttempts: 0,
        delayMs: 0,
        reason: str(w.reason),
        model: str(w.from_model) || undefined,
        fallbackTo: str(w.to_model) || undefined,
      };
      break;
    case "usage":
      if (!r.modelWait?.fallbackTo) r.modelWait = null;
      r.usage = { tokens_in: num(w.tokens_in), tokens_out: num(w.tokens_out), tracked: w.tracked === true, usd: typeof w.usd === "number" ? w.usd : null };
      break;
    case "budget.warning": r.budgetWarning = { pct: num(w.pct), limit_kind: str(w.limit_kind), threshold: num(w.threshold) }; break;
    case "heartbeat":
      if (w.idle === "active" || w.idle === "warning" || w.idle === "stalled") r.idle = w.idle;
      r.claims = objects(w.claims).filter(c => typeof c.path === "string" && typeof c.worker_id === "string" && typeof c.tab_id === "string" && typeof c.expires_at === "number")
        .map(c => ({ path: str(c.path), workerId: str(c.worker_id), tabId: str(c.tab_id), expiresAt: num(c.expires_at) * 1000 }));
      break;
    case "checkpoint":
      // Resume durability does not imply the file versions needed for rewind still exist.
      if (w.durable === true) {
        r.isPausedWithCheckpoint = true;
        if (typeof w.step === "number" && Number.isSafeInteger(w.step) && w.step >= 0) r.checkpointStep = w.step;
      }
      break;
    case "findings": case "findings.updated": {
      if (w.awaiting_triage === true) r.state = "waiting_review";
      else if (w.awaiting_triage === false && r.state === "waiting_review") r.state = unblocked();
      for (const f of objects(w.findings)) {
        const id = str(f.finding_id), severity = f.severity, status = f.status;
        if (!id) continue;
        r.findings = upsert(r.findings, { finding_id: id, severity: severity === "critical" || severity === "high" || severity === "medium" || severity === "low" ? severity : "info",
          title: str(f.title), reason: str(f.reason), file: str(f.file) || null,
          line_start: typeof f.line_start === "number" ? f.line_start : null, line_end: typeof f.line_end === "number" ? f.line_end : null,
          verified_location: f.verified_location === true, source_role: str(f.source_role), status: status === "fixed" || status === "dismissed" || status === "clarify" ? status : "open" }, f => f.finding_id === id);
      }
      break;
    }
    case "stopping": if (!isTerminalCycle(r.state)) r.state = "stopping"; break;
    case "stopped": {
      r.modelWait = null;
      const reason = str(w.reason, "unknown");
      const normal = ["user", "global_stop", "deadline", "budget_exceeded", "seconds_exhausted", "shutdown", "stopped", "interrupt", "graceful", "user_interrupt", "verification_failed", "dispute_unresolved", "window_close", "disconnect"].includes(reason);
      end(reason === "crash" ? "crashed" : normal ? "stopped" : "error", reason, true);
      if (typeof w.aborted_step === "number") r.abortedStep = w.aborted_step;
      r.isPausedWithCheckpoint = hasCheckpoint(w, r.isPausedWithCheckpoint); r.modelsUsed = strings(w.models_used); break;
    }
    case "finished": {
      if (!r.modelWait?.fallbackTo) r.modelWait = null;
      const reason = str(w.stop_reason, "unknown");
      const partial = w.partial !== false || reason !== "finish" || (typeof w.exit_code === "number" && w.exit_code !== 0);
      end(!partial ? "completed" : ["finish", "stopped", "deadline", "budget_exceeded", "seconds_exhausted", "verification_failed", "dispute_unresolved", "waiting_resources"].includes(reason) ? "stopped" : "error", reason, partial);
      r.summary = str(w.summary) || null;
      r.claims = [];
      r.idle = "active";
      r.suggestions = objects(w.suggestions).filter(c => typeof c.label === "string" && typeof c.prompt === "string")
        .slice(0, 2).map(c => ({ label: str(c.label), prompt: str(c.prompt), description: str(c.description) }));
      r.limitations = limitations(w.limitations);
      r.modelsUsed = strings(w.models_used); addEvidence(r, w); break;
    }
    case "error":
      r.errorMessage = str(w.message) || str(w.code) || null;
      if (w.fatal === true) end(w.code === "crash" ? "crashed" : "error", str(w.code), true);
      break;
  }
  if (w.effect === "none" || w.effect === "applied" || w.effect === "unknown") r.effect = w.effect;
  if (w.aborted === true) r.aborted = true;
  return r;
}

export function cycleStatusRow(value: unknown): Wire & { cycle: string; folderId: string; state: CycleState } | null {
  const w = obj(value);
  return w && typeof w.cycle === "string" && w.cycle.length > 0 && typeof w.folderId === "string" && w.folderId.length > 0 && isState(w.state)
    ? w as Wire & { cycle: string; folderId: string; state: CycleState } : null;
}

/** Shared by the reducer and cursor owner: a rejected row must never advance either projection. */
export function canApplyCycleStatus(previous: CycleRunSnapshot | undefined, w: NonNullable<ReturnType<typeof cycleStatusRow>>): boolean {
  const seq = w.last_seq ?? w.lastSeq;
  if (seq !== undefined && (typeof seq !== "number" || !Number.isSafeInteger(seq) || seq < 0)) return false;
  if (!previous) return true;
  if (previous.folderId !== w.folderId || isTerminalCycle(previous.state)) return false;
  if (previous.generation && w.generation !== undefined && w.generation !== previous.generation) return false;
  return num(seq) > previous.lastSeq;
}

type Action = { type: "launch"; run: CycleRunSnapshot }
  | { type: "generation"; cycle: string; generation: string }
  | { type: "launchFailed"; cycle: string; previous?: CycleRunSnapshot }
  | { type: "cycleDiff"; cycle: string; entries: NonNullable<CycleRunSnapshot["cycleDiff"]> }
  | { type: "steerSent"; cycle: string; requestId: string }
  | { type: "steerFailed"; cycle: string; requestId: string }
  | { type: "statuses"; rows: unknown[] }
  | { type: "event"; cycle: string; folderId?: string; envelope: Wire };

export function realCycleReducer(runs: CycleRunSnapshot[], action: Action): CycleRunSnapshot[] {
  if (action.type === "statuses") {
    return action.rows.reduce<CycleRunSnapshot[]>((list, item) => {
      const w = cycleStatusRow(item);
      if (!w) return list;
      const p = list.find(r => r.cycle === w.cycle);
      const seq = num(w.last_seq ?? w.lastSeq);
      if (!canApplyCycleStatus(p, w)) return list;
      let r = p ?? newRealRun(w.cycle, w.folderId);
      if (!p) {
        for (const event of objects(w.recent_events)) {
          if (!Number.isSafeInteger(event.seq) || num(event.seq) > seq ||
              (event.cycle !== undefined && event.cycle !== w.cycle) ||
              (event.generation !== undefined && event.generation !== w.generation)) continue;
          r = projectCycleEvent(r, event);
        }
        if (w.history_truncated === true) r.recoveredWarning = "Only the recent event history is shown; earlier entries remain in the session journal.";
      }
      const pending = obj(w.pending_permission), pendingPlan = obj(w.pending_plan);
      // The host snapshot wraps findings in the same envelope used for live events.
      const findings = obj(w.findings);
      const updated = findings ? projectCycleEvent({ ...r, state: "running", lastSeq: -1 }, { ...findings, event: "findings", seq: 0 }) : r;
      let budget = r.budget;
      if (w.budget !== undefined) {
        try { budget = parseCycleBudget(w.budget); } catch { /* Preserve the last valid budget. */ }
      }
      const next: CycleRunSnapshot = { ...updated, state: w.state, lastSeq: seq, step: num(w.step), folderToken: str(w.folderToken, r.folderToken),
        folderName: str(w.folderName, r.folderName),
        session: str(w.session, r.session ?? "") || null,
        generation: str(w.generation) || r.generation,
        goal: str(w.goal, r.goal), partial: w.partial === true, stopReason: str(w.stop_reason ?? w.stopReason) || r.stopReason,
        permission: isPermissionMode(w.permission) ? w.permission : r.permission, network: w.network === "gate" || w.network === "denied" ? w.network : r.network,
        role: str(w.role) || r.role, planBeforeEdit: typeof w.plan_before_edit === "boolean" ? w.plan_before_edit : r.planBeforeEdit,
        approval: isApprovalMode(w.approval) ? w.approval : r.approval, phase: isCyclePhase(w.phase) ? w.phase : r.phase,
        model: str(w.model) || r.model, pendingQuestions: isTerminalCycle(w.state) ? [] : objects(w.pending_questions).map(question).filter(q => q.question_id),
        pendingPermission: !isTerminalCycle(w.state) && pending ? permission(pending) : null, pendingPlan: !isTerminalCycle(w.state) && pendingPlan ? plan(pendingPlan) : null,
        plan: pendingPlan ? plan(pendingPlan) : r.plan,
        summary: str(w.summary) || r.summary,
        budget,
        effect: w.effect === "none" || w.effect === "applied" || w.effect === "unknown" ? w.effect : r.effect,
        aborted: typeof w.aborted === "boolean" ? w.aborted : r.aborted,
        abortedStep: typeof w.aborted_step === "number" ? w.aborted_step : r.abortedStep,
        modelsUsed: Array.isArray(w.models_used) ? strings(w.models_used) : r.modelsUsed,
        limitations: w.limitations !== undefined ? limitations(w.limitations) : r.limitations,
        checkpointStep: typeof obj(w.last_checkpoint)?.step === "number" ? num(obj(w.last_checkpoint)?.step) : r.checkpointStep,
        isPausedWithCheckpoint: hasCheckpoint(w, r.isPausedWithCheckpoint) };
      addEvidence(next, w);
      return upsert(list, next, item => item.cycle === w.cycle);
    }, runs);
  }
  if (action.type === "launch") return [action.run, ...runs.filter(r => r.cycle !== action.run.cycle)];
  if (action.type === "generation") return runs.map(run => run.cycle === action.cycle && !run.generation
    ? { ...run, generation: action.generation } : run);
  if (action.type === "cycleDiff") return runs.map(run => run.cycle === action.cycle ? { ...run, cycleDiff: action.entries } : run);
  if (action.type === "steerSent" || action.type === "steerFailed") return runs.map(run => {
    if (run.cycle !== action.cycle) return run;
    const receipts = run.steerReceipts ?? [];
    if (action.type === "steerFailed") return { ...run, steerReceipts: receipts.filter(receipt => receipt.requestId !== action.requestId) };
    if (isTerminalCycle(run.state) || receipts.some(receipt => receipt.requestId === action.requestId)) return run;
    return { ...run, steerReceipts: [...receipts, { requestId: action.requestId, status: "pending" }] };
  });
  const p = runs.find(r => r.cycle === action.cycle);
  if (action.type === "launchFailed") {
    if (p && p.lastSeq > 0) return runs;
    return action.previous ? upsert(runs, action.previous, r => r.cycle === action.cycle) : runs.filter(r => r.cycle !== action.cycle);
  }
  if (p && action.folderId && p.folderId !== action.folderId) return runs;
  if (!p && !action.folderId) return runs;
  const run = p ?? newRealRun(action.cycle, action.folderId!);
  const next = projectCycleEvent(run, action.envelope);
  return next === run ? runs : upsert(runs, next, r => r.cycle === action.cycle);
}

/** Subagents still working (the «Активно N» pill and its avatar stack). */
export function selectActiveSubagents(run: CycleRunSnapshot | null | undefined): CycleSubagent[] {
  return run ? run.subagents.filter(c => c.state === "running") : [];
}

export interface CycleTaskProgress {
  done: number;
  total: number;
  items: CycleTaskItem[];
  source: "tasks" | "subagents";
}

/**
 * «Задачи N/M»: the engine task list when the run has one; otherwise every subagent is one task
 * (the core has no todo event in the protocol yet). Returns null when there is nothing to count.
 */
export function selectTaskProgress(run: CycleRunSnapshot | null | undefined): CycleTaskProgress | null {
  if (!run) return null;
  if (run.tasks && run.tasks.length) {
    return { done: run.tasks.filter(t => t.done).length, total: run.tasks.length, items: run.tasks, source: "tasks" };
  }
  if (!run.subagents.length) return null;
  const items = run.subagents.map(c => ({ id: c.child_id, title: c.goal || c.role, done: c.state !== "running", active: c.state === "running" }));
  return { done: items.filter(t => t.done).length, total: items.length, items, source: "subagents" };
}

/** Elapsed time of a subagent: finished − started, or now − started while running; else the sum of step times. */
export function subagentElapsedMs(child: CycleSubagent, now = Date.now()): number {
  if (child.startedAt !== undefined && (child.finishedAt !== undefined || child.state === "running")) {
    return Math.max(0, (child.finishedAt ?? now) - child.startedAt);
  }
  return child.steps.reduce((sum, step) => sum + (step.ms ?? 0), 0);
}
