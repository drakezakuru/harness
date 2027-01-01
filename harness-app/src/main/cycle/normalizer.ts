import { isPlainObject, utf8ByteLength } from "../../shared/contract";
import {
  ALIAS_FORBIDDEN_IN_OUTPUT,
  CHILD_STEP_KINDS,
  MAX_CHILD_TEXT_CHARS,
  COMMAND_ALLOWED_FIELDS,
  deriveEngineApproval,
  EFFECT_VALUES,
  ENVELOPE_FIELDS,
  EVENT_SPECIFIC_FIELDS,
  FINISHED_STOP_REASONS,
  MAX_FRAME_BYTES,
  PERMISSION_DECISIONS,
  PROTOCOL_VERSION,
  ProtocolValidationError,
  STOPPED_REASONS,
  VALID_COMMANDS,
  type CycleState,
} from "./protocol";

const childText = (value: unknown, required: boolean) =>
  value === undefined || value === null ? !required : typeof value === "string" && value.length <= MAX_CHILD_TEXT_CHARS && (!required || value.length > 0);

/** Contract 2: `child_spawned` / `child_step` / `child_finished` payload shapes. */
function validateChildPayload(ev: string, raw: Record<string, unknown>): void {
  const id = raw["child_id"];
  if (typeof id !== "string" || !id || id.length > 128) {
    throw new ProtocolValidationError("invalid_request", `${ev} requires child_id`);
  }
  if (ev === "child_spawned") {
    if (!childText(raw["parent"], false) || !childText(raw["role"], true) || !childText(raw["goal"], false) ||
        !childText(raw["color"], false) || !childText(raw["model"], false)) {
      throw new ProtocolValidationError("invalid_request", "invalid child_spawned payload");
    }
  } else if (ev === "child_step") {
    const ms = raw["ms"];
    if (typeof raw["kind"] !== "string" || !CHILD_STEP_KINDS.has(raw["kind"]) || !childText(raw["label"], false) ||
        !childText(raw["detail"], false) ||
        (ms !== undefined && ms !== null && (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0))) {
      throw new ProtocolValidationError("invalid_request", "invalid child_step payload");
    }
  } else if (ev === "child_finished") {
    if (!childText(raw["state"], true) || !childText(raw["summary"], false)) {
      throw new ProtocolValidationError("invalid_request", "invalid child_finished payload");
    }
  }
}

function validateQuestionPayload(raw: Record<string, unknown>): void {
  const opts = raw["options"];
  const def = raw["default"];
  if (opts !== undefined && opts !== null) {
    if (!Array.isArray(opts) || (opts.length !== 0 && (opts.length < 2 || opts.length > 4))) {
      throw new ProtocolValidationError("invalid_request", "question.options must be empty or 2..4 objects");
    }
    const seen = new Set<string>();
    for (const o of opts) {
      if (!isPlainObject(o) || typeof o["id"] !== "string" || typeof o["label"] !== "string") {
        throw new ProtocolValidationError("invalid_request", "option must be {id,label}");
      }
      if (o["label"].length < 1 || o["label"].length > 200 || seen.has(o["id"])) {
        throw new ProtocolValidationError("invalid_request", "duplicate option id or invalid label length");
      }
      seen.add(o["id"]);
    }
    if (def !== undefined && def !== null && (typeof def !== "string" || !seen.has(def))) {
      throw new ProtocolValidationError("invalid_request", "question.default must match one of option ids");
    }
  } else if (def !== undefined && def !== null) {
    throw new ProtocolValidationError("invalid_request", "default provided without options");
  }
}

const FINDING_TEXT_FIELDS = ["finding_id", "title", "reason", "source_role"];
const FINDING_OPTIONAL_TEXT_FIELDS = ["evidence", "suggested_fix"];
const FINDING_REQUIRED_FIELDS = new Set([...FINDING_TEXT_FIELDS, "severity", "category", "file", "line_start", "line_end", "verified_location", "status"]);

