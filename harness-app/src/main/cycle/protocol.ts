import { ContractError, utf8ByteLength } from "../../shared/contract";

export const PROTOCOL_VERSION = 1 as const;
export const MAX_FRAME_BYTES = 65_536;

export const VALID_COMMANDS = new Set([
  "start",
  "btw",
  "steer",
  "stop",
  "answer",
  "permission",
  "plan.approve",
  "limits.update",
  "findings.triage",
  "status",
  "shutdown",
]);

export const CYCLE_STATES = [
  "idle",
  "starting",
  "running",
  "waiting_plan",
  "waiting_review",
  "waiting_user",
  "waiting_permission",
  "waiting_children",
  "stopping",
  "stopped",
  "completed",
  "error",
  "crashed",
  "recovering",
] as const;
export type CycleState = (typeof CYCLE_STATES)[number];

export const TERMINAL_CYCLE_STATES = new Set<CycleState>(["stopped", "completed", "error", "crashed"]);

export const CHILD_STEP_KINDS = new Set(["thought", "cmd", "read", "search", "edit", "text"]);
export const MAX_CHILD_TEXT_CHARS = 4000;

export const PERMISSION_DECISIONS = new Set(["allow_once", "allow_session", "allow_project", "deny"]);
export const EFFECT_VALUES = new Set(["none", "applied", "unknown"]);
export const STAGE_STATUS_VALUES = new Set(["pending", "running", "done", "failed", "partial", "aborted", "skipped"]);

export const STOPPED_REASONS = new Set([
  "user",
  "deadline",
  "budget_exceeded",
  "seconds_exhausted",
  "verification_failed",
  "dispute_unresolved",
  "model_error",
  "protocol_errors",
  "child_crash",
  "crash",
  "window_close",
  "interrupt",
  "disconnect",
  "shutdown",
]);

export const FINISHED_STOP_REASONS = new Set([
  "finish",
  "stopped",
  "deadline",
  "budget_exceeded",
  "seconds_exhausted",
  "verification_failed",
  "dispute_unresolved",
  "error",
  "model_error",
  "protocol_errors",
  "child_crash",
  "waiting_resources",
]);

export const ALIAS_FORBIDDEN_IN_OUTPUT = new Set([
  "cycleId",
  "questionId",
  "optionIndex",
  "interrupted",
  "type",
]);

export const ENVELOPE_FIELDS = new Set([
  "v",
  "event",
  "event_id",
  "seq",
  "cycle",
  "session",
  "ts",
  "step",
  "agent",
  "stage_id",
  "partial",
  "aborted",
  "effect",
]);

