import { expect, type ElectronApplication, type Page } from "@playwright/test";
import { execFile, type ChildProcess } from "node:child_process";
import { promisify } from "node:util";
import { constants, existsSync } from "node:fs";
import { access, chmod, lstat, mkdir, mkdtemp, readdir, readFile, realpath, rm, stat, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import type { BridgeEvent, HarnessDesktopApi, RpcRequest, RpcResponse } from "../../src/shared/ipc";

/*
 * Shared first-party native Electron fixture extracted from first-five-minutes.spec.ts.
 * Preserves the proven launch: private temporary root/HOME/XDG/TMP profile, real private CLI
 * `trust allow --approve --json`, real `git init` workspace, pinned Playwright Electron loader,
 * real preload `harnessDesktop` bridge, and the native dialog override installed before
 * `firstWindow`. No fake provider, profile, folder DTO, or unrelated project framework.
 */

export const FIRST_FIVE_WORKSPACE_SCHEMA = "SQWIDIX_FIRST_FIVE_WORKSPACE" as const;
export const FIRST_FIVE_WORKSPACE_PROOF_SCHEMA = "SQWIDIX_FIRST_FIVE_WORKSPACE_PROOF" as const;
export const FIRST_FIVE_NATIVE_SCHEMA = "SQWIDIX_FIRST_FIVE_NATIVE" as const;
export const FIRST_FIVE_TRUST_SCHEMA = "SQWIDIX_FIRST_FIVE_TRUST" as const;
export const FIRST_FIVE_FOLDER_BINDING_SCHEMA = "SQWIDIX_FIRST_FIVE_FOLDER_BINDING" as const;
export const FIRST_FIVE_CLEANUP_SCHEMA = "SQWIDIX_FIRST_FIVE_CLEANUP" as const;
export const FIRST_FIVE_DIAGNOSTICS_SCHEMA = "SQWIDIX_FIRST_FIVE_DIAGNOSTICS" as const;

export const FIRST_FIVE_WORKSPACE_NAME = "first-five-minutes";
export const FIRST_FIVE_TRUSTED_WORKSPACE_NAME = "project";
export const FIRST_FIVE_INITIAL_FILES: Readonly<Record<string, string>> = Object.freeze({
  "notes.txt": "first line\nsecond line\n",
  "AGENTS.md": "ПРАВИЛО-ПРОЕКТА: отвечай кратко.\n",
});

const here = dirname(fileURLToPath(import.meta.url));
const defaultAppDir = resolve(here, "..", "..");
const require = createRequire(import.meta.url);
const fromTest = createRequire(require.resolve("@playwright/test/package.json"));
const fromPlaywright = createRequire(fromTest.resolve("playwright/package.json"));
// Playwright's explicit executablePath branch does not preload its Electron bootstrap itself.
const loader = join(dirname(fromPlaywright.resolve("playwright-core/package.json")), "lib", "server", "electron", "loader.js");
const run = promisify(execFile);

const TRUST_STORE_NAME = "trusted.toml";
const TRUST_STORE_MODE = 0o600;
const TRUST_DIR_MODE = 0o700;
const MAX_RECORDED_EVENTS = 1000;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const LIMITS = {
  launch: 20_000, window: 15_000, load: 8_000, bridge: 10_000, eventRead: 3_000, reload: 20_000,
  folderChoose: 15_000, close: 10_000, terminate: 2_000, kill: 2_000, settle: 2_000, remove: 5_000,
  git: 10_000, trust: 15_000, bridgeCall: 15_000,
} as const;

const HOST_ENV_ALLOWLIST = [
  "PATH", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "LANG", "LC_ALL", "USER", "LOGNAME",
] as const;
const PROFILE_LEAVES = {
  home: "home", userProfile: "home", xdgConfigHome: "config", xdgCacheHome: "cache",
  xdgDataHome: "data", xdgStateHome: "state", xdgRuntimeDir: "run", tmpdir: "tmp",
} as const;

export type Frame = Record<string, unknown>;

export type FirstFiveProfile = {
  home: string; userProfile: string; xdgConfigHome: string; xdgCacheHome: string;
  xdgDataHome: string; xdgStateHome: string; xdgRuntimeDir: string; tmpdir: string;
};

export type FirstFiveWorkspaceProof = {
  schema: typeof FIRST_FIVE_WORKSPACE_PROOF_SCHEMA;
  rootPrivate: boolean;
  rootMode: number | null;
  workspaceCanonical: boolean;
  workspacePrivate: boolean;
  gitInitialized: boolean;
  gitWorkTreeVerified: boolean;
  cliExecutableVerified: boolean;
  cliCanonicalVerified: boolean;
  cliNotFalse: boolean;
  cliWrapperVerified: boolean;
  pythonExecutableVerified: boolean;
  profilePrivate: boolean;
  cliMode: number | null;
  observed: boolean;
  display: { root: string; workspace: string; workspaceName: string; cli: string; cliMode: string; python: string; initialFiles: string[] };
  redacted: { root: string; workspace: string; cli: string; python: string };
};

export type FirstFiveWorkspace = {
  schema: typeof FIRST_FIVE_WORKSPACE_SCHEMA;
  root: string; workspace: string; workspaceName: string; cli: string; python: string;
  appDirectory: string; repoRoot: string; profile: FirstFiveProfile; initialFiles: string[];
  proof: FirstFiveWorkspaceProof;
  trust: FirstFiveTrustProof | null;
};

export type FirstFiveTrustStoreProof = {
  expectedMode: number;
  expectedDirectoryMode: number;
  exists: boolean;
  regularFile: boolean;
  fileOwnerObserved: boolean;
  fileOwnerMatches: boolean;
  mode: number | null;
  modeMatches: boolean;
  directoryExists: boolean;
  directoryIsDirectory: boolean;
  directoryNotSymlink: boolean;
  directoryObserved: boolean;
  directoryMode: number | null;
  /** Exact 0o700 observation only; preserved pre-existing private directories may truthfully be 0o755. */
  directoryModeMatches: boolean;
  directoryOwnerObserved: boolean;
  directoryOwnerMatches: boolean;
  directoryNoGroupWorldWrite: boolean;
  directoryContainedInPrivateRoot: boolean;
  directoryContainedInPrivateHome: boolean;
  privateRootVerified: boolean;
  privateHomeVerified: boolean;
  /** Secure compatibility predicate for the existing private trust directory (owner, containment, no symlink, no group/world write). */
  directoryCompatible: boolean;
  parsed: boolean;
  containsWorkspace: boolean;
  observed: boolean;
};

export type FirstFiveTrustProof = {
  schema: typeof FIRST_FIVE_TRUST_SCHEMA;
  invoked: boolean;
  exitCode: number | null;
  cliCommandCompleted: boolean;
  decisionParsed: boolean;
  allowed: boolean;
  trusted: boolean;
  workspaceMatches: boolean;
  targetMatches: boolean;
  scopeMatches: boolean;
  resultMatches: boolean;
  storePathMatches: boolean;
  storeModeMatches: boolean;
  storeFileOwnerMatches: boolean;
  /** Exact 0o700 observation. Distinct from storeDirectoryCompatible. */
  storeDirectoryModeMatches: boolean;
  storeDirectoryCompatible: boolean;
  storeDirectoryOwnerMatches: boolean;
  storeDirectoryNotSymlink: boolean;
  storeDirectoryNoGroupWorldWrite: boolean;
  storeDirectoryContainedInPrivateRoot: boolean;
  storeDirectoryContainedInPrivateHome: boolean;
  storeContainsWorkspace: boolean;
  storeObserved: boolean;
  storeMode: number | null;
  storeDirectoryMode: number | null;
  verified: boolean;
  observed: {
    cliCommandCompleted: boolean; decisionParsed: boolean; allowed: boolean; trusted: boolean;
    workspaceMatches: boolean; targetMatches: boolean; scopeMatches: boolean; resultMatches: boolean;
    storePathMatches: boolean; storeFileObserved: boolean; storeRegularFile: boolean;
    storeFileOwnerObserved: boolean; storeFileOwnerMatches: boolean;
    storeModeObserved: boolean; storeModeMatches: boolean;
    storeDirectoryObserved: boolean; storeDirectoryIsDirectory: boolean; storeDirectoryNotSymlink: boolean;
    storeDirectoryModeObserved: boolean; storeDirectoryModeMatches: boolean;
    storeDirectoryOwnerObserved: boolean; storeDirectoryOwnerMatches: boolean;
    storeDirectoryNoGroupWorldWrite: boolean; storeDirectoryContainedInPrivateRoot: boolean;
    storeDirectoryContainedInPrivateHome: boolean; storePrivateRootVerified: boolean;
    storePrivateHomeVerified: boolean; storeDirectoryCompatible: boolean;
    storeContainsWorkspace: boolean; storeObserved: boolean;
  };
  store: FirstFiveTrustStoreProof;
  display: { cli: string; workspace: string; store: string; result: string; scope: string; reason: string; discovery: string; error: string };
  redacted: { cli: string; workspace: string; store: string };
};

export type FirstFiveFolderDto = { id: string; name: string };

export type FirstFiveFolderBinding = {
  schema: typeof FIRST_FIVE_FOLDER_BINDING_SCHEMA;
  folder: FirstFiveFolderDto;
  folders: FirstFiveFolderDto[];
  folderId: string;
  folderName: string;
  workspace: string;
  workspaceName: string;
  workspaceMatches: boolean;
  folderListContains: boolean;
  folderListNameMatches: boolean;
  store: { observed: boolean; fileVerified: boolean; mode: number | null; modeMatches: boolean; folderRecordFound: boolean; folderIdMatches: boolean; folderNameMatches: boolean; folderPathMatches: boolean };
  reloaded: boolean;
  verified: boolean;
  display: { folderId: string; folderName: string; folderCount: number; workspace: string };
  redacted: { folderId: string; folderName: string; workspace: string };
};

export type FirstFiveCleanupReport = {
  schema: typeof FIRST_FIVE_CLEANUP_SCHEMA;
  started: boolean;
  gracefulClose: "closed" | "timeout" | "error" | "pending" | null;
  forcedTermination: boolean;
  scopedProcessGroup: boolean;
  pgid: number | null;
  signals: string[];
  signalReports: Array<{ signal: string; target: "process-group" | "process" | "none"; result: string }>;
  exitConfirmed: boolean;
  profileRemoved: boolean;
  issues: string[];
};

export type FirstFiveNativeDiagnostics = {
  schema: typeof FIRST_FIVE_DIAGNOSTICS_SCHEMA;
  launched: boolean;
  app: {
    userDataInsideRoot: boolean; userDataDisplay: string; dialogInstalledBeforeWindow: boolean;
    firstWindowObserved: boolean; domContentLoaded: boolean; bridgeReady: boolean;
    eventRecorderInstalled: boolean; eventCapacity: number; loaderFlag: "-r"; loaderVerified: boolean;
    entryVerified: boolean; executableVerified: boolean; chromiumSandbox: boolean;
  };
  workspace: FirstFiveWorkspaceProof;
  cli: { executableVerified: boolean; canonicalVerified: boolean; notFalse: boolean; wrapperVerified: boolean; pythonExecutableVerified: boolean; display: { cli: string; python: string; cliMode: string }; redacted: { cli: string; python: string } };
  git: { initialized: boolean; workTreeVerified: boolean; display: { workspace: string } };
  profile: { private: boolean; directoryCount: number; display: FirstFiveProfile };
  project: {
    workspaceObserved: boolean; cliExecutableVerified: boolean; cliCanonicalVerified: boolean;
    cliNotFalse: boolean; cliWrapperVerified: boolean; pythonExecutableVerified: boolean;
    gitInitialized: boolean; gitWorkTreeVerified: boolean; profilePrivate: boolean; workspaceCanonical: boolean;
    redacted: { root: string; workspace: string; cli: string; python: string };
    display: { root: string; workspace: string; cli: string; python: string; cliMode: string; initialFiles: string[] };
  };
  trust: FirstFiveTrustProof | null;
  folder: FirstFiveFolderBinding | null;
  binding: FirstFiveFolderBinding | null;
  cleanup: FirstFiveCleanupReport;
  display: { root: string; workspace: string; workspaceName: string; cli: string; python: string; userData: string; loader: string; folder: string };
  redacted: { root: string; workspace: string; workspaceName: string; cli: string; python: string; userData: string; loader: string; folder: string };
};

export type Bridge = {
  invoke: (op: string, params?: Record<string, unknown>, folderId?: string) => Promise<Frame>;
  /** `folder.choose` / `folder.list` are RPC request types of their own, not `invoke` operations. */
  chooseFolder: () => Promise<Frame | null>;
  folders: () => Promise<Frame[]>;
  stream: (op: string, params: Record<string, unknown>, folderId: string) => Promise<Frame>;
  /** A mutation behind a native confirmation: `confirm.request` (auto-accepted by the stub) then the call. */
  confirmed: (op: string, params: Record<string, unknown>, folderId?: string) => Promise<Frame | null>;
};

export type FirstFiveNative = {
  schema: typeof FIRST_FIVE_NATIVE_SCHEMA;
  app: ElectronApplication;
  /** Compatibility alias for callers naming the first-party Electron application explicitly. */
  harnessApp: ElectronApplication;
  page: Page;
  root: string; workspace: string; workspaceName: string; userData: string; cli: string; python: string;
  profile: FirstFiveProfile;
  trust: FirstFiveTrustProof | null;
  folder: FirstFiveFolderDto | null;
  folders: FirstFiveFolderDto[];
  binding: FirstFiveFolderBinding | null;
  boundFolder: FirstFiveFolderBinding | null;
  readonly folderId: string | null;
  readonly folderName: string | null;
  events: () => Promise<Frame[]>;
  bindFolder: (options?: { reload?: boolean }) => Promise<FirstFiveFolderBinding>;
  diagnostics: () => FirstFiveNativeDiagnostics;
  cleanup: () => Promise<FirstFiveCleanupReport>;
};

/** Compatibility alias kept for the existing first-five fixture type name. */
export type Native = FirstFiveNative;

export type PrepareFirstFiveWorkspaceOptions = {
  root?: string; appDirectory?: string; workspaceName?: string;
  initialFiles?: Record<string, string>;
  /** Default false: first-five launches untrusted and elects trust later in step 12. */
  trust?: boolean;
};

export type FirstFiveLaunchTarget = {
  root: string; workspace: string; cli: string;
  python?: string; appDirectory?: string; workspaceName?: string; initialFiles?: string[];
  profile?: FirstFiveProfile; trust?: FirstFiveTrustProof | null;
};

export type LaunchFirstFiveOptions = {
  appDirectory?: string; workspaceName?: string;
  /** Default false. When true, runs and verifies CLI trust before launching. */
  trust?: boolean;
  /** Default false. When true, calls the real folder.choose bridge and polls folder.list. */
  bindFolder?: boolean;
  reloadAfterBind?: boolean;
};

export type LaunchTrustedFirstFiveNativeOptions = {
  root?: string; appDirectory?: string;
  /** The trusted native controller fixture uses the private directory name "project" by default. */
  workspaceName?: string; initialFiles?: Record<string, string>;
  /** Default true: bind through real folder.choose/folder.list. */
  bindFolder?: boolean; reloadAfterBind?: boolean;
};

type Earri = Error & {
  trustProof?: FirstFiveTrustProof; folderBinding?: FirstFiveFolderBinding;
  workspaceProof?: FirstFiveWorkspaceProof; cleanupReport?: FirstFiveCleanupReport;
};

function clone<T>(value: T): T { return JSON.parse(JSON.stringify(value)) as T; }
function modeString(mode: number | null): string { return mode === null ? "unobserved" : `0o${(mode & 0o777).toString(8).padStart(3, "0")}`; }
function boundedText(value: unknown, limit = 160): string {
  if (value === null || value === undefined) return "";
  const raw = typeof value === "string" ? value : String(value);
  const clean = raw.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]+/g, " ").replace(/\s+/g, " ").trim();
  return clean.length <= limit ? clean : `${clean.slice(0, Math.max(0, limit - 1))}…`;
}
function displayName(value: string, limit = 96): string { return boundedText(value ? basename(value) : "<none>", limit); }
function errorText(error: unknown): string { return error instanceof Error ? boundedText(error.message, 240) : boundedText(error, 240); }

