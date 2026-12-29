// Private, disposable project bootstrap for native Electron cases.
// It follows the proven first-five-minutes/cycle-real-sidecar pattern: create a private project
// under the lifecycle-owned temporary root, trust it with the real pinned CLI in the same private
// HOME/XDG profile, then constrain Electron's native directory picker to exactly that project and
// bind it through the real preload bridge. No provider, model catalog, secret, real HOME or
// production state is read or written.
import { spawn, type ChildProcess } from "node:child_process";
import { createHash } from "node:crypto";
import type { ElectronApplication, Page } from "@playwright/test";
import { constants, existsSync, type Stats } from "node:fs";
import { access, chmod, lstat, mkdir, readdir, readFile, realpath, rmdir, rm, stat, writeFile } from "node:fs/promises";
import { homedir, tmpdir } from "node:os";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

export const NATIVE_PROJECT_SCHEMA = "SQWIDIX_NATIVE_PROJECT" as const;
export const NATIVE_PROJECT_BINDING_SCHEMA = "SQWIDIX_NATIVE_PROJECT_BINDING" as const;
export const NATIVE_PICKER_RECEIPT_SCHEMA = "SQWIDIX_NATIVE_PICKER_RECEIPT" as const;

export type NativeProjectFailure =
  | "unsupported_platform"
  | "invalid_root"
  | "invalid_profile"
  | "invalid_project"
  | "project_exists"
  | "project_create_failed"
  | "cli_missing"
  | "cli_invalid"
  | "cli_timeout"
  | "git_failed"
  | "git_timeout"
  | "trust_failed"
  | "trust_store_invalid"
  | "picker_failed"
  | "picker_receipt_invalid"
  | "folder_bind_failed"
  | "folder_outcome_mismatch"
  | "renderer_reload_failed"
  | "cleanup_timeout"
  | "cleanup_failed";

export class NativeProjectError extends Error {
  readonly code: NativeProjectFailure;
  constructor(code: NativeProjectFailure, message: string, cause?: unknown) {
    super(`${code}: ${message}`);
    this.name = "NativeProjectError";
    this.code = code;
    if (cause !== undefined) this.cause = cause;
  }
}

export type NativeProjectProfile = {
  home: string;
  xdgConfigHome: string;
  xdgCacheHome: string;
  xdgDataHome: string;
  xdgStateHome: string;
  xdgRuntimeDir: string;
  tmpdir: string;
  userData: string;
};

export type NativeProjectTrustDecision = {
  allowed: true;
  trusted: true;
  result: "allowed";
  workspace: string;
  store: string;
  scope: "folder";
  target: string;
};

export type NativeProjectPickerSettings = {
  kind: "openDirectory";
  directory: string;
  otherRequests: "canceled";
};

export type NativeProject = {
  schema: typeof NATIVE_PROJECT_SCHEMA;
  root: string;
  workspace: string;
  workspaceName: string;
  cli: string;
  generatedCli: boolean;
  git: { executable: string; initialized: true };
  profile: NativeProjectProfile;
  trust: { store: string; decision: NativeProjectTrustDecision };
  picker: NativeProjectPickerSettings;
  cleanup: () => Promise<void>;
};

export type NativePickerReceiptSummary = {
  schema: typeof NATIVE_PICKER_RECEIPT_SCHEMA;
  calls: number;
  openDirectoryCalls: number;
  parentVerified: true;
  selectedTargetVerified: true;
};

export type NativeProjectBinding = {
  schema: typeof NATIVE_PROJECT_BINDING_SCHEMA;
  workspace: string;
  workspaceName: string;
  folder: { id: string; name: string };
  folderToken: string;
  folders: { id: string; name: string }[];
  shell: { userData: string; file: string; mode: 0o600 };
  picker: NativeProjectPickerSettings;
  pickerReceipt: NativePickerReceiptSummary;
  reloaded: boolean;
};

type CliResolution = {
  cli: string;
  generated: boolean;
  binDir?: string;
  createdBinDir?: boolean;
};

type FixtureCleanup = {
  root: string;
  workspace: string;
  profileHome: string;
  removeWorkspace: boolean;
  removeTrustStore: boolean;
  receiptPath: string;
  removeReceipt: boolean;
  generatedCli?: CliResolution;
};

type PickerCallRecord = {
  sequence: number;
  operation: "showOpenDialog";
  pre: {
    openDirectory: boolean;
    properties: string[];
    hasParent: boolean;
    parentDestroyed: boolean | null;
    titlePresent: boolean;
  };
  post: {
    resolved: true;
    canceled: boolean;
    selectedTargetMatched: boolean;
  };
};

type PickerReceipt = {
  schema: typeof NATIVE_PICKER_RECEIPT_SCHEMA;
  version: 1;
  calls: PickerCallRecord[];
  truncated: boolean;
};

type PickerInstallation = {
  root: string;
  workspace: string;
  workspaceName: string;
  userData: string;
  receiptPath: string;
};

const PROJECT_DIR_NAME = "project" as const;
const PICKER_RECEIPT_FILE = ".native-picker-receipt.json" as const;
const PICKER_PROPERTIES = new Set([
  "openDirectory", "openFile", "noResolveAliases", "multiSelections", "showHiddenFiles", "createDirectory", "promptToCreate", "treatPackageAsDirectory", "dontAddToRecent",
]);
const pickerInstallations = new WeakMap<ElectronApplication, PickerInstallation>();
const fixtureCleanups = new Map<string, FixtureCleanup>();
const LIMITS = {
  cli: 10_000,
  git: 10_000,
  terminate: 1_000,
  kill: 1_000,
  picker: 10_000,
  bridge: 10_000,
  evaluate: 10_000,
  reload: 8_000,
  cleanup: 5_000,
  poll: 100,
  maxCliStdout: 64 * 1024,
  maxCliStderr: 16 * 1024,
  maxTrustStoreBytes: 64 * 1024,
  maxShellStoreBytes: 256 * 1024,
  maxPickerReceiptBytes: 16 * 1024,
} as const;

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const PROFILE_LEAVES = {
  home: "home",
  xdgConfigHome: "config",
  xdgCacheHome: "cache",
  xdgDataHome: "data",
  xdgStateHome: "state",
  xdgRuntimeDir: "run",
  tmpdir: "tmp",
  userData: "userdata",
} as const;

const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");

function errorText(error: unknown): string {
  return (error instanceof Error ? error.message : String(error)).replace(/\s+/g, " ").trim().slice(0, 400);
}

function fail(code: NativeProjectFailure, message: string, cause?: unknown): never {
  throw new NativeProjectError(code, message, cause);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function currentUid(): number | undefined {
  return typeof process.geteuid === "function" ? process.geteuid() : undefined;
}

function delay(ms: number): Promise<void> {
  return new Promise((resolveTimer) => setTimeout(resolveTimer, ms));
}

/** True only for a strict descendant (not equal, not escaping through .. or an absolute path). */
function relativeInside(parent: string, child: string): string | null {
  if (!isAbsolute(parent) || !isAbsolute(child)) return null;
  const rel = relative(parent, child);
  if (!rel || rel === "." || rel === ".." || rel.startsWith(`..${sep}`) || isAbsolute(rel)) return null;
  return rel;
}

async function withTimeout<T>(promise: Promise<T>, ms: number, code: NativeProjectFailure, label: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      promise,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new NativeProjectError(code, `${label} did not complete within ${ms}ms`)), ms);
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

async function runBounded<T>(label: string, code: NativeProjectFailure, ms: number, task: () => Promise<T>): Promise<T> {
  try {
    return await withTimeout(Promise.resolve().then(task), ms, code, label);
  } catch (error) {
    if (error instanceof NativeProjectError) throw error;
    throw new NativeProjectError(code, `${label} failed: ${errorText(error)}`, error);
  }
}

async function lstatOptional(path: string, code: NativeProjectFailure, label: string): Promise<Stats | undefined> {
  try {
    return await lstat(path);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return undefined;
    fail(code, `${label} could not be inspected`, error);
  }
}

