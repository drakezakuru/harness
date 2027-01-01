import { randomUUID } from "node:crypto";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { buildCommand, isPlainObject, safeRelPath, type OperationName } from "../../shared/contract";
import { bridgeError, type BridgeEvent, type InvokeResult } from "../../shared/ipc";
import { folderTokenFor } from "../guard";
import { redactText, redactValue } from "../redact";
import { PermissionBroker, type PermissionRisk } from "../permissions/broker";
import {
  limitsForBudget,
  normalizeLaunchParams,
  engineApprovalForLaunch,
  permissionForLaunch,
  type ApprovalMode,
  type CycleBudget,
  type CyclePhase,
} from "../../shared/cycle-launch";

/** Chat-first launches have no role/network form fields (contract 4): the root role and a closed network. */
const LAUNCH_ROLE = "lead";
const LAUNCH_NETWORK = "denied";
import { GrantLedger } from "./grants";
import { CYCLE_STATES, reduceCycleState, TERMINAL_CYCLE_STATES, type CycleState } from "./protocol";
import { ClosedCycles } from "./registry";
import { declaredTimeout, invokeCli } from "../runner";
import { SidecarProcess, type SidecarCallbacks, type SidecarLike } from "./sidecar-process";

const MAX_SUBSCRIBER_QUEUE = 64;
const EVENT_RING_LIMIT = 500;
const ROLLBACK_PREVIEW_TTL_MS = 300_000;
const MAX_ROLLBACK_PREVIEWS = 128;

type CycleArtifact = { folderId: string; folderPath: string; cycle: string };
type RollbackTarget = CycleArtifact & { targetWriteSeq: number };
type RollbackRequest = RollbackTarget & {
  previewToken: string;
  resolutions?: Record<string, "keep_current" | "revert_agent">;
};
type RollbackPreview = {
  id: string;
  cliToken: string;
  expiresAt: number;
  paths: Set<string>;
  conflictHashes: Map<string, string | null>;
};

export type SidecarFactory = (
  cli: string,
  argv: readonly string[],
  cwd: string,
  callbacks: SidecarCallbacks,
) => SidecarLike;

interface CycleSession {
  cycle: string;
  /** Host attempt identity: independent of the resumable engine session. */
  generation: string;
  requiresGeneration: boolean;
  folderId: string;
  folderPath: string;
  folderToken: string;
  goal: string;
  permission: string;
  approval: ApprovalMode;
  phase: CyclePhase;
  budget: CycleBudget;
  model?: string;
  state: CycleState;
  partial: boolean;
  step: number;
  lastSeq: number;
  startedAt: string;
  sidecar: SidecarLike;
  events: Array<Record<string, unknown>>;
  pendingQuestions: Array<Record<string, unknown>>;
  lastCheckpoint?: Record<string, unknown>;
  session?: string;
  pendingPlan?: Record<string, unknown>;
  findings?: Record<string, unknown>;
  network: string;
  role: string;
  closed: boolean;
  summary?: string;
  limitations?: unknown;
  result?: Record<string, unknown>;
  recovering?: Promise<void>;
  snapshotSeq?: number;
  needsSnapshot?: boolean;
}

interface SubscriberQueue {
  streamId: string;
  cycle: string;
  queue: Array<Record<string, unknown>>;
  draining: boolean;
  closed: boolean;
  onItem: (envelope: Record<string, unknown>) => void;
  onClose: (terminal: Record<string, unknown>) => void;
  terminal?: Record<string, unknown>;
}

/**
 * Host supervisor owning live sidecar processes (`one active cycle per folder`),
 * `cycle.follow` subscriber backpressure (dropping ONLY `heartbeat`), `cycle.status`,
 * `cycle.stopAll`, rollback/diff, diagnostics bundle, commands preview, roles save, and MCP checks.
 */
export class CycleSupervisor {
  private readonly cycles = new Map<string, CycleSession>();
  private readonly folderActiveCycle = new Map<string, string>();
  private readonly subscribers = new Map<string, SubscriberQueue>();
  private readonly history: ClosedCycles;
  private readonly rollbackPreviews = new Map<string, RollbackPreview>();
  private readonly mutations = new Set<string>();
  private readonly resumingFolders = new Set<string>();
  private readonly lifetime = new AbortController();
  private readonly hostRuns = new Set<Promise<InvokeResult>>();
  readonly permissions: PermissionBroker;
  private readonly sidecarFactory: SidecarFactory;

  constructor(
    private readonly opts: {
      cli: string;
      sessionDir: string;
      configForFolder: (folderId: string, folderPath: string, model?: string) => string;
      emit?: (event: BridgeEvent) => void;
      onIdle?: () => void;
      grants: GrantLedger;
      sidecarFactory?: SidecarFactory;
    },
  ) {
    this.history = new ClosedCycles(opts.sessionDir);
    this.permissions = new PermissionBroker(join(opts.sessionDir, "project-permissions.json"));
    this.sidecarFactory =
      opts.sidecarFactory ??
      ((cli, argv, cwd, callbacks) => new SidecarProcess(cli, argv, cwd, callbacks));
  }

  private isTerminal(state: CycleState): boolean {
    return TERMINAL_CYCLE_STATES.has(state);
  }

  hasBackgroundWork(): boolean {
    return [...this.cycles.values()].some(s => !this.isTerminal(s.state)) || this.hostRuns.size > 0 || this.mutations.size > 0 || this.resumingFolders.size > 0;
  }

