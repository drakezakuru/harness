// Shared workspace state + actions for the three panes. All IPC goes through the typed API surface; no component
// builds an argv, addresses a route or touches the filesystem. Progress and frames arrive as typed bridge events.
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { AppInfo, BridgeEvent, CliFrame, FolderDto, InvokeResult, BridgeError, FlowName, PermissionMode } from "../shared/ipc";
import { parsePermissionMode } from "../shared/permissions";
import { createApis, newId, type Apis, type DesktopApiLike } from "./api";

export interface DiffEntry {
  path?: string;
  status?: string;
  unified_diff?: string;
  local_sha256?: string;
  remote_sha256?: string;
  [key: string]: unknown;
}

export interface ProgressRow {
  flowId: string;
  flow: FlowName;
  step: string;
  state: "running" | "done" | "failed";
  error?: BridgeError;
}

export type SteerStatus = "idle" | "accepted" | "applied" | "rejected" | "unknown";
export type CancelStatus = "idle" | "requested" | "confirmed";
export type UiMode = "agent" | "ide";
export type UiTheme = "dark" | "light";

export interface WorkspaceValue {
  apis: Apis;
  info: AppInfo | null;
  folders: FolderDto[];
  folderId: string | null;
  section: string;
  agent: string;
  taskId: string | null;
  draft: string;
  uiMode: UiMode;
  theme: UiTheme;
  permissionMode: PermissionMode;
  swarmStatus: string;
  pendingCommandId: string | null;
  steerStatus: SteerStatus;
  cancelStatus: CancelStatus;
  events: BridgeEvent[];
  progress: ProgressRow[];
  diff: DiffEntry[];
  stagingId: string | null;
  doctor: InvokeResult | null;
  loading: boolean;
  error: string | null;
  setSection: (section: string) => void;
  setAgent: (agent: string) => void;
  setTaskId: (taskId: string) => void;
  setDraft: (draft: string) => void;
  setUiMode: (mode: UiMode) => void;
  toggleTheme: () => void;
  setPermissionMode: (mode: PermissionMode) => void;
  chooseFolder: () => Promise<void>;
  forgetFolder: (folderId: string) => Promise<void>;
  preview: () => Promise<void>;
  upload: () => Promise<void>;
  download: (stagingId: string, runId: string) => Promise<void>;
  refreshDiff: (stagingId: string) => Promise<void>;
  apply: (files: string[]) => Promise<void>;
  doctorCheck: () => Promise<void>;
  send: (text: string) => Promise<void>;
  steer: (text: string) => Promise<void>;
  cancelTask: () => Promise<void>;
}

const WorkspaceContext = createContext<WorkspaceValue | null>(null);

