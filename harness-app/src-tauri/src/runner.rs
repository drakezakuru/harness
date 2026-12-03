use std::collections::HashMap;
use std::path::Path;
use std::process::Stdio;
use std::sync::OnceLock;
use std::time::Duration;

use regex::{Regex, RegexBuilder};
use serde::Deserialize;
use serde_json::Value;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::process::Command;
use tokio::sync::watch;

use crate::contract::{get_contract, BuiltCommand};
use crate::ipc::{category_of_exit, BridgeError, ErrorCategory, InvokeResult, StreamState};

const MAX_BYTES: usize = 8 * 1024 * 1024;
const MAX_LINES: usize = 5000;
const KILL_GRACE_MS: u64 = 2000;

pub const ALLOWED_PARENT_ENV_KEYS: &[&str] = &[
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "WINDIR",
    "APPDATA",
    "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
];

#[derive(Deserialize)]
struct RedactionSpec {
    regex: String,
    flags: Vec<String>,
    replace: Option<String>,
}

#[derive(Deserialize)]
struct RedactionRules {
    version: u32,
    replacement: String,
    patterns: Vec<RedactionSpec>,
}

fn redaction_rules() -> &'static (String, Vec<(Regex, String)>) {
    static RULES: OnceLock<(String, Vec<(Regex, String)>)> = OnceLock::new();
    RULES.get_or_init(|| {
        let spec: RedactionRules = serde_json::from_str(include_str!("../../src/shared/redaction-rules.json"))
            .expect("valid shared redaction rules");
        assert_eq!(spec.version, 1);
        let compiled = spec.patterns.into_iter().map(|p| {
            let re = RegexBuilder::new(&p.regex)
                .case_insensitive(p.flags.iter().any(|flag| flag == "IGNORECASE"))
                .build().expect("valid shared redaction pattern");
            let replacement = p.replace.map(|s| s.replace("\\1", "${1}"))
                .unwrap_or_else(|| spec.replacement.clone());
            (re, replacement)
        }).collect();
        (spec.replacement, compiled)
    })
}

pub fn redact_secrets(text: &str) -> String {
    let mut out = text.to_string();
    for (re, replacement) in &redaction_rules().1 {
        out = re.replace_all(&out, replacement.as_str()).into_owned();
    }
    out
}

pub fn redact_with_env(text: &str, env: &HashMap<String, String>) -> String {
    let mut out = text.to_string();
    let mut literals: Vec<_> = env.iter().filter_map(|(key, value)| {
        (value.len() >= 4 && ["PASSWORD", "SECRET", "TOKEN", "KEY"].iter().any(|kind| key.contains(kind)))
            .then_some(value.as_str())
    }).collect();
    literals.sort_unstable_by(|a, b| b.len().cmp(&a.len()).then_with(|| a.cmp(b)));
    for literal in literals {
        out = out.replace(literal, &redaction_rules().0);
    }
    redact_secrets(&out)
}

pub fn redact_value(value: Value, env: &HashMap<String, String>) -> Value {
    match value {
        Value::String(text) => Value::String(redact_with_env(&text, env)),
        Value::Array(items) => Value::Array(items.into_iter().map(|item| redact_value(item, env)).collect()),
        Value::Object(fields) => Value::Object(fields.into_iter().map(|(k, v)| (k, redact_value(v, env))).collect()),
        primitive => primitive,
    }
}

pub fn build_child_env(extra: &HashMap<String, String>) -> HashMap<String, String> {
    let mut out = HashMap::new();
    out.insert("HARNESS_JSON".to_string(), "1".to_string());
    for key in ALLOWED_PARENT_ENV_KEYS {
        if let Ok(val) = std::env::var(key) {
            if !val.is_empty() {
                out.insert((*key).to_string(), val);
            }
        }
    }
    for (k, v) in extra {
        out.insert(k.clone(), v.clone());
    }
    out
}

pub async fn kill_process_group(pid: Option<u32>, grace_ms: u64) {
    let Some(pid) = pid else { return; };
    #[cfg(unix)]
    {
        let pgid = format!("-{pid}");
        let _ = Command::new("kill").args(["-TERM", &pgid]).status().await;
        tokio::time::sleep(Duration::from_millis(grace_ms.min(500))).await;
        let _ = Command::new("kill").args(["-KILL", &pgid]).status().await;
    }
    #[cfg(not(unix))]
    {
        let _ = grace_ms;
        let _ = pid;
    }
}