  private snapshotFor(s: CycleSession, includeHistory = false): Record<string, unknown> {
    return {
      ...(includeHistory ? { recent_events: s.events, history_truncated: Number(s.events[0]?.["seq"] ?? 1) > 1 } : {}),
      cycle: s.cycle,
      generation: s.generation,
      folderId: s.folderId,
      folderToken: s.folderToken,
      state: s.state,
      partial: s.partial,
      step: s.step,
      last_seq: s.lastSeq,
      goal: s.goal,
      permission: s.permission,
      started_at: s.startedAt,
      pending_questions: s.pendingQuestions,
      pending_permission: this.permissions.listPending(s.cycle)[0] ?? null,
      last_checkpoint: s.lastCheckpoint ?? null,
      session: s.session ?? null,
      pending_plan: s.pendingPlan ?? null,
      findings: s.findings ?? null,
      network: s.network,
      role: s.role,
      approval: s.approval,
      phase: s.phase,
      budget: s.budget,
      model: s.model ?? null,
      ...(s.summary ? { summary: s.summary } : {}),
      ...(s.limitations ? { limitations: s.limitations } : {}),
      ...s.result,
      resumable: (s.state === "stopped" || s.state === "crashed") && Boolean(s.session && s.lastCheckpoint),
    };
  }

  private syncRegistry(s: CycleSession): void {
    if (!this.isTerminal(s.state)) return;
    if (this.folderActiveCycle.get(s.folderId) === s.cycle) this.folderActiveCycle.delete(s.folderId);
    this.permissions.clearCycle(s.cycle, "disconnect");
    if (!s.session || !s.lastCheckpoint) return;
    try {
      this.history.save(redactValue({
        ...this.snapshotFor(s),
        cycle: s.cycle, folderId: s.folderId, folderToken: s.folderToken, state: s.state, session: s.session,
        pending_questions: [], pending_permission: null, pending_plan: null,
      }));
    } catch {
      // Storage failure must not swallow the terminal event or leave the window hanging.
    }
  }

  /** Only expendable heartbeat traffic may be dropped under backpressure. */
  private enqueueToSubscriber(sub: SubscriberQueue, envelope?: Record<string, unknown>): void {
    if (sub.closed) return;
    if (envelope) {
      if (sub.queue.length >= MAX_SUBSCRIBER_QUEUE) {
        if (envelope["event"] === "heartbeat") return;
        const heartbeat = sub.queue.findIndex((item) => item["event"] === "heartbeat");
        if (heartbeat >= 0) sub.queue.splice(heartbeat, 1);
      }
      sub.queue.push(envelope);
    }
    if (sub.draining) return;
    sub.draining = true;
    queueMicrotask(() => {
      try {
        while (!sub.closed && sub.queue.length) sub.onItem(sub.queue.shift()!);
        if (!sub.closed && sub.terminal) {
          sub.closed = true;
          this.subscribers.delete(sub.streamId);
          sub.onClose(sub.terminal);
        }
      } finally {
        sub.draining = false;
      }
    });
  }

  private rememberResult(s: CycleSession, row: Record<string, unknown>): void {
    const result = { ...s.result };
    for (const field of ["stop_reason", "effect", "aborted", "aborted_step", "evidence", "not_checked", "models_used"]) {
      if (row[field] !== undefined) result[field] = row[field];
    }
    if (row["event"] === "stopped") result["stop_reason"] = row["reason"];
    s.result = result;
  }

  private handleCycleEvent(cycleId: string, envelope: Record<string, unknown>): void {
    const s = this.cycles.get(cycleId);
    if (!s) return;
    // Stamp only after the callback's attempt identity check; never trust a wire generation.
    envelope = { ...envelope, generation: s.generation };
    const ev = String(envelope["event"]);
    if (typeof envelope["cycle"] === "string" && envelope["cycle"] !== cycleId) return;
    if (typeof envelope["seq"] === "number" && envelope["seq"] <= s.lastSeq) return;
    if (this.isTerminal(s.state) && ev !== "checkpoint") return;
    if (typeof envelope["seq"] === "number") {
      s.lastSeq = Math.max(s.lastSeq, envelope["seq"]);
    }
    if (typeof envelope["step"] === "number") {
      s.step = envelope["step"];
    }
    if (typeof envelope["session"] === "string" && envelope["session"]) s.session = envelope["session"];
    if (ev === "plan.ready") s.pendingPlan = envelope;
    if (ev === "plan.approved") s.pendingPlan = undefined;
    if (ev === "findings") s.findings = envelope;
    if (ev === "question") {
      s.pendingQuestions.push(envelope);
    } else if (ev === "question.answered") {
      const qid = envelope["question_id"];
      s.pendingQuestions = s.pendingQuestions.filter((q) => q["question_id"] !== qid);
    } else if (ev === "checkpoint") {
      s.lastCheckpoint = { step: envelope["step"], ts: envelope["ts"], path: envelope["path"], durable: envelope["durable"] };
    } else if (ev === "permission.request" && typeof envelope["permission_id"] === "string") {
      this.awaitPermission(s, envelope);
    }

    if (ev === "finished" && typeof envelope["summary"] === "string") s.summary = envelope["summary"];
    if (ev === "finished" && envelope["limitations"] !== undefined) s.limitations = envelope["limitations"];
    this.rememberResult(s, envelope);
    const next = reduceCycleState(s.state, envelope);
    s.state = next.state;
    if (next.partial) s.partial = true;
    if (this.isTerminal(s.state)) {
      s.needsSnapshot = false;
      s.pendingQuestions = [];
      s.pendingPlan = undefined;
    }

    s.events.push(envelope);
    if (s.events.length > EVENT_RING_LIMIT) {
      s.events.splice(0, s.events.length - EVENT_RING_LIMIT);
    }

    this.syncRegistry(s);

    this.opts.emit?.({ kind: "cycle", cycle: s.cycle, folderId: s.folderId, envelope });
    for (const sub of this.subscribers.values()) {
      if (sub.cycle === s.cycle) {
        if (this.isTerminal(s.state)) sub.terminal = envelope;
        this.enqueueToSubscriber(sub, envelope);
      }
    }
    this.closeFinishedExecutor(s);
  }