async function waitOutcome<T>(promise: Promise<T>, ms: number): Promise<{ state: "done"; value: T } | { state: "timeout" }> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise.then((value) => ({ state: "done" as const, value })),
      new Promise<{ state: "timeout" }>((resolveTimer) => { timer = setTimeout(() => resolveTimer({ state: "timeout" }), ms); }),
    ]);
  } finally { if (timer !== undefined) clearTimeout(timer); }
}
async function withTimeout<T>(promise: Promise<T>, ms: number, what: string): Promise<T> {
  const outcome = await waitOutcome(promise, ms);
  if (outcome.state === "timeout") throw new Error(`${what} exceeded ${ms} ms`);
  return outcome.value;
}

type CommandOutcome = { invoked: boolean; exitCode: number | null; stdout: string; stderr: string; errorText: string };
async function runCommand(file: string, args: string[], options: { env?: Record<string, string>; timeoutMs: number; maxBuffer?: number }): Promise<CommandOutcome> {
  try {
    const result = await run(file, args, { env: options.env, timeout: options.timeoutMs, maxBuffer: options.maxBuffer ?? 2 * 1024 * 1024 });
    return { invoked: true, exitCode: 0, stdout: String(result.stdout ?? ""), stderr: String(result.stderr ?? ""), errorText: "" };
  } catch (error) {
    const e = error as { code?: unknown; stdout?: unknown; stderr?: unknown; killed?: unknown; signal?: unknown; message?: unknown };
    return {
      invoked: true, exitCode: typeof e.code === "number" ? e.code : null,
      stdout: typeof e.stdout === "string" ? e.stdout : e.stdout ? String(e.stdout) : "",
      stderr: typeof e.stderr === "string" ? e.stderr : e.stderr ? String(e.stderr) : "",
      errorText: boundedText(e.killed ? `terminated${typeof e.signal === "string" ? ` (${e.signal})` : ""}` : e.message ?? errorText(error), 200),
    };
  }
}

function validateWorkspaceName(name: string): void {
  if (!name || name === "." || name === ".." || name.includes("/") || name.includes("\\") || name.includes("\0") || basename(name) !== name) {
    throw new Error("first-five workspaceName must be a single private directory name");
  }
}
function safeInitialFileName(rawName: string): string {
  if (!rawName || isAbsolute(rawName) || rawName.includes("\0")) throw new Error("first-five initialFiles names must be relative paths inside the private workspace");
  const normalized = rawName.replace(/\\/g, "/");
  if (normalized.split("/").some((part) => !part || part === "." || part === "..")) throw new Error("first-five initialFiles names must stay inside the private workspace");
  return normalized;
}

