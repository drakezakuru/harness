import { _electron, type ElectronApplication, type Page } from "@playwright/test";
import { constants, existsSync } from "node:fs";
import { access, lstat, mkdir, mkdtemp, readFile, realpath, rm, stat } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

/** Runtime receipt name for a real, isolated first-party Electron launch. */
export const SQWIDIX_NATIVE_ENGINE = "SQWIDIX_NATIVE_ENGINE" as const;
export type NativeLifecycleFailure = "unsupported_platform" | "invalid_app_directory" | "build_missing" | "electron_missing" |
  "display_missing" | "cli_missing" | "playwright_missing" | "profile_escape" | "runtime_mismatch";

export class NativeElectronRuntimeError extends Error {
  readonly code: NativeLifecycleFailure;
  constructor(code: NativeLifecycleFailure, message: string) {
    super(message);
    this.name = "NativeElectronRuntimeError";
    this.code = code;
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
};
export type IsolatedElectron = { application: ElectronApplication; page: Page; engine: NativeEngineIdentity; receipt: NativeEngineReceipt; cleanup: () => Promise<void> };

function fail(code: NativeLifecycleFailure, message: string): never {
  throw new NativeElectronRuntimeError(code, message);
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
  if (!(await isExecutableFile(candidate))) {
    fail("electron_missing", "Electron executable is missing or not executable");
  }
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

/**
 * Launch the first-party Sqwidix Electron app with a private profile under a fresh temp root.
 * `appDirectory` is the first-party harness-app root (the directory with package.json, not a URL).
 * Missing runtime, build, display, or package is a typed failure; nothing is skipped.
 */
export async function launchIsolatedElectron(appDirectory: string): Promise<IsolatedElectron> {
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
  const root = await mkdtemp(join(await realpath(tmpdir()), "sqwidix-native-electron-"));
  let application: ElectronApplication | undefined;
  let handedOff = false;
  try {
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

    const app = await _electron.launch({
      executablePath,
      args: ["-r", loader, "--lang=en-US", "--disable-background-networking", "--disable-setuid-sandbox", `--user-data-dir=${userData}`, appDir],
      cwd: appDir, env, chromiumSandbox: true, timeout: 20_000,
    });
    application = app;
    const main = await app.evaluate(({ app: electronApp }) => ({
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
    }));
    const mainAppPath = await realpath(main.appPath).catch(() => "");
    const mainExecutable = await realpath(main.executable).catch(() => "");
    const expectedExecutable = await realpath(executablePath).catch(() => executablePath);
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

    const page = await app.firstWindow({ timeout: 15_000 });
    await page.waitForLoadState("domcontentloaded", { timeout: 8_000 });
    page.setDefaultTimeout(10_000);
    await page.getByRole("textbox", { name: /^(Message|Сообщение)$/ }).waitFor({ state: "visible", timeout: 15_000 });
    const renderer = await page.evaluate(async () => {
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
        protocol: location.protocol,
        href: location.href,
        userAgent: navigator.userAgent,
        bridgeReady,
        nodeGlobalsHidden: !Reflect.has(globalThis, "require") && !Reflect.has(globalThis, "process"),
        response,
      };
    });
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
    };
    let cleanupPromise: Promise<void> | undefined;
    const cleanup = (): Promise<void> => {
      if (!cleanupPromise) {
        cleanupPromise = (async () => {
          try {
            await app.close();
          } catch {
            // An already closed app still needs its private temp profile removed.
          } finally {
            await rm(root, { recursive: true, force: true });
          }
        })();
      }
      return cleanupPromise;
    };
    handedOff = true;
    return { application: app, page, engine, receipt, cleanup };
  } finally {
    if (!handedOff) {
      if (application) await application.close().catch(() => {});
      await rm(root, { recursive: true, force: true });
    }
  }
}