  private closeFinishedExecutor(s: CycleSession): void {
    const findings = s.findings?.["findings"];
    if (this.isTerminal(s.state) && !s.closed && (!Array.isArray(findings) || findings.length === 0)) {
      void this.closeSidecar(s, 7000).catch(() => {
        this.opts.emit?.({ kind: "protocol", streamId: s.cycle, op: "cycle.start", message: "Finished executor cleanup unavailable." });
      });
    }
  }

  private awaitPermission(s: CycleSession, envelope: Record<string, unknown>, requireFreshAnswer = false): void {
    const id = envelope["permission_id"];
    if (typeof id !== "string" || this.permissions.listPending(s.cycle).some(item => item.permission_id === id)) return;
    const risk = (envelope["risk"] === "low" || envelope["risk"] === "high" ? envelope["risk"] : "medium") as PermissionRisk;
    void this.permissions.awaitDecision({
      permissionId: id, cycle: s.cycle, folderId: s.folderId, folderToken: s.folderToken,
      action: String(envelope["action"] ?? "tool"), reason: String(envelope["reason"] ?? ""), risk,
      files: Array.isArray(envelope["files"]) ? (envelope["files"] as string[]) : [], requireFreshAnswer,
      expiresAt: typeof envelope["expires_at"] === "string" && Number.isFinite(Date.parse(envelope["expires_at"]))
        ? Date.parse(envelope["expires_at"]) : undefined,
    }).then(async res => {
      // Recovery is observation, never approval. Only a current owner's explicit answer may be sent.
      if (res.by !== "owner" || this.cycles.get(s.cycle) !== s || this.isTerminal(s.state)) return;
      try {
        await s.sidecar.sendCommand({ cmd: "permission", permission_id: id, decision: res.decision,
          ...(res.note ? { note: res.note } : {}) });
      } catch {
        // Sidecar may already have terminated.
      }
    }).catch(() => {
      if (this.cycles.get(s.cycle) === s) this.opts.emit?.({ kind: "protocol", streamId: s.cycle,
        op: "cycle.start", message: "Permission recovery unavailable." });
    });
  }

  private refreshSnapshot(s: CycleSession): Promise<void> {
    if (s.recovering) return s.recovering;
    if (s.closed || this.cycles.get(s.cycle) !== s) return Promise.resolve();
    s.needsSnapshot = true;
    s.recovering = Promise.resolve().then(async () => {
      const reply = await s.sidecar.sendCommand({ cmd: "status" });
      if (this.cycles.get(s.cycle) !== s || s.closed) return;
      const row = reply.result;
      const seq = row?.["last_seq"], state = row?.["state"];
      if (!reply.ok || !row || row["cycle"] !== s.cycle || typeof row["session"] !== "string" || !row["session"] ||
          typeof seq !== "number" || !Number.isSafeInteger(seq) || seq < 0 ||
          typeof state !== "string" || !(CYCLE_STATES as readonly string[]).includes(state) ||
          !Array.isArray(row["pending_questions"]) || row["pending_questions"].some(q =>
            !q || typeof q !== "object" || Array.isArray(q) || typeof q.question_id !== "string" || !q.question_id || typeof q.text !== "string") ||
          (row["pending_permission"] != null && (!isPlainObject(row["pending_permission"]) ||
            typeof row["pending_permission"]["permission_id"] !== "string" || !row["pending_permission"]["permission_id"]))) {
        throw new Error("invalid cycle status snapshot");
      }
      if (seq < s.lastSeq || (this.isTerminal(s.state) && !this.isTerminal(state as CycleState))) {
        // A stale read cannot acknowledge a newer gap discovered while it was in flight.
        if (!this.isTerminal(s.state) && s.sidecar.hasSequenceGap?.()) throw new Error("newer event tail still has a gap");
        s.needsSnapshot = false;
        return;
      }
      s.state = state as CycleState;
      s.needsSnapshot = false;
      s.lastSeq = seq;
      s.snapshotSeq = seq;
      s.session = row["session"];
      if (typeof row["step"] === "number" && Number.isSafeInteger(row["step"]) && row["step"] >= 0) s.step = row["step"];
      s.partial = row["partial"] === true;
      const record = (value: unknown): value is Record<string, unknown> => value !== null && typeof value === "object" && !Array.isArray(value);
      const pending = row["pending_permission"];
      this.permissions.retainPending(s.cycle, record(pending) ? String(pending.permission_id) : null);
      if (record(pending) && typeof pending.permission_id === "string") this.awaitPermission(s, pending, true);
      s.pendingQuestions = this.isTerminal(s.state) ? [] : row["pending_questions"].filter(record);
      s.pendingPlan = record(row["pending_plan"]) ? row["pending_plan"] : undefined;
      if (record(row["last_checkpoint"])) s.lastCheckpoint = row["last_checkpoint"];
      if (record(row["findings"])) s.findings = row["findings"];
      if (typeof row["summary"] === "string") s.summary = row["summary"];
      if (row["limitations"] !== undefined) s.limitations = row["limitations"];
      this.rememberResult(s, row);
      this.syncRegistry(s);
      this.opts.emit?.({ kind: "cycleSnapshot", cycle: s.cycle, folderId: s.folderId, snapshot: this.snapshotFor(s) });
      const remainingGap = s.sidecar.recoverSequence?.(seq) === true;
      if (remainingGap && !this.isTerminal(s.state)) throw new Error("event tail still has a gap");
      if (this.isTerminal(s.state)) {
        for (const sub of this.subscribers.values()) if (sub.cycle === s.cycle) {
          sub.terminal = { event: "snapshot", ...this.snapshotFor(s) };
          this.enqueueToSubscriber(sub);
        }
        this.closeFinishedExecutor(s);
      }
    }).catch(() => {
      if (this.cycles.get(s.cycle) !== s) return;
      s.needsSnapshot = !s.closed && !this.isTerminal(s.state);
      if (s.needsSnapshot) this.opts.emit?.({ kind: "protocol", streamId: s.cycle, op: "cycle.start", message: "Cycle status recovery unavailable; retry connection." });
    }).finally(() => { s.recovering = undefined; });
    return s.recovering;
  }

