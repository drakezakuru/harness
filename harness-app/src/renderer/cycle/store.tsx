import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { DesktopClient, RpcError, newId } from "../api/client";
import { launchParams } from "../api/cycle";
import type { BridgeEvent } from "../../shared/ipc";
import { UUID_RE, type OperationName } from "../../shared/contract";
import { MAX_LAUNCH_TEXT_BYTES } from "../../shared/cycle-launch";
import { canApplyCycleStatus, cycleStatusRow, isTerminalCycle, newRealRun, realCycleReducer } from "./reducer";
import { CycleSeqDeduper, reconnectBackoffMs } from "./connection";
import type { FakeCycleTransport, FakeScenarioHooks } from "./fake-core";
import type {
  CycleLaunch,
  CycleRunSnapshot,
  FollowupTask,
  PermissionDecision,
} from "./types";

/** Rebuilds a launch for a run restored from `cycle.status` (no launch recorded in this window). */
export function launchFromRun(run: CycleRunSnapshot): Omit<CycleLaunch, "project"> {
  return {
    text: run.goal,
    approval: run.approval ?? (run.permission === "full" ? "ultra" : "careful"),
    phase: run.phase ?? (run.permission === "read_only" ? "plan" : "build"),
    budget: run.budget ?? {},
    ...(run.model ? { model: run.model } : {}),
  };
}

const REAL_CYCLES_FLAG_KEY = "sqwidix:cycles_real";
const FOLLOWUP_STORAGE_KEY = "sqwidix:followup_queue_v1";
const MAX_FOLLOWUPS = 10;

export function readRealCyclesFlag(): boolean {
  try {
    return window.localStorage.getItem(REAL_CYCLES_FLAG_KEY) === "true";
  } catch {
    return false;
  }
}

export function writeRealCyclesFlag(enabled: boolean): void {
  try {
    window.localStorage.setItem(REAL_CYCLES_FLAG_KEY, enabled ? "true" : "false");
  } catch {
    // ignore storage quota errors
  }
}

export function previewFolderToken(folderId: string) {
  return `sha256:${folderId.replace(/-/g, "").slice(0, 16).padEnd(16, "0")}`;
}

/** Folder token of a run started without a project (browser preview, fake engine). */
export const PREVIEW_FOLDER = "local-preview";

/**
 * The run that belongs to the workspace shown in a conversation pane: the active cycle of that
 * folder, or — when no project is selected — the preview run. Null when the active cycle is
 * another folder's.
 */
export function runForFolder(cycle: { activeCycle: CycleRunSnapshot | null } | null | undefined, folderId: string | null): CycleRunSnapshot | null {
  const run = cycle?.activeCycle ?? null;
  if (!run) return null;
  if (folderId) return run.folderId === folderId ? run : null;
  return run.folderId === folderId || run.folderId === PREVIEW_FOLDER ? run : null;
}

function cycleError(error: unknown) {
  if (error instanceof RpcError) return `${error.info.code}: ${error.message}`;
  return error instanceof Error ? error.message : String(error);
}

export function parseCycleTrigger(input: string): string | null {
  const m = /^(?:\/cycle|\/цикл|cycle:|цикл:)\s*(.*)$/i.exec(input.trim());
  if (!m) return null;
  return (m[1] ?? "").trim();
}

export function buildSafeHunkSteerPayload(args: {
  relPath: string;
  line: number;
  comment: string;
  requestId?: string;
}): Record<string, unknown> {
  return {
    v: 1,
    request_id: args.requestId ?? `hunk-${Date.now()}`,
    kind: "note",
    text: `STEER_HEADER ref=${args.relPath}:${args.line} comment=${args.comment.trim().slice(0, 400)}`,
  };
}

interface StoredQueueState {
  items: Record<string, FollowupTask[]>;
  frozen: Record<string, boolean>;
}

function loadQueues(): StoredQueueState {
  try {
    const raw = window.localStorage.getItem(FOLLOWUP_STORAGE_KEY);
    if (!raw) return { items: {}, frozen: {} };
    const parsed = JSON.parse(raw) as Partial<StoredQueueState>;
    return {
      items: parsed && typeof parsed.items === "object" && parsed.items ? parsed.items : {},
      frozen: parsed && typeof parsed.frozen === "object" && parsed.frozen ? parsed.frozen : {},
    };
  } catch {
    return { items: {}, frozen: {} };
  }
}

function saveQueues(state: StoredQueueState): void {
  try {
    window.localStorage.setItem(FOLLOWUP_STORAGE_KEY, JSON.stringify(state));
  } catch {
    // ignore
  }
}

/** Queue text is local UI payload, never a launch, grant, or engine instruction. */
function normalizeFollowupGoal(goal: string): string | null {
  const trimmed = goal.trim();
  if (!trimmed || trimmed.includes("\0")) return null;
  return new TextEncoder().encode(trimmed).length <= MAX_LAUNCH_TEXT_BYTES ? trimmed : null;
}

/** Exact composer target identity. `folderToken` scopes the queue; it is not an authorization credential. */
export interface FollowupHandoffTarget {
  folderId: string | null;
  folderToken: string;
  threadId: string;
}

/** In-memory single-use claim copied from the exact queue row; never persisted. */
export interface FollowupHandoffClaim {
  claimId: string;
  item: FollowupTask;
  target: FollowupHandoffTarget;
}

/** Snapshot returned only when the exact claimed row was removed once. */
export interface FollowupHandoffReceipt {
  claimId: string;
  item: FollowupTask;
  target: FollowupHandoffTarget;
}

function validHandoffPart(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && !value.includes("\0");
}