function assertOwned(info: Stats, code: NativeProjectFailure, label: string): void {
  const uid = currentUid();
  if (uid !== undefined && info.uid !== uid) fail(code, `${label} is not owned by the current user`);
}

async function assertPrivateDirectory(path: string, code: NativeProjectFailure, label: string): Promise<Stats> {
  const info = await lstatOptional(path, code, label);
  if (!info) fail(code, `${label} is missing`);
  if (info.isSymbolicLink() || !info.isDirectory()) fail(code, `${label} must be a real directory`);
  assertOwned(info, code, label);
  if ((info.mode & 0o777) !== 0o700) fail(code, `${label} permissions must be private mode 0700`);
  return info;
}

async function ensurePrivateDirectory(path: string, root: string, code: NativeProjectFailure, label: string): Promise<Stats> {
  if (!relativeInside(root, path)) fail(code, `${label} escaped the private root`);
  const existing = await lstatOptional(path, code, label);
  if (!existing) {
    try {
      await mkdir(path, { mode: 0o700 });
      await chmod(path, 0o700);
    } catch (error) {
      fail(code, `${label} could not be created`, error);
    }
  }
  const info = await assertPrivateDirectory(path, code, label);
  const real = await realpath(path).catch((error) => fail(code, `${label} could not be resolved`, error));
  if (real !== path || !relativeInside(root, real)) fail(code, `${label} is not a contained canonical directory`);
  return info;
}

async function assertRegularPrivateFile(
  path: string,
  code: NativeProjectFailure,
  label: string,
  mode: number,
  maxBytes: number,
): Promise<string> {
  const info = await lstatOptional(path, code, label);
  if (!info) fail(code, `${label} is missing`);
  if (info.isSymbolicLink() || !info.isFile()) fail(code, `${label} must be a regular file`);
  assertOwned(info, code, label);
  if ((info.mode & 0o777) !== mode) fail(code, `${label} permissions must be mode ${mode.toString(8).padStart(4, "0")}`);
  if (info.size > maxBytes) fail(code, `${label} exceeds the bounded fixture limit`);
  let contents: string;
  try {
    contents = await readFile(path, "utf8");
  } catch (error) {
    fail(code, `${label} could not be read`, error);
  }
  if (Buffer.byteLength(contents, "utf8") > maxBytes) fail(code, `${label} exceeds the bounded fixture limit`);
  return contents;
}

function expectedTrustStoreBody(workspace: string): string {
  return `version = 1\ntrusted = [\n  ${JSON.stringify(workspace)},\n]\n`;
}

async function validateTrustStore(storePath: string, workspace: string, homeDir: string): Promise<void> {
  if (storePath !== join(homeDir, ".sqwidix", "trusted.toml")) {
    fail("trust_store_invalid", "Trust store path is outside the private HOME");
  }
  await assertPrivateDirectory(homeDir, "trust_store_invalid", "Private HOME");
  await assertPrivateDirectory(dirname(storePath), "trust_store_invalid", "Private trust directory");
  const body = await assertRegularPrivateFile(storePath, "trust_store_invalid", "Private trust store", 0o600, LIMITS.maxTrustStoreBytes);
  if (body !== expectedTrustStoreBody(workspace)) {
    fail("trust_store_invalid", "Private trust store must contain exactly the disposable project");
  }
}

async function validatePrivateRoot(rawRoot: unknown): Promise<string> {
  if (typeof rawRoot !== "string" || !rawRoot.trim() || rawRoot.includes("\0") || !isAbsolute(rawRoot)) {
    fail("invalid_root", "root must be an absolute private temporary directory");
  }
  const info = await lstatOptional(rawRoot, "invalid_root", "Private root");
  if (!info) fail("invalid_root", "root does not exist");
  if (info.isSymbolicLink() || !info.isDirectory()) fail("invalid_root", "root must be a real directory");
  assertOwned(info, "invalid_root", "Private root");
  if ((info.mode & 0o777) !== 0o700) fail("invalid_root", "root permissions must be private mode 0700");
  let realRoot: string;
  let realTmp: string;
  try {
    realRoot = await realpath(rawRoot);
    realTmp = await realpath(tmpdir());
  } catch (error) {
    fail("invalid_root", "root or the temporary base could not be resolved", error);
  }
  if (!relativeInside(realTmp, realRoot)) fail("invalid_root", "root must live inside the private temporary base");
  const homes = [process.env.HOME, homedir()]
    .filter((value): value is string => typeof value === "string" && isAbsolute(value))
    .map((value) => resolve(value));
  if (homes.some((home) => realRoot === home || relativeInside(home, realRoot))) {
    fail("invalid_root", "root must not be the real home directory or inside it");
  }
  return realRoot;
}

async function ensurePrivateProfile(root: string): Promise<NativeProjectProfile> {
  const profile = {
    home: join(root, PROFILE_LEAVES.home),
    xdgConfigHome: join(root, PROFILE_LEAVES.xdgConfigHome),
    xdgCacheHome: join(root, PROFILE_LEAVES.xdgCacheHome),
    xdgDataHome: join(root, PROFILE_LEAVES.xdgDataHome),
    xdgStateHome: join(root, PROFILE_LEAVES.xdgStateHome),
    xdgRuntimeDir: join(root, PROFILE_LEAVES.xdgRuntimeDir),
    tmpdir: join(root, PROFILE_LEAVES.tmpdir),
    userData: join(root, PROFILE_LEAVES.userData),
  };
  for (const [key, path] of Object.entries(profile)) {
    await ensurePrivateDirectory(path, root, "invalid_profile", `Private profile ${key}`);
  }
  return profile;
}

async function assertAbsent(path: string, code: NativeProjectFailure, label: string): Promise<void> {
  const info = await lstatOptional(path, code, label);
  if (info) fail(code, `${label} already exists in the fresh private root`);
}

async function assertFreshTrustLocation(homeDir: string): Promise<void> {
  const dotDir = join(homeDir, ".sqwidix");
  const store = join(dotDir, "trusted.toml");
  await assertAbsent(store, "trust_store_invalid", "Private trust store");
  const info = await lstatOptional(dotDir, "trust_store_invalid", "Private trust directory");
  if (!info) return;
  if (info.isSymbolicLink() || !info.isDirectory()) fail("trust_store_invalid", "Private trust directory must be a real directory");
  assertOwned(info, "trust_store_invalid", "Private trust directory");
  if ((info.mode & 0o777) !== 0o700) fail("trust_store_invalid", "Private trust directory permissions must be mode 0700");
  const entries = await readdir(dotDir).catch((error) => fail("trust_store_invalid", "Private trust directory could not be read", error));
  if (entries.length !== 0) fail("trust_store_invalid", "Private trust directory must be empty before trust is recorded");
}

