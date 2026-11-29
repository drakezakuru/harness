// Typed IPC boundary: the renderer may only name an allowlisted operation and pass validated DTO parameters.
// No command string, executable, argv fragment, environment variable or filesystem path crosses this boundary.
import { ContractError, contract, isOperation, NAME_RE, UUID_RE, type OperationName } from "./contract";

export const RPC_CHANNEL = "harness:rpc";
export const EVENT_CHANNEL = "harness:event";

/** Multi-step desktop flows orchestrated by the main process; every step is an allowlisted contract operation. */
export type FlowName = "upload" | "download" | "run";
export const FLOW_STEPS: Record<FlowName, readonly string[]> = {
  upload: ["sync.preview", "sync.upload"],
  download: ["sync.download", "sync.diff"],
  run: ["sync.preview", "task.run"],
};

export type ErrorCategory =
  | "usage" | "partial" | "conflict" | "unavailable" | "auth" | "unknown" | "interrupted"
  | "invalid_request" | "forbidden" | "spawn_failed" | "timeout" | "output_limit" | "protocol" | "crashed" | "cancelled_local";

export interface BridgeError {
  category: ErrorCategory;
  code: string;
  message: string;
  exitCode: number | null;
}

export interface FolderDto {
  id: string;
  name: string;
}

export type CliFrame = Record<string, unknown>;

export interface InvokeResult {
  ok: boolean;
  op: string;
  exitCode: number | null;
  frames: CliFrame[];
  text: string;
  stderrTail: string;
  error?: BridgeError;
}

export type StreamState = "running" | "reconnecting" | "ended" | "detached" | "failed";

export type BridgeEvent =
  | { kind: "frame"; streamId: string; op: string; frame: CliFrame }
  | { kind: "state"; streamId: string; op: string; state: StreamState; attempt: number; exitCode?: number | null; error?: BridgeError; stderrTail?: string }
  | { kind: "protocol"; streamId: string; op: string; message: string }
  | { kind: "progress"; flowId: string; flow: FlowName; step: string; state: "running" | "done" | "failed"; frame?: CliFrame; error?: BridgeError };

export type FlowStartRequest =
  | { type: "flow.start"; flow: "upload"; folderId: string }
  | { type: "flow.start"; flow: "download"; folderId: string; stagingId: string; runId: string }
  | { type: "flow.start"; flow: "run"; folderId: string; prompt: string; commandId: string };

export type RpcRequest =
  | { type: "app.info" }
  | { type: "folder.choose" }
  | { type: "folder.list" }
  | { type: "folder.forget"; folderId: string }
  | { type: "auth.set"; password: string }
  | { type: "auth.clear" }
  | { type: "auth.state" }
  | { type: "invoke"; op: string; params?: Record<string, unknown>; folderId?: string }
  | { type: "stream.start"; op: string; params?: Record<string, unknown>; folderId?: string }
  | { type: "stream.stop"; streamId: string }
  | FlowStartRequest;

export type RpcResponse =
  | { ok: true; data: unknown }
  | { ok: false; error: BridgeError };

export interface AppInfo {
  version: string;
  platform: string;
  profile: "configured" | "missing";
  cli: string;
  operations: string[];
}

export interface AuthState {
  passwordSet: boolean;
}

export function bridgeError(category: ErrorCategory, code: string, message: string, exitCode: number | null = null): BridgeError {
  return { category, code, message, exitCode };
}

const EXIT_CATEGORY: Record<number, ErrorCategory> = {
  1: "partial", 2: "usage", 3: "conflict", 4: "unavailable", 5: "auth", 6: "unknown", 130: "interrupted",
};

export function categoryOfExit(code: number): ErrorCategory {
  return EXIT_CATEGORY[code] ?? "unknown";
}

function isPlain(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value) && Object.getPrototypeOf(value) === Object.prototype;
}

const MAX_PASSWORD = 1024;

