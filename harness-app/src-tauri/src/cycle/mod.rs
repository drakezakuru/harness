//! Tauri's local cycle runtime. Python owns the durable execution ledger; this host owns
//! launch grants, subprocess lifetime and the renderer's bounded event projection.
mod grants;
mod normalizer;
mod process;
mod registry;

use std::collections::{HashMap, HashSet, VecDeque};
use std::path::PathBuf;
use std::sync::{Arc, Mutex, Weak};

use chrono::{DateTime, SecondsFormat, Utc};
use serde_json::{json, Map, Value};
use tokio::sync::watch;
use uuid::Uuid;

use crate::contract::{get_contract, is_cycle_id, validate_operation_params};
use crate::ipc::{BridgeError, BridgeEvent, ErrorCategory, InvokeResult};

use self::grants::Grants;
use self::normalizer::{event_name, one_of, reduce, terminal, DECISIONS};
use self::process::{Hooks, Process, Redact};
use self::registry::{History, ProjectGrants};
pub use self::process::SidecarLaunch;

const MAX_RUNS: usize = 24;
const MAX_LIVE: usize = 12;
const MAX_EVENTS: usize = 500;
const MAX_EVENT_BYTES: usize = 2 * 1024 * 1024;
const MAX_STDERR: usize = 32;
const MAX_QUESTIONS: usize = 16;

#[derive(Clone, Debug)]
pub struct CycleFolder {
    pub id: String,
    pub path: PathBuf,
    pub token: String,
}

type Emit = Arc<dyn Fn(BridgeEvent) + Send + Sync>;

pub struct CycleSupervisor { inner: Arc<Inner> }
struct Inner { state: Mutex<State>, emit: Option<Emit> }
struct State {
    closing: bool,
    grants: Grants,
    history: History,
    project: ProjectGrants,
    runs: HashMap<String, Arc<Run>>,
    order: VecDeque<String>,
    // Keyed by the physical folder identity, not a renderer-visible folder ID.
    reserved: HashSet<String>,
    starting: HashSet<String>,
}

struct Run {
    cycle: String,
    folder: CycleFolder,
    process: Process,
    redact: Redact,
    data: Mutex<RunData>,
    changes: watch::Sender<()>,
}

struct RunData {
    base: Value,
    permission: String,
    state: &'static str,
    acked: bool,
    closed: bool,
    partial: bool,
    step: u64,
    seq: u64,
    session: Value,
    checkpoint: Value,
    questions: Vec<Value>,
    pending_permission: Value,
    deciding: bool,
    plan: Value,
    findings: Value,
    events: VecDeque<(usize, Value)>,
    bytes: usize,
    evicted_required: u64,
    terminal: Option<Value>,
    stderr: VecDeque<String>,
    session_grants: HashSet<String>,
}

fn iso_now() -> String { Utc::now().to_rfc3339_opts(SecondsFormat::Millis, true) }

fn result(op: &str, frame: Value) -> InvokeResult {
    InvokeResult { ok: true, op: op.into(), exit_code: Some(0), frames: vec![frame], text: String::new(), error: None }
}

pub(super) fn unavailable(message: &'static str) -> BridgeError {
    BridgeError::new(ErrorCategory::Unavailable, "sidecar_unavailable", message, None)
}

