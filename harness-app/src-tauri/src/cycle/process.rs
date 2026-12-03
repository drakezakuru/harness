use std::collections::{HashMap, VecDeque};
use std::future::pending;
use std::io;
use std::path::Path;
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncRead, AsyncWriteExt, BufReader};
use tokio::process::{Child, Command};
use tokio::sync::{mpsc, oneshot, watch};
use tokio::time::{sleep_until, Instant};
use uuid::Uuid;

use crate::ipc::BridgeError;

use super::normalizer::{event_name, normalize, reduce, terminal, Sequence, FRAME_BYTES};
use super::unavailable;

const IN_FLIGHT: usize = 32;
const STOP_ACK: Duration = Duration::from_secs(3);
// A cold engine start imports the frozen interpreter on the user's machine;
// slow disks or virtualised CPUs legitimately need more than the command
// budget, so the start acknowledgement gets its own generous deadline.
const START_ACK: Duration = Duration::from_secs(60);
const INTERRUPT: Duration = Duration::from_secs(2);
const GRACEFUL: Duration = Duration::from_secs(10);
const SHUTDOWN: Duration = Duration::from_secs(7);
const DRAIN: Duration = Duration::from_millis(500);
const STDERR_BYTES: usize = 1024;
pub(super) type Redact = Arc<dyn Fn(Value) -> Value + Send + Sync>;

pub struct SidecarLaunch {
    pub executable: String,
    pub argv: Vec<String>,
    /// Complete allowlisted environment, not an overlay on the host environment.
    pub env: HashMap<String, String>,
    /// The host's shared redactor, including native profile literals when available.
    pub redact: Redact,
}

pub(super) struct Hooks {
    pub event: Box<dyn Fn(Value, &Value) + Send + Sync>,
    pub protocol: Box<dyn Fn(&'static str) + Send + Sync>,
    pub started: Box<dyn Fn(&Value) + Send + Sync>,
    pub stderr: Box<dyn Fn(String) + Send + Sync>,
    pub exited: Box<dyn Fn(bool) + Send + Sync>,
}

type Reply = Result<Value, BridgeError>;
struct Request {
    frame: Value,
    response: oneshot::Sender<Reply>,
}
struct Pending {
    name: &'static str,
    deadline: Instant,
    response: oneshot::Sender<Reply>,
}
struct WriteFrame {
    bytes: Vec<u8>,
    offset: usize,
    deadline: Instant,
}

#[derive(Clone)]
pub(super) struct Process {
    requests: mpsc::Sender<Request>,
    close: watch::Sender<bool>,
    done: watch::Receiver<bool>,
}

impl Process {
    pub(super) fn spawn(launch: SidecarLaunch, cwd: &Path, cycle: String, resume: bool, hooks: Hooks) -> Result<Self, BridgeError> {
        let runtime = tokio::runtime::Handle::try_current()
            .map_err(|_| unavailable("the sidecar runtime is not available"))?;
        let mut command = Command::new(&launch.executable);
        command.args(&launch.argv).current_dir(cwd).env_clear().envs(launch.env)
            .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped()).kill_on_drop(true);
        #[cfg(unix)]
        command.process_group(0);
        let child = command.spawn().map_err(|_| unavailable("could not start the Sqwidix sidecar"))?;
        let (requests, rx) = mpsc::channel(IN_FLIGHT);
        let (close, close_rx) = watch::channel(false);
        let (done_tx, done) = watch::channel(false);
        runtime.spawn(run(child, rx, close_rx, done_tx, launch.redact, cycle, resume, hooks));
        Ok(Self { requests, close, done })
    }

    pub(super) fn begin(&self, frame: Value) -> Result<oneshot::Receiver<Reply>, BridgeError> {
        let (response, rx) = oneshot::channel();
        self.requests.try_send(Request { frame, response }).map_err(|err| match err {
            mpsc::error::TrySendError::Full(_) => BridgeError::conflict("sidecar_busy", "sidecar command queue is full"),
            mpsc::error::TrySendError::Closed(_) => unavailable("the Sqwidix sidecar has exited"),
        })?;
        Ok(rx)
    }

    pub(super) async fn call(&self, frame: Value) -> Reply {
        self.begin(frame)?.await.unwrap_or_else(|_| Err(unavailable("the Sqwidix sidecar has exited")))
    }

    pub(super) fn request_close(&self) { self.close.send_replace(true); }
    pub(super) fn is_closed(&self) -> bool { *self.done.borrow() || self.done.has_changed().is_err() }

    pub(super) async fn wait_closed(&self) {
        let mut done = self.done.clone();
        let _ = done.wait_for(|closed| *closed).await;
    }
}