function validFinding(row: unknown): boolean {
  if (!isPlainObject(row)) return false;
  return [...FINDING_REQUIRED_FIELDS].every((key) => Object.hasOwn(row, key)) &&
    Object.keys(row).every((key) => FINDING_REQUIRED_FIELDS.has(key) || FINDING_OPTIONAL_TEXT_FIELDS.includes(key)) &&
    FINDING_TEXT_FIELDS.every((key) => typeof row[key] === "string") && Boolean(row["finding_id"]) &&
    FINDING_OPTIONAL_TEXT_FIELDS.every((key) => !Object.hasOwn(row, key) || typeof row[key] === "string") &&
    ["critical", "high", "medium", "low", "info"].some((s) => s === row["severity"]) &&
    ["security", "correctness", "performance", "style", "test", "general"].some((s) => s === row["category"]) &&
    ["open", "fixed", "dismissed", "clarify"].some((s) => s === row["status"]) &&
    (row["file"] === null || typeof row["file"] === "string") &&
    [row["line_start"], row["line_end"]].every((line) => line === null || (typeof line === "number" && Number.isInteger(line) && line > 0)) &&
    typeof row["verified_location"] === "boolean";
}

export function validateCommandEnvelope(
  raw: unknown,
  opts?: { state?: CycleState; permission?: string },
): Record<string, unknown> {
  if (!isPlainObject(raw)) {
    throw new ProtocolValidationError("invalid_request", "command must be JSON object");
  }
  const encodedLen = utf8ByteLength(JSON.stringify(raw)) + 1;
  if (encodedLen > MAX_FRAME_BYTES) {
    throw new ProtocolValidationError("payload_too_large", "command frame exceeds 64 KiB");
  }
  if (raw["v"] !== PROTOCOL_VERSION) {
    throw new ProtocolValidationError("invalid_request", "unsupported protocol version");
  }
  const cmd = raw["cmd"];
  if (typeof cmd !== "string" || !VALID_COMMANDS.has(cmd)) {
    throw new ProtocolValidationError("unknown_command", `unknown cmd: ${String(cmd)}`);
  }
  const id = raw["id"];
  if (typeof id !== "string" || !id.trim()) {
    throw new ProtocolValidationError("invalid_request", "command id is required");
  }
  const allowed = COMMAND_ALLOWED_FIELDS[cmd]!;
  for (const key of Object.keys(raw)) {
    if (!allowed.has(key)) {
      throw new ProtocolValidationError("unknown_field", `unknown command field: ${key}`);
    }
  }

  if ((cmd === "start" || cmd === "limits.update") && "limits" in raw) {
    // A20 (owner rule): budgets are time and steps, never tokens. Mirrors cycle_protocol.py.
    const lim = raw["limits"];
    if (isPlainObject(lim) && "tokens" in lim) {
      throw new ProtocolValidationError(
        "invalid_request",
        "limits.tokens is rejected (A20): ограничивают время и число шагов, не токены",
      );
    }
    if (!isPlainObject(lim)) {
      throw new ProtocolValidationError("invalid_request", "invalid cycle limits");
    }
    for (const key of Object.keys(lim)) {
      if (key !== "steps" && key !== "seconds" && key !== "minutes" && key !== "usd") {
        throw new ProtocolValidationError("invalid_request", "invalid cycle limits");
      }
      const value = lim[key];
      if (typeof value !== "number" || !Number.isFinite(value) || value <= 0 || value > 1e12 ||
          (key === "steps" && !Number.isInteger(value))) {
        throw new ProtocolValidationError("invalid_request", `invalid ${key} limit`);
      }
    }
  }

  if (cmd === "start") {
    for (const req of ["cycle", "workspace", "goal", "role", "permission", "deadline", "network"]) {
      if (!(req in raw)) {
        throw new ProtocolValidationError("invalid_request", `start missing ${req}`);
      }
    }
    deriveEngineApproval(raw["permission"], raw["engine_approval"]);
    const goal = raw["goal"];
    if (typeof goal !== "string" || goal.length < 1 || goal.length > 20_000) {
      throw new ProtocolValidationError("invalid_request", "invalid goal length");
    }
    const dl = raw["deadline"];
    if (!isPlainObject(dl) || (dl["kind"] !== "minutes" && dl["kind"] !== "until_stop")) {
      throw new ProtocolValidationError("invalid_request", "invalid deadline");
    }
    if (dl["kind"] === "minutes") {
      const m = dl["minutes"];
      if (typeof m !== "number" || !Number.isInteger(m) || m < 1 || m > 1440) {
        throw new ProtocolValidationError("invalid_request", "deadline.minutes must be 1..1440");
      }
    } else if (raw["usage_tracked"] === false) {
      const lim = raw["limits"];
      if (!isPlainObject(lim) || (!lim["steps"] && !lim["minutes"])) {
        throw new ProtocolValidationError(
          "invalid_request",
          "until_stop with Not tracked usage requires fallback limits (steps/minutes)",
        );
      }
    }
    if (raw["network"] !== "denied" && raw["network"] !== "gate") {
      throw new ProtocolValidationError("invalid_request", "network must be 'denied' or 'gate'");
    }
  } else if (cmd === "steer") {
    if (raw["kind"] !== "note" && raw["kind"] !== "goal") {
      throw new ProtocolValidationError("invalid_request", "steer kind must be note|goal");
    }
    const text = raw["text"];
    if (typeof text !== "string" || text.length < 1 || text.length > 4000) {
      throw new ProtocolValidationError("invalid_request", "invalid steer text");
    }
    if (typeof raw["request_id"] !== "string" || !raw["request_id"].trim()) {
      throw new ProtocolValidationError("invalid_request", "request_id required");
    }
    if (raw["agent"] !== undefined && raw["agent"] !== null && raw["agent"] !== "root") {
      throw new ProtocolValidationError("unsupported", "steer to non-root agent unsupported in v0.0.2");
    }
  } else if (cmd === "stop") {
    if (raw["mode"] !== "graceful" && raw["mode"] !== "interrupt") {
      throw new ProtocolValidationError("invalid_request", "stop mode must be graceful|interrupt");
    }
    const target = raw["target"] ?? "cycle";
    if (target === "child") {
      throw new ProtocolValidationError("unsupported", "per-child stop unsupported in early phase");
    }
    if (target !== "cycle") {
      throw new ProtocolValidationError("invalid_request", `invalid stop target: ${String(target)}`);
    }
  } else if (cmd === "answer") {
    if (typeof raw["question_id"] !== "string" || !raw["question_id"].trim()) {
      throw new ProtocolValidationError("invalid_answer", "question_id required");
    }
    const hasOpt = raw["option_id"] !== undefined && raw["option_id"] !== null;
    const hasTxt = raw["text"] !== undefined && raw["text"] !== null && String(raw["text"]).trim() !== "";
    if (hasOpt === hasTxt) {
      throw new ProtocolValidationError("invalid_answer", "answer must contain exactly one of option_id or text");
    }
  } else if (cmd === "permission") {
    const dec = raw["decision"];
    if (typeof dec !== "string" || !PERMISSION_DECISIONS.has(dec)) {
      throw new ProtocolValidationError("invalid_request", `invalid permission decision: ${String(dec)}`);
    }
    if (typeof raw["permission_id"] !== "string" || !raw["permission_id"].trim()) {
      throw new ProtocolValidationError("invalid_request", "permission_id required");
    }
    if (raw["note"] !== undefined && raw["note"] !== null) {
      if (dec !== "deny") {
        throw new ProtocolValidationError("invalid_request", "note allowed only when decision=='deny'");
      }
      const note = raw["note"];
      if (typeof note !== "string" || note.length < 1 || note.length > 2000) {
        throw new ProtocolValidationError("invalid_request", "invalid note length");
      }
    }
  } else if (cmd === "plan.approve") {
    if (typeof raw["plan_id"] !== "string" || !raw["plan_id"].trim()) {
      throw new ProtocolValidationError("invalid_request", "plan_id required");
    }
    if (raw["note"] != null && (typeof raw["note"] !== "string" || raw["note"].length > 2000)) {
      throw new ProtocolValidationError("invalid_request", "invalid plan note");
    }
    if (raw["decision"] !== "approve" && raw["decision"] !== "revise") {
      throw new ProtocolValidationError("invalid_request", "plan.approve decision must be approve|revise");
    }
    if (opts?.permission === "read_only") {
      throw new ProtocolValidationError("forbidden", "plan.approve forbidden in read_only");
    }
    if (opts?.state && opts.state !== "waiting_plan") {
      throw new ProtocolValidationError("invalid_request", `plan.approve invalid in state ${opts.state}`);
    }
  } else if (cmd === "findings.triage") {
    const act = raw["action"];
    if (typeof raw["finding_id"] !== "string" || !raw["finding_id"].trim()) {
      throw new ProtocolValidationError("invalid_request", "finding_id required");
    }
    if (act !== "fix" && act !== "dismiss" && act !== "clarify") {
      throw new ProtocolValidationError("invalid_request", "invalid triage action");
    }
    if (
      act === "fix" &&
      (opts?.permission === "read_only" || (opts?.state !== undefined && opts.state !== "waiting_review"))
    ) {
      throw new ProtocolValidationError(
        opts?.permission === "read_only" ? "forbidden" : "invalid_request",
        "findings.triage fix disallowed",
      );
    }
  }

  return { ...raw };
}