  async recoverStatus(args: { folderId?: string; params: Record<string, unknown> }): Promise<void> {
    const target = args.params["cycle"];
    const rows = [...this.cycles.values()].filter(s => (!args.folderId || s.folderId === args.folderId) &&
      (typeof target !== "string" || s.cycle === target) && s.needsSnapshot);
    await Promise.all(rows.map(s => this.refreshSnapshot(s)));
    if (rows.some(s => s.needsSnapshot)) throw bridgeError("unavailable", "sidecar_unavailable", "Cycle status recovery unavailable");
  }

  grantCycle(args: {
    folderId: string;
    folderPath: string;
    params: Record<string, unknown>;
  }): InvokeResult {
    const token = folderTokenFor(args.folderPath);
    const grant = this.opts.grants.issueCycleGrant({
      folderId: args.folderId,
      folderToken: token,
      launch: normalizeLaunchParams(args.params),
    });
    return {
      ok: true,
      op: "cycle.grant",
      exitCode: 0,
      frames: [{ type: "cycle.grant", ...grant }],
      text: "",
    };
  }

  async startCycle(args: {
    folderId: string;
    folderPath: string;
    params: Record<string, unknown>;
  }): Promise<InvokeResult> {
    const folderToken = folderTokenFor(args.folderPath);
    // Contract 4: the message text is the goal; main derives the sidecar permission from approval + phase.
    const launch = normalizeLaunchParams(args.params);
    const goal = launch.text;
    const permission = permissionForLaunch(launch);
    const role = LAUNCH_ROLE;
    const network = LAUNCH_NETWORK;

    // Consume single-use cycle grant SYNCHRONOUSLY BEFORE any await or spawn (`PLAN.md §bridge-cycle`).
    this.opts.grants.consumeCycleGrantSync({
      folderId: args.folderId,
      folderToken,
      launch,
    });

    if (this.resumingFolders.has(args.folderId)) {
      throw bridgeError("conflict", "cycle_active", "the previous sidecar is still closing");
    }
    const existingId = this.folderActiveCycle.get(args.folderId);
    if (existingId) {
      const existing = this.cycles.get(existingId);
      if (existing && !this.isTerminal(existing.state)) {
        throw bridgeError("conflict", "cycle_active", "another cycle is already active in this folder");
      }
      this.folderActiveCycle.delete(args.folderId);
    }

    const cycleId = typeof args.params["cycle"] === "string" ? args.params["cycle"] : `c-${randomUUID().slice(0, 12)}`;
    const resume = args.params["resume"] === true;
    const previous = this.cycles.get(cycleId);
    const remembered = this.history.list().find((row) => row.cycle === cycleId);
    if ((previous && previous.folderId !== args.folderId) ||
        (remembered && (remembered.folderId !== args.folderId || remembered.folderToken !== folderToken))) {
      throw bridgeError("forbidden", "unknown_folder", "cycle does not belong to the requested folder");
    }
    if (previous && !this.isTerminal(previous.state)) {
      throw bridgeError("conflict", "cycle_active", "cycle is already active");
    }
    if (this.mutations.has(folderToken)) throw bridgeError("conflict", "workspace_busy", "rollback is in progress");
    const resumeSession = previous?.session ?? remembered?.session;
    if (resume && (!resumeSession || !(previous?.lastCheckpoint ?? remembered?.last_checkpoint))) {
      throw bridgeError("conflict", "cycle_not_resumable", "no retained checkpoint for this cycle");
    }
    if (!resume && (previous || remembered)) {
      throw bridgeError("conflict", "cycle_exists", "cycle ID already exists; use resume");
    }
    if (previous && !previous.closed) {
      this.resumingFolders.add(args.folderId);
      try {
        await this.closeSidecar(previous, 7000);
      } finally {
        this.resumingFolders.delete(args.folderId);
      }
      if (this.lifetime.signal.aborted) throw bridgeError("unavailable", "sidecar_unavailable", "desktop is closing");
    }
    const configPath = this.opts.configForFolder(args.folderId, args.folderPath, launch.model);
    const built = buildCommand("cycle.start", args.params, {
      config: configPath,
      workspace: args.folderPath,
    });

    const session: CycleSession = {
      cycle: cycleId,
      generation: randomUUID(),
      requiresGeneration: resume,
      folderId: args.folderId,
      folderPath: args.folderPath,
      folderToken,
      goal,
      permission,
      approval: launch.approval,
      phase: launch.phase,
      budget: launch.budget,
      ...(launch.model ? { model: launch.model } : {}),
      state: "starting",
      partial: false,
      step: 0,
      lastSeq: 0,
      startedAt: new Date().toISOString(),
      sidecar: undefined as unknown as SidecarLike,
      events: [],
      pendingQuestions: [],
      network,
      role,
      closed: false,
      ...(resumeSession ? { session: resumeSession } : {}),
    };

    const sidecar = this.sidecarFactory(this.opts.cli, built.argv, args.folderPath, {
      onEvent: (env) => {
        if (this.cycles.get(cycleId) === session) this.handleCycleEvent(cycleId, env);
      },
      onExit: (code) => {
        const cur = this.cycles.get(cycleId);
        if (cur !== session) return;
        cur.closed = true;
        cur.needsSnapshot = false;
        if (!this.isTerminal(cur.state)) {
          this.handleCycleEvent(cycleId, {
            v: 1,
            event: "stopped",
            event_id: `ev-exit-${randomUUID().slice(0, 8)}`,
            seq: cur.lastSeq + 1,
            cycle: cur.cycle,
            session: null,
            ts: new Date().toISOString(),
            agent: "root",
            partial: true,
            aborted: false,
            effect: "unknown",
            reason: code === 0 ? "shutdown" : "crash",
            last_checkpoint: cur.lastCheckpoint ?? null,
          });
        }
      },
      onProtocolError: (message) => {
        if (this.cycles.get(cycleId) !== session) return;
        this.opts.emit?.({ kind: "protocol", streamId: cycleId, op: "cycle.start", message: redactText(message) });
        if (/unexpected seq|pending event buffer/.test(message)) this.refreshSnapshot(session);
      },
    });
    session.sidecar = sidecar;
    this.cycles.delete(cycleId);
    this.cycles.set(cycleId, session);
    this.folderActiveCycle.set(args.folderId, cycleId);
    this.syncRegistry(session);

    const limits = limitsForBudget(launch.budget);
    const startCmd: Record<string, unknown> = {
      cmd: "start",
      cycle: cycleId,
      session: resume ? resumeSession : null,
      resume,
      workspace: args.folderPath,
      folder_token: folderToken,
      goal,
      role,
      permission,
      engine_approval: engineApprovalForLaunch(launch),
      network,
      // A20: the budget is time/steps in `limits`; the deadline stays open until stop.
      deadline: { kind: "until_stop" },
      mode: launch.phase,
      plan_before_edit: false,
      ...(limits ? { limits } : {}),
    };

    try {
      const reply = await sidecar.sendCommand(startCmd, { permission });
      if (!reply.ok) {
        await sidecar.forceKill(500);
        session.state = "error";
        session.partial = true;
        this.syncRegistry(session);
        throw bridgeError(
          "protocol",
          reply.error?.code ?? "sidecar_protocol",
          reply.error?.message ?? "sidecar rejected start",
        );
      }
      if (session.state === "starting") session.state = "running";
      if (!session.session && typeof reply.result?.["session"] === "string") session.session = reply.result["session"];
      this.syncRegistry(session);
      return {
        ok: true,
        op: "cycle.start",
        exitCode: 0,
        frames: [{ type: "cycle.start", cycle: cycleId, generation: session.generation, session: reply.result?.["session"] ?? null, folderToken }],
        text: "",
      };
    } catch (err) {
      await sidecar.forceKill(500);
      session.state = "error";
      session.partial = true;
      this.syncRegistry(session);
      throw err;
    }
  }