function normalizeHandoffTarget(target: FollowupHandoffTarget | null | undefined): FollowupHandoffTarget | null {
  if (!target || typeof target !== "object") return null;
  const folderId = target.folderId ?? null;
  if (folderId !== null && typeof folderId !== "string") return null;
  if (typeof folderId === "string" && folderId.includes("\0")) return null;
  if (!validHandoffPart(target.folderToken) || !validHandoffPart(target.threadId)) return null;
  return { folderId, folderToken: target.folderToken, threadId: target.threadId };
}

function copyHandoffTarget(target: FollowupHandoffTarget): FollowupHandoffTarget {
  return { folderId: target.folderId, folderToken: target.folderToken, threadId: target.threadId };
}

function sameHandoffTarget(a: FollowupHandoffTarget, b: FollowupHandoffTarget): boolean {
  return a.folderId === b.folderId && a.folderToken === b.folderToken && a.threadId === b.threadId;
}

function handoffTargetKey(target: FollowupHandoffTarget): string {
  return JSON.stringify([target.folderId, target.folderToken, target.threadId]);
}

/** Queue wire limit is re-checked before any receipt removes a row. */
function validFollowupGoal(goal: unknown): goal is string {
  return typeof goal === "string" && goal.trim().length > 0 && !goal.includes("\0") &&
    new TextEncoder().encode(goal).length <= MAX_LAUNCH_TEXT_BYTES;
}

export interface CycleContextValue {
  engineMode: "fake" | "real";
  client: DesktopClient | null;
  busy: boolean;
  statusLoading: boolean;
  simulatorReady: boolean;
  statusUnavailable: boolean;
  retryStatus: () => void;
  error: string | null;
  /** Directly resume a stopped run from its checkpoint without a form (contract 4). */
  resumeCycle: (cycleId: string) => Promise<boolean>;
  setEngineMode: (mode: "fake" | "real") => void;
  networkPolicy: "denied" | "gate";
  runs: CycleRunSnapshot[];
  activeCycle: CycleRunSnapshot | null;
  midCycleLocked: boolean;
  /** Contract 4: start a cycle from a composer message (no form). */
  startCycle: (args: { launch: CycleLaunch; folderName: string; folderToken?: string; scenario?: FakeScenarioHooks }) => Promise<boolean>;
  /** Resume a stopped run from its checkpoint directly with its recorded launch (no form). */
  relaunchCycle: (cycleId: string) => Promise<boolean>;
  approvePlan: (cycleId: string, decision: "approve" | "revise", note?: string) => Promise<void>;
  answerQuestion: (cycleId: string, questionId: string, ans: { optionId?: string; text?: string }) => Promise<boolean>;
  resolvePermission: (cycleId: string, permissionId: string, decision: PermissionDecision, note?: string) => Promise<boolean>;
  askBtw: (cycleId: string, text: string) => Promise<string>;
  steerCycle: (cycleId: string, text: string) => Promise<boolean>;
  triageFinding: (cycleId: string, findingId: string, action: "fix" | "dismiss" | "clarify", note?: string) => Promise<void>;
  updateLimits: (cycleId: string, extraMinutes: number) => Promise<void>;
  stopCycle: (cycleId: string, mode?: "graceful" | "interrupt") => Promise<void>;
  stopAllCycles: () => Promise<void>;
  updateCycleDiff: (cycleId: string, entries: CycleRunSnapshot["cycleDiff"]) => void;
  followupsFor: (folderToken: string, threadId: string) => { items: FollowupTask[]; frozen: boolean };
  enqueueFollowup: (folderToken: string, threadId: string, goal: string) => boolean;
  /** Edit an exact pending row; originalGoal prevents saving over a newer edit or another row. */
  editFollowup: (folderToken: string, threadId: string, id: string, goal: string, originalGoal: string) => boolean;
  cancelFollowup: (folderToken: string, threadId: string, id: string) => boolean;
  unfreezeFollowups: (folderToken: string, threadId: string) => void;
  /** Current single pending queue-to-composer claim, or null. Never persisted. */
  followupHandoff: FollowupHandoffClaim | null;
  /** Snapshot the next row for the mounted exact target without removing the queue row. */
  claimNextFollowup: (folderToken: string, threadId: string) => FollowupHandoffClaim | null;
  /** Release a pending claim without touching the queue row (failure/refusal path). */
  releaseFollowupHandoff: (claimId: string, target: FollowupHandoffTarget) => boolean;
  /** Atomically verify target, endpoint and exact row, remove exactly that row, return receipt. */
  completeFollowupHandoff: (claimId: string, target: FollowupHandoffTarget) => FollowupHandoffReceipt | null;
  /** Register a mounted composer endpoint for its exact target; cleanup releases only its own registration. */
  registerComposerEndpoint: (target: FollowupHandoffTarget) => () => void;
}

const CycleContext = createContext<CycleContextValue | null>(null);

export interface BackendCycleScope {
  backendId: string;
  engineMode: "fake" | "real";
  hasExplicitMode: boolean;
  setEngineMode: (mode: "fake" | "real") => void;
}