export function normalizeHostInput(raw: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = { ...raw };
  if (!("event" in out) && typeof out["type"] === "string") {
    out["event"] = out["type"];
    delete out["type"];
  } else if ("type" in out && "event" in out) {
    delete out["type"];
  }

  if (out["event"] === "child.result") {
    out["event"] = "child.finished";
  }
  if ("cycleId" in out) {
    if (!("cycle" in out)) out["cycle"] = out["cycleId"];
    delete out["cycleId"];
  }
  if ("questionId" in out) {
    if (!("question_id" in out)) out["question_id"] = out["questionId"];
    delete out["questionId"];
  }
  if ("interrupted" in out) {
    if (!("aborted" in out)) out["aborted"] = Boolean(out["interrupted"]);
    delete out["interrupted"];
  }

  if (Array.isArray(out["options"])) {
    out["options"] = out["options"].map((o) =>
      typeof o === "string" ? { id: o, label: o } : o,
    );
  }
  if ("optionIndex" in out) {
    const idx = out["optionIndex"];
    delete out["optionIndex"];
    if (!("option_id" in out)) {
      const opts = Array.isArray(out["options"]) ? out["options"] : [];
      if (typeof idx === "number" && Number.isInteger(idx) && idx >= 0 && idx < opts.length) {
        const chosen = opts[idx];
        out["option_id"] = isPlainObject(chosen) && typeof chosen["id"] === "string" ? chosen["id"] : String(idx);
      } else {
        out["option_id"] = String(idx);
      }
    }
  }
  return out;
}

