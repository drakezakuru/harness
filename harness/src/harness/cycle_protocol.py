"""Canonical `PROTOCOL.md` schema validator, host alias normalizer & terminal truth table (`SID-03`, `SID-09`)."""

from __future__ import annotations

import json
import re
from typing import Any

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 65_536
DEFAULT_UNTIL_STOP_STEPS = 100
DEFAULT_UNTIL_STOP_MINUTES = 60

VALID_COMMANDS = frozenset({
    "start", "btw", "steer", "stop", "answer", "permission",
    "plan.approve", "limits.update", "findings.triage", "status", "shutdown",
})

CYCLE_STATES = frozenset({
    "idle", "starting", "running", "waiting_plan", "waiting_user",
    "waiting_permission", "waiting_children", "waiting_review", "stopping",
    "stopped", "completed", "error", "crashed", "recovering",
})
TERMINAL_CYCLE_STATES = frozenset({"stopped", "completed", "error", "crashed"})

PERMISSION_MODES = frozenset({"read_only", "ask", "full"})
PERMISSION_DECISIONS = frozenset({"allow_once", "allow_session", "allow_project", "deny"})
WAITING_ON_VALUES = frozenset({"none", "model", "tool", "children", "question", "permission", "plan", "review"})
EFFECT_VALUES = frozenset({"none", "applied", "unknown"})
STAGE_STATUS_VALUES = frozenset({"pending", "running", "done", "failed", "partial", "aborted", "skipped"})
STAGE_FINISHED_STATUSES = frozenset({"done", "failed", "partial", "aborted", "skipped"})

STOPPED_REASONS = frozenset({
    "user", "deadline", "budget_exceeded", "seconds_exhausted", "verification_failed",
    "dispute_unresolved", "model_error", "protocol_errors", "child_crash", "crash",
    "window_close", "interrupt", "disconnect", "shutdown", "no_progress",
})
FINISHED_STOP_REASONS = frozenset({
    "finish", "stopped", "deadline", "budget_exceeded", "seconds_exhausted",
    "verification_failed", "dispute_unresolved", "error", "model_error",
    "protocol_errors", "child_crash", "no_progress", "waiting_resources",
})
CHILD_COLORS = frozenset({"teal", "violet", "orange", "blue", "pink", "green", "red", "yellow"})
CHILD_STEP_KINDS = frozenset({"thought", "cmd", "read", "search", "edit", "text"})
CHILD_FINISHED_STATES = frozenset({"completed", "partial", "failed", "stopped"})
CHILD_STEP_DETAIL_MAX = 160
ALIAS_FORBIDDEN_IN_OUTPUT = frozenset({"cycleId", "questionId", "optionIndex", "interrupted", "type"})

# Cycle protocol texts (S133-05, S139-10, S139-12, S135-17, S139-06): these are
# part of the loop protocol, not spawn-prompt advice, so they live here next to
# the event/stop-reason schema and are reused by the loop and by tests.
FINAL_TURN_PROTOCOL_TEXT = (
    "ФИНАЛЬНЫЙ ХОД: мягкий лимит бюджета исчерпан, инструменты больше не исполняются. "
    "Ответь действием finish; в summary текстом перечисли: что сделано, что осталось, что делать дальше. "
    "Поставь partial=true. Любое действие, кроме finish, будет отклонено."
)
FINAL_TURN_ACTION_REJECT_TEXT = (
    "Финальный ход: инструменты больше не исполняются. Допустим только finish с текстом: "
    "что сделано, что осталось, что дальше."
)
LENGTH_INSTRUCTION_TEXT = (
    "Ответ оборван лимитом вывода. Не извиняйся и не повторяй уже сказанное; разбей остаток на меньшие куски: "
    "следующие действия и текст делай короче, вместо одного большого ответа — несколько последовательных."
)
TRUNCATED_WRITE_PROTOCOL_TEXT = (
    "Аргументы мутирующего действия {action} обрезаны лимитом вывода: запись не выполнена. "
    "JSON мутационных действий не восстанавливается и не чинится частично; пришли действие заново "
    "полным и компактным."
)
REPEATED_ACTION_PROTOCOL_TEXT = (
    "Повтор одного и того же действия {action} {count} раз подряд: результат не меняется и задачу это не продвигает. "
    "Измени параметры (другой путь/шаблон), проверь факт иначе или заверши finish с честным итогом."
)
TODO_STALE_PROTOCOL_TEXT = (
    "Список задач не обновлялся {steps} шагов. Если план изменился, обнови статусы через todo_write; "
    "если пункт больше не нужен — убери его; не оставляй список устаревшим."
)
BUDGET_REMINDER_PROTOCOL_TEXT = (
    "Остаток бюджета: {detail}. Планируй оставшиеся шаги и заверши finish, когда результат достигнут."
)
RESPONSE_STYLE_PROTOCOL_TEXT = (
    "Стиль: ровно один JSON action/params без текста вокруг; наблюдения — только факты; "
    "после записи проверь результат и заверши finish."
)
SYSTEM_REMINDER_PREFIX = "[SYSTEM-REMINDER]"