fn cycle_not_found() -> BridgeError {
    BridgeError::invalid_request("cycle_not_found", "cycle not found")
}
fn wrong_owner() -> BridgeError {
    BridgeError::forbidden("unknown_folder", "cycle does not belong to the requested folder")
}
fn active() -> BridgeError {
    BridgeError::conflict("cycle_active", "another cycle is already active in this folder")
}
fn busy() -> BridgeError { BridgeError::conflict("workspace_busy", "a workspace mutation is in progress") }
fn bad_param(message: &'static str) -> BridgeError { BridgeError::invalid_request("invalid_request", message) }

impl RunData {
    fn new(base: Value, permission: String, prior: Option<&Value>) -> Self {
        Self { base, permission, state: "starting", acked: false, closed: false, partial: false,
            step: 0, seq: prior.and_then(|x| x["last_seq"].as_u64()).unwrap_or(0),
            session: prior.map_or(Value::Null, |x| x["session"].clone()),
            checkpoint: prior.map_or(Value::Null, |x| x["last_checkpoint"].clone()),
            questions: Vec::new(), pending_permission: Value::Null, deciding: false, plan: Value::Null,
            findings: Value::Null, events: VecDeque::new(), bytes: 0, evicted_required: 0,
            terminal: None, stderr: VecDeque::new(), session_grants: HashSet::new() }
    }
    fn snapshot(&self) -> Value {
        let mut row = self.base.clone();
        row["state"] = json!(self.state);
        row["partial"] = json!(self.partial);
        row["step"] = json!(self.step);
        row["last_seq"] = json!(self.seq);
        row["session"] = self.session.clone();
        row["last_checkpoint"] = self.checkpoint.clone();
        row["pending_questions"] = json!(self.questions);
        row["pending_permission"] = self.pending_permission.clone();
        row["pending_plan"] = self.plan.clone();
        row["findings"] = self.findings.clone();
        row["resumable"] = json!(matches!(self.state, "stopped" | "crashed") && !self.session.is_null() && !self.checkpoint.is_null());
        row
    }
    fn push(&mut self, event: Value) {
        let bytes = event.to_string().len();
        if event_name(&event) == "heartbeat" && (self.events.len() >= MAX_EVENTS || self.bytes + bytes > MAX_EVENT_BYTES) { return; }
        while self.events.len() >= MAX_EVENTS || self.bytes + bytes > MAX_EVENT_BYTES {
            let candidate = self.events.iter().position(|(_, v)| event_name(v) == "heartbeat").unwrap_or(0);
            let Some((old_bytes, old)) = self.events.remove(candidate) else { return; };
            self.bytes -= old_bytes;
            if event_name(&old) != "heartbeat" {
                self.evicted_required = self.evicted_required.max(old["seq"].as_u64().unwrap_or(0));
            }
        }
        self.bytes += bytes;
        self.events.push_back((bytes, event));
    }
    fn project(&mut self, event: &Value, raw: &Value, resumable_checkpoint: bool) {
        if let Some(seq) = raw["seq"].as_u64() { self.seq = seq; }
        if let Some(step) = raw["step"].as_u64() { self.step = step; }
        if registry::valid_session(&event["session"]) { self.session = event["session"].clone(); }
        match event_name(raw) {
            "cycle.started" | "cycle.resumed" => { self.base["started_at"] = event["ts"].clone(); }
            "plan.ready" => self.plan = event.clone(),
            "plan.approved" => self.plan = Value::Null,
            "findings" => self.findings = event.clone(),
            "question" => {
                if self.questions.len() >= MAX_QUESTIONS { self.questions.remove(0); }
                self.questions.push(event.clone());
            }
            "question.answered" => self.questions.retain(|q| q["question_id"] != event["question_id"]),
            "permission.request" => { self.pending_permission = event.clone(); self.deciding = false; }
            "permission.resolved" if self.pending_permission["permission_id"] == event["permission_id"] => {
                self.pending_permission = Value::Null;
                self.deciding = false;
            }
            "checkpoint" if resumable_checkpoint => {
                self.checkpoint = json!({"step":event["step"], "ts":event["ts"], "path":event["path"], "durable":true});
            }
            "stopped" if self.checkpoint.is_null() && event["last_checkpoint"].is_object() => {
                self.checkpoint = event["last_checkpoint"].clone();
            }
            _ => {}
        }
        let (state, partial) = reduce(self.state, raw);
        self.state = state;
        self.partial |= partial;
        if terminal(state) && self.terminal.is_none() {
            self.questions.clear();
            self.pending_permission = Value::Null;
            self.plan = Value::Null;
            self.session_grants.clear();
            self.terminal = Some(event.clone());
        }
        if raw["seq"].is_u64() { self.push(event.clone()); }
    }
}

/// Cursor-based delivery over a shared bounded ring: slow readers never block the duplex actor.
/// Heartbeats may be discarded; losing other events fails explicitly so the host can refresh status.
pub struct CycleFollow {
    run: Arc<Run>, updates: watch::Receiver<()>, cursor: u64, done: bool,
}

impl CycleFollow {
    pub async fn next(&mut self) -> Result<Option<Value>, BridgeError> {
        if self.done { return Ok(None); }
        loop {
            {
                let data = self.run.data.lock().unwrap();
                if self.cursor < data.evicted_required {
                    self.done = true;
                    return Err(BridgeError::conflict("cursor_expired", "cycle replay window expired; refresh cycle status"));
                }
                if let Some((_, row)) = data.events.iter().find(|(_, v)| v["seq"].as_u64().is_some_and(|seq| seq > self.cursor)) {
                    self.cursor = row["seq"].as_u64().unwrap_or(self.cursor);
                    return Ok(Some(row.clone()));
                }
                if terminal(data.state) || data.closed {
                    self.done = true;
                    return Ok(None);
                }
            }
            let _ = self.updates.changed().await;
        }
    }
    pub fn terminal(&self) -> Option<Value> { self.run.data.lock().unwrap().terminal.clone() }

    /// The same terminal classification used by status and registry persistence.
    pub fn terminal_state(&self) -> Option<&'static str> {
        let state = self.run.data.lock().unwrap().state;
        terminal(state).then_some(state)
    }
}

