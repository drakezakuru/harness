import {
  contract,
  isOperation,
  isPlainObject,
  UUID_RE,
  validateOperationParams,
  type OperationName,
} from "./contract";
import { bridgeError, ContractError, type BridgeError, type ErrorCategory } from "./errors";
import { parsePermissionMode, type PermissionMode } from "./permissions";

export {
  bridgeError,
  ContractError,
  isBridgeError,
  type BridgeError,
  type ErrorCategory,
} from "./errors";
export {
  ENGINE_MODE,
  PERMISSION_MODES,
  READ_ONLY_TOOLS,
  isPermissionMode,
  parsePermissionMode,
  permissionLabel,
  type PermissionMode,
  type UiLanguage,
} from "./permissions";

export const RPC_CHANNEL = "harness:rpc" as const;
export const EVENT_CHANNEL = "harness:event" as const;

export type CliFrame = Record<string, unknown>;

export type StreamState = "starting" | "running" | "ended" | "failed" | "reconnecting" | "cancelled_local";
export type FlowName = "upload" | "download" | "run";
export type FlowStepState = "running" | "done" | "failed";

/** Renderer never receives local CLI path (`cli`) or raw `stderrTail`. */
export interface AppInfo {
  version: string;
  platform: string;
  profile: "configured" | "missing";
  operations: string[];
}

export interface FolderDto {
  id: string;
  name: string;
}

export interface AuthState {
  passwordSet: boolean;
}

export interface InvokeResult {
  ok: boolean;
  op: string;
  exitCode: number | null;
  frames: CliFrame[];
  text: string;
  error?: BridgeError;
}

export interface ConfirmResult {
  confirmed: boolean;
  confirmationId?: string;
}

export interface StreamStopResult {
  status: "stopped" | "not_found";
}

export type BridgeEvent =
  | { kind: "frame"; streamId: string; op: string; frame: CliFrame }
  | {
      kind: "state";
      streamId: string;
      op: string;
      state: StreamState;
      attempt: number;
      exitCode?: number | null;
      error?: BridgeError;
    }
  | { kind: "protocol"; streamId: string; op: string; message: string }
  | { kind: "progress"; flowId: string; flow: FlowName; step: string; state: FlowStepState; frame?: CliFrame; error?: BridgeError }
  | { kind: "cycle"; cycle: string; folderId?: string; envelope: Record<string, unknown> }
  | { kind: "cycleSnapshot"; cycle: string; folderId: string; snapshot: Record<string, unknown> }
  | { kind: "shutdown"; reason: string };

export type FlowStartRequest =
  | { type: "flow.start"; flow: "upload"; folderId: string }
  | { type: "flow.start"; flow: "download"; folderId: string; stagingId: string; runId: string }
  | { type: "flow.start"; flow: "run"; folderId: string; prompt: string; commandId: string };

export type RpcRequest =
  | { type: "app.info" }
  | { type: "folder.choose" }
  | { type: "preset.chooseArchive" }
  | { type: "folder.list" }
  | { type: "folder.forget"; folderId: string }
  | { type: "auth.requestUnlock" }
  | { type: "auth.clear" }
  | { type: "auth.state" }
  | { type: "confirm.request"; op: OperationName; folderId?: string; params?: Record<string, unknown> }
  | { type: "invoke"; op: OperationName; params?: Record<string, unknown>; folderId?: string; confirmationId?: string; permission?: PermissionMode }
  | { type: "stream.start"; op: OperationName; params?: Record<string, unknown>; folderId?: string; confirmationId?: string; permission?: PermissionMode }
  | { type: "stream.stop"; streamId: string }
  | FlowStartRequest;

export type RpcResponse<T = unknown> = { ok: true; data: T } | { ok: false; error: BridgeError };

export interface HarnessDesktopApi {
  rpc: (request: RpcRequest) => Promise<RpcResponse>;
  onEvent: (listener: (event: BridgeEvent) => void) => () => void;
}

