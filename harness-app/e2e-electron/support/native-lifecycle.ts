import { _electron, type ElectronApplication, type Page } from "@playwright/test";
import type { ChildProcess } from "node:child_process";
import { constants, existsSync } from "node:fs";
import { access, chmod, lstat, mkdir, mkdtemp, readFile, realpath, rm, stat } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

/** Runtime receipt name for a real, isolated first-party Electron launch. */
export const SQWIDIX_NATIVE_ENGINE = "SQWIDIX_NATIVE_ENGINE" as const;
export type NativeLifecycleFailure = "unsupported_platform" | "invalid_app_directory" | "build_missing" | "electron_missing" |
  "display_missing" | "cli_missing" | "playwright_missing" | "profile_escape" | "runtime_mismatch" | "launch_failed" |
  "launch_timeout" | "main_timeout" | "window_timeout" | "renderer_timeout" | "project_setup_failed" | "stage_failed" | "cleanup_timeout";
export type NativeLifecyclePhase = "preflight" | "launch" | "main_inspect" | "window" | "bridge_probe" | "project_setup" |
  "composer" | "renderer_ready" | "ready" | "closing" | "terminating" | "profile_cleanup" | "cleaned" | "cleanup_failed";

export type NativeStartupDom = {
  title: string;
  readyState: string;
  lang: string;
  protocol: string;
  bodyText: string;
  bodyTruncated: boolean;
  selectors: {
    rootChildren: number;
    studioShell: number;
    chat: number;
    composer: number;
    composerTextareas: number;
    messageTextboxes: number;
    visibleMessageTextboxes: number;
    projectPicker: number;
    selectedFolderLabel: string | null;
    modeChips: number;
    modeValues: string[];
    statusPill: string | null;
    notices: string[];
    alerts: string[];
    setupSections: number;
    greeting: number;
    decideSlots: number;
  };
  storage: { realCycles: boolean; accessMode: string | null; followupQueuePresent: boolean };
};
export type NativeStartupBridge = {
  present: boolean;
  appInfo: { ok: boolean; code: string | null; version: string | null; profile: string | null; platform: string | null; operations: number; grantOperation: boolean };
  folderList: { ok: boolean; code: string | null; count: number; ids: string[]; names: string[] };
};
export type NativeStartupSnapshot = {
  atMs: number;
  phase: NativeLifecyclePhase;
  title: string;
  readyState: string;
  lang: string;
  protocol: string;
  bodyText: string;
  bodyTruncated: boolean;
  selectors: NativeStartupDom["selectors"];
  bridge: NativeStartupBridge;
  project: {
    configured: boolean; cli: string; preparedCli: string | null; selectedFolder: string | null; selectedFolderMatchesBound: boolean;
    boundFolderCount: number; boundFolderId: string | null; boundFolderName: string | null; grantOperation: boolean;
  };
  storage: NativeStartupDom["storage"];
  errors: { pageErrorCount: number; lastPageError: string | null };
  summary: string;
};
export type NativeStageOutcome = "ok" | "failed" | "timeout";
export type NativeLifecycleStage = { name: string; outcome: NativeStageOutcome; elapsedMs: number; code: NativeLifecycleFailure | null };
export type NativeLoaderIdentity = { path: string; version: string | null; preloadFlag: "-r" };
export type NativeProjectSetupStep = "not_requested" | "pending" | "ok" | "failed";
export type NativeProjectSetupDiagnostics = {
  stage: "idle" | "prepare" | "picker_install" | "folder_bind" | "bound_check" | "done";
  prepare: NativeProjectSetupStep;
  pickerInstall: NativeProjectSetupStep;
  folderBind: NativeProjectSetupStep;
  prepareMs: number | null;
  pickerMs: number | null;
  bindMs: number | null;
  bindingReloaded: boolean | null;
  pickerReceipt: {
    schema: string | null; calls: number; openDirectoryCalls: number; parentVerified: boolean; selectedTargetVerified: boolean;
  } | null;
  ipc: { appInfo: "not_probed" | "ok" | "failed"; folderList: "not_probed" | "ok" | "failed" };
};
export type NativeLaunchDiagnostics = {
  executable: string;
  appDirectory: string;
  userData: string;
  loader: NativeLoaderIdentity;
};
export type NativeLifecycleDiagnostics = {
  phase: NativeLifecyclePhase;
  elapsedMs: number;
  process: { pid: number | null; exitCode: number | null; signalCode: NodeJS.Signals | null; killed: boolean };
  cleanup: {
    started: boolean;
    gracefulClose: "pending" | "closed" | "timeout" | "error" | null;
    forcedTermination: boolean;
    scopedProcessGroup: boolean;
    signals: string[];
    exitConfirmed: boolean;
    profileRemoved: boolean;
    issues: string[];
  };
  console: { source: "main" | "renderer"; type: string; text: string }[];
  consoleDropped: number;
  failures: { phase: NativeLifecyclePhase; code: NativeLifecycleFailure; message: string }[];
  stages: NativeLifecycleStage[];
  setup: NativeProjectSetupDiagnostics;
  launch?: NativeLaunchDiagnostics;
  startup?: NativeStartupSnapshot;
};
export type NativeProjectContext = { appDirectory: string; root: string; home: string; xdgConfigHome: string };
export type NativeProjectProvision = {
  workspace?: string;
  cli?: string;
  cleanup?: () => void | Promise<void>;
  configureWindow?: (application: ElectronApplication) => void | Promise<void>;
  bind?: (application: ElectronApplication, page: Page) => void | Promise<void>;
};
export type NativeProjectLike = {
  workspace?: unknown;
  workspaceName?: unknown;
  cli?: unknown;
  generatedCli?: unknown;
  cleanup?: () => void | Promise<void>;
  [key: string]: unknown;
};
export type NativeProjectBindingLike = {
  schema?: unknown;
  workspace?: unknown;
  workspaceName?: unknown;
  folder?: { id?: unknown; name?: unknown };
  reloaded?: unknown;
  pickerReceipt?: {
    schema?: unknown; calls?: unknown; openDirectoryCalls?: unknown; parentVerified?: unknown; selectedTargetVerified?: unknown;
  };
  [key: string]: unknown;
};
/** Actual bootstrap module API owned by native-project.ts; kept structural so this lane does not duplicate it. */
export type NativeProjectBootstrap = {
  prepareNativeProject: (options: { root: string; cli?: string }) => Promise<unknown>;
  // The real module narrows `project` to its NativeProject type; bivariant params allow passing it directly.
  installNativeProjectPicker?: (application: ElectronApplication, project: any) => Promise<unknown>;
  bindNativeProject?: (application: ElectronApplication, page: Page, project: any, options?: { reload?: boolean }) => Promise<unknown>;
};
export type LaunchIsolatedElectronOptions = {
  project?: NativeProjectProvision | ((context: NativeProjectContext) => NativeProjectProvision | Promise<NativeProjectProvision>);
  bootstrap?: NativeProjectBootstrap;
  bootstrapCli?: string;
};

type CleanupDiagnostics = NativeLifecycleDiagnostics["cleanup"];
type NativeLifecycleState = {
  phase: NativeLifecyclePhase;
  startedAt: number;
  child?: ChildProcess;
  pgid?: number;
  root?: string;
  cleanup: CleanupDiagnostics;
  console: NativeLifecycleDiagnostics["console"];
  consoleDropped: number;
  failures: NativeLifecycleDiagnostics["failures"];
  stages: NativeLifecycleStage[];
  setup: NativeProjectSetupDiagnostics;
  launch?: NativeLaunchDiagnostics;
  startup?: NativeStartupSnapshot;
};

export class NativeElectronRuntimeError extends Error {
  readonly code: NativeLifecycleFailure;
  diagnostics?: NativeLifecycleDiagnostics;
  constructor(code: NativeLifecycleFailure, message: string, cause?: unknown) {
    super(message);
    this.name = "NativeElectronRuntimeError";
    this.code = code;
    if (cause !== undefined) this.cause = cause;
  }
}

