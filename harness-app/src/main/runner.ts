// Process runner: explicit allowlist env (never inherits process.env), POSIX process-group isolation,
// bounded stdio, kill(-pgid) on stop/timeout, and secret redaction. No raw stderr leaks to renderer.
import { spawn, type ChildProcess } from "node:child_process";
import { contract, type OperationName } from "../shared/contract";
import { categoryOfExit, bridgeError, type BridgeError, type CliFrame, type InvokeResult, type StreamState } from "../shared/ipc";
import { redactText, redactValue } from "./redact";

const MAX_BYTES = 8 * 1024 * 1024;
const MAX_LINES = 5000;
const KILL_GRACE_MS = 2000;

export const ALLOWED_PARENT_ENV_KEYS = [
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
] as const;

/** Build child environment from an explicit safe allowlist + caller extras; never spreads full `process.env`. */
export function buildChildEnv(extra?: Record<string, string | undefined>): Record<string, string> {
  const out: Record<string, string> = { HARNESS_JSON: "1" };
  for (const key of ALLOWED_PARENT_ENV_KEYS) {
    const val = process.env[key];
    if (typeof val === "string" && val.length > 0) {
      out[key] = val;
    }
  }
  if (extra) {
    for (const [key, val] of Object.entries(extra)) {
      if (typeof val === "string") {
        out[key] = val;
      }
    }
  }
  return out;
}

export interface ProcessHandle {
  stop(graceMs?: number): Promise<void>;
}

const childClosures = new WeakMap<ChildProcess, { closed: boolean; done: Promise<void> }>();
const childTerminations = new WeakMap<ChildProcess, Promise<void>>();

/** Register immediately after spawning. `exit` alone does not mean stdio and its descendants are closed. */
export function childClose(child: ChildProcess): Promise<void> {
  let closure = childClosures.get(child);
  if (!closure) {
    const setup = { closed: false, done: Promise.resolve() };
    setup.done = new Promise((resolve) => child.once("close", () => { setup.closed = true; resolve(); }));
    childClosures.set(child, setup);
    closure = setup;
  }
  return closure.done;
}

export function killChildGroup(child: ChildProcess, graceMs = KILL_GRACE_MS): Promise<void> {
  const done = childClose(child);
  if (childClosures.get(child)?.closed || !child.pid) return done;
  const existing = childTerminations.get(child);
  if (existing) return existing;
  const signalGroup = (signal: NodeJS.Signals) => {
    if (childClosures.get(child)?.closed) return;
    try {
      if (process.platform !== "win32" && child.pid) {
        // A detached descendant may still hold the pipes after the group leader exits.
        process.kill(-child.pid, signal);
        return;
      }
    } catch {
      // If there is no process group, only try the original, still-running child.
    }
    if (child.exitCode === null && child.signalCode === null) {
      try { child.kill(signal); } catch { /* already gone */ }
    }
  };
  const timer = setTimeout(() => signalGroup("SIGKILL"), Math.max(50, graceMs));
  const termination = done.finally(() => clearTimeout(timer));
  childTerminations.set(child, termination);
  signalGroup("SIGTERM");
  return termination;
}

export interface RunLimits {
  timeoutMs: number;
  cwd?: string;
  env?: Record<string, string | undefined>;
  signal?: AbortSignal;
  onFrame?: (frame: CliFrame) => void;
  onState?: (state: StreamState, attempt: number) => void;
  onSpawn?: (handle: ProcessHandle) => void;
}

interface RawRun {
  code: number | null;
  frames: CliFrame[];
  text: string;
  timedOut: boolean;
  cancelled: boolean;
}