pub fn declared_timeout(contract: &crate::contract::Contract, op: &str, fallback: u64) -> u64 {
    contract
        .operations
        .get(op)
        .and_then(|spec| spec.timeout_ms)
        .filter(|&v| v > 0)
        .unwrap_or(fallback)
}

fn is_retryable(op: &str) -> bool {
    op == "task.follow" || op == "task.reopen"
}

struct RawRun {
    code: Option<i32>,
    frames: Vec<Value>,
    text: String,
    timed_out: bool,
    cancelled: bool,
}

async fn run_cli<F>(
    executable: &str,
    built: &BuiltCommand,
    timeout_ms: u64,
    cwd: &Path,
    env: &HashMap<String, String>,
    cancel_rx: Option<watch::Receiver<bool>>,
    mut on_frame: Option<&mut F>,
) -> RawRun
where
    F: FnMut(Value) + Send,
{
    let child_env = build_child_env(env);
    let mut cmd = Command::new(executable);
    cmd.args(&built.argv)
        .current_dir(cwd)
        .env_clear()
        .envs(&child_env)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);

    #[cfg(unix)]
    cmd.process_group(0);

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(_) => {
            return RawRun {
                code: None,
                frames: Vec::new(),
                text: String::new(),
                timed_out: false,
                cancelled: false,
            };
        }
    };
    let child_pid = child.id();

    let stdin = child.stdin.take();
    let input = built.stdin.as_deref();
    let send_stdin = async move {
        if let Some(mut stdin) = stdin {
            if let Some(input) = input {
                let _ = stdin.write_all(input.as_bytes()).await;
            }
            let _ = stdin.shutdown().await;
        }
    };

    let mut stdout = child.stdout.take().expect("stdout piped");
    let mut stderr = child.stderr.take().expect("stderr piped");

    // Drain stderr silently so pipe never blocks and raw stderr never escapes to renderer (`B4`).
    let stderr_task = tokio::spawn(async move {
        let mut sink = [0u8; 4096];
        loop {
            match stderr.read(&mut sink).await {
                Ok(0) | Err(_) => break,
                Ok(_) => {}
            }
        }
    });

    let read_and_wait = async {
        let mut out_bytes = Vec::new();
        let mut line_count = 0usize;
        let mut exceeded = false;
        let mut chunk = [0u8; 8192];
        let mut pending = Vec::new();

        loop {
            match stdout.read(&mut chunk).await {
                Ok(0) => break,
                Ok(n) => {
                    if out_bytes.len() + n > MAX_BYTES {
                        exceeded = true;
                        let _ = child.kill().await;
                        break;
                    }
                    let slice = &chunk[..n];
                    out_bytes.extend_from_slice(slice);
                    line_count += slice.iter().filter(|&&b| b == b'\n').count();
                    if line_count > MAX_LINES {
                        exceeded = true;
                        let _ = child.kill().await;
                        break;
                    }
                    if let Some(cb) = on_frame.as_deref_mut() {
                        for line in slice.split_inclusive(|&byte| byte == b'\n') {
                            pending.extend_from_slice(line);
                            if line.last() == Some(&b'\n') {
                                if let Ok(frame) = serde_json::from_slice::<Value>(&pending) {
                                    cb(redact_value(frame, env));
                                }
                                pending.clear();
                            }
                        }
                    }
                }
                Err(_) => break,
            }
        }

        if let Some(cb) = on_frame.as_deref_mut() {
            if let Ok(frame) = serde_json::from_slice::<Value>(&pending) {
                cb(redact_value(frame, env));
            }
        }
        let status = child.wait().await.ok();
        (out_bytes, exceeded, status)
    };
    let execute = async {
        let (_, output) = tokio::join!(send_stdin, read_and_wait);
        output
    };

    let deadline = Duration::from_millis(timeout_ms.max(1));
    let mut cancel_watch = cancel_rx;

    tokio::select! {
        res = tokio::time::timeout(deadline, execute) => {
            stderr_task.abort();
            match res {
                Ok((out_bytes, exceeded, status)) => {
                    let stdout_str = String::from_utf8_lossy(&out_bytes).into_owned();
                    let mut frames = Vec::new();
                    if !exceeded {
                        for line in stdout_str.lines() {
                            let trimmed = line.trim();
                            if trimmed.is_empty() {
                                continue;
                            }
                            if let Ok(v) = serde_json::from_str::<Value>(trimmed) {
                                frames.push(redact_value(v, env));
                            } else {
                                frames.clear();
                                break;
                            }
                        }
                    }
                    RawRun {
                        code: status.and_then(|s| s.code()),
                        frames,
                        text: redact_with_env(&stdout_str, env),
                        timed_out: false,
                        cancelled: false,
                    }
                }
                Err(_) => {
                    kill_process_group(child_pid, KILL_GRACE_MS).await;
                    let _ = child.kill().await;
                    RawRun {
                        code: None,
                        frames: Vec::new(),
                        text: String::new(),
                        timed_out: true,
                        cancelled: false,
                    }
                }
            }
        }
        _ = async {
            if let Some(ref mut rx) = cancel_watch {
                while !*rx.borrow() {
                    if rx.changed().await.is_err() {
                        std::future::pending::<()>().await;
                    }
                }
            } else {
                std::future::pending::<()>().await;
            }
        } => {
            stderr_task.abort();
            kill_process_group(child_pid, KILL_GRACE_MS).await;
            let _ = child.kill().await;
            RawRun {
                code: None,
                frames: Vec::new(),
                text: String::new(),
                timed_out: false,
                cancelled: true,
            }
        }
    }
}

