use std::collections::{hash_map::DefaultHasher, VecDeque};
use std::hash::{Hash, Hasher};

use serde_json::{json, Value};

pub(super) const FRAME_BYTES: usize = 65_536;
const SEEN_LIMIT: usize = 500;
const ENVELOPE: &str = "v event event_id seq cycle session ts step agent stage_id partial aborted effect";
const STOPPED: &str = "user deadline budget_exceeded seconds_exhausted verification_failed dispute_unresolved model_error protocol_errors child_crash crash window_close interrupt disconnect shutdown";
const FINISHED_OK: &str = "finish stopped deadline budget_exceeded seconds_exhausted verification_failed dispute_unresolved";
const FINISHED_ERROR: &str = "error model_error protocol_errors child_crash";
pub(super) const DECISIONS: &str = "allow_once allow_session allow_project deny";

pub(super) fn one_of(value: &Value, allowed: &str) -> bool {
    value.as_str().is_some_and(|s| allowed.split_ascii_whitespace().any(|word| word == s))
}

pub(super) fn event_name(event: &Value) -> &str {
    event["event"].as_str().unwrap_or("")
}

pub(super) fn normalize(mut event: Value) -> Result<Value, &'static str> {
    let obj = event.as_object_mut().ok_or("non-object JSONL frame from sidecar")?;
    for (alias, canonical) in [("type", "event"), ("cycleId", "cycle"), ("questionId", "question_id"), ("interrupted", "aborted")] {
        if let Some(value) = obj.remove(alias) {
            obj.entry(canonical).or_insert(value);
        }
    }
    if obj.get("event").and_then(Value::as_str) == Some("child.result") {
        obj.insert("event".into(), json!("child.finished"));
    }
    if let Some(options) = obj.get_mut("options").and_then(Value::as_array_mut) {
        for option in options {
            if let Some(label) = option.as_str() {
                *option = json!({"id": label, "label": label});
            }
        }
    }
    if let Some(index) = obj.remove("optionIndex") {
        if !obj.contains_key("option_id") {
            let option = index.as_u64().and_then(|i| usize::try_from(i).ok())
                .and_then(|i| obj.get("options")?.as_array()?.get(i)?.get("id"))
                .cloned().unwrap_or_else(|| json!(index.to_string()));
            obj.insert("option_id".into(), option);
        }
    }
    if event["v"].as_u64() != Some(1) {
        return Err("invalid sidecar event version");
    }
    let name = event_name(&event);
    let fields = match name {
        "ready" => "v event event_id ts sidecar_version capabilities",
        "cycle.started" => "goal permission engine_approval deadline stages",
        "cycle.resumed" => "from_step stage",
        "cycle.recovered" => "previous_cycle checkpoint warning",
        "stage.started" => "stage",
        "stage.finished" => "stage status summary evidence not_checked files",
        "step" => "action phase note",
        "step.aborted" => "action reason",
        "child.started" => "child_id parent role goal background max_turns",
        "child.finished" => "child_id status summary stop_reason",
        "waiting_children" => "",
        "permission.request" => "permission_id action reason risk files expires_at",
        "permission.resolved" => "permission_id decision by",
        "question" => "question_id text options default why branch source header multiple custom background notes questions",
        "question.answered" => "question_id answer by",
        "steer.accepted" => "request_id kind",
        "steer.applied" => "request_id",
        "checkpoint" => "path reason durable",
        "stopping" => "mode request_id target",
        "stop.deferred" => "mode request_id tool",
        "stopped" => "reason last_checkpoint aborted_step models_used",
        "finished" => "summary stop_reason exit_code stage limitations evidence not_checked models_used",
        "plan.ready" => "plan_id summary files_planned risks",
        "plan.approved" => "plan_id decision",
        "findings" => "verdict summary findings recommendations awaiting_triage",
        "arbiter.started" => "dispute_id round roles",
        "arbiter.finished" => "dispute_id verdict summary",
        "provider.retry" => "attempt max_attempts delay_ms reason provider model",
        "provider.fallback" => "from_model to_model reason owner_approved",
        "usage" => "tokens_in tokens_out usd tracked",
        "budget.warning" => "pct limit_kind threshold",
        "error" => "code message fatal",
        "heartbeat" => "elapsed_ms activity",
        _ => return Err("unknown sidecar event"),
    };
    let obj = event.as_object().expect("validated object");
    if obj.keys().any(|field| !fields.split_ascii_whitespace().any(|k| k == field)
        && (name == "ready" || !ENVELOPE.split_ascii_whitespace().any(|k| k == field))) {
        return Err("unknown field on sidecar event");
    }
    if name == "ready" {
        return Ok(event);
    }
    if ["event_id", "cycle", "ts", "agent"].iter().any(|k| !text(&event[*k]))
        || !matches!(event["seq"].as_u64(), Some(1..=9_007_199_254_740_991)) {
        return Err("invalid sidecar event envelope");
    }
    if obj.contains_key("partial") && !matches!(name, "stopped" | "finished" | "child.finished" | "error") {
        return Err("partial disallowed on non-terminal event");
    }
    let valid = match name {
        "stopped" => one_of(&event["reason"], STOPPED) && event["aborted"].is_boolean()
            && one_of(&event["effect"], "none applied unknown"),
        "finished" => event["partial"].is_boolean() && (one_of(&event["stop_reason"], FINISHED_OK)
            || one_of(&event["stop_reason"], FINISHED_ERROR)),
        "question" => valid_question(&event),
        "question.answered" => text(&event["question_id"]) && match event["by"].as_str() {
            Some("owner") => event["answer"].is_string(),
            Some("stop") => obj.get("answer").is_some_and(Value::is_null),
            _ => false,
        },
        "plan.approved" => text(&event["plan_id"]) && one_of(&event["decision"], "approve revise"),
        "permission.request" => text(&event["permission_id"]),
        "permission.resolved" => one_of(&event["decision"], DECISIONS),
        "findings" => obj.get("verdict").is_some_and(|v| v.is_null() || one_of(v, "pass fail needs-info"))
            && event["summary"].is_string() && event["awaiting_triage"].is_boolean()
            && event["recommendations"].as_array().is_some_and(|a| a.iter().all(Value::is_string))
            && event["findings"].as_array().is_some_and(|a| a.iter().all(valid_finding)),
        _ => true,
    };
    if !valid {
        return Err("invalid sidecar event payload");
    }
    Ok(event)
}

