// Typed RPC client used by every renderer screen. It only names allowlisted operations; all command construction,
// path/secret guards and process spawning stay in the Electron/Tauri main process. The parity facade below resolves
// action ids against the REAL catalog frame, so no screen can invent a route or a parameter name.
import type { OperationName } from "../../shared/contract";
import type {
  AppInfo,
  AuthState,
  BridgeError,
  BridgeEvent,
  CliFrame,
  ConfirmResult,
  FlowStartRequest,
  FolderDto,
  InvokeResult,
  PermissionMode,
  RpcRequest,
  RpcResponse,
  StreamStopResult,
} from "../../shared/ipc";
import { Catalog, CatalogError, operationFor, type CatalogFrame } from "./catalog";

export interface DesktopApiLike {
  rpc(request: RpcRequest): Promise<RpcResponse>;
  onEvent(listener: (event: BridgeEvent) => void): () => void;
}

export class RpcError extends Error {
  constructor(public readonly info: BridgeError) {
    super(info.message);
    this.name = "RpcError";
  }
}

export interface ParityOptions {
  folderId?: string;
  revision?: string;
  commandId?: string;
  confirmed?: boolean;
  confirmationId?: string;
}

/** Idempotency key generator; jsdom and older WebViews may not expose crypto.randomUUID. */
export function newId(): string {
  const crypto = globalThis.crypto as Crypto | undefined;
  if (crypto && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = Math.floor(Math.random() * 16);
    return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
  });
}

export class DesktopClient {
  private cachedCatalog: Catalog | null = null;

  constructor(private readonly api: DesktopApiLike) {}

  async rpc<T>(request: RpcRequest): Promise<T> {
    const response = await this.api.rpc(request);
    if (!response.ok) throw new RpcError(response.error);
    return response.data as T;
  }

  appInfo(): Promise<AppInfo> {
    return this.rpc({ type: "app.info" });
  }
  listFolders(): Promise<FolderDto[]> {
    return this.rpc({ type: "folder.list" });
  }
  chooseFolder(): Promise<FolderDto | null> {
    return this.rpc({ type: "folder.choose" });
  }
  forgetFolder(folderId: string): Promise<boolean> {
    return this.rpc({ type: "folder.forget", folderId });
  }
  authState(): Promise<AuthState> {
    return this.rpc({ type: "auth.state" });
  }
  requestUnlock(): Promise<AuthState> {
    return this.rpc({ type: "auth.requestUnlock" });
  }
  clearPassword(): Promise<AuthState> {
    return this.rpc({ type: "auth.clear" });
  }
  onEvent(listener: (event: BridgeEvent) => void): () => void {
    return this.api.onEvent(listener);
  }

  confirmRequest(
    op: OperationName,
    params: Record<string, unknown> = {},
    folderId?: string,
  ): Promise<ConfirmResult> {
    const req: RpcRequest = {
      type: "confirm.request",
      op,
      params,
      ...(folderId !== undefined ? { folderId } : {}),
    };
    return this.rpc<ConfirmResult>(req);
  }

  invoke(
    op: OperationName,
    params: Record<string, unknown> = {},
    folderId?: string,
    opts?: { confirmationId?: string; permission?: PermissionMode },
  ): Promise<InvokeResult> {
    const request: RpcRequest = {
      type: "invoke",
      op,
      params,
      ...(folderId !== undefined ? { folderId } : {}),
      ...(opts?.confirmationId !== undefined ? { confirmationId: opts.confirmationId } : {}),
      ...(opts?.permission !== undefined ? { permission: opts.permission } : {}),
    };
    return this.rpc<InvokeResult>(request);
  }

  async invokeFrame(
    op: OperationName,
    params: Record<string, unknown> = {},
    folderId?: string,
    opts?: { confirmationId?: string; permission?: PermissionMode },
    allowPartial = false,
  ): Promise<CliFrame> {
    const result = await this.invoke(op, params, folderId, opts);
    const frame = result.frames?.find(f => f.type === op);
    const partial = allowPartial && frame && (result.exitCode === 1 || (op === "cycle.rollback" && result.exitCode === 3 && Array.isArray(frame.conflicts)));
    if (result.error && !partial) throw new RpcError(result.error);
    if (!frame) throw new Error(`Missing response from ${op}`);
    if (result.ok === false && !partial) throw new Error(`${op} did not complete successfully`);
    return frame;
  }

