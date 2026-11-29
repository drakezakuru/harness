use std::collections::HashMap;
use std::path::Path;
use std::process::Stdio;
use std::time::Duration;

use serde_json::Value;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::process::Command;

use crate::contract::{BuiltCommand, Contract};
use crate::ipc::{category_of_exit, BridgeError, ErrorCategory, InvokeResult, StreamState};

const MAX_BYTES: usize = 8 * 1024 * 1024;
const MAX_LINES: usize = 20_000;

fn tail(text: &str, max: usize) -> String {
    if text.len() <= max {
        return text.to_string();
    }
    let start = text.len() - max;
    let boundary = text
        .char_indices()
        .map(|(i, _)| i)
        .find(|&i| i >= start)
        .unwrap_or(text.len());
    text[boundary..].to_string()
}

fn is_retryable(op: &str) -> bool {
    matches!(
        op,
        "doctor"
            | "task.list"
            | "task.status"
            | "task.tree"
            | "sync.preview"
            | "sync.diff"
            | "server.status"
    )
}

pub fn declared_timeout(contract: &Contract, op: &str, fallback_ms: u64) -> u64 {
    contract
        .operations
        .get(op)
        .and_then(|s| s.timeout_ms)
        .filter(|&t| t > 0)
        .unwrap_or(fallback_ms)
}

struct RawRun {
    code: Option<i32>,
    frames: Vec<Value>,
    text: String,
    stderr_tail: String,
    timed_out: bool,
}

async fn run_cli<F>(
    executable: &str,
    built: &BuiltCommand,
    timeout_ms: u64,
    cwd: &Path,
    env: &HashMap<String, String>,
    mut on_frame: Option<&mut F>,
) -> RawRun
where
    F: FnMut(Value) + Send,
{
    let mut cmd = Command::new(executable);
    cmd.args(&built.argv)
        .current_dir(cwd)
        .envs(env)
        .env("HARNESS_JSON", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            return RawRun {
                code: None,
                frames: Vec::new(),
                text: String::new(),
                stderr_tail: e.to_string(),
                timed_out: false,
            };
        }
    };

    if let Some(mut stdin) = child.stdin.take() {
        if let Some(input) = &built.stdin {
            let _ = stdin.write_all(input.as_bytes()).await;
        }
        let _ = stdin.shutdown().await;
    }

    let mut stdout = child.stdout.take().expect("stdout piped");
    let mut stderr = child.stderr.take().expect("stderr piped");

    let stderr_task = tokio::spawn(async move {
        let mut buf = Vec::new();
        let _ = stderr.read_to_end(&mut buf).await;
        String::from_utf8_lossy(&buf).into_owned()
    });

    let read_and_wait = async {
        let mut out_bytes = Vec::new();
        let mut line_count = 0usize;
        let mut exceeded = false;
        let mut chunk = [0u8; 8192];
        let mut pending = String::new();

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
                        pending.push_str(&String::from_utf8_lossy(slice));
                        while let Some(pos) = pending.find('\n') {
                            let line = pending[..pos].trim().to_string();
                            pending.drain(..=pos);
                            if !line.is_empty() {
                                if let Ok(frame) = serde_json::from_str::<Value>(&line) {
                                    cb(frame);
                                }
                            }
                        }
                    }
                }
                Err(_) => break,
            }
        }

        let status = child.wait().await.ok();
        let stderr_str = stderr_task.await.unwrap_or_default();
        (out_bytes, exceeded, status, stderr_str)
    };

    let deadline = Duration::from_millis(timeout_ms.max(1));
    match tokio::time::timeout(deadline, read_and_wait).await {
        Ok((out_bytes, exceeded, status, stderr_str)) => {
            let stdout_str = String::from_utf8_lossy(&out_bytes).into_owned();
            let mut frames = Vec::new();
            if !exceeded && built.stdin.is_none() {
                for line in stdout_str.lines() {
                    let trimmed = line.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    match serde_json::from_str::<Value>(trimmed) {
                        Ok(v) => frames.push(v),
                        Err(_) => {
                            frames.clear();
                            break;
                        }
                    }
                }
            }
            let code = status.and_then(|s| s.code());
            RawRun {
                code,
                frames,
                text: if exceeded {
                    tail(&stdout_str, 4096)
                } else {
                    stdout_str
                },
                stderr_tail: tail(&stderr_str, 4096),
                timed_out: false,
            }
        }
        Err(_) => RawRun {
            code: None,
            frames: Vec::new(),
            text: String::new(),
            stderr_tail: String::new(),
            timed_out: true,
        },
    }
}

fn as_result(op: &str, run: RawRun, error: Option<BridgeError>) -> InvokeResult {
    InvokeResult {
        ok: error.is_none() && run.code == Some(0),
        op: op.to_string(),
        exit_code: run.code,
        frames: run.frames,
        text: run.text,
        stderr_tail: run.stderr_tail,
        error,
    }
}

pub async fn invoke_cli<FFrame, FState>(
    executable: &str,
    op: &str,
    built: &BuiltCommand,
    timeout_ms: u64,
    cwd: &Path,
    env: &HashMap<String, String>,
    mut on_frame: Option<FFrame>,
    mut on_state: Option<FState>,
) -> InvokeResult
where
    FFrame: FnMut(Value) + Send,
    FState: FnMut(StreamState, u32) + Send,
{
    let retryable = is_retryable(op);
    let attempts = if retryable { 3 } else { 1 };
    let mut last = RawRun {
        code: None,
        frames: Vec::new(),
        text: String::new(),
        stderr_tail: String::new(),
        timed_out: false,
    };

    for attempt in 1..=attempts {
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
            on_frame.as_mut(),
        )
        .await;

        if matches!(last.code, Some(0) | Some(2) | Some(3) | Some(5)) || !retryable {
            break;
        }
        if attempt < attempts {
            let backoff = 100 * 2u64.pow(attempt - 1);
            tokio::time::sleep(Duration::from_millis(backoff)).await;
        }
    }

    if last.timed_out {
        return as_result(
            op,
            last,
            Some(BridgeError::new(
                ErrorCategory::Timeout,
                "deadline_exceeded",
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
                ErrorCategory::SpawnFailed,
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
                category_of_exit(code),
                format!("exit_{code}"),
                "CLI refused the operation",
                Some(code),
            )),
        );
    }
    as_result(op, last, None)
}
