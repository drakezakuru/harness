import { _electron, type ElectronApplication, type Page } from "@playwright/test";
import type { ChildProcess } from "node:child_process";
import { constants, existsSync } from "node:fs";
import { access, lstat, mkdir, mkdtemp, readFile, realpath, rm, stat } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

/** Runtime receipt name for a real, isolated first-party Electron launch. */
export const SQWIDIX_NATIVE_ENGINE = "SQWIDIX_NATIVE_ENGINE" as const;
export type NativeLifecycleFailure = "unsupported_platform" | "invalid_app_directory" | "build_missing" | "electron_missing" |
  "display_missing" | "cli_missing" | "playwright_missing" | "profile_escape" | "runtime_mismatch" | "launch_failed" |
  "launch_timeout" | "main_timeout" | "window_timeout" | "renderer_timeout" | "cleanup_timeout";
export type NativeLifecyclePhase = "preflight" | "launch" | "main_inspect" | "window" | "renderer_ready" | "ready" |
  "closing" | "terminating" | "profile_cleanup" | "cleaned" | "cleanup_failed";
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
  main: { name: string; appVersion: string; appPath: string; electronVersion: string; chromeVersion: string; executable: string; pid: number };
  renderer: { protocol: "file:"; url: string; expectedFile: string; userAgent: string; bridgeReady: true; nodeGlobalsHidden: true };
  health: { kind: "mock"; rpc: "app.info"; ok: true; profile: "missing"; version: string; platform: string; operationCount: number };
  isolation: { home: string; xdgConfigHome: string; userData: string; tmpdir: string; cli: "/bin/false"; ownerApiBase: "https://127.0.0.1:1" };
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
  gracefulClose: 10_000, terminate: 2_000, kill: 2_000, settle: 2_000, remove: 5_000,
} as const;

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

function addFailure(state: NativeLifecycleState, phase: NativeLifecyclePhase, code: NativeLifecycleFailure, message: string): void {
  if (state.failures.length >= 8) return;
  if (!state.failures.some((entry) => entry.phase === phase && entry.code === code && entry.message === message)) {
    state.failures.push({ phase, code, message: message.slice(0, 400) });
  }
}

function diagnosticsOf(state: NativeLifecycleState): NativeLifecycleDiagnostics {
  const child = state.child;
  return {
    phase: state.phase, elapsedMs: Date.now() - state.startedAt,
    process: { pid: child?.pid ?? null, exitCode: child?.exitCode ?? null, signalCode: child?.signalCode ?? null, killed: child?.killed ?? false },
    cleanup: { ...state.cleanup, signals: [...state.cleanup.signals], issues: [...state.cleanup.issues] },
    console: state.console.map((entry) => ({ ...entry })), consoleDropped: state.consoleDropped,
    failures: state.failures.map((entry) => ({ ...entry })),
  };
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
    console.error(
      `[sqwidix-native-lifecycle] phase=${d.phase} elapsedMs=${d.elapsedMs} pid=${d.process.pid ?? "none"} ` +
      `exitCode=${d.process.exitCode ?? "null"} signal=${d.process.signalCode ?? "none"} ` +
      `graceful=${d.cleanup.gracefulClose ?? "none"} forced=${d.cleanup.forcedTermination} ` +
      `signals=${d.cleanup.signals.join(",") || "none"} profileRemoved=${d.cleanup.profileRemoved} ` +
      `issues=${d.cleanup.issues.length} failures=${d.failures.map((entry) => `${entry.phase}:${entry.code}`).join(",") || "none"} ` +
      `console=${d.console.length}`,
    );
  } catch { /* reporting must not throw */ }
}

