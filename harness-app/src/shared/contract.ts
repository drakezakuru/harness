import rawContract from "./bridge-contract.json";
import rawRules from "./contract-rules.json";
import { ContractError } from "./errors";
import { PERMISSION_MODES, parsePermissionMode } from "./permissions";
import { isSecretPath, VCS_AND_CONFIG_COMPONENTS, VCS_AND_CONFIG_EXACT } from "./secretPaths.generated";
import { MODEL_INHERIT, parseApprovalMode, parseCycleBudget, parseCyclePhase, parseModelChoice } from "./cycle-launch";
import { parsePresetLayers, parsePresetName, parsePresetSlug, SESSION_ID_RE } from "./presets";
import { MAX_SUBAGENT_JSON_BYTES, parseSubagentSaveInput, parseSubagentSlug } from "./subagents";

export { ContractError } from "./errors";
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

export type ParamRule = string | readonly string[];

export interface OperationSpec {
  argv?: readonly string[];
  transport?: "cli" | "sidecar" | "host";
  kind: "json" | "text" | "stream";
  folder: "required" | "optional" | "none";
  mutation: boolean;
  confirmation?: "native" | "grant";
  permission?: boolean;
  params?: readonly string[];
  optionalParams?: readonly string[];
  /** Per-operation override of a global parameter rule (e.g. `cycle.start` text up to 20000 bytes). */
  paramRules?: Readonly<Record<string, ParamRule>>;
  stdin?: string;
  grant?: GrantKind;
  issuesGrant?: GrantKind;
  resetCursor?: boolean;
  workspace?: boolean;
  ssh?: boolean;
  sshOptional?: boolean;
  emits?: readonly string[];
  timeoutMs?: number;
}

export type GrantKind = "preview" | "diff" | "apply" | "cycle";

export interface GrantSpec {
  ttlMs: number;
  scope: string;
}

export interface Contract {
  version: number;
  params: Record<string, ParamRule>;
  operations: Record<string, OperationSpec>;
  exitCodes: Record<string, string>;
  grants: Record<string, GrantSpec>;
}

export interface ContractRules {
  version: number;
  limits: {
    maxFrameBytes: number;
    maxPathBytes: number;
    maxPasswordBytes: number;
    maxGoalChars: number;
    maxRelPathBytes: number;
    maxPathsCount: number;
    maxResolutionsCount: number;
    maxNameBytes: number;
    maxRevisionBytes: number;
    maxExecutionSettingsBytes: number;
    maxStagesCount: number;
    maxNoteBytes: number;
    maxMinutes: number;
    maxSteps: number;
    maxBudgetSeconds?: number;
    maxBudgetSteps?: number;
    maxPresetNameChars?: number;
    maxSubagentPromptBytes?: number;
  };
  patterns: {
    uuid: string;
    revision: string;
    name: string;
    agent: string;
    cycleId: string;
    folderToken: string;
    presetSlug?: string;
    sessionId?: string;
    subagentSlug?: string;
  };
  enums: Record<string, readonly string[]>;
  forbiddenCycleStartFields: readonly string[];
  vcsAndConfigComponents: readonly string[];
  vcsAndConfigExact: readonly string[];
  errors: Record<string, string>;
}

export const contract = rawContract as unknown as Contract;
export const contractRules = rawRules as unknown as ContractRules;

if (contract.version !== 2) {
  throw new ContractError("protocol", "invalid_contract", `unsupported contract version: ${String(contract.version)}`);
}

export type OperationName = keyof typeof rawContract.operations & string;

export const UUID_RE = new RegExp(contractRules.patterns.uuid);
const REV_RE = new RegExp(contractRules.patterns.revision);
export const NAME_RE = new RegExp(contractRules.patterns.name);
const AGENT_RE = new RegExp(contractRules.patterns.agent);
const CYCLE_ID_RE = new RegExp(contractRules.patterns.cycleId);
export const FOLDER_TOKEN_RE = new RegExp(contractRules.patterns.folderToken);

const ENCODER = new TextEncoder();

export function utf8ByteLength(text: string): number {
  return ENCODER.encode(text).length;
}

export function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

export function isVcsOrConfigPath(rawPath: string): boolean {
  if (!rawPath) return true;
  const norm = rawPath.normalize("NFKC").replace(/\\/g, "/");
  const parts = norm
    .split("/")
    .map((p) => p.toLowerCase().replace(/[. ]+$/, ""))
    .filter(Boolean);
  for (let i = 0; i < parts.length; i++) {
    const part = parts[i]!;
    if (VCS_AND_CONFIG_COMPONENTS.has(part)) return true;
    if (contractRules.vcsAndConfigComponents.includes(part)) return true;
    if (i === parts.length - 1 && (VCS_AND_CONFIG_EXACT.has(part) || contractRules.vcsAndConfigExact.includes(part))) {
      return true;
    }
  }
  return false;
}