/// Owned guard: a rollback and an admitted start cannot overlap, even across async CLI calls.
pub struct RollbackReservation { runtime: Arc<Inner>, token: String, cycle: Option<String> }
impl Drop for RollbackReservation {
    fn drop(&mut self) {
        let mut state = self.runtime.state.lock().unwrap();
        state.reserved.remove(&self.token);
        if let Some(cycle) = &self.cycle { state.starting.remove(cycle); }
    }
}

fn same_owner(folder: &CycleFolder, stored: &CycleFolder) -> bool {
    stored.id == folder.id && stored.token == folder.token && stored.path == folder.path
}
fn row_owner(folder: &CycleFolder, row: &Value) -> bool {
    row["folderId"] == folder.id && row["folderToken"] == folder.token
}
fn owner(state: &State, folder: &CycleFolder, cycle: &str) -> Result<(), BridgeError> {
    if !is_cycle_id(cycle) { return Err(bad_param("invalid cycle identifier")); }
    if state.runs.get(cycle).is_some_and(|run| !same_owner(folder, &run.folder))
        || state.history.get(cycle).is_some_and(|row| !row_owner(folder, row)) {
        return Err(wrong_owner());
    }
    Ok(())
}
fn active_in(state: &State, token: &str) -> bool {
    state.runs.values().any(|run| run.folder.token == token && !terminal(run.data.lock().unwrap().state))
}

impl CycleSupervisor {
    pub fn new(session_dir: PathBuf, emit: Option<Emit>) -> Self {
        Self { inner: Arc::new(Inner { state: Mutex::new(State { closing: false, grants: Grants::default(),
            history: History::new(session_dir.clone()), project: ProjectGrants::new(session_dir),
            runs: HashMap::new(), order: VecDeque::new(), reserved: HashSet::new(), starting: HashSet::new() }), emit }) }
    }

    pub fn grant(&self, folder: &CycleFolder, params: &Map<String, Value>) -> Result<InvokeResult, BridgeError> {
        validate_operation_params(get_contract(), "cycle.grant", params)?;
        let mut state = self.inner.state.lock().unwrap();
        if state.closing { return Err(unavailable("desktop is closing")); }
        Ok(result("cycle.grant", state.grants.issue(folder, params)?))
    }

    pub fn check_owner(&self, folder: &CycleFolder, cycle: &str) -> Result<(), BridgeError> {
        owner(&self.inner.state.lock().unwrap(), folder, cycle)
    }