async function isExecutableRegularFile(path: string): Promise<boolean> {
  try {
    const real = await realpath(path);
    const info = await lstat(real);
    if (!info.isFile()) return false;
    await access(real, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

async function canonicalExecutable(path: string, label: string): Promise<string> {
  if (typeof path !== "string" || !path.trim() || path.includes("\0") || !isAbsolute(path)) {
    fail("cli_missing", `${label} must be an absolute executable path`);
  }
  let real: string;
  try {
    real = await realpath(path);
  } catch (error) {
    fail("cli_missing", `${label} does not exist`, error);
  }
  let info: Stats;
  try {
    info = await lstat(real);
  } catch (error) {
    fail("cli_missing", `${label} could not be inspected`, error);
  }
  if (!info.isFile()) fail("cli_missing", `${label} is not a regular file`);
  try {
    await access(real, constants.X_OK);
  } catch (error) {
    fail("cli_missing", `${label} is not executable`, error);
  }
  const falsePath = await realpath("/bin/false").catch(() => "/bin/false");
  if (real === falsePath) fail("cli_invalid", "Pinned isolated CLI /bin/false is not the real Sqwidix CLI");
  return real;
}

async function resolveRealCli(root: string, explicit: string | undefined): Promise<CliResolution> {
  if (explicit !== undefined) {
    return { cli: await canonicalExecutable(explicit, "CLI"), generated: false };
  }
  const envCli = process.env.SQWIDIX_CLI;
  if (envCli) {
    return { cli: await canonicalExecutable(envCli, "SQWIDIX_CLI"), generated: false };
  }
  for (const candidate of [
    join(repoRoot, "harness", ".venv", "bin", "sqwidix"),
    join(repoRoot, "harness", ".venv", "bin", "harness"),
  ]) {
    if (await isExecutableRegularFile(candidate)) {
      return { cli: await canonicalExecutable(candidate, "Checkout CLI"), generated: false };
    }
  }

  const pythonEnv = process.env.SQWIDIX_E2E_PYTHON;
  const pythonCandidate = pythonEnv && pythonEnv.trim() ? pythonEnv : join(repoRoot, "harness", ".venv", "bin", "python");
  const python = await canonicalExecutable(pythonCandidate, "Python for the first-party CLI fallback");
  const harnessSrc = join(repoRoot, "harness", "src");
  const remoteSrc = join(repoRoot, "harness-remote", "src");
  for (const [label, path] of [["harness sources", harnessSrc], ["harness-remote sources", remoteSrc]] as const) {
    const present = await stat(path).then((entry) => entry.isDirectory()).catch(() => false);
    if (!present) fail("cli_missing", `Real CLI fallback requires ${label} at ${path}`);
  }

  const binDir = join(root, "bin");
  const wrapper = join(binDir, "sqwidix");
  if (!relativeInside(root, binDir) || !relativeInside(root, wrapper)) {
    fail("invalid_root", "Generated CLI wrapper escaped the private root");
  }
  let createdBinDir = false;
  try {
    const existingBin = await lstatOptional(binDir, "cli_invalid", "Generated CLI directory");
    if (existingBin) {
      await assertPrivateDirectory(binDir, "cli_invalid", "Generated CLI directory");
      await assertAbsent(wrapper, "cli_invalid", "Generated CLI wrapper");
    } else {
      await mkdir(binDir, { mode: 0o700 });
      await chmod(binDir, 0o700);
      createdBinDir = true;
    }
    const src = `${harnessSrc}:${remoteSrc}`;
    const body = `#!/bin/sh\nexport PYTHONPATH=${JSON.stringify(src)}\nexec ${JSON.stringify(python)} -m sqwidix.cli "$@"\n`;
    await writeFile(wrapper, body, { mode: 0o700, flag: "wx" });
    await chmod(wrapper, 0o700);
    return { cli: wrapper, generated: true, binDir, createdBinDir };
  } catch (error) {
    try {
      await rm(wrapper, { force: true });
      if (createdBinDir) await rmdir(binDir);
    } catch { /* preserve the primary CLI failure */ }
    if (error instanceof NativeProjectError) throw error;
    fail("cli_invalid", "Private first-party CLI wrapper could not be created", error);
  }
}

function projectCliEnv(profile: NativeProjectProfile): Record<string, string> {
  const env: Record<string, string> = {
    HOME: profile.home,
    USERPROFILE: profile.home,
    XDG_CONFIG_HOME: profile.xdgConfigHome,
    XDG_CACHE_HOME: profile.xdgCacheHome,
    XDG_DATA_HOME: profile.xdgDataHome,
    XDG_STATE_HOME: profile.xdgStateHome,
    XDG_RUNTIME_DIR: profile.xdgRuntimeDir,
    TMPDIR: profile.tmpdir,
    PATH: process.env.PATH || "/usr/bin:/bin",
    NO_PROXY: "127.0.0.1,localhost",
    no_proxy: "127.0.0.1,localhost",
    SQWIDIX_OWNER_API_BASE: "https://127.0.0.1:1",
  };
  for (const name of ["LANG", "LC_ALL"] as const) {
    const value = process.env[name];
    if (value) env[name] = value;
  }
  return env;
}

async function stopChild(child: ChildProcess, terminateMs: number, killMs: number): Promise<void> {
  if (child.exitCode !== null || child.signalCode !== null) return;
  await new Promise<void>((resolveStop) => {
    let settled = false;
    let killTimer: ReturnType<typeof setTimeout> | undefined;
    let hardTimer: ReturnType<typeof setTimeout> | undefined;
    const done = () => {
      if (settled) return;
      settled = true;
      if (killTimer !== undefined) clearTimeout(killTimer);
      if (hardTimer !== undefined) clearTimeout(hardTimer);
      resolveStop();
    };
    child.once("exit", done);
    if (child.exitCode !== null || child.signalCode !== null) {
      done();
      return;
    }
    try {
      child.kill("SIGTERM");
    } catch {
      done();
      return;
    }
    killTimer = setTimeout(() => {
      try { child.kill("SIGKILL"); } catch { /* already gone */ }
    }, terminateMs);
    hardTimer = setTimeout(done, terminateMs + killMs);
  });
}

type CliResult = { exitCode: number | null; signalCode: NodeJS.Signals | null; stdout: string; stderr: string };

async function runCli(
  command: string,
  args: readonly string[],
  options: { cwd: string; env: Record<string, string>; timeoutMs: number },
): Promise<CliResult> {
  return await runProcess(command, args, options, { failure: "cli_invalid", timeout: "cli_timeout" });
}

async function runTrustAllow(cli: string, workspace: string, env: Record<string, string>, expectedStore: string): Promise<NativeProjectTrustDecision> {
  const result = await runCli(cli, ["trust", "allow", workspace, "--approve", "--json"], {
    cwd: workspace,
    env,
    timeoutMs: LIMITS.cli,
  });
  const lines = result.stdout.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  let decision: unknown;
  const last = lines.at(-1);
  if (last) {
    try {
      decision = JSON.parse(last);
    } catch {
      decision = undefined;
    }
  }
  if (!isRecord(decision)) {
    const tail = result.stderr.replace(/\s+/g, " ").trim().slice(0, 300);
    fail(
      "cli_invalid",
      `CLI trust allow did not return a JSON decision (exit ${result.exitCode ?? "null"}, signal ${result.signalCode ?? "none"}${tail ? `: ${tail}` : ""})`,
    );
  }
  if (decision.allowed !== true || decision.trusted !== true || decision.result !== "allowed") {
    const reason = typeof decision.reason === "string" && decision.reason
      ? decision.reason.slice(0, 300)
      : typeof decision.result === "string" ? decision.result : "declined";
    fail("trust_failed", `CLI did not trust the private project: ${reason}`);
  }
  if (result.exitCode !== 0 || result.signalCode !== null) {
    fail("trust_failed", `CLI reported trust but exited ${result.exitCode ?? "null"} (signal ${result.signalCode ?? "none"})`);
  }
  if (typeof decision.workspace !== "string" || decision.workspace !== workspace) {
    fail("trust_failed", "CLI trust decision workspace does not match the private project");
  }
  if (typeof decision.store !== "string" || decision.store !== expectedStore) {
    fail("trust_store_invalid", "CLI trust store is not the isolated private HOME store");
  }
  if (decision.scope !== "folder" || decision.target !== workspace) {
    fail("trust_failed", "CLI trust decision must be folder-scoped to the private project");
  }
  const normalized: NativeProjectTrustDecision = {
    allowed: true,
    trusted: true,
    result: "allowed",
    workspace,
    store: expectedStore,
    scope: "folder",
    target: workspace,
  };
  return normalized;
}

async function resolveGitExecutable(): Promise<string> {
  const pathEntries = (process.env.PATH || "/usr/bin:/bin").split(":").filter((entry) => entry && isAbsolute(entry));
  for (const entry of pathEntries) {
    const candidate = join(entry, "git");
    try {
      const real = await realpath(candidate);
      const info = await lstat(real);
      if (info.isFile()) {
        await access(real, constants.X_OK);
        return real;
      }
    } catch {
      // Continue through the bounded PATH lookup.
    }
  }
  fail("git_failed", "Real git executable is unavailable on PATH for the private project bootstrap");
}

function projectGitEnv(profile: NativeProjectProfile): Record<string, string> {
  const env: Record<string, string> = {
    HOME: profile.home,
    USERPROFILE: profile.home,
    XDG_CONFIG_HOME: profile.xdgConfigHome,
    XDG_CACHE_HOME: profile.xdgCacheHome,
    XDG_DATA_HOME: profile.xdgDataHome,
    XDG_STATE_HOME: profile.xdgStateHome,
    XDG_RUNTIME_DIR: profile.xdgRuntimeDir,
    TMPDIR: profile.tmpdir,
    PATH: process.env.PATH || "/usr/bin:/bin",
    GIT_CONFIG_NOSYSTEM: "1",
    GIT_CONFIG_GLOBAL: "/dev/null",
    GIT_CONFIG_SYSTEM: "/dev/null",
    GIT_TERMINAL_PROMPT: "0",
  };
  for (const name of ["LANG", "LC_ALL"] as const) {
    const value = process.env[name];
    if (value) env[name] = value;
  }
  return env;
}

async function runProcess(
  command: string,
  args: readonly string[],
  options: { cwd: string; env: Record<string, string>; timeoutMs: number },
  codes: { failure: NativeProjectFailure; timeout: NativeProjectFailure },
): Promise<CliResult> {
  return await new Promise<CliResult>((resolvePromise, rejectPromise) => {
    let child: ChildProcess;
    try {
      child = spawn(command, [...args], { cwd: options.cwd, env: options.env, stdio: ["ignore", "pipe", "pipe"] });
    } catch (error) {
      rejectPromise(new NativeProjectError(codes.failure, `Process could not be spawned: ${errorText(error)}`, error));
      return;
    }
    let stdout = "";
    let stderr = "";
    let stdoutBytes = 0;
    let stderrBytes = 0;
    let settled = false;
    let timedOut = false;
    let overflow = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finish = (error: NativeProjectError | null, result?: CliResult) => {
      if (settled) return;
      settled = true;
      if (timer !== undefined) clearTimeout(timer);
      if (error) rejectPromise(error);
      else resolvePromise(result!);
    };
    const stop = () => stopChild(child, LIMITS.terminate, LIMITS.kill);
    timer = setTimeout(() => {
      timedOut = true;
      void stop().then(() => finish(new NativeProjectError(codes.timeout, `Process did not finish within ${options.timeoutMs}ms`)));
    }, options.timeoutMs);
    child.stdout?.on("data", (chunk: Buffer) => {
      if (settled || overflow) return;
      stdoutBytes += chunk.length;
      if (stdoutBytes > LIMITS.maxCliStdout) {
        overflow = true;
        void stop().then(() => finish(new NativeProjectError(codes.failure, "Process standard output exceeded the bounded fixture limit")));
        return;
      }
      stdout += chunk.toString("utf8");
    });
    child.stderr?.on("data", (chunk: Buffer) => {
      if (settled) return;
      stderrBytes += chunk.length;
      if (stderrBytes > LIMITS.maxCliStderr) {
        const remaining = Math.max(0, LIMITS.maxCliStderr - Buffer.byteLength(stderr, "utf8"));
        if (remaining > 0) stderr += chunk.toString("utf8").slice(0, remaining);
        return;
      }
      stderr += chunk.toString("utf8");
    });
    child.once("error", (error) => {
      if (timedOut) return;
      finish(new NativeProjectError(codes.failure, `Process could not be executed: ${errorText(error)}`, error));
    });
    child.once("close", (code, signal) => {
      if (timedOut || settled) return;
      if (overflow) {
        finish(new NativeProjectError(codes.failure, "Process standard output exceeded the bounded fixture limit"));
        return;
      }
      finish(null, { exitCode: code, signalCode: signal, stdout, stderr });
    });
  });
}

async function initializeGitWorkspace(workspace: string, root: string, profile: NativeProjectProfile): Promise<{ executable: string; initialized: true }> {
  const executable = await resolveGitExecutable();
  const result = await runProcess(executable, ["init", "-q", workspace], {
    cwd: root,
    env: projectGitEnv(profile),
    timeoutMs: LIMITS.git,
  }, { failure: "git_failed", timeout: "git_timeout" });
  if (result.exitCode !== 0 || result.signalCode !== null) {
    const tail = result.stderr.replace(/\s+/g, " ").trim().slice(0, 300);
    fail(
      "git_failed",
      `git init exited ${result.exitCode ?? "null"} (signal ${result.signalCode ?? "none"})${tail ? `: ${tail}` : ""}`,
    );
  }
  const gitDir = join(workspace, ".git");
  if (!relativeInside(workspace, gitDir)) fail("git_failed", "Private git directory escaped the workspace");
  const info = await lstatOptional(gitDir, "git_failed", "Private project git directory");
  if (!info) fail("git_failed", "git init did not create a private project repository");
  if (info.isSymbolicLink() || !info.isDirectory()) fail("git_failed", "Private project git directory must be a real directory");
  assertOwned(info, "git_failed", "Private project git directory");
  const realGitDir = await realpath(gitDir).catch((error) => fail("git_failed", "Private project git directory could not be resolved", error));
  if (realGitDir !== gitDir || !relativeInside(workspace, realGitDir)) {
    fail("git_failed", "Private project git directory is not a canonical directory inside the workspace");
  }
  return { executable, initialized: true };
}

async function assertGitWorkspace(workspace: string): Promise<void> {
  const gitDir = join(workspace, ".git");
  if (!relativeInside(workspace, gitDir)) fail("invalid_project", "Project git directory escaped the workspace");
  const info = await lstatOptional(gitDir, "invalid_project", "Project git directory");
  if (!info || info.isSymbolicLink() || !info.isDirectory()) {
    fail("invalid_project", "Prepared project workspace must have a real .git directory from the trusted git bootstrap");
  }
  assertOwned(info, "invalid_project", "Project git directory");
  const realGitDir = await realpath(gitDir).catch((error) => fail("invalid_project", "Project git directory could not be resolved", error));
  if (realGitDir !== gitDir || !relativeInside(workspace, realGitDir)) {
    fail("invalid_project", "Project git directory is not a canonical directory inside the workspace");
  }
}

async function removeBounded(path: string, label: string, recursive = true): Promise<void> {
  try {
    const options: { recursive?: boolean; force?: boolean; maxRetries?: number } = recursive
      ? { recursive: true, force: true, maxRetries: 2 }
      : { force: true };
    await withTimeout(rm(path, options), LIMITS.cleanup, "cleanup_timeout", label);
  } catch (error) {
    if (error instanceof NativeProjectError) throw error;
    fail("cleanup_failed", `${label} failed: ${errorText(error)}`, error);
  }
}

async function removeEmptyDir(path: string): Promise<void> {
  try {
    await withTimeout(rmdir(path), LIMITS.cleanup, "cleanup_timeout", "Empty fixture directory removal");
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code;
    if (code === "ENOENT" || code === "ENOTEMPTY" || code === "EEXIST") return;
    if (error instanceof NativeProjectError) throw error;
    fail("cleanup_failed", "Empty fixture directory could not be removed", error);
  }
}

async function cleanupOwnedFixture(fixture: FixtureCleanup): Promise<void> {
  if (!relativeInside(fixture.root, fixture.workspace) || basename(fixture.workspace) !== PROJECT_DIR_NAME) {
    fail("cleanup_failed", "Refusing to remove a workspace outside the private root");
  }
  if (fixture.removeWorkspace) {
    await removeBounded(fixture.workspace, "Private project removal");
    if (existsSync(fixture.workspace)) fail("cleanup_failed", "Private project directory remained after removal");
  }
  if (fixture.removeReceipt) {
    if (!relativeInside(fixture.root, fixture.receiptPath) || basename(fixture.receiptPath) !== PICKER_RECEIPT_FILE) {
      fail("cleanup_failed", "Refusing to remove a picker receipt outside the private root");
    }
    await removeBounded(fixture.receiptPath, "Picker instrumentation receipt removal", false);
    if (existsSync(fixture.receiptPath)) fail("cleanup_failed", "Picker instrumentation receipt remained after removal");
  }
  if (fixture.removeTrustStore) {
    if (!relativeInside(fixture.root, fixture.profileHome)) fail("cleanup_failed", "Refusing to remove trust outside the private root");
    const store = join(fixture.profileHome, ".sqwidix", "trusted.toml");
    await removeBounded(store, "Private trust store removal", false);
    if (existsSync(store)) fail("cleanup_failed", "Private trust store remained after removal");
    await removeEmptyDir(dirname(store));
  }
  if (fixture.generatedCli?.generated) {
    const wrapper = fixture.generatedCli.cli;
    if (!relativeInside(fixture.root, wrapper) || basename(wrapper) !== "sqwidix") {
      fail("cleanup_failed", "Refusing to remove a generated CLI outside the private root");
    }
    await removeBounded(wrapper, "Generated CLI wrapper removal", false);
    if (existsSync(wrapper)) fail("cleanup_failed", "Generated CLI wrapper remained after removal");
    if (fixture.generatedCli.binDir && fixture.generatedCli.createdBinDir) {
      if (!relativeInside(fixture.root, fixture.generatedCli.binDir)) {
        fail("cleanup_failed", "Refusing to remove a generated CLI directory outside the private root");
      }
      await removeEmptyDir(fixture.generatedCli.binDir);
    }
  }
  fixtureCleanups.delete(fixture.workspace);
}

/**
 * Prepare a fresh private disposable project under a lifecycle-owned temporary root.
 * The root must already exist with private mode 0700 and contain (or allow creation of) the
 * standard private profile leaves used by native-lifecycle.ts. The real Sqwidix CLI records
 * folder trust in the isolated private HOME, and the resulting store is verified on disk.
 */
export async function prepareNativeProject(options: { root: string; cli?: string }): Promise<NativeProject> {
  if (process.platform === "win32") fail("unsupported_platform", "Native project bootstrap requires POSIX semantics");
  if (!isRecord(options)) fail("invalid_root", "options must contain a private temporary root");
  if (options.cli !== undefined && typeof options.cli !== "string") {
    fail("cli_missing", "CLI override must be an absolute executable path");
  }
  const root = await validatePrivateRoot(options.root);
  const profile = await ensurePrivateProfile(root);
  const workspace = join(root, PROJECT_DIR_NAME);
  const receiptPath = join(root, PICKER_RECEIPT_FILE);
  await assertAbsent(workspace, "project_exists", "Private project directory");
  await assertAbsent(receiptPath, "picker_receipt_invalid", "Picker instrumentation receipt");
  await assertFreshTrustLocation(profile.home);

  const cliResolution = await resolveRealCli(root, typeof options.cli === "string" ? options.cli : undefined);
  let workspaceCreated = false;
  let trustCommandStarted = false;
  try {
    try {
      await mkdir(workspace, { mode: 0o700 });
      workspaceCreated = true;
      await chmod(workspace, 0o700);
    } catch (error) {
      fail("project_create_failed", "Private project directory could not be created", error);
    }
    await assertPrivateDirectory(workspace, "project_create_failed", "Private project directory");
    const realWorkspace = await realpath(workspace).catch((error) => fail("project_create_failed", "Private project directory could not be resolved", error));
    if (realWorkspace !== workspace) fail("project_create_failed", "Private project directory must be canonical");

    const git = await initializeGitWorkspace(workspace, root, profile);
    const storePath = join(profile.home, ".sqwidix", "trusted.toml");
    trustCommandStarted = true;
    const decision = await runTrustAllow(cliResolution.cli, workspace, projectCliEnv(profile), storePath);
    await validateTrustStore(storePath, workspace, profile.home);

    const fixture: FixtureCleanup = {
      root,
      workspace,
      profileHome: profile.home,
      removeWorkspace: true,
      removeTrustStore: true,
      receiptPath,
      removeReceipt: false,
      generatedCli: cliResolution,
    };
    fixtureCleanups.set(workspace, fixture);
    let cleanupPromise: Promise<void> | undefined;
    const cleanup = (): Promise<void> => {
      if (!cleanupPromise) cleanupPromise = cleanupOwnedFixture(fixture);
      return cleanupPromise;
    };
    const picker: NativeProjectPickerSettings = {
      kind: "openDirectory",
      directory: workspace,
      otherRequests: "canceled",
    };
    return {
      schema: NATIVE_PROJECT_SCHEMA,
      root,
      workspace,
      workspaceName: PROJECT_DIR_NAME,
      cli: cliResolution.cli,
      generatedCli: cliResolution.generated,
      git,
      profile,
      trust: { store: storePath, decision },
      picker,
      cleanup,
    };
  } catch (error) {
    const primary = error instanceof NativeProjectError
      ? error
      : new NativeProjectError("invalid_root", `Native project bootstrap failed: ${errorText(error)}`, error);
    try {
      await cleanupOwnedFixture({
        root,
        workspace,
        profileHome: profile.home,
        removeWorkspace: workspaceCreated,
        removeTrustStore: trustCommandStarted,
        receiptPath,
        removeReceipt: false,
        generatedCli: cliResolution,
      });
    } catch {
      // Preserve the primary bootstrap failure; cleanup of our own disposable fixture is bounded.
    }
    throw primary;
  }
}

async function assertPreparedProject(project: NativeProject): Promise<{ root: string; workspace: string; workspaceName: string }> {
  if (!isRecord(project) || project.schema !== NATIVE_PROJECT_SCHEMA) {
    fail("invalid_project", "Expected a fixture returned by prepareNativeProject");
  }
  const root = await validatePrivateRoot(project.root);
  if (typeof project.root !== "string" || root !== project.root) fail("invalid_project", "Project root must be a canonical private root");
  const workspace = join(root, PROJECT_DIR_NAME);
  if (project.workspace !== workspace) fail("invalid_project", "Project workspace must be the disposable private project directory");
  if (project.workspaceName !== PROJECT_DIR_NAME) fail("invalid_project", "Project workspace name must match the disposable project directory");
  const workspaceName = basename(workspace);
  const realWorkspace = await realpath(workspace).catch((error) => fail("invalid_project", "Project workspace is missing", error));
  if (realWorkspace !== workspace) fail("invalid_project", "Project workspace must be a canonical real directory");
  await assertPrivateDirectory(workspace, "invalid_project", "Project workspace");
  await assertGitWorkspace(workspace);
  await validateTrustStore(join(root, "home", ".sqwidix", "trusted.toml"), workspace, join(root, "home"));
  return { root, workspace, workspaceName };
}

function assertApplication(application: ElectronApplication): void {
  if (!application || typeof application.evaluate !== "function") {
    fail("picker_failed", "ElectronApplication is required for the native project picker");
  }
}

function assertPage(page: Page): void {
  if (!page || typeof page.evaluate !== "function" || typeof page.reload !== "function") {
    fail("folder_bind_failed", "Playwright Page is required to bind the native project");
  }
}

/**
 * Constrain Electron's real open-directory dialog to the exact private project; other pickers cancel.
 * Must be installed before firstWindow so binding never needs a main-process evaluate after the window exists.
 * The installed wrapper records a bounded pre/post call receipt inside the private root.
 */
export async function installNativeProjectPicker(application: ElectronApplication, project: NativeProject): Promise<void> {
  assertApplication(application);
  const { root, workspace, workspaceName } = await assertPreparedProject(project);
  const receiptPath = join(root, PICKER_RECEIPT_FILE);
  if (!relativeInside(root, receiptPath) || basename(receiptPath) !== PICKER_RECEIPT_FILE) {
    fail("picker_failed", "Picker instrumentation receipt escaped the private root");
  }
  const existing = pickerInstallations.get(application);
  if (existing) {
    if (existing.root !== root || existing.workspace !== workspace || existing.workspaceName !== workspaceName) {
      fail("picker_failed", "Native project picker is already installed for another private project");
    }
    return;
  }
  await assertAbsent(receiptPath, "picker_receipt_invalid", "Picker instrumentation receipt");
  const fixture = fixtureCleanups.get(workspace);
  if (fixture) fixture.removeReceipt = true;
  const info = await runBounded("Constrained native folder picker", "picker_failed", LIMITS.picker, () => application.evaluate(({ dialog, app }, payload) => {
    const picker = dialog as unknown as { showOpenDialog?: unknown };
    if (!picker || typeof picker.showOpenDialog !== "function") throw new Error("Electron dialog.showOpenDialog is unavailable");
    if (!app || typeof app.getPath !== "function") throw new Error("Electron app.getPath is unavailable");
    const allowedProperties = new Set([
      "openDirectory", "openFile", "noResolveAliases", "multiSelections", "showHiddenFiles",
      "createDirectory", "promptToCreate", "treatPackageAsDirectory", "dontAddToRecent",
    ]);
    const state: { calls: PickerCallRecord[]; truncated: boolean } = { calls: [], truncated: false };
    const loadNodeModule = (name: string): unknown => {
      const proc = process as unknown as {
        getBuiltinModule?: (id: string) => unknown;
        mainModule?: { require?: (id: string) => unknown };
      };
      if (typeof proc?.getBuiltinModule === "function") {
        for (const id of [name, name.replace(/^node:/, "")]) {
          try {
            const loaded = proc.getBuiltinModule(id);
            if (loaded) return loaded;
          } catch { /* try the next loader */ }
        }
      }
      if (proc?.mainModule && typeof proc.mainModule.require === "function") return proc.mainModule.require(name);
      const runtime = globalThis as unknown as { require?: (id: string) => unknown };
      if (runtime && typeof runtime.require === "function") return runtime.require(name);
      if (typeof require === "function") return require(name);
      throw new Error("Node module loader is unavailable");
    };
    const writeReceipt = () => {
      try {
        const fsModule = loadNodeModule("node:fs") as { writeFileSync?: (path: string, data: string, options: { encoding: string; mode: number }) => void };
        if (!fsModule || typeof fsModule.writeFileSync !== "function") return;
        fsModule.writeFileSync(payload.receiptPath, JSON.stringify({
          schema: "SQWIDIX_NATIVE_PICKER_RECEIPT",
          version: 1,
          calls: state.calls,
          truncated: state.truncated,
        }), { encoding: "utf8", mode: 0o600 });
      } catch { /* the helper validates the receipt file after the bridge call */ }
    };
    picker.showOpenDialog = async (...args: unknown[]) => {
      const hasPair = args.length >= 2;
      const parent = hasPair ? args[0] : undefined;
      const rawOptions = hasPair ? args[1] : args[0];
      const options = rawOptions && typeof rawOptions === "object" ? rawOptions as Record<string, unknown> : {};
      const rawProperties = Array.isArray(options.properties) ? options.properties : [];
      const properties = rawProperties.filter((value): value is string => typeof value === "string" && allowedProperties.has(value)).slice(0, 8);
      const openDirectory = rawProperties.includes("openDirectory");
      const hasParent = Boolean(hasPair && parent && typeof parent === "object");
      let parentDestroyed: boolean | null = null;
      if (hasParent) {
        const candidate = parent as { isDestroyed?: unknown };
        if (typeof candidate.isDestroyed === "function") {
          try { parentDestroyed = Boolean((candidate.isDestroyed as () => boolean)()); } catch { parentDestroyed = null; }
        }
      }
      const result = openDirectory ? { canceled: false, filePaths: [payload.target] } : { canceled: true, filePaths: [] as string[] };
      if (state.calls.length < 8) {
        state.calls.push({
          sequence: state.calls.length + 1,
          operation: "showOpenDialog",
          pre: {
            openDirectory,
            properties,
            hasParent,
            parentDestroyed,
            titlePresent: typeof options.title === "string" && options.title.trim().length > 0,
          },
          post: {
            resolved: true,
            canceled: result.canceled,
            selectedTargetMatched: openDirectory && result.filePaths.length === 1 && result.filePaths[0] === payload.target,
          },
        });
      } else state.truncated = true;
      writeReceipt();
      return result;
    };
    return { installed: true, userData: app.getPath("userData") };
  }, { target: workspace, receiptPath }));
  if (!isRecord(info) || info.installed !== true || typeof info.userData !== "string" ||
      !info.userData || info.userData.includes("\0") || !isAbsolute(info.userData)) {
    fail("picker_failed", "Constrained native folder picker did not report a usable userData directory");
  }
  const realUserData = await realpath(info.userData).catch((error) => fail("picker_failed", "Electron userData directory is missing", error));
  if (!relativeInside(root, realUserData)) fail("picker_failed", "Electron userData escaped the private project root");
  const userDataInfo = await lstatOptional(realUserData, "picker_failed", "Electron userData directory");
  if (!userDataInfo || userDataInfo.isSymbolicLink() || !userDataInfo.isDirectory()) {
    fail("picker_failed", "Electron userData must be a real directory inside the private root");
  }
  assertOwned(userDataInfo, "picker_failed", "Electron userData directory");
  pickerInstallations.set(application, { root, workspace, workspaceName, userData: realUserData, receiptPath });
}

function pickerInstallationFor(application: ElectronApplication, root: string, workspace: string, workspaceName: string): PickerInstallation {
  const installation = pickerInstallations.get(application);
  if (!installation || installation.root !== root || installation.workspace !== workspace || installation.workspaceName !== workspaceName) {
    fail("picker_failed", "Native project picker is not installed for this Electron application; installNativeProjectPicker must run before firstWindow");
  }
  return installation;
}

async function validatePickerReceipt(installation: PickerInstallation): Promise<NativePickerReceiptSummary> {
  if (!relativeInside(installation.root, installation.receiptPath) || basename(installation.receiptPath) !== PICKER_RECEIPT_FILE) {
    fail("picker_receipt_invalid", "Picker instrumentation receipt escaped the private root");
  }
  const body = await assertRegularPrivateFile(installation.receiptPath, "picker_receipt_invalid", "Picker instrumentation receipt", 0o600, LIMITS.maxPickerReceiptBytes);
  let parsed: unknown;
  try {
    parsed = JSON.parse(body);
  } catch (error) {
    fail("picker_receipt_invalid", "Picker instrumentation receipt is not valid JSON", error);
  }
  if (!isRecord(parsed) || parsed.schema !== NATIVE_PICKER_RECEIPT_SCHEMA || parsed.version !== 1 ||
      !Array.isArray(parsed.calls) || typeof parsed.truncated !== "boolean") {
    fail("picker_receipt_invalid", "Picker instrumentation receipt has an invalid envelope");
  }
  const calls = parsed.calls;
  if (calls.length < 1 || calls.length > 8) fail("picker_receipt_invalid", "Picker instrumentation receipt must contain 1 to 8 calls");
  let openDirectoryCalls = 0;
  let parentVerified = false;
  let selectedTargetVerified = false;
  for (const [index, raw] of calls.entries()) {
    if (!isRecord(raw) || raw.sequence !== index + 1 || raw.operation !== "showOpenDialog" || !isRecord(raw.pre) || !isRecord(raw.post)) {
      fail("picker_receipt_invalid", "Picker instrumentation receipt contains an invalid call record");
    }
    const pre = raw.pre;
    const post = raw.post;
    if (typeof pre.openDirectory !== "boolean" || !Array.isArray(pre.properties) ||
        pre.properties.length > 8 || pre.properties.some((value) => typeof value !== "string" || !PICKER_PROPERTIES.has(value)) ||
        typeof pre.hasParent !== "boolean" || (pre.parentDestroyed !== null && typeof pre.parentDestroyed !== "boolean") ||
        typeof pre.titlePresent !== "boolean" || post.resolved !== true || typeof post.canceled !== "boolean" ||
        typeof post.selectedTargetMatched !== "boolean") {
      fail("picker_receipt_invalid", "Picker instrumentation receipt contains malformed pre/post fields");
    }
    if (pre.openDirectory) {
      openDirectoryCalls += 1;
      if (pre.hasParent !== true || pre.parentDestroyed !== false) {
        fail("picker_receipt_invalid", "Dialog pre-check did not observe a live parent for the open-directory request");
      }
      if (post.canceled !== false || post.selectedTargetMatched !== true || pre.properties.includes("openDirectory") !== true) {
        fail("picker_receipt_invalid", "Dialog post-check did not confirm the constrained private workspace selection");
      }
      parentVerified = true;
      selectedTargetVerified = true;
    } else if (post.canceled !== true || post.selectedTargetMatched !== false) {
      fail("picker_receipt_invalid", "Non-directory picker request was not canceled by the constrained dialog");
    }
  }
  if (openDirectoryCalls < 1 || !parentVerified || !selectedTargetVerified) {
    fail("picker_receipt_invalid", "Picker instrumentation did not confirm a constrained openDirectory call with a live parent");
  }
  return {
    schema: NATIVE_PICKER_RECEIPT_SCHEMA,
    calls: calls.length,
    openDirectoryCalls,
    parentVerified: true,
    selectedTargetVerified: true,
  };
}

async function waitForBridge(page: Page): Promise<void> {
  let lastProblem = "";
  let stopped = false;
  const probe = (async () => {
    while (!stopped) {
      try {
        const ready: unknown = await page.evaluate(() => {
          const runtime = globalThis as unknown as { harnessDesktop?: { rpc?: unknown } };
          return location.protocol === "file:" && typeof runtime.harnessDesktop?.rpc === "function";
        });
        if (ready === true) return;
      } catch (error) {
        lastProblem = errorText(error);
      }
      if (stopped) return;
      await delay(LIMITS.poll);
    }
  })();
  try {
    await withTimeout(probe, LIMITS.bridge, "folder_bind_failed", "Renderer bridge availability");
  } catch (error) {
    stopped = true;
    const detail = lastProblem ? ` (${lastProblem})` : "";
    throw new NativeProjectError("folder_bind_failed", `Renderer bridge did not become available within ${LIMITS.bridge}ms${detail}`, error);
  } finally {
    stopped = true;
  }
}

function responseError(response: unknown): string {
  if (!isRecord(response)) return "invalid RPC response";
  const error = response.error;
  if (isRecord(error)) {
    const code = typeof error.code === "string" ? error.code.slice(0, 80) : "error";
    const message = typeof error.message === "string" ? error.message.slice(0, 200) : "";
    return message ? `${code} ${message}` : code;
  }
  return "request failed";
}

function parseFolderDto(data: unknown, label: string): { id: string; name: string } {
  if (!isRecord(data) || typeof data.id !== "string" || typeof data.name !== "string") {
    fail("folder_outcome_mismatch", `${label} did not return a folder identity`);
  }
  if (!UUID_RE.test(data.id) || !data.name || data.name.includes("\0") || data.name.length > 256) {
    fail("folder_outcome_mismatch", `${label} returned an invalid folder identity`);
  }
  if (Object.keys(data).some((key) => key !== "id" && key !== "name")) {
    fail("folder_outcome_mismatch", `${label} returned unexpected folder fields`);
  }
  return { id: data.id, name: data.name };
}

function parseFolderList(data: unknown, label: string): { id: string; name: string }[] {
  if (!Array.isArray(data)) fail("folder_bind_failed", `${label} did not return a folder list`);
  const folders = data.map((entry) => parseFolderDto(entry, label));
  if (new Set(folders.map((folder) => folder.id)).size !== folders.length) {
    fail("folder_outcome_mismatch", `${label} returned duplicate folder identities`);
  }
  return folders;
}

async function waitForBoundFolderList(
  page: Page,
  expected: { id?: string; name: string },
): Promise<{ id: string; name: string }[]> {
  let stopped = false;
  let lastProblem = "";
  let lastCount: number | null = null;
  const poll = (async () => {
    while (!stopped) {
      let response: unknown;
      try {
        response = await page.evaluate(async () => {
          const runtime = globalThis as unknown as { harnessDesktop?: { rpc?: (request: unknown) => Promise<unknown> } };
          const api = runtime.harnessDesktop;
          if (!api || typeof api.rpc !== "function") throw new Error("harnessDesktop.rpc is unavailable");
          return await api.rpc({ type: "folder.list" });
        });
      } catch (error) {
        lastProblem = errorText(error);
        if (stopped) return [];
        await delay(LIMITS.poll);
        continue;
      }
      if (stopped) return [];
      if (!isRecord(response) || response.ok !== true) {
        fail("folder_bind_failed", `folder.list failed: ${responseError(response)}`);
      }
      const folders = parseFolderList(response.data, "folder.list");
      lastCount = folders.length;
      if (folders.length === 0) {
        await delay(LIMITS.poll);
        continue;
      }
      if (folders.length !== 1) {
        fail("folder_outcome_mismatch", `folder.list must contain exactly one folder, got ${folders.length}`);
      }
      const folder = folders[0]!;
      if (folder.name !== expected.name || (expected.id !== undefined && folder.id !== expected.id)) {
        fail("folder_outcome_mismatch", "folder.list does not match the actual private project");
      }
      return folders;
    }
    return [];
  })();
  try {
    return await withTimeout(poll, LIMITS.bridge, "folder_bind_failed", "Private project folder persistence");
  } catch (error) {
    stopped = true;
    if (error instanceof NativeProjectError) throw error;
    const detail = lastProblem ? ` (${lastProblem})` : "";
    const count = lastCount === null ? "" : ` (last list size ${lastCount})`;
    throw new NativeProjectError("folder_bind_failed", `folder.list did not confirm the private project within ${LIMITS.bridge}ms${count}${detail}`, error);
  } finally {
    stopped = true;
  }
}

async function validateShellStore(
  root: string,
  workspace: string,
  workspaceName: string,
  expectedId: string,
  rawUserData: string,
): Promise<{ userData: string; file: string }> {
  if (typeof rawUserData !== "string" || !rawUserData || rawUserData.includes("\0") || !isAbsolute(rawUserData)) {
    fail("folder_outcome_mismatch", "Electron userData path is invalid");
  }
  const realUserData = await realpath(rawUserData).catch((error) => fail("folder_outcome_mismatch", "Electron userData directory is missing", error));
  if (!relativeInside(root, realUserData)) fail("folder_outcome_mismatch", "Electron userData escaped the private project root");
  const userDataInfo = await lstatOptional(realUserData, "folder_outcome_mismatch", "Electron userData directory");
  if (!userDataInfo) fail("folder_outcome_mismatch", "Electron userData directory is missing");
  if (userDataInfo.isSymbolicLink() || !userDataInfo.isDirectory()) fail("folder_outcome_mismatch", "Electron userData must be a real directory");
  assertOwned(userDataInfo, "folder_outcome_mismatch", "Electron userData directory");

  const shellFile = join(realUserData, "shell.json");
  const contents = await assertRegularPrivateFile(shellFile, "folder_outcome_mismatch", "Bound folder store", 0o600, LIMITS.maxShellStoreBytes);
  let parsed: unknown;
  try {
    parsed = JSON.parse(contents);
  } catch (error) {
    fail("folder_outcome_mismatch", "Bound folder store is not valid JSON", error);
  }
  if (!isRecord(parsed) || !Array.isArray(parsed.folders)) fail("folder_outcome_mismatch", "Bound folder store has no folders list");
  if (parsed.folders.length !== 1) {
    fail("folder_outcome_mismatch", `Bound folder store must contain exactly one folder, got ${parsed.folders.length}`);
  }
  const record = parsed.folders[0];
  if (!isRecord(record) || typeof record.id !== "string" || typeof record.path !== "string" || typeof record.name !== "string") {
    fail("folder_outcome_mismatch", "Bound folder store contains an invalid folder record");
  }
  if (record.id !== expectedId || record.name !== workspaceName || record.path !== workspace) {
    fail("folder_outcome_mismatch", "Bound folder store does not identify the actual private project");
  }
  if (!isAbsolute(record.path) || record.path.includes("\0") || !relativeInside(root, record.path)) {
    fail("folder_outcome_mismatch", "Bound folder path escaped the private project root");
  }
  const workspaceInfo = await assertPrivateDirectory(workspace, "folder_outcome_mismatch", "Private project workspace");
  const boundInfo = await assertPrivateDirectory(record.path, "folder_outcome_mismatch", "Bound private project directory");
  if (workspaceInfo.dev !== boundInfo.dev || workspaceInfo.ino !== boundInfo.ino) {
    fail("folder_outcome_mismatch", "Bound folder is not the actual private project directory");
  }
  return { userData: realUserData, file: shellFile };
}

function expectedFolderToken(workspace: string): string {
  return `sha256:${createHash("sha256").update(workspace, "utf8").digest("hex").slice(0, 16)}`;
}

/** Prove through the real preload bridge that the bound folder id resolves to this workspace path. */
async function proveBridgeFolderToken(page: Page, folderId: string, workspace: string): Promise<string> {
  const expected = expectedFolderToken(workspace);
  const proof = await runBounded("Native project folder token proof", "folder_outcome_mismatch", LIMITS.evaluate, () => page.evaluate(async (id) => {
    const runtime = globalThis as unknown as { harnessDesktop?: { rpc?: (request: unknown) => Promise<unknown> } };
    const api = runtime.harnessDesktop;
    if (!api || typeof api.rpc !== "function") throw new Error("harnessDesktop.rpc is unavailable");
    return {
      granted: await api.rpc({
        type: "invoke",
        op: "cycle.grant",
        folderId: id,
        params: { text: "Native project bootstrap binding proof", approval: "careful", phase: "build" },
      }),
    };
  }, folderId));
  if (!isRecord(proof)) fail("folder_outcome_mismatch", "Renderer returned an invalid folder token proof");
  const response = proof.granted;
  if (!isRecord(response) || response.ok !== true) {
    fail("folder_bind_failed", `cycle.grant failed: ${responseError(response)}`);
  }
  const result = response.data;
  if (!isRecord(result) || result.ok !== true || result.op !== "cycle.grant" || result.exitCode !== 0) {
    fail("folder_outcome_mismatch", "cycle.grant did not confirm the bound folder token");
  }
  if (!Array.isArray(result.frames) || result.frames.length !== 1 || !isRecord(result.frames[0])) {
    fail("folder_outcome_mismatch", "cycle.grant returned an unexpected frame list");
  }
  const frame = result.frames[0];
  if (frame.type !== "cycle.grant" || typeof frame.grantId !== "string" || !UUID_RE.test(frame.grantId) ||
      typeof frame.folderToken !== "string" || typeof frame.expiresAt !== "number" || !Number.isFinite(frame.expiresAt)) {
    fail("folder_outcome_mismatch", "cycle.grant returned an invalid grant identity");
  }
  if (frame.folderToken !== expected) {
    fail("folder_outcome_mismatch", "Bridge folderToken does not match the SHA-256 derivation of the actual project path");
  }
  return frame.folderToken;
}

function bindingOf(
  workspace: string,
  workspaceName: string,
  folder: { id: string; name: string },
  folderToken: string,
  folders: { id: string; name: string }[],
  shell: { userData: string; file: string },
  pickerReceipt: NativePickerReceiptSummary,
  reloaded: boolean,
): NativeProjectBinding {
  return {
    schema: NATIVE_PROJECT_BINDING_SCHEMA,
    workspace,
    workspaceName,
    folder: { id: folder.id, name: folder.name },
    folderToken,
    folders: folders.map((entry) => ({ id: entry.id, name: entry.name })),
    shell: { userData: shell.userData, file: shell.file, mode: 0o600 },
    picker: { kind: "openDirectory", directory: workspace, otherRequests: "canceled" },
    pickerReceipt,
    reloaded,
  };
}

/** Verify the real bridge folder list and persisted app store still identify the private project. */
export async function verifyNativeProjectBinding(
  application: ElectronApplication,
  page: Page,
  project: NativeProject,
  options: { expectedFolderId?: string } = {},
): Promise<NativeProjectBinding> {
  assertApplication(application);
  assertPage(page);
  const { root, workspace, workspaceName } = await assertPreparedProject(project);
  const installation = pickerInstallationFor(application, root, workspace, workspaceName);
  await waitForBridge(page);
  const folders = await waitForBoundFolderList(page, { id: options.expectedFolderId, name: workspaceName });
  const folder = folders[0]!;
  const shell = await validateShellStore(root, workspace, workspaceName, folder.id, installation.userData);
  const pickerReceipt = await validatePickerReceipt(installation);
  const folderToken = await proveBridgeFolderToken(page, folder.id, workspace);
  return bindingOf(workspace, workspaceName, folder, folderToken, folders, shell, pickerReceipt, false);
}

/**
 * Bind the project through the real preload bridge using the picker installed before firstWindow,
 * validate the actual app folder store on disk and the bounded dialog receipt, then (by default)
 * reload the renderer once and re-verify so the renderer's initial folder.list sees the bound
 * project deterministically before waiting for Message. No main-process evaluate runs after firstWindow.
 */
export async function bindNativeProject(
  application: ElectronApplication,
  page: Page,
  project: NativeProject,
  options: { reload?: boolean } = {},
): Promise<NativeProjectBinding> {
  assertApplication(application);
  assertPage(page);
  const { root, workspace, workspaceName } = await assertPreparedProject(project);
  const installation = pickerInstallationFor(application, root, workspace, workspaceName);
  await waitForBridge(page);
  const chooseResponse = await runBounded("Native project folder binding", "folder_bind_failed", LIMITS.bridge, () => page.evaluate(async () => {
    const runtime = globalThis as unknown as { harnessDesktop?: { rpc?: (request: unknown) => Promise<unknown> } };
    const api = runtime.harnessDesktop;
    if (!api || typeof api.rpc !== "function") throw new Error("harnessDesktop.rpc is unavailable");
    return await api.rpc({ type: "folder.choose" });
  }));
  if (!isRecord(chooseResponse) || chooseResponse.ok !== true) fail("folder_bind_failed", `folder.choose failed: ${responseError(chooseResponse)}`);
  const chosen = parseFolderDto(chooseResponse.data, "folder.choose");
  if (chosen.name !== workspaceName) {
    fail("folder_outcome_mismatch", `folder.choose bound "${chosen.name}" instead of the private project "${workspaceName}"`);
  }
  const folders = await waitForBoundFolderList(page, { id: chosen.id, name: chosen.name });
  const shell = await validateShellStore(root, workspace, workspaceName, chosen.id, installation.userData);
  const pickerReceipt = await validatePickerReceipt(installation);
  const folderToken = await proveBridgeFolderToken(page, chosen.id, workspace);
  const binding = bindingOf(workspace, workspaceName, chosen, folderToken, folders, shell, pickerReceipt, false);
  if (options.reload === false) return binding;
  await runBounded("Renderer reload after project binding", "renderer_reload_failed", LIMITS.reload + 1_000, () => page.reload({
    waitUntil: "domcontentloaded",
    timeout: LIMITS.reload,
  }));
  const after = await verifyNativeProjectBinding(application, page, project, { expectedFolderId: chosen.id });
  return { ...after, reloaded: true };
}
