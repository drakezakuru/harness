// Typed RPC client used by every renderer screen. It only names allowlisted operations; all command construction,
// path/secret guards and process spawning stay in the Electron main process. The parity facade below resolves action ids
// against the REAL catalog frame, so no screen can invent a route or a parameter name.
import type { InvokeResult, BridgeError, FlowStartRequest, FolderDto, AppInfo, AuthState, BridgeEvent, RpcRequest, RpcResponse, CliFrame } from "../../shared/ipc";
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

  appInfo(): Promise<AppInfo> { return this.rpc({ type: "app.info" }); }
  listFolders(): Promise<FolderDto[]> { return this.rpc({ type: "folder.list" }); }
  chooseFolder(): Promise<FolderDto | null> { return this.rpc({ type: "folder.choose" }); }
  forgetFolder(folderId: string): Promise<boolean> { return this.rpc({ type: "folder.forget", folderId }); }
  authState(): Promise<AuthState> { return this.rpc({ type: "auth.state" }); }
  setPassword(password: string): Promise<AuthState> { return this.rpc({ type: "auth.set", password }); }
  clearPassword(): Promise<AuthState> { return this.rpc({ type: "auth.clear" }); }
  onEvent(listener: (event: BridgeEvent) => void): () => void { return this.api.onEvent(listener); }

  invoke(op: string, params: Record<string, unknown> = {}, folderId?: string): Promise<InvokeResult> {
    const request: RpcRequest = { type: "invoke", op, params };
    if (folderId !== undefined) (request as { folderId?: string }).folderId = folderId;
    return this.rpc<InvokeResult>(request);
  }

  startStream(op: string, params: Record<string, unknown> = {}, folderId?: string): Promise<{ streamId: string }> {
    const request: RpcRequest = { type: "stream.start", op, params };
    if (folderId !== undefined) (request as { folderId?: string }).folderId = folderId;
    return this.rpc<{ streamId: string }>(request);
  }

  stopStream(streamId: string): Promise<boolean> { return this.rpc({ type: "stream.stop", streamId }); }

  startFlow(request: FlowStartRequest): Promise<{ flowId: string }> { return this.rpc(request); }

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
    if (action.kind === "mutation" && action.confirm && opts.confirmed !== true) {
      throw new CatalogError(`${actionId}: confirmation_required`);
    }
    const op = operationFor(action);
    const bridgeParams: Record<string, unknown> = { parityAction: actionId, paramsJson: JSON.stringify(params) };
    if (op === "parity.command" || op === "parity.versioned") {
      if (!opts.revision) throw new CatalogError(`${actionId}: a revision from a previous read is required`);
      bridgeParams.revision = opts.revision;
    }
    if (op === "parity.command" || op === "parity.create") {
      bridgeParams.commandId = opts.commandId ?? newId();
    }
    const result = await this.invoke(op, bridgeParams, opts.folderId);
    const frame = result.frames.find((f) => f.type === "parity.result");
    if (!frame || frame.action !== actionId) throw new CatalogError(`${actionId}: unexpected CLI frame`);
    return frame;
  }

  async parityData<T>(actionId: string, params: Record<string, unknown> = {}, opts: ParityOptions = {}): Promise<T> {
    const frame = await this.parity(actionId, params, opts);
    return frame.data as T;
  }
}