    pub fn reserve_rollback(&self, folder: &CycleFolder, cycle: &str) -> Result<RollbackReservation, BridgeError> {
        let mut state = self.inner.state.lock().unwrap();
        if state.closing { return Err(unavailable("desktop is closing")); }
        owner(&state, folder, cycle)?;
        if active_in(&state, &folder.token) || !state.reserved.insert(folder.token.clone()) { return Err(busy()); }
        Ok(RollbackReservation { runtime: self.inner.clone(), token: folder.token.clone(), cycle: None })
    }

    pub fn diagnostic_rows(&self, folder: &CycleFolder, cycle: &str) -> Result<Vec<String>, BridgeError> {
        let state = self.inner.state.lock().unwrap();
        owner(&state, folder, cycle)?;
        Ok(state.runs.get(cycle).map(|run| run.data.lock().unwrap().stderr.iter().cloned().collect()).unwrap_or_default())
    }

    pub async fn start(&self, folder: CycleFolder, params: &Map<String, Value>, launch: SidecarLaunch) -> Result<InvokeResult, BridgeError> {
        validate_operation_params(get_contract(), "cycle.start", params)?;
        let cycle = params.get("cycle").and_then(Value::as_str).map(str::to_owned)
            .unwrap_or_else(|| format!("c-{}", &Uuid::new_v4().simple().to_string()[..12]));
        let resume = params.get("resume").and_then(Value::as_bool).unwrap_or(false);
        let permission = params["permission"].as_str().ok_or_else(|| bad_param("invalid permission"))?.to_owned();
        let workspace = folder.path.to_str().ok_or_else(|| bad_param("workspace path must be valid UTF-8"))?;
        let mut start = json!({"cmd":"start", "cycle":cycle, "session":null, "resume":resume,
            "workspace":workspace, "folder_token":folder.token, "goal":params["goal"], "role":params["role"],
            "permission":permission, "network":params["network"], "plan_before_edit":params.get("planBeforeEdit").and_then(Value::as_bool).unwrap_or(false),
            "deadline": params.get("deadlineMinutes").and_then(Value::as_u64).map_or_else(|| json!({"kind":"until_stop"}),
                |n| json!({"kind":"minutes","minutes":n})) });
        if let Some(limits) = params.get("limitsJson").and_then(Value::as_str) {
            start["limits"] = serde_json::from_str(limits).map_err(|_| bad_param("invalid cycle limits JSON"))?;
        }
        let (admission, prior, previous) = {
            let mut state = self.inner.state.lock().unwrap();
            if state.closing { return Err(unavailable("desktop is closing")); }
            state.grants.consume(&folder, params)?;
            owner(&state, &folder, &cycle)?;
            if state.reserved.contains(&folder.token) { return Err(busy()); }
            if active_in(&state, &folder.token) || state.starting.contains(&cycle) { return Err(active()); }
            let prior = state.runs.get(&cycle).map(|run| run.data.lock().unwrap().snapshot())
                .or_else(|| state.history.get(&cycle).cloned());
            if resume && !prior.as_ref().is_some_and(|row| registry::valid_session(&row["session"]) && row["last_checkpoint"].is_object()
                && matches!(row["state"].as_str(), Some("stopped" | "crashed"))) {
                return Err(BridgeError::conflict("cycle_not_resumable", "no retained checkpoint for this cycle"));
            }
            if !resume && prior.is_some() { return Err(BridgeError::conflict("cycle_exists", "cycle ID already exists; use resume")); }
            state.reserved.insert(folder.token.clone());
            state.starting.insert(cycle.clone());
            let previous = state.runs.values().filter(|run| run.folder.token == folder.token && !run.process.is_closed())
                .map(|run| run.process.clone()).collect::<Vec<_>>();
            (RollbackReservation { runtime: self.inner.clone(), token: folder.token.clone(), cycle: Some(cycle.clone()) }, prior, previous)
        };
        for proc in &previous { proc.request_close(); }
        for proc in previous { proc.wait_closed().await; }
        if let Some(prior) = &prior { start["session"] = prior["session"].clone(); }
        let redact = launch.redact.clone();
        let base = json!({"cycle":cycle, "folderId":folder.id, "folderToken":folder.token,
            "goal":redact(params["goal"].clone()), "permission":permission, "started_at":iso_now(),
            "network":params["network"], "role":params["role"], "plan_before_edit":start["plan_before_edit"]});
        let (process, ack) = {
            let mut state = self.inner.state.lock().unwrap();
            if state.closing { return Err(unavailable("desktop is closing")); }
            while state.runs.len() >= MAX_RUNS {
                let Some(i) = state.order.iter().position(|id| state.runs.get(id).is_some_and(|r| r.process.is_closed())) else {
                    return Err(BridgeError::conflict("cycle_capacity", "desktop cycle registry is full"));
                };
                if let Some(id) = state.order.remove(i) { state.runs.remove(&id); }
            }
            if state.runs.values().filter(|run| !run.process.is_closed()).count() >= MAX_LIVE {
                return Err(BridgeError::conflict("cycle_capacity", "too many sidecar processes are running"));
            }
            let hooks = make_hooks(Arc::downgrade(&self.inner), cycle.clone());
            let process = Process::spawn(launch, &folder.path, cycle.clone(), resume, hooks)?;
            let ack = process.begin(start)?;
            let (changes, _) = watch::channel(());
            let run = Arc::new(Run { cycle: cycle.clone(), folder: folder.clone(), process: process.clone(), redact,
                data: Mutex::new(RunData::new(base, permission, prior.as_ref())), changes });
            state.runs.insert(cycle.clone(), run);
            state.order.retain(|id| id != &cycle);
            state.order.push_back(cycle.clone());
            (process, ack)
        };
        drop(admission);
        let reply = ack.await.unwrap_or_else(|_| Err(unavailable("sidecar exited before acknowledging start")));
        match reply.and_then(|reply| accepted(reply, true)) {
            Ok(payload) => Ok(result("cycle.start", json!({"type":"cycle.start", "cycle":cycle, "session":payload["session"], "folderToken":folder.token}))),
            Err(err) => { process.request_close(); process.wait_closed().await; Err(err) }
        }
    }