ENVELOPE_FIELDS = frozenset({
    "v", "event", "event_id", "seq", "cycle", "session", "ts",
    "step", "agent", "stage_id", "partial", "aborted", "effect",
})

EVENT_SPECIFIC_FIELDS: dict[str, frozenset[str]] = {
    "ready": frozenset({"v", "event", "event_id", "ts", "sidecar_version", "capabilities"}),
    "cycle.started": frozenset({"goal", "session", "permission", "engine_approval", "deadline", "stages"}),
    "cycle.resumed": frozenset({"from_step", "stage"}),
    "cycle.recovered": frozenset({"previous_cycle", "checkpoint", "warning"}),
    "stage.started": frozenset({"stage"}),
    "stage.finished": frozenset({"stage", "status", "summary", "evidence", "not_checked", "files"}),
    "step": frozenset({"step", "action", "phase", "note"}),
    "step.aborted": frozenset({"step", "action", "effect", "reason"}),
    "child.started": frozenset({"child_id", "parent", "role", "goal", "background", "max_turns", "task_id"}),
    "child.finished": frozenset({"child_id", "status", "summary", "stop_reason", "partial", "task_id"}),
    "waiting_children": frozenset(),
    # 0.1.4.6 contract 2: additive Desktop feed events for subagents.
    "child_spawned": frozenset({"child_id", "parent", "role", "goal", "color", "model"}),
    "child_step": frozenset({"child_id", "kind", "label", "detail", "ms"}),
    "child_finished": frozenset({"child_id", "state", "summary"}),
    "permission.request": frozenset({"permission_id", "action", "reason", "risk", "files", "expires_at"}),
    "permission.resolved": frozenset({"permission_id", "decision", "by"}),
    "question": frozenset({"question_id", "text", "options", "default", "why", "step", "stage_id", "branch",
                           "source", "header", "multiple", "custom", "background", "notes", "questions"}),
    "question.answered": frozenset({"question_id", "answer", "by", "background"}),
    "steer.accepted": frozenset({"request_id", "kind"}),
    "steer.applied": frozenset({"request_id", "step"}),
    "checkpoint": frozenset({"step", "path", "reason", "durable"}),
    "stopping": frozenset({"mode", "request_id", "target"}),
    "stop.deferred": frozenset({"mode", "request_id", "tool", "effect"}),
    "stopped": frozenset({"reason", "partial", "aborted", "effect", "last_checkpoint", "aborted_step", "models_used"}),
    "finished": frozenset({
        "suggestions", "summary", "partial", "stop_reason", "exit_code", "stage",
        "limitations", "evidence", "not_checked", "models_used",
    }),
    "plan.ready": frozenset({"plan_id", "summary", "files_planned", "risks"}),
    "plan.approved": frozenset({"plan_id", "decision"}),
    "findings": frozenset({"verdict", "summary", "findings", "recommendations", "awaiting_triage"}),
    "arbiter.started": frozenset({"dispute_id", "round", "roles"}),
    "arbiter.finished": frozenset({"dispute_id", "verdict", "summary"}),
    "provider.retry": frozenset({"attempt", "max_attempts", "delay_ms", "reason", "provider", "model"}),
    "provider.fallback": frozenset({"from_model", "to_model", "reason", "owner_approved"}),
    "usage": frozenset({"tokens_in", "tokens_out", "usd", "tracked"}),
    "budget.warning": frozenset({"pct", "limit_kind", "threshold"}),
    "todo.updated": frozenset({"items", "counts"}),
    "error": frozenset({"code", "message", "fatal", "step"}),
    "heartbeat": frozenset({"step", "elapsed_ms", "activity", "idle", "claims"}),
}
VALID_EVENTS = frozenset(EVENT_SPECIFIC_FIELDS)