export type NativeEngineIdentity = { type: "electron"; version: string };
export type NativeEngineReceipt = {
  schema: typeof SQWIDIX_NATIVE_ENGINE;
  engine: NativeEngineIdentity;
  loader: NativeLoaderIdentity;
  main: { name: string; appVersion: string; appPath: string; electronVersion: string; chromeVersion: string; executable: string; pid: number };
  renderer: { protocol: "file:"; url: string; expectedFile: string; userAgent: string; bridgeReady: true; nodeGlobalsHidden: true };
  health: { kind: "mock"; rpc: "app.info"; ok: true; profile: "missing"; version: string; platform: string; operationCount: number };
  isolation: { home: string; xdgConfigHome: string; userData: string; tmpdir: string; cli: string; ownerApiBase: "https://127.0.0.1:1" };
  readonly diagnostics: NativeLifecycleDiagnostics;
};
export type IsolatedElectron = {
  application: ElectronApplication;
  page: Page;
  engine: NativeEngineIdentity;
  receipt: NativeEngineReceipt;
  diagnostics: () => NativeLifecycleDiagnostics;
  cleanup: () => Promise<void>;
};

const LIMITS = {
  main: 10_000, window: 15_000, load: 8_000, editor: 15_000, renderer: 10_000,
  bridgeProbe: 6_000, projectSetup: 15_000, snapshot: 1_500,
  gracefulClose: 10_000, terminate: 2_000, kill: 2_000, settle: 2_000, projectCleanup: 6_000, remove: 5_000,
} as const;
const DEFAULT_CLI = "/bin/false";

function fail(code: NativeLifecycleFailure, message: string): never {
  throw new NativeElectronRuntimeError(code, message);
}

function errorText(error: unknown): string {
  return (error instanceof Error ? error.message : String(error)).replace(/\s+/g, " ").trim().slice(0, 400);
}

function addConsole(state: NativeLifecycleState, source: "main" | "renderer", type: string, text: string): void {
  if (state.console.length >= 40) state.consoleDropped += 1;
  else state.console.push({ source, type: type.slice(0, 40), text: text.replace(/\s+/g, " ").trim().slice(0, 300) });
}

function addIssue(state: NativeLifecycleState, text: string): void {
  if (text && state.cleanup.issues.length < 8) state.cleanup.issues.push(text.slice(0, 300));
}

function addFailure(state: NativeLifecycleState, phase: NativeLifecyclePhase, code: NativeLifecycleFailure, rawMessage: string): void {
  if (state.failures.length >= 8) return;
  const message = rawMessage.slice(0, 700);
  if (!state.failures.some((entry) => entry.phase === phase && entry.code === code && entry.message === message)) {
    state.failures.push({ phase, code, message });
  }
}

function cloneSnapshot(snapshot: NativeStartupSnapshot): NativeStartupSnapshot {
  return {
    ...snapshot,
    selectors: {
      ...snapshot.selectors,
      modeValues: [...snapshot.selectors.modeValues],
      notices: [...snapshot.selectors.notices],
      alerts: [...snapshot.selectors.alerts],
    },
    bridge: {
      present: snapshot.bridge.present,
      appInfo: { ...snapshot.bridge.appInfo },
      folderList: {
        ...snapshot.bridge.folderList,
        ids: [...snapshot.bridge.folderList.ids],
        names: [...snapshot.bridge.folderList.names],
      },
    },
    project: { ...snapshot.project },
    storage: { ...snapshot.storage },
    errors: { ...snapshot.errors },
  };
}

function diagnosticsOf(state: NativeLifecycleState): NativeLifecycleDiagnostics {
  const child = state.child;
  return {
    phase: state.phase, elapsedMs: Date.now() - state.startedAt,
    process: { pid: child?.pid ?? null, exitCode: child?.exitCode ?? null, signalCode: child?.signalCode ?? null, killed: child?.killed ?? false },
    cleanup: { ...state.cleanup, signals: [...state.cleanup.signals], issues: [...state.cleanup.issues] },
    console: state.console.map((entry) => ({ ...entry })), consoleDropped: state.consoleDropped,
    failures: state.failures.map((entry) => ({ ...entry })),
    stages: state.stages.map((entry) => ({ ...entry })),
    // Each stage is bounded by the existing stage timeout below; no unbounded diagnostic promise is created.
    setup: {
      ...state.setup,
      ipc: { ...state.setup.ipc },
      pickerReceipt: state.setup.pickerReceipt ? { ...state.setup.pickerReceipt } : null,
    },
    ...(state.launch ? { launch: { ...state.launch, loader: { ...state.launch.loader } } } : {}),
    ...(state.startup ? { startup: cloneSnapshot(state.startup) } : {}),
  };
}