  private requireCycleForFolder(cycleId: string, folderId: string): CycleSession {
    const s = this.cycles.get(cycleId);
    if (!s) throw bridgeError("invalid_request", "cycle_not_found", `cycle ${cycleId} not found`);
    if (s.folderId !== folderId) {
      throw bridgeError("forbidden", "unknown_folder", "cycle does not belong to the requested folder");
    }
    return s;
  }

  async forwardCommand(args: {
    op: OperationName;
    folderId: string;
    params: Record<string, unknown>;
  }): Promise<InvokeResult> {
    const cycleId = String(args.params["cycle"]);
    const s = this.requireCycleForFolder(cycleId, args.folderId);
    if (args.op === "cycle.stop") {
      const expected = args.params["expectedGeneration"];
      // Old clients may stop a first launch, but can never select a replacement after resume.
      if ((expected === undefined && s.requiresGeneration) || (expected !== undefined && expected !== s.generation)) {
        throw bridgeError("conflict", "stale_generation", "stop does not belong to the current cycle attempt");
      }
    }
    if (this.isTerminal(s.state) && !(args.op === "cycle.findingsTriage" && args.params["triageAction"] !== "fix" && !s.closed)) {
      throw bridgeError("conflict", "cycle_terminal", `cycle ${cycleId} is already in terminal state ${s.state}`);
    }

    let cmd: Record<string, unknown>;
    if (args.op === "cycle.btw") {
      cmd = { cmd: "btw", text: args.params["text"] };
    } else if (args.op === "cycle.steer") {
      cmd = {
        cmd: "steer",
        request_id: args.params["requestId"],
        kind: args.params["steerKind"],
        text: args.params["text"],
      };
    } else if (args.op === "cycle.stop") {
      await s.sidecar.stop(
        (args.params["stopMode"] as "graceful" | "interrupt") ?? "graceful",
        typeof args.params["reason"] === "string" ? args.params["reason"] : "user",
      );
      return {
        ok: true,
        op: args.op,
        exitCode: 0,
        frames: [{ type: "cycle.stop", cycle: cycleId, status: "stopping" }],
        text: "",
      };
    } else if (args.op === "cycle.answer") {
      cmd = {
        cmd: "answer",
        question_id: args.params["questionId"],
        ...(args.params["optionId"] !== undefined ? { option_id: args.params["optionId"] } : {}),
        ...(args.params["text"] !== undefined ? { text: args.params["text"] } : {}),
      };
    } else if (args.op === "cycle.permission") {
      const resolved = this.permissions.resolveDecision({
        permissionId: String(args.params["permissionId"]),
        cycle: cycleId,
        decision: args.params["decision"] as "allow_once" | "allow_session" | "allow_project" | "deny",
        note: typeof args.params["note"] === "string" ? args.params["note"] : undefined,
      });
      return {
        ok: true,
        op: args.op,
        exitCode: 0,
        frames: [{ type: "permission.resolved", permission_id: args.params["permissionId"], ...resolved }],
        text: "",
      };
    } else if (args.op === "cycle.planApprove") {
      cmd = {
        cmd: "plan.approve",
        plan_id: args.params["planId"],
        decision: args.params["planDecision"],
        ...(args.params["note"] !== undefined ? { note: args.params["note"] } : {}),
      };
    } else if (args.op === "cycle.limitsUpdate") {
      cmd = {
        cmd: "limits.update",
        limits: JSON.parse(String(args.params["limitsJson"])) as Record<string, unknown>,
      };
    } else if (args.op === "cycle.findingsTriage") {
      cmd = {
        cmd: "findings.triage",
        finding_id: args.params["findingId"],
        action: args.params["triageAction"],
        ...(args.params["safeRelPath"] !== undefined ? { safe_rel_path: args.params["safeRelPath"] } : {}),
        ...(args.params["note"] !== undefined ? { note: args.params["note"] } : {}),
        ...(args.params["reason"] !== undefined ? { reason: args.params["reason"] } : {}),
      };
    } else {
      throw bridgeError("invalid_request", "unknown_operation", `unsupported cycle command ${args.op}`);
    }

    const reply = await s.sidecar.sendCommand(cmd, { state: s.state, permission: s.permission, ...(args.op === "cycle.btw" ? { timeoutMs: 30000 } : {}) });
    if (!reply.ok) {
      throw bridgeError(
        "conflict",
        reply.error?.code ?? "sidecar_protocol",
        reply.error?.message ?? "sidecar rejected command",
      );
    }
    return {
      ok: true,
      op: args.op,
      exitCode: 0,
      frames: [{ type: args.op, ...(reply.result ?? {}) }],
      text: "",
    };
  }