function profileFor(root: string): FirstFiveProfile {
  return {
    home: join(root, PROFILE_LEAVES.home), userProfile: join(root, PROFILE_LEAVES.userProfile),
    xdgConfigHome: join(root, PROFILE_LEAVES.xdgConfigHome), xdgCacheHome: join(root, PROFILE_LEAVES.xdgCacheHome),
    xdgDataHome: join(root, PROFILE_LEAVES.xdgDataHome), xdgStateHome: join(root, PROFILE_LEAVES.xdgStateHome),
    xdgRuntimeDir: join(root, PROFILE_LEAVES.xdgRuntimeDir), tmpdir: join(root, PROFILE_LEAVES.tmpdir),
  };
}
function profilePaths(profile: FirstFiveProfile): string[] {
  return [profile.home, profile.xdgConfigHome, profile.xdgCacheHome, profile.xdgDataHome, profile.xdgStateHome, profile.xdgRuntimeDir, profile.tmpdir];
}
const PROFILE_ENV: ReadonlyArray<readonly [string, keyof FirstFiveProfile]> = [
  ["HOME", "home"], ["USERPROFILE", "userProfile"], ["XDG_CONFIG_HOME", "xdgConfigHome"], ["XDG_CACHE_HOME", "xdgCacheHome"],
  ["XDG_DATA_HOME", "xdgDataHome"], ["XDG_STATE_HOME", "xdgStateHome"], ["XDG_RUNTIME_DIR", "xdgRuntimeDir"], ["TMPDIR", "tmpdir"],
];
function profileDisplay(profile: FirstFiveProfile): FirstFiveProfile {
  return Object.fromEntries(PROFILE_ENV.map(([, field]) => [field, displayName(profile[field])])) as FirstFiveProfile;
}

async function ensurePrivateProfile(root: string, profile: FirstFiveProfile): Promise<void> {
  await mkdir(root, { recursive: true, mode: 0o700 });
  await chmod(root, 0o700);
  for (const path of profilePaths(profile)) { await mkdir(path, { recursive: true, mode: 0o700 }); await chmod(path, 0o700); }
}
async function verifyPrivateProfile(root: string, profile: FirstFiveProfile): Promise<{ rootPrivate: boolean; rootMode: number | null; profilePrivate: boolean }> {
  const uid = typeof process.getuid === "function" ? process.getuid() : undefined;
  const check = async (path: string): Promise<{ ok: boolean; mode: number | null }> => {
    try {
      const st = await lstat(path);
      const mode = st.mode & 0o777;
      return { ok: !st.isSymbolicLink() && st.isDirectory() && (mode & 0o077) === 0 && (uid === undefined || st.uid === uid), mode };
    } catch { return { ok: false, mode: null }; }
  };
  const rootState = await check(root);
  const entries = await Promise.all(profilePaths(profile).map((path) => check(path)));
  return { rootPrivate: rootState.ok, rootMode: rootState.mode, profilePrivate: entries.every((entry) => entry.ok) };
}

function privateCliEnv(root: string): Record<string, string> {
  return {
    HOME: join(root, PROFILE_LEAVES.home), PATH: process.env.PATH ?? "/usr/bin:/bin",
    XDG_CONFIG_HOME: join(root, PROFILE_LEAVES.xdgConfigHome), XDG_DATA_HOME: join(root, PROFILE_LEAVES.xdgDataHome),
    XDG_STATE_HOME: join(root, PROFILE_LEAVES.xdgStateHome),
  };
}
async function resolveCliPython(repoRoot: string): Promise<string> {
  const python = process.env.SQWIDIX_E2E_PYTHON ?? join(repoRoot, "harness", ".venv", "bin", "python");
  if (!isAbsolute(python)) throw new Error("SQWIDIX_E2E_PYTHON must be an absolute path");
  await access(python, constants.X_OK);
  return python;
}
async function createCliWrapper(root: string, repoRoot: string, python: string): Promise<string> {
  const file = join(root, "bin", "sqwidix");
  await mkdir(dirname(file), { recursive: true, mode: 0o700 });
  const src = [join(repoRoot, "harness", "src"), join(repoRoot, "harness-remote", "src")].join(":");
  await writeFile(file, `#!/bin/sh\nexport PYTHONPATH=${JSON.stringify(src)}\nexec ${JSON.stringify(python)} -m sqwidix.cli "$@"\n`, { mode: 0o700 });
  await chmod(file, 0o700);
  return file;
}

async function verifyCli(cli: string, repoRoot: string, python: string) {
  const pythonReal = await realpath(python).catch(() => resolve(python));
  const pythonNotFalse = pythonReal !== "/bin/false" && pythonReal !== "/usr/bin/false";
  let pythonExecutableVerified = false;
  try {
    const st = await stat(python);
    if (st.isFile() && pythonNotFalse) { await access(python, constants.X_OK); pythonExecutableVerified = true; }
  } catch { pythonExecutableVerified = false; }
  let cliMode: number | null = null; let regular = false; let symlink = false; let accessOk = false; let realCli: string | null = null;
  try {
    const st = await lstat(cli);
    cliMode = st.mode & 0o777; symlink = st.isSymbolicLink(); regular = st.isFile() && !symlink;
    realCli = await realpath(cli);
    await access(cli, constants.X_OK);
    accessOk = true;
  } catch { accessOk = false; }
  const resolvedCli = realCli ?? resolve(cli);
  const cliNotFalse = resolvedCli !== "/bin/false" && resolvedCli !== "/usr/bin/false" && cli !== "/bin/false" && cli !== "/usr/bin/false";
  const cliCanonicalVerified = isAbsolute(cli) && regular && realCli !== null && realCli === resolve(cli);
  const cliExecutableVerified = regular && !symlink && accessOk && cliMode !== null && (cliMode & 0o111) !== 0 && cliNotFalse;
  let cliWrapperVerified = false;
  try {
    const text = await readFile(cli, "utf8");
    const src = [join(repoRoot, "harness", "src"), join(repoRoot, "harness-remote", "src")].join(":");
    cliWrapperVerified = text.startsWith("#!/bin/sh\n")
      && text.includes(`export PYTHONPATH=${JSON.stringify(src)}`)
      && text.includes(`exec ${JSON.stringify(python)} -m sqwidix.cli "$@"`);
  } catch { cliWrapperVerified = false; }
  return {
    cliExecutableVerified, cliCanonicalVerified, cliNotFalse, cliWrapperVerified, pythonExecutableVerified,
    cliMode, cliModeDisplay: modeString(cliMode), cliDisplay: displayName(cli), pythonDisplay: displayName(pythonReal),
  };
}
async function verifyGit(workspace: string, root: string): Promise<{ gitInitialized: boolean; gitWorkTreeVerified: boolean }> {
  let gitInitialized = false;
  try {
    const st = await lstat(join(workspace, ".git"));
    gitInitialized = st.isDirectory() && !st.isSymbolicLink();
  } catch { gitInitialized = false; }
  const outcome = await runCommand("git", ["-C", workspace, "rev-parse", "--is-inside-work-tree"], { env: privateCliEnv(root), timeoutMs: LIMITS.git });
  return { gitInitialized, gitWorkTreeVerified: outcome.exitCode === 0 && outcome.stdout.trim() === "true" };
}

async function verifyWorkspaceProof(
  root: string, workspace: string, workspaceName: string, profile: FirstFiveProfile,
  cli: string, python: string, repoRoot: string, initialFiles: string[],
): Promise<FirstFiveWorkspaceProof> {
  const priv = await verifyPrivateProfile(root, profile);
  let workspaceCanonical = false; let workspacePrivate = false;
  try {
    const st = await lstat(workspace);
    workspaceCanonical = isAbsolute(workspace) && (await realpath(workspace)) === resolve(workspace) && st.isDirectory() && !st.isSymbolicLink();
    workspacePrivate = (st.mode & 0o077) === 0 && !st.isSymbolicLink();
  } catch { workspaceCanonical = false; workspacePrivate = false; }
  const git = await verifyGit(workspace, root);
  const cliObs = await verifyCli(cli, repoRoot, python);
  const observed = priv.rootPrivate && priv.profilePrivate && workspaceCanonical
    && git.gitInitialized && git.gitWorkTreeVerified
    && cliObs.cliExecutableVerified && cliObs.cliCanonicalVerified && cliObs.cliNotFalse
    && cliObs.cliWrapperVerified && cliObs.pythonExecutableVerified;
  return {
    schema: FIRST_FIVE_WORKSPACE_PROOF_SCHEMA,
    rootPrivate: priv.rootPrivate, rootMode: priv.rootMode, workspaceCanonical, workspacePrivate,
    gitInitialized: git.gitInitialized, gitWorkTreeVerified: git.gitWorkTreeVerified,
    cliExecutableVerified: cliObs.cliExecutableVerified, cliCanonicalVerified: cliObs.cliCanonicalVerified,
    cliNotFalse: cliObs.cliNotFalse, cliWrapperVerified: cliObs.cliWrapperVerified,
    pythonExecutableVerified: cliObs.pythonExecutableVerified, profilePrivate: priv.profilePrivate,
    cliMode: cliObs.cliMode, observed,
    display: {
      root: displayName(root), workspace: displayName(workspace), workspaceName: boundedText(workspaceName, 64),
      cli: cliObs.cliDisplay, cliMode: cliObs.cliModeDisplay, python: cliObs.pythonDisplay,
      initialFiles: initialFiles.slice(0, 16).map((name) => boundedText(name, 80)),
    },
    redacted: { root: displayName(root), workspace: displayName(workspace), cli: cliObs.cliDisplay, python: cliObs.pythonDisplay },
  };
}