function messageOf(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

function framesOf(result: InvokeResult, type: string): CliFrame[] {
  return result.frames.filter((frame) => frame.type === type);
}

export function WorkspaceProvider({ desktop, children }: { desktop: DesktopApiLike; children: ReactNode }) {
  const apis = useMemo(() => createApis(desktop), [desktop]);
  const [info, setInfo] = useState<AppInfo | null>(null);
  const [folders, setFolders] = useState<FolderDto[]>([]);
  const [folderId, setFolderId] = useState<string | null>(null);
  const [section, setSection] = useState("Главный чат");
  const [agent, setAgent] = useState("root");
  const [taskId, setTaskId] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [uiMode, setUiMode] = useState<UiMode>("agent");
  const [theme, setTheme] = useState<UiTheme>("dark");
  const [permissionMode, setPermissionModeState] = useState<PermissionMode>("ask");
  const setPermissionMode = useCallback((mode: PermissionMode) => {
    setPermissionModeState(parsePermissionMode(mode));
  }, []);
  const [pendingCommandId, setPendingCommandId] = useState<string | null>(null);
  const [steerStatus, setSteerStatus] = useState<SteerStatus>("idle");
  const [cancelStatus, setCancelStatus] = useState<CancelStatus>("idle");
  const [events, setEvents] = useState<BridgeEvent[]>([]);
  const [progress, setProgress] = useState<ProgressRow[]>([]);
  const [diff, setDiff] = useState<DiffEntry[]>([]);
  const [stagingId, setStagingId] = useState<string | null>(null);
  const [doctor, setDoctor] = useState<InvokeResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const stagingRef = useRef<string | null>(null);
  const draftRef = useRef("");
  draftRef.current = draft;
  const cmdRef = useRef<string | null>(null);
  cmdRef.current = pendingCommandId;

  useEffect(() => {
    let live = true;
    void apis.client.appInfo().then((value) => { if (live) setInfo(value); }).catch((err) => { if (live) setError(messageOf(err)); });
    void apis.client.listFolders().then((value) => {
      if (!live) return;
      setFolders(value);
      if (value[0]) setFolderId(value[0].id);
    }).catch(() => undefined);
    const off = apis.client.onEvent((event) => {
      if (event.kind === "progress") {
        setProgress((prev) => [...prev.filter((row) => !(row.flowId === event.flowId && row.step === event.step)), {
          flowId: event.flowId, flow: event.flow, step: event.step, state: event.state, ...(event.error ? { error: event.error } : {}),
        }]);
        if (event.flow === "download" && event.step === "sync.diff" && event.state === "done" && stagingRef.current) {
          void apis.client.invoke("sync.diff", { stagingId: stagingRef.current }, folderId ?? undefined)
            .then((result) => {
              const frame = framesOf(result, "sync.diff")[0];
              if (frame && Array.isArray(frame.entries)) setDiff(frame.entries as DiffEntry[]);
            }).catch(() => undefined);
        }
      } else if (event.kind === "frame") {
        if (typeof event.frame.thread_id === "string") setTaskId(event.frame.thread_id as string);
      }
      setEvents((prev) => [...prev.slice(-199), event]);
    });
    return () => { live = false; off(); };
  }, [apis, folderId]);

  const withLoading = useCallback(async (work: () => Promise<void>) => {
    setLoading(true);
    setError(null);
    try {
      await work();
    } catch (err) {
      setError(messageOf(err));
    } finally {
      setLoading(false);
    }
  }, []);

  const chooseFolder = useCallback(() => withLoading(async () => {
    const folder = await apis.client.chooseFolder();
    if (!folder) return;
    setFolders((prev) => [...prev.filter((f) => f.id !== folder.id), folder]);
    setFolderId(folder.id);
  }), [apis, withLoading]);

  const forgetFolder = useCallback((id: string) => withLoading(async () => {
    await apis.client.forgetFolder(id);
    setFolders((prev) => prev.filter((f) => f.id !== id));
    setFolderId((prev) => (prev === id ? null : prev));
  }), [apis, withLoading]);

  const preview = useCallback(() => withLoading(async () => {
    if (!folderId) throw new Error("сначала выберите папку");
    const result = await apis.client.invoke("sync.preview", {}, folderId);
    const frame = framesOf(result, "sync.preview")[0];
    if (frame && Array.isArray(frame.entries)) setDiff(frame.entries as DiffEntry[]);
  }), [apis, folderId, withLoading]);

  const upload = useCallback(() => withLoading(async () => {
    if (!folderId) throw new Error("сначала выберите папку");
    await apis.client.startFlow({ type: "flow.start", flow: "upload", folderId });
  }), [apis, folderId, withLoading]);

  const refreshDiff = useCallback((id: string) => withLoading(async () => {
    if (!folderId) throw new Error("сначала выберите папку");
    stagingRef.current = id;
    setStagingId(id);
    const result = await apis.client.invoke("sync.diff", { stagingId: id }, folderId);
    const frame = framesOf(result, "sync.diff")[0];
    if (frame && Array.isArray(frame.entries)) setDiff(frame.entries as DiffEntry[]);
  }), [apis, folderId, withLoading]);

  const download = useCallback((id: string, runId: string) => withLoading(async () => {
    if (!folderId) throw new Error("сначала выберите папку");
    stagingRef.current = id;
    setStagingId(id);
    await apis.client.startFlow({ type: "flow.start", flow: "download", folderId, stagingId: id, runId });
  }), [apis, folderId, withLoading]);

  const apply = useCallback((files: string[]) => withLoading(async () => {
    if (!folderId || !stagingId) throw new Error("нет staging для применения diff");
    const result = await apis.client.invoke("sync.apply", { stagingId, files }, folderId);
    if (!result.ok) throw new Error(result.error?.message ?? "apply failed");
    const rollback = framesOf(result, "sync.apply")[0]?.rollback_id;
    if (typeof rollback === "string") setEvents((prev) => [...prev, { kind: "protocol", streamId: "apply", op: "sync.apply", message: `rollback_id=${rollback}` }]);
    await refreshDiff(stagingId);
  }), [apis, folderId, stagingId, refreshDiff, withLoading]);

  const doctorCheck = useCallback(() => withLoading(async () => {
    const result = await apis.royControl.doctor();
    setDoctor(result);
  }), [apis, withLoading]);

  const send = useCallback((text: string) => withLoading(async () => {
    if (!folderId) throw new Error("сначала выберите папку");
    const cmdId = cmdRef.current ?? newId();
    setPendingCommandId(cmdId);
    await apis.client.startFlow({
      type: "flow.start", flow: "run", folderId, prompt: text, commandId: cmdId,
    });
    setPendingCommandId(null);
    if (draftRef.current === text) setDraft("");
    setEvents((prev) => [...prev, { kind: "protocol", streamId: "chat", op: "task.run", message: text }]);
  }), [apis, folderId, withLoading]);

  const steer = useCallback((text: string) => withLoading(async () => {
    if (!taskId) throw new Error("выберите задачу в инспекторе");
    setSteerStatus("accepted");
    try {
      const res = (await apis.royalApi.steer(taskId, text)) as { status?: string } | null;
      const st = res?.status;
      setSteerStatus(st === "applied" || st === "rejected" || st === "accepted" ? st : "accepted");
    } catch (err) {
      setSteerStatus("unknown");
      throw err;
    }
  }), [apis, taskId, withLoading]);

  const cancelTask = useCallback(() => withLoading(async () => {
    if (!taskId) throw new Error("выберите задачу для отмены");
    setCancelStatus("requested");
    const res = await apis.client.invoke("task.cancel", { sessionId: taskId });
    if (res.ok) {
      setCancelStatus("confirmed");
    }
  }), [apis, taskId, withLoading]);

  const toggleTheme = useCallback(() => {
    setTheme((prev) => (prev === "dark" ? "light" : "dark"));
  }, []);

  useEffect(() => {
    if (typeof document !== "undefined") {
      document.documentElement.dataset.theme = theme;
    }
  }, [theme]);

  const swarmStatus = useMemo(() => {
    const narratorFrame = [...events]
      .reverse()
      .find((ev) => ev.kind === "frame" && (ev.frame.type === "swarm.view" || ev.frame.kind === "swarm_narrator"));
    if (narratorFrame && narratorFrame.kind === "frame") {
      return String(narratorFrame.frame.running_summary ?? narratorFrame.frame.headline ?? "активен");
    }
    const activeFlows = progress.filter((p) => p.state === "running").length;
    return activeFlows > 0 ? `выполняется (${activeFlows})` : "ожидание";
  }, [events, progress]);

  const value: WorkspaceValue = {
    apis, info, folders, folderId, section, agent, taskId, draft, uiMode, theme, permissionMode, swarmStatus,
    pendingCommandId, steerStatus, cancelStatus,
    events, progress, diff, stagingId, doctor, loading, error, setSection, setAgent, setTaskId, setDraft,
    setUiMode, toggleTheme, setPermissionMode,
    chooseFolder, forgetFolder, preview, upload, download, refreshDiff, apply, doctorCheck, send, steer, cancelTask,
  };
  return <WorkspaceContext.Provider value={value}>{children}</WorkspaceContext.Provider>;
}

export function useWorkspace(): WorkspaceValue {
  const value = useContext(WorkspaceContext);
  if (!value) throw new Error("useWorkspace must be used inside WorkspaceProvider");
  return value;
}