    fn live(&self, folder: &CycleFolder, cycle: &str) -> Result<Arc<Run>, BridgeError> {
        let state = self.inner.state.lock().unwrap();
        owner(&state, folder, cycle)?;
        state.runs.get(cycle).cloned().ok_or_else(cycle_not_found)
    }

    pub async fn forward(&self, op: &str, folder: &CycleFolder, params: &Map<String, Value>) -> Result<InvokeResult, BridgeError> {
        validate_operation_params(get_contract(), op, params)?;
        let cycle = params.get("cycle").and_then(Value::as_str).ok_or_else(cycle_not_found)?;
        let run = self.live(folder, cycle)?;
        let cmd = control(op, params)?;
        let permission = event_name_like(&cmd) == "permission";
        let cleanup = {
            let mut data = run.data.lock().unwrap();
            let late_triage = op == "cycle.findingsTriage" && cmd["action"] != "fix";
            if data.closed || (terminal(data.state) && !late_triage) {
                return Err(BridgeError::conflict("cycle_terminal", "cycle is already in a terminal state"));
            }
            if op == "cycle.planApprove" || (op == "cycle.findingsTriage" && cmd["action"] == "fix") {
                if data.permission == "read_only" { return Err(BridgeError::forbidden("forbidden", "command is forbidden in read-only mode")); }
                if (op == "cycle.planApprove" && data.state != "waiting_plan")
                    || (op == "cycle.findingsTriage" && data.state != "waiting_review") { return Err(bad_param("command is not valid in the current cycle state")); }
            }
            if permission {
                let pending = &data.pending_permission;
                if pending.is_null() || pending["permission_id"] != cmd["permission_id"] || data.deciding {
                    return Err(BridgeError::invalid_request("permission_not_found", "permission request is not pending"));
                }
                if pending["risk"] != "low" && pending["risk"] != "medium" && one_of(&cmd["decision"], "allow_session allow_project") {
                    return Err(BridgeError::forbidden("invalid_request", "high-risk permissions cannot be persisted"));
                }
                if pending["expires_at"].as_str().and_then(|s| DateTime::parse_from_rfc3339(s).ok()).is_some_and(|at| at.timestamp_millis() <= Utc::now().timestamp_millis()) {
                    return Err(BridgeError::conflict("permission_expired", "permission request expired"));
                }
                let action = pending["action"].as_str().filter(|s| !s.is_empty() && s.len() <= 1024).map(str::to_owned);
                data.deciding = true;
                Some((cmd["permission_id"].clone(), cmd["decision"].clone(), action))
            } else { None }
        };
        let mut decision_guard = cleanup.as_ref().map(|(id, _, _)| PendingDecision { run: run.clone(), id: id.clone(), release: true });
        let payload = accepted(run.process.call(cmd).await?, false)?;
        if let Some((id, decision, action)) = cleanup {
            if let Some(action) = action {
                if decision == "allow_project" { self.inner.state.lock().unwrap().project.grant(&run.folder.token, &action); }
                if decision == "allow_session" {
                    let mut data = run.data.lock().unwrap();
                    if !terminal(data.state) && data.session_grants.len() < 128 { data.session_grants.insert(action); }
                }
            }
            if let Some(guard) = &mut decision_guard { guard.release = false; }
            let mut frame = payload;
            frame["type"] = json!("permission.resolved");
            frame["permission_id"] = id;
            frame["decision"] = decision;
            frame["by"] = json!("owner");
            return Ok(result(op, frame));
        }
        if op == "cycle.stop" { return Ok(result(op, json!({"type":op,"cycle":cycle,"status":"stopping"}))); }
        let mut frame = payload;
        frame["type"] = json!(op);
        Ok(result(op, frame))
    }