export function validateEventEnvelope(raw: unknown): Record<string, unknown> {
  if (!isPlainObject(raw)) {
    throw new ProtocolValidationError("invalid_request", "event must be JSON object");
  }
  const encodedLen = utf8ByteLength(JSON.stringify(raw)) + 1;
  if (encodedLen > MAX_FRAME_BYTES) {
    throw new ProtocolValidationError("payload_too_large", "event exceeds 64 KiB limit");
  }
  for (const bad of ALIAS_FORBIDDEN_IN_OUTPUT) {
    if (bad in raw) {
      throw new ProtocolValidationError("invalid_request", `non-canonical alias key forbidden: ${bad}`);
    }
  }
  if (raw["v"] !== PROTOCOL_VERSION) {
    throw new ProtocolValidationError("invalid_request", "invalid v");
  }
  const ev = raw["event"];
  if (typeof ev !== "string" || !EVENT_SPECIFIC_FIELDS[ev]) {
    throw new ProtocolValidationError("invalid_request", `unknown event: ${String(ev)}`);
  }

  if (ev === "ready") {
    if ("seq" in raw || "cycle" in raw) {
      throw new ProtocolValidationError("sidecar_protocol", "ready handshake must not include seq or cycle");
    }
    const allowed = EVENT_SPECIFIC_FIELDS["ready"]!;
    for (const key of Object.keys(raw)) {
      if (!allowed.has(key)) {
        throw new ProtocolValidationError("unknown_field", `unknown field on ready: ${key}`);
      }
    }
    return { ...raw };
  }

  for (const req of ["v", "event", "event_id", "seq", "cycle", "ts", "agent"]) {
    if (!(req in raw)) {
      throw new ProtocolValidationError("invalid_request", `event ${ev} missing ${req}`);
    }
  }
  const seq = raw["seq"];
  if (typeof seq !== "number" || !Number.isInteger(seq) || seq < 1) {
    throw new ProtocolValidationError("sidecar_protocol", "seq must be int >= 1");
  }

  const allowedSpecific = EVENT_SPECIFIC_FIELDS[ev]!;
  for (const key of Object.keys(raw)) {
    if (!ENVELOPE_FIELDS.has(key) && !allowedSpecific.has(key)) {
      throw new ProtocolValidationError("unknown_field", `unknown field on ${ev}: ${key}`);
    }
  }

  if ("partial" in raw && ev !== "stopped" && ev !== "finished" && ev !== "child.finished" && ev !== "error") {
    throw new ProtocolValidationError("invalid_request", `partial disallowed on non-terminal event ${ev}`);
  }

  if (ev === "stopped") {
    if (typeof raw["reason"] !== "string" || !STOPPED_REASONS.has(raw["reason"])) {
      throw new ProtocolValidationError("invalid_request", `invalid stopped reason: ${String(raw["reason"])}`);
    }
    if (typeof raw["aborted"] !== "boolean" || typeof raw["effect"] !== "string" || !EFFECT_VALUES.has(raw["effect"])) {
      throw new ProtocolValidationError("invalid_request", "stopped requires bool aborted and valid effect");
    }
  } else if (ev === "finished") {
    if (typeof raw["stop_reason"] !== "string" || !FINISHED_STOP_REASONS.has(raw["stop_reason"])) {
      throw new ProtocolValidationError("invalid_request", `invalid stop_reason: ${String(raw["stop_reason"])}`);
    }
    if (typeof raw["partial"] !== "boolean") {
      throw new ProtocolValidationError("invalid_request", "finished requires partial bool");
    }
  } else if (ev === "question") {
    validateQuestionPayload(raw);
  } else if (ev === "child_spawned" || ev === "child_step" || ev === "child_finished") {
    validateChildPayload(ev, raw);
  } else if (ev === "todo.updated") {
    const items = raw["items"];
    if (!Array.isArray(items) || !items.every((it) => isPlainObject(it) && typeof it["content"] === "string" &&
      (it["status"] === "pending" || it["status"] === "in_progress" || it["status"] === "completed"))) {
      throw new ProtocolValidationError("invalid_request", "invalid todo.updated payload");
    }
  } else if (ev === "question.answered") {
    if (typeof raw["question_id"] !== "string" || !raw["question_id"] ||
        (raw["by"] === "owner" ? typeof raw["answer"] !== "string" : raw["by"] !== "stop" || raw["answer"] !== null)) {
      throw new ProtocolValidationError("invalid_request", "invalid question.answered payload");
    }
    if (raw["background"] !== undefined && typeof raw["background"] !== "boolean") {
      throw new ProtocolValidationError("invalid_request", "question.answered background must be bool");
    }
  } else if (ev === "plan.approved") {
    if (typeof raw["plan_id"] !== "string" || !raw["plan_id"] || (raw["decision"] !== "approve" && raw["decision"] !== "revise")) {
      throw new ProtocolValidationError("invalid_request", "invalid plan.approved payload");
    }
  } else if (ev === "findings") {
    if (![null, "pass", "fail", "needs-info"].some((verdict) => verdict === raw["verdict"]) ||
        typeof raw["summary"] !== "string" || typeof raw["awaiting_triage"] !== "boolean" ||
        !Array.isArray(raw["recommendations"]) || !raw["recommendations"].every((r) => typeof r === "string") ||
        !Array.isArray(raw["findings"]) || !raw["findings"].every(validFinding)) {
      throw new ProtocolValidationError("invalid_request", "invalid findings payload");
    }
  } else if (ev === "permission.request") {
    if (typeof raw["permission_id"] !== "string" || !raw["permission_id"]) {
      throw new ProtocolValidationError("invalid_request", "permission_id required");
    }
  } else if (ev === "permission.resolved") {
    if (typeof raw["decision"] !== "string" || !PERMISSION_DECISIONS.has(raw["decision"])) {
      throw new ProtocolValidationError("invalid_request", "invalid permission decision");
    }
  }

  return { ...raw };
}