COMMAND_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "start": frozenset({
        "v", "id", "cmd", "cycle", "session", "resume", "workspace", "folder_token",
        "goal", "role", "permission", "engine_approval", "deadline", "stages",
        "network", "limits", "plan_before_edit", "verification_policy", "usage_tracked",
        "mode",
    }),
    "btw": frozenset({"v", "id", "cmd", "text"}),
    "steer": frozenset({"v", "id", "cmd", "request_id", "kind", "text", "agent"}),
    "stop": frozenset({"v", "id", "cmd", "mode", "target", "child", "reason"}),
    "answer": frozenset({"v", "id", "cmd", "question_id", "option_id", "text"}),
    "permission": frozenset({"v", "id", "cmd", "permission_id", "decision", "note"}),
    "plan.approve": frozenset({"v", "id", "cmd", "plan_id", "decision", "note"}),
    "limits.update": frozenset({"v", "id", "cmd", "limits"}),
    "findings.triage": frozenset({"v", "id", "cmd", "finding_id", "action", "safe_rel_path", "line_start", "line_end", "note", "reason"}),
    "status": frozenset({"v", "id", "cmd"}),
    "shutdown": frozenset({"v", "id", "cmd"}),
}


class ProtocolValidationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def encode_frame(obj: dict[str, Any]) -> str:
    """Serialize one JSONL frame without trailing newline and enforce `<= 64 KiB` (including `\n`)."""
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if len(line.encode("utf-8")) + 1 > MAX_FRAME_BYTES:
        raise ProtocolValidationError("payload_too_large", "frame exceeds 64 KiB limit")
    return line


def derive_engine_approval(permission: str, explicit_approval: str | None = None) -> str:
    """Compute `engine_approval` strictly from `permission`; reject `never` and conflicting explicit mode."""
    if not isinstance(permission, str) or permission not in PERMISSION_MODES:
        raise ProtocolValidationError("invalid_request", f"invalid permission: {permission!r}")
    expected = "ultra" if permission == "full" else "careful"
    if explicit_approval is not None:
        if explicit_approval not in ("careful", "ultra") or explicit_approval != expected:
            raise ProtocolValidationError(
                "invalid_request",
                f"engine_approval {explicit_approval!r} conflicts with permission {permission!r}",
            )
    return expected