export const FLOW_STEPS: Record<FlowName, readonly OperationName[]> = {
  upload: ["sync.preview", "sync.upload"],
  download: ["sync.download", "sync.diff"],
  run: ["sync.preview", "task.run"],
};

export function categoryOfExit(code: number): ErrorCategory {
  const mapped = contract.exitCodes[String(code)];
  if (
    mapped === "partial" ||
    mapped === "usage" ||
    mapped === "conflict" ||
    mapped === "unavailable" ||
    mapped === "auth" ||
    mapped === "interrupted"
  ) {
    return mapped;
  }
  return "unknown";
}

function onlyFields(raw: Record<string, unknown>, allowed: readonly string[]): void {
  const allowedSet = new Set(["type", ...allowed]);
  for (const key of Object.keys(raw)) {
    if (!allowedSet.has(key)) {
      throw new ContractError("invalid_request", "invalid_request", `unexpected field ${key}`);
    }
  }
}

function requireUuid(value: unknown, label: string): string {
  if (typeof value !== "string" || !UUID_RE.test(value)) {
    throw new ContractError("invalid_request", "invalid_request", `${label}: uuid expected`);
  }
  return value;
}

function checkFlowStart(raw: Record<string, unknown>): RpcRequest {
  onlyFields(raw, ["flow", "folderId", "stagingId", "runId", "prompt", "commandId"]);
  const flow = raw.flow;
  const folderId = requireUuid(raw.folderId, "folderId");
  const absent = (...names: string[]) => {
    for (const name of names) {
      if (raw[name] !== undefined) {
        throw new ContractError("invalid_request", "invalid_request", `flow ${String(flow)}: unexpected field ${name}`);
      }
    }
  };
  if (flow === "upload") {
    absent("stagingId", "runId", "prompt", "commandId");
    return { type: "flow.start", flow, folderId };
  }
  if (flow === "download") {
    absent("prompt", "commandId");
    if (typeof raw.stagingId !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(raw.stagingId)) {
      throw new ContractError("invalid_request", "invalid_request", "stagingId: identifier expected");
    }
    return { type: "flow.start", flow, folderId, stagingId: raw.stagingId, runId: requireUuid(raw.runId, "runId") };
  }
  if (flow === "run") {
    absent("stagingId", "runId");
    if (typeof raw.prompt !== "string" || !raw.prompt.trim() || raw.prompt.length > 20000 || raw.prompt.includes("\0")) {
      throw new ContractError("invalid_request", "invalid_request", "prompt: non-empty text up to 20000 characters expected");
    }
    return { type: "flow.start", flow, folderId, prompt: raw.prompt, commandId: requireUuid(raw.commandId, "commandId") };
  }
  throw new ContractError("invalid_request", "invalid_request", "unknown flow");
}