export function runCli(
  cli: string,
  built: { argv: string[]; stdin?: string },
  limits: RunLimits,
  onParseError?: (msg: string) => void,
): Promise<RawRun> {
  return new Promise((resolve) => {
    const secretLiterals = limits.env ? [limits.env["HARNESS_OWNER_PASSWORD"]] : [];
    const child = spawn(cli, built.argv, {
      cwd: limits.cwd,
      env: buildChildEnv(limits.env),
      shell: false,
      windowsHide: true,
      detached: process.platform !== "win32",
      stdio: ["pipe", "pipe", "pipe"],
    });

    void childClose(child);
    let stdout = "";
    let buf = "";
    let bytes = 0;
    let lines = 0;
    let exceeded = false;
    let timedOut = false;
    let cancelled = false;
    let settled = false;
    const frames: CliFrame[] = [];

    const finish = (code: number | null) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      limits.signal?.removeEventListener("abort", onAbort);
      resolve({
        code,
        frames: redactValue(frames, secretLiterals),
        text: redactText(exceeded ? stdout.slice(-4096) : stdout, secretLiterals),
        timedOut,
        cancelled,
      });
    };

    const handle: ProcessHandle = {
      stop: async (graceMs = KILL_GRACE_MS) => {
        cancelled = true;
        await killChildGroup(child, graceMs);
      },
    };
    limits.onSpawn?.(handle);

    const onAbort = () => {
      cancelled = true;
      void killChildGroup(child, KILL_GRACE_MS);
    };
    if (limits.signal) {
      if (limits.signal.aborted) {
        onAbort();
      } else {
        limits.signal.addEventListener("abort", onAbort, { once: true });
      }
    }

    const timer =
      limits.timeoutMs > 0
        ? setTimeout(() => {
            timedOut = true;
            void killChildGroup(child, KILL_GRACE_MS);
          }, limits.timeoutMs)
        : undefined;

    child.on("error", () => {
      finish(null);
    });

    child.stdout?.on("data", (chunk: Buffer) => {
      if (cancelled || exceeded) return;
      bytes += chunk.length;
      if (bytes > MAX_BYTES) {
        exceeded = true;
        void killChildGroup(child, 500);
        return;
      }
      const part = chunk.toString("utf8");
      stdout += part;
      buf += part;
      let nl: number;
      while ((nl = buf.indexOf("\n")) !== -1) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        lines += 1;
        if (lines > MAX_LINES) {
          exceeded = true;
          void killChildGroup(child, 500);
          return;
        }
        try {
          const parsed: unknown = JSON.parse(line);
          if (parsed && typeof parsed === "object" && !Array.isArray(parsed) && typeof (parsed as CliFrame).type === "string") {
            const safeFrame = redactValue(parsed as CliFrame, secretLiterals);
            frames.push(safeFrame);
            limits.onFrame?.(safeFrame);
          } else {
            onParseError?.("non-frame JSON line from CLI");
          }
        } catch {
          onParseError?.("malformed JSON line from CLI");
        }
      }
    });

    // Drain stderr without forwarding raw stderr lines to the renderer (B4).
    child.stderr?.resume();

    child.on("close", (code) => {
      finish(code);
    });

    child.stdin?.end(built.stdin ?? "");
  });
}

function classifyFailure(run: RawRun): BridgeError {
  if (run.cancelled) {
    return bridgeError("interrupted", "cancelled_local", "operation was cancelled", run.code);
  }
  if (run.timedOut) {
    return bridgeError("unavailable", "timeout", "CLI operation timed out", run.code);
  }
  const errFrame = [...run.frames].reverse().find((f) => f.type === "error");
  if (errFrame && typeof errFrame.message === "string") {
    const code = typeof errFrame.code === "string" ? errFrame.code : `exit_${run.code ?? 1}`;
    return bridgeError(categoryOfExit(run.code ?? 1), code, errFrame.message, run.code);
  }
  return bridgeError(
    categoryOfExit(run.code ?? 6),
    `exit_${run.code ?? "spawn"}`,
    run.code === null ? "failed to start harness CLI" : "CLI refused the operation",
    run.code,
  );
}

/** One-shot or streaming CLI invocation. Streams reconnect only for idempotent `task.follow` / `task.reopen` unless stopped. */
export async function invokeCli(
  cli: string,
  op: OperationName,
  built: { argv: string[]; stdin?: string },
  limits: RunLimits,
): Promise<InvokeResult> {
  const isStream = contract.operations[op]?.kind === "stream";
  const maxAttempts = isStream ? 3 : 1;
  let last: RawRun = { code: null, frames: [], text: "", timedOut: false, cancelled: false };

  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    if (limits.signal?.aborted) {
      return {
        ok: false,
        op,
        exitCode: null,
        frames: [],
        text: "",
        error: bridgeError("interrupted", "cancelled_local", "operation was cancelled"),
      };
    }
    limits.onState?.(attempt === 1 ? "starting" : "reconnecting", attempt);
    last = await runCli(cli, built, limits);
    if (last.code === 0) {
      return {
        ok: true,
        op,
        exitCode: 0,
        frames: last.frames,
        text: isStream ? "" : contract.operations[op]?.kind === "text" ? last.text : "",
      };
    }
    if (last.cancelled || !isStream || last.code === 2 || last.code === 5 || attempt === maxAttempts) {
      break;
    }
    await new Promise((r) => setTimeout(r, 300 * attempt));
  }

  return {
    ok: false,
    op,
    exitCode: last.code,
    frames: last.frames,
    text: contract.operations[op]?.kind === "text" ? last.text : "",
    error: classifyFailure(last),
  };
}

export function declaredTimeout(op: OperationName, fallback = 120_000): number {
  const val = contract.operations[op]?.timeoutMs;
  return typeof val === "number" ? val : fallback;
}