export function CycleProvider({
  children,
  client,
  initialEngineMode,
  initialRuns,
  folderId,
  fakeTransport: externalFake,
  backendScope,
  autoReconnect = false,
}: {
  children: ReactNode;
  client?: DesktopClient | null;
  initialEngineMode?: "fake" | "real";
  initialRuns?: CycleRunSnapshot[];
  folderId?: string | null;
  fakeTransport?: FakeCycleTransport;
  backendScope?: BackendCycleScope;
  /** Enable automatic exponential backoff retries after `cycle.status` fails (W049-05). */
  autoReconnect?: boolean;
}) {
  const resolveScopedMode = useCallback((): "fake" | "real" => {
    if (initialEngineMode) return initialEngineMode;
    if (backendScope) {
      if (backendScope.backendId === "local" && !backendScope.hasExplicitMode) {
        return readRealCyclesFlag() && client ? "real" : "fake";
      }
      return backendScope.engineMode === "real" && client ? "real" : "fake";
    }
    return readRealCyclesFlag() && client ? "real" : "fake";
  }, [initialEngineMode, backendScope, client]);

  const [engineMode, setEngineModeState] = useState<"fake" | "real">(resolveScopedMode);
  const [loadedFake, setLoadedFake] = useState<typeof FakeCycleTransport | null>(null);
  useEffect(() => {
    if (engineMode !== "fake" || externalFake || loadedFake) return;
    let active = true;
    void import("./fake-core").then(({ FakeCycleTransport: Transport }) => {
      if (active) setLoadedFake(() => Transport);
    }).catch(() => { if (active) setError("The local cycle simulator could not load."); });
    return () => { active = false; };
  }, [engineMode, externalFake, loadedFake]);
  const fakeTransport = useMemo(() => {
    if (engineMode !== "fake" || (!externalFake && !loadedFake)) return null;
    const inst = externalFake ?? new loadedFake!();
    if (initialRuns) {
      for (const r of initialRuns) {
        (inst as unknown as { runs: Map<string, CycleRunSnapshot> }).runs.set(r.cycle, r);
      }
    }
    return inst;
  }, [externalFake, initialRuns, engineMode, loadedFake]);

  const [fakeRuns, setFakeRuns] = useState<CycleRunSnapshot[]>(() => fakeTransport?.listAll() ?? []);
  const [realRuns, dispatch] = useReducer(realCycleReducer, []);
  const realRunsRef = useRef(realRuns);
  realRunsRef.current = realRuns;
  const dispatchReal = useCallback((action: Parameters<typeof realCycleReducer>[1]) => {
    // IPC can deliver a whole burst before React renders; identity/terminal guards need its latest projection.
    realRunsRef.current = realCycleReducer(realRunsRef.current, action);
    dispatch(action);
  }, []);
  const [statusLoading, setStatusLoading] = useState(engineMode === "real");
  const [statusUnavailable, setStatusUnavailable] = useState(false);
  const requestStatusRef = useRef<() => void>(() => {});
  const [error, setError] = useState<string | null>(null);
  const retryStatus = useCallback(() => {
    setError(null);
    requestStatusRef.current();
  }, []);
  const runs = engineMode === "real" ? realRuns : fakeRuns;
  const [busy, setBusy] = useState(false);
  const launchInProgress = useRef(false);
  const launchStreams = useRef(new Map<string, { cycle: string; previous?: CycleRunSnapshot }>());
  const earlyStartGenerations = useRef(new Map<string, { cycle: string; generation: string }>());
  const earlyStreamEnd = useRef(new Map<string, Extract<BridgeEvent, { kind: "state" }>>());
  const seqDeduper = useRef(new CycleSeqDeduper());
  const gapByCycle = useRef(new Map<string, { folderId: string; through: number; verified: boolean }>());
  const resumeFirstEvent = useRef(new Set<string>());
  const reconnectAttempt = useRef(0);
  const reconnectTimer = useRef<number | null>(null);
  const clearReconnectTimer = useCallback(() => {
    if (reconnectTimer.current !== null) {
      window.clearTimeout(reconnectTimer.current);
      reconnectTimer.current = null;
    }
  }, []);
  const settleLaunch = useCallback((event: Extract<BridgeEvent, { kind: "state" }>) => {
    if (event.state !== "failed" && event.state !== "ended" && event.state !== "cancelled_local") return;
    const launch = launchStreams.current.get(event.streamId);
    if (!launch) {
      if (launchInProgress.current) earlyStreamEnd.current.set(event.streamId, event);
      return;
    }
    launchStreams.current.delete(event.streamId);
    if (event.state !== "ended") {
      dispatchReal({ type: "launchFailed", ...launch });
      setError(event.error ? cycleError(new RpcError(event.error)) : "The cycle stream closed before the sidecar confirmed the run.");
    }
  }, [dispatchReal]);
  const [queues, setQueues] = useState<StoredQueueState>(loadQueues);
  const [followupHandoff, setFollowupHandoff] = useState<FollowupHandoffClaim | null>(null);
  const queuesRef = useRef(queues);
  const queueAlive = useRef(true);
  const handoffRef = useRef<FollowupHandoffClaim | null>(null);
  const endpointsRef = useRef(new Map<string, Set<number>>());
  const endpointIdRef = useRef(0);
  const currentFolderId = folderId ?? null;
  const folderIdRef = useRef<string | null>(currentFolderId);
  folderIdRef.current = currentFolderId;
  const midCycleLockedRef = useRef(false);

  useEffect(() => {
    queueAlive.current = true;
    return () => {
      queueAlive.current = false;
      handoffRef.current = null;
      endpointsRef.current.clear();
    };
  }, []);

  // A folder switch while a claim is pending releases the claim only; the queue row stays intact.
  useEffect(() => {
    const claim = handoffRef.current;
    if (!claim || claim.target.folderId === currentFolderId) return;
    handoffRef.current = null;
    if (queueAlive.current) setFollowupHandoff(null);
  }, [currentFolderId]);

  useEffect(() => {
    setFakeRuns(fakeTransport?.listAll() ?? []);
    return fakeTransport?.subscribe(setFakeRuns);
  }, [fakeTransport]);
  useEffect(() => {
    if (engineMode !== "real" || !client) {
      clearReconnectTimer();
      reconnectAttempt.current = 0;
      seqDeduper.current.reset();
      gapByCycle.current.clear();
      resumeFirstEvent.current.clear();
      return;
    }
    let live = true;
    let statusInFlight = false;
    const tails = new Map<string, { streamId?: string; closed: boolean }>();
    const stopTail = (cycle: string) => {
      const tail = tails.get(cycle);
      if (!tail) return;
      tail.closed = true;
      tails.delete(cycle);
      if (tail.streamId) void client.stopStream(tail.streamId).catch(() => {});
    };
    const statusFailed = (e: unknown) => {
      if (!live) return;
      setStatusUnavailable(true);
      setError(cycleError(e));
      if (autoReconnect && reconnectTimer.current === null) {
        const delay = reconnectBackoffMs(reconnectAttempt.current++);
        reconnectTimer.current = window.setTimeout(() => {
          reconnectTimer.current = null;
          if (live) requestStatus();
        }, delay);
      }
    };
    const startTail = (cycle: string, folder: string, afterSeq: number) => {
      if (tails.has(cycle)) return;
      const tail: { streamId?: string; closed: boolean } = { closed: false };
      tails.set(cycle, tail);
      void client.startStream("cycle.follow", { cycle, afterSeq }, folder).then(({ streamId }) => {
        tail.streamId = streamId;
        if (!live || tail.closed) void client.stopStream(streamId).catch(() => {});
      }).catch(e => {
        if (tails.get(cycle) === tail) tails.delete(cycle);
        if (!tail.closed) statusFailed(e);
      });
    };
    const applySnapshot = (item: unknown, authoritative = false): boolean => {
      const row = cycleStatusRow(item);
      if (!row) return false;
      const previous = realRunsRef.current.find(r => r.cycle === row.cycle);
      const gap = gapByCycle.current.get(row.cycle);
      // A recovery response cannot inject an unrelated active cycle in place of the missing row.
      if (!authoritative && gapByCycle.current.size > 0 && !previous && !gap) return false;
      if (previous && (previous.folderId !== row.folderId || (!authoritative && previous.session && row.session !== previous.session))) return false;
      if (previous?.generation && row.generation !== undefined && row.generation !== previous.generation) return false;
      if (gap && gap.folderId !== row.folderId) return false;
      const seq = row.last_seq ?? row.lastSeq;
      const verified = typeof seq === "number" && Number.isSafeInteger(seq) && seq >= 0 && typeof row.session === "string" && row.session.length > 0;
      if ((gap || authoritative) && !verified) return false;
      if (previous && (previous.lastSeq > (typeof seq === "number" ? seq : 0)
        || (isTerminalCycle(previous.state) && previous.state !== row.state))) return false;
      if (canApplyCycleStatus(previous, row)) dispatchReal({ type: "statuses", rows: [row] });
      else if (!previous || previous.lastSeq !== seq) return false;
      if (previous && !previous.generation && typeof row.generation === "string" && UUID_RE.test(row.generation)) {
        dispatchReal({ type: "generation", cycle: row.cycle, generation: row.generation });
      }
      if (verified) {
        seqDeduper.current.anchor(row.cycle, seq as number);
        if (gap) {
          gap.verified = true;
          if ((seq as number) >= gap.through || isTerminalCycle(row.state)) gapByCycle.current.delete(row.cycle);
          else if (!authoritative) startTail(row.cycle, row.folderId, seq as number);
        }
      }
      if (isTerminalCycle(row.state)) stopTail(row.cycle);
      return verified;
    };
    const requestStatus = () => {
      if (!live || statusInFlight) return;
      statusInFlight = true;
      clearReconnectTimer();
      setStatusLoading(true);
      void client.invokeFrame("cycle.status").then(frame => {
        if (!live) return;
        if (!Array.isArray(frame.cycles)) throw new Error("Invalid cycle status response.");
        const checked = new Set<string>();
        for (const row of frame.cycles) {
          if (applySnapshot(row)) checked.add((row as { cycle: string }).cycle);
        }
        if ([...gapByCycle.current.keys()].some(cycle => !checked.has(cycle))) {
          throw new Error("Cycle status recovery unavailable; retry connection.");
        }
        reconnectAttempt.current = 0;
        clearReconnectTimer();
        setStatusUnavailable(false);
        setError(null);
      }).catch(statusFailed).finally(() => {
        statusInFlight = false;
        if (live) setStatusLoading(false);
      });
    };
    requestStatusRef.current = requestStatus;
    clearReconnectTimer();
    // One subscription for live traffic and any read-only follow tail; no per-recovery listener.
    const unsubscribe = client.onEvent(event => {
      if (event.kind === "frame" && event.op === "cycle.start") {
        const cycle = event.frame.cycle, generation = event.frame.generation;
        if (typeof cycle === "string" && typeof generation === "string" && UUID_RE.test(generation)) {
          if (launchStreams.current.get(event.streamId)?.cycle === cycle) dispatchReal({ type: "generation", cycle, generation });
          else if (launchInProgress.current) earlyStartGenerations.current.set(event.streamId, { cycle, generation });
        }
      }
      if (event.kind === "cycle") {
        const previous = realRunsRef.current.find(r => r.cycle === event.cycle);
        if (previous && event.folderId && previous.folderId !== event.folderId) return;
        if (previous?.generation && event.envelope.generation !== undefined && event.envelope.generation !== previous.generation) return;
        if (event.envelope.cycle !== undefined && event.envelope.cycle !== event.cycle) return;
        if (previous && isTerminalCycle(previous.state) && event.envelope.event !== "checkpoint") return;
        const folder = previous?.folderId ?? event.folderId;
        if (!folder) return;
        const seq = event.envelope.seq;
        // Explicit resume may restart numbering or continue a legacy sidecar's sequence.
        if (resumeFirstEvent.current.has(event.cycle) && ["cycle.started", "cycle.resumed", "cycle.recovered"].includes(String(event.envelope.event))) {
          resumeFirstEvent.current.delete(event.cycle);
          if (typeof seq === "number" && Number.isSafeInteger(seq) && seq > 0) seqDeduper.current.anchor(event.cycle, seq - 1);
        }
        const gap = gapByCycle.current.get(event.cycle);
        if (gap && !gap.verified) {
          if (typeof seq === "number" && Number.isSafeInteger(seq)) gap.through = Math.max(gap.through, seq);
          return;
        }
        if (seqDeduper.current.hasGap(event.cycle, seq)) {
          gapByCycle.current.set(event.cycle, { folderId: folder, through: Math.max(gap?.through ?? 0, seq as number), verified: false });
          requestStatus();
          return;
        }
        if (!seqDeduper.current.accept(event.cycle, seq)) return;
        dispatchReal({ type: "event", cycle: event.cycle, folderId: event.folderId, envelope: event.envelope });
        if (gap && (seqDeduper.current.lastSeq(event.cycle) ?? 0) >= gap.through) gapByCycle.current.delete(event.cycle);
        if (isTerminalCycle(realRunsRef.current.find(r => r.cycle === event.cycle)!.state)) stopTail(event.cycle);
      }
      if (event.kind === "cycleSnapshot") {
        if (event.snapshot.cycle !== event.cycle || event.snapshot.folderId !== event.folderId) return;
        if (applySnapshot(event.snapshot, true)) {
          if (![...gapByCycle.current.values()].some(gap => !gap.verified)) {
            clearReconnectTimer();
            reconnectAttempt.current = 0;
            setStatusUnavailable(false);
            setError(null);
          }
        }
      }
      if (event.kind === "protocol" && event.message.startsWith("Cycle status recovery unavailable")) statusFailed(new Error(event.message));
      if (event.kind === "state" && event.op === "cycle.start") settleLaunch(event);
      if (event.kind === "state" && event.op === "cycle.follow" && ["ended", "failed", "cancelled_local"].includes(event.state)) {
        for (const [cycle, tail] of tails) if (tail.streamId === event.streamId) {
          tails.delete(cycle);
          if (gapByCycle.current.has(cycle)) statusFailed(new Error("Cycle status recovery unavailable; retry connection."));
        }
      }
    });
    requestStatus();
    return () => {
      live = false;
      requestStatusRef.current = () => {};
      clearReconnectTimer();
      unsubscribe();
      for (const cycle of tails.keys()) stopTail(cycle);
    };
  }, [client, engineMode, settleLaunch, clearReconnectTimer, autoReconnect, dispatchReal]);

  // Ensure busy flags and timers are cleared cleanly if the provider unmounts mid-session (W049-05).
  useEffect(() => () => {
    clearReconnectTimer();
    launchInProgress.current = false;
    launchStreams.current.clear();
    earlyStreamEnd.current.clear();
    setBusy(false);
  }, [clearReconnectTimer]);

  const setEngineMode = useCallback((mode: "fake" | "real") => {
    if (mode === engineMode || launchInProgress.current || (mode === "real" && !client) || (mode === "fake" && realRunsRef.current.some(r => !isTerminalCycle(r.state)))) return;
    setError(null);
    setStatusUnavailable(false);
    setStatusLoading(mode === "real");
    setEngineModeState(mode);
    if (!backendScope || backendScope.backendId === "local") {
      writeRealCyclesFlag(mode === "real");
    }
    backendScope?.setEngineMode(mode);
  }, [client, engineMode, backendScope]);

  useEffect(() => {
    if (!backendScope || initialEngineMode) return;
    const nextMode = resolveScopedMode();
    if (nextMode === engineMode || launchInProgress.current) return;
    setError(null);
    setStatusUnavailable(false);
    setStatusLoading(nextMode === "real");
    setEngineModeState(nextMode);
  }, [backendScope, initialEngineMode, resolveScopedMode, engineMode]);

  const activeCycle = useMemo(() => {
    const scoped = engineMode === "real" && folderId !== undefined ? runs.filter(r => r.folderId === folderId) : runs;
    return scoped.find(r => !isTerminalCycle(r.state)) ?? scoped[0] ?? null;
  }, [runs, engineMode, folderId]);

  const midCycleLocked = Boolean(
    activeCycle && !isTerminalCycle(activeCycle.state),
  );
  midCycleLockedRef.current = midCycleLocked;

  // Mutate only the latest owner-local ref; stale callbacks cannot write after disposal.
  const updateQueues = useCallback((getNext: (previous: StoredQueueState) => StoredQueueState): boolean => {
    if (!queueAlive.current) return false;
    const previous = queuesRef.current;
    const next = getNext(previous);
    if (next === previous) return false;
    queuesRef.current = next;
    setQueues(next);
    saveQueues(next);
    return true;
  }, []);

  // Freeze follow-up queues automatically when active cycle hits stopped / error / crashed / budget_exceeded.
  useEffect(() => {
    if (!activeCycle) return;
    if (["stopped", "error", "crashed"].includes(activeCycle.state) || activeCycle.stopReason === "budget_exceeded") {
      updateQueues((prev) => {
        let changed = false;
        const nextFrozen = { ...prev.frozen };
        for (const k of Object.keys(prev.items)) {
          if (k.startsWith(`${activeCycle.folderToken}:`) && !nextFrozen[k]) {
            nextFrozen[k] = true;
            changed = true;
          }
        }
        if (!changed) return prev;
        return { ...prev, frozen: nextFrozen };
      });
    }
  }, [activeCycle, updateQueues]);

  /**
   * Contract 4 launch (chat-first): the message text is the goal. Real engine → `cycle.grant` + `cycle.start`
   * with {text, approval, phase, budget, model} and the project as folderId; fake engine → FakeCycleTransport.
   */
  const launchCycle = useCallback(async (args: {
    launch: CycleLaunch; folderName: string; folderToken?: string; scenario?: FakeScenarioHooks;
    resume?: CycleRunSnapshot | null;
  }): Promise<boolean> => {
    const { launch } = args;
    if (!launch.text.trim() || launchInProgress.current || (engineMode === "fake" && !fakeTransport)) return false;
    const resume = args.resume ?? null;
    const targetFolder = launch.project;
    if (engineMode === "real" && (statusLoading || statusUnavailable || !client || !targetFolder || !UUID_RE.test(targetFolder) || (resume && resume.folderId !== targetFolder))) return false;
    if (engineMode === "real" && runs.some(r => r.folderId === targetFolder && !isTerminalCycle(r.state))) return false;
    const cycleId = resume?.cycle ?? `c-${newId()}`;
    launchInProgress.current = true;
    setBusy(true);
    setError(null);
    try {
      if (engineMode === "real" && client && targetFolder) {
        const params = launchParams(launch);
        const grant = await client.invokeFrame("cycle.grant", params, targetFolder);
        const run = { ...newRealRun(cycleId, targetFolder, args.folderName, launch),
          folderToken: typeof grant.folderToken === "string" ? grant.folderToken : targetFolder };
        // Only this owner action starts a new projection epoch; recovery never launches a cycle.
        seqDeduper.current.reset(cycleId);
        gapByCycle.current.delete(cycleId);
        if (resume) resumeFirstEvent.current.add(cycleId);
        dispatchReal({ type: "launch", run: resume ? { ...run, state: "recovering", folderToken: resume.folderToken } : run });
        try {
          const { streamId } = await client.startStream("cycle.start", {
            ...params, cycle: cycleId, ...(resume ? { resume: true } : {}),
          }, targetFolder);
          launchStreams.current.set(streamId, { cycle: cycleId, previous: resume ?? undefined });
          const generation = earlyStartGenerations.current.get(streamId);
          if (generation?.cycle === cycleId) dispatchReal({ type: "generation", ...generation });
          earlyStartGenerations.current.delete(streamId);
          const early = earlyStreamEnd.current.get(streamId);
          if (early) {
            settleLaunch(early);
            if (early.state !== "ended") return false;
          }
        } catch (e) {
          dispatchReal({ type: "launchFailed", cycle: cycleId, previous: resume ?? undefined });
          throw e;
        }
      } else if (engineMode === "fake" && fakeTransport) {
        let scenario = args.scenario;
        if (!scenario) {
          try {
            const raw = window.sessionStorage.getItem("sqwidix:fake_scenario");
            if (raw) scenario = JSON.parse(raw) as FakeScenarioHooks;
          } catch { /* ignore invalid optional scenario JSON */ }
        }
        const localFolder = targetFolder ?? PREVIEW_FOLDER;
        fakeTransport.startCycle({ cycleId, folderId: localFolder, folderName: args.folderName,
          folderToken: args.folderToken ?? previewFolderToken(localFolder), launch, scenario });
      } else return false;
      return true;
    } catch (e) {
      setError(cycleError(e));
      return false;
    } finally {
      launchInProgress.current = false;
      earlyStartGenerations.current.clear();
      earlyStreamEnd.current.clear();
      setBusy(false);
    }
  }, [client, engineMode, fakeTransport, runs, settleLaunch, statusLoading, statusUnavailable, dispatchReal]);

  const startCycle = useCallback((args: { launch: CycleLaunch; folderName: string; folderToken?: string; scenario?: FakeScenarioHooks }) =>
    launchCycle(args), [launchCycle]);

  const relaunchCycle = useCallback(async (cycleId: string): Promise<boolean> => {
    const run = runs.find(r => r.cycle === cycleId);
    if (engineMode !== "real" || !run?.isPausedWithCheckpoint || !isTerminalCycle(run.state) || run.state === "completed") return false;
    const launch: CycleLaunch = run.launch ?? { ...launchFromRun(run), project: run.folderId };
    return launchCycle({ launch: { ...launch, project: run.folderId }, folderName: run.folderName, resume: run });
  }, [engineMode, runs, launchCycle]);

  const runAction = useCallback(async (work: () => unknown | Promise<unknown>) => {
    setError(null);
    try { await work(); return true; }
    catch (e) { setError(cycleError(e)); return false; }
  }, []);
  const targetFor = (id: string) => runs.find(r => r.cycle === id);
  const command = async (op: OperationName, id: string, args: Record<string, unknown>) => {
    const target = targetFor(id);
    if (!client || !target) throw new Error("Cycle is not connected to a workspace.");
    const result = await client.invoke(op, { cycle: id, ...args }, target.folderId);
    if (result.error) throw new RpcError(result.error);
    if (!result.ok) throw new Error(`${op} did not complete successfully`);
    return result;
  };
  const approvePlan: CycleContextValue["approvePlan"] = async (id, decision, note) => {
    await runAction(async () => {
      if (engineMode === "fake") return fakeTransport?.approvePlan(id, decision, note);
      const target = targetFor(id), planId = target?.pendingPlan?.plan_id;
      if (!client || !target || !planId) return;
      const params = { cycle: id, planId, planDecision: decision, ...(note ? { note } : {}) };
      await client.confirmedFrame("cycle.planApprove", params, target.folderId);
    });
  };
  const answerQuestion: CycleContextValue["answerQuestion"] = async (id, questionId, ans) => {
    return runAction(() => engineMode === "real"
      ? command("cycle.answer", id, { questionId, ...(ans.optionId ? { optionId: ans.optionId } : { text: ans.text }) })
      : fakeTransport?.answerQuestion(id, questionId, ans));
  };
  const resolvePermission: CycleContextValue["resolvePermission"] = async (id, permissionId, decision, note) => {
    return runAction(() => engineMode === "real"
      ? command("cycle.permission", id, { permissionId, decision, ...(note ? { note } : {}) })
      : fakeTransport?.resolvePermission(id, permissionId, decision, note));
  };
  const steerCycle: CycleContextValue["steerCycle"] = async (id, text) => {
    if (engineMode !== "real") return runAction(() => fakeTransport?.steer(id, text));
    const requestId = `r-${newId()}`;
    // Register before invoking: a host receipt can arrive before the RPC promise settles.
    dispatchReal({ type: "steerSent", cycle: id, requestId });
    return runAction(async () => {
      try { await command("cycle.steer", id, { requestId, steerKind: "note", text }); }
      catch (e) {
        dispatchReal({ type: "steerFailed", cycle: id, requestId });
        throw e;
      }
    });
  };
  const triageFinding: CycleContextValue["triageFinding"] = async (id, findingId, action, note) => {
    const finding = targetFor(id)?.findings.find(f => f.finding_id === findingId);
    await runAction(() => engineMode === "real"
      ? command("cycle.findingsTriage", id, { findingId, triageAction: action, ...(note ? { note } : {}),
        ...(action === "fix" && finding?.verified_location && finding.file ? { safeRelPath: finding.file } : {}) })
      : fakeTransport?.triageFinding(id, findingId, action, note));
  };
  const updateLimits: CycleContextValue["updateLimits"] = async (id, extraMinutes) => {
    const target = targetFor(id);
    if (!target) return;
    // A20: budgets are time and steps, never tokens.
    const baseMinutes = target.budget?.seconds ? Math.round(target.budget.seconds / 60) : 30;
    const minutes = baseMinutes + extraMinutes;
    await runAction(() => engineMode === "real" ? command("cycle.limitsUpdate", id, { limitsJson: JSON.stringify({ minutes }) }) : fakeTransport?.updateLimits(id, extraMinutes));
  };
  const stopCycle: CycleContextValue["stopCycle"] = async (id, mode = "graceful") => {
    // Capture this render's attempt before any async dispatch; never re-target a resumed cycle.
    const generation = targetFor(id)?.generation;
    await runAction(() => engineMode === "real" ? command("cycle.stop", id, {
      stopMode: mode, reason: "user", ...(generation ? { expectedGeneration: generation } : {}),
    }) : fakeTransport?.stop(id, mode));
  };
  const stopAllCycles: CycleContextValue["stopAllCycles"] = async () => {
    await runAction(() => engineMode === "real" ? client?.confirmedFrame("cycle.stopAll", { reason: "global_stop" }) : fakeTransport?.stopAll());
  };

  const updateCycleDiff = useCallback((cycleId: string, entries: CycleRunSnapshot["cycleDiff"]) => {
    if (engineMode === "real") {
      dispatchReal({ type: "cycleDiff", cycle: cycleId, entries: entries ?? [] });
      return;
    }
    if (!fakeTransport) return;
    fakeTransport.updateCycleDiff(cycleId, entries ?? []);
  }, [engineMode, fakeTransport, dispatchReal]);

  const followupsFor = useCallback(
    (folderToken: string, threadId: string) => {
      const key = `${folderToken}:${threadId}`;
      return {
        items: queues.items[key] ?? [],
        frozen: Boolean(queues.frozen[key]),
      };
    },
    [queues],
  );

  const enqueueFollowup = useCallback((folderToken: string, threadId: string, goal: string): boolean => {
    const trimmed = normalizeFollowupGoal(goal);
    if (trimmed === null || !queueAlive.current) return false;
    const key = `${folderToken}:${threadId}`, existing = queuesRef.current.items[key] ?? [];
    if (existing.length >= MAX_FOLLOWUPS) return false;
    const item = { id: newId(), goal: trimmed, createdAt: Date.now() };
    return updateQueues(prev => {
      const current = prev.items[key] ?? [];
      if (current.length >= MAX_FOLLOWUPS) return prev;
      return { ...prev, items: { ...prev.items, [key]: [...current, item] } };
    });
  }, [updateQueues]);

  const editFollowup = useCallback((folderToken: string, threadId: string, id: string, goal: string, originalGoal: string): boolean => {
    const trimmed = normalizeFollowupGoal(goal);
    if (trimmed === null || !queueAlive.current) return false;
    const key = `${folderToken}:${threadId}`;
    return updateQueues(prev => {
      const current = prev.items[key] ?? [];
      const index = current.findIndex(item => item.id === id);
      const pending = index >= 0 ? current[index] : undefined;
      // Only an unchanged still-pending row may be replaced; popped work has no queue entry.
      if (!pending || pending.goal !== originalGoal) return prev;
      const next = [...current];
      next[index] = { ...pending, goal: trimmed };
      // Spread prev untouched, including frozen and all other queue scopes.
      return { ...prev, items: { ...prev.items, [key]: next } };
    });
  }, [updateQueues]);

  const cancelFollowup = useCallback((folderToken: string, threadId: string, id: string): boolean => {
    if (!queueAlive.current) return false;
    const key = `${folderToken}:${threadId}`;
    return updateQueues(prev => {
      const current = prev.items[key] ?? [];
      const index = current.findIndex(item => item.id === id);
      if (index < 0) return prev;
      const next = [...current];
      next.splice(index, 1);
      return { ...prev, items: { ...prev.items, [key]: next } };
    });
  }, [updateQueues]);

  const unfreezeFollowups = useCallback((folderToken: string, threadId: string) => {
    const key = `${folderToken}:${threadId}`;
    updateQueues(prev => ({ ...prev, frozen: { ...prev.frozen, [key]: false } }));
  }, [updateQueues]);

  const clearHandoffClaim = useCallback((claimId?: string): void => {
    const current = handoffRef.current;
    if (!current || (claimId !== undefined && current.claimId !== claimId)) return;
    handoffRef.current = null;
    if (queueAlive.current) setFollowupHandoff(null);
  }, []);

  const hasActiveEndpoint = useCallback((target: FollowupHandoffTarget): boolean => {
    const set = endpointsRef.current.get(handoffTargetKey(target));
    return Boolean(set && set.size > 0);
  }, []);

  const registerComposerEndpoint = useCallback((target: FollowupHandoffTarget): (() => void) => {
    const normalized = normalizeHandoffTarget(target);
    if (!normalized || !queueAlive.current) return () => {};
    const key = handoffTargetKey(normalized);
    let set = endpointsRef.current.get(key);
    if (!set) {
      set = new Set<number>();
      endpointsRef.current.set(key, set);
    }
    const id = ++endpointIdRef.current;
    set.add(id);
    let active = true;
    return () => {
      if (!active) return;
      active = false;
      const current = endpointsRef.current.get(key);
      if (!current) return;
      current.delete(id);
      if (current.size > 0) return;
      endpointsRef.current.delete(key);
      const claim = handoffRef.current;
      if (claim && sameHandoffTarget(claim.target, normalized)) clearHandoffClaim(claim.claimId);
    };
  }, [clearHandoffClaim]);

  const claimNextFollowup = useCallback((folderToken: string, threadId: string): FollowupHandoffClaim | null => {
    if (!queueAlive.current) return null;
    const target = normalizeHandoffTarget({ folderId: folderIdRef.current, folderToken, threadId });
    if (!target || handoffRef.current || !hasActiveEndpoint(target) || midCycleLockedRef.current) return null;
    const key = `${target.folderToken}:${target.threadId}`;
    const state = queuesRef.current;
    const next = state.items[key]?.[0];
    if (!next || state.frozen[key]) return null;
    if (typeof next.id !== "string" || next.id.length === 0 || typeof next.goal !== "string" ||
        typeof next.createdAt !== "number" || !Number.isFinite(next.createdAt)) return null;
    const claim: FollowupHandoffClaim = {
      claimId: newId(),
      item: { id: next.id, goal: next.goal, createdAt: next.createdAt },
      target: copyHandoffTarget(target),
    };
    handoffRef.current = claim;
    setFollowupHandoff(claim);
    return { claimId: claim.claimId, item: { ...claim.item }, target: { ...claim.target } };
  }, [hasActiveEndpoint]);

  const releaseFollowupHandoff = useCallback((claimId: string, target: FollowupHandoffTarget): boolean => {
    if (!queueAlive.current) return false;
    const claim = handoffRef.current;
    if (!claim || claim.claimId !== claimId) return false;
    const requested = normalizeHandoffTarget(target);
    if (!requested || !sameHandoffTarget(claim.target, requested)) return false;
    clearHandoffClaim(claim.claimId);
    return true;
  }, [clearHandoffClaim]);

  const completeFollowupHandoff = useCallback((claimId: string, target: FollowupHandoffTarget): FollowupHandoffReceipt | null => {
    if (!queueAlive.current) return null;
    const claim = handoffRef.current;
    if (!claim || claim.claimId !== claimId) return null;
    const requested = normalizeHandoffTarget(target);
    if (!requested || !sameHandoffTarget(claim.target, requested)) return null;
    if (!hasActiveEndpoint(claim.target) ||
        (folderIdRef.current ?? null) !== claim.target.folderId ||
        midCycleLockedRef.current ||
        !validFollowupGoal(claim.item.goal)) {
      clearHandoffClaim(claim.claimId);
      return null;
    }
    const key = `${claim.target.folderToken}:${claim.target.threadId}`;
    if (queuesRef.current.frozen[key]) {
      clearHandoffClaim(claim.claimId);
      return null;
    }
    const claimItem = claim.item;
    const exact = (queuesRef.current.items[key] ?? []).find(item =>
      item.id === claimItem.id && item.goal === claimItem.goal && item.createdAt === claimItem.createdAt);
    if (!exact) {
      clearHandoffClaim(claim.claimId);
      return null;
    }
    const accepted: FollowupTask = { id: exact.id, goal: exact.goal, createdAt: exact.createdAt };
    const removed = updateQueues(prev => {
      const current = prev.items[key] ?? [];
      const index = current.findIndex(item =>
        item.id === claimItem.id && item.goal === claimItem.goal && item.createdAt === claimItem.createdAt);
      if (index < 0) return prev;
      const next = [...current];
      next.splice(index, 1);
      return { ...prev, items: { ...prev.items, [key]: next } };
    });
    if (!removed) {
      clearHandoffClaim(claim.claimId);
      return null;
    }
    clearHandoffClaim(claim.claimId);
    return { claimId: claim.claimId, item: accepted, target: { ...claim.target } };
  }, [clearHandoffClaim, hasActiveEndpoint, updateQueues]);

  const value: CycleContextValue = {
    engineMode,
    client: client ?? null,
    busy, error, resumeCycle: relaunchCycle, statusLoading, statusUnavailable, retryStatus,
    simulatorReady: fakeTransport !== null,
    setEngineMode,
    networkPolicy: activeCycle?.network ?? "denied",
    runs,
    activeCycle,
    midCycleLocked,
    startCycle,
    relaunchCycle,
    approvePlan,
    answerQuestion,
    resolvePermission,
    askBtw: async (id, text) => {
      const result = await command("cycle.btw", id, { text });
      const answer = result.frames[0]?.["answer"];
      if (typeof answer !== "string") throw new Error("Missing side-question answer");
      return answer;
    },
    steerCycle,
    triageFinding,
    updateLimits,
    stopCycle,
    stopAllCycles,
    updateCycleDiff,
    followupsFor,
    enqueueFollowup,
    editFollowup,
    cancelFollowup,
    unfreezeFollowups,
    followupHandoff,
    claimNextFollowup,
    releaseFollowupHandoff,
    completeFollowupHandoff,
    registerComposerEndpoint,
  };

  return <CycleContext.Provider value={value}>{children}</CycleContext.Provider>;
}

export function useOptionalCycle(): CycleContextValue | null {
  return useContext(CycleContext);
}

export function useCycle(): CycleContextValue {
  const ctx = useContext(CycleContext);
  if (!ctx) throw new Error("useCycle must be used inside CycleProvider");
  return ctx;
}