export const EVENT_SPECIFIC_FIELDS: Record<string, ReadonlySet<string>> = {
  ready: new Set(["v", "event", "event_id", "ts", "sidecar_version", "capabilities"]),
  "cycle.started": new Set(["goal", "session", "permission", "engine_approval", "deadline", "stages"]),
  "cycle.resumed": new Set(["from_step", "stage"]),
  "cycle.recovered": new Set(["previous_cycle", "checkpoint", "warning"]),
  "stage.started": new Set(["stage"]),
  "stage.finished": new Set(["stage", "status", "summary", "evidence", "not_checked", "files"]),
  step: new Set(["step", "action", "phase", "note"]),
  "step.aborted": new Set(["step", "action", "effect", "reason"]),
  "child.started": new Set(["child_id", "parent", "role", "goal", "background", "max_turns", "task_id"]),
  "child.finished": new Set(["child_id", "status", "summary", "stop_reason", "partial", "task_id"]),
  waiting_children: new Set(),
  // Contract 2 (0.1.4.6): live subagent events; only added, the dotted child.* events above stay unchanged.
  child_spawned: new Set(["child_id", "parent", "role", "goal", "color", "model"]),
  child_step: new Set(["child_id", "kind", "label", "detail", "ms"]),
  child_finished: new Set(["child_id", "state", "summary"]),
  "permission.request": new Set(["permission_id", "action", "reason", "risk", "files", "expires_at"]),
  "permission.resolved": new Set(["permission_id", "decision", "by"]),
  question: new Set(["question_id", "text", "options", "default", "why", "step", "stage_id", "branch", "source",
    "header", "multiple", "custom", "background", "notes", "questions"]),
  "question.answered": new Set(["question_id", "answer", "by", "background"]),
  "steer.accepted": new Set(["request_id", "kind"]),
  "steer.applied": new Set(["request_id", "step"]),
  checkpoint: new Set(["step", "path", "reason", "durable"]),
  stopping: new Set(["mode", "request_id", "target"]),
  "stop.deferred": new Set(["mode", "request_id", "tool", "effect"]),
  stopped: new Set(["reason", "partial", "aborted", "effect", "last_checkpoint", "aborted_step", "models_used"]),
  finished: new Set([
    "suggestions", "summary",
    "partial",
    "stop_reason",
    "exit_code",
    "stage",
    "limitations",
    "evidence",
    "not_checked",
    "models_used",
  ]),
  "plan.ready": new Set(["plan_id", "summary", "files_planned", "risks"]),
  "plan.approved": new Set(["plan_id", "decision"]),
  findings: new Set(["verdict", "summary", "findings", "recommendations", "awaiting_triage"]),
  "arbiter.started": new Set(["dispute_id", "round", "roles"]),
  "arbiter.finished": new Set(["dispute_id", "verdict", "summary"]),
  "provider.retry": new Set(["attempt", "max_attempts", "delay_ms", "reason", "provider", "model"]),
  "provider.fallback": new Set(["from_model", "to_model", "reason", "owner_approved"]),
  usage: new Set(["tokens_in", "tokens_out", "usd", "tracked"]),
  "budget.warning": new Set(["pct", "limit_kind", "threshold"]),
  "todo.updated": new Set(["items", "counts"]),
  error: new Set(["code", "message", "fatal", "step"]),
  heartbeat: new Set(["step", "elapsed_ms", "activity", "idle", "claims"]),
};

export const COMMAND_ALLOWED_FIELDS: Record<string, ReadonlySet<string>> = {
  start: new Set([
    "v",
    "id",
    "cmd",
    "cycle",
    "session",
    "resume",
    "workspace",
    "folder_token",
    "goal",
    "role",
    "permission",
    "engine_approval",
    "deadline",
    "stages",
    "network",
    "limits",
    "plan_before_edit",
    "verification_policy",
    "usage_tracked",
    "mode",
  ]),
  btw: new Set(["v", "id", "cmd", "text"]),
  steer: new Set(["v", "id", "cmd", "request_id", "kind", "text", "agent"]),
  stop: new Set(["v", "id", "cmd", "mode", "target", "child", "reason"]),
  answer: new Set(["v", "id", "cmd", "question_id", "option_id", "text"]),
  permission: new Set(["v", "id", "cmd", "permission_id", "decision", "note"]),
  "plan.approve": new Set(["v", "id", "cmd", "plan_id", "decision", "note"]),
  "limits.update": new Set(["v", "id", "cmd", "limits"]),
  "findings.triage": new Set([
    "v",
    "id",
    "cmd",
    "finding_id",
    "action",
    "safe_rel_path",
    "line_start",
    "line_end",
    "note",
    "reason",
  ]),
  status: new Set(["v", "id", "cmd"]),
  shutdown: new Set(["v", "id", "cmd"]),
};

export class ProtocolValidationError extends ContractError {
  constructor(code: string, message: string) {
    const cat =
      code === "sidecar_protocol"
        ? "protocol"
        : code === "forbidden"
          ? "forbidden"
          : "invalid_request";
    super(cat, code, message);
    this.name = "ProtocolValidationError";
  }
}

export function encodeProtocolFrame(obj: Record<string, unknown>): string {
  const line = JSON.stringify(obj);
  if (utf8ByteLength(line) + 1 > MAX_FRAME_BYTES) {
    throw new ProtocolValidationError("payload_too_large", "frame exceeds 64 KiB limit");
  }
  return line;
}