export function bridge(page: Page): Bridge {
  const rpc = (request: RpcRequest) => page.evaluate(async (req) => {
    const api = (window as Window & { harnessDesktop: HarnessDesktopApi }).harnessDesktop;
    return (await api.rpc(req as never)) as RpcResponse;
  }, request as never);
  const frame = (response: RpcResponse, what: string): Frame => {
    if (!response.ok) throw new Error(`${what}: ${response.error.code} ${response.error.message ?? ""}`.trim());
    return response.data as Frame;
  };
  // `invoke` returns InvokeResult; a failed run is reported as an error, never as a missing-field frame.
  const typed = async (op: string, pending: Promise<RpcResponse>): Promise<Frame> => {
    const response = await pending;
    if (response.ok) {
      const result = response.data as Frame;
      const frames = Array.isArray(result["frames"]) ? (result["frames"] as Frame[]) : [];
      const found = [...frames].reverse().find((item) => item["type"] === op) ?? frames.at(-1);
      if (!found) throw new Error(`${op}: missing typed frame in response`);
      return found;
    }
    const error = (response.error ?? {}) as Frame;
    throw new Error(`${op}: ${String(error["code"])} ${String(error["message"] ?? "")}`.trim());
  };
  return {
    chooseFolder: async () => {
      const response = await rpc({ type: "folder.choose" });
      if (!response.ok) throw new Error(`folder.choose: ${response.error.code} ${response.error.message ?? ""}`.trim());
      return (response.data as Frame | null) ?? null;
    },
    folders: async () => {
      const response = await rpc({ type: "folder.list" });
      if (!response.ok) throw new Error(`folder.list: ${response.error.code} ${response.error.message ?? ""}`.trim());
      return Array.isArray(response.data) ? (response.data as Frame[]) : [];
    },
    invoke: (op, params, folderId) => typed(op, rpc({ type: "invoke", op: op as never, params, folderId })),
    stream: async (op, params, folderId) => frame(await rpc({ type: "stream.start", op: op as never, params, folderId }), op),
    confirmed: async (op, params, folderId) => {
      const confirmation = frame(await rpc({ type: "confirm.request", op: op as never, params, folderId }), `confirm ${op}`);
      if (confirmation["confirmed"] !== true || typeof confirmation["confirmationId"] !== "string") return null;
      return typed(op, rpc({ type: "invoke", op: op as never, params, folderId, confirmationId: confirmation["confirmationId"] }));
    },
  };
}

export async function filesUnder(dir: string): Promise<string[]> {
  const walk = async (current: string): Promise<string[]> => {
    const entries = await readdir(current, { withFileTypes: true }).catch(() => []);
    const out: string[] = [];
    for (const entry of entries) {
      const path = join(current, entry.name);
      if (entry.isDirectory()) out.push(...await walk(path));
      else if (entry.isFile()) out.push(path);
    }
    return out;
  };
  return walk(dir);
}

export async function waitFor<T>(read: () => Promise<T | undefined>, what: string, timeout = 30_000): Promise<T> {
  let found: T | undefined;
  await expect.poll(async () => { found = await read(); return found !== undefined; }, { timeout, message: `Expected ${what}` }).toBe(true);
  return found!;
}

export const cycleEvents = async (native: Pick<Native, "events">, name: string): Promise<Frame[]> =>
  (await native.events()).filter((event) => event["event"] === name);

export async function prepareFirstFiveWorkspace(options: PrepareFirstFiveWorkspaceOptions = {}): Promise<FirstFiveWorkspace> {
  const appDirectory = resolve(options.appDirectory ?? defaultAppDir);
  const repoRoot = resolve(appDirectory, "..");
  const workspaceName = options.workspaceName ?? FIRST_FIVE_WORKSPACE_NAME;
  validateWorkspaceName(workspaceName);
  const createdRoot = options.root === undefined;
  const root = options.root ? resolve(options.root) : await mkdtemp(join(await realpath(tmpdir()), "sqwidix-ffm-"));
  try {
    await mkdir(root, { recursive: true, mode: 0o700 });
    await chmod(root, 0o700);
    const profile = profileFor(root);
    await ensurePrivateProfile(root, profile);
    const workspace = join(root, workspaceName);
    await mkdir(workspace, { recursive: true, mode: 0o700 });
    await chmod(workspace, 0o700);
    const gitInit = await runCommand("git", ["init", "-q", workspace], { env: privateCliEnv(root), timeoutMs: LIMITS.git });
    if (gitInit.exitCode !== 0) throw new Error(`git init failed in private workspace: ${boundedText(gitInit.errorText || gitInit.stderr)}`);
    const initialFiles: Record<string, string> = { ...FIRST_FIVE_INITIAL_FILES, ...(options.initialFiles ?? {}) };
    const written: string[] = [];
    for (const [rawName, content] of Object.entries(initialFiles)) {
      const name = safeInitialFileName(rawName);
      const target = join(workspace, name);
      await mkdir(dirname(target), { recursive: true, mode: 0o700 });
      await writeFile(target, content, "utf8");
      if (!written.includes(name)) written.push(name);
    }
    const python = await resolveCliPython(repoRoot);
    const cli = await createCliWrapper(root, repoRoot, python);
    const proof = await verifyWorkspaceProof(root, workspace, workspaceName, profile, cli, python, repoRoot, written);
    if (!proof.observed) {
      const error = new Error(
        `first-five workspace verification failed: rootPrivate=${proof.rootPrivate} workspaceCanonical=${proof.workspaceCanonical} ` +
        `gitInitialized=${proof.gitInitialized} gitWorkTreeVerified=${proof.gitWorkTreeVerified} cliExecutableVerified=${proof.cliExecutableVerified} ` +
        `cliCanonicalVerified=${proof.cliCanonicalVerified} cliNotFalse=${proof.cliNotFalse} cliWrapperVerified=${proof.cliWrapperVerified} ` +
        `pythonExecutableVerified=${proof.pythonExecutableVerified} profilePrivate=${proof.profilePrivate}`,
      ) as Earri;
      error.workspaceProof = clone(proof);
      throw error;
    }
    const fixture: FirstFiveWorkspace = {
      schema: FIRST_FIVE_WORKSPACE_SCHEMA, root, workspace, workspaceName, cli, python, appDirectory, repoRoot, profile,
      initialFiles: [...written], proof: clone(proof), trust: null,
    };
    if (options.trust === true) await trustFirstFiveWorkspace(fixture);
    return fixture;
  } catch (error) {
    if (createdRoot) await boundedRemoveRoot(root);
    throw error;
  }
}

function parseTrustStore(content: string): { parsed: boolean; entries: string[] } {
  const version = /^\s*version\s*=\s*(\d+)\s*$/m.exec(content)?.[1];
  const section = /trusted\s*=\s*\[([\s\S]*?)\]/m.exec(content);
  if (version !== "1" || !section) return { parsed: false, entries: [] };
  const body = section[1] ?? "";
  const entries: string[] = [];
  let parsed = true;
  for (const match of body.matchAll(/"((?:[^"\\]|\\.)*)"/g)) {
    try {
      const decoded = JSON.parse(`"${match[1] ?? ""}"`) as unknown;
      if (typeof decoded === "string") entries.push(decoded);
      else parsed = false;
    } catch { parsed = false; }
  }
  if (body.replace(/"((?:[^"\\]|\\.)*)"/g, "").replace(/#[^\n]*/g, "").replace(/[,\s]/g, "").length > 0) parsed = false;
  return { parsed, entries };
}
async function canonicalOrResolved(path: string): Promise<string> { return await realpath(path).catch(() => resolve(path)); }

type FirstFiveDirectoryObservation = {
  exists: boolean;
  isDirectory: boolean;
  notSymlink: boolean;
  canonicalExact: boolean;
  realPath: string;
  ownerObserved: boolean;
  ownerMatches: boolean;
  mode: number | null;
  noGroupWorldWrite: boolean;
};

async function observeDirectory(path: string): Promise<FirstFiveDirectoryObservation> {
  const uid = typeof process.getuid === "function" ? process.getuid() : undefined;
  const resolved = resolve(path);
  try {
    const st = await lstat(path);
    const realPath = await realpath(path);
    const isDirectory = st.isDirectory();
    const notSymlink = !st.isSymbolicLink();
    const ownerObserved = uid !== undefined;
    const ownerMatches = ownerObserved && st.uid === uid;
    const mode = st.mode & 0o777;
    return {
      exists: true,
      isDirectory,
      notSymlink,
      canonicalExact: realPath === resolved,
      realPath,
      ownerObserved,
      ownerMatches,
      mode,
      noGroupWorldWrite: isDirectory && notSymlink && (mode & 0o022) === 0,
    };
  } catch {
    return {
      exists: false, isDirectory: false, notSymlink: false, canonicalExact: false, realPath: resolved,
      ownerObserved: false, ownerMatches: false, mode: null, noGroupWorldWrite: false,
    };
  }
}

function pathStrictlyInside(parent: string, child: string): boolean {
  const rel = relative(parent, child);
  return rel !== "" && rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel);
}