function safeSnippet(value: unknown, max = 160): string {
  if (typeof value !== "string") return "";
  return redactLongTokens(value).replace(/[\u0000-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim().slice(0, max);
}

function redactLongTokens(value: string): string {
  return value.replace(/[A-Za-z0-9_+/=-]{28,}/g, "[long-token]");
}

/**
 * Keep absolute path structure and the private basename visible (for executable/CLI diagnostics) while
 * redacting long path components that could resemble credentials/tokens. The synthetic paths here are
 * inside the temporary profile or the CI-installed CLI; no raw user files or secret values are read.
 */
function safePath(value: unknown, max = 200): string {
  if (typeof value !== "string") return "";
  const clean = value.replace(/[\u0000-\u001f\u007f]+/g, "").trim();
  if (!clean || !isAbsolute(clean)) return safeSnippet(clean, max);
  const parts = clean.split(/[\\/]+/).filter(Boolean);
  const clipped = parts.map((part) => {
    const redacted = part.replace(/[A-Za-z0-9_+=-]{28,}/g, "[long-token]");
    return redacted.length > 64 ? `${redacted.slice(0, 24)}…${redacted.slice(-16)}` : redacted;
  });
  const prefix = clean.startsWith(sep) ? sep : "";
  return `${prefix}${clipped.join(sep)}`.slice(0, max);
}

function emptyBridge(): NativeStartupBridge {
  return {
    present: false,
    appInfo: { ok: false, code: "bridge_missing", version: null, profile: null, platform: null, operations: 0, grantOperation: false },
    folderList: { ok: false, code: "bridge_missing", count: 0, ids: [], names: [] },
  };
}

function emptySetup(configured: boolean): NativeProjectSetupDiagnostics {
  return {
    stage: "idle", prepare: configured ? "pending" : "not_requested", pickerInstall: configured ? "pending" : "not_requested",
    folderBind: configured ? "pending" : "not_requested", prepareMs: null, pickerMs: null, bindMs: null,
    bindingReloaded: null, pickerReceipt: null, ipc: { appInfo: "not_probed", folderList: "not_probed" },
  };
}

function pickerReceiptSummary(value: unknown): NativeProjectSetupDiagnostics["pickerReceipt"] {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const schema = typeof raw.schema === "string" ? raw.schema.slice(0, 64) : null;
  const calls = typeof raw.calls === "number" && Number.isInteger(raw.calls) && raw.calls >= 0 ? raw.calls : 0;
  const openDirectoryCalls = typeof raw.openDirectoryCalls === "number" && Number.isInteger(raw.openDirectoryCalls) && raw.openDirectoryCalls >= 0 ? raw.openDirectoryCalls : 0;
  return {
    schema, calls, openDirectoryCalls,
    parentVerified: raw.parentVerified === true, selectedTargetVerified: raw.selectedTargetVerified === true,
  };
}

function applyBridgeProbe(state: NativeLifecycleState, probe: NativeStartupBridge): void {
  state.setup.ipc.appInfo = probe.present && probe.appInfo.ok ? "ok" : "failed";
  state.setup.ipc.folderList = probe.present && probe.folderList.ok ? "ok" : "failed";
}

function recordStage(state: NativeLifecycleState, entry: NativeLifecycleStage): void {
  if (state.stages.length >= 32) state.stages.shift();
  state.stages.push(entry);
}

function classifyStartup(snapshot: Omit<NativeStartupSnapshot, "summary">): string {
  const s = snapshot.selectors;
  if (s.rootChildren === 0 && !snapshot.bodyText && snapshot.readyState !== "complete") return "document-loading-empty";
  if (s.rootChildren === 0 && !snapshot.bodyText) return "document-empty";
  if (!snapshot.bridge.present) return "preload-bridge-missing";
  if (!snapshot.bridge.appInfo.ok) return "bridge-app-info-failed";
  if (!snapshot.bridge.folderList.ok) return "bridge-folder-list-failed";
  if (s.visibleMessageTextboxes > 0) return "message-visible";
  if (s.messageTextboxes > 0) return "message-present-hidden";
  if (s.composer > 0) return "composer-without-message";
  if (s.chat > 0) return "chat-without-composer";
  if (s.setupSections > 0) return "setup-without-composer";
  if (s.studioShell > 0) return "shell-without-chat";
  return "app-not-rendered";
}

function snapshotSummary(snapshot: NativeStartupSnapshot): string {
  const s = snapshot.selectors;
  const bridge = snapshot.bridge;
  const bridgeText = !bridge.present ? "missing" : bridge.appInfo.ok && bridge.folderList.ok ? "ok" : `err(${bridge.appInfo.code ?? bridge.folderList.code ?? "unknown"})`;
  const folderText = bridge.folderList.ok ? `count=${bridge.folderList.count}` : `err=${bridge.folderList.code ?? "unknown"}`;
  return (`title=${JSON.stringify(snapshot.title)} ready=${snapshot.readyState} phase=${snapshot.phase} ` +
    `root=${s.rootChildren} shell=${s.studioShell} chat=${s.chat} composer=${s.composer} ` +
    `message=${s.visibleMessageTextboxes}/${s.messageTextboxes} modes=${s.modeValues.join("|") || "none"} ` +
    `bridge=${bridgeText} folders=${folderText} ` +
    `bound=${JSON.stringify(snapshot.project.boundFolderId)}/${JSON.stringify(snapshot.project.boundFolderName)} ` +
    `selected=${JSON.stringify(snapshot.project.selectedFolder ?? "none")} ` +
    `folderMatch=${snapshot.project.selectedFolderMatchesBound} grantOp=${snapshot.project.grantOperation} ` +
    `body=${JSON.stringify(snapshot.bodyText)} summary=${snapshot.summary}`).slice(0, 520);
}

async function captureDomSnapshot(page: Page): Promise<NativeStartupDom> {
  return page.evaluate(() => {
    const text = (value: string | null | undefined, max: number): string => (value ?? "").replace(/\s+/g, " ").trim().slice(0, max);
    const root = document.getElementById("root");
    const messageNodes = [...document.querySelectorAll<HTMLElement>('textarea[aria-label="Message"], textarea[aria-label="Сообщение"]')];
    const visibleMessages = messageNodes.filter((el) => {
      const style = getComputedStyle(el);
      return el.getClientRects().length > 0 && style.display !== "none" && style.visibility !== "hidden";
    });
    const notices = [...document.querySelectorAll<HTMLElement>(".st-notice, .hc-validation, .qs-note")].slice(0, 3)
      .map((el) => text(el.textContent, 100)).filter(Boolean);
    const alerts = [...document.querySelectorAll<HTMLElement>('[role="alert"]')].slice(0, 3)
      .map((el) => text(el.textContent, 100)).filter(Boolean);
    const modeButtons = [...document.querySelectorAll<HTMLElement>(".hc-chip-mode")];
    const modeValues = [...new Set(modeButtons.map((el) => el.getAttribute("data-mode")).filter((value): value is string => Boolean(value)))].slice(0, 8);
    const body = (document.body?.innerText ?? "").replace(/\s+/g, " ").trim();
    let realCycles = false, accessMode: string | null = null, followupQueuePresent = false;
    try {
      realCycles = localStorage.getItem("sqwidix:cycles_real") === "true";
      accessMode = localStorage.getItem("sqwidix:shell_access_mode_v1");
      followupQueuePresent = localStorage.getItem("sqwidix:followup_queue_v1") !== null;
    } catch { /* Storage is optional in the diagnostic snapshot. */ }
    return {
      title: text(document.title, 120), readyState: document.readyState, lang: text(document.documentElement.lang, 20),
      protocol: location.protocol, bodyText: text(body, 220), bodyTruncated: body.length > 220,
      selectors: {
        rootChildren: root?.childElementCount ?? 0,
        studioShell: document.querySelectorAll(".studio-shell").length,
        chat: document.querySelectorAll(".hc-chat").length,
        composer: document.querySelectorAll(".hc-composer").length,
        composerTextareas: document.querySelectorAll(".hc-composer textarea").length,
        messageTextboxes: messageNodes.length,
        visibleMessageTextboxes: visibleMessages.length,
        projectPicker: document.querySelectorAll(".hc-composer-proj").length,
        selectedFolderLabel: text(document.querySelector(".hc-composer-proj .hc-folder")?.textContent, 80) || null,
        modeChips: modeButtons.length,
        modeValues,
        statusPill: text(document.querySelector(".hc-status-pill")?.textContent, 100) || null,
        notices,
        alerts,
        setupSections: document.querySelectorAll(".hc-setup").length,
        greeting: document.querySelectorAll(".hc-greeting").length,
        decideSlots: document.querySelectorAll(".hc-decide-slot").length,
      },
      storage: {
        realCycles, accessMode: accessMode === null ? null : text(accessMode, 20),
        followupQueuePresent,
      },
    };
  });
}

async function captureBridgeProbe(page: Page): Promise<NativeStartupBridge> {
  return page.evaluate(async () => {
    const api = (globalThis as unknown as { harnessDesktop?: { rpc?: (request: unknown) => Promise<unknown>; onEvent?: unknown } }).harnessDesktop;
    const present = typeof api?.rpc === "function" && typeof api?.onEvent === "function";
    const empty = {
      present: false,
      appInfo: { ok: false, code: "bridge_missing", version: null, profile: null, platform: null, operations: 0, grantOperation: false },
      folderList: { ok: false, code: "bridge_missing", count: 0, ids: [] as string[], names: [] as string[] },
    };
    if (!present || !api?.rpc) return empty;
    const rpc = async (request: unknown): Promise<{ ok?: unknown; data?: unknown; error?: { code?: unknown } }> => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        return await Promise.race([
          api.rpc!(request) as Promise<{ ok?: unknown; data?: unknown; error?: { code?: unknown } }>,
          new Promise<{ ok: false; error: { code: string } }>((resolveTimeout) => {
            timer = setTimeout(() => resolveTimeout({ ok: false, error: { code: "rpc_timeout" } }), 2_500);
          }),
        ]);
      } catch {
        return { ok: false, error: { code: "rpc_error" } };
      } finally {
        if (timer !== undefined) clearTimeout(timer);
      }
    };
    const appResponse = await rpc({ type: "app.info" });
    const folderResponse = await rpc({ type: "folder.list" });
    const appData = appResponse?.ok === true && appResponse.data && typeof appResponse.data === "object"
      ? appResponse.data as Record<string, unknown> : null;
    const operations = Array.isArray(appData?.operations) ? appData.operations.filter((item): item is string => typeof item === "string") : [];
    const folders = folderResponse?.ok === true && Array.isArray(folderResponse.data)
      ? folderResponse.data.filter((item): item is { id: string; name: string } => {
        const row = item as Record<string, unknown> | null;
        return !!row && typeof row.id === "string" && /^[0-9a-f-]{36}$/.test(row.id) && typeof row.name === "string";
      }).slice(0, 6) : [];
    return {
      present: true,
      appInfo: {
        ok: Boolean(appData),
        code: appData ? null : String((appResponse?.error as { code?: unknown } | undefined)?.code ?? "rpc_failed").slice(0, 40),
        version: typeof appData?.version === "string" ? appData.version.slice(0, 40) : null,
        profile: typeof appData?.profile === "string" ? appData.profile.slice(0, 20) : null,
        platform: typeof appData?.platform === "string" ? appData.platform.slice(0, 20) : null,
        operations: operations.length,
        grantOperation: operations.includes("cycle.grant"),
      },
      folderList: {
        ok: folderResponse?.ok === true && Array.isArray(folderResponse.data),
        code: folderResponse?.ok === true ? null : String((folderResponse?.error as { code?: unknown } | undefined)?.code ?? "rpc_failed").slice(0, 40),
        count: folders.length,
        ids: folders.map((folder) => folder.id.slice(0, 36)),
        names: folders.map((folder) => folder.name.slice(0, 80)),
      },
    };
  });
}

async function settleSnapshot<T>(task: Promise<T>, ms: number): Promise<T | undefined> {
  return withTimeout(task, ms, "renderer_timeout", "Startup diagnostic").catch(() => undefined);
}