/** Refuses anything unknown; there is no pass-through of extra fields. */
export function parseRequest(raw: unknown): RpcRequest {
  if (!isPlain(raw) || typeof raw.type !== "string") throw new ContractError("invalid_request", "request must be an object with a type");
  const keys = Object.keys(raw);
  const only = (...allowed: string[]) => {
    for (const k of keys) if (k !== "type" && !allowed.includes(k)) throw new ContractError("invalid_request", `unexpected field ${k}`);
  };
  const folderId = (v: unknown): string => {
    if (typeof v !== "string" || !UUID_RE.test(v)) throw new ContractError("invalid_request", "folderId: uuid expected");
    return v;
  };
  switch (raw.type) {
    case "app.info": case "folder.choose": case "folder.list": case "auth.clear": case "auth.state":
      only();
      return { type: raw.type };
    case "folder.forget":
      only("folderId");
      return { type: "folder.forget", folderId: folderId(raw.folderId) };
    case "auth.set":
      only("password");
      if (typeof raw.password !== "string" || raw.password.length === 0 || raw.password.length > MAX_PASSWORD || raw.password.includes("\0")) {
        throw new ContractError("invalid_request", "password: non-empty string expected");
      }
      return { type: "auth.set", password: raw.password };
    case "stream.stop":
      only("streamId");
      if (typeof raw.streamId !== "string" || !UUID_RE.test(raw.streamId)) throw new ContractError("invalid_request", "streamId: uuid expected");
      return { type: "stream.stop", streamId: raw.streamId };
    case "flow.start": {
      only("flow", "folderId", "stagingId", "runId", "prompt", "commandId");
      const flow = raw.flow;
      if (flow !== "upload" && flow !== "download" && flow !== "run") throw new ContractError("invalid_request", "unknown flow");
      const fid = folderId(raw.folderId);
      const absent = (...names: string[]) => {
        for (const n of names) if (raw[n] !== undefined) throw new ContractError("invalid_request", `flow ${flow}: unexpected field ${n}`);
      };
      if (flow === "upload") {
        absent("stagingId", "runId", "prompt", "commandId");
        return { type: "flow.start", flow, folderId: fid };
      }
      if (flow === "download") {
        absent("prompt", "commandId");
        if (typeof raw.stagingId !== "string" || !NAME_RE.test(raw.stagingId)) throw new ContractError("invalid_request", "stagingId: identifier expected");
        if (typeof raw.runId !== "string" || !UUID_RE.test(raw.runId)) throw new ContractError("invalid_request", "runId: uuid expected");
        return { type: "flow.start", flow, folderId: fid, stagingId: raw.stagingId, runId: raw.runId };
      }
      absent("stagingId", "runId");
      if (typeof raw.prompt !== "string" || raw.prompt.trim().length === 0 || raw.prompt.length > 20_000 || raw.prompt.includes("\0")) {
        throw new ContractError("invalid_request", "prompt: non-empty text up to 20000 characters expected");
      }
      if (typeof raw.commandId !== "string" || !UUID_RE.test(raw.commandId)) throw new ContractError("invalid_request", "commandId: uuid expected");
      return { type: "flow.start", flow, folderId: fid, prompt: raw.prompt, commandId: raw.commandId };
    }
    case "invoke": case "stream.start": {
      only("op", "params", "folderId");
      if (!isOperation(raw.op)) throw new ContractError("unknown_operation", "operation is not allowlisted");
      const spec = contract.operations[raw.op];
      if (raw.params !== undefined && !isPlain(raw.params)) throw new ContractError("invalid_request", "params must be a plain object");
      const wantsStream = raw.type === "stream.start";
      if (wantsStream !== (spec?.kind === "stream")) {
        throw new ContractError("invalid_request", wantsStream ? "operation is not a stream" : "operation is a stream: use stream.start");
      }
      const out: RpcRequest = { type: raw.type, op: raw.op, params: raw.params ?? {} } as RpcRequest;
      if (raw.folderId !== undefined) (out as { folderId?: string }).folderId = folderId(raw.folderId);
      return out;
    }
    default:
      throw new ContractError("invalid_request", "unknown request type");
  }
}

/** The narrow API the preload exposes on `window`. Defined here so both renderer and preload agree on it. */
export interface HarnessDesktopApi {
  rpc(request: RpcRequest): Promise<RpcResponse>;
  onEvent(listener: (event: BridgeEvent) => void): () => void;
}

declare global {
  interface Window {
    harnessDesktop: HarnessDesktopApi;
  }
}

export type { OperationName };