async function observeTrustStore(root: string, canonicalWorkspace: string) {
  const rootDir = resolve(root);
  const homeDir = join(rootDir, "home");
  const storePath = join(homeDir, ".sqwidix", TRUST_STORE_NAME);
  const storeDir = dirname(storePath);
  const store: FirstFiveTrustStoreProof = {
    expectedMode: TRUST_STORE_MODE, expectedDirectoryMode: TRUST_DIR_MODE, exists: false, regularFile: false,
    fileOwnerObserved: false, fileOwnerMatches: false,
    mode: null, modeMatches: false,
    directoryExists: false, directoryIsDirectory: false, directoryNotSymlink: false, directoryObserved: false,
    directoryMode: null, directoryModeMatches: false,
    directoryOwnerObserved: false, directoryOwnerMatches: false,
    directoryNoGroupWorldWrite: false, directoryContainedInPrivateRoot: false, directoryContainedInPrivateHome: false,
    privateRootVerified: false, privateHomeVerified: false, directoryCompatible: false,
    parsed: false, containsWorkspace: false, observed: false,
  };
  const uid = typeof process.getuid === "function" ? process.getuid() : undefined;
  const rootObs = await observeDirectory(rootDir);
  const homeObs = await observeDirectory(homeDir);
  const storeDirObs = await observeDirectory(storeDir);
  const rootStrictPrivate = rootObs.mode !== null && (rootObs.mode & 0o077) === 0;
  const homeStrictPrivate = homeObs.mode !== null && (homeObs.mode & 0o077) === 0;
  const rootSecure = rootObs.exists && rootObs.isDirectory && rootObs.notSymlink && rootObs.canonicalExact
    && rootObs.ownerObserved && rootObs.ownerMatches && rootObs.noGroupWorldWrite && rootStrictPrivate;
  const homeSecure = homeObs.exists && homeObs.isDirectory && homeObs.notSymlink && homeObs.canonicalExact
    && homeObs.ownerObserved && homeObs.ownerMatches && homeObs.noGroupWorldWrite && homeStrictPrivate;
  const directorySecure = storeDirObs.exists && storeDirObs.isDirectory && storeDirObs.notSymlink && storeDirObs.canonicalExact
    && storeDirObs.ownerObserved && storeDirObs.ownerMatches && storeDirObs.noGroupWorldWrite;
  const privateRootVerified = rootSecure;
  const privateHomeVerified = privateRootVerified && homeSecure && pathStrictlyInside(rootObs.realPath, homeObs.realPath);
  const directoryContainedInPrivateRoot = privateRootVerified && storeDirObs.exists && storeDirObs.isDirectory
    && storeDirObs.notSymlink && storeDirObs.canonicalExact && pathStrictlyInside(rootObs.realPath, storeDirObs.realPath);
  const directoryContainedInPrivateHome = privateHomeVerified && storeDirObs.exists && storeDirObs.isDirectory
    && storeDirObs.notSymlink && storeDirObs.canonicalExact && pathStrictlyInside(homeObs.realPath, storeDirObs.realPath);
  const directoryCompatible = directorySecure && directoryContainedInPrivateRoot && directoryContainedInPrivateHome;
  store.directoryExists = storeDirObs.exists;
  store.directoryIsDirectory = storeDirObs.isDirectory;
  store.directoryNotSymlink = storeDirObs.notSymlink;
  store.directoryObserved = storeDirObs.exists && storeDirObs.isDirectory && storeDirObs.notSymlink && storeDirObs.canonicalExact;
  store.directoryMode = storeDirObs.mode;
  store.directoryModeMatches = storeDirObs.isDirectory && storeDirObs.notSymlink && storeDirObs.mode === TRUST_DIR_MODE;
  store.directoryOwnerObserved = storeDirObs.ownerObserved;
  store.directoryOwnerMatches = storeDirObs.ownerMatches;
  store.directoryNoGroupWorldWrite = storeDirObs.noGroupWorldWrite;
  store.directoryContainedInPrivateRoot = directoryContainedInPrivateRoot;
  store.directoryContainedInPrivateHome = directoryContainedInPrivateHome;
  store.privateRootVerified = privateRootVerified;
  store.privateHomeVerified = privateHomeVerified;
  store.directoryCompatible = directoryCompatible;

  let content = ""; let readOk = false;
  try {
    const st = await lstat(storePath);
    store.exists = true;
    store.regularFile = st.isFile() && !st.isSymbolicLink();
    store.fileOwnerObserved = uid !== undefined;
    store.fileOwnerMatches = store.fileOwnerObserved && st.uid === uid;
    store.mode = st.mode & 0o777;
    store.modeMatches = store.regularFile && store.mode === TRUST_STORE_MODE;
    if (store.regularFile) {
      content = await readFile(storePath, "utf8");
      readOk = true;
    }
  } catch {
    store.modeMatches = false;
    store.fileOwnerMatches = false;
  }
  if (readOk) {
    const parsed = parseTrustStore(content);
    store.parsed = parsed.parsed;
    if (parsed.parsed) {
      for (const entry of parsed.entries) {
        if (entry === canonicalWorkspace || (await canonicalOrResolved(entry)) === canonicalWorkspace) { store.containsWorkspace = true; break; }
      }
    }
  }
  store.observed = store.exists && store.regularFile && store.fileOwnerMatches && store.modeMatches
    && store.directoryCompatible && store.parsed && store.containsWorkspace;
  return store;
}

export async function trustFirstFiveWorkspace(target: FirstFiveLaunchTarget | FirstFiveWorkspace | Native): Promise<FirstFiveTrustProof>;
export async function trustFirstFiveWorkspace(cli: string, root: string, workspace: string): Promise<FirstFiveTrustProof>;
export async function trustFirstFiveWorkspace(
  targetOrCli: FirstFiveLaunchTarget | FirstFiveWorkspace | Native | string,
  rootArg?: string,
  workspaceArg?: string,
): Promise<FirstFiveTrustProof> {
  let target: FirstFiveLaunchTarget | FirstFiveWorkspace | Native;
  if (typeof targetOrCli === "string") {
    if (typeof rootArg !== "string" || typeof workspaceArg !== "string") throw new Error("trustFirstFiveWorkspace(cli, root, workspace) requires three string arguments");
    target = { root: rootArg, workspace: workspaceArg, cli: targetOrCli };
  } else target = targetOrCli;
  if (typeof target.root !== "string" || typeof target.workspace !== "string" || typeof target.cli !== "string") {
    throw new Error("trustFirstFiveWorkspace requires root, workspace and cli paths");
  }
  const root = resolve(target.root); const workspace = resolve(target.workspace); const cli = resolve(target.cli);
  const canonicalWorkspace = await canonicalOrResolved(workspace);
  const expectedStore = join(root, "home", ".sqwidix", TRUST_STORE_NAME);
  const outcome = await runCommand(cli, ["trust", "allow", workspace, "--approve", "--json"], { env: privateCliEnv(root), timeoutMs: LIMITS.trust });
  const lines = outcome.stdout.trim().split(/\r?\n/).filter((line) => line.trim().length > 0);
  let decision: Frame | null = null;
  if (lines.length > 0) {
    try {
      const parsed = JSON.parse(lines[lines.length - 1] ?? "") as unknown;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) decision = parsed as Frame;
    } catch { decision = null; }
  }
  const cliCommandCompleted = outcome.exitCode === 0;
  const decisionParsed = decision !== null;
  const allowed = decision?.["allowed"] === true;
  const trusted = decision?.["trusted"] === true;
  const decisionWorkspace = typeof decision?.["workspace"] === "string" ? decision["workspace"] : null;
  const decisionTarget = typeof decision?.["target"] === "string" ? decision["target"] : null;
  const decisionStore = typeof decision?.["store"] === "string" ? decision["store"] : null;
  const workspaceMatches = decisionWorkspace !== null && (await canonicalOrResolved(decisionWorkspace)) === canonicalWorkspace;
  const targetMatches = decisionTarget !== null && (await canonicalOrResolved(decisionTarget)) === canonicalWorkspace;
  const scopeMatches = decision?.["scope"] === "folder";
  const resultMatches = decision?.["result"] === "allowed";
  const storePathMatches = decisionStore !== null && (await canonicalOrResolved(decisionStore)) === (await canonicalOrResolved(expectedStore));
  const store = await observeTrustStore(root, canonicalWorkspace);
  const observed: FirstFiveTrustProof["observed"] = {
    cliCommandCompleted, decisionParsed, allowed, trusted, workspaceMatches, targetMatches, scopeMatches, resultMatches,
    storePathMatches,
    storeFileObserved: store.exists, storeRegularFile: store.regularFile,
    storeFileOwnerObserved: store.fileOwnerObserved, storeFileOwnerMatches: store.fileOwnerMatches,
    storeModeObserved: store.mode !== null, storeModeMatches: store.modeMatches,
    storeDirectoryObserved: store.directoryObserved, storeDirectoryIsDirectory: store.directoryIsDirectory,
    storeDirectoryNotSymlink: store.directoryNotSymlink,
    storeDirectoryModeObserved: store.directoryMode !== null, storeDirectoryModeMatches: store.directoryModeMatches,
    storeDirectoryOwnerObserved: store.directoryOwnerObserved, storeDirectoryOwnerMatches: store.directoryOwnerMatches,
    storeDirectoryNoGroupWorldWrite: store.directoryNoGroupWorldWrite,
    storeDirectoryContainedInPrivateRoot: store.directoryContainedInPrivateRoot,
    storeDirectoryContainedInPrivateHome: store.directoryContainedInPrivateHome,
    storePrivateRootVerified: store.privateRootVerified, storePrivateHomeVerified: store.privateHomeVerified,
    storeDirectoryCompatible: store.directoryCompatible,
    storeContainsWorkspace: store.containsWorkspace, storeObserved: store.observed,
  };
  const verified = cliCommandCompleted && decisionParsed && allowed && trusted && workspaceMatches && targetMatches
    && scopeMatches && resultMatches && storePathMatches && store.exists && store.regularFile
    && store.modeMatches && store.fileOwnerMatches && store.directoryCompatible
    && store.parsed && store.containsWorkspace && store.observed;
  const proof: FirstFiveTrustProof = {
    schema: FIRST_FIVE_TRUST_SCHEMA, invoked: outcome.invoked, exitCode: outcome.exitCode, cliCommandCompleted, decisionParsed,
    allowed, trusted, workspaceMatches, targetMatches, scopeMatches, resultMatches, storePathMatches,
    storeModeMatches: store.modeMatches, storeFileOwnerMatches: store.fileOwnerMatches,
    storeDirectoryModeMatches: store.directoryModeMatches, storeDirectoryCompatible: store.directoryCompatible,
    storeDirectoryOwnerMatches: store.directoryOwnerMatches, storeDirectoryNotSymlink: store.directoryNotSymlink,
    storeDirectoryNoGroupWorldWrite: store.directoryNoGroupWorldWrite,
    storeDirectoryContainedInPrivateRoot: store.directoryContainedInPrivateRoot,
    storeDirectoryContainedInPrivateHome: store.directoryContainedInPrivateHome,
    storeContainsWorkspace: store.containsWorkspace, storeObserved: store.observed,
    storeMode: store.mode, storeDirectoryMode: store.directoryMode, verified, observed, store: clone(store),
    display: {
      cli: displayName(cli), workspace: displayName(canonicalWorkspace), store: displayName(expectedStore),
      result: boundedText(decision?.["result"], 64), scope: boundedText(decision?.["scope"], 64),
      reason: boundedText(decision?.["reason"] ?? outcome.errorText, 240), discovery: boundedText(decision?.["discovery"], 240),
      error: boundedText(outcome.errorText || outcome.stderr, 240),
    },
    redacted: { cli: displayName(cli), workspace: displayName(canonicalWorkspace), store: displayName(expectedStore) },
  };
  if (!proof.verified) {
    const error = new Error(
      `CLI trust verification failed for ${proof.display.workspace}: exitCode=${String(proof.exitCode)} allowed=${proof.allowed} ` +
      `trusted=${proof.trusted} workspaceMatches=${proof.workspaceMatches} targetMatches=${proof.targetMatches} ` +
      `scopeMatches=${proof.scopeMatches} resultMatches=${proof.resultMatches} storePathMatches=${proof.storePathMatches} ` +
      `storeModeMatches=${proof.storeModeMatches} storeFileOwnerMatches=${proof.storeFileOwnerMatches} ` +
      `storeDirectoryCompatible=${proof.storeDirectoryCompatible} storeDirectoryMode=${String(proof.storeDirectoryMode)} ` +
      `storeDirectoryModeMatches=${proof.storeDirectoryModeMatches} storeDirectoryOwnerMatches=${proof.storeDirectoryOwnerMatches} ` +
      `storeDirectoryNotSymlink=${proof.storeDirectoryNotSymlink} storeDirectoryNoGroupWorldWrite=${proof.storeDirectoryNoGroupWorldWrite} ` +
      `storeDirectoryContainedInPrivateRoot=${proof.storeDirectoryContainedInPrivateRoot} ` +
      `storeDirectoryContainedInPrivateHome=${proof.storeDirectoryContainedInPrivateHome} ` +
      `storeContainsWorkspace=${proof.storeContainsWorkspace} storeObserved=${proof.storeObserved}`,
    ) as Earri;
    error.trustProof = clone(proof);
    throw error;
  }
  (target as { trust?: FirstFiveTrustProof | null }).trust = clone(proof);
  return clone(proof);
}