/**
 * Engine approval for a sidecar `start` (mirror of `sidecar.py::resolve_engine_approval`). Derived from `permission`,
 * or an explicit compatible mode: `full` ↔ `ultra`; `ask` ↔ `careful` | `smart` | `always`; `read_only` ↔ `careful`.
 */
export function deriveEngineApproval(permission: unknown, explicitApproval?: unknown): "careful" | "smart" | "ultra" | "always" {
  if (permission !== "read_only" && permission !== "ask" && permission !== "full") {
    throw new ProtocolValidationError("invalid_request", `invalid permission: ${String(permission)}`);
  }
  const expected: "careful" | "ultra" = permission === "full" ? "ultra" : "careful";
  if (permission === "ask" && (explicitApproval === "smart" || explicitApproval === "always")) {
    return explicitApproval;
  }
  if (explicitApproval !== undefined && explicitApproval !== null) {
    if ((explicitApproval !== "careful" && explicitApproval !== "ultra") || explicitApproval !== expected) {
      throw new ProtocolValidationError(
        "invalid_request",
        `engine_approval ${String(explicitApproval)} conflicts with permission ${permission}`,
      );
    }
  }
  return expected;
}

/** Total truth-table state transition function (`PROTOCOL.md §6.2`). */
export function reduceCycleState(
  currentState: CycleState,
  event: Record<string, unknown>,
): { state: CycleState; partial: boolean } {
  const ev = event["event"];
  if (ev === "ready") return { state: currentState, partial: false };
  if (ev === "cycle.started" || ev === "cycle.resumed" || ev === "cycle.recovered") {
    return { state: "running", partial: false };
  }
  if (ev === "plan.ready") return { state: "waiting_plan", partial: false };
  if (ev === "plan.approved" && currentState === "waiting_plan") return { state: "running", partial: false };
  if (ev === "findings") {
    if (currentState === "running" && event["awaiting_triage"] === true) return { state: "waiting_review", partial: false };
    if (currentState === "waiting_review" && event["awaiting_triage"] === false) return { state: "running", partial: false };
  }
  if (ev === "question") return { state: event["background"] === true ? currentState : "waiting_user", partial: false };
  if (ev === "question.answered" && currentState === "waiting_user" && event["background"] !== true) return { state: "running", partial: false };
  if (ev === "permission.request") return { state: "waiting_permission", partial: false };
  if (ev === "permission.resolved" && currentState === "waiting_permission") return { state: "running", partial: false };
  if (ev === "stopping") return { state: "stopping", partial: false };
  if (ev === "waiting_children") return { state: "waiting_children", partial: false };
  if (ev === "child.finished") {
    return {
      state: currentState === "waiting_children" ? "running" : currentState,
      partial: Boolean(event["partial"]),
    };
  }
  if (ev === "finished") {
    const partial = Boolean(event["partial"]);
    const sr = event["stop_reason"];
    if (typeof sr !== "string" || !FINISHED_STOP_REASONS.has(sr)) {
      return { state: "error", partial: true };
    }
    if (!partial) {
      return sr === "finish" ? { state: "completed", partial: false } : { state: "error", partial: true };
    }
    if (
      sr === "finish" ||
      sr === "stopped" ||
      sr === "deadline" ||
      sr === "budget_exceeded" ||
      sr === "seconds_exhausted" ||
      sr === "verification_failed" ||
      sr === "dispute_unresolved" ||
      sr === "waiting_resources"
    ) {
      return { state: "stopped", partial: true };
    }
    return { state: "error", partial: true };
  }
  if (ev === "stopped") {
    const reason = event["reason"];
    if (typeof reason !== "string" || !STOPPED_REASONS.has(reason)) {
      return { state: "error", partial: true };
    }
    if (reason === "crash") return { state: "crashed", partial: true };
    if (reason === "model_error" || reason === "protocol_errors" || reason === "child_crash") {
      return { state: "error", partial: true };
    }
    return { state: "stopped", partial: true };
  }
  if (ev === "error") {
    if (event["fatal"]) {
      return event["code"] === "crash"
        ? { state: "crashed", partial: true }
        : { state: "error", partial: true };
    }
    return { state: currentState, partial: false };
  }
  return { state: currentState, partial: false };
}