fn text(v: &Value) -> bool {
    v.as_str().is_some_and(|s| !s.is_empty())
}

fn valid_question(v: &Value) -> bool {
    if v["options"].is_null() {
        return v["default"].is_null();
    }
    let Some(options) = v["options"].as_array() else { return false };
    if !matches!(options.len(), 0 | 2..=4) { return false; }
    let mut ids = Vec::new();
    for option in options {
        let (Some(id), Some(label)) = (option["id"].as_str(), option["label"].as_str()) else { return false };
        if !matches!(label.encode_utf16().count(), 1..=200) || ids.contains(&id) { return false; }
        ids.push(id);
    }
    v["default"].is_null() || v["default"].as_str().is_some_and(|id| ids.contains(&id))
}

fn valid_finding(v: &Value) -> bool {
    let Some(obj) = v.as_object() else { return false };
    const REQUIRED: &str = "finding_id title reason source_role severity category file line_start line_end verified_location status";
    let required: Vec<&str> = REQUIRED.split_ascii_whitespace().collect();
    required.iter().all(|k| obj.contains_key(*k)) && obj.iter().all(|(k, val)|
        required.contains(&k.as_str()) || (matches!(k.as_str(), "evidence" | "suggested_fix") && val.is_string()))
        && ["finding_id", "title", "reason", "source_role"].iter().all(|k| v[*k].is_string())
        && text(&v["finding_id"]) && one_of(&v["severity"], "critical high medium low info")
        && one_of(&v["category"], "security correctness performance style test general")
        && one_of(&v["status"], "open fixed dismissed clarify") && (v["file"].is_null() || v["file"].is_string())
        && ["line_start", "line_end"].iter().all(|k| v[*k].is_null() || v[*k].as_u64().is_some_and(|n| n > 0))
        && v["verified_location"].is_boolean()
}

#[derive(Default)]
pub(super) struct Sequence {
    last: u64,
    recent: VecDeque<(u64, u64, u64)>, // seq, event ID digest, normalized frame digest
}

fn digest<T: Hash + ?Sized>(v: &T) -> u64 {
    let mut state = DefaultHasher::new();
    v.hash(&mut state);
    state.finish()
}

impl Sequence {
    pub(super) fn accept(&mut self, event: &Value, cycle: &str, resume: bool) -> Result<bool, &'static str> {
        let Some(seq) = event["seq"].as_u64() else { return Ok(true) }; // ready has no seq
        if event["cycle"].as_str() != Some(cycle) {
            return Err("sidecar event belongs to a different cycle");
        }
        let id = digest(event["event_id"].as_str().expect("validated event id"));
        let hash = digest(&event.to_string());
        if let Some(row) = self.recent.iter().find(|row| row.0 == seq || row.1 == id) {
            return if *row == (seq, id, hash) { Ok(false) } else { Err("conflicting sidecar event sequence or ID") };
        }
        let resume_anchor = self.last == 0 && resume && event_name(event) == "cycle.resumed";
        if seq != self.last + 1 && !resume_anchor {
            return Err("non-contiguous sidecar event sequence");
        }
        self.last = seq;
        self.recent.push_back((seq, id, hash));
        if self.recent.len() > SEEN_LIMIT { self.recent.pop_front(); }
        Ok(true)
    }
}

pub(super) fn terminal(state: &str) -> bool {
    matches!(state, "stopped" | "completed" | "error" | "crashed")
}

pub(super) fn reduce(current: &'static str, ev: &Value) -> (&'static str, bool) {
    if terminal(current) { return (current, false); }
    let partial = ev["partial"].as_bool() == Some(true);
    match event_name(ev) {
        "cycle.started" | "cycle.resumed" | "cycle.recovered" => ("running", false),
        "plan.ready" => ("waiting_plan", false),
        "plan.approved" if current == "waiting_plan" => ("running", false),
        "findings" if current == "running" && ev["awaiting_triage"] == true => ("waiting_review", false),
        "findings" if current == "waiting_review" && ev["awaiting_triage"] == false => ("running", false),
        "question" => ("waiting_user", false),
        "question.answered" if current == "waiting_user" => ("running", false),
        "permission.request" => ("waiting_permission", false),
        "permission.resolved" if current == "waiting_permission" => ("running", false),
        "stopping" => ("stopping", false),
        "waiting_children" => ("waiting_children", false),
        "child.finished" => (if current == "waiting_children" { "running" } else { current }, partial),
        "finished" if !partial && ev["stop_reason"] == "finish" => ("completed", false),
        "finished" if partial && one_of(&ev["stop_reason"], FINISHED_OK) => ("stopped", true),
        "finished" => ("error", true),
        "stopped" if ev["reason"] == "crash" => ("crashed", true),
        "stopped" if one_of(&ev["reason"], "model_error protocol_errors child_crash") => ("error", true),
        "stopped" => ("stopped", true),
        "error" if ev["fatal"] == true && ev["code"] == "crash" => ("crashed", true),
        "error" if ev["fatal"] == true => ("error", true),
        _ => (current, false),
    }
}