def validate_command(raw: Any, *, state: str | None = None, permission: str | None = None) -> dict[str, Any]:
    """Validate one command envelope (`stdin`) strictly against `PROTOCOL.md`."""
    if not isinstance(raw, dict):
        raise ProtocolValidationError("invalid_request", "command must be JSON object")
    encoded_len = len(json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
    if encoded_len > MAX_FRAME_BYTES:
        raise ProtocolValidationError("payload_too_large", "command frame exceeds 64 KiB")
    if raw.get("v") != PROTOCOL_VERSION:
        raise ProtocolValidationError("invalid_request", "unsupported protocol version")
    cmd = raw.get("cmd")
    if not isinstance(cmd, str) or cmd not in VALID_COMMANDS:
        raise ProtocolValidationError("unknown_command", f"unknown cmd: {cmd!r}")
    cmd_id = raw.get("id")
    if not isinstance(cmd_id, str) or not cmd_id.strip() or len(cmd_id) > 200:
        raise ProtocolValidationError("invalid_request", "command id is required")
    extra = set(raw) - COMMAND_ALLOWED_FIELDS[cmd]
    if extra:
        raise ProtocolValidationError("unknown_field", f"unknown command fields: {sorted(extra)}")

    if cmd in ("start", "limits.update") and "limits" in raw:
        limits = raw["limits"]
        if isinstance(limits, dict) and "tokens" in limits:
            raise ProtocolValidationError(
                "invalid_request",
                "limits.tokens is rejected (A20): ограничивают время и число шагов, не токены",
            )
        if not isinstance(limits, dict) or limits.keys() - {"steps", "seconds", "minutes", "usd"}:
            raise ProtocolValidationError("invalid_request", "invalid cycle limits")
        for key, value in limits.items():
            if type(value) not in (int, float) or not 0 < value <= 10**12 or (key == "steps" and type(value) is not int):
                raise ProtocolValidationError("invalid_request", f"invalid {key} limit")

    if cmd == "start":
        for req in ("cycle", "workspace", "goal", "role", "permission", "deadline", "network"):
            if req not in raw:
                raise ProtocolValidationError("invalid_request", f"start missing {req}")
        for name in ("cycle", "session"):
            value = raw.get(name)
            if (name == "cycle" or value is not None) and (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value)):
                raise ProtocolValidationError("invalid_request", f"invalid {name} identifier")
        if not isinstance(raw["workspace"], str) or not raw["workspace"] or "\x00" in raw["workspace"]:
            raise ProtocolValidationError("invalid_request", "invalid workspace")
        perm = raw["permission"]
        derive_engine_approval(perm, raw.get("engine_approval"))
        goal = raw["goal"]
        if not isinstance(goal, str) or not (1 <= len(goal) <= 20_000):
            raise ProtocolValidationError("invalid_request", "invalid goal length")
        dl = raw["deadline"]
        if not isinstance(dl, dict) or dl.get("kind") not in ("minutes", "until_stop"):
            raise ProtocolValidationError("invalid_request", "invalid deadline")
        if dl["kind"] == "minutes":
            mins = dl.get("minutes")
            if type(mins) is not int or not (1 <= mins <= 1440):
                raise ProtocolValidationError("invalid_request", "deadline.minutes must be 1..1440")
        elif dl["kind"] == "until_stop":
            # D30: when usage is Not tracked (usage_tracked is False), require fallback limits (100 steps / 60 min)
            if raw.get("usage_tracked") is False:
                lim = raw.get("limits")
                if not isinstance(lim, dict) or (not lim.get("steps") and not lim.get("minutes")):
                    raise ProtocolValidationError(
                        "invalid_request",
                        "until_stop with Not tracked usage requires fallback limits (steps/minutes)",
                    )
        if not isinstance(raw["role"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", raw["role"]):
            raise ProtocolValidationError("invalid_request", "invalid role")
        for name in ("plan_before_edit", "resume", "usage_tracked"):
            if name in raw and type(raw[name]) is not bool:
                raise ProtocolValidationError("invalid_request", f"invalid {name} flag")
        if raw.get("mode") is not None and raw["mode"] not in ("plan", "build", "architect", "act"):
            raise ProtocolValidationError("invalid_request", "mode must be plan|build|architect|act")
        if raw.get("stages") is not None and (not isinstance(raw["stages"], list) or len(raw["stages"]) > 30
                or len(encode_frame({"stages": raw["stages"]}).encode("utf-8")) > 8000):
            raise ProtocolValidationError("invalid_request", "invalid stage list")
        if raw["network"] not in ("denied", "gate"):
            raise ProtocolValidationError("invalid_request", "network must be 'denied' or 'gate'")
        policy = raw.get("verification_policy")
        if policy is not None:
            if not isinstance(policy, dict) or policy.keys() - {"allowlist_sha256", "max_verify_retries", "review", "triage_timeout_s"}:
                raise ProtocolValidationError("invalid_request", "invalid verification policy fields")
            digest = policy.get("allowlist_sha256")
            if digest is not None and (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise ProtocolValidationError("invalid_request", "invalid verification allowlist digest")
            retries = policy.get("max_verify_retries", 0)
            timeout = policy.get("triage_timeout_s", 15)
            if (type(retries) is not int or not 0 <= retries <= 3 or type(policy.get("review", False)) is not bool
                    or type(timeout) not in (int, float) or not 0 <= timeout <= 120):
                raise ProtocolValidationError("invalid_request", "invalid verification review/retry options")

    elif cmd == "btw":
        if not isinstance(raw.get("text"), str) or not 1 <= len(raw["text"].strip()) <= 4000:
            raise ProtocolValidationError("invalid_request", "invalid side question")
    elif cmd == "steer":
        if raw.get("kind") not in ("note", "goal"):
            raise ProtocolValidationError("invalid_request", "steer kind must be note|goal")
        text = raw.get("text")
        if not isinstance(text, str) or not (1 <= len(text) <= 4000):
            raise ProtocolValidationError("invalid_request", "invalid steer text")
        if not isinstance(raw.get("request_id"), str) or not raw["request_id"].strip():
            raise ProtocolValidationError("invalid_request", "request_id required")
        agent = raw.get("agent")
        if agent is not None and agent != "root":
            raise ProtocolValidationError("unsupported", "steer to non-root agent unsupported in v0.0.2")

    elif cmd == "stop":
        if raw.get("mode") not in ("graceful", "interrupt"):
            raise ProtocolValidationError("invalid_request", "stop mode must be graceful|interrupt")
        target = raw.get("target", "cycle")
        if target == "child":
            raise ProtocolValidationError("unsupported", "per-child stop unsupported in early phase")
        if target != "cycle":
            raise ProtocolValidationError("invalid_request", f"invalid stop target: {target!r}")

    elif cmd == "answer":
        if not isinstance(raw.get("question_id"), str) or not raw["question_id"].strip():
            raise ProtocolValidationError("invalid_answer", "question_id required")
        has_opt = raw.get("option_id") is not None
        has_txt = raw.get("text") is not None
        for key, limit in (("option_id", 200), ("text", 4000)):
            value = raw.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > limit):
                raise ProtocolValidationError("invalid_answer", f"invalid {key}")
        if has_opt == has_txt:
            raise ProtocolValidationError("invalid_answer", "answer must contain exactly one of option_id or text")

    elif cmd == "permission":
        dec = raw.get("decision")
        if dec not in PERMISSION_DECISIONS:
            raise ProtocolValidationError("invalid_request", f"invalid permission decision: {dec!r}")
        if not isinstance(raw.get("permission_id"), str) or not raw["permission_id"].strip():
            raise ProtocolValidationError("invalid_request", "permission_id required")
        if "note" in raw and raw["note"] is not None:
            if dec != "deny":
                raise ProtocolValidationError("invalid_request", "note allowed only when decision=='deny'")
            note = raw["note"]
            if not isinstance(note, str) or not (1 <= len(note) <= 2000):
                raise ProtocolValidationError("invalid_request", "invalid note length")

    elif cmd == "plan.approve":
        if not isinstance(raw.get("plan_id"), str) or not raw["plan_id"].strip():
            raise ProtocolValidationError("invalid_request", "plan_id required")
        if raw.get("note") is not None and (not isinstance(raw["note"], str) or len(raw["note"]) > 2000):
            raise ProtocolValidationError("invalid_request", "invalid plan note")
        if raw.get("decision") not in ("approve", "revise"):
            raise ProtocolValidationError("invalid_request", "plan.approve decision must be approve|revise")
        if permission == "read_only":
            raise ProtocolValidationError("forbidden", "plan.approve forbidden in read_only")
        if state is not None and state != "waiting_plan":
            raise ProtocolValidationError("invalid_request", f"plan.approve invalid in state {state!r}")

    elif cmd == "findings.triage":
        act = raw.get("action")
        if act not in ("fix", "dismiss", "clarify"):
            raise ProtocolValidationError("invalid_request", "invalid triage action")
        if not isinstance(raw.get("finding_id"), str) or not raw["finding_id"].strip():
            raise ProtocolValidationError("invalid_request", "finding_id required")
        for key in ("note", "reason"):
            if raw.get(key) is not None and (not isinstance(raw[key], str) or len(raw[key]) > 2000):
                raise ProtocolValidationError("invalid_request", f"invalid triage {key}")
        if act == "fix" and (permission == "read_only" or (state is not None and state != "waiting_review")):
            raise ProtocolValidationError("forbidden" if permission == "read_only" else "invalid_request", "findings.triage fix disallowed")

    return dict(raw)


def _validate_question_payload(raw: dict[str, Any]) -> None:
    if raw.get("questions") not in (None, []):
        from harness.questions import QuestionError, normalize_questions
        try:
            normalize_questions(raw["questions"])
        except QuestionError as exc:
            raise ProtocolValidationError("invalid_request", f"question.questions: {exc}") from None
        if raw.get("options") or raw.get("default") is not None:
            raise ProtocolValidationError("invalid_request", "question.questions conflicts with options/default")
        return
    opts = raw.get("options")
    default = raw.get("default")
    if opts is not None:
        if not isinstance(opts, list) or (len(opts) != 0 and not (2 <= len(opts) <= 4)):
            raise ProtocolValidationError("invalid_request", "question.options must be empty or 2..4 objects")
        seen_ids: set[str] = set()
        for o in opts:
            if not isinstance(o, dict) or not isinstance(o.get("id"), str) or not isinstance(o.get("label"), str):
                raise ProtocolValidationError("invalid_request", "option must be {id,label}")
            extra = set(o) - {"id", "label", "preview", "notes"}
            if extra:
                raise ProtocolValidationError("invalid_request", f"unknown option fields: {sorted(extra)}")
            if (not 1 <= len(o["label"]) <= 200 or not 1 <= len(o["id"]) <= 200
                    or not o["id"].strip() or o["id"] in seen_ids):
                raise ProtocolValidationError("invalid_request", "duplicate option id or invalid label length")
            for text_key, limit in (("preview", 4000), ("notes", 1000)):
                if text_key in o and (not isinstance(o[text_key], str) or len(o[text_key]) > limit):
                    raise ProtocolValidationError("invalid_request", f"option.{text_key} must be a string <= {limit}")
            seen_ids.add(o["id"])
        if default is not None and (not isinstance(default, str) or default not in seen_ids):
            raise ProtocolValidationError("invalid_request", "question.default must match one of option ids")
    elif default is not None:
        raise ProtocolValidationError("invalid_request", "default provided without options")
    for key in ("multiple", "custom", "background"):
        if key in raw and type(raw[key]) is not bool:
            raise ProtocolValidationError("invalid_request", f"question.{key} must be bool")
    for key in ("header", "notes"):
        if key in raw and raw[key] is not None and (
                not isinstance(raw[key], str) or len(raw[key]) > (24 if key == "header" else 1000)):
            raise ProtocolValidationError("invalid_request", f"question.{key} has invalid length")


def _valid_finding(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    text = {"finding_id", "title", "reason", "source_role"}
    fields = text | {"severity", "category", "file", "line_start", "line_end", "verified_location", "status"}
    optional = {"evidence", "suggested_fix"}
    return (fields <= row.keys() <= fields | optional
            and all(isinstance(row[k], str) for k in text | (optional & row.keys()))
            and bool(row["finding_id"])
            and row["severity"] in ("critical", "high", "medium", "low", "info")
            and row["category"] in ("security", "correctness", "performance", "style", "test", "general")
            and row["status"] in ("open", "fixed", "dismissed", "clarify")
            and (row["file"] is None or isinstance(row["file"], str))
            and all(row[k] is None or (type(row[k]) is int and row[k] > 0) for k in ("line_start", "line_end"))
            and type(row["verified_location"]) is bool)


def _validate_child_event(ev: str, raw: dict[str, Any]) -> None:
    """0.1.4.6 contract 2: every field of a child_* event is required and typed."""
    missing = sorted(EVENT_SPECIFIC_FIELDS[ev] - set(raw))
    if missing:
        raise ProtocolValidationError("invalid_request", f"{ev} missing {', '.join(missing)}")
    if not isinstance(raw["child_id"], str) or not raw["child_id"]:
        raise ProtocolValidationError("invalid_request", f"{ev}.child_id must be a non-empty string")
    if ev == "child_spawned":
        if not all(isinstance(raw[k], str) for k in ("parent", "role", "goal", "model")) or not raw["role"]:
            raise ProtocolValidationError("invalid_request", "invalid child_spawned payload")
        if raw["color"] not in CHILD_COLORS:
            raise ProtocolValidationError("invalid_request", f"invalid child color: {raw['color']!r}")
    elif ev == "child_step":
        if raw["kind"] not in CHILD_STEP_KINDS:
            raise ProtocolValidationError("invalid_request", f"invalid child_step kind: {raw['kind']!r}")
        if (not isinstance(raw["label"], str) or not isinstance(raw["detail"], str)
                or len(raw["detail"]) > CHILD_STEP_DETAIL_MAX):
            raise ProtocolValidationError("invalid_request", "invalid child_step label/detail")
        if type(raw["ms"]) is not int or raw["ms"] < 0:
            raise ProtocolValidationError("invalid_request", "child_step.ms must be int >= 0")
    else:
        if raw["state"] not in CHILD_FINISHED_STATES:
            raise ProtocolValidationError("invalid_request", f"invalid child_finished state: {raw['state']!r}")
        if not isinstance(raw["summary"], str):
            raise ProtocolValidationError("invalid_request", "child_finished.summary must be a string")


def validate_event(raw: Any) -> dict[str, Any]:
    """Validate one canonical event object (`ready` or `EventEnvelope`)."""
    if not isinstance(raw, dict):
        raise ProtocolValidationError("invalid_request", "event must be JSON object")
    encoded_len = len(json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
    if encoded_len > MAX_FRAME_BYTES:
        raise ProtocolValidationError("payload_too_large", "event exceeds 64 KiB limit")
    bad_aliases = set(raw) & ALIAS_FORBIDDEN_IN_OUTPUT
    if bad_aliases:
        raise ProtocolValidationError("invalid_request", f"non-canonical alias keys forbidden: {sorted(bad_aliases)}")
    if raw.get("v") != PROTOCOL_VERSION:
        raise ProtocolValidationError("invalid_request", "invalid v")
    ev = raw.get("event")
    if not isinstance(ev, str) or ev not in VALID_EVENTS:
        raise ProtocolValidationError("invalid_request", f"unknown event: {ev!r}")

    if ev == "ready":
        if "seq" in raw or "cycle" in raw:
            raise ProtocolValidationError("sidecar_protocol", "ready handshake must not include seq or cycle")
        extra = set(raw) - EVENT_SPECIFIC_FIELDS["ready"]
        if extra:
            raise ProtocolValidationError("unknown_field", f"unknown fields on ready: {sorted(extra)}")
        return dict(raw)

    for req in ("v", "event", "event_id", "seq", "cycle", "ts", "agent"):
        if req not in raw:
            raise ProtocolValidationError("invalid_request", f"event {ev} missing {req}")
    if type(raw["seq"]) is not int or raw["seq"] < 1:
        raise ProtocolValidationError("sidecar_protocol", "seq must be int >= 1")

    allowed = ENVELOPE_FIELDS | EVENT_SPECIFIC_FIELDS[ev]
    extra = set(raw) - allowed
    if extra:
        raise ProtocolValidationError("unknown_field", f"unknown fields on {ev}: {sorted(extra)}")

    if "partial" in raw and ev not in ("stopped", "finished", "child.finished", "error"):
        raise ProtocolValidationError("invalid_request", f"partial disallowed on non-terminal event {ev}")

    if ev == "stopped":
        if raw.get("reason") not in STOPPED_REASONS:
            raise ProtocolValidationError("invalid_request", f"invalid stopped reason: {raw.get('reason')!r}")
        if type(raw.get("aborted")) is not bool or raw.get("effect") not in EFFECT_VALUES:
            raise ProtocolValidationError("invalid_request", "stopped requires bool aborted and valid effect")
    elif ev == "finished":
        if raw.get("stop_reason") not in FINISHED_STOP_REASONS:
            raise ProtocolValidationError("invalid_request", f"invalid stop_reason: {raw.get('stop_reason')!r}")
        if type(raw.get("partial")) is not bool:
            raise ProtocolValidationError("invalid_request", "finished requires partial bool")
    elif ev == "question":
        _validate_question_payload(raw)
    elif ev == "question.answered":
        if (not isinstance(raw.get("question_id"), str) or not raw["question_id"]
                or raw.get("by") not in ("owner", "stop") or "answer" not in raw
                or (raw["by"] == "owner" and not isinstance(raw["answer"], str))
                or (raw["by"] == "stop" and raw["answer"] is not None)):
            raise ProtocolValidationError("invalid_request", "invalid question.answered payload")
        if "background" in raw and type(raw["background"]) is not bool:
            raise ProtocolValidationError("invalid_request", "question.answered background must be bool")
    elif ev == "plan.approved":
        if not isinstance(raw.get("plan_id"), str) or not raw["plan_id"] or raw.get("decision") not in ("approve", "revise"):
            raise ProtocolValidationError("invalid_request", "invalid plan.approved payload")
    elif ev == "findings":
        if ("verdict" not in raw or raw["verdict"] not in (None, "pass", "fail", "needs-info")
                or not isinstance(raw.get("summary"), str) or type(raw.get("awaiting_triage")) is not bool
                or not isinstance(raw.get("recommendations"), list) or not all(isinstance(r, str) for r in raw["recommendations"])
                or not isinstance(raw.get("findings"), list) or not all(_valid_finding(f) for f in raw["findings"])):
            raise ProtocolValidationError("invalid_request", "invalid findings payload")
    elif ev in ("child_spawned", "child_step", "child_finished"):
        _validate_child_event(ev, raw)
    elif ev == "permission.request":
        if not isinstance(raw.get("permission_id"), str) or not raw["permission_id"]:
            raise ProtocolValidationError("invalid_request", "permission_id required")
    elif ev == "permission.resolved":
        if raw.get("decision") not in PERMISSION_DECISIONS:
            raise ProtocolValidationError("invalid_request", "invalid permission decision")

    return dict(raw)


def normalize_host_input(raw: dict[str, Any]) -> dict[str, Any]:
    """Host-side ingress normalizer: converts legacy alias inputs into canonical `PROTOCOL.md` output."""
    out = dict(raw)
    if "event" not in out and isinstance(out.get("type"), str):
        out["event"] = out.pop("type")
    elif "type" in out and "event" in out:
        out.pop("type", None)

    if out.get("event") == "child.result":
        out["event"] = "child.finished"
    if "cycleId" in out and "cycle" not in out:
        out["cycle"] = out.pop("cycleId")
    if "questionId" in out and "question_id" not in out:
        out["question_id"] = out.pop("questionId")
    if "interrupted" in out and "aborted" not in out:
        out["aborted"] = bool(out.pop("interrupted"))

    if "options" in out and isinstance(out["options"], list):
        norm_opts = []
        for o in out["options"]:
            if isinstance(o, str):
                norm_opts.append({"id": o, "label": o})
            else:
                norm_opts.append(o)
        out["options"] = norm_opts

    if "optionIndex" in out and "option_id" not in out:
        idx = out.pop("optionIndex")
        opts = out.get("options")
        if isinstance(idx, int) and isinstance(opts, list) and 0 <= idx < len(opts):
            out["option_id"] = opts[idx]["id"] if isinstance(opts[idx], dict) else str(idx)
        else:
            out["option_id"] = str(idx)

    return out


def reduce_cycle_state(current_state: str, event: dict[str, Any]) -> tuple[str, bool]:
    """Total truth-table state transition function (`PROTOCOL.md §6.2`). Returns `(state, partial)`."""
    ev = event.get("event")
    if ev == "ready":
        return current_state, False
    if ev in ("cycle.started", "cycle.resumed", "cycle.recovered"):
        return "running", False
    if ev == "plan.ready":
        return "waiting_plan", False
    if ev == "question":
        return (current_state if event.get("background") is True else "waiting_user"), False
    if ev == "plan.approved" and current_state == "waiting_plan":
        return "running", False
    if ev == "findings":
        if current_state == "running" and event.get("awaiting_triage"):
            return "waiting_review", False
        if current_state == "waiting_review" and not event.get("awaiting_triage"):
            return "running", False
    if ev == "question.answered" and current_state == "waiting_user" and event.get("background") is not True:
        return "running", False
    if ev == "permission.request":
        return "waiting_permission", False
    if ev == "permission.resolved" and current_state == "waiting_permission":
        return "running", False
    if ev == "stopping":
        return "stopping", False
    if ev == "waiting_children":
        return "waiting_children", False
    if ev == "child.finished":
        # Child completion or failure alone NEVER marks root completed.
        return ("running" if current_state == "waiting_children" else current_state), bool(event.get("partial", False))

    if ev == "finished":
        partial = bool(event.get("partial", False))
        sr = event.get("stop_reason")
        if sr not in FINISHED_STOP_REASONS:
            return "error", True
        if not partial:
            if sr == "finish":
                return "completed", False
            return "error", True
        # partial == True
        if sr in ("finish", "stopped", "deadline", "budget_exceeded", "seconds_exhausted", "verification_failed", "dispute_unresolved", "waiting_resources"):
            return "stopped", True
        return "error", True

    if ev == "stopped":
        reason = event.get("reason")
        if reason not in STOPPED_REASONS:
            return "error", True
        if reason in ("model_error", "protocol_errors", "child_crash", "crash"):
            return ("crashed" if reason == "crash" else "error"), True
        return "stopped", True

    if ev == "error":
        if event.get("fatal"):
            code = event.get("code")
            if code == "crash":
                return "crashed", True
            return "error", True
        return current_state, False

    return current_state, False