/// Cancellation-safe, newline-framed, bounded reader. Oversized lines are discarded through
/// the newline, without allocating the discarded bytes or copying a partial secret to diagnostics.
struct Lines<R> {
    reader: BufReader<R>,
    bytes: Vec<u8>,
    limit: usize,
    overflow: bool,
    eof: bool,
}

enum Line { Bytes(Vec<u8>), TooLarge, Unterminated, End }

impl<R: AsyncRead + Unpin> Lines<R> {
    fn new(reader: R, limit: usize) -> Self {
        Self { reader: BufReader::new(reader), bytes: Vec::new(), limit, overflow: false, eof: false }
    }
    async fn next(&mut self, allow_unterminated: bool) -> io::Result<Line> {
        loop {
            let buf = self.reader.fill_buf().await?;
            if buf.is_empty() {
                self.eof = true;
                return Ok(if self.overflow {
                    Line::TooLarge
                } else if self.bytes.is_empty() {
                    Line::End
                } else if allow_unterminated {
                    Line::Bytes(std::mem::take(&mut self.bytes))
                } else {
                    Line::Unterminated
                });
            }
            let newline = buf.iter().position(|b| *b == b'\n');
            let len = newline.unwrap_or(buf.len());
            if !self.overflow {
                if self.bytes.len() + len <= self.limit {
                    self.bytes.extend_from_slice(&buf[..len]);
                } else {
                    self.bytes.clear();
                    self.overflow = true;
                }
            }
            self.reader.consume(len + usize::from(newline.is_some()));
            if newline.is_some() {
                if std::mem::take(&mut self.overflow) { return Ok(Line::TooLarge); }
                return Ok(Line::Bytes(std::mem::take(&mut self.bytes)));
            }
            // Bound work per poll even when a child is flooding an unterminated line.
            tokio::task::yield_now().await;
        }
    }
}

#[derive(Default)]
struct Stderr { inside_pem: bool }

impl Stderr {
    fn push(&mut self, line: Line, redact: &Redact, hook: &dyn Fn(String)) {
        let raw = match line {
            Line::Bytes(bytes) => match String::from_utf8(bytes) { Ok(s) => s, Err(_) => return },
            Line::TooLarge => {
                // A PEM marker may be on the discarded line; don't trust following fragments.
                self.inside_pem = true;
                hook("[stderr line omitted]".into());
                return;
            }
            _ => return,
        };
        let begin = raw.contains("-----BEGIN ");
        let end = raw.contains("-----END ");
        if self.inside_pem || begin {
            self.inside_pem = !end;
            if begin { hook("[private block omitted]".into()); }
            return;
        }
        let raw = raw.trim();
        if raw.is_empty() || raw.chars().any(char::is_control) { return; }
        // General redaction is shared; also omit explicit diagnostic credential lines that
        // are too short/fragmentary to be detected by format-based redaction rules.
        let lower = raw.to_ascii_lowercase();
        if ["authorization:", "bearer ", "basic ", "harness_api_key", "sqwidix_api_key"]
            .iter().any(|part| lower.contains(part)) {
            hook("[credential omitted]".into());
        } else if let Value::String(safe) = redact(json!(raw)) {
            if safe.len() <= STDERR_BYTES { hook(safe); } else { hook("[stderr line omitted]".into()); }
        }
    }
}

fn queue(frame: &mut Value, tx: &mut VecDeque<WriteFrame>, timeout: Duration) -> Result<String, BridgeError> {
    let id = Uuid::new_v4().to_string();
    frame["id"] = json!(id);
    frame["v"] = json!(1);
    let mut bytes = serde_json::to_vec(frame).map_err(|_| BridgeError::invalid_request("invalid_request", "invalid sidecar command"))?;
    if bytes.len() >= FRAME_BYTES {
        return Err(BridgeError::invalid_request("payload_too_large", "sidecar command exceeds 64 KiB"));
    }
    bytes.push(b'\n');
    tx.push_back(WriteFrame { bytes, offset: 0, deadline: Instant::now() + timeout });
    Ok(id)
}

async fn pause_until(deadline: Option<Instant>) {
    if let Some(deadline) = deadline { sleep_until(deadline).await; } else { pending::<()>().await; }
}

#[cfg(unix)]
fn kill_group(pid: Option<u32>) {
    if let Some(pid) = pid.and_then(|pid| libc::pid_t::try_from(pid).ok()).filter(|pid| *pid > 1) {
        // SAFETY: the verified positive child PID is the process-group ID created by spawn.
        unsafe { libc::kill(-pid, libc::SIGKILL); }
    }
}
#[cfg(not(unix))]
fn kill_group(_: Option<u32>) {}