fn as_result(op: &str, run: RawRun, error: Option<BridgeError>) -> InvokeResult {
    let redacted_err = error.map(|mut err| {
        err.message = redact_secrets(&err.message);
        err
    });
    InvokeResult {
        ok: redacted_err.is_none() && run.code == Some(0),
        op: op.to_string(),
        exit_code: run.code,
        frames: run.frames,
        text: run.text,
        error: redacted_err,
    }
}

pub async fn invoke_cli<FFrame, FState>(
    executable: &str,
    op: &str,
    built: &BuiltCommand,
    timeout_ms: u64,
    cwd: &Path,
    env: &HashMap<String, String>,
    cancel_rx: Option<watch::Receiver<bool>>,
    mut on_frame: Option<FFrame>,
    mut on_state: Option<FState>,
) -> InvokeResult
where
    FFrame: FnMut(Value) + Send,
    FState: FnMut(StreamState, u32) + Send,
{
    let contract = get_contract();
    let retryable = is_retryable(op);
    let attempts = if retryable { 3 } else { 1 };
    let mut last = RawRun {
        code: None,
        frames: Vec::new(),
        text: String::new(),
        timed_out: false,
        cancelled: false,
    };

    for attempt in 1..=attempts {
        if cancel_rx.as_ref().map(|r| *r.borrow()).unwrap_or(false) {
            return as_result(
                op,
                last,
                Some(BridgeError::new(
                    ErrorCategory::Interrupted,
                    "cancelled_local",
                    "operation was cancelled",
                    None,
                )),
            );
        }
        if let Some(cb) = on_state.as_mut() {
            cb(
                if attempt == 1 {
                    StreamState::Running
                } else {
                    StreamState::Reconnecting
                },
                attempt,
            );
        }
        last = run_cli(
            executable,
            built,
            timeout_ms,
            cwd,
            env,
            cancel_rx.clone(),
            on_frame.as_mut(),
        )
        .await;

        if last.cancelled || matches!(last.code, Some(0) | Some(2) | Some(3) | Some(5)) || !retryable {
            break;
        }
        if attempt < attempts {
            tokio::time::sleep(Duration::from_millis(100 * 2u64.pow(attempt - 1))).await;
        }
    }

    if last.cancelled {
        return as_result(
            op,
            last,
            Some(BridgeError::new(
                ErrorCategory::Interrupted,
                "cancelled_local",
                "operation was cancelled",
                None,
            )),
        );
    }
    if last.timed_out {
        return as_result(
            op,
            last,
            Some(BridgeError::new(
                ErrorCategory::Unavailable,
                "timeout",
                "CLI exceeded its deadline",
                None,
            )),
        );
    }
    let Some(code) = last.code else {
        return as_result(
            op,
            last,
            Some(BridgeError::new(
                ErrorCategory::Unavailable,
                "spawn_failed",
                "CLI could not be started",
                None,
            )),
        );
    };
    if code != 0 {
        return as_result(
            op,
            last,
            Some(BridgeError::new(
                category_of_exit(contract, code),
                format!("exit_{code}"),
                "CLI refused the operation",
                Some(code),
            )),
        );
    }
    as_result(op, last, None)
}
