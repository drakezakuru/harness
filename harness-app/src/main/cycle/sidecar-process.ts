import { spawn, type ChildProcess } from "node:child_process";
import { randomUUID } from "node:crypto";
import { bridgeError } from "../../shared/ipc";
import { buildChildEnv, childClose, killChildGroup } from "../runner";
import { redactText, redactValue } from "../redact";
import { normalizeAndValidateEvent, SequenceTracker, validateCommandEnvelope } from "./normalizer";
import { encodeProtocolFrame, type CycleState } from "./protocol";

const DEFAULT_CMD_TIMEOUT_MS = 15_000;
const INTERRUPT_GRACE_MS = 2000;
const GRACEFUL_STOP_MS = 10_000;
const STDERR_MAX_LINES = 32;
const STDERR_LINE_MAX_CHARS = 1024;
const OMITTED_STDERR_LINE = "[stderr line omitted]";
const OMITTED_PRIVATE_BLOCK = "[private key block omitted]";

export interface RpcReply {
  v: 1;
  id: string;
  ok: boolean;
  cmd: string;
  result?: Record<string, unknown>;
  error?: { code: string; message: string; retryable?: boolean };
}

export interface SidecarCallbacks {
  onEvent: (envelope: Record<string, unknown>) => void;
  onExit: (code: number | null, signal: NodeJS.Signals | null) => void;
  onProtocolError: (message: string) => void;
}

export interface SidecarLike {
  readonly pid?: number;
  sendCommand(cmd: Record<string, unknown>, opts?: { state?: CycleState; permission?: string; timeoutMs?: number }): Promise<RpcReply>;
  stop(mode: "graceful" | "interrupt", reason?: string): Promise<void>;
  forceKill(graceMs?: number): Promise<void>;
  waitForClose?(): Promise<void>;
  /** Advance the contiguous cursor only after the supervisor validated an authoritative status. */
  recoverSequence?(seq: number): boolean;
  hasSequenceGap?(): boolean;
  /** Main-only input to the private diagnostics artifact; not an IPC payload. */
  getStderrForDiagnostics?(): string[];
}

/**
 * Supervises one long-lived `harness sidecar --json --config <cfg>` duplex JSONL child process (`SID-04`).
 * - POSIX `detached: true` + `kill(-pgid)` for zero orphaned descendants.
 * - Normalizes host alias inputs & enforces `seq` / `event_id` invariants.
 * - Cancels the short `2000ms` interrupt escalation timer on `stop.deferred` (`SECURITY-FIX-DESIGN.md §1.7`).
 */
export class SidecarProcess implements SidecarLike {
  private readonly child: ChildProcess;
  private readonly closePromise: Promise<void>;
  private readonly diagnosticLines: string[] = [];
  private stderrSuppressed = false;
  private stderrLine = "";
  private stderrOverflow = false;
  private insidePrivateBlock = false;
  private readonly pending = new Map<
    string,
    { cmd: string; resolve: (r: RpcReply) => void; reject: (err: unknown) => void; timer: ReturnType<typeof setTimeout> }
  >();
  private readonly seqTracker = new SequenceTracker();
  private resumeCycle?: string;
  private activeCycle?: string;
  private buf = "";
  private closed = false;
  private deferredKillTimer: ReturnType<typeof setTimeout> | null = null;
  private activeStopMode: "graceful" | "interrupt" | null = null;

  constructor(
    cli: string,
    argv: readonly string[],
    cwd: string,
    private readonly callbacks: SidecarCallbacks,
    private readonly redactionLiterals: readonly (string | undefined)[] = [],
  ) {
    this.child = spawn(cli, [...argv], {
      cwd,
      env: buildChildEnv(),
      shell: false,
      windowsHide: true,
      detached: process.platform !== "win32",
      stdio: ["pipe", "pipe", "pipe"],
    });

    this.closePromise = childClose(this.child);
    this.child.stdout?.setEncoding("utf8").on("data", (chunk: string) => this.handleStdout(chunk));
    const shortKey = this.redactionLiterals.some((literal) => literal && literal.length < 4);
    this.child.stderr?.setEncoding("utf8").on("data", (chunk: string) => {
      if (shortKey) this.stderrSuppressed = true;
      else this.handleStderr(chunk);
    });
    this.child.stdin?.on("error", () => {
      // EPIPE can fire both a write callback and a stream error during shutdown.
      this.rejectAll(bridgeError("unavailable", "sidecar_unavailable", "failed to write to sidecar stdin"));
    });

    this.child.on("error", (err) => {
      this.rejectAll(new Error(this.redact(err.message)));
    });

    this.child.on("close", (code, signal) => {
      this.closed = true;
      if (this.stderrOverflow || this.stderrLine) this.finishStderrLine();
      if (this.deferredKillTimer) {
        clearTimeout(this.deferredKillTimer);
        this.deferredKillTimer = null;
      }
      this.rejectAll(bridgeError("unavailable", "sidecar_unavailable", "sidecar process exited"));
      this.callbacks.onExit(code, signal);
    });
  }