export function normalizeAndValidateEvent(raw: unknown): Record<string, unknown> {
  if (!isPlainObject(raw)) {
    throw new ProtocolValidationError("invalid_request", "event must be JSON object");
  }
  const encodedLen = utf8ByteLength(JSON.stringify(raw)) + 1;
  if (encodedLen > MAX_FRAME_BYTES) {
    throw new ProtocolValidationError("payload_too_large", "event exceeds 64 KiB limit");
  }
  return validateEventEnvelope(normalizeHostInput(raw));
}

export class SequenceTracker {
  private lastSeq = 0;
  private snapshotSeq = 0;
  private readonly seenIds = new Map<string, number>();
  private readonly payloadBySeq = new Map<number, string>();
  private readonly pending = new Map<number, Record<string, unknown>>();

  private identity(ev: Record<string, unknown>): { seq: number; eventId: string; serialized: string } {
    const eventId = ev["event_id"], seq = ev["seq"];
    if (typeof eventId !== "string" || !eventId || typeof seq !== "number" || !Number.isSafeInteger(seq) || seq < 1) {
      throw new ProtocolValidationError("sidecar_protocol", "missing or invalid event_id or seq");
    }
    const previousSeq = this.seenIds.get(eventId);
    if (previousSeq !== undefined && previousSeq !== seq) {
      throw new ProtocolValidationError("sidecar_protocol", "event_id reused at another position");
    }
    return { seq, eventId, serialized: JSON.stringify(ev) };
  }