async function runStage<T>(
  state: NativeLifecycleState, phase: NativeLifecyclePhase, timeoutCode: NativeLifecycleFailure,
  label: string, ms: number, task: () => Promise<T>,
): Promise<T> {
  state.phase = phase;
  try {
    return await withTimeout(Promise.resolve().then(task), ms, timeoutCode, label);
  } catch (error) {
    const timedOut = error instanceof Error && (error.name === "TimeoutError" || /timeout[^\n]*exceeded/i.test(error.message));
    const wrapped = error instanceof NativeElectronRuntimeError ? error
      : new NativeElectronRuntimeError(timedOut ? timeoutCode : "launch_failed", `${label}: ${errorText(error)}`, error);
    addFailure(state, phase, wrapped.code, wrapped.message);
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

function resolvePlaywrightLoader(): string {
  try {
    const require = createRequire(import.meta.url);
    const fromTest = createRequire(require.resolve("@playwright/test/package.json"));
    const fromPlaywright = createRequire(fromTest.resolve("playwright/package.json"));
    const loader = join(dirname(fromPlaywright.resolve("playwright-core/package.json")), "lib", "server", "electron", "loader.js");
    if (!existsSync(loader)) fail("playwright_missing", "Playwright Electron loader is missing; install pinned devDependencies");
    return loader;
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
export async function launchIsolatedElectron(appDirectory: string): Promise<IsolatedElectron> {
  const state: NativeLifecycleState = {
    phase: "preflight", startedAt: Date.now(),
    cleanup: { started: false, gracefulClose: null, forcedTermination: false, scopedProcessGroup: false, signals: [],
      exitConfirmed: false, profileRemoved: false, issues: [] },
    console: [], consoleDropped: 0, failures: [],
  };
  let root: string | undefined;
  let application: ElectronApplication | undefined;
  let child: ChildProcess | undefined;
  let handedOff = false;
  let primaryError: NativeElectronRuntimeError | undefined;
  try {
    if (process.platform === "win32") fail("unsupported_platform", "Native isolated profiles require POSIX semantics");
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
    if (!(await hasPinnedCli())) fail("cli_missing", "Pinned isolated CLI /bin/false is missing or not executable");
    const executablePath = await resolveElectronExecutable();
    const loader = resolvePlaywrightLoader();
    root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-native-electron-"));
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
    }
    const userData = join(root, "userdata");
    await mkdir(userData, { recursive: true, mode: 0o700 });
    env.NO_PROXY = env.no_proxy = "127.0.0.1,localhost";
    env.SQWIDIX_CLI = "/bin/false";
    env.SQWIDIX_OWNER_API_BASE = "https://127.0.0.1:1";

    state.phase = "launch";
    let app: ElectronApplication;
    try {
      app = await _electron.launch({
        executablePath,
        args: ["-r", loader, "--lang=en-US", "--disable-background-networking", "--disable-setuid-sandbox", `--user-data-dir=${userData}`, appDir],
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
    if (main.environment.SQWIDIX_CLI !== "/bin/false" || main.environment.SQWIDIX_OWNER_API_BASE !== "https://127.0.0.1:1") {
      fail("runtime_mismatch", "Isolated main must use /bin/false CLI and the unreachable owner endpoint");
    }

    const page = await runStage(state, "window", "window_timeout", "First Electron window", LIMITS.window, () => app.firstWindow({ timeout: LIMITS.window }));
    page.on("console", (message) => {
      try { addConsole(state, "renderer", message.type(), message.text()); } catch { /* diagnostics must not throw */ }
    });
    page.on("pageerror", (error) => addConsole(state, "renderer", "pageerror", errorText(error)));
    await runStage(state, "window", "renderer_timeout", "Renderer domcontentloaded", LIMITS.load, () => page.waitForLoadState("domcontentloaded", { timeout: LIMITS.load }));
    page.setDefaultTimeout(10_000);
    await runStage(state, "window", "renderer_timeout", "Rendered composer", LIMITS.editor, () =>
      page.getByRole("textbox", { name: /^(Message|Сообщение)$/ }).waitFor({ state: "visible", timeout: LIMITS.editor }));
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
        tmpdir: env.TMPDIR!, cli: "/bin/false", ownerApiBase: "https://127.0.0.1:1",
      },
      get diagnostics(): NativeLifecycleDiagnostics {
        return diagnosticsOf(state);
      },
    };
    let cleanupPromise: Promise<void> | undefined;
    const cleanup = (): Promise<void> => {
      if (!cleanupPromise) cleanupPromise = closeAndClean(app, child, state);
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
      if (application || root) await closeAndClean(application, child, state);
      if (primaryError) primaryError.diagnostics = diagnosticsOf(state);
    }
  }
}