function parseOpPayload(
  raw: Record<string, unknown>,
  wantsStream: boolean,
): Extract<RpcRequest, { type: "invoke" | "stream.start" }> {
  onlyFields(raw, ["op", "params", "folderId", "confirmationId", "permission"]);
  if (typeof raw.op !== "string" || !isOperation(raw.op)) {
    throw new ContractError("invalid_request", "unknown_operation", "operation is not allowlisted");
  }
  const spec = contract.operations[raw.op]!;
  const isStream = spec.kind === "stream";
  if (wantsStream !== isStream) {
    throw new ContractError(
      "invalid_request",
      "invalid_request",
      wantsStream ? "operation is not a stream" : "operation is a stream: use stream.start",
    );
  }
  const params = raw.params === undefined ? {} : raw.params;
  if (!isPlainObject(params)) {
    throw new ContractError("invalid_request", "invalid_request", "params must be a plain object");
  }

  let folderId: string | undefined;
  if (raw.folderId !== undefined) {
    if (spec.folder === "none") {
      throw new ContractError("invalid_request", "invalid_request", `${raw.op} does not accept folderId`);
    }
    folderId = requireUuid(raw.folderId, "folderId");
  }
  // B3, fail-closed first: a granted op without a bound folder is refused before any field is
  // examined, so a stale renderer (e.g. the pre-contract-4 launch form) gets `folder_required`.
  if (spec.grant && spec.folder === "required" && folderId === undefined) {
    throw new ContractError("forbidden", "folder_required", `${raw.op}: a bound folder is required`);
  }

  let confirmationId: string | undefined;
  if (raw.confirmationId !== undefined) {
    if (spec.confirmation !== "native") {
      throw new ContractError("invalid_request", "invalid_request", `${raw.op} does not accept confirmationId`);
    }
    confirmationId = requireUuid(raw.confirmationId, "confirmationId");
  }

  let permission: PermissionMode | undefined;
  if (raw.permission !== undefined) {
    if (!spec.permission) {
      throw new ContractError("invalid_request", "invalid_request", `${raw.op} does not accept permission`);
    }
    permission = parsePermissionMode(raw.permission);
  }
  // Contract 4: `cycle.grant` / `cycle.start` carry {text, approval, phase, budget, model}; no permission field.

  // Validate params early on IPC boundary for fast, uniform errors.
  validateOperationParams(raw.op, params);

  return wantsStream
    ? {
        type: "stream.start",
        op: raw.op,
        params,
        ...(folderId ? { folderId } : {}),
        ...(confirmationId ? { confirmationId } : {}),
        ...(permission ? { permission } : {}),
      }
    : {
        type: "invoke",
        op: raw.op,
        params,
        ...(folderId ? { folderId } : {}),
        ...(confirmationId ? { confirmationId } : {}),
        ...(permission ? { permission } : {}),
      };
}

/** Strict boundary check: validates one IPC payload before host dispatch. */
export function parseRequest(raw: unknown): RpcRequest {
  if (!isPlainObject(raw) || typeof raw.type !== "string") {
    throw new ContractError("invalid_request", "invalid_request", "request must be an object with a type");
  }
  switch (raw.type) {
    case "app.info":
    case "folder.choose":
    case "preset.chooseArchive":
    case "folder.list":
    case "auth.requestUnlock":
    case "auth.clear":
    case "auth.state":
      onlyFields(raw, []);
      return { type: raw.type };
    case "folder.forget":
      onlyFields(raw, ["folderId"]);
      return { type: "folder.forget", folderId: requireUuid(raw.folderId, "folderId") };
    case "stream.stop":
      onlyFields(raw, ["streamId"]);
      return { type: "stream.stop", streamId: requireUuid(raw.streamId, "streamId") };
    case "flow.start":
      return checkFlowStart(raw);
    case "confirm.request": {
      onlyFields(raw, ["op", "folderId", "params"]);
      if (typeof raw.op !== "string" || !isOperation(raw.op)) {
        throw new ContractError("invalid_request", "unknown_operation", "operation is not allowlisted");
      }
      const spec = contract.operations[raw.op]!;
      if (spec.confirmation !== "native") {
        throw new ContractError("invalid_request", "invalid_request", `${raw.op} does not use native confirmation`);
      }
      const params = raw.params === undefined ? {} : raw.params;
      if (!isPlainObject(params)) {
        throw new ContractError("invalid_request", "invalid_request", "params must be a plain object");
      }
      const folderId = raw.folderId !== undefined ? requireUuid(raw.folderId, "folderId") : undefined;
      validateOperationParams(raw.op, params);
      return {
        type: "confirm.request",
        op: raw.op,
        ...(folderId ? { folderId } : {}),
        params,
      };
    }
    case "invoke":
      return parseOpPayload(raw, false);
    case "stream.start":
      return parseOpPayload(raw, true);
    case "auth.set":
      throw new ContractError("invalid_request", "invalid_request", "auth.set from renderer is disabled; use auth.requestUnlock");
    default:
      throw new ContractError("invalid_request", "invalid_request", "unknown request type");
  }
}

declare global {
  interface Window {
    harnessDesktop?: HarnessDesktopApi;
  }
}