async function scopedProcessGroup(child: ChildProcess | undefined): Promise<number | undefined> {
  const pid = child?.pid;
  if (process.platform !== "linux" || !pid || !Number.isInteger(pid) || pid <= 1) return undefined;
  try {
    const statText = await readFile(`/proc/${pid}/stat`, "utf8");
    const end = statText.lastIndexOf(")");
    if (end < 0) return undefined;
    const pgid = Number(statText.slice(end + 2).trim().split(/\s+/)[2]);
    return Number.isInteger(pgid) && pgid === pid && pgid > 1 ? pgid : undefined;
  } catch { return undefined; }
}
function groupAlive(pgid: number): boolean {
  try { process.kill(-pgid, 0); return true; }
  catch (error) { return (error as NodeJS.ErrnoException).code !== "ESRCH"; }
}
function stillAlive(child: ChildProcess | undefined, pgid: number | undefined): boolean {
  if (!child) return false;
  return (child.exitCode === null && child.signalCode === null) || (pgid !== undefined && groupAlive(pgid));
}
function sendSignal(child: ChildProcess, pgid: number | undefined, signal: NodeJS.Signals): { target: "process-group" | "process"; result: string } {
  try {
    if (pgid !== undefined && groupAlive(pgid)) { process.kill(-pgid, signal); return { target: "process-group", result: "sent" }; }
    if (child.exitCode !== null || child.signalCode !== null) return { target: pgid !== undefined ? "process-group" : "process", result: "already_gone" };
    return { target: "process", result: child.kill(signal) ? "sent" : "signal_rejected" };
  } catch (error) {
    return { target: pgid !== undefined ? "process-group" : "process", result: (error as NodeJS.ErrnoException).code === "ESRCH" ? "already_gone" : errorText(error) };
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
async function forceTermination(child: ChildProcess | undefined, pgid: number | undefined, report: FirstFiveCleanupReport, addIssue: (text: string) => void): Promise<void> {
  if (!child) { report.exitConfirmed = false; addIssue("Electron child process is unavailable for termination"); return; }
  if (!stillAlive(child, pgid)) { report.exitConfirmed = true; return; }
  for (const [signal, ms] of [["SIGTERM", LIMITS.terminate], ["SIGKILL", LIMITS.kill]] as const) {
    const sent = sendSignal(child, pgid, signal);
    report.signalReports.push({ signal, target: sent.target, result: sent.result });
    if (sent.result === "sent") { report.forcedTermination = true; report.signals.push(signal); }
    else if (sent.result !== "already_gone") addIssue(`${signal} failed: ${sent.result}`);
    if (await waitGone(child, pgid, ms)) break;
  }
  report.exitConfirmed = !stillAlive(child, pgid);
  if (!report.exitConfirmed) addIssue("Electron process tree was still alive after bounded termination");
}
async function boundedRemoveRoot(root: string): Promise<boolean> {
  try { await withTimeout(rm(root, { recursive: true, force: true, maxRetries: 2 }), LIMITS.remove, "private root removal"); }
  catch { /* profileRemoved is observed from the filesystem below */ }
  return !existsSync(root);
}
function cleanupShell(pgid: number | undefined): FirstFiveCleanupReport {
  return {
    schema: FIRST_FIVE_CLEANUP_SCHEMA, started: false, gracefulClose: null, forcedTermination: false,
    scopedProcessGroup: pgid !== undefined, pgid: pgid ?? null, signals: [], signalReports: [],
    exitConfirmed: false, profileRemoved: false, issues: [],
  };
}
async function runBoundedCleanup(app: ElectronApplication | undefined, child: ChildProcess | undefined, pgid: number | undefined, root: string): Promise<FirstFiveCleanupReport> {
  const report = cleanupShell(pgid);
  report.started = true;
  const addIssue = (text: string): void => { if (report.issues.length < 8) report.issues.push(boundedText(text, 240)); };
  try {
    if (app) {
      report.gracefulClose = "pending";
      const close = Promise.resolve().then(() => app.close()).then(
        () => ({ ok: true as const }), (error: unknown) => ({ ok: false as const, error: errorText(error) }),
      );
      const first = await waitOutcome(close, LIMITS.close);
      if (first.state === "timeout") { report.gracefulClose = "timeout"; addIssue(`graceful app.close() exceeded ${LIMITS.close}ms`); }
      else if (first.value.ok) report.gracefulClose = "closed";
      else { report.gracefulClose = "error"; addIssue(`app.close() failed: ${first.value.error}`); }
      if (report.gracefulClose !== "closed" || stillAlive(child, pgid)) {
        await forceTermination(child, pgid, report, addIssue);
        const after = await waitOutcome(close, LIMITS.settle);
        if (after.state === "timeout") addIssue(`app.close() unsettled ${LIMITS.settle}ms after termination`);
        else if (!after.value.ok) addIssue(`app.close() failed after termination: ${after.value.error}`);
      } else report.exitConfirmed = child !== undefined && !stillAlive(child, pgid);
    } else await forceTermination(child, pgid, report, addIssue);
    try {
      await withTimeout(rm(root, { recursive: true, force: true, maxRetries: 2 }), LIMITS.remove, "private root removal");
      report.profileRemoved = !existsSync(root);
      if (!report.profileRemoved) addIssue("private temporary root remained after removal");
    } catch (error) { report.profileRemoved = !existsSync(root); addIssue(`private root removal: ${errorText(error)}`); }
  } catch (error) { addIssue(`cleanup: ${errorText(error)}`); }
  return report;
}

function folderDtoList(frames: Frame[]): FirstFiveFolderDto[] {
  const out: FirstFiveFolderDto[] = [];
  for (const row of frames) {
    const id = row["id"]; const name = row["name"];
    if (typeof id === "string" && typeof name === "string") out.push({ id, name });
  }
  return out;
}
async function observeFolderStore(userData: string, folderId: string, folderName: string, canonicalWorkspace: string): Promise<FirstFiveFolderBinding["store"]> {
  const result: FirstFiveFolderBinding["store"] = {
    observed: false, fileVerified: false, mode: null, modeMatches: false,
    folderRecordFound: false, folderIdMatches: false, folderNameMatches: false, folderPathMatches: false,
  };
  try {
    const st = await lstat(join(userData, "shell.json"));
    result.fileVerified = st.isFile() && !st.isSymbolicLink();
    result.mode = st.mode & 0o777; result.modeMatches = result.fileVerified && result.mode === 0o600;
    const raw = JSON.parse(await readFile(join(userData, "shell.json"), "utf8")) as unknown;
    const rows = raw && typeof raw === "object" && Array.isArray((raw as Frame)["folders"]) ? ((raw as Frame)["folders"] as unknown[]) : [];
    const record = rows.find((entry): entry is Frame => Boolean(entry) && typeof entry === "object" && (entry as Frame)["id"] === folderId);
    result.folderRecordFound = record !== undefined;
    result.folderIdMatches = record?.["id"] === folderId;
    result.folderNameMatches = record?.["name"] === folderName;
    const recordPath = record?.["path"];
    if (typeof recordPath === "string" && isAbsolute(recordPath)) result.folderPathMatches = (await canonicalOrResolved(recordPath)) === canonicalWorkspace;
    result.observed = result.fileVerified && result.modeMatches && result.folderRecordFound && result.folderIdMatches && result.folderNameMatches && result.folderPathMatches;
  } catch { result.observed = false; }
  return result;
}

export async function launchFirstFiveElectron(fixture: FirstFiveLaunchTarget, options?: LaunchFirstFiveOptions): Promise<FirstFiveNative>;
export async function launchFirstFiveElectron(root: string, workspace: string, cli: string, options?: LaunchFirstFiveOptions): Promise<FirstFiveNative>;
export async function launchFirstFiveElectron(
  fixtureOrRoot: FirstFiveLaunchTarget | string,
  workspaceOrOptions?: string | LaunchFirstFiveOptions,
  cliOrOptions?: string | LaunchFirstFiveOptions,
  maybeOptions?: LaunchFirstFiveOptions,
): Promise<FirstFiveNative> {
  let target: FirstFiveLaunchTarget; let options: LaunchFirstFiveOptions;
  if (typeof fixtureOrRoot === "string") {
    if (typeof workspaceOrOptions !== "string" || typeof cliOrOptions !== "string") throw new Error("launchFirstFiveElectron(root, workspace, cli) requires three string paths");
    target = { root: fixtureOrRoot, workspace: workspaceOrOptions, cli: cliOrOptions }; options = maybeOptions ?? {};
  } else {
    target = fixtureOrRoot; options = workspaceOrOptions && typeof workspaceOrOptions === "object" ? workspaceOrOptions as LaunchFirstFiveOptions : {};
  }
  const appDir = resolve(options.appDirectory ?? target.appDirectory ?? defaultAppDir);
  const repoRoot = resolve(appDir, "..");
  const root = resolve(target.root); const workspace = resolve(target.workspace); const cli = resolve(target.cli);
  const workspaceName = target.workspaceName ?? basename(workspace);
  const profile = profileFor(root);
  const python = target.python ?? await resolveCliPython(repoRoot);
  let app: ElectronApplication | undefined; let child: ChildProcess | undefined; let pgid: number | undefined;

  try {
    await ensurePrivateProfile(root, profile);
    const workspaceProof = await verifyWorkspaceProof(root, workspace, workspaceName, profile, cli, python, repoRoot, target.initialFiles ?? []);
    if (!workspaceProof.observed) {
      const error = new Error(
        `first-five launch verification failed: rootPrivate=${workspaceProof.rootPrivate} workspaceCanonical=${workspaceProof.workspaceCanonical} ` +
        `gitInitialized=${workspaceProof.gitInitialized} cliExecutableVerified=${workspaceProof.cliExecutableVerified} ` +
        `cliCanonicalVerified=${workspaceProof.cliCanonicalVerified} cliNotFalse=${workspaceProof.cliNotFalse} ` +
        `cliWrapperVerified=${workspaceProof.cliWrapperVerified} pythonExecutableVerified=${workspaceProof.pythonExecutableVerified} ` +
        `profilePrivate=${workspaceProof.profilePrivate}`,
      ) as Earri;
      error.workspaceProof = clone(workspaceProof);
      throw error;
    }
    let trustedProof: FirstFiveTrustProof | null = target.trust?.verified ? clone(target.trust) : null;
    if (options.trust === true) trustedProof = await trustFirstFiveWorkspace(target);

    const env: Record<string, string> = {};
    for (const name of HOST_ENV_ALLOWLIST) { const value = process.env[name]; if (value) env[name] = value; }
    for (const [name, field] of PROFILE_ENV) { env[name] = profile[field]; await mkdir(env[name]!, { recursive: true, mode: 0o700 }); }
    // An allow-listed environment: no provider keys, no proxies, no real HOME.
    env.NO_PROXY = env.no_proxy = "127.0.0.1,localhost";
    env.SQWIDIX_CLI = cli;
    env.SQWIDIX_OWNER_API_BASE = "https://127.0.0.1:1";

    const entry = join(appDir, "dist", "main", "index.cjs");
    let entryVerified = false;
    try { const st = await stat(entry); entryVerified = st.isFile(); if (entryVerified) await access(entry, constants.R_OK); } catch { entryVerified = false; }
    if (!entryVerified) throw new Error("Build the app with `pnpm build` before the native E2E");
    const executablePath = process.env.SQWIDIX_E2E_ELECTRON ?? require("electron") as string;
    if (!isAbsolute(executablePath)) throw new Error("SQWIDIX_E2E_ELECTRON must be an absolute Electron binary path");
    let executableVerified = false;
    try { await access(executablePath, constants.X_OK); executableVerified = true; } catch { executableVerified = false; }
    if (!executableVerified) throw new Error("Electron executable is not executable");
    let loaderVerified = false;
    try { const st = await stat(loader); loaderVerified = st.isFile(); if (loaderVerified) await access(loader, constants.R_OK); } catch { loaderVerified = false; }
    if (!loaderVerified) throw new Error("Pinned Playwright Electron loader is unavailable");

    const { _electron } = await import("@playwright/test");
    app = await _electron.launch({
      executablePath,
      args: ["-r", loader, "--lang=en-US", "--disable-background-networking", "--disable-setuid-sandbox", entry],
      cwd: appDir, env, chromiumSandbox: true, timeout: LIMITS.launch,
    });
    child = app.process();
    pgid = await scopedProcessGroup(child);
    const userData = await app.evaluate(({ app: main }) => main.getPath("userData"));
    const local = relative(root, userData);
    if (local === ".." || local.startsWith(`..${sep}`) || isAbsolute(local)) throw new Error("Electron user data escaped the temporary test root");
    const startup = { userDataInsideRoot: true, dialogInstalledBeforeWindow: false, firstWindowObserved: false, domContentLoaded: false, bridgeReady: false, eventRecorderInstalled: false };

    // Only the test's native selections and confirmations are replaced; renderer, preload and bridge stay real.
    await app.evaluate(({ dialog }, paths) => {
      const d = dialog as unknown as Record<string, unknown>;
      d.showOpenDialog = async (...args: unknown[]) => {
        const opts = args.at(-1) as { properties?: string[] };
        return opts?.properties?.includes("openDirectory") ? { canceled: false, filePaths: [paths.workspace] } : { canceled: true, filePaths: [] };
      };
      d.showMessageBox = async (...args: unknown[]) => {
        const opts = args.at(-1) as { type?: string; buttons?: string[]; cancelId?: number };
        const accepted = opts?.type === "question" ? opts.buttons?.findIndex((label) => /^(allow once|allow|confirm|continue|save|apply|delete)$/i.test(label)) : undefined;
        return { response: accepted !== undefined && accepted >= 0 ? accepted : opts?.cancelId ?? 0, checkboxChecked: false };
      };
    }, { workspace });
    startup.dialogInstalledBeforeWindow = true;

    const page = await app.firstWindow({ timeout: LIMITS.window });
    startup.firstWindowObserved = true;
    await page.waitForLoadState("domcontentloaded", { timeout: LIMITS.load });
    startup.domContentLoaded = true;
    page.setDefaultTimeout(10_000);
    const waitBridgeReady = async (): Promise<void> => {
      await expect.poll(() => page.evaluate(() => typeof (window as Window & { harnessDesktop?: HarnessDesktopApi }).harnessDesktop?.rpc === "function"), { timeout: LIMITS.bridge }).toBe(true);
    };
    const installRecorder = async (seed: Frame[]): Promise<void> => {
      await page.evaluate(({ initial, limit }: { initial: Frame[]; limit: number }) => {
        const api = (window as Window & { harnessDesktop?: HarnessDesktopApi }).harnessDesktop;
        if (!api || typeof api.onEvent !== "function") throw new Error("harnessDesktop.onEvent is unavailable");
        const recorded: Frame[] = Array.isArray(initial) ? initial.slice(0, limit) : [];
        Object.assign(window, { __ffm: recorded });
        api.onEvent((event: BridgeEvent) => { if (event.kind === "cycle" && recorded.length < limit) recorded.push(event.envelope); });
      }, { initial: seed.slice(0, MAX_RECORDED_EVENTS), limit: MAX_RECORDED_EVENTS });
    };
    await waitBridgeReady();
    startup.bridgeReady = true;
    await installRecorder([]);
    startup.eventRecorderInstalled = true;
    const events = async (): Promise<Frame[]> => {
      const frames = await withTimeout(page.evaluate((limit: number) => {
        const recorded = (window as unknown as { __ffm?: unknown }).__ffm;
        return Array.isArray(recorded) ? (recorded as Frame[]).slice(0, limit) : [];
      }, MAX_RECORDED_EVENTS), LIMITS.eventRead, "cycle event read") as Frame[];
      return frames;
    };

    const folderState: { trust: FirstFiveTrustProof | null; folder: FirstFiveFolderDto | null; folders: FirstFiveFolderDto[]; binding: FirstFiveFolderBinding | null } = {
      trust: trustedProof, folder: null, folders: [], binding: null,
    };
    const bindFolder = async (bindOptions: { reload?: boolean } = {}): Promise<FirstFiveFolderBinding> => {
      const b = bridge(page);
      const chosen = await withTimeout(b.chooseFolder(), LIMITS.folderChoose, "folder.choose");
      if (!chosen) throw new Error("folder.choose returned no bound folder");
      const chosenId = typeof chosen["id"] === "string" ? chosen["id"] : "";
      const chosenName = typeof chosen["name"] === "string" ? chosen["name"] : "";
      if (!UUID_RE.test(chosenId)) throw new Error(`folder.choose returned an invalid folder id: ${boundedText(chosenId, 64)}`);
      const canonicalWorkspace = await canonicalOrResolved(workspace);
      const expectedName = basename(canonicalWorkspace);
      const workspaceMatches = chosenName === expectedName;
      if (!workspaceMatches) throw new Error(`folder.choose bound "${boundedText(chosenName, 80)}" instead of the private workspace "${boundedText(expectedName, 80)}"`);
      const listFrames = await waitFor(async () => {
        const rows = await b.folders();
        return rows.some((row) => row["id"] === chosenId) ? rows : undefined;
      }, "the bound folder in folder.list");
      let folderRows = folderDtoList(listFrames);
      const listed = folderRows.find((row) => row.id === chosenId);
      const folderListContains = listed !== undefined;
      const folderListNameMatches = listed?.name === chosenName;
      if (!folderListContains || !folderListNameMatches) throw new Error("folder.list did not confirm the selected private folder");
      const store = await observeFolderStore(userData, chosenId, chosenName, canonicalWorkspace);
      const candidate: FirstFiveFolderBinding = {
        schema: FIRST_FIVE_FOLDER_BINDING_SCHEMA, folder: { id: chosenId, name: chosenName }, folders: folderRows,
        folderId: chosenId, folderName: chosenName, workspace, workspaceName: expectedName,
        workspaceMatches, folderListContains, folderListNameMatches, store, reloaded: false,
        verified: workspaceMatches && folderListContains && folderListNameMatches && store.observed,
        display: { folderId: chosenId, folderName: boundedText(chosenName, 80), folderCount: folderRows.length, workspace: displayName(canonicalWorkspace) },
        redacted: { folderId: chosenId, folderName: boundedText(chosenName, 80), workspace: displayName(canonicalWorkspace) },
      };
      if (!candidate.verified) {
        const error = new Error(
          `private folder binding verification failed: workspaceMatches=${candidate.workspaceMatches} folderListContains=${candidate.folderListContains} ` +
          `folderListNameMatches=${candidate.folderListNameMatches} storeObserved=${candidate.store.observed} storeModeMatches=${candidate.store.modeMatches} ` +
          `folderPathMatches=${candidate.store.folderPathMatches}`,
        ) as Earri;
        error.folderBinding = clone(candidate); throw error;
      }
      if (bindOptions.reload !== false) {
        const priorEvents = await events().catch(() => []);
        await withTimeout(page.reload({ waitUntil: "domcontentloaded", timeout: LIMITS.window }), LIMITS.reload, "page reload after folder binding");
        await waitBridgeReady();
        await installRecorder(priorEvents);
        folderRows = folderDtoList(await b.folders());
        if (!folderRows.some((row) => row.id === chosenId)) throw new Error("folder.list lost the bound private folder after renderer reload");
        candidate.folders = folderRows; candidate.reloaded = true;
      }
      folderState.folder = { id: chosenId, name: chosenName }; folderState.folders = folderRows; folderState.binding = clone(candidate);
      return clone(candidate);
    };

    let cleanupPromise: Promise<FirstFiveCleanupReport> | undefined;
    let cleanupReport: FirstFiveCleanupReport | undefined;
    const cleanup = (): Promise<FirstFiveCleanupReport> => {
      if (!cleanupPromise) cleanupPromise = runBoundedCleanup(app, child, pgid, root).then((report) => { cleanupReport = report; return report; });
      return cleanupPromise.then(() => clone(cleanupReport!));
    };
    const buildDiagnostics = (): FirstFiveNativeDiagnostics => {
      const ws = clone(workspaceProof); const tr = folderState.trust ? clone(folderState.trust) : null;
      const fb = folderState.binding ? clone(folderState.binding) : null;
      const userDataDisplay = displayName(userData); const loaderDisplay = displayName(loader);
      return {
        schema: FIRST_FIVE_DIAGNOSTICS_SCHEMA, launched: true,
        app: {
          userDataInsideRoot: startup.userDataInsideRoot, userDataDisplay, dialogInstalledBeforeWindow: startup.dialogInstalledBeforeWindow,
          firstWindowObserved: startup.firstWindowObserved, domContentLoaded: startup.domContentLoaded, bridgeReady: startup.bridgeReady,
          eventRecorderInstalled: startup.eventRecorderInstalled, eventCapacity: MAX_RECORDED_EVENTS, loaderFlag: "-r",
          loaderVerified, entryVerified, executableVerified, chromiumSandbox: true,
        },
        workspace: ws,
        cli: { executableVerified: ws.cliExecutableVerified, canonicalVerified: ws.cliCanonicalVerified, notFalse: ws.cliNotFalse, wrapperVerified: ws.cliWrapperVerified, pythonExecutableVerified: ws.pythonExecutableVerified, display: { cli: ws.display.cli, python: ws.display.python, cliMode: ws.display.cliMode }, redacted: { cli: ws.redacted.cli, python: ws.redacted.python } },
        git: { initialized: ws.gitInitialized, workTreeVerified: ws.gitWorkTreeVerified, display: { workspace: ws.display.workspace } },
        profile: { private: ws.profilePrivate, directoryCount: profilePaths(profile).length, display: profileDisplay(profile) },
        project: {
          workspaceObserved: ws.observed, cliExecutableVerified: ws.cliExecutableVerified, cliCanonicalVerified: ws.cliCanonicalVerified,
          cliNotFalse: ws.cliNotFalse, cliWrapperVerified: ws.cliWrapperVerified, pythonExecutableVerified: ws.pythonExecutableVerified,
          gitInitialized: ws.gitInitialized, gitWorkTreeVerified: ws.gitWorkTreeVerified, profilePrivate: ws.profilePrivate,
          workspaceCanonical: ws.workspaceCanonical, redacted: { ...ws.redacted },
          display: { root: ws.display.root, workspace: ws.display.workspace, cli: ws.display.cli, python: ws.display.python, cliMode: ws.display.cliMode, initialFiles: [...ws.display.initialFiles] },
        },
        trust: tr, folder: fb, binding: fb ? clone(fb) : null,
        cleanup: clone(cleanupReport ?? cleanupShell(pgid)),
        display: { root: displayName(root), workspace: displayName(workspace), workspaceName: boundedText(workspaceName, 64), cli: displayName(cli), python: displayName(python), userData: userDataDisplay, loader: loaderDisplay, folder: fb ? fb.display.folderName : "" },
        redacted: { root: displayName(root), workspace: displayName(workspace), workspaceName: boundedText(workspaceName, 64), cli: displayName(cli), python: displayName(python), userData: userDataDisplay, loader: loaderDisplay, folder: fb ? fb.redacted.folderName : "" },
      };
    };
    const native: FirstFiveNative = {
      schema: FIRST_FIVE_NATIVE_SCHEMA, app, harnessApp: app, page, root, workspace, workspaceName, userData, cli, python, profile,
      get trust() { return folderState.trust; }, set trust(value) { folderState.trust = value; },
      get folder() { return folderState.folder; }, set folder(value) { folderState.folder = value; },
      get folders() { return folderState.folders; }, set folders(value) { folderState.folders = value; },
      get binding() { return folderState.binding; }, set binding(value) { folderState.binding = value; },
      get boundFolder() { return folderState.binding; }, set boundFolder(value) { folderState.binding = value; },
      get folderId() { return folderState.folder?.id ?? null; }, get folderName() { return folderState.folder?.name ?? null; },
      events, bindFolder, diagnostics: buildDiagnostics, cleanup,
    };
    if (options.bindFolder === true) await native.bindFolder({ reload: options.reloadAfterBind !== false });
    return native;
  } catch (error) {
    const wrapped = error as Earri;
    if (app) {
      const report = await runBoundedCleanup(app, child, pgid, root);
      wrapped.cleanupReport = clone(report);
    } else {
      const removed = await boundedRemoveRoot(root);
      const report = cleanupShell(undefined);
      report.started = true; report.exitConfirmed = child !== undefined && !stillAlive(child, undefined); report.profileRemoved = removed;
      wrapped.cleanupReport = report;
    }
    throw error;
  }
}

export const launchFirstFiveNative = launchFirstFiveElectron;

export async function launchTrustedFirstFiveNative(options: LaunchTrustedFirstFiveNativeOptions = {}): Promise<FirstFiveNative> {
  const appDirectory = resolve(options.appDirectory ?? defaultAppDir);
  const workspaceName = options.workspaceName ?? FIRST_FIVE_TRUSTED_WORKSPACE_NAME;
  const workspace = await prepareFirstFiveWorkspace({
    root: options.root, appDirectory, workspaceName, initialFiles: options.initialFiles, trust: true,
  });
  try {
    return await launchFirstFiveElectron(workspace, {
      appDirectory, workspaceName, trust: false, bindFolder: options.bindFolder !== false, reloadAfterBind: options.reloadAfterBind,
    });
  } catch (error) {
    await boundedRemoveRoot(workspace.root);
    throw error;
  }
}
