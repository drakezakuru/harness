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
import type { PermissionMode } from "../../shared/permissions";
import { DesktopClient, RpcError, newId } from "../api/client";
import type { BridgeEvent } from "../../shared/ipc";
import { UUID_RE, type OperationName } from "../../shared/contract";
import { isTerminalCycle, newRealRun, realCycleReducer } from "./reducer";
import type { FakeCycleTransport, FakeScenarioHooks } from "./fake-core";
import { applyPresetWithMonotonicity } from "./presets";
import type {
  CycleDraft,
  CyclePresetId,
  CycleRunSnapshot,
  FollowupTask,
  PermissionDecision,
} from "./types";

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

export interface CycleContextValue {
  engineMode: "fake" | "real";
  client: DesktopClient | null;
  busy: boolean;
  statusLoading: boolean;
  simulatorReady: boolean;
  statusUnavailable: boolean;
  retryStatus: () => void;
  error: string | null;
  resumeCycle: (cycleId: string) => void;
  setEngineMode: (mode: "fake" | "real") => void;
  networkPolicy: "denied" | "gate";
  runs: CycleRunSnapshot[];
  activeCycle: CycleRunSnapshot | null;
  draft: CycleDraft | null;
  draftOpen: boolean;
  resuming: boolean;
  resumeFolderMismatch: boolean;
  midCycleLocked: boolean;
  openStartCard: (opts?: { goal?: string; preset?: CyclePresetId; currentPermission?: PermissionMode }) => void;
  cancelStartCard: () => void;
  selectPreset: (preset: CyclePresetId, currentPermission: PermissionMode) => void;
  updateDraft: (patch: Partial<CycleDraft>) => void;
  confirmStart: (args: {
    folderId: string | null;
    folderName: string;
    folderToken?: string;
    scenario?: FakeScenarioHooks;
  }) => Promise<boolean>;
  approvePlan: (cycleId: string, decision: "approve" | "revise", note?: string) => Promise<void>;
  answerQuestion: (cycleId: string, questionId: string, ans: { optionId?: string; text?: string }) => Promise<boolean>;
  resolvePermission: (cycleId: string, permissionId: string, decision: PermissionDecision, note?: string) => Promise<boolean>;
  askBtw: (cycleId: string, text: string) => Promise<string>;
  steerCycle: (cycleId: string, text: string) => Promise<boolean>;
  triageFinding: (cycleId: string, findingId: string, action: "fix" | "dismiss" | "clarify", note?: string) => Promise<void>;
  updateLimits: (cycleId: string, extraMinutes: number) => Promise<void>;
  stopCycle: (cycleId: string, mode?: "graceful" | "interrupt") => Promise<void>;
  stopAllCycles: () => Promise<void>;
  followupsFor: (folderToken: string, threadId: string) => { items: FollowupTask[]; frozen: boolean };
  enqueueFollowup: (folderToken: string, threadId: string, goal: string) => boolean;
  unfreezeFollowups: (folderToken: string, threadId: string) => void;
  reviewNextFollowup: (folderToken: string, threadId: string, currentPermission: PermissionMode) => void;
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
}: {
  children: ReactNode;
  client?: DesktopClient | null;
  initialEngineMode?: "fake" | "real";
  initialRuns?: CycleRunSnapshot[];
  folderId?: string | null;
  fakeTransport?: FakeCycleTransport;
  backendScope?: BackendCycleScope;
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
  const [statusLoading, setStatusLoading] = useState(engineMode === "real");
  const [statusUnavailable, setStatusUnavailable] = useState(false);
  const [statusAttempt, setStatusAttempt] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const retryStatus = useCallback(() => {
    setError(null);
    setStatusLoading(true);
    setStatusAttempt(n => n + 1);
  }, []);
  const runs = engineMode === "real" ? realRuns : fakeRuns;
  const [busy, setBusy] = useState(false);
  const launchInProgress = useRef(false);
  const launchStreams = useRef(new Map<string, { cycle: string; previous?: CycleRunSnapshot }>());
  const earlyStreamEnd = useRef(new Map<string, Extract<BridgeEvent, { kind: "state" }>>());
  const settleLaunch = useCallback((event: Extract<BridgeEvent, { kind: "state" }>) => {
    if (event.state !== "failed" && event.state !== "ended" && event.state !== "cancelled_local") return;
    const launch = launchStreams.current.get(event.streamId);
    if (!launch) {
      if (launchInProgress.current) earlyStreamEnd.current.set(event.streamId, event);
      return;
    }
    launchStreams.current.delete(event.streamId);
    if (event.state !== "ended") {
      dispatch({ type: "launchFailed", ...launch });
      setError(event.error ? cycleError(new RpcError(event.error)) : "The cycle stream closed before the sidecar confirmed the run.");
    }
  }, []);
  const realRunsRef = useRef(realRuns);
  realRunsRef.current = realRuns;
  const [resumeTarget, setResumeTarget] = useState<CycleRunSnapshot | null>(null);
  const [draft, setDraft] = useState<CycleDraft | null>(null);
  const [draftOpen, setDraftOpen] = useState(false);
  const [queues, setQueues] = useState<StoredQueueState>(loadQueues);
  const queuesRef = useRef(queues);
  const queuedLaunch = useRef<{ key: string; id: string } | null>(null);

  useEffect(() => {
    setFakeRuns(fakeTransport?.listAll() ?? []);
    return fakeTransport?.subscribe(setFakeRuns);
  }, [fakeTransport]);
  useEffect(() => {
    if (engineMode !== "real" || !client) return;
    let live = true;
    setStatusLoading(true);
    // A retry must not pretend the engine is back before the status call succeeds.
    const unsubscribe = client.onEvent(event => {
      if (event.kind === "cycle") dispatch({ type: "event", cycle: event.cycle, folderId: event.folderId, envelope: event.envelope });
      if (event.kind === "state" && event.op === "cycle.start") settleLaunch(event);
    });
    void client.invokeFrame("cycle.status").then(frame => {
      if (!Array.isArray(frame.cycles)) throw new Error("Invalid cycle status response.");
      if (live) { setStatusUnavailable(false); dispatch({ type: "statuses", rows: frame.cycles }); }
    }).catch(e => { if (live) { setStatusUnavailable(true); setError(cycleError(e)); } }).finally(() => { if (live) setStatusLoading(false); });
    return () => { live = false; unsubscribe(); };
  }, [client, engineMode, settleLaunch, statusAttempt]);

  const setEngineMode = useCallback((mode: "fake" | "real") => {
    if (mode === engineMode || launchInProgress.current || (mode === "real" && !client) || (mode === "fake" && realRunsRef.current.some(r => !isTerminalCycle(r.state)))) return;
    setError(null);
    setDraftOpen(false);
    setDraft(null);
    setResumeTarget(null);
    queuedLaunch.current = null;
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
    setDraftOpen(false);
    setDraft(null);
    setResumeTarget(null);
    queuedLaunch.current = null;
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

  const updateQueues = useCallback((getNext: (previous: StoredQueueState) => StoredQueueState) => {
    const previous = queuesRef.current;
    const next = getNext(previous);
    if (next !== previous) {
      queuesRef.current = next;
      setQueues(next);
      saveQueues(next);
    }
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

  const openStartCard = useCallback(
    (opts?: { goal?: string; preset?: CyclePresetId; currentPermission?: PermissionMode }) => {
      const nextDraft = applyPresetWithMonotonicity(
        opts?.preset ?? "custom",
        opts?.currentPermission ?? "ask",
        { goal: opts?.goal ?? "" },
      );
      setError(null);
      setResumeTarget(null);
      queuedLaunch.current = null;
      setDraft(nextDraft);
      setDraftOpen(true);
    },
    [],
  );

  const cancelStartCard = useCallback(() => {
    queuedLaunch.current = null;
    setError(null);
    setResumeTarget(null);
    setDraftOpen(false);
    setDraft(null);
  }, []);

  const selectPreset = useCallback((preset: CyclePresetId, currentPermission: PermissionMode) => {
    setDraft((prev) => applyPresetWithMonotonicity(preset, currentPermission, prev ?? undefined));
  }, []);

  const updateDraft = useCallback((patch: Partial<CycleDraft>) => {
    setDraft((prev) => {
      if (!prev) return prev;
      return { ...prev, ...patch };
    });
  }, []);

  const resumeCycle = useCallback((cycleId: string) => {
    const run = runs.find(r => r.cycle === cycleId);
    if (engineMode !== "real" || !run?.isPausedWithCheckpoint || !isTerminalCycle(run.state) || run.state === "completed") return;
    const d = run.launchDraft ?? { ...applyPresetWithMonotonicity(run.preset, run.permission, { goal: run.goal }),
      permission: run.permission, network: run.network, role: run.role || "lead", planBeforeEdit: run.planBeforeEdit ?? false };
    queuedLaunch.current = null;
    setResumeTarget(run);
    setError(null);
    setDraft(d);
    setDraftOpen(true);
  }, [engineMode, runs]);

  const confirmStart = useCallback(async (args: {
    folderId: string | null; folderName: string; folderToken?: string; scenario?: FakeScenarioHooks;
  }): Promise<boolean> => {
    if (!draft || !draft.goal.trim() || launchInProgress.current || (engineMode === "fake" && !fakeTransport)) return false;
    const resume = resumeTarget;
    const queued = queuedLaunch.current;
    const targetFolder = args.folderId;
    if (engineMode === "real" && (statusLoading || statusUnavailable || !client || !targetFolder || !UUID_RE.test(targetFolder) || (resume && resume.folderId !== targetFolder))) return false;
    if (engineMode === "real" && runs.some(r => r.folderId === targetFolder && !isTerminalCycle(r.state))) return false;
    const cycleId = resume?.cycle ?? `c-${newId()}`;
    launchInProgress.current = true;
    setBusy(true);
    setError(null);
    try {
      if (engineMode === "real" && client && targetFolder) {
        const params = { goal: draft.goal.trim(), permission: draft.permission, role: draft.role,
          presetCycle: draft.preset, planBeforeEdit: draft.planBeforeEdit };
        const grant = await client.invokeFrame("cycle.grant", params, targetFolder, { permission: draft.permission });
        const run = { ...newRealRun(cycleId, targetFolder, args.folderName, draft), folderToken: typeof grant.folderToken === "string" ? grant.folderToken : targetFolder };
        dispatch({ type: "launch", run: resume ? { ...run, state: "recovering", folderToken: resume.folderToken } : run });
        try {
          const { streamId } = await client.startStream("cycle.start", {
            ...params, cycle: cycleId, network: draft.network,
            ...(resume ? { resume: true } : {}),
            ...(draft.deadlineKind === "minutes" ? { deadlineMinutes: draft.deadlineMinutes } : {}),
          }, targetFolder, { permission: draft.permission });
          launchStreams.current.set(streamId, { cycle: cycleId, previous: resume ?? undefined });
          const early = earlyStreamEnd.current.get(streamId);
          if (early) {
            settleLaunch(early);
            if (early.state !== "ended") return false;
          }
        } catch (e) {
          dispatch({ type: "launchFailed", cycle: cycleId, previous: resume ?? undefined });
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
        const localFolder = targetFolder ?? "local-preview";
        fakeTransport.startCycle({ cycleId, folderId: localFolder, folderName: args.folderName,
          folderToken: args.folderToken ?? previewFolderToken(localFolder), draft, scenario });
      } else return false;
      if (queued) {
        updateQueues(prev => ({ ...prev, items: { ...prev.items, [queued.key]: (prev.items[queued.key] ?? []).filter(item => item.id !== queued.id) } }));
      }
      queuedLaunch.current = null;
      setDraftOpen(false); setDraft(null); setResumeTarget(null);
      return true;
    } catch (e) {
      setError(cycleError(e));
      return false;
    } finally {
      launchInProgress.current = false;
      earlyStreamEnd.current.clear();
      setBusy(false);
    }
  }, [client, draft, engineMode, fakeTransport, resumeTarget, runs, settleLaunch, updateQueues, statusLoading, statusUnavailable]);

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
  const steerCycle: CycleContextValue["steerCycle"] = (id, text) => runAction(() => engineMode === "real"
    ? command("cycle.steer", id, { requestId: `r-${newId()}`, steerKind: "note", text })
    : fakeTransport?.steer(id, text));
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
    const minutes = (target.launchDraft?.deadlineMinutes ?? 30) + extraMinutes;
    await runAction(() => engineMode === "real" ? command("cycle.limitsUpdate", id, { limitsJson: JSON.stringify({ minutes }) }) : fakeTransport?.updateLimits(id, extraMinutes));
  };
  const stopCycle: CycleContextValue["stopCycle"] = async (id, mode = "graceful") => {
    await runAction(() => engineMode === "real" ? command("cycle.stop", id, { stopMode: mode, reason: "user" }) : fakeTransport?.stop(id, mode));
  };
  const stopAllCycles: CycleContextValue["stopAllCycles"] = async () => {
    await runAction(() => engineMode === "real" ? client?.confirmedFrame("cycle.stopAll", { reason: "global_stop" }) : fakeTransport?.stopAll());
  };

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
    const trimmed = goal.trim();
    if (!trimmed) return false;
    const key = `${folderToken}:${threadId}`, existing = queuesRef.current.items[key] ?? [];
    if (existing.length >= MAX_FOLLOWUPS) return false;
    updateQueues(prev => ({ ...prev, items: { ...prev.items, [key]: [...existing, { id: newId(), goal: trimmed, createdAt: Date.now() }] } }));
    return true;
  }, [updateQueues]);

  const unfreezeFollowups = useCallback((folderToken: string, threadId: string) => {
    const key = `${folderToken}:${threadId}`;
    updateQueues(prev => ({ ...prev, frozen: { ...prev.frozen, [key]: false } }));
  }, [updateQueues]);

  const reviewNextFollowup = useCallback((folderToken: string, threadId: string, currentPermission: PermissionMode) => {
    const key = `${folderToken}:${threadId}`, state = queuesRef.current;
    const next = state.items[key]?.[0];
    if (!next || state.frozen[key] || midCycleLocked || draftOpen) return;
    openStartCard({ goal: next.goal, currentPermission });
    queuedLaunch.current = { key, id: next.id };
  }, [draftOpen, midCycleLocked, openStartCard]);

  const value: CycleContextValue = {
    engineMode,
    client: client ?? null,
    busy, error, resumeCycle, statusLoading, statusUnavailable, retryStatus,
    simulatorReady: fakeTransport !== null,
    setEngineMode,
    networkPolicy: draft?.network ?? activeCycle?.network ?? "denied",
    runs,
    activeCycle,
    draft,
    draftOpen,
    resuming: Boolean(resumeTarget),
    resumeFolderMismatch: Boolean(resumeTarget && folderId !== undefined && resumeTarget.folderId !== folderId),
    midCycleLocked,
    openStartCard,
    cancelStartCard,
    selectPreset,
    updateDraft,
    confirmStart,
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
    followupsFor,
    enqueueFollowup,
    unfreezeFollowups,
    reviewNextFollowup,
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