  get pid(): number | undefined {
    return this.child.pid;
  }

  waitForClose(): Promise<void> {
    return this.closePromise;
  }

  getStderrForDiagnostics(): string[] {
    // Extremely short literals cannot be reliably masked without destroying the diagnostic text.
    return this.stderrSuppressed ? ["[stderr suppressed for short configured credential]"] : [...this.diagnosticLines];
  }

  private redact(text: string): string {
    return redactText(text, this.redactionLiterals);
  }

  private handleStderr(chunk: string): void {
    let start = 0;
    for (let newline = chunk.indexOf("\n"); newline >= 0; newline = chunk.indexOf("\n", start)) {
      this.appendStderr(chunk, start, newline);
      this.finishStderrLine();
      start = newline + 1;
    }
    this.appendStderr(chunk, start, chunk.length);
  }

  private appendStderr(chunk: string, start: number, end: number): void {
    if (this.stderrOverflow) return;
    const remaining = STDERR_LINE_MAX_CHARS - this.stderrLine.length;
    this.stderrLine += chunk.slice(start, Math.min(end, start + remaining));
    this.stderrOverflow = end - start > remaining;
  }

  private finishStderrLine(): void {
    const raw = this.stderrLine.trim();
    const overflow = this.stderrOverflow;
    this.stderrLine = "";
    this.stderrOverflow = false;
    if (this.insidePrivateBlock) {
      if (/-----END [A-Z0-9 ]*PRIVATE KEY-----/.test(raw)) this.insidePrivateBlock = false;
      return;
    }
    if (/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/.test(raw)) {
      this.insidePrivateBlock = !/-----END [A-Z0-9 ]*PRIVATE KEY-----/.test(raw);
      this.addStderrDiagnostic(OMITTED_PRIVATE_BLOCK);
    } else if (overflow) {
      // Never store a truncated raw prefix: it could contain half of a credential.
      this.addStderrDiagnostic(OMITTED_STDERR_LINE);
    } else if (raw) {
      const line = raw.replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, "").replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "");
      const safe = this.redact(line.replace(/(?:\bauthorization\s*:\s*(?:bearer|basic)\s+|\bbearer\s+|\b(?:SQWIDIX|HARNESS)_API_KEY\s*=\s*)\S+/gi, "[credential omitted]"));
      this.addStderrDiagnostic(safe.length <= STDERR_LINE_MAX_CHARS ? safe : OMITTED_STDERR_LINE);
    }
  }

  private addStderrDiagnostic(line: string): void {
    this.diagnosticLines.push(line);
    if (this.diagnosticLines.length > STDERR_MAX_LINES) this.diagnosticLines.shift();
  }

  private rejectAll(err: unknown): void {
    for (const [id, entry] of this.pending.entries()) {
      clearTimeout(entry.timer);
      this.pending.delete(id);
      entry.reject(err);
    }
  }

  private handleStdout(text: string): void {
    this.buf += text;
    let nl: number;
    while ((nl = this.buf.indexOf("\n")) !== -1) {
      const line = this.buf.slice(0, nl).trim();
      this.buf = this.buf.slice(nl + 1);
      if (!line) continue;
      let parsed: unknown;
      try {
        parsed = JSON.parse(line);
      } catch {
        this.callbacks.onProtocolError("malformed JSONL frame from sidecar");
        continue;
      }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        this.callbacks.onProtocolError("non-object JSONL frame from sidecar");
        continue;
      }
      const obj = redactValue(parsed as Record<string, unknown>, this.redactionLiterals);
      // RPC replies carry `id` + `ok` + `cmd` and no `event`/`seq` (`PROTOCOL.md §3`).
      if (typeof obj["id"] === "string" && typeof obj["ok"] === "boolean" && typeof obj["cmd"] === "string" && !("event" in obj)) {
        const entry = this.pending.get(obj["id"]);
        if (entry && entry.cmd === obj["cmd"]) {
          clearTimeout(entry.timer);
          this.pending.delete(obj["id"]);
          entry.resolve(obj as unknown as RpcReply);
        }
        continue;
      }

      try {
        const normalized = normalizeAndValidateEvent(obj);
        if (normalized["event"] !== "ready" && this.activeCycle !== undefined && normalized["cycle"] !== this.activeCycle) {
          throw new Error("sidecar event belongs to another cycle");
        }
        const ordered = this.seqTracker.push(normalized, { resume: this.resumeCycle === normalized["cycle"] });
        for (const event of ordered) this.deliverEvent(event);
        if (this.seqTracker.hasGap) this.callbacks.onProtocolError(`unexpected seq gap after ${this.seqTracker.currentSeq}`);
      } catch (err) {
        this.callbacks.onProtocolError(this.redact(err instanceof Error ? err.message : String(err)));
      }
    }
  }

  private deliverEvent(event: Record<string, unknown>): void {
    if (event["event"] === "stop.deferred" && this.activeStopMode === "interrupt" && this.deferredKillTimer) {
      clearTimeout(this.deferredKillTimer);
      this.deferredKillTimer = setTimeout(() => { void this.forceKill(500); }, GRACEFUL_STOP_MS);
    }
    this.callbacks.onEvent(event);
  }

  hasSequenceGap(): boolean { return this.seqTracker.hasGap; }

  recoverSequence(seq: number): boolean {
    for (const event of this.seqTracker.recover(seq)) this.deliverEvent(event);
    return this.seqTracker.hasGap;
  }

  async sendCommand(
    rawCmd: Record<string, unknown>,
    opts?: { state?: CycleState; permission?: string; timeoutMs?: number },
  ): Promise<RpcReply> {
    if (this.closed || !this.child.stdin?.writable) {
      throw bridgeError("unavailable", "sidecar_unavailable", "sidecar is not running");
    }
    const cmdObj = { v: 1, id: rawCmd["id"] ?? randomUUID(), ...rawCmd };
    const validated = validateCommandEnvelope(cmdObj, opts);
    const id = String(validated["id"]);
    const cmdName = String(validated["cmd"]);
    if (cmdName === "start") {
      const cycle = validated["cycle"];
      this.activeCycle = typeof cycle === "string" ? cycle : undefined;
      this.resumeCycle = validated["resume"] === true && typeof cycle === "string" ? cycle : undefined;
    }
    const line = encodeProtocolFrame(validated) + "\n";

    return new Promise((resolve, reject) => {
      const timeoutMs = opts?.timeoutMs ?? DEFAULT_CMD_TIMEOUT_MS;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(bridgeError("unavailable", "sidecar_unavailable", `sidecar command ${cmdName} timed out`));
      }, timeoutMs);

      this.pending.set(id, { cmd: cmdName, resolve, reject, timer });
      this.child.stdin?.write(line, "utf8", (writeErr) => {
        if (writeErr) {
          clearTimeout(timer);
          this.pending.delete(id);
          reject(bridgeError("unavailable", "sidecar_unavailable", "failed to write to sidecar stdin"));
        }
      });
    });
  }

  async stop(mode: "graceful" | "interrupt", reason = "user"): Promise<void> {
    if (this.closed) return;
    this.activeStopMode = mode;
    const graceBudget = mode === "interrupt" ? INTERRUPT_GRACE_MS : GRACEFUL_STOP_MS;
    if (this.deferredKillTimer) clearTimeout(this.deferredKillTimer);
    this.deferredKillTimer = setTimeout(() => {
      void this.forceKill(500);
    }, graceBudget);

    try {
      const reply = await this.sendCommand({ cmd: "stop", mode, target: "cycle", reason }, { timeoutMs: 3000 });
      if (!reply.ok) throw bridgeError("conflict", "stop_rejected", "sidecar rejected stop");
    } catch {
      // If stdin stop fails or times out, fall through to force kill.
      await this.forceKill(500);
    }
  }

  async forceKill(graceMs = 1500): Promise<void> {
    if (this.deferredKillTimer) {
      clearTimeout(this.deferredKillTimer);
      this.deferredKillTimer = null;
    }
    await killChildGroup(this.child, graceMs);
  }
}
