// Typed view over bridge-contract.json — the ONLY place that turns an allowlisted operation into a CLI argv.
// The renderer never supplies an executable, argv fragment, environment variable or filesystem path.
import raw from "./bridge-contract.json";

export type OperationKind = "json" | "text" | "stream";

export interface OperationSpec {
  argv: string[];
  kind: OperationKind;
  emits?: string[];
  params?: string[];
  stdin?: string;
  workspace: boolean;
  ssh?: boolean;
  sshOptional?: boolean;
  resetCursor?: boolean;
  grant?: string;
  issuesGrant?: string;
  timeoutMs?: number;
  routes?: string[];
  note?: string;
}

export interface BridgeContract {
  version: number;
  params: Record<string, string | string[]>;
  operations: Record<string, OperationSpec>;
  grants: Record<string, { ttlMs: number; scope: string; note?: string }>;
  exitCodes: Record<string, string>;
}

export const contract = raw as unknown as BridgeContract;
export type OperationName = keyof typeof raw.operations;

export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
export const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
export const AGENT_RE = /^(root|root\.[0-9]{1,3}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;
// Mirrors harness.sync_transport._SAFE_REL_PART: no absolute paths, no traversal, no NUL, no backslash.
const PART_RE = /^[A-Za-z0-9_][A-Za-z0-9_. -]{0,254}$/;

export class ContractError extends Error {
  constructor(public readonly code: string, message: string) {
    super(message);
    this.name = "ContractError";
  }
}

export function isOperation(name: unknown): name is OperationName {
  return typeof name === "string" && Object.prototype.hasOwnProperty.call(contract.operations, name);
}

export function safeRelPath(value: unknown): value is string {
  if (typeof value !== "string" || !value || value.length > 1024 || value.startsWith("/") || value.includes("\\") || value.includes("\0")) {
    return false;
  }
  return value.split("/").every((part) => part !== ".." && PART_RE.test(part));
}

function textLimit(rule: string): number {
  const n = Number(rule.split(":")[1]);
  return Number.isFinite(n) && n > 0 ? n : 4000;
}

/** Validates ONE parameter against its contract rule; returns the argv items it may expand to. */
export function checkParam(name: string, value: unknown): string[] {
  const rule = contract.params[name];
  if (rule === undefined) throw new ContractError("unknown_param", `unknown parameter ${name}`);
  if (rule === "revision") {
    if (typeof value !== "string" || !/^[1-9][0-9]{0,18}$/.test(value) || BigInt(value) > 9223372036854775807n) {
      throw new ContractError("invalid_param", "invalid revision");
    }
    return [value];
  }
  if (typeof rule === "string" && rule.startsWith("integer:")) {
    const [, low, high] = rule.split(":").map(Number);
    if (typeof value !== "number" || !Number.isInteger(value) || value < low! || value > high!) {
      throw new ContractError("invalid_param", "integer outside bounds");
    }
    return [String(value)];
  }
  if (rule === "execution-settings") {
    try {
      if (typeof value !== "string" || value.length > 65536) throw new Error();
      const parsed: unknown = JSON.parse(value);
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error();
      return [value];
    } catch {
      throw new ContractError("invalid_param", "invalid execution settings");
    }
  }
  if (Array.isArray(rule)) {
    if (typeof value !== "string" || !rule.includes(value)) throw new ContractError("invalid_param", `${name}: value not allowed`);
    return [value];
  }
  if (rule === "uuid") {
    if (typeof value !== "string" || !UUID_RE.test(value)) throw new ContractError("invalid_param", `${name}: uuid expected`);
    return [value];
  }
  if (rule === "name") {
    if (typeof value !== "string" || !NAME_RE.test(value)) throw new ContractError("invalid_param", `${name}: identifier expected`);
    return [value];
  }
  if (rule === "agent") {
    if (typeof value !== "string" || !AGENT_RE.test(value)) throw new ContractError("invalid_param", `${name}: root, root.N or task uuid expected`);
    return [value];
  }
  if (rule === "paths") {
    if (!Array.isArray(value) || value.length === 0 || value.length > 500 || !value.every(safeRelPath)) {
      throw new ContractError("invalid_param", `${name}: a non-empty list of safe relative paths expected`);
    }
    return value as string[];
  }
  if (rule.startsWith("text")) {
    const max = textLimit(rule);
    if (typeof value !== "string" || value.trim().length === 0 || value.length > max || value.includes("\0")) {
      throw new ContractError("invalid_param", `${name}: non-empty text up to ${max} characters expected`);
    }
    return [value];
  }
  throw new ContractError("invalid_contract", `${name}: unsupported rule`);
}

export interface BuildContext {
  config: string;
  keyFile?: string;
  knownHosts?: string;
}

export interface BuiltCommand {
  argv: string[];
  stdin?: string;
}

/** Fills the fixed template. Unknown parameters are refused; nothing outside the template is ever added. */
export function buildCommand(op: string, params: Record<string, unknown>, ctx: BuildContext): BuiltCommand {
  if (!isOperation(op)) throw new ContractError("unknown_operation", "operation is not allowlisted");
  const spec = contract.operations[op] as OperationSpec;
  const wanted = spec.params ?? [];
  for (const key of Object.keys(params)) {
    if (!wanted.includes(key)) throw new ContractError("unexpected_param", `${op}: parameter ${key} is not accepted`);
  }
  const checked: Record<string, string[]> = {};
  for (const name of wanted) checked[name] = checkParam(name, params[name]);
  const argv: string[] = [];
  for (const part of spec.argv) {
    const m = /^\{(\w+)(\*)?\}$/.exec(part);
    if (!m) {
      argv.push(part);
      continue;
    }
    const key = m[1] as string;
    if (key === "config") argv.push(ctx.config);
    else if (key === "keyFile" || key === "knownHosts") {
      const value = key === "keyFile" ? ctx.keyFile : ctx.knownHosts;
      if (!value) {
        if (!spec.sshOptional) throw new ContractError("ssh_not_configured", `${op}: ${key} is not configured`);
        argv.pop(); // drop the flag that preceded the missing placeholder (--key-file / --known-hosts)
        continue;
      }
      argv.push(value);
    } else if (spec.stdin === key) {
      continue;
    } else {
      const values = checked[key];
      if (!values) throw new ContractError("invalid_contract", `${op}: placeholder ${key} has no parameter`);
      if (!m[2] && values.length !== 1) throw new ContractError("invalid_contract", `${op}: ${key} is not a list`);
      argv.push(...values);
    }
  }
  if (spec.stdin) return { argv, stdin: (checked[spec.stdin] as string[])[0] as string };
  return { argv };
}