export function safeRelPath(value: unknown): value is string {
  if (typeof value !== "string" || !value) return false;
  if (utf8ByteLength(value) > contractRules.limits.maxRelPathBytes) return false;
  for (let i = 0; i < value.length; i++) {
    if (value.charCodeAt(i) < 0x20) return false;
  }
  const norm = value.normalize("NFKC");
  if (norm.includes("\\") || norm.startsWith("/") || norm.includes(":")) return false;
  const parts = norm.split("/");
  if (parts.some((p) => p === "" || p === "." || p === "..")) return false;
  if (isSecretPath(norm) || isVcsOrConfigPath(norm)) return false;
  return true;
}

export function isOperation(name: string): name is OperationName {
  return Object.prototype.hasOwnProperty.call(contract.operations, name);
}

function checkRule(rule: ParamRule, name: string, value: unknown): string[] {
  if (name === "permission") {
    return [parsePermissionMode(value)];
  }
  if (name === "approval") {
    // Contract 4: `never` and the old permission names are refused like an unknown permission.
    return [parseApprovalMode(value)];
  }
  if (name === "phase") {
    return [parseCyclePhase(value)];
  }
  if (rule === "budget") {
    return [JSON.stringify(parseCycleBudget(value))];
  }
  if (rule === "model-id") {
    if (value === null || value === undefined) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: inherit or a model/profile id expected`);
    }
    return [parseModelChoice(value) ?? MODEL_INHERIT];
  }
  if (rule === "preset-slug") {
    return [parsePresetSlug(value)];
  }
  if (rule === "preset-name") {
    return [parsePresetName(value)];
  }
  if (rule === "preset-layers") {
    return [parsePresetLayers(value).join(",")];
  }
  if (rule === "session-id") {
    if (typeof value !== "string" || !SESSION_ID_RE.test(value)) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: session id expected`);
    }
    return [value];
  }
  if (rule === "subagent-slug") {
    return [parseSubagentSlug(value)];
  }
  if (rule === "subagent-template") {
    if (typeof value !== "string" || utf8ByteLength(value) > MAX_SUBAGENT_JSON_BYTES) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: template JSON up to ${MAX_SUBAGENT_JSON_BYTES} bytes expected`);
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(value);
    } catch {
      throw new ContractError("invalid_request", "invalid_param", `${name}: invalid template JSON`);
    }
    return [JSON.stringify(parseSubagentSaveInput(parsed))];
  }
  if (Array.isArray(rule)) {
    if (typeof value !== "string" || !rule.includes(value)) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: must be one of ${rule.join(", ")}`);
    }
    return [value];
  }
  if (rule === "bool") {
    if (typeof value !== "boolean") {
      throw new ContractError("invalid_request", "invalid_param", `${name}: boolean expected`);
    }
    return [value ? "true" : "false"];
  }
  if (rule === "revision") {
    if (
      typeof value !== "string" ||
      utf8ByteLength(value) > contractRules.limits.maxRevisionBytes ||
      !REV_RE.test(value)
    ) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: invalid revision`);
    }
    return [value];
  }
  if (typeof rule === "string" && rule.startsWith("integer:")) {
    const [, minS, maxS] = rule.split(":");
    const min = Number(minS);
    const max = Number(maxS);
    if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min || value > max) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: integer outside bounds`);
    }
    return [String(value)];
  }
  if (rule === "execution-settings") {
    if (typeof value !== "string" || utf8ByteLength(value) > contractRules.limits.maxExecutionSettingsBytes) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: invalid execution settings`);
    }
    try {
      const parsed: unknown = JSON.parse(value);
      if (!isPlainObject(parsed)) throw new Error("object expected");
    } catch {
      throw new ContractError("invalid_request", "invalid_param", `${name}: invalid execution settings`);
    }
    return [value];
  }
  if (rule === "uuid") {
    if (typeof value !== "string" || !UUID_RE.test(value)) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: uuid expected`);
    }
    return [value];
  }
  if (rule === "boolean") {
    if (typeof value !== "boolean") {
      throw new ContractError("invalid_request", "invalid_param", `${name}: boolean expected`);
    }
    return [value ? "true" : "false"];
  }
  if (rule === "name") {
    if (typeof value !== "string" || utf8ByteLength(value) > contractRules.limits.maxNameBytes || !NAME_RE.test(value)) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: identifier expected`);
    }
    return [value];
  }
  if (rule === "cycleId") {
    if (
      typeof value !== "string" ||
      utf8ByteLength(value) > contractRules.limits.maxNameBytes ||
      !CYCLE_ID_RE.test(value)
    ) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: cycle id expected`);
    }
    return [value];
  }
  if (rule === "agent") {
    if (typeof value !== "string" || !AGENT_RE.test(value)) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: root, root.N or task uuid expected`);
    }
    return [value];
  }
  if (rule === "relpath") {
    if (!safeRelPath(value)) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: safe non-secret relative path expected`);
    }
    return [value];
  }
  if (rule === "paths") {
    if (
      !Array.isArray(value) ||
      value.length === 0 ||
      value.length > contractRules.limits.maxPathsCount ||
      !value.every(safeRelPath)
    ) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: a non-empty list of safe relative paths expected`);
    }
    return value as string[];
  }
  if (rule === "resolutions") {
    if (!isPlainObject(value)) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: plain object mapping paths to resolutions expected`);
    }
    const entries = Object.entries(value);
    if (entries.length === 0 || entries.length > contractRules.limits.maxResolutionsCount) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: 1..${contractRules.limits.maxResolutionsCount} resolutions expected`);
    }
    const allowed = contractRules.enums.rollbackResolution ?? ["keep_current", "revert_agent"];
    for (const [rel, choice] of entries) {
      if (!safeRelPath(rel)) {
        throw new ContractError("invalid_request", "invalid_param", `${name}: invalid or protected path ${rel}`);
      }
      if (typeof choice !== "string" || !allowed.includes(choice)) {
        throw new ContractError("invalid_request", "invalid_param", `${name}: resolution for ${rel} must be ${allowed.join("|")}`);
      }
    }
    return [JSON.stringify(value)];
  }
  if (typeof rule === "string" && rule.startsWith("text")) {
    const max = Number(rule.split(":")[1] ?? contractRules.limits.maxGoalChars);
    if (
      typeof value !== "string" ||
      !value.trim() ||
      utf8ByteLength(value) > max ||
      value.includes("\0")
    ) {
      throw new ContractError("invalid_request", "invalid_param", `${name}: non-empty text up to ${max} bytes expected`);
    }
    return [value];
  }
  throw new ContractError("protocol", "invalid_contract", `${name}: unsupported contract rule`);
}

export function checkParam(name: string, value: unknown, op?: OperationName): string[] {
  const rule = (op ? contract.operations[op]?.paramRules?.[name] : undefined) ?? contract.params[name];
  if (!rule) throw new ContractError("protocol", "invalid_contract", `contract has no rule for parameter ${name}`);
  return checkRule(rule, name, value);
}

export function validateOperationParams(op: OperationName, params: Record<string, unknown>): Map<string, string[]> {
  const spec = contract.operations[op];
  if (!spec) throw new ContractError("invalid_request", "unknown_operation", `unknown operation ${op}`);
  const required = spec.params ?? [];
  const optional = spec.optionalParams ?? [];
  const accepted = new Set([...required, ...optional]);

  if (op === "cycle.start" || op === "cycle.grant") {
    for (const forbidden of contractRules.forbiddenCycleStartFields) {
      if (forbidden in params) {
        throw new ContractError("invalid_request", "unexpected_param", `${op}: parameter ${forbidden} is forbidden`);
      }
    }
  }

  for (const key of Object.keys(params)) {
    if (!accepted.has(key)) {
      throw new ContractError("invalid_request", "unexpected_param", `${op}: parameter ${key} is not accepted`);
    }
  }

  const checked = new Map<string, string[]>();
  for (const key of required) {
    checked.set(key, checkParam(key, params[key], op));
  }
  for (const key of optional) {
    if (params[key] !== undefined) {
      checked.set(key, checkParam(key, params[key], op));
    }
  }
  if (spec.permission && params["permission"] === undefined) {
    // Allow permission to be validated if present; required ops declare it in params.
    void PERMISSION_MODES;
  }
  return checked;
}

export interface BuildContext {
  config: string;
  keyFile?: string;
  knownHosts?: string;
  workspace?: string;
}

/** Expands the fixed CLI argv template for one allowlisted operation. No shell, no string interpolation, no extras. */
export function buildCommand(
  op: OperationName,
  params: Record<string, unknown>,
  ctx: BuildContext,
): { argv: string[]; stdin?: string } {
  const spec = contract.operations[op];
  if (!spec) throw new ContractError("invalid_request", "unknown_operation", `unknown operation ${op}`);

  const checked = validateOperationParams(op, params);
  if (!spec.argv || spec.argv.length === 0) {
    return { argv: [] };
  }

  const argv: string[] = [];
  for (const part of spec.argv) {
    const match = /^\{(\w+)(\*)?\}$/.exec(part);
    if (!match) {
      argv.push(part);
      continue;
    }
    const key = match[1]!;
    const list = match[2];
    if (key === "config") {
      argv.push(ctx.config);
    } else if (key === "workspace") {
      if (!ctx.workspace) {
        throw new ContractError("forbidden", "folder_required", `${op}: a bound folder is required`);
      }
      argv.push(ctx.workspace);
    } else if (key === "keyFile" || key === "knownHosts") {
      const value = ctx[key];
      if (!value) {
        if (!spec.sshOptional) {
          throw new ContractError("forbidden", "ssh_not_configured", `${op}: ${key} is not configured`);
        }
        argv.pop(); // drops the flag immediately before `{keyFile}` / `{knownHosts}`
      } else {
        argv.push(value);
      }
    } else if (spec.stdin === key) {
      continue; // stdin-carried parameters stay off argv (the template already holds `-`)
    } else {
      const values = checked.get(key);
      if (!values) throw new ContractError("protocol", "invalid_contract", `${op}: placeholder ${key} has no parameter`);
      if (!list && values.length !== 1) throw new ContractError("protocol", "invalid_contract", `${op}: ${key} is not a list`);
      argv.push(...values);
    }
  }

  return { argv, stdin: spec.stdin ? checked.get(spec.stdin)?.[0] : undefined };
}