  status(args: {
    folderId?: string;
    folderPath?: string;
    folders?: ReadonlyArray<{ id: string; path: string }>;
    params: Record<string, unknown>;
  }): InvokeResult {
    const allowed = new Map((args.folders ?? []).map((folder) => [folder.id, folderTokenFor(folder.path)]));
    if (args.folderId && args.folderPath) allowed.set(args.folderId, folderTokenFor(args.folderPath));
    const retained = this.history.list().filter((row) => allowed.get(row.folderId) === row.folderToken);
    const target = typeof args.params["cycle"] === "string" ? args.params["cycle"] : undefined;
    if (target) {
      const live = this.cycles.get(target);
      const row = live ? this.snapshotFor(live, true) : retained.find((item) => item.cycle === target);
      if (!row) throw bridgeError("invalid_request", "cycle_not_found", "cycle not found");
      if (args.folderId && row["folderId"] !== args.folderId) {
        throw bridgeError("forbidden", "unknown_folder", "cycle does not belong to folder");
      }
      return { ok: true, op: "cycle.status", exitCode: 0, frames: [{ type: "cycle.status", ...row }], text: "" };
    }
    const rows = [...this.cycles.values()]
      .filter((s) => !args.folderId || s.folderId === args.folderId)
      .reverse()
      .map((s) => this.snapshotFor(s, true));
    const ids = new Set(rows.map((row) => row["cycle"]));
    rows.push(...retained.filter((row) => !ids.has(row.cycle) && (!args.folderId || row.folderId === args.folderId)));
    return { ok: true, op: "cycle.status", exitCode: 0, frames: [{ type: "cycle.status", cycles: rows }], text: "" };
  }

  subscribeFollow(args: {
    streamId: string;
    folderId: string;
    cycle: string;
    afterSeq?: number;
    emitEvents?: boolean;
    onTerminal?: (envelope: Record<string, unknown>) => void;
  }): () => void {
    const s = this.requireCycleForFolder(args.cycle, args.folderId);
    const sub: SubscriberQueue = {
      streamId: args.streamId,
      cycle: args.cycle,
      queue: [],
      draining: false,
      closed: false,
      onItem: (envelope) => {
        if (args.emitEvents !== false) this.opts.emit?.({ kind: "cycle", cycle: s.cycle, folderId: s.folderId, envelope });
      },
      onClose: args.onTerminal ?? (() => {
        this.opts.emit?.({
          kind: "state",
          streamId: args.streamId,
          op: "cycle.follow",
          state: "ended",
          attempt: 1,
          exitCode: 0,
        });
      }),
    };
    this.subscribers.set(args.streamId, sub);

    const afterSeq = args.afterSeq ?? 0;
    const firstSeq = s.events[0]?.["seq"];
    if ((typeof firstSeq === "number" && afterSeq < firstSeq - 1) ||
        (s.snapshotSeq !== undefined && afterSeq < s.snapshotSeq)) {
      this.opts.emit?.({ kind: "cycleSnapshot", cycle: s.cycle, folderId: s.folderId, snapshot: this.snapshotFor(s) });
    }
    for (const ev of s.events) {
      const seq = typeof ev["seq"] === "number" ? ev["seq"] : 0;
      if (seq > afterSeq) {
        this.enqueueToSubscriber(sub, ev);
      }
    }

    if (this.isTerminal(s.state)) {
      sub.terminal = s.events.at(-1) ?? { event: "error", fatal: true, code: "cycle_terminal" };
      this.enqueueToSubscriber(sub);
    }

    return () => {
      sub.closed = true;
      sub.queue.length = 0;
      this.subscribers.delete(args.streamId);
    };
  }

  async stopAll(reason = "global_stop"): Promise<InvokeResult> {
    const targets = [...this.cycles.values()].filter((s) => !this.isTerminal(s.state));
    const sidecars = Promise.allSettled(targets.map((s) => s.sidecar.stop("graceful", reason)));
    const shared = await this.invokeHost("cycle.stopAll", ["cycle", "stop-all", "--state-dir", this.opts.sessionDir, "--reason", reason, "--json"], this.opts.sessionDir);
    await sidecars;
    if (!shared.ok && targets.length === 0) return shared;
    const requested = shared.frames.find((f) => f.type === "cycle.stopAll")?.["cycles"];
    const cycles = [...new Set([...targets.map((s) => s.cycle), ...(Array.isArray(requested) ? requested.filter((id) => typeof id === "string") : [])])];
    return { ok: shared.ok, op: "cycle.stopAll", exitCode: shared.exitCode, frames: [{ type: "cycle.stopAll", count: cycles.length, cycles }], text: "", ...(shared.error ? { error: shared.error } : {}) };
  }

  private readonly closing = new WeakMap<CycleSession, Promise<void>>();