  /** Strict contiguous acceptance; callers that recover gaps use push instead. */
  accept(ev: Record<string, unknown>, options?: { resume?: boolean }): "ok" | "duplicate" {
    if (ev["event"] === "ready") return "ok";
    const { eventId, seq, serialized } = this.identity(ev);
    const previous = this.payloadBySeq.get(seq);
    if (previous !== undefined) {
      if (previous !== serialized) throw new ProtocolValidationError("sidecar_protocol", `conflicting payload for seq ${seq}`);
      return "duplicate";
    }
    if (seq <= this.snapshotSeq) return "duplicate";
    const resumeAnchor = this.lastSeq === 0 && options?.resume === true && ev["event"] === "cycle.resumed";
    if (seq !== this.lastSeq + 1 && !resumeAnchor) {
      throw new ProtocolValidationError("sidecar_protocol", `unexpected seq ${seq} after ${this.lastSeq}`);
    }
    this.lastSeq = seq;
    this.seenIds.set(eventId, seq);
    this.payloadBySeq.set(seq, serialized);
    return "ok";
  }

  /** Keep only a bounded missing tail; never expose a later event before its predecessor. */
  push(ev: Record<string, unknown>, options?: { resume?: boolean }): Array<Record<string, unknown>> {
    if (ev["event"] === "ready") return [ev];
    const { seq, eventId, serialized } = this.identity(ev);
    for (const [pendingSeq, pending] of this.pending) {
      if (pending["event_id"] === eventId && pendingSeq !== seq) {
        throw new ProtocolValidationError("sidecar_protocol", "event_id reused in pending tail");
      }
    }
    const queued = this.pending.get(seq);
    if (queued && JSON.stringify(queued) !== serialized) {
      throw new ProtocolValidationError("sidecar_protocol", `conflicting pending payload for seq ${seq}`);
    }
    const resumeAnchor = this.lastSeq === 0 && options?.resume && ev["event"] === "cycle.resumed";
    if (seq > this.lastSeq + 1 && !resumeAnchor) {
      if (!queued && this.pending.size >= 64) throw new ProtocolValidationError("sidecar_protocol", "pending event buffer exceeded");
      this.pending.set(seq, ev);
      return [];
    }
    if (this.accept(ev, options) === "duplicate") return [];
    this.pending.delete(seq);
    return [ev, ...this.drain()];
  }

  private drain(): Array<Record<string, unknown>> {
    const events: Array<Record<string, unknown>> = [];
    let next = this.pending.get(this.lastSeq + 1);
    while (next) {
      this.pending.delete(this.lastSeq + 1);
      if (this.accept(next) === "ok") events.push(next);
      next = this.pending.get(this.lastSeq + 1);
    }
    return events;
  }

  /** Only a validated snapshot from this sidecar may acknowledge missing positions. */
  recover(seq: number): Array<Record<string, unknown>> {
    if (!Number.isSafeInteger(seq) || seq < this.lastSeq) {
      throw new ProtocolValidationError("sidecar_protocol", "invalid snapshot sequence");
    }
    this.lastSeq = this.snapshotSeq = seq;
    for (const pendingSeq of this.pending.keys()) if (pendingSeq <= seq) this.pending.delete(pendingSeq);
    return this.drain();
  }

  get hasGap(): boolean { return this.pending.size > 0; }
  get currentSeq(): number { return this.lastSeq; }
}
