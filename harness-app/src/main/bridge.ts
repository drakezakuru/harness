// The local folder bridge: native folder choice + typed allowlisted operations + cycle supervisor.
// It never builds a command from renderer input — only from the allowlisted contract via buildCommand().
import { closeSync, constants, fstatSync, lstatSync, mkdirSync, openSync, readSync, realpathSync, type Stats } from "node:fs";
import { basename, isAbsolute, join } from "node:path";
import { randomUUID } from "node:crypto";
import { version as packageVersion } from "../../package.json";
import { buildCommand, contract, contractRules, type GrantKind, type OperationName } from "../shared/contract";
import {
  bridgeError,
  categoryOfExit,
  isBridgeError,
  parseRequest,
  type AppInfo,
  type AuthState,
  type BridgeError,
  type BridgeEvent,
  type FlowName,
  type FlowStartRequest,
  type FolderDto,
  type InvokeResult,
  type RpcRequest,
  type RpcResponse,
  type StreamStopResult,
} from "../shared/ipc";
import { MAX_PRESET_ARCHIVE_BYTES, PRESET_ARCHIVE_EXT_RE, type PresetArchiveChoice } from "../shared/presets";
import { ConfirmationBroker, type NativeConfirmHandler } from "./confirm";
import { CoreCatalog, isCoreCatalogOp } from "./core-catalog";
import { GrantLedger } from "./cycle/grants";
import { reduceCycleState } from "./cycle/protocol";
import { SidecarProcess } from "./cycle/sidecar-process";
import { CycleSupervisor, type SidecarFactory } from "./cycle/supervisor";
import { assertBoundFolder, assertPinnedTarget, verifiedSupportFile } from "./guard";
import { isManagedModelKey, StagedModelKey, writeManagedModelKey } from "./model-credentials";
import { redactText, redactValue } from "./redact";
import { declaredTimeout, invokeCli } from "./runner";
import { clearTaskCursor, modelTarget, ShellStore, writePrivateFile, type FolderRecord, type ModelProfile } from "./store";

export interface FolderPicker {
  selectDirectory(): Promise<string | null>;
  selectModelKeyFile?(): Promise<string | null>;
  selectPresetArchive?(): Promise<string | null>;
}

export interface ServerProfile {
  host: string;
  fingerprint: string;
}

export interface DesktopBridgeOptions {
  cli: string;
  sessionDir: string;
  ownerApiBase: string;
  picker: FolderPicker;
  store: ShellStore;
  keyFile?: string;
  knownHosts?: string;
  version?: string;
  emit?: (event: BridgeEvent) => void;
  onIdle?: () => void;
  confirm?: NativeConfirmHandler;
  unlockPrompt?: () => Promise<string | null>;
  sidecarFactory?: SidecarFactory;
}

const PASSWORD_OPS_PREFIXES = ["task.", "sync.", "server.", "parity.", "desktop.", "execution."];
const MAX_MODEL_KEY_BYTES = 16 * 1024;
const MODEL_KEY_PICK_TTL_MS = 5 * 60_000;
const MODEL_TEST_TIMEOUT_MS = 10_000;

type StreamControl = { stop(): Promise<void>; close(): Promise<void> };
type VerifiedModelKey = { path: string; dev: number; ino: number; secret: string };
type ModelKeyPick = Omit<VerifiedModelKey, "secret"> & { id: string; expiresAt: number };

