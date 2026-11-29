// The local folder bridge: native folder choice + typed preview/upload/download/diff/apply/doctor.
// It never builds a command from renderer input — only from the allowlisted contract via buildCommand().
// Multi-step desktop flows (Preview→Upload, Download→diff, Preview→run) are orchestrated here with explicit grants:
// the renderer names only a flow + DTO, while this process enforces that the owner saw the effect before it happened.
import { existsSync, mkdirSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { randomUUID } from "node:crypto";
import { buildCommand, contract, type OperationName } from "../shared/contract";
import {
  bridgeError, categoryOfExit, parseRequest, type AppInfo, type AuthState, type BridgeError,
  type BridgeEvent, type FlowName, type FlowStartRequest, type FolderDto, type InvokeResult, type RpcRequest,
} from "../shared/ipc";
import { assertBoundFolder, assertPinnedTarget } from "./guard";
import { declaredTimeout, invokeCli } from "./runner";
import { clearTaskCursor, ShellStore, type FolderRecord } from "./store";

export interface FolderPicker {
  selectDirectory(): Promise<string | null>;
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
}

type GrantKind = "preview" | "diff" | "apply";

export class LocalFolderBridge {
  private password: string | null = null;
  private readonly streams = new Map<string, string>();
  /** Grant ledger (contract `grants`): preview is single-use per folder; diff is per folder+staging, held while one apply runs. */
  private readonly grants = new Map<string, number>();
  private readonly applying = new Set<string>();

  constructor(private readonly opts: DesktopBridgeOptions) {
    mkdirSync(opts.sessionDir, { recursive: true, mode: 0o700 });
  }

  appInfo(): AppInfo {
    return {
      version: this.opts.version ?? "0.1.0",
      platform: process.platform,
      profile: this.opts.keyFile && this.opts.knownHosts ? "configured" : "missing",
      cli: this.opts.cli,
      operations: Object.keys(contract.operations),
    };
  }

  authState(): AuthState {
    return { passwordSet: this.password !== null };
  }

  /** The password is kept in memory only and injected into the child env; it is never written to disk or logged. */
  setPassword(password: string): void {
    this.password = password;
  }

  clearPassword(): void {
    this.password = null;
  }

  async selectDirectory(): Promise<FolderDto | null> {
    const path = await this.opts.picker.selectDirectory();
    if (!path) return null;
    const real = assertBoundFolder(path);
    const folder = this.opts.store.addFolder(real, real.split(/[/\\]/).pop() || real);
    return { id: folder.id, name: folder.name };
  }

  listFolders(): FolderDto[] {
    return this.opts.store.folders().map((f: FolderRecord) => ({ id: f.id, name: f.name }));
  }

  forgetFolder(folderId: string): boolean {
    return this.opts.store.removeFolder(folderId);
  }

  private folder(folderId: string | undefined): FolderRecord {
    if (!folderId) throw bridgeError("invalid_request", "folder_required", "a bound folder is required");
    const folder = this.opts.store.folder(folderId);
    if (!folder) throw bridgeError("forbidden", "unknown_folder", "folder is not bound to this shell");
    return folder;
  }

  /** Per-folder CLI config: only [workspace], [session] and [owner] are overridden (pinned by the CLI test). */
  private configFor(folder: FolderRecord): string {
    const dir = join(this.opts.sessionDir, "folders");
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    const file = join(dir, `${folder.id}.toml`);
    const body = `[workspace]\nroot = ${JSON.stringify(assertBoundFolder(folder.path))}\n\n` +
      `[session]\ndir = ${JSON.stringify(this.opts.sessionDir)}\n\n` +
      `[owner]\napi_base = ${JSON.stringify(this.opts.ownerApiBase)}\n`;
    writeFileSync(file, body, { mode: 0o600 });
    return file;
  }

  private grantKey(kind: GrantKind, folderId: string, stagingId?: string): string {
    return `${kind}:${folderId}:${stagingId ?? ""}`;
  }

  private issueGrant(kind: GrantKind, folderId: string, stagingId?: string): void {
    const ttl = contract.grants[kind]?.ttlMs ?? 0;
    if (ttl > 0) this.grants.set(this.grantKey(kind, folderId, stagingId), Date.now() + ttl);
  }

  private hasGrant(kind: GrantKind, folderId: string, stagingId?: string): boolean {
    const key = this.grantKey(kind, folderId, stagingId);
    const expires = this.grants.get(key);
    return expires !== undefined && expires > Date.now();
  }

  private consumeGrant(kind: GrantKind, folderId: string, stagingId?: string): void {
    this.grants.delete(this.grantKey(kind, folderId, stagingId));
  }

  private async run(op: OperationName, params: Record<string, unknown>, folderId?: string, streamId?: string): Promise<InvokeResult> {
    const folder = folderId ? this.folder(folderId) : undefined;
    const spec = contract.operations[op];
    const stagingId = typeof params["stagingId"] === "string" ? params["stagingId"] : undefined;
    if (folder && spec?.grant && !this.hasGrant(spec.grant as GrantKind, folder.id, stagingId)) {
      throw bridgeError("forbidden", "grant_missing", `no ${spec.grant} grant for this folder; run the preceding preview/diff step first`);
    }
    if (folder && op === "sync.apply" && this.applying.has(`${folder.id}:${stagingId ?? ""}`)) {
      throw bridgeError("conflict", "apply_in_flight", "another apply of this staging is already running");
    }
    const keyFile = this.opts.keyFile && existsSync(this.opts.keyFile) && statSync(this.opts.keyFile).isFile() ? this.opts.keyFile : undefined;
    const knownHosts = this.opts.knownHosts && existsSync(this.opts.knownHosts) && statSync(this.opts.knownHosts).isFile() ? this.opts.knownHosts : undefined;
    const built = buildCommand(op, params, {
      config: folder ? this.configFor(folder) : join(this.opts.sessionDir, "desktop.toml"),
      keyFile,
      knownHosts,
    });
    const env = this.password ? { HARNESS_OWNER_PASSWORD: this.password } : undefined;
    if (folderId && spec?.resetCursor) {
      clearTaskCursor(this.opts.sessionDir, String(params["taskId"] ?? ""));
    }
    if (folder && op === "sync.apply") this.applying.add(`${folder.id}:${stagingId ?? ""}`);
    try {
      const result = await invokeCli(this.opts.cli, op, built, {
        timeoutMs: declaredTimeout(op),
        cwd: folder ? assertBoundFolder(folder.path) : this.opts.sessionDir,
        env,
        onFrame: streamId ? (frame) => this.opts.emit?.({ kind: "frame", streamId, op, frame }) : undefined,
        onState: streamId ? (state, attempt) => this.opts.emit?.({ kind: "state", streamId, op, state, attempt }) : undefined,
      });
      if (folder && spec?.grant === "preview") this.consumeGrant("preview", folder.id, stagingId);
      if (result.ok && folder && spec?.issuesGrant) this.issueGrant(spec.issuesGrant as GrantKind, folder.id, stagingId);
      return result;
    } finally {
      if (folder && op === "sync.apply") this.applying.delete(`${folder.id}:${stagingId ?? ""}`);
    }
  }

  // The six desktop operations of plan 04 §3.2, all expressed through the contract.
  selectDirectoryAndBind = () => this.selectDirectory();
  previewSync = (folderId: string) => this.run("sync.preview", {}, folderId);
  uploadWorkspace = async (folderId: string, profile: ServerProfile) => {
    assertPinnedTarget(profile.host, profile.fingerprint); // host never reaches argv; SSH identity is the pinned profile
    return this.run("sync.upload", {}, folderId);
  };
  downloadWorkspace = (folderId: string, stagingId: string, runId: string) =>
    this.run("sync.download", { stagingId, runId }, folderId);
  applyDiff = (folderId: string, stagingId: string, files: string[]) =>
    this.run("sync.apply", { stagingId, files }, folderId);
  runCliDoctor = () => this.run("doctor", {});

  private progress(flowId: string, flow: FlowName, step: string, state: "running" | "done" | "failed",
                   frame?: InvokeResult["frames"][number], error?: BridgeError): void {
    this.opts.emit?.({ kind: "progress", flowId, flow, step, state, ...(frame ? { frame } : {}), ...(error ? { error } : {}) });
  }

  private async step(flowId: string, flow: FlowName, op: OperationName, params: Record<string, unknown>, folderId: string): Promise<InvokeResult> {
    this.progress(flowId, flow, op, "running");
    const result = await this.run(op, params, folderId);
    this.progress(flowId, flow, op, result.ok ? "done" : "failed", result.frames[0], result.error);
    return result;
  }

  /** Orchestrates one allowlisted flow. Emits progress for every step; the renderer never sees an argv or a path. */
  private async executeFlow(flowId: string, request: FlowStartRequest & { type: "flow.start" }): Promise<void> {
    const folderId = this.folder(request.folderId).id;
    const flow = request.flow;
    const fail = (error?: BridgeError) => this.progress(flowId, flow, "complete", "failed", undefined,
      error ?? bridgeError("protocol", "flow_failed", "flow did not complete"));
    try {
      if (flow === "upload" || flow === "run") {
        const preview = await this.step(flowId, flow, "sync.preview", {}, folderId);
        if (!preview.ok) return fail(preview.error);
        if (!this.hasGrant("preview", folderId)) return fail(bridgeError("forbidden", "grant_missing", "preview did not issue a grant"));
        const next = flow === "upload"
          ? await this.step(flowId, flow, "sync.upload", {}, folderId)
          : await this.step(flowId, flow, "task.run", { commandId: request.commandId, prompt: request.prompt }, folderId);
        this.consumeGrant("preview", folderId); // single-use even when the run itself fails
        if (!next.ok) return fail(next.error);
        this.progress(flowId, flow, "complete", "done");
        return;
      }
      const download = await this.step(flowId, flow, "sync.download", { stagingId: request.stagingId, runId: request.runId }, folderId);
      if (!download.ok) return fail(download.error);
      const diff = await this.step(flowId, flow, "sync.diff", { stagingId: request.stagingId }, folderId);
      if (!diff.ok) return fail(diff.error);
      this.progress(flowId, flow, "complete", "done");
    } catch (err) {
      fail(isBridgeError(err) ? err : bridgeError("protocol", "flow_error", err instanceof Error ? err.message : String(err)));
    }
  }

  async handle(request: RpcRequest): Promise<unknown> {
    switch (request.type) {
      case "app.info": return this.appInfo();
      case "folder.choose": return this.selectDirectory();
      case "folder.list": return this.listFolders();
      case "folder.forget": return this.forgetFolder(request.folderId);
      case "auth.set": this.setPassword(request.password); return this.authState();
      case "auth.clear": this.clearPassword(); return this.authState();
      case "auth.state": return this.authState();
      case "invoke": return this.run(request.op as OperationName, request.params ?? {}, request.folderId);
      case "stream.start": {
        const streamId = randomUUID();
        this.streams.set(streamId, request.op);
        void this.run(request.op as OperationName, request.params ?? {}, request.folderId, streamId)
          .then((result) => this.opts.emit?.({ kind: "state", streamId, op: request.op, state: result.ok ? "ended" : "failed", attempt: 1, exitCode: result.exitCode, error: result.error, stderrTail: result.stderrTail }))
          .finally(() => this.streams.delete(streamId));
        return { streamId };
      }
      case "stream.stop": return this.streams.has(request.streamId);
      case "flow.start": {
        const flowId = randomUUID();
        void this.executeFlow(flowId, request);
        return { flowId };
      }
      default: return false;
    }
  }

  /** Single narrow IPC entry: parse (refuse unknown fields), then execute. */
  async rpc(raw: unknown): Promise<{ ok: true; data: unknown } | { ok: false; error: BridgeError }> {
    try {
      const request = parseRequest(raw);
      return { ok: true, data: await this.handle(request) };
    } catch (err) {
      const error = isBridgeError(err)
        ? err
        : bridgeError("protocol", "bridge_error", err instanceof Error ? err.message : String(err));
      return { ok: false, error };
    }
  }
}

function isBridgeError(value: unknown): value is BridgeError {
  return typeof value === "object" && value !== null && "category" in value && "code" in value && "message" in value;
}

export function failureOfExit(code: number): BridgeError {
  return bridgeError(categoryOfExit(code), `exit_${code}`, "CLI refused the operation", code);
}