#[allow(clippy::too_many_arguments)]
async fn run(
    mut child: Child,
    mut requests: mpsc::Receiver<Request>,
    mut close: watch::Receiver<bool>,
    done: watch::Sender<bool>,
    redact: Redact,
    cycle: String,
    resume: bool,
    hooks: Hooks,
) {
    let pid = child.id();
    let mut stdin = child.stdin.take().expect("piped stdin");
    let mut stdout = Lines::new(child.stdout.take().expect("piped stdout"), FRAME_BYTES - 1);
    let mut stderr = Lines::new(child.stderr.take().expect("piped stderr"), STDERR_BYTES);
    let mut stderr_policy = Stderr::default();
    let mut tx = VecDeque::<WriteFrame>::new();
    let mut waiting = HashMap::<String, Pending>::new();
    let mut sequence = Sequence::default();
    let mut state = "starting";
    let mut ready = false;
    let mut start_seen = false;
    let mut closing = None::<Instant>;
    let mut shutdown_id = None;
    let mut stop: Option<(String, Instant)> = None;
    let mut exited = None;
    let mut drain_until = None;
    let mut force = false;

    loop {
        let now = Instant::now();
        if exited.is_some() && ((stdout.eof && stderr.eof) || drain_until.is_some_and(|at| now >= at)) {
            break;
        }
        if exited.is_none() && (closing.is_some_and(|at| now >= at)
            || stop.as_ref().is_some_and(|(_, at)| now >= *at)
            || tx.front().is_some_and(|front| now >= front.deadline)) {
            force = true;
            break;
        }
        let mut kill_after_timeout = false;
        waiting.retain(|_, item| {
            if item.deadline <= now {
                kill_after_timeout |= matches!(item.name, "start" | "stop");
                false
            } else { true }
        });
        if kill_after_timeout { force = true; break; }
        let timer = waiting.values().map(|item| item.deadline)
            .chain(closing).chain(stop.as_ref().map(|(_, at)| *at)).chain(drain_until)
            .chain(tx.front().map(|front| front.deadline)).min();
        tokio::select! {
            _ = pause_until(timer) => {},
            result = close.changed(), if closing.is_none() && exited.is_none() => {
                if result.is_err() || *close.borrow_and_update() {
                    closing = Some(Instant::now() + SHUTDOWN);
                    requests.close();
                    shutdown_id = queue(&mut json!({"cmd":"shutdown"}), &mut tx, SHUTDOWN).ok();
                }
            }
            request = requests.recv(), if closing.is_none() && exited.is_none() => {
                let Some(Request { mut frame, response }) = request else {
                    closing = Some(Instant::now() + SHUTDOWN);
                    shutdown_id = queue(&mut json!({"cmd":"shutdown"}), &mut tx, SHUTDOWN).ok();
                    continue;
                };
                let name = match frame["cmd"].as_str() {
                    Some("start") => "start", Some("steer") => "steer", Some("stop") => "stop",
                    Some("answer") => "answer", Some("permission") => "permission",
                    Some("plan.approve") => "plan.approve", Some("findings.triage") => "findings.triage",
                    Some("limits.update") => "limits.update", _ => {
                        let _ = response.send(Err(BridgeError::invalid_request("unknown_command", "unknown sidecar command")));
                        continue;
                    }
                };
                if waiting.len() >= IN_FLIGHT || tx.len() >= IN_FLIGHT {
                    let _ = response.send(Err(BridgeError::conflict("sidecar_busy", "too many sidecar commands are pending")));
                    continue;
                }
                let timeout = match name { "stop" => STOP_ACK, "start" => START_ACK, _ => Duration::from_secs(15) };
                match queue(&mut frame, &mut tx, timeout) {
                    Ok(id) => {
                        if name == "stop" && !terminal(state) {
                            let grace = if frame["mode"] == "interrupt" { INTERRUPT } else { GRACEFUL };
                            if grace == INTERRUPT || stop.is_none() { stop = Some((id.clone(), Instant::now() + grace)); }
                        }
                        waiting.insert(id, Pending { name, deadline: Instant::now() + timeout, response });
                    }
                    Err(err) => { let _ = response.send(Err(err)); }
                }
            }
            result = async {
                let front = tx.front().expect("non-empty queue");
                stdin.write(&front.bytes[front.offset..]).await
            }, if !tx.is_empty() && exited.is_none() => {
                match result {
                    Ok(n) if n > 0 => {
                        let front = tx.front_mut().expect("non-empty queue");
                        front.offset += n;
                        if front.offset == front.bytes.len() { tx.pop_front(); }
                    }
                    _ => { force = true; break; }
                }
            }
            item = stdout.next(false), if !stdout.eof => {
                match item {
                    Ok(Line::Bytes(bytes)) if bytes.iter().all(u8::is_ascii_whitespace) => {},
                    Ok(Line::Bytes(bytes)) => {
                        let raw = match serde_json::from_slice::<Value>(&bytes) {
                            Ok(v) if v.is_object() => v,
                            _ => { (hooks.protocol)("malformed JSONL frame from sidecar"); continue; }
                        };
                        if raw.get("id").is_some() && raw.get("event").is_none() && raw.get("type").is_none() {
                            let (Some(id), Some(cmd), Some(ok)) = (raw["id"].as_str(), raw["cmd"].as_str(), raw["ok"].as_bool()) else {
                                (hooks.protocol)("malformed sidecar reply"); continue;
                            };
                            if raw["v"] != 1 || (ok && !raw["result"].is_object()) || (!ok && !raw["error"].is_object()) {
                                (hooks.protocol)("malformed sidecar reply"); continue;
                            }
                            if shutdown_id.as_deref() == Some(id) && cmd == "shutdown" {
                                if !ok { force = true; break; }
                                continue;
                            }
                            let Some(item) = waiting.get(id) else { continue };
                            if item.name != cmd {
                                (hooks.protocol)("sidecar reply command does not match request"); continue;
                            }
                            let item = waiting.remove(id).expect("checked above");
                            let safe = redact(raw);
                            if item.name == "start" && ok {
                                if !ready || safe["result"]["cycle"].as_str() != Some(cycle.as_str())
                                    || !super::registry::valid_session(&safe["result"]["session"]) {
                                    let _ = item.response.send(Err(BridgeError::protocol("sidecar_protocol", "invalid sidecar start reply")));
                                    force = true; break;
                                }
                                start_seen = true;
                                if state == "starting" { state = "running"; }
                                (hooks.started)(&safe["result"]);
                            }
                            let rejected_start = item.name == "start" && !ok;
                            let rejected_stop = item.name == "stop" && !ok && !terminal(state);
                            let _ = item.response.send(Ok(safe));
                            if rejected_stop { force = true; break; }
                            if rejected_start && closing.is_none() {
                                closing = Some(Instant::now() + SHUTDOWN);
                                requests.close();
                                shutdown_id = queue(&mut json!({"cmd":"shutdown"}), &mut tx, SHUTDOWN).ok();
                            }
                            continue;
                        }
                        let normalized = match normalize(raw) {
                            Ok(v) => v,
                            Err(e) => { (hooks.protocol)(e); continue; }
                        };
                        if event_name(&normalized) == "ready" {
                            if ready { continue; }
                            ready = true;
                        } else if !ready || !start_seen {
                            (hooks.protocol)("sidecar event arrived before the start handshake"); continue;
                        }
                        match sequence.accept(&normalized, &cycle, resume) {
                            Ok(true) => {}, Ok(false) => continue,
                            Err(e) => { (hooks.protocol)(e); continue; }
                        }
                        // Correlation and sequence validation use the original protocol fields;
                        // only sanitized values are retained, replayed or emitted to the webview.
                        if event_name(&normalized) == "stop.deferred" && normalized["mode"] == "interrupt" {
                            if let Some((id, at)) = &mut stop {
                                if normalized["request_id"].as_str() == Some(id.as_str()) { *at = Instant::now() + GRACEFUL; }
                            }
                        }
                        state = reduce(state, &normalized).0;
                        if terminal(state) { stop = None; }
                        (hooks.event)(redact(normalized.clone()), &normalized);
                    }
                    Ok(Line::TooLarge) => (hooks.protocol)("sidecar frame exceeds 64 KiB"),
                    Ok(Line::Unterminated) => (hooks.protocol)("unterminated JSONL frame from sidecar"),
                    Ok(Line::End) => {},
                    Err(_) => { stdout.eof = true; (hooks.protocol)("failed to read sidecar stdout"); }
                }
                if stdout.eof && exited.is_none() && closing.is_none() {
                    closing = Some(Instant::now() + SHUTDOWN);
                    requests.close();
                    shutdown_id = queue(&mut json!({"cmd":"shutdown"}), &mut tx, SHUTDOWN).ok();
                }
            }
            item = stderr.next(true), if !stderr.eof => match item {
                Ok(line) => stderr_policy.push(line, &redact, &hooks.stderr),
                Err(_) => { stderr.eof = true; }
            },
            result = child.wait(), if exited.is_none() => {
                exited = Some(result.is_ok_and(|status| status.success()));
                drain_until = Some(Instant::now() + DRAIN);
                closing = None;
                stop = None;
                tx.clear();
            }
        }
    }
    requests.close();
    drop(stdin);
    // Also clean up a group whose leader exited while descendants still own inherited pipes.
    if force || !stdout.eof || !stderr.eof || exited != Some(true) {
        kill_group(pid);
    }
    if exited.is_none() {
        let _ = child.start_kill();
        let _ = child.wait().await;
    }
    for (_, item) in waiting {
        let _ = item.response.send(Err(unavailable("sidecar command did not complete before the process exited")));
    }
    (hooks.exited)(exited == Some(true) && !force);
    done.send_replace(true);
}
