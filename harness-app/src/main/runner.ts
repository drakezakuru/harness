// Spawns the installed CLI as an argv ARRAY (never a shell string), with a timeout and bounded output.
// Every frame on stdout is parsed as JSON for JSON/stream operations; plain text operations return raw text.
import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { contract, type BuiltCommand } from "../shared/contract";
import { bridgeError, categoryOfExit, type BridgeError, type CliFrame, type InvokeResult, type StreamState } from "../shared/ipc";

const MAX_BYTES = 8 * 1024 * 1024;
const MAX_LINES = 20_000;

export interface RunLimits {
  timeoutMs: number;
  cwd?: string;
  env?: NodeJS.ProcessEnv;
  onFrame?: (frame: CliFrame) => void;
  onState?: (state: StreamState, attempt: number) => void;
}

interface RawRun {
  code: number | null;
  frames: CliFrame[];
  text: string;
  stderrTail: string;
  timedOut: boolean;
}

function tail(text: string, max = 4096): string {
  return text.length > max ? text.slice(-max) : text;
}

/** One bounded child run. `shell` is never used; the only executable is the configured CLI path. */
export function runCli(executable: string, built: BuiltCommand, limits: RunLimits): Promise<RawRun> {
  return new Promise((resolve) => {
    let child: ChildProcessWithoutNullStreams;
    try {
      child = spawn(executable, built.argv, {
        shell: false,
        windowsHide: true,
        cwd: limits.cwd,
        env: { ...process.env, ...limits.env, HARNESS_JSON: "1" },
        stdio: ["pipe", "pipe", "pipe"],
      });
    } catch (err) {
      resolve({ code: null, frames: [], text: "", stderrTail: String(err), timedOut: false });
      return;
    }
    let stdout = "";
    let stderr = "";
    let bytes = 0;
    let lines = 0;
    let exceeded = false;
    let settled = false;
    const timer = setTimeout(() => {
      child.kill("SIGTERM");
      const kill = setTimeout(() => child.kill("SIGKILL"), 1000);
      kill.unref();
    }, Math.max(1, limits.timeoutMs));

    const finish = (code: number | null, timedOut: boolean) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      const frames: CliFrame[] = [];
      if (!exceeded && built.stdin === undefined) {
        for (const line of stdout.split("\n")) {
          if (!line.trim()) continue;
          try {
            frames.push(JSON.parse(line) as CliFrame);
          } catch {
            frames.length = 0;
            break;
          }
        }
      }
      resolve({ code, frames, text: exceeded ? tail(stdout) : stdout, stderrTail: tail(stderr), timedOut });
    };

    child.stdout.on("data", (chunk: Buffer) => {
      bytes += chunk.length;
      if (bytes > MAX_BYTES || ++lines > MAX_LINES) {
        exceeded = true;
        child.kill("SIGTERM");
        return;
      }
      stdout += chunk.toString("utf8");
      if (limits.onFrame) {
        for (const line of chunk.toString("utf8").split("\n")) {
          if (!line.trim()) continue;
          try {
            limits.onFrame(JSON.parse(line) as CliFrame);
          } catch {
            // partial chunk — the full-line parse in finish() is authoritative
          }
        }
      }
    });
    child.stderr.on("data", (chunk: Buffer) => { stderr += chunk.toString("utf8"); });
    child.on("error", (err) => { void err; finish(null, false); });
    child.on("close", (code, signal) => finish(code, signal === "SIGTERM" || signal === "SIGKILL"));
    if (built.stdin !== undefined) {
      child.stdin.end(built.stdin);
    } else {
      child.stdin.end();
    }
  });
}

/** Read-only operations may retry a transient `unavailable` (exit 4) with bounded exponential backoff. */
const RETRYABLE = new Set(["doctor", "task.list", "task.status", "task.tree", "sync.preview", "sync.diff", "server.status"]);

function asResult(op: string, run: RawRun, error?: BridgeError): InvokeResult {
  return {
    ok: !error && run.code === 0,
    op,
    exitCode: run.code,
    frames: run.frames,
    text: run.text,
    stderrTail: run.stderrTail,
    ...(error ? { error } : {}),
  };
}

export async function invokeCli(executable: string, op: string, built: BuiltCommand, limits: RunLimits): Promise<InvokeResult> {
  const attempts = RETRYABLE.has(op) ? 3 : 1;
  let last: RawRun = { code: null, frames: [], text: "", stderrTail: "", timedOut: false };
  for (let attempt = 1; attempt <= attempts; attempt++) {
    limits.onState?.(attempt === 1 ? "running" : "reconnecting", attempt);
    last = await runCli(executable, built, limits);
    if (last.code === 0 || last.code === 2 || last.code === 3 || last.code === 5 || !RETRYABLE.has(op)) break;
    if (attempt < attempts) await new Promise((r) => setTimeout(r, 100 * 2 ** (attempt - 1)));
  }
  if (last.timedOut) {
    return asResult(op, last, bridgeError("timeout", "deadline_exceeded", "CLI exceeded its deadline", last.code));
  }
  if (last.code === null) {
    return asResult(op, last, bridgeError("spawn_failed", "spawn_failed", "CLI could not be started", null));
  }
  if (last.code !== 0) {
    return asResult(op, last, bridgeError(categoryOfExit(last.code), `exit_${last.code}`, "CLI refused the operation", last.code));
  }
  return asResult(op, last);
}

export function declaredTimeout(op: string, fallback = 120_000): number {
  return contract.operations[op]?.timeoutMs || fallback;
}