function composeSnapshot(
  state: NativeLifecycleState,
  phase: NativeLifecyclePhase,
  dom: NativeStartupDom,
  bridge: NativeStartupBridge,
  project: { configured: boolean; cli: string; preparedCli?: string | null; expectedWorkspace?: string },
): NativeStartupSnapshot {
  const selectors = {
    ...dom.selectors,
    modeValues: dom.selectors.modeValues.map((value) => safeSnippet(value, 20)),
    statusPill: dom.selectors.statusPill ? safeSnippet(dom.selectors.statusPill, 100) || null : null,
    notices: dom.selectors.notices.map((value) => safeSnippet(value, 100)).filter(Boolean),
    alerts: dom.selectors.alerts.map((value) => safeSnippet(value, 100)).filter(Boolean),
  };
  const selectedFolderNode = dom.selectors.projectPicker > 0 ? dom.selectors.selectedFolderLabel : null;
  const selectedFolder = selectedFolderNode ? safeSnippet(selectedFolderNode, 80) || null : null;
  const boundNames = bridge.folderList.names.map((name) => safeSnippet(name, 80));
  const bridgeSanitized: NativeStartupBridge = {
    present: bridge.present,
    appInfo: { ...bridge.appInfo, code: bridge.appInfo.code ? safeSnippet(bridge.appInfo.code, 40) || null : null },
    folderList: {
      ...bridge.folderList,
      code: bridge.folderList.code ? safeSnippet(bridge.folderList.code, 40) || null : null,
      ids: bridge.folderList.ids,
      names: boundNames,
    },
  };
  const bodyText = safeSnippet(dom.bodyText, 220);
  const expectedName = project.expectedWorkspace ? basename(project.expectedWorkspace) : undefined;
  const boundIndex = expectedName !== undefined
    ? boundNames.findIndex((name) => name === expectedName)
    : bridgeSanitized.folderList.count > 0 ? 0 : -1;
  const boundFolderId = boundIndex >= 0 ? bridgeSanitized.folderList.ids[boundIndex] ?? null : null;
  const boundFolderName = boundIndex >= 0 ? boundNames[boundIndex] ?? null : null;
  const base = {
    atMs: Date.now() - state.startedAt,
    phase,
    title: safeSnippet(dom.title, 120),
    readyState: safeSnippet(dom.readyState, 20),
    lang: safeSnippet(dom.lang, 20),
    protocol: safeSnippet(dom.protocol, 12),
    bodyText,
    bodyTruncated: dom.bodyTruncated,
    selectors,
    bridge: bridgeSanitized,
    project: {
      configured: project.configured,
      cli: safePath(project.cli, 160),
      preparedCli: project.preparedCli ? safePath(project.preparedCli, 160) : null,
      selectedFolder,
      selectedFolderMatchesBound: Boolean(selectedFolder && boundNames.includes(selectedFolder)),
      boundFolderCount: bridge.folderList.count,
      boundFolderId,
      boundFolderName,
      grantOperation: bridge.appInfo.grantOperation,
    },
    storage: { ...dom.storage, accessMode: dom.storage.accessMode ? safeSnippet(dom.storage.accessMode, 20) || null : null },
    errors: {
      pageErrorCount: state.console.filter((entry) => entry.source === "renderer" && entry.type === "pageerror").length,
      lastPageError: state.console.filter((entry) => entry.source === "renderer" && entry.type === "pageerror").at(-1)?.text ?? null,
    },
  };
  const withSummary = { ...base, summary: "" };
  const summary = classifyStartup(withSummary);
  return { ...base, summary };
}

async function withTimeout<T>(promise: Promise<T>, ms: number, code: NativeLifecycleFailure, label: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new NativeElectronRuntimeError(code, `${label} did not complete within ${ms}ms`)), ms);
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