    pub fn status(&self, folders: &[CycleFolder], cycle: Option<&str>) -> Result<InvokeResult, BridgeError> {
        let state = self.inner.state.lock().unwrap();
        let mut rows = Vec::new();
        let mut included = HashSet::new();
        for id in state.order.iter().rev().filter(|id| cycle.is_none_or(|cycle| cycle == id.as_str())) {
            let Some(run) = state.runs.get(id) else { continue };
            if !folders.iter().any(|f| same_owner(f, &run.folder)) {
                if cycle.is_some() { return Err(wrong_owner()); }
                continue;
            }
            included.insert(id.as_str());
            rows.push(run.data.lock().unwrap().snapshot());
        }
        for row in state.history.newest().filter(|row| row["cycle"].as_str().is_some_and(|id| !included.contains(id) && cycle.is_none_or(|cycle| cycle == id))) {
            if folders.iter().any(|folder| row_owner(folder, row)) { rows.push(row.clone()); }
            else if cycle.is_some() { return Err(wrong_owner()); }
        }
        if cycle.is_some() {
            let mut row = rows.pop().ok_or_else(cycle_not_found)?;
            row["type"] = json!("cycle.status");
            Ok(result("cycle.status", row))
        } else { Ok(result("cycle.status", json!({"type":"cycle.status", "cycles": rows}))) }
    }

    pub fn subscribe_follow(&self, folder: &CycleFolder, cycle: &str, after_seq: Option<u64>) -> Result<CycleFollow, BridgeError> {
        let run = self.live(folder, cycle)?;
        let updates = run.changes.subscribe();
        let cursor = after_seq.unwrap_or(0);
        Ok(CycleFollow { run, updates, cursor, done: false })
    }

    pub async fn stop_all(&self, reason: &str) -> Vec<String> {
        let runs = {
            let state = self.inner.state.lock().unwrap();
            state.runs.values().filter(|r| !terminal(r.data.lock().unwrap().state)).cloned().collect::<Vec<_>>()
        };
        let mut replies = Vec::new();
        for run in &runs {
            if let Ok(reply) = run.process.begin(json!({"cmd":"stop","mode":"graceful","target":"cycle","reason":reason})) { replies.push(reply); }
        }
        for reply in replies { let _ = reply.await; }
        runs.iter().map(|r| r.cycle.clone()).collect()
    }