/** Read only a small, regular owner-private file and verify the descriptor after opening it. */
function verifyModelKey(input: string): VerifiedModelKey {
  const isPrivateFile = (stat: Stats) =>
    stat.isFile() && (process.platform === "win32" ||
      ((stat.mode & 0o7777) === 0o600 && (process.getuid === undefined || stat.uid === process.getuid())));
  try {
    if (!isAbsolute(input) || /[\x00-\x1f\x7f]/.test(input)) throw new Error();
    const selected = lstatSync(input);
    if (!isPrivateFile(selected)) throw new Error();
    const path = realpathSync(input);
    const fd = openSync(path, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0) | (constants.O_NONBLOCK ?? 0));
    try {
      const stat = fstatSync(fd);
      if (!isPrivateFile(stat) || stat.dev !== selected.dev || stat.ino !== selected.ino || stat.size > MAX_MODEL_KEY_BYTES) throw new Error();
      const bytes = Buffer.alloc(MAX_MODEL_KEY_BYTES + 1);
      let offset = 0;
      while (offset < bytes.length) {
        const n = readSync(fd, bytes, offset, bytes.length - offset, null);
        if (n === 0) break;
        offset += n;
      }
      if (offset > MAX_MODEL_KEY_BYTES) throw new Error();
      const lines = bytes.toString("utf8", 0, offset).split(/\r?\n/).map((line) => line.trim())
        .filter((line) => line && !line.startsWith("#"));
      const raw = lines.length === 1 ? /^(?:SQWIDIX|HARNESS)_API_KEY=(.*)$/.exec(lines[0]!)?.[1] : undefined;
      const secret = raw?.trim().replace(/^["']+|["']+$/g, "");
      if (!secret || !/^[\x21-\x7e]+$/.test(secret)) throw new Error();
      return { path, dev: stat.dev, ino: stat.ino, secret };
    } finally {
      closeSync(fd);
    }
  } catch {
    throw bridgeError("forbidden", "invalid_model_key_file", "Choose a regular, owner-private 0600 file containing SQWIDIX_API_KEY=...");
  }
}

function tomlString(value: string): string {
  // JSON string escapes are compatible here except raw DEL, which TOML disallows.
  return JSON.stringify(value).replace(/\x7f/g, "\\u007f");
}

function opUsesOwnerPassword(op: OperationName): boolean {
  return PASSWORD_OPS_PREFIXES.some((p) => op.startsWith(p));
}

function rollbackRequest(folderId: string, folderPath: string, params: Record<string, unknown>) {
  return {
    folderId,
    folderPath,
    cycle: params["cycle"] as string,
    targetWriteSeq: params["targetWriteSeq"] as number,
    previewToken: params["previewToken"] as string,
    resolutions: params["resolutions"] as Record<string, "keep_current" | "revert_agent"> | undefined,
  };
}

async function containsListedModel(response: Response, model: string): Promise<boolean> {
  const reader = response.body?.getReader();
  if (!reader) return false;
  try {
    const decoder = new TextDecoder();
    let body = "";
    let size = 0;
    for (;;) {
      const chunk = await reader.read();
      if (chunk.done) break;
      size += chunk.value.byteLength;
      if (size > 4 * 1024 * 1024) return false;
      body += decoder.decode(chunk.value, { stream: true });
    }
    const catalog: unknown = JSON.parse(body + decoder.decode());
    if (!catalog || typeof catalog !== "object" || !("data" in catalog) || !Array.isArray(catalog.data)) return false;
    return catalog.data.some(entry => entry?.id === model);
  } finally {
    void reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export class LocalFolderBridge {
  private password: string | null = null;
  private unlockRevision = 0;
  private shutdownTask?: Promise<void>;
  private modelKeyPick?: ModelKeyPick;
  private fallbackModelKeyPick?: ModelKeyPick;
  private readonly stagedModelKey = new StagedModelKey();
  private modelRevision = 0;
  private readonly lifetime = new AbortController();
  private readonly streams = new Map<string, StreamControl>();
  private readonly cliRuns = new Set<Promise<InvokeResult>>();
  readonly grants = new GrantLedger();
  readonly confirmer: ConfirmationBroker;
  readonly supervisor: CycleSupervisor;
  private readonly catalog: CoreCatalog;
  private readonly presetArchives = new Map<string, { path: string; fileName: string; sizeBytes: number }>();

  constructor(private readonly opts: DesktopBridgeOptions) {
    mkdirSync(opts.sessionDir, { recursive: true, mode: 0o700 });
    this.confirmer = new ConfirmationBroker(opts.confirm);
    this.supervisor = new CycleSupervisor({
      cli: opts.cli,
      sessionDir: opts.sessionDir,
      configForFolder: (fid, fpath, model) => this.configFor({ id: fid, path: fpath, name: fid }, model),
      emit: opts.emit,
      onIdle: opts.onIdle,
      grants: this.grants,
      sidecarFactory: opts.sidecarFactory ?? ((cli, argv, cwd, callbacks) => {
        const keyFile = opts.store.modelProfile().keyFile;
        const key = keyFile ? verifyModelKey(keyFile).secret : undefined;
        return new SidecarProcess(cli, argv, cwd, callbacks, [key]);
      }),
    });
    this.catalog = new CoreCatalog({
      cli: opts.cli,
      sessionDir: opts.sessionDir,
      configFor: (folder) => this.configFor(folder ? { id: folder.id, path: folder.path, name: folder.id } : undefined),
      resolvePresetArchive: (archiveId) => {
        const entry = this.presetArchives.get(archiveId);
        if (!entry) return undefined;
        this.presetArchives.delete(archiveId);
        return entry.path;
      },
      signal: this.lifetime.signal,
    });
  }

  /** Renderer never sees `cli` path (`B4`). */
  appInfo(): AppInfo {
    return {
      version: this.opts.version ?? packageVersion,
      platform: process.platform,
      profile: this.opts.keyFile && this.opts.knownHosts ? "configured" : "missing",
      operations: Object.keys(contract.operations),
    };
  }

  authState(): AuthState {
    return { passwordSet: this.password !== null };
  }

  clearPassword(): void {
    ++this.unlockRevision;
    this.password = null;
  }

  clearModelKeySelection(): void {
    this.stagedModelKey.clear();
    this.modelKeyPick = undefined;
    this.fallbackModelKeyPick = undefined;
    ++this.modelRevision;
  }

  private requireOpen(): void {
    if (this.lifetime.signal.aborted) throw bridgeError("unavailable", "bridge_closing", "Desktop bridge is closing");
  }

  async requestUnlock(): Promise<AuthState> {
    this.requireOpen();
    if (!this.opts.unlockPrompt) {
      throw bridgeError("unavailable", "unlock_unavailable", "native unlock prompt is not configured");
    }
    const revision = ++this.unlockRevision;
    const entered = await this.opts.unlockPrompt();
    this.requireOpen();
    if (revision === this.unlockRevision && entered && !entered.includes("\0") &&
        Buffer.byteLength(entered, "utf8") <= contractRules.limits.maxPasswordBytes) {
      this.password = entered;
    }
    return this.authState();
  }

  async selectDirectory(): Promise<FolderDto | null> {
    const path = await this.opts.picker.selectDirectory();
    this.requireOpen();
    if (!path) return null;
    const real = assertBoundFolder(path);
    const folder = this.opts.store.addFolder(real, real.split(/[/\\]/).pop() || real);
    return { id: folder.id, name: folder.name };
  }

  /**
   * IPC 5 (W049-09): native archive chooser for `presets.import`.
   * Validates extension, non-symlink regular file, and size <= MAX_PRESET_ARCHIVE_BYTES in main.
   * Returns only an opaque token, filename, and size — never the absolute path.
   */
  async choosePresetArchive(): Promise<PresetArchiveChoice | null> {
    if (!this.opts.picker.selectPresetArchive) {
      throw bridgeError("unavailable", "preset_picker_unavailable", "Native preset archive picker is unavailable");
    }
    const picked = await this.opts.picker.selectPresetArchive();
    this.requireOpen();
    if (!picked) return null;
    const fileName = basename(picked);
    if (!PRESET_ARCHIVE_EXT_RE.test(fileName)) {
      throw bridgeError("invalid_request", "invalid_archive_extension", "Choose a .tar.gz, .tgz or .tar preset archive");
    }
    let st: Stats;
    try {
      st = lstatSync(picked);
    } catch {
      throw bridgeError("invalid_request", "archive_unreadable", "Preset archive could not be inspected");
    }
    if (!st.isFile() || st.isSymbolicLink()) {
      throw bridgeError("forbidden", "unsafe_archive", "Preset archive must be a regular file (not a symlink or directory)");
    }
    if (st.size <= 0 || st.size > MAX_PRESET_ARCHIVE_BYTES) {
      throw bridgeError("invalid_request", "archive_too_large", `Preset archive must be between 1 byte and ${Math.round(MAX_PRESET_ARCHIVE_BYTES / (1024 * 1024))} MiB`);
    }
    const archiveId = randomUUID();
    this.presetArchives.set(archiveId, { path: picked, fileName, sizeBytes: st.size });
    return { archiveId, fileName, sizeBytes: st.size };
  }

  listFolders(): FolderDto[] {
    return this.opts.store.folders().map((f: FolderRecord) => ({ id: f.id, name: f.name }));
  }

  forgetFolder(folderId: string): boolean {
    return this.opts.store.removeFolder(folderId);
  }

  private folder(folderId: string | undefined): FolderRecord {
    if (!folderId) throw bridgeError("forbidden", "folder_required", "a bound folder is required");
    const folder = this.opts.store.folder(folderId);
    if (!folder) throw bridgeError("forbidden", "unknown_folder", "folder is not bound to this shell");
    return folder;
  }

  private modelFrame(op: OperationName, fields: Record<string, unknown>): InvokeResult {
    return { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" };
  }

  private modelSummary(profile: ModelProfile): Record<string, unknown> {
    return {
      baseUrl: profile.baseUrl,
      model: profile.model,
      configured: this.opts.store.hasSavedModelProfile(),
      hasKeyFile: profile.keyFile !== undefined,
      keyFileName: profile.keyFile && !isManagedModelKey(this.opts.sessionDir, profile.keyFile) ? basename(profile.keyFile) : null,
      ...(profile.fallbackBaseUrl ? { fallbackBaseUrl: profile.fallbackBaseUrl } : {}),
      ...(profile.fallbackModel ? { fallbackModel: profile.fallbackModel } : {}),
      hasFallbackKeyFile: profile.fallbackKeyFile !== undefined,
      ...(profile.waitWindowS !== undefined ? { waitWindowS: profile.waitWindowS } : {}),
    };
  }

  private async modelOperation(op: OperationName, params: Record<string, unknown>): Promise<InvokeResult> {
    const saved = this.opts.store.modelProfile();
    if (op === "model.get") return this.modelFrame(op, this.modelSummary(saved));
    if (op === "model.stageKey") {
      const modelKeyId = this.stagedModelKey.stage(params["modelKeyInput"]);
      this.modelKeyPick = undefined;
      ++this.modelRevision;
      return this.modelFrame(op, { modelKeyId, keyFileName: null });
    }
    if (op === "model.pickKey") {
      if (!this.opts.picker.selectModelKeyFile) {
        throw bridgeError("unavailable", "model_key_picker_unavailable", "Native model key picker is unavailable");
      }
      const revision = this.modelRevision;
      const file = await this.opts.picker.selectModelKeyFile();
      this.requireOpen();
      if (!file) return this.modelFrame(op, { modelKeyId: null, keyFileName: null });
      if (revision !== this.modelRevision) throw bridgeError("conflict", "model_profile_changed", "Model settings changed; review the selection and retry");
      const { path, dev, ino } = verifyModelKey(file);
      const id = randomUUID();
      const pick = { id, path, dev, ino, expiresAt: Date.now() + MODEL_KEY_PICK_TTL_MS };
      if (params["pickFallbackKey"] === true) {
        this.fallbackModelKeyPick = pick;
      } else {
        this.stagedModelKey.clear();
        this.modelKeyPick = pick;
      }
      ++this.modelRevision;
      return this.modelFrame(op, { modelKeyId: id, keyFileName: basename(path) });
    }

    const target = modelTarget(params["baseUrl"], params["model"]);
    const pickId = params["modelKeyId"];
    const clear = params["clearModelKey"] === true;
    if (clear && pickId !== undefined) throw bridgeError("invalid_request", "invalid_model_key_file", "Choose or clear the key, not both");
    const staged = typeof pickId === "string" && this.stagedModelKey.has(pickId);
    const pick = this.modelKeyPick?.id === pickId ? this.modelKeyPick : undefined;
    if (pickId !== undefined && !staged && (!pick || pick.expiresAt <= Date.now())) {
      throw bridgeError("forbidden", "model_key_selection_expired", "Paste the key or choose its file again.");
    }
    const keyFile = clear || staged ? undefined : (pick?.path ?? saved.keyFile);
    const revision = this.modelRevision;
    const purpose = op === "model.test" ? "Test the model connection" : "Save the model provider";
    const consent = await this.opts.confirm?.({
      op,
      summary: `${purpose} for ${target.model} at ${target.baseUrl}${staged ? " with the pasted API key" : keyFile ? " with the selected API key file" : " without an API key"}?`,
    });
    this.requireOpen();
    if (!consent) throw bridgeError("forbidden", "confirmation_required", "Model provider confirmation was declined");
    const stagedSecret = staged ? this.stagedModelKey.get(pickId) : undefined;
    if (revision !== this.modelRevision || (pick && pick.expiresAt <= Date.now()) || (staged && !stagedSecret)) {
      throw bridgeError("conflict", "model_profile_changed", "Model settings changed; review the selection and retry");
    }

    const key = keyFile ? verifyModelKey(keyFile) : undefined;
    if (pick && (key?.dev !== pick.dev || key?.ino !== pick.ino)) {
      throw bridgeError("forbidden", "model_key_file_changed", "The key file changed; choose it again in the native picker");
    }
    if (op === "model.save") {
      const fbUrlRaw = typeof params["fallbackBaseUrl"] === "string" ? params["fallbackBaseUrl"].trim() : "";
      const fbModelRaw = typeof params["fallbackModel"] === "string" ? params["fallbackModel"].trim() : "";
      const fb = (fbUrlRaw || fbModelRaw) ? modelTarget(fbUrlRaw, fbModelRaw) : undefined;
      const fbKeyRaw = typeof params["fallbackKeyFile"] === "string" ? params["fallbackKeyFile"].trim() : "";
      const fbPickId = params["fallbackModelKeyId"];
      const clearFallback = params["clearFallbackModelKey"] === true;
      if ((!fb && (fbPickId !== undefined || fbKeyRaw)) || (fbPickId !== undefined && (clearFallback || fbKeyRaw)) || (clearFallback && fbKeyRaw)) {
        throw bridgeError("invalid_request", "invalid_model_key_file", "Choose a fallback target and a single credential option");
      }
      let fbKey: string | undefined;
      if (fbPickId !== undefined) {
        const selection = this.fallbackModelKeyPick;
        if (!selection || selection.id !== fbPickId || selection.expiresAt <= Date.now()) {
          throw bridgeError("forbidden", "model_key_selection_expired", "Choose the fallback key file again.");
        }
        const verified = verifyModelKey(selection.path);
        if (verified.dev !== selection.dev || verified.ino !== selection.ino) {
          throw bridgeError("forbidden", "model_key_file_changed", "The key file changed; choose it again in the native picker");
        }
        fbKey = verified.path;
      } else if (fbKeyRaw) {
        fbKey = verifyModelKey(fbKeyRaw).path;
      } else if (!clearFallback && fb && fb.baseUrl === saved.fallbackBaseUrl && fb.model === saved.fallbackModel) {
        fbKey = saved.fallbackKeyFile;
      }
      const waitRaw = params["waitWindowS"];
      let waitWindowS: number | undefined;
      if (waitRaw !== undefined) {
        if (typeof waitRaw !== "number" || !Number.isFinite(waitRaw) || waitRaw < 0 || waitRaw > 600) {
          throw bridgeError("invalid_request", "invalid_wait_window", "Wait window must be between 0 and 600 seconds");
        }
        if (waitRaw > 0) waitWindowS = waitRaw;
      }
      const managed = stagedSecret ? writeManagedModelKey(this.opts.sessionDir, stagedSecret) : undefined;
      const path = managed?.path ?? key?.path;
      const profile: ModelProfile = {
        ...target,
        ...(path ? { keyFile: path } : {}),
        ...(fb ? { fallbackBaseUrl: fb.baseUrl, fallbackModel: fb.model } : {}),
        ...(fbKey ? { fallbackKeyFile: fbKey } : {}),
        ...(waitWindowS !== undefined ? { waitWindowS } : {}),
      };
      try {
        this.opts.store.saveModelProfile(profile);
      } catch {
        managed?.discard();
        throw bridgeError("unavailable", "model_profile_save_failed", "Could not save the model profile. Check the application's data folder permissions and try again.");
      }
      this.clearModelKeySelection();
      // Every operation that needs a config re-generates it from the durable profile.
      return this.modelFrame(op, this.modelSummary(profile));
    }

    // Model metadata probe only. Do not redirect credentials or surface remote output/error text.
    let statusCode: number | null = null;
    let modelListed = false;
    const secret = stagedSecret ?? key?.secret;
    try {
      const response = await fetch(`${target.baseUrl}/models`, {
        method: "GET",
        redirect: "manual",
        signal: AbortSignal.any([this.lifetime.signal, AbortSignal.timeout(MODEL_TEST_TIMEOUT_MS)]),
        headers: secret ? { Authorization: `Bearer ${secret}` } : undefined,
      });
      statusCode = response.status;
      if (response.ok) modelListed = await containsListedModel(response, target.model);
      else if (response.body) void response.body.cancel().catch(() => {});
    } catch {
      // Return a bounded connectivity verdict with no remote text.
    }
    this.requireOpen();
    return this.modelFrame(op, { reachable: modelListed, statusCode, modelListed });
  }

  /** The CLI sees only a private main-generated config, for either a bound folder or desktop scope. */
  private configFor(folder?: FolderRecord, modelOverride?: string): string {
    const file = folder
      ? join(this.opts.sessionDir, "folders", `${folder.id}.toml`)
      : join(this.opts.sessionDir, "desktop.toml");
    const profile = this.opts.store.modelProfile();
    // Reject a mode/format change before use, rather than silently falling back to a different route.
    const keyFile = profile.keyFile ? verifyModelKey(profile.keyFile).path : undefined;
    const fbKeyFile = profile.fallbackKeyFile ? verifyModelKey(profile.fallbackKeyFile).path : undefined;
    const body = (folder ? `[workspace]\nroot = ${tomlString(assertBoundFolder(folder.path))}\n\n` : "") +
      `[session]\ndir = ${tomlString(this.opts.sessionDir)}\n\n` +
      `[owner]\napi_base = ${tomlString(this.opts.ownerApiBase)}\n\n` +
      `[model]\nbase_url = ${tomlString(profile.baseUrl)}\nmodel = ${tomlString(modelOverride ?? profile.model)}\n` +
      (keyFile ? `key_file = ${tomlString(keyFile)}\n` : "") +
      (profile.waitWindowS && profile.waitWindowS > 0 ? `wait_window_s = ${profile.waitWindowS}\n` : "") +
      (profile.fallbackBaseUrl && profile.fallbackModel
        ? `\n[model.fallback]\nbase_url = ${tomlString(profile.fallbackBaseUrl)}\nmodel = ${tomlString(profile.fallbackModel)}\n` +
          (fbKeyFile ? `key_file = ${tomlString(fbKeyFile)}\n` : "")
        : "");
    writePrivateFile(file, body);
    return file;
  }

  private async run(
    op: OperationName,
    params: Record<string, unknown>,
    folderId?: string,
    confirmationId?: string,
    streamId?: string,
    streamSignal?: AbortSignal,
  ): Promise<InvokeResult> {
    this.requireOpen();
    const spec = contract.operations[op];
    if (!spec) {
      throw bridgeError("invalid_request", "unknown_operation", "operation is not allowlisted");
    }

    if (spec.folder === "required" && !folderId) {
      throw bridgeError("forbidden", "folder_required", `${op}: a bound folder is required`);
    }
    if (spec.folder === "none" && folderId) {
      throw bridgeError("invalid_request", "invalid_request", `${op} does not accept folderId`);
    }

    const folder = folderId ? this.folder(folderId) : undefined;
    const boundPath = folder ? assertBoundFolder(folder.path) : undefined;

    if (spec.confirmation === "native" && op !== "model.save") {
      this.confirmer.consume({ confirmationId, op, folderId: folder?.id, params });
    }

    // Session presets / subagent templates: fixed core CLI argv built in main (contract 4, 0.1.4.6).
    if (isCoreCatalogOp(op)) {
      const running = this.catalog.run(op, params, folder && boundPath ? { id: folder.id, path: boundPath } : undefined);
      this.cliRuns.add(running);
      try {
        return await running;
      } finally {
        this.cliRuns.delete(running);
        this.opts.onIdle?.();
      }
    }

    // Host / Sidecar supervisor routes (`bridge-contract.json` v2)
    if (spec.transport === "host" || (spec.transport === "sidecar" && op !== "cycle.start")) {
      return this.dispatchSupervisor(op, params, folder?.id, boundPath);
    }

    if (op === "cycle.start") {
      if (!folder || !boundPath) {
        throw bridgeError("forbidden", "folder_required", "cycle.start requires a bound folder");
      }
      return this.supervisor.startCycle({ folderId: folder.id, folderPath: boundPath, params });
    }

    const stagingId = typeof params["stagingId"] === "string" ? params["stagingId"] : undefined;

    // Grant enforcement (`B3`): NEVER skipped when folder is absent because grant ops have `folder: "required"`.
    if (spec.grant) {
      if (!folder) {
        throw bridgeError("forbidden", "folder_required", `${op}: a bound folder is required`);
      }
      const grantKind = spec.grant as Exclude<GrantKind, "cycle">;
      if (grantKind === "preview") {
        // Single-use grant consumed SYNCHRONOUSLY BEFORE any `await`.
        if (!this.grants.consume("preview", folder.id, stagingId)) {
          throw bridgeError(
            "forbidden",
            "grant_missing",
            `no preview grant for this folder; run sync.preview first`,
          );
        }
      } else if (!this.grants.has(grantKind, folder.id, stagingId)) {
        throw bridgeError(
          "forbidden",
          "grant_missing",
          `no ${grantKind} grant for this folder; run the preceding diff/apply step first`,
        );
      }
    }

    const applyLockKey =
      folder && op === "sync.apply" ? this.grants.acquireApplyLock(folder.id, stagingId) : undefined;

    try {
      const keyFile = verifiedSupportFile(this.opts.keyFile, true);
      const knownHosts = verifiedSupportFile(this.opts.knownHosts, false);
      const built = buildCommand(op, params, {
        config: this.configFor(folder),
        keyFile,
        knownHosts,
        workspace: boundPath,
      });
      const env =
        this.password && opUsesOwnerPassword(op) ? { HARNESS_OWNER_PASSWORD: this.password } : undefined;
      if (folderId && spec.resetCursor) {
        clearTaskCursor(this.opts.sessionDir, String(params["taskId"] ?? ""));
      }

      const secretExtras = [this.password ?? undefined];
      const invocation = invokeCli(this.opts.cli, op, built, {
        timeoutMs: declaredTimeout(op),
        cwd: boundPath ?? this.opts.sessionDir,
        env,
        signal: streamSignal ? AbortSignal.any([streamSignal, this.lifetime.signal]) : this.lifetime.signal,
        onFrame: streamId
          ? (frame) => this.opts.emit?.({ kind: "frame", streamId, op, frame: redactValue(frame, secretExtras) })
          : undefined,
        onState: streamId
          ? (state, attempt) => this.opts.emit?.({ kind: "state", streamId, op, state, attempt })
          : undefined,
      });
      this.cliRuns.add(invocation);
      let result: InvokeResult;
      try {
        result = await invocation;
      } finally {
        this.cliRuns.delete(invocation);
        this.opts.onIdle?.();
      }

      if (result.ok && folder && spec.issuesGrant && spec.issuesGrant !== "cycle") {
        this.grants.issue(spec.issuesGrant, folder.id, stagingId);
      }
      return {
        ...result,
        frames: redactValue(result.frames, secretExtras),
        text: redactText(result.text, secretExtras),
        ...(result.error
          ? {
              error: {
                ...result.error,
                message: redactText(result.error.message, secretExtras),
              },
            }
          : {}),
      };
    } finally {
      this.grants.releaseApplyLock(applyLockKey);
    }
  }

  private async dispatchSupervisor(
    op: OperationName,
    params: Record<string, unknown>,
    folderId?: string,
    folderPath?: string,
  ): Promise<InvokeResult> {
    switch (op) {
      case "cycle.grant":
        return this.supervisor.grantCycle({ folderId: folderId!, folderPath: folderPath!, params });
      case "cycle.btw":
      case "cycle.steer":
      case "cycle.stop":
      case "cycle.answer":
      case "cycle.permission":
      case "cycle.planApprove":
      case "cycle.limitsUpdate":
      case "cycle.findingsTriage":
        return this.supervisor.forwardCommand({ op, folderId: folderId!, params });
      case "cycle.status": {
        const folders = !folderId ? this.opts.store.folders().flatMap(({ id, path }) => {
          try { return [{ id, path: assertBoundFolder(path) }]; } catch { return []; }
        }) : undefined;
        await this.supervisor.recoverStatus({ folderId, params });
        const status = this.supervisor.status({ folderId, folderPath, params, folders });
        const names = new Map(this.opts.store.folders().map(folder => [folder.id, folder.name]));
        const label = (row: Record<string, unknown>) => ({ ...row, folderName: names.get(String(row["folderId"])) ?? "" });
        return { ...status, frames: status.frames.map(frame => Array.isArray(frame["cycles"])
          ? { ...frame, cycles: frame["cycles"].map(label) } : label(frame)) };
      }
      case "cycle.stopAll":
        return this.supervisor.stopAll(typeof params["reason"] === "string" ? params["reason"] : "global_stop");
      case "cycle.diff":
        return this.supervisor.diffCycle({ folderId: folderId!, folderPath: folderPath!, cycle: String(params["cycle"]) });
      case "cycle.rewindPoints":
        return this.supervisor.rewindPoints({ folderId: folderId!, folderPath: folderPath!, cycle: String(params["cycle"]) });
      case "cycle.rollbackPreview":
        return this.supervisor.rollbackPreview({
          folderId: folderId!,
          folderPath: folderPath!,
          cycle: String(params["cycle"]),
          targetWriteSeq: params["targetWriteSeq"] as number,
        });
      case "cycle.rollback":
        return this.supervisor.rollbackCycle(rollbackRequest(folderId!, folderPath!, params));
      case "cycle.export":
        return this.supervisor.exportCycle({
          folderId: folderId!,
          folderPath: folderPath!,
          cycle: String(params["cycle"]),
          format: params["exportFormat"] as "markdown" | "json",
        });
      case "diagnostics.bundle":
        return this.supervisor.diagnosticsBundle({ folderId, folderPath, params });
      case "workspace.settings":
        return this.supervisor.settings(folderPath!, String(params["settingsSection"]));
      case "model.get":
      case "model.pickKey":
      case "model.stageKey":
      case "model.save":
      case "model.test":
        return this.modelOperation(op, params);
      case "commands.list":
        return this.supervisor.listCommands(folderPath!);
      case "commands.preview":
        return this.supervisor.previewCommand(
          folderPath!,
          String(params["commandName"]),
          typeof params["argsText"] === "string" ? params["argsText"] : "",
        );
      case "roles.save":
        return this.supervisor.saveRole(folderPath, String(params["role"]), String(params["roleMarkdown"]));
      case "mcp.testConnection":
        return this.supervisor.testMcpConnection(folderPath!, String(params["serverName"]));
      default:
        throw bridgeError("invalid_request", "unknown_operation", `unsupported supervisor op ${op}`);
    }
  }

  selectDirectoryAndBind = () => this.selectDirectory();
  previewSync = (folderId: string) => this.run("sync.preview", {}, folderId);
  uploadWorkspace = async (folderId: string, profile: ServerProfile) => {
    assertPinnedTarget(profile.host, profile.fingerprint);
    return this.run("sync.upload", {}, folderId);
  };
  downloadWorkspace = (folderId: string, stagingId: string, runId: string, confirmationId?: string) =>
    this.run("sync.download", { stagingId, runId }, folderId, confirmationId);
  applyDiff = (folderId: string, stagingId: string, files: string[]) =>
    this.run("sync.apply", { stagingId, files }, folderId);
  runCliDoctor = () => this.run("doctor", {});

  private progress(
    flowId: string,
    flow: FlowName,
    step: string,
    state: "running" | "done" | "failed",
    frame?: InvokeResult["frames"][number],
    error?: BridgeError,
  ): void {
    this.opts.emit?.({ kind: "progress", flowId, flow, step, state, ...(frame ? { frame } : {}), ...(error ? { error } : {}) });
  }

  private async step(
    flowId: string,
    flow: FlowName,
    op: OperationName,
    params: Record<string, unknown>,
    folderId: string,
    confirmationId?: string,
  ): Promise<InvokeResult> {
    this.progress(flowId, flow, op, "running");
    const result = await this.run(op, params, folderId, confirmationId);
    this.progress(flowId, flow, op, result.ok ? "done" : "failed", result.frames[0], result.error);
    return result;
  }

  /** Orchestrates one allowlisted flow. */
  private async executeFlow(flowId: string, request: FlowStartRequest & { type: "flow.start" }): Promise<void> {
    const folderId = this.folder(request.folderId).id;
    const flow = request.flow;
    const fail = (error?: BridgeError) =>
      this.progress(flowId, flow, "complete", "failed", undefined, error ?? bridgeError("protocol", "flow_failed", "flow did not complete"));
    try {
      if (flow === "upload" || flow === "run") {
        const preview = await this.step(flowId, flow, "sync.preview", {}, folderId);
        if (!preview.ok) return fail(preview.error);
        if (!this.grants.has("preview", folderId)) {
          return fail(bridgeError("forbidden", "grant_missing", "preview did not issue a grant"));
        }
        const next =
          flow === "upload"
            ? await this.step(flowId, flow, "sync.upload", {}, folderId)
            : await this.step(flowId, flow, "task.run", { commandId: request.commandId, prompt: request.prompt }, folderId);
        this.grants.consume("preview", folderId);
        if (!next.ok) return fail(next.error);
        this.progress(flowId, flow, "complete", "done");
        return;
      }
      // sync.download in flow requires explicit native confirmation if broker has a handler
      const downloadParams = { stagingId: request.stagingId, runId: request.runId };
      let downloadConfId: string | undefined;
      if (contract.operations["sync.download"]?.confirmation === "native") {
        const res = await this.confirmer.requestConfirmation({
          op: "sync.download",
          folderId,
          params: downloadParams,
          summary: `Download staging ${request.stagingId}`,
        });
        if (!res.confirmed) {
          return fail(bridgeError("forbidden", "confirmation_required", "owner declined download"));
        }
        downloadConfId = res.confirmationId;
      }
      const download = await this.step(flowId, flow, "sync.download", downloadParams, folderId, downloadConfId);
      if (!download.ok) return fail(download.error);
      const diff = await this.step(flowId, flow, "sync.diff", { stagingId: request.stagingId }, folderId);
      if (!diff.ok) return fail(diff.error);
      this.progress(flowId, flow, "complete", "done");
    } catch (err) {
      fail(isBridgeError(err) ? err : bridgeError("protocol", "flow_error", err instanceof Error ? err.message : String(err)));
    }
  }

  hasBackgroundWork(): boolean {
    return this.supervisor.hasBackgroundWork() || this.cliRuns.size > 0;
  }

  shutdown(opts?: { timeoutMs?: number }): Promise<void> {
    if (this.shutdownTask) return this.shutdownTask;
    this.lifetime.abort();
    this.clearPassword();
    this.clearModelKeySelection();
    this.grants.clearAll();
    const streams = [...this.streams.values()];
    const runs = [...this.cliRuns];
    this.shutdownTask = Promise.all([
      Promise.allSettled([...streams.map((stream) => stream.close()), ...runs]),
      // Only the supervisor sends shutdown to sidecars. Do not concurrently send stream.stop.
      this.supervisor.shutdown(opts?.timeoutMs ?? 5000),
    ]).then(() => {
      this.streams.clear();
      this.opts.emit?.({ kind: "shutdown", reason: "close" });
    });
    return this.shutdownTask;
  }

  private streamError(err: unknown): BridgeError {
    const extras = [this.password ?? undefined];
    return isBridgeError(err)
      ? { ...err, message: redactText(err.message, extras) }
      : bridgeError("protocol", "stream_error", redactText(err instanceof Error ? err.message : String(err), extras));
  }

  private startCycleStream(streamId: string, request: Extract<RpcRequest, { type: "stream.start" }>): void {
    const folder = this.folder(request.folderId);
    let unsubscribe: (() => void) | undefined;
    let closed = false;
    let stopTask: Promise<void> | undefined;
    const close = async () => {
      closed = true;
      unsubscribe?.();
      this.streams.delete(streamId);
    };
    const state = (value: "starting" | "running" | "ended" | "failed", error?: BridgeError) =>
      this.opts.emit?.({ kind: "state", streamId, op: "cycle.start", state: value, attempt: 1,
        ...(value === "ended" ? { exitCode: 0 } : {}), ...(error ? { error, exitCode: error.exitCode } : {}) });

    const handshake = this.run("cycle.start", request.params ?? {}, folder.id, request.confirmationId).then((result) => {
      const frame = result.frames.find((item) => item.type === "cycle.start");
      const cycle = frame?.["cycle"], generation = frame?.["generation"];
      if (!result.ok || typeof cycle !== "string" || typeof generation !== "string") {
        throw result.error ?? bridgeError("protocol", "sidecar_protocol", "Missing cycle attempt in start response");
      }
      if (!closed) {
        this.opts.emit?.({ kind: "frame", streamId, op: "cycle.start", frame: result.frames[0]! });
        state("running");
        unsubscribe = this.supervisor.subscribeFollow({
          streamId, folderId: folder.id, cycle, emitEvents: false,
          onTerminal: (envelope) => {
            if (closed) return;
            const terminal = reduceCycleState("running", envelope).state;
            if (terminal === "error" || terminal === "crashed") {
              state("failed", bridgeError("unavailable", "cycle_failed", "Sidecar reported a terminal cycle error"));
            } else {
              state("ended");
            }
            void close();
          },
        });
        if (closed) unsubscribe(); // Handles a synchronous terminal replay as well.
      }
      return { cycle, generation };
    }).catch((err: unknown) => {
      if (!closed) {
        state("failed", this.streamError(err));
        void close();
      }
      return null;
    });

    this.streams.set(streamId, {
      close,
      stop: () => stopTask ??= (async () => {
        const attempt = await handshake;
        if (!attempt || closed || this.lifetime.signal.aborted) return;
        try {
          await this.supervisor.forwardCommand({
            op: "cycle.stop", folderId: folder.id,
            params: { cycle: attempt.cycle, expectedGeneration: attempt.generation, stopMode: "graceful", stopTarget: "cycle", reason: "stream_stop" },
          });
        } catch (err) {
          if (!isBridgeError(err) || !["cycle_terminal", "stale_generation"].includes(err.code)) throw err;
        }
        // Remain attached until the terminal event, not just until the stop acknowledgement.
      })().catch((err: unknown) => {
        stopTask = undefined;
        throw err;
      }),
    });
    state("starting");
  }

  async handle(request: RpcRequest): Promise<unknown> {
    this.requireOpen();
    switch (request.type) {
      case "app.info":
        return this.appInfo();
      case "folder.choose":
        return this.selectDirectory();
      case "preset.chooseArchive":
        return this.choosePresetArchive();
      case "folder.list":
        return this.listFolders();
      case "folder.forget":
        return this.forgetFolder(request.folderId);
      case "auth.requestUnlock":
        return this.requestUnlock();
      case "auth.clear":
        this.clearPassword();
        return this.authState();
      case "auth.state":
        return this.authState();
      case "confirm.request": {
        const folder = request.folderId ? this.folder(request.folderId) : undefined;
        const params = request.params ?? {};
        let folderPath = folder?.path;
        let summary = `Confirm ${request.op}${folder ? ` on ${folder.name}` : ""}`;
        if (request.op === "cycle.rollback") {
          if (!folder) throw bridgeError("forbidden", "folder_required", "cycle.rollback: a bound folder is required");
          folderPath = assertBoundFolder(folder.path);
          summary = this.supervisor.rollbackConfirmationSummary(rollbackRequest(folder.id, folderPath, params));
        } else if (request.op === "presets.import") {
          const id = String(params["archiveId"] ?? "");
          const entry = this.presetArchives.get(id);
          if (!entry) throw bridgeError("invalid_request", "unknown_archive", "presets.import: archive selection expired or unknown; choose the file again");
          const kb = Math.max(1, Math.round(entry.sizeBytes / 1024));
          const trustNote = params["presetImportTrust"] === true ? " (owner requested --trust)" : " (imported untrusted/read-only)";
          summary = `Import preset archive "${entry.fileName}" (${kb} KiB)${trustNote}. Secrets are never imported (refs_only).`;
        }
        return this.confirmer.requestConfirmation({ op: request.op, folderId: folder?.id, folderPath, params, summary });
      }
      case "invoke":
        return this.run(request.op, request.params ?? {}, request.folderId, request.confirmationId);
      case "stream.start": {
        const spec = contract.operations[request.op];
        if (!spec) {
          throw bridgeError("invalid_request", "unknown_operation", "operation is not allowlisted");
        }
        if (spec.folder === "required" && !request.folderId) {
          throw bridgeError("forbidden", "folder_required", `${request.op}: a bound folder is required`);
        }
        if (request.folderId) {
          this.folder(request.folderId);
        }
        const streamId = randomUUID();
        if (request.op === "cycle.start") {
          this.startCycleStream(streamId, request);
          return { streamId };
        }
        if (request.op === "cycle.follow") {
          const folder = this.folder(request.folderId);
          let unsub: (() => void) | undefined;
          let closed = false;
          const close = async () => {
            closed = true;
            unsub?.();
            this.streams.delete(streamId);
          };
          unsub = this.supervisor.subscribeFollow({
            streamId,
            folderId: folder.id,
            cycle: String(request.params?.["cycle"]),
            afterSeq: typeof request.params?.["afterSeq"] === "number" ? request.params["afterSeq"] : undefined,
            onTerminal: () => {
              if (closed) return;
              void close();
              this.opts.emit?.({ kind: "state", streamId, op: "cycle.follow", state: "ended", attempt: 1, exitCode: 0 });
            },
          });
          if (closed) unsub();
          else this.streams.set(streamId, { stop: close, close });
          return { streamId };
        }

        const ac = new AbortController();
        const done = this.run(request.op, request.params ?? {}, request.folderId, request.confirmationId, streamId, ac.signal)
          .then((result) => {
            this.opts.emit?.({
              kind: "state",
              streamId,
              op: request.op,
              state: result.error?.code === "cancelled_local" ? "cancelled_local" : result.ok ? "ended" : "failed",
              attempt: 1,
              exitCode: result.exitCode,
              error: result.error,
            });
          })
          .catch((err) => {
            const safeErr = this.streamError(err);
            this.opts.emit?.({
              kind: "state",
              streamId,
              op: request.op,
              state: "failed",
              attempt: 1,
              exitCode: null,
              error: safeErr,
            });
          })
          .finally(() => {
            this.streams.delete(streamId);
          });
        const stop = async () => { ac.abort(); await done; };
        this.streams.set(streamId, { stop, close: stop });
        return { streamId };
      }
      case "stream.stop": {
        const stream = this.streams.get(request.streamId);
        if (!stream) {
          return { status: "not_found" } satisfies StreamStopResult;
        }
        await stream.stop();
        return { status: "stopped" } satisfies StreamStopResult;
      }
      case "flow.start": {
        const flowId = randomUUID();
        void this.executeFlow(flowId, request);
        return { flowId };
      }
    }
  }

  /** Single narrow IPC entry: parse (refuse unknown fields), then execute. */
  async rpc(raw: unknown): Promise<RpcResponse> {
    try {
      const request = parseRequest(raw);
      return { ok: true, data: await this.handle(request) };
    } catch (err) {
      // The stage request can contain a credential even when contract parsing rejected it.
      // Keep validation errors fixed, not derived from the request (including unknown field names).
      if (typeof raw === "object" && raw !== null && (raw as { op?: unknown }).op === "model.stageKey") {
        return { ok: false, error: bridgeError("invalid_request", "invalid_model_key_input", "Paste the API key by itself, without spaces, wrapping quotes, or line breaks.") };
      }
      const secretExtras = [this.password ?? undefined];
      const error = isBridgeError(err)
        ? { ...err, message: redactText(err.message, secretExtras) }
        : bridgeError("protocol", "bridge_error", redactText(err instanceof Error ? err.message : String(err), secretExtras));
      return { ok: false, error };
    }
  }
}

export function failureOfExit(code: number): BridgeError {
  return bridgeError(categoryOfExit(code), `exit_${code}`, "CLI refused the operation", code);
}