async function waitOutcome<T>(promise: Promise<T>, ms: number): Promise<{ state: "settled"; value: T } | { state: "timeout" }> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise.then((value) => ({ state: "settled" as const, value })),
      new Promise<{ state: "timeout" }>((resolveTimeout) => {
        timer = setTimeout(() => resolveTimeout({ state: "timeout" }), ms);
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

function reportDiagnostics(state: NativeLifecycleState): void {
  if (state.cleanup.issues.length === 0 && state.failures.length === 0 && !state.cleanup.forcedTermination) return;
  const d = diagnosticsOf(state);
  try {
    const failedPhase = d.failures[0]?.phase ?? "none";
    const startup = d.startup;
    console.error(
      `[sqwidix-native-lifecycle] phase=${d.phase} failedAt=${failedPhase} elapsedMs=${d.elapsedMs} pid=${d.process.pid ?? "none"} ` +
      `exitCode=${d.process.exitCode ?? "null"} signal=${d.process.signalCode ?? "none"} ` +
      `graceful=${d.cleanup.gracefulClose ?? "none"} forced=${d.cleanup.forcedTermination} ` +
      `signals=${d.cleanup.signals.join(",") || "none"} profileRemoved=${d.cleanup.profileRemoved} ` +
      `issues=${d.cleanup.issues.length} failures=${d.failures.map((entry) => `${entry.phase}:${entry.code}`).join(",") || "none"} ` +
      `console=${d.console.length}` +
      (startup ? ` startupSummary=${startup.summary} title=${JSON.stringify(startup.title)} ready=${startup.readyState} ` +
        `message=${startup.selectors.visibleMessageTextboxes}/${startup.selectors.messageTextboxes} ` +
        `composer=${startup.selectors.composer} folders=${startup.bridge.folderList.count} bridge=${startup.bridge.present}` : " startupSummary=none") +
      ` setup=${d.setup.stage} prepare=${d.setup.prepare} pickerInstall=${d.setup.pickerInstall} folderBind=${d.setup.folderBind} ` +
      `ipc=${d.setup.ipc.appInfo}/${d.setup.ipc.folderList} reloaded=${String(d.setup.bindingReloaded)} ` +
      `pickerReceipt=${d.setup.pickerReceipt ? `${d.setup.pickerReceipt.calls}/${d.setup.pickerReceipt.openDirectoryCalls}` : "none"} ` +
      `loader=${d.launch?.loader.version ?? "unknown"} stages=${d.stages.slice(-6).map((entry) => `${entry.name}:${entry.outcome}:${entry.elapsedMs}ms`).join(",") || "none"}`,
    );
  } catch { /* reporting must not throw */ }
}

async function runStage<T>(
  state: NativeLifecycleState, phase: NativeLifecyclePhase, timeoutCode: NativeLifecycleFailure,
  label: string, ms: number, task: () => Promise<T>,
): Promise<T> {
  const started = Date.now();
  state.phase = phase;
  try {
    const value = await withTimeout(Promise.resolve().then(task), ms, timeoutCode, label);
    recordStage(state, { name: label.slice(0, 80), outcome: "ok", elapsedMs: Date.now() - started, code: null });
    return value;
  } catch (error) {
    const timedOut = error instanceof Error && (error.name === "TimeoutError" || /timeout[^\n]*exceeded/i.test(error.message));
    const errorCode: NativeLifecycleFailure = timeoutCode === "project_setup_failed" ? "project_setup_failed" : "stage_failed";
    const wrapped = error instanceof NativeElectronRuntimeError ? error
      : new NativeElectronRuntimeError(timedOut ? timeoutCode : errorCode, `${label}: ${errorText(error)}`, error);
    addFailure(state, phase, wrapped.code, wrapped.message);
    recordStage(state, { name: label.slice(0, 80), outcome: timedOut ? "timeout" : "failed", elapsedMs: Date.now() - started, code: wrapped.code });
    throw wrapped;
  }
}

async function isExecutableFile(path: string): Promise<boolean> {
  try {
    return (await stat(path)).isFile() && (await access(path, constants.X_OK), true);
  } catch {
    return false;
  }
}

async function hasPinnedCli(): Promise<boolean> {
  try {
    return (await lstat("/bin/false")).isFile() && (await access("/bin/false", constants.X_OK), true);
  } catch {
    return false;
  }
}

async function resolveElectronExecutable(): Promise<string> {
  let candidate: unknown = process.env.SQWIDIX_E2E_ELECTRON;
  if (!candidate) {
    try {
      candidate = createRequire(import.meta.url)("electron");
    } catch {
      fail("electron_missing", "Electron package is required (pinned devDependency or SQWIDIX_E2E_ELECTRON)");
    }
  }
  if (typeof candidate !== "string" || !candidate || !isAbsolute(candidate)) {
    fail("electron_missing", "Electron executable path must be an absolute path");
  }
  if (!(await isExecutableFile(candidate))) fail("electron_missing", "Electron executable is missing or not executable");
  return candidate;
}

async function resolvePlaywrightLoader(): Promise<NativeLoaderIdentity> {
  try {
    const require = createRequire(import.meta.url);
    const fromTest = createRequire(require.resolve("@playwright/test/package.json"));
    const fromPlaywright = createRequire(fromTest.resolve("playwright/package.json"));
    const corePackage = fromPlaywright.resolve("playwright-core/package.json");
    const loader = join(dirname(corePackage), "lib", "server", "electron", "loader.js");
    if (!existsSync(loader)) fail("playwright_missing", "Playwright Electron loader is missing; install pinned devDependencies");
    let version: string | null = null;
    try {
      const parsed = JSON.parse(await readFile(corePackage, "utf8")) as { version?: unknown };
      if (typeof parsed.version === "string" && parsed.version.trim()) version = parsed.version.trim().slice(0, 40);
    } catch { /* version is diagnostic only; loader existence is the hard requirement */ }
    return { path: loader, version, preloadFlag: "-r" };
  } catch (error) {
    if (error instanceof NativeElectronRuntimeError) throw error;
    fail("playwright_missing", "Playwright Electron loader could not be resolved; install pinned devDependencies");
  }
}

/** Playwright starts Electron detached on POSIX; only signal that group when /proc confirms pgid === pid. */
async function scopedProcessGroup(child: ChildProcess): Promise<number | undefined> {
  const pid = child.pid;
  if (process.platform !== "linux" || !pid || !Number.isInteger(pid) || pid <= 1) return undefined;
  try {
    const statText = await readFile(`/proc/${pid}/stat`, "utf8");
    const end = statText.lastIndexOf(")");
    if (end < 0) return undefined;
    const pgid = Number(statText.slice(end + 2).trim().split(/\s+/)[2]);
    return Number.isInteger(pgid) && pgid === pid ? pgid : undefined;
  } catch {
    return undefined;
  }
}

function groupAlive(pgid: number): boolean {
  try {
    process.kill(-pgid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code !== "ESRCH";
  }
}

function stillAlive(child: ChildProcess | undefined, pgid: number | undefined): boolean {
  if (!child) return false;
  const mainAlive = child.exitCode === null && child.signalCode === null;
  return mainAlive || (pgid !== undefined && groupAlive(pgid));
}

function sendSignal(child: ChildProcess, pgid: number | undefined, signal: NodeJS.Signals): string {
  try {
    if (pgid !== undefined) {
      if (!groupAlive(pgid)) return "already_gone";
      process.kill(-pgid, signal);
      return "sent";
    }
    if (child.exitCode !== null || child.signalCode !== null) return "already_gone";
    return child.kill(signal) ? "sent" : "signal rejected";
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "ESRCH" ? "already_gone" : errorText(error);
  }
}

async function waitGone(child: ChildProcess, pgid: number | undefined, ms: number): Promise<boolean> {
  const deadline = Date.now() + ms;
  for (;;) {
    if (!stillAlive(child, pgid)) return true;
    if (Date.now() >= deadline) return false;
    await new Promise<void>((resolveTimer) => setTimeout(resolveTimer, 50));
  }
}

async function forceTermination(child: ChildProcess | undefined, pgid: number | undefined, state: NativeLifecycleState): Promise<void> {
  if (!child) {
    state.cleanup.exitConfirmed = false;
    return;
  }
  if (!stillAlive(child, pgid)) {
    state.cleanup.exitConfirmed = true;
    return;
  }
  for (const [signal, ms] of [["SIGTERM", LIMITS.terminate], ["SIGKILL", LIMITS.kill]] as const) {
    const result = sendSignal(child, pgid, signal);
    if (result === "sent") {
      state.cleanup.forcedTermination = true;
      state.cleanup.signals.push(signal);
    } else if (result !== "already_gone") addIssue(state, `${signal} failed: ${result}`);
    if (await waitGone(child, pgid, ms)) break;
  }
  state.cleanup.exitConfirmed = !stillAlive(child, pgid);
  if (!state.cleanup.exitConfirmed) addIssue(state, "Electron process tree was still alive after bounded termination");
}

async function closeAndClean(
  application: ElectronApplication | undefined, child: ChildProcess | undefined, state: NativeLifecycleState,
  extraCleanup?: () => void | Promise<void>,
): Promise<void> {
  if (state.cleanup.started) return;
  state.cleanup.started = true;
  state.phase = "closing";
  try {
    if (application) {
      state.cleanup.gracefulClose = "pending";
      state.cleanup.scopedProcessGroup = state.pgid !== undefined;
      const close = Promise.resolve().then(() => application.close()).then(
        () => ({ ok: true as const }), (error: unknown) => ({ ok: false as const, error: errorText(error) }),
      );
      const first = await waitOutcome(close, LIMITS.gracefulClose);
      if (first.state === "timeout") {
        state.cleanup.gracefulClose = "timeout";
        addIssue(state, `graceful app.close() exceeded ${LIMITS.gracefulClose}ms`);
      } else if (first.value.ok) state.cleanup.gracefulClose = "closed";
      else {
        state.cleanup.gracefulClose = "error";
        addIssue(state, `app.close() failed: ${first.value.error}`);
      }
      if (state.cleanup.gracefulClose !== "closed" || stillAlive(child, state.pgid)) {
        state.phase = "terminating";
        await forceTermination(child, state.pgid, state);
        const after = await waitOutcome(close, LIMITS.settle);
        if (after.state === "timeout") addIssue(state, `app.close() unsettled ${LIMITS.settle}ms after termination`);
        else if (!after.value.ok) addIssue(state, `app.close() failed after termination: ${after.value.error}`);
      } else state.cleanup.exitConfirmed = Boolean(child);
    }
    state.phase = "profile_cleanup";
    if (extraCleanup) {
      try {
        await withTimeout(Promise.resolve().then(extraCleanup), LIMITS.projectCleanup, "cleanup_timeout", "Project cleanup");
      } catch (error) {
        addIssue(state, `project cleanup: ${errorText(error)}`);
      }
    }
    if (state.root) {
      try {
        await withTimeout(rm(state.root, { recursive: true, force: true, maxRetries: 2 }), LIMITS.remove, "cleanup_timeout", "Private profile removal");
        state.cleanup.profileRemoved = !existsSync(state.root);
        if (!state.cleanup.profileRemoved) addIssue(state, "Private profile directory remained after rm");
      } catch (error) {
        state.cleanup.profileRemoved = !existsSync(state.root);
        addIssue(state, errorText(error));
      }
    } else state.cleanup.profileRemoved = true;
  } catch (error) {
    addIssue(state, errorText(error));
  } finally {
    state.phase = !state.cleanup.profileRemoved || (Boolean(child) && !state.cleanup.exitConfirmed) ? "cleanup_failed" : "cleaned";
    reportDiagnostics(state);
  }
}

/**
 * Launch the first-party Sqwidix Electron app with a private profile under a fresh temp root.
 * `appDirectory` is the first-party harness-app root (the package.json directory, not a URL).
 * Launch, probes and shutdown are bounded and typed; nothing is skipped.
 */
export async function launchIsolatedElectron(appDirectory: string, options: LaunchIsolatedElectronOptions = {}): Promise<IsolatedElectron> {
  const state: NativeLifecycleState = {
    phase: "preflight", startedAt: Date.now(),
    cleanup: { started: false, gracefulClose: null, forcedTermination: false, scopedProcessGroup: false, signals: [],
      exitConfirmed: false, profileRemoved: false, issues: [] },
    console: [], consoleDropped: 0, failures: [], stages: [], setup: emptySetup(false),
  };
  let root: string | undefined;
  let application: ElectronApplication | undefined;
  let child: ChildProcess | undefined;
  let projectCleanup: (() => void | Promise<void>) | undefined;
  let bindingFolder: { id?: string; name?: string } | undefined;
  let preparedCli: string | undefined;
  let handedOff = false;
  let primaryError: NativeElectronRuntimeError | undefined;
  try {
    if (process.platform === "win32") fail("unsupported_platform", "Native isolated profiles require POSIX semantics");
    if (options.project && options.bootstrap) fail("project_setup_failed", "Pass either a project provision or the bootstrap API, not both");
    if (typeof appDirectory !== "string" || !appDirectory.trim() || appDirectory.includes("\0")) {
      fail("invalid_app_directory", "appDirectory must name the first-party harness-app directory");
    }
    let appDir: string;
    try {
      appDir = await realpath(resolve(appDirectory));
    } catch {
      fail("invalid_app_directory", "appDirectory does not resolve to the first-party harness-app directory");
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(await readFile(join(appDir, "package.json"), "utf8"));
    } catch {
      fail("invalid_app_directory", "appDirectory must contain the first-party package.json");
    }
    const meta = parsed as { name?: unknown; version?: unknown; main?: unknown } | null;
    if (!meta || meta.name !== "sqwidix-desktop" || meta.main !== "dist/main/index.cjs" || typeof meta.version !== "string" || !meta.version) {
      fail("invalid_app_directory", "appDirectory must be the first-party Sqwidix desktop app");
    }
    const appVersion = meta.version;
    const rendererEntry = join(appDir, "dist", "renderer", "index.html");
    for (const entry of [join(appDir, "dist", "main", "index.cjs"), join(appDir, "dist", "preload", "index.cjs"), rendererEntry]) {
      if (!(await stat(entry).then((value) => value.isFile()).catch(() => false))) {
        fail("build_missing", `Missing first-party Electron build file ${relative(appDir, entry)}; run pnpm build`);
      }
    }
    if (process.platform === "linux" && !process.env.DISPLAY && !process.env.WAYLAND_DISPLAY) {
      fail("display_missing", "No DISPLAY or WAYLAND_DISPLAY; run native Electron tests under xvfb-run -a");
    }
    const executablePath = await resolveElectronExecutable();
    const loader = await resolvePlaywrightLoader();
    root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-native-electron-"));
    await chmod(root, 0o700);
    state.root = root;
    const env: Record<string, string> = {};
    for (const name of ["PATH", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "LANG", "LC_ALL", "USER", "LOGNAME"]) {
      const value = process.env[name];
      if (value) env[name] = value;
    }
    for (const [name, leaf] of Object.entries({
      HOME: "home", USERPROFILE: "home", XDG_CONFIG_HOME: "config", XDG_CACHE_HOME: "cache",
      XDG_DATA_HOME: "data", XDG_STATE_HOME: "state", XDG_RUNTIME_DIR: "run", TMPDIR: "tmp",
    })) {
      env[name] = join(root, leaf);
      await mkdir(env[name]!, { recursive: true, mode: 0o700 });
      await chmod(env[name]!, 0o700);
    }
    const userData = join(root, "userdata");
    await mkdir(userData, { recursive: true, mode: 0o700 });
    await chmod(userData, 0o700);
    state.launch = { executable: executablePath, appDirectory: appDir, userData, loader: { ...loader } };
    env.NO_PROXY = env.no_proxy = "127.0.0.1,localhost";
    env.SQWIDIX_OWNER_API_BASE = "https://127.0.0.1:1";
    const projectConfiguredInitial = Boolean(options.project || options.bootstrap);
    state.setup = emptySetup(projectConfiguredInitial);
    let provision: NativeProjectProvision | undefined;
    if (options.project && typeof options.project === "function") {
      const bootstrap = options.project;
      state.setup.stage = "prepare";
      const started = Date.now();
      try {
        provision = await runStage(state, "project_setup", "project_setup_failed", "Project bootstrap", LIMITS.projectSetup, () =>
          Promise.resolve(bootstrap({ appDirectory: appDir, root: root!, home: env.HOME!, xdgConfigHome: env.XDG_CONFIG_HOME! })));
        state.setup.prepare = "ok";
        state.setup.prepareMs = Date.now() - started;
      } catch (error) {
        state.setup.prepare = "failed";
        state.setup.prepareMs = Date.now() - started;
        throw error;
      }
    } else {
      provision = options.project;
    }
    if (options.bootstrap) {
      const bootstrap = options.bootstrap;
      if (typeof bootstrap.prepareNativeProject !== "function") {
        state.setup.prepare = "failed";
        fail("project_setup_failed", "Native project bootstrap is missing prepareNativeProject");
      }
      if (options.bootstrapCli !== undefined) {
        if (typeof options.bootstrapCli !== "string" || !isAbsolute(options.bootstrapCli) || !(await isExecutableFile(options.bootstrapCli))) {
          state.setup.prepare = "failed";
          fail("project_setup_failed", "bootstrapCli must be an absolute executable path");
        }
      }
      state.phase = "project_setup";
      state.setup.stage = "prepare";
      const prepareStarted = Date.now();
      let prepared: NativeProjectLike | undefined;
      try {
        prepared = await runStage(state, "project_setup", "project_setup_failed", "Project prepare", LIMITS.projectSetup, () =>
          bootstrap.prepareNativeProject({
            root: root!,
            ...(options.bootstrapCli !== undefined ? { cli: options.bootstrapCli } : {}),
          })) as NativeProjectLike | undefined;
        state.setup.prepare = "ok";
        state.setup.prepareMs = Date.now() - prepareStarted;
      } catch (error) {
        state.setup.prepare = "failed";
        state.setup.prepareMs = Date.now() - prepareStarted;
        throw error;
      }
      if (!prepared || typeof prepared.workspace !== "string" || !prepared.workspace) {
        state.setup.prepare = "failed";
        fail("project_setup_failed", "Native project bootstrap did not return the private workspace");
      }
      const project = prepared;
      if (typeof project.cli !== "string" || !isAbsolute(project.cli) || !(await isExecutableFile(project.cli))) {
        state.setup.prepare = "failed";
        fail("project_setup_failed", "Native project bootstrap did not produce an executable private CLI");
      }
      preparedCli = project.cli;
      provision = {
        workspace: typeof project.workspace === "string" ? project.workspace : undefined,
        // Trust was prepared through the real private CLI; the app itself keeps pinned /bin/false isolation.
        cleanup: project.cleanup,
        ...(bootstrap.installNativeProjectPicker ? {
          configureWindow: async (application: ElectronApplication) => {
            await bootstrap.installNativeProjectPicker!(application, project);
          },
        } : {}),
        ...(bootstrap.bindNativeProject ? {
          bind: async (application: ElectronApplication, page: Page) => {
            const binding = await bootstrap.bindNativeProject!(application, page, project) as NativeProjectBindingLike | undefined;
            state.setup.bindingReloaded = binding?.reloaded === true;
            state.setup.pickerReceipt = pickerReceiptSummary(binding?.pickerReceipt);
            const folder = binding?.folder;
            if (folder && typeof folder.id === "string" && /^[0-9a-f-]{36}$/.test(folder.id)) {
              bindingFolder = {
                id: folder.id,
                ...(typeof folder.name === "string" ? { name: safeSnippet(folder.name, 80) } : {}),
              };
            }
            await settleSnapshot(page.waitForLoadState("domcontentloaded", { timeout: LIMITS.load }), LIMITS.load + 500);
          },
        } : {}),
      };
    }
    const projectConfigured = Boolean(provision);
    if (!projectConfigured) state.setup = emptySetup(false);
    else {
      if (!provision?.configureWindow) state.setup.pickerInstall = "not_requested";
      if (!provision?.bind) state.setup.folderBind = "not_requested";
    }
    let projectCli = DEFAULT_CLI;
    let expectedWorkspace: string | undefined;
    if (provision) {
      projectCleanup = provision.cleanup;
      if (provision.cli !== undefined) {
        if (typeof provision.cli !== "string" || !isAbsolute(provision.cli) || !(await isExecutableFile(provision.cli))) {
          fail("project_setup_failed", "Project bootstrap CLI must be an absolute executable path");
        }
        projectCli = provision.cli;
        preparedCli = provision.cli;
      }
      if (provision.workspace !== undefined) {
        if (typeof provision.workspace !== "string" || !isAbsolute(provision.workspace) ||
            !(await stat(provision.workspace).then((value) => value.isDirectory()).catch(() => false))) {
          fail("project_setup_failed", "Project bootstrap workspace must be an existing absolute directory");
        }
        expectedWorkspace = provision.workspace;
      }
    }
    if (projectCli === DEFAULT_CLI) {
      if (!(await hasPinnedCli())) fail("cli_missing", "Pinned isolated CLI /bin/false is missing or not executable");
    } else if (!(await isExecutableFile(projectCli))) {
      fail("project_setup_failed", "Project bootstrap CLI is missing or not executable");
    }
    env.SQWIDIX_CLI = projectCli;
    const projectMeta = { configured: projectConfigured, cli: projectCli, preparedCli: preparedCli ?? null, expectedWorkspace };

    state.phase = "launch";
    let app: ElectronApplication;
    try {
      app = await _electron.launch({
        executablePath,
        args: [loader.preloadFlag, loader.path, "--lang=en-US", "--disable-background-networking", "--disable-setuid-sandbox", `--user-data-dir=${userData}`, appDir],
        cwd: appDir, env, chromiumSandbox: true, timeout: 20_000,
      });
    } catch (error) {
      const timedOut = error instanceof Error && (error.name === "TimeoutError" || /timeout[^\n]*exceeded/i.test(error.message));
      const wrapped = new NativeElectronRuntimeError(timedOut ? "launch_timeout" : "launch_failed", `Electron launch: ${errorText(error)}`, error);
      addFailure(state, "launch", wrapped.code, wrapped.message);
      throw wrapped;
    }
    application = app;
    child = app.process();
    state.child = child;
    if (!child || typeof child.pid !== "number" || child.pid <= 1) {
      fail("runtime_mismatch", "ElectronApplication.process() did not expose the launched child process");
    }
    state.pgid = await scopedProcessGroup(child);
    app.on("console", (message) => {
      try { addConsole(state, "main", message.type(), message.text()); } catch { /* diagnostics must not throw */ }
    });
    const main = await runStage(state, "main_inspect", "main_timeout", "Electron main inspection", LIMITS.main, () => app.evaluate(({ app: electronApp }) => ({
      name: electronApp.getName(),
      appVersion: electronApp.getVersion(),
      appPath: electronApp.getAppPath(),
      userData: electronApp.getPath("userData"),
      home: electronApp.getPath("home"),
      electronVersion: process.versions.electron ?? "",
      chromeVersion: process.versions.chrome ?? "",
      executable: process.execPath,
      pid: process.pid,
      environment: {
        HOME: process.env.HOME ?? "",
        XDG_CONFIG_HOME: process.env.XDG_CONFIG_HOME ?? "",
        XDG_RUNTIME_DIR: process.env.XDG_RUNTIME_DIR ?? "",
        TMPDIR: process.env.TMPDIR ?? "",
        SQWIDIX_CLI: process.env.SQWIDIX_CLI ?? "",
        SQWIDIX_OWNER_API_BASE: process.env.SQWIDIX_OWNER_API_BASE ?? "",
      },
    })));
    const mainAppPath = await realpath(main.appPath).catch(() => "");
    const mainExecutable = await realpath(main.executable).catch(() => "");
    const expectedExecutable = await realpath(executablePath).catch(() => executablePath);
    if (main.pid !== child.pid) fail("runtime_mismatch", "Electron main pid does not match ElectronApplication.process()");
    if (main.name !== "Sqwidix" || mainAppPath !== appDir || main.appVersion !== appVersion) {
      fail("runtime_mismatch", "Electron main did not load the real first-party Sqwidix app directory");
    }
    if (!main.electronVersion || mainExecutable !== expectedExecutable) {
      fail("runtime_mismatch", "Electron main did not report the resolved Electron runtime");
    }
    const profileRelative = relative(root, main.userData);
    if (!profileRelative || profileRelative === ".." || profileRelative.startsWith(`..${sep}`) || isAbsolute(profileRelative) || main.home !== env.HOME) {
      fail("profile_escape", "Electron main data must stay inside the temporary isolated profile");
    }
    if (main.environment.HOME !== env.HOME || main.environment.XDG_CONFIG_HOME !== env.XDG_CONFIG_HOME ||
        main.environment.XDG_RUNTIME_DIR !== env.XDG_RUNTIME_DIR || main.environment.TMPDIR !== env.TMPDIR) {
      fail("profile_escape", "Electron main did not inherit the temporary HOME/XDG/TMP environment");
    }
    if (main.environment.SQWIDIX_CLI !== projectCli || main.environment.SQWIDIX_OWNER_API_BASE !== "https://127.0.0.1:1") {
      fail("runtime_mismatch", "Isolated main must inherit the configured CLI and the unreachable owner endpoint");
    }
    if (provision?.configureWindow) {
      const configureWindow = provision.configureWindow;
      state.setup.stage = "picker_install";
      const started = Date.now();
      try {
        await runStage(state, "project_setup", "project_setup_failed", "Project window configuration", LIMITS.projectSetup, () => configureWindow(app));
        state.setup.pickerInstall = "ok";
        state.setup.pickerMs = Date.now() - started;
      } catch (error) {
        state.setup.pickerInstall = "failed";
        state.setup.pickerMs = Date.now() - started;
        throw error;
      }
    }

    const page = await runStage(state, "window", "window_timeout", "First Electron window", LIMITS.window, () => app.firstWindow({ timeout: LIMITS.window }));
    page.on("console", (message) => {
      try { addConsole(state, "renderer", message.type(), message.text()); } catch { /* diagnostics must not throw */ }
    });
    page.on("pageerror", (error) => addConsole(state, "renderer", "pageerror", errorText(error)));
    await runStage(state, "window", "renderer_timeout", "Renderer domcontentloaded", LIMITS.load, () => page.waitForLoadState("domcontentloaded", { timeout: LIMITS.load }));
    state.phase = "bridge_probe";
    let bridgeProbe = await settleSnapshot(captureBridgeProbe(page), LIMITS.bridgeProbe) ?? emptyBridge();
    applyBridgeProbe(state, bridgeProbe);
    if (provision?.bind) {
      if (!bridgeProbe.present) {
        const bridgeDeadline = Date.now() + LIMITS.bridgeProbe;
        while (!bridgeProbe.present && Date.now() < bridgeDeadline) {
          await new Promise<void>((resolveWait) => setTimeout(resolveWait, 200));
          bridgeProbe = await settleSnapshot(captureBridgeProbe(page), LIMITS.snapshot) ?? bridgeProbe;
        }
      }
      const bindProject = provision.bind;
      state.setup.stage = "folder_bind";
      const started = Date.now();
      try {
        await runStage(state, "project_setup", "project_setup_failed", "Project folder binding", LIMITS.projectSetup, () => bindProject(app, page));
        state.setup.folderBind = "ok";
        state.setup.bindMs = Date.now() - started;
      } catch (error) {
        state.setup.folderBind = "failed";
        state.setup.bindMs = Date.now() - started;
        throw error;
      }
      bridgeProbe = await settleSnapshot(captureBridgeProbe(page), LIMITS.bridgeProbe) ?? bridgeProbe;
      applyBridgeProbe(state, bridgeProbe);
    }
    if (projectConfigured) {
      state.phase = "project_setup";
      state.setup.stage = "bound_check";
      const expectedName = expectedWorkspace ? basename(expectedWorkspace) : undefined;
      const projectMatches = (probe: NativeStartupBridge): boolean =>
        probe.folderList.ok && probe.folderList.count > 0 &&
        (expectedName === undefined || probe.folderList.names.includes(expectedName)) &&
        (!bindingFolder?.id || probe.folderList.ids.includes(bindingFolder.id));
      const boundStarted = Date.now();
      const deadline = Date.now() + 4_000;
      while (!projectMatches(bridgeProbe) && Date.now() < deadline) {
        await new Promise<void>((resolveWait) => setTimeout(resolveWait, 200));
        bridgeProbe = await settleSnapshot(captureBridgeProbe(page), LIMITS.snapshot) ?? bridgeProbe;
      }
      applyBridgeProbe(state, bridgeProbe);
      if (!projectMatches(bridgeProbe)) {
        const dom = await settleSnapshot(captureDomSnapshot(page), LIMITS.snapshot);
        if (dom) state.startup = composeSnapshot(state, "project_setup", dom, bridgeProbe, projectMeta);
        const detail = state.startup ? snapshotSummary(state.startup) : "startup diagnostic unavailable";
        const bindingNote = bindingFolder?.id ? ` bindingFolder=${bindingFolder.id}` : "";
        const message = `Native project folder is not bound: ${detail}${bindingNote}`.slice(0, 760);
        addFailure(state, "project_setup", "project_setup_failed", message);
        recordStage(state, { name: "Project folder bound check", outcome: "failed", elapsedMs: Date.now() - boundStarted, code: "project_setup_failed" });
        throw new NativeElectronRuntimeError("project_setup_failed", message);
      }
      recordStage(state, { name: "Project folder bound check", outcome: "ok", elapsedMs: Date.now() - boundStarted, code: null });
      applyBridgeProbe(state, bridgeProbe);
      if (state.setup.folderBind === "not_requested" || state.setup.folderBind === "pending") state.setup.folderBind = "ok";
    }
    if (projectConfigured) state.setup.stage = "done";
    let lastDom = await settleSnapshot(captureDomSnapshot(page), LIMITS.snapshot);
    if (lastDom) state.startup = composeSnapshot(state, "composer", lastDom, bridgeProbe, projectMeta);
    page.setDefaultTimeout(10_000);
    state.phase = "composer";
    let composerDone = false;
    const composerWait = page.getByRole("textbox", { name: /^(Message|Сообщение)$/ })
      .waitFor({ state: "visible", timeout: LIMITS.editor }).finally(() => { composerDone = true; });
    const poller = (async () => {
      while (!composerDone) {
        const dom = await settleSnapshot(captureDomSnapshot(page), 700);
        if (dom) {
          lastDom = dom;
          if (!composerDone) state.startup = composeSnapshot(state, "composer", dom, bridgeProbe, projectMeta);
        }
        if (composerDone) break;
        await new Promise<void>((resolveWait) => setTimeout(resolveWait, 350));
      }
    })().catch(() => {});
    const composerStarted = Date.now();
    try {
      await withTimeout(composerWait, LIMITS.editor, "renderer_timeout", "Rendered composer");
      recordStage(state, { name: "Rendered composer", outcome: "ok", elapsedMs: Date.now() - composerStarted, code: null });
    } catch (error) {
      const finalDom = await settleSnapshot(captureDomSnapshot(page), LIMITS.snapshot) ?? lastDom;
      const finalBridge = await settleSnapshot(captureBridgeProbe(page), LIMITS.bridgeProbe) ?? bridgeProbe;
      applyBridgeProbe(state, finalBridge);
      if (finalDom) state.startup = composeSnapshot(state, "composer", finalDom, finalBridge, projectMeta);
      const timedOut = error instanceof Error && (error.name === "TimeoutError" || /timeout[^\n]*exceeded/i.test(error.message));
      const code = error instanceof NativeElectronRuntimeError ? error.code : timedOut ? "renderer_timeout" : "launch_failed";
      const base = error instanceof NativeElectronRuntimeError ? error.message
        : timedOut ? `Rendered composer did not complete within ${LIMITS.editor}ms` : `Rendered composer: ${errorText(error)}`;
      const detail = state.startup ? snapshotSummary(state.startup) : "startup diagnostic unavailable";
      const message = `${base}; ${detail}`.slice(0, 760);
      addFailure(state, "composer", code, message);
      recordStage(state, { name: "Rendered composer", outcome: timedOut ? "timeout" : "failed", elapsedMs: Date.now() - composerStarted, code });
      throw new NativeElectronRuntimeError(code, message, error);
    } finally {
      composerDone = true;
      await Promise.race([poller, new Promise<void>((resolveWait) => setTimeout(resolveWait, 1000))]);
    }
    const readyDom = await settleSnapshot(captureDomSnapshot(page), LIMITS.snapshot);
    if (readyDom) {
      lastDom = readyDom;
      state.startup = composeSnapshot(state, "composer", readyDom, bridgeProbe, projectMeta);
    }
    const renderer = await runStage(state, "renderer_ready", "renderer_timeout", "Renderer bridge probe", LIMITS.renderer, () => page.evaluate(async () => {
      const runtime = globalThis as unknown as {
        harnessDesktop?: { rpc?: (request: unknown) => Promise<unknown>; onEvent?: unknown };
      };
      const api = runtime.harnessDesktop;
      const bridgeReady = typeof api?.rpc === "function" && typeof api?.onEvent === "function";
      let response: unknown = null;
      if (bridgeReady && api?.rpc) {
        try {
          response = await api.rpc({ type: "app.info" });
        } catch (error) {
          response = { ok: false, error: error instanceof Error ? error.message : String(error) };
        }
      }
      return {
        protocol: location.protocol, href: location.href, userAgent: navigator.userAgent, bridgeReady,
        nodeGlobalsHidden: !Reflect.has(globalThis, "require") && !Reflect.has(globalThis, "process"), response,
      };
    }));
    let rendererFile = "";
    try {
      rendererFile = fileURLToPath(renderer.href);
    } catch {
      fail("runtime_mismatch", "Electron renderer URL is not a local file URL");
    }
    if (renderer.protocol !== "file:" || rendererFile !== rendererEntry) {
      fail("runtime_mismatch", "Electron renderer is not the first-party built index.html for appDirectory");
    }
    if (!renderer.bridgeReady || !renderer.nodeGlobalsHidden) {
      fail("runtime_mismatch", "Sandboxed first-party preload bridge is missing or renderer exposes Node globals");
    }
    if (!renderer.userAgent.includes(`Electron/${main.electronVersion}`)) {
      fail("runtime_mismatch", "Renderer user agent does not match the actual Electron main runtime");
    }
    const response = renderer.response as { ok?: unknown; data?: unknown } | null;
    if (!response || response.ok !== true || typeof response.data !== "object" || response.data === null) {
      fail("runtime_mismatch", "Real preload bridge app.info RPC failed");
    }
    const info = response.data as { version?: unknown; platform?: unknown; profile?: unknown; operations?: unknown };
    const operations = info.operations;
    if (info.version !== appVersion || info.platform !== process.platform || info.profile !== "missing" ||
        !Array.isArray(operations) || operations.length === 0) {
      fail("runtime_mismatch", "Bridge app.info did not confirm the isolated first-party app");
    }

    state.phase = "ready";
    const engine: NativeEngineIdentity = { type: "electron", version: main.electronVersion };
    const receipt: NativeEngineReceipt = {
      schema: SQWIDIX_NATIVE_ENGINE,
      engine,
      loader: { ...loader },
      main: {
        name: main.name, appVersion: main.appVersion, appPath: appDir,
        electronVersion: main.electronVersion, chromeVersion: main.chromeVersion,
        executable: mainExecutable, pid: main.pid,
      },
      renderer: {
        protocol: "file:", url: renderer.href, expectedFile: rendererEntry,
        userAgent: renderer.userAgent, bridgeReady: true, nodeGlobalsHidden: true,
      },
      health: {
        kind: "mock", rpc: "app.info", ok: true, profile: "missing",
        version: appVersion, platform: process.platform, operationCount: operations.length,
      },
      isolation: {
        home: env.HOME!, xdgConfigHome: env.XDG_CONFIG_HOME!, userData: main.userData,
        tmpdir: env.TMPDIR!, cli: projectCli, ownerApiBase: "https://127.0.0.1:1",
      },
      get diagnostics(): NativeLifecycleDiagnostics {
        return diagnosticsOf(state);
      },
    };
    let cleanupPromise: Promise<void> | undefined;
    const cleanup = (): Promise<void> => {
      if (!cleanupPromise) cleanupPromise = closeAndClean(app, child, state, projectCleanup);
      return cleanupPromise;
    };
    handedOff = true;
    return { application: app, page, engine, receipt, diagnostics: () => diagnosticsOf(state), cleanup };
  } catch (error) {
    primaryError = error instanceof NativeElectronRuntimeError ? error
      : new NativeElectronRuntimeError("launch_failed", `Isolated Electron launch failed during ${state.phase}: ${errorText(error)}`, error);
    addFailure(state, state.phase, primaryError.code, primaryError.message);
    throw primaryError;
  } finally {
    if (!handedOff) {
      if (application || root) await closeAndClean(application, child, state, projectCleanup);
      if (primaryError) primaryError.diagnostics = diagnosticsOf(state);
    }
  }
}