    pub async fn close(&self) {
        let runs = self.begin_close();
        for run in runs { run.wait_closed().await; }
    }

    fn begin_close(&self) -> Vec<Process> {
        let mut state = self.inner.state.lock().unwrap();
        state.closing = true;
        state.runs.values().map(|run| {
            run.process.request_close();
            run.process.clone()
        }).collect()
    }
}

impl Drop for CycleSupervisor {
    fn drop(&mut self) { self.begin_close(); }
}

struct PendingDecision { run: Arc<Run>, id: Value, release: bool }
impl Drop for PendingDecision {
    fn drop(&mut self) {
        if !self.release { return; }
        let mut data = self.run.data.lock().unwrap();
        if data.pending_permission["permission_id"] == self.id { data.deciding = false; }
    }
}

fn event_name_like(cmd: &Value) -> &str { cmd["cmd"].as_str().unwrap_or_default() }

fn accepted(reply: Value, start: bool) -> Result<Value, BridgeError> {
    if reply["ok"] == true && reply["result"].is_object() { return Ok(reply["result"].clone()); }
    let error = &reply["error"];
    let code = error["code"].as_str().filter(|code| !code.is_empty() && code.len() <= 64
        && code.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))).unwrap_or("sidecar_protocol");
    let message = error["message"].as_str().unwrap_or("sidecar rejected command");
    Err(if start { BridgeError::protocol(code, message) } else { BridgeError::conflict(code, message) })
}

fn control(op: &str, p: &Map<String, Value>) -> Result<Value, BridgeError> {
    let (cmd, pairs): (&str, &[(&str, &str)]) = match op {
        "cycle.steer" => ("steer", &[("requestId", "request_id"), ("steerKind", "kind"), ("text", "text")]),
        "cycle.stop" => ("stop", &[("stopMode", "mode"), ("stopTarget", "target"), ("reason", "reason")]),
        "cycle.answer" => ("answer", &[("questionId", "question_id"), ("optionId", "option_id"), ("text", "text")]),
        "cycle.permission" => ("permission", &[("permissionId", "permission_id"), ("decision", "decision"), ("note", "note")]),
        "cycle.planApprove" => ("plan.approve", &[("planId", "plan_id"), ("planDecision", "decision"), ("note", "note")]),
        "cycle.limitsUpdate" => ("limits.update", &[]),
        "cycle.findingsTriage" => ("findings.triage", &[("findingId", "finding_id"), ("triageAction", "action"), ("safeRelPath", "safe_rel_path"), ("note", "note"), ("reason", "reason")]),
        _ => return Err(BridgeError::invalid_request("unknown_operation", "unsupported cycle control")),
    };
    let mut frame = json!({"cmd":cmd});
    for (from, to) in pairs {
        if let Some(value) = p.get(*from).filter(|val| !val.is_null()) { frame[*to] = value.clone(); }
    }
    match cmd {
        "stop" => {
            if frame["target"].is_null() { frame["target"] = json!("cycle"); }
            if frame["target"] != "cycle" { return Err(BridgeError::invalid_request("unsupported", "per-child stop is unsupported")); }
            if frame["reason"].is_null() { frame["reason"] = json!("user"); }
        }
        "answer" => {
            let option = frame["option_id"].is_string();
            let text = frame["text"].as_str().is_some_and(|s| !s.trim().is_empty());
            if option == text { return Err(BridgeError::invalid_request("invalid_answer", "provide exactly one option or text answer")); }
            if !text { if let Some(map) = frame.as_object_mut() { map.remove("text"); } }
        }
        "permission" => {
            if !one_of(&frame["decision"], DECISIONS) { return Err(bad_param("invalid permission decision")); }
            if !frame["note"].is_null() && frame["decision"] != "deny" { return Err(bad_param("permission note is allowed only for denial")); }
        }
        "limits.update" => {
            frame["limits"] = serde_json::from_str(p["limitsJson"].as_str().unwrap_or_default()).map_err(|_| bad_param("invalid cycle limits JSON"))?;
        }
        _ => {}
    }
    Ok(frame)
}

