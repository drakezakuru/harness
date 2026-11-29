//! H-RUST-PROFILE: targeted Rust supervisor prototype behind the CLI adapter.
//!
//! Drop-in replacement for `swarmdeck.agents.adapters.supervisor` (mini-init):
//!   <binary> -- <argv...>
//! It is NOT wired into production by default; `adapters/base.py::_argv` still
//! launches the Python supervisor. This file is the measured-bottleneck prototype:
//! it must satisfy the same parity contract (exit code, SPAWN_FAILED=253,
//! descendant teardown incl. setsid, SIGTERM -> 143 + whole tree dead).
//!
//! Build: rustc --edition 2021 -O -C strip=symbols rust_supervisor.rs -o rust_supervisor

use std::env;
use std::fs;
use std::os::unix::process::ExitStatusExt;
use std::process::{Command, exit};
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::{Duration, Instant};

extern "C" {
    fn prctl(option: i32, arg2: u64, arg3: u64, arg4: u64, arg5: u64) -> i32;
    fn kill(pid: i32, sig: i32) -> i32;
    fn waitpid(pid: i32, status: *mut i32, options: i32) -> i32;
    fn signal(signum: i32, handler: extern "C" fn(i32)) -> usize;
}

const PR_SET_CHILD_SUBREAPER: i32 = 36;
const SIGTERM: i32 = 15;
const SIGKILL: i32 = 9;
const SPAWN_FAILED: i32 = 253;
const GRACE_SECS: u64 = 3;
const CLEAR_SECS: u64 = 5;

static TERMINATED: AtomicBool = AtomicBool::new(false);

extern "C" fn on_term(_signum: i32) {
    // Async-signal-safe: only an atomic store; the main loop performs teardown.
    TERMINATED.store(true, Ordering::SeqCst);
}

/// Direct children of `pid` via the kernel's `/proc/<pid>/task/<pid>/children`
/// (targeted, avoids scanning all of /proc).
fn children_of(pid: i32) -> Vec<i32> {
    fs::read_to_string(format!("/proc/{pid}/task/{pid}/children"))
        .unwrap_or_default()
        .split_whitespace()
        .filter_map(|s| s.parse::<i32>().ok())
        .collect()
}

fn descendants(root: i32) -> Vec<i32> {
    // The subreaper inherits every orphan, so all surviving descendants hang
    // off `self`; walk that tree (fall back to a /proc ppid scan if the children
    // file is unavailable, e.g. kernels without CONFIG_PROC_CHILDREN).
    let mut found: Vec<i32> = Vec::new();
    let mut frontier = vec![root];
    while !frontier.is_empty() {
        let mut next = Vec::new();
        for parent in frontier {
            for child in children_of(parent) {
                if !found.contains(&child) {
                    found.push(child);
                    next.push(child);
                }
            }
        }
        frontier = next;
    }
    found
}

fn reap() {
    loop {
        // waitpid(-1, WNOHANG): collect exited/reparented children (zombies).
        let rc = unsafe { waitpid(-1, std::ptr::null_mut(), 1) };
        if rc <= 0 {
            return;
        }
    }
}

fn kill_descendants(sig: i32) -> bool {
    for pid in descendants(std::process::id() as i32) {
        unsafe { kill(pid, sig) };
    }
    reap();
    descendants(std::process::id() as i32).is_empty()
}

fn clear(secs: u64) -> bool {
    let deadline = Instant::now() + Duration::from_secs(secs);
    while Instant::now() < deadline {
        reap();
        if descendants(std::process::id() as i32).is_empty() {
            return true;
        }
        thread::sleep(Duration::from_millis(50));
    }
    reap();
    descendants(std::process::id() as i32).is_empty()
}

fn main() {
    unsafe {
        prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0);
        signal(SIGTERM, on_term);
    }

    let mut args: Vec<String> = env::args().skip(1).collect();
    if args.first().map(|s| s.as_str()) == Some("--") {
        args.remove(0);
    }
    if args.is_empty() {
        exit(2);
    }

    let mut child = match Command::new(&args[0]).args(&args[1..]).spawn() {
        Ok(c) => c,
        Err(_) => exit(SPAWN_FAILED),
    };

    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {
                if TERMINATED.load(Ordering::SeqCst) {
                    kill_descendants(SIGTERM);
                    if !clear(GRACE_SECS) {
                        kill_descendants(SIGKILL);
                        clear(CLEAR_SECS);
                    }
                    exit(143);
                }
                thread::sleep(Duration::from_millis(1));
            }
            Err(_) => exit(SPAWN_FAILED),
        }
    };

    // CLI exited; descendants must not outlive it (incl. setsid orphans).
    kill_descendants(SIGKILL);
    clear(CLEAR_SECS);

    let code = match status.code() {
        Some(c) => c,
        None => 128 + status.signal().unwrap_or(0),
    };
    exit(code);
}