  private closeSidecar(s: CycleSession, timeoutMs: number): Promise<void> {
    const existing = this.closing.get(s);
    if (existing) return existing;
    const closed = (async () => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        const graceful = (async () => {
          const reply = await s.sidecar.sendCommand({ cmd: "shutdown" }, { timeoutMs });
          if (!reply.ok) throw new Error("shutdown rejected");
          await s.sidecar.waitForClose?.();
        })();
        await Promise.race([graceful, new Promise<never>((_, reject) => {
          timer = setTimeout(() => reject(new Error("shutdown timed out")), timeoutMs);
        })]);
      } catch {
        await s.sidecar.forceKill(500);
        await s.sidecar.waitForClose?.();
      } finally {
        if (timer) clearTimeout(timer);
      }
    })();
    this.closing.set(s, closed);
    return closed;
  }

  async shutdown(timeoutMs = 7000): Promise<void> {
    this.lifetime.abort();
    const children = [...this.cycles.values()].filter((s) => !s.closed);
    await Promise.allSettled(children.map((s) => this.closeSidecar(s, timeoutMs)));
    await Promise.allSettled([...this.hostRuns]);
  }

  private async invokeHost(op: OperationName, argv: string[], _workspace: string, stdin?: string): Promise<InvokeResult> {
    const run = invokeCli(this.opts.cli, op, { argv, stdin }, {
      cwd: this.opts.sessionDir, signal: this.lifetime.signal, timeoutMs: declaredTimeout(op, 15_000),
    });
    this.hostRuns.add(run);
    try {
      return await run;
    } finally {
      this.hostRuns.delete(run);
      this.opts.onIdle?.();
    }
  }

  private artifactArgs(command: string, args: { folderId: string; folderPath: string; cycle: string }): string[] {
    const live = this.cycles.get(args.cycle);
    const previous = this.history.list().find((row) => row.cycle === args.cycle);
    const folderToken = folderTokenFor(args.folderPath);
    if ((live && (live.folderId !== args.folderId || live.folderToken !== folderToken)) || (previous && (previous.folderId !== args.folderId || previous.folderToken !== folderToken))) {
      throw bridgeError("forbidden", "unknown_folder", "cycle does not belong to folder");
    }
    return ["cycle", command, "--workspace", args.folderPath, "--state-dir", this.opts.sessionDir, "--cycle", args.cycle, "--json"];
  }

  diffCycle(args: { folderId: string; folderPath: string; cycle: string }): Promise<InvokeResult> {
    return this.invokeHost("cycle.diff", this.artifactArgs("diff", args), args.folderPath);
  }

  rewindPoints(args: CycleArtifact): Promise<InvokeResult> {
    return this.invokeHost("cycle.rewindPoints", this.artifactArgs("rewind-points", args), args.folderPath);
  }

  private assertRollbackIdle(folderId: string, folderToken: string): void {
    if (this.folderActiveCycle.has(folderId) || this.resumingFolders.has(folderId) || this.mutations.has(folderToken) ||
        [...this.folderActiveCycle.values()].some(cycle => this.cycles.get(cycle)?.folderToken === folderToken)) {
      throw bridgeError("conflict", "cycle_active", "cannot rewind while a workspace operation is running");
    }
  }

  private rollbackKey(args: RollbackTarget, folderToken: string): string {
    if (!Number.isSafeInteger(args.targetWriteSeq) || args.targetWriteSeq < 0 || args.targetWriteSeq > 2_147_483_647) {
      throw bridgeError("invalid_request", "invalid_param", "targetWriteSeq: an explicit write sequence is required (0 for before cycle)");
    }
    return JSON.stringify([args.folderId, folderToken, args.cycle, args.targetWriteSeq]);
  }

  async rollbackPreview(args: RollbackTarget): Promise<InvokeResult> {
    const argv = [...this.artifactArgs("rollback", args), "--target-write-seq", String(args.targetWriteSeq)];
    const folderToken = folderTokenFor(args.folderPath);
    this.assertRollbackIdle(args.folderId, folderToken);
    const key = this.rollbackKey(args, folderToken);
    // Replace an older same-target preview even if this request fails. Serialize the native read with cycle start/apply.
    this.rollbackPreviews.delete(key);
    this.mutations.add(folderToken);
    try {
      const result = await this.invokeHost("cycle.rollbackPreview", argv, args.folderPath);
      if (!result.ok) return { ...result, frames: result.frames.filter(frame => frame.type === "error") };
      const frame = result.frames.find(f => f.type === "cycle.rollbackPreview");
      if (!frame || frame.cycle !== args.cycle || frame.targetWriteSeq !== args.targetWriteSeq ||
          typeof frame.previewToken !== "string" || !frame.previewToken || !Array.isArray(frame.entries)) {
        throw bridgeError("protocol", "invalid_rollback_preview", "engine did not preview the requested rewind target");
      }
      const paths = new Set<string>();
      const conflictHashes = new Map<string, string | null>();
      for (const entry of frame.entries) {
        if (entry?.status === "ignored") continue;
        if (!entry || !safeRelPath(entry.path) || paths.has(entry.path) || (entry.status !== "safe" && entry.status !== "unsafe")) {
          throw bridgeError("protocol", "invalid_rollback_preview", "engine returned invalid rollback entries");
        }
        paths.add(entry.path);
        if (entry.status === "unsafe" && (entry.current_sha256 === null || typeof entry.current_sha256 === "string")) {
          conflictHashes.set(entry.path, entry.current_sha256);
        }
      }
      const now = Date.now();
      for (const [k, preview] of this.rollbackPreviews) {
        if (preview.expiresAt <= now) this.rollbackPreviews.delete(k);
      }
      if (this.rollbackPreviews.size >= MAX_ROLLBACK_PREVIEWS) this.rollbackPreviews.delete(this.rollbackPreviews.keys().next().value!);
      const id = randomUUID();
      this.rollbackPreviews.set(key, { id, cliToken: frame.previewToken, expiresAt: now + ROLLBACK_PREVIEW_TTL_MS, paths, conflictHashes });
      // Only the native host may use the CLI token. Bind the renderer's confirmation to a per-preview opaque ID.
      return { ...result, frames: [{ ...frame, previewToken: id }] };
    } finally {
      this.mutations.delete(folderToken);
    }
  }

  private checkedRollbackPreview(args: RollbackRequest, folderToken: string): { key: string; preview: RollbackPreview; expected: Record<string, string | null> } {
    this.assertRollbackIdle(args.folderId, folderToken);
    const key = this.rollbackKey(args, folderToken);
    const preview = this.rollbackPreviews.get(key);
    if (!preview || preview.expiresAt <= Date.now() || preview.id !== args.previewToken) {
      throw bridgeError("conflict", "rollback_preview_required", "Preview this rewind target again before applying.");
    }
    const expected: Record<string, string | null> = Object.create(null);
    for (const [path, resolution] of Object.entries(args.resolutions ?? {})) {
      if (!preview.paths.has(path) || (resolution !== "keep_current" && (resolution !== "revert_agent" || !preview.conflictHashes.has(path)))) {
        throw bridgeError("conflict", "rollback_preview_required", "Review the current conflict before applying a resolution.");
      }
      if (resolution === "revert_agent") expected[path] = preview.conflictHashes.get(path)!;
    }
    return { key, preview, expected };
  }

  rollbackConfirmationSummary(args: RollbackRequest): string {
    this.artifactArgs("rollback", args);
    const { preview } = this.checkedRollbackPreview(args, folderTokenFor(args.folderPath));
    const target = args.targetWriteSeq === 0 ? "before cycle (write #0)" : `after write #${args.targetWriteSeq}`;
    const paths = [...preview.paths].filter(path => args.resolutions?.[path] !== "keep_current");
    return `Rewind cycle ${args.cycle} to ${target}?\n\n${paths.length ? `Affected workspace paths:\n${paths.map(path => `  ${path}`).join("\n")}` : "No workspace files will be changed."}`;
  }

  async rollbackCycle(args: RollbackRequest): Promise<InvokeResult> {
    const argv = [...this.artifactArgs("rollback", args), "--apply", "--target-write-seq", String(args.targetWriteSeq)];
    const folderToken = folderTokenFor(args.folderPath);
    const { key, preview, expected } = this.checkedRollbackPreview(args, folderToken);
    this.rollbackPreviews.delete(key);
    argv.push("--preview-token", preview.cliToken);
    if (args.resolutions) {
      argv.push("--resolutions-json", JSON.stringify(args.resolutions), "--expected-current-json", JSON.stringify(expected));
    }
    this.mutations.add(folderToken);
    try {
      return await this.invokeHost("cycle.rollback", argv, args.folderPath);
    } finally {
      this.mutations.delete(folderToken);
    }
  }

  exportCycle(args: { folderId: string; folderPath: string; cycle: string; format: "markdown" | "json" }): Promise<InvokeResult> {
    const dir = join(this.opts.sessionDir, "exports");
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    const dest = join(dir, `${args.cycle}-${randomUUID().slice(0, 8)}.${args.format === "json" ? "json" : "md"}`);
    return this.invokeHost("cycle.export", [...this.artifactArgs("export", args), "--format", args.format, "--output", dest], args.folderPath);
  }

  async diagnosticsBundle(args: { folderId?: string; folderPath?: string; params: Record<string, unknown> }): Promise<InvokeResult> {
    const cycle = typeof args.params["cycle"] === "string" ? args.params["cycle"] : undefined;
    const relevant = [...this.cycles.values()].filter((s) => (!args.folderId || s.folderId === args.folderId) && (!cycle || s.cycle === cycle));
    const dir = join(this.opts.sessionDir, "diagnostics");
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    const id = `diag-${randomUUID()}`;
    const bundle = redactValue({
      version: 1, id, created_at: new Date().toISOString(), platform: process.platform,
      cycles: relevant.map((s) => this.snapshotFor(s)),
      provider_messages: relevant.map((s) => ({ cycle: s.cycle, lines: s.sidecar.getStderrForDiagnostics?.() ?? [] })),
    });
    const body = JSON.stringify(bundle, null, 2);
    writeFileSync(join(dir, `${id}.json`), body, { mode: 0o600, flag: "wx" });
    return { ok: true, op: "diagnostics.bundle", exitCode: 0, frames: [{ type: "diagnostics.bundle", id, sizeBytes: Buffer.byteLength(body), redacted: true }], text: "" };
  }

  settings(folderPath: string, section: string): Promise<InvokeResult> {
    return this.invokeHost("workspace.settings", ["desktop-workspace", "settings", "--workspace", folderPath, "--section", section, "--state-dir", this.opts.sessionDir], folderPath);
  }

  listCommands(folderPath: string): Promise<InvokeResult> {
    return this.invokeHost("commands.list", ["desktop-workspace", "commands-list", "--workspace", folderPath], folderPath);
  }

  previewCommand(folderPath: string, commandName: string, argsText = ""): Promise<InvokeResult> {
    return this.invokeHost("commands.preview", ["desktop-workspace", "commands-preview", "--workspace", folderPath, `--name=${commandName}`], folderPath, argsText);
  }

  saveRole(folderPath: string | undefined, roleName: string, markdown: string): Promise<InvokeResult> {
    if (!folderPath) throw bridgeError("invalid_request", "folder_required", "choose a workspace before saving a role");
    return this.invokeHost("roles.save", ["desktop-workspace", "roles-save", "--workspace", folderPath, `--name=${roleName}`], folderPath, markdown);
  }

  testMcpConnection(folderPath: string, serverName: string): Promise<InvokeResult> {
    return this.invokeHost("mcp.testConnection", ["desktop-workspace", "mcp-test", "--workspace", folderPath, `--name=${serverName}`, "--approved"], folderPath);
  }
}