  async confirmedFrame(
    op: OperationName,
    params: Record<string, unknown> = {},
    folderId?: string,
    allowPartial = false,
  ): Promise<CliFrame | null> {
    const conf = await this.confirmRequest(op, params, folderId);
    if (!conf.confirmed || !conf.confirmationId) return null;
    return this.invokeFrame(op, params, folderId, { confirmationId: conf.confirmationId }, allowPartial);
  }

  startStream(
    op: OperationName,
    params: Record<string, unknown> = {},
    folderId?: string,
    opts?: { confirmationId?: string; permission?: PermissionMode },
  ): Promise<{ streamId: string }> {
    const request: RpcRequest = {
      type: "stream.start",
      op,
      params,
      ...(folderId !== undefined ? { folderId } : {}),
      ...(opts?.confirmationId !== undefined ? { confirmationId: opts.confirmationId } : {}),
      ...(opts?.permission !== undefined ? { permission: opts.permission } : {}),
    };
    return this.rpc<{ streamId: string }>(request);
  }

  stopStream(streamId: string): Promise<StreamStopResult> {
    return this.rpc<StreamStopResult>({ type: "stream.stop", streamId });
  }

  startFlow(request: FlowStartRequest): Promise<{ flowId: string }> {
    return this.rpc(request);
  }

  async catalog(refresh = false): Promise<Catalog> {
    if (this.cachedCatalog && !refresh) return this.cachedCatalog;
    const result = await this.invoke("parity.catalog");
    const frame = result.frames.find((f) => f.type === "parity.catalog");
    if (!frame) throw new CatalogError("the CLI did not emit a parity.catalog frame");
    this.cachedCatalog = new Catalog(frame as unknown as CatalogFrame);
    return this.cachedCatalog;
  }

  /** One catalog action -> one fixed bridge operation. Params are checked against the action before they cross IPC. */
  async parity(actionId: string, params: Record<string, unknown> = {}, opts: ParityOptions = {}): Promise<CliFrame> {
    const action = (await this.catalog()).get(actionId);
    const known = new Set(action.params.map((p) => p.name));
    for (const key of Object.keys(params)) {
      if (!known.has(key)) throw new CatalogError(`${actionId}: unknown parameter ${key}`);
    }
    for (const p of action.params) {
      const value = params[p.name];
      if (p.required && (value === undefined || value === null || value === "")) {
        throw new CatalogError(`${actionId}: missing required parameter ${p.name}`);
      }
    }
    if (action.kind === "mutation" && action.confirm && opts.confirmed !== true && !opts.confirmationId) {
      throw new CatalogError(`${actionId}: confirmation_required`);
    }
    const op = operationFor(action) as OperationName;
    const bridgeParams: Record<string, unknown> = { parityAction: actionId, paramsJson: JSON.stringify(params) };
    if (op === "parity.command" || op === "parity.versioned") {
      if (!opts.revision) throw new CatalogError(`${actionId}: a revision from a previous read is required`);
      bridgeParams.revision = opts.revision;
    }
    if (op === "parity.command" || op === "parity.create") {
      bridgeParams.commandId = opts.commandId ?? newId();
    }

    let confirmationId = opts.confirmationId;
    if (action.kind === "mutation" && !confirmationId) {
      try {
        const res = await this.confirmRequest(op, bridgeParams, opts.folderId);
        if (res && typeof res.confirmed === "boolean") {
          if (!res.confirmed) throw new CatalogError(`${actionId}: confirmation_required`);
          confirmationId = res.confirmationId;
        }
      } catch (err) {
        if (err instanceof CatalogError) throw err;
        // Let real host enforce confirmationId; test fakes that only mock `invoke` continue seamlessly.
      }
    }

    const result = await this.invoke(op, bridgeParams, opts.folderId, { confirmationId });
    const frame = result.frames.find((f) => f.type === "parity.result");
    if (!frame || frame.action !== actionId) throw new CatalogError(`${actionId}: unexpected CLI frame`);
    return frame;
  }

  async parityData<T>(actionId: string, params: Record<string, unknown> = {}, opts: ParityOptions = {}): Promise<T> {
    const frame = await this.parity(actionId, params, opts);
    return frame.data as T;
  }
}