fn emit_cycle(inner: &Inner, run: &Run, envelope: Value) {
    if let Some(emit) = &inner.emit { emit(BridgeEvent::Cycle { cycle: run.cycle.clone(), folder_id: Some(run.folder.id.clone()), envelope }); }
}

fn make_hooks(inner: Weak<Inner>, id: String) -> Hooks {
    let locate = Arc::new(move || {
        let inner = inner.upgrade()?;
        let run = inner.state.lock().unwrap().runs.get(&id).cloned()?;
        Some((inner, run))
    });
    let event_lookup = locate.clone();
    let exit_lookup = locate.clone();
    let protocol_lookup = locate.clone();
    let stderr_lookup = locate.clone();
    Hooks {
        event: Box::new(move |safe, raw| {
            let Some((inner, run)) = event_lookup() else { return };
            let name = event_name(raw);
            let mut state = inner.state.lock().unwrap();
            let mut data = run.data.lock().unwrap();
            let was_terminal = terminal(data.state);
            if was_terminal { return; }
            data.project(&safe, raw, raw["durable"] == true);
            let auto = if name == "permission.request" && one_of(&raw["risk"], "low medium") {
                safe["action"].as_str().filter(|action| *action == raw["action"].as_str().unwrap_or_default()
                    && (data.session_grants.contains(*action) || state.project.allows(&run.folder.token, action)))
                    .and_then(|_| run.process.begin(json!({"cmd":"permission", "permission_id":raw["permission_id"], "decision":"allow_once"})).ok()).is_some()
            } else { false };
            if auto { data.deciding = true; }
            if terminal(data.state) && !data.checkpoint.is_null() {
                state.history.remember(data.snapshot());
            }
            drop(data);
            drop(state);
            emit_cycle(&inner, &run, safe);
            run.changes.send_replace(());
        }),
        protocol: Box::new(move |message| {
            if let Some((inner, run)) = protocol_lookup() {
                if let Some(emit) = &inner.emit { emit(BridgeEvent::Protocol { stream_id: run.cycle.clone(), op: "cycle.start".into(), message: message.into() }); }
            }
        }),
        started: Box::new(move |reply| {
            if let Some((_, run)) = locate() {
                let mut data = run.data.lock().unwrap();
                data.acked = true;
                if data.state == "starting" { data.state = "running"; }
                data.session = reply["session"].clone();
            }
        }),
        stderr: Box::new(move |line| {
            if let Some((_, run)) = stderr_lookup() {
                let mut data = run.data.lock().unwrap();
                if data.stderr.len() == MAX_STDERR { data.stderr.pop_front(); }
                data.stderr.push_back(line);
            }
        }),
        exited: Box::new(move |clean_exit| {
            let Some((inner, run)) = exit_lookup() else { return };
            let mut state = inner.state.lock().unwrap();
            let mut data = run.data.lock().unwrap();
            data.closed = true;
            let synthetic = if data.acked && !terminal(data.state) {
                let raw = json!({"v":1, "event":"stopped", "event_id":format!("ev-exit-{}", Uuid::new_v4().simple()),
                    "seq":data.seq + 1, "cycle":run.cycle, "session":data.session, "ts":iso_now(), "agent":"root",
                    "partial":true, "aborted":false, "effect":"unknown", "reason":if clean_exit {"shutdown"} else {"crash"},
                    "last_checkpoint":data.checkpoint});
                let safe = (run.redact)(raw.clone());
                data.project(&safe, &raw, false);
                if !data.checkpoint.is_null() { state.history.remember(data.snapshot()); }
                Some(safe)
            } else { None };
            let not_started = !data.acked;
            drop(data);
            if not_started {
                state.runs.remove(&run.cycle);
                state.order.retain(|id| id != &run.cycle);
            }
            drop(state);
            if let Some(event) = synthetic { emit_cycle(&inner, &run, event); }
            run.changes.send_replace(());
        }),
    }
}
