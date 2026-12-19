// Contract 4 (0.1.4.6): chat-first `cycle.start({text, approval, phase, budget{seconds|steps}, model, project})`.
// There is no launch form any more: the sent message is the cycle goal. Main derives the sidecar permission from
// `approval` + `phase`; the renderer never names a permission, role, preset or deadline field.
import { ContractError } from "./errors";
import type { PermissionMode } from "./permissions";

export const APPROVAL_MODES = ["careful", "smart", "ultra", "always"] as const;
export type ApprovalMode = (typeof APPROVAL_MODES)[number];
export const CYCLE_PHASES = ["plan", "build"] as const;
export type CyclePhase = (typeof CYCLE_PHASES)[number];

/** A20: a cycle budget is wall time and/or steps only. Empty = no limit. */
export interface CycleBudget {
  seconds?: number;
  steps?: number;
}

export const MAX_BUDGET_SECONDS = 86_400;
export const MAX_BUDGET_STEPS = 10_000;
export const MAX_LAUNCH_TEXT_BYTES = 20_000;
export const MODEL_INHERIT = "inherit";
/** A model id or LLM profile id; `inherit` keeps the configured profile. */
export const MODEL_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$/;

/** What the renderer sends (wire params of `cycle.grant` / `cycle.start`). `project` travels as the IPC `folderId`. */
export interface CycleLaunchParams {
  text: string;
  approval: ApprovalMode;
  phase: CyclePhase;
  budget?: CycleBudget;
  model?: string;
}

/** Renderer-facing launch request (contract 4). `project` is the bound folder id. */
export interface CycleLaunch extends CycleLaunchParams {
  project: string | null;
}

export function isApprovalMode(value: unknown): value is ApprovalMode {
  return typeof value === "string" && (APPROVAL_MODES as readonly string[]).includes(value);
}

export function isCyclePhase(value: unknown): value is CyclePhase {
  return typeof value === "string" && (CYCLE_PHASES as readonly string[]).includes(value);
}

/** `never` (and any other mode) is refused with the same code the old permission check used. */
export function parseApprovalMode(value: unknown): ApprovalMode {
  if (!isApprovalMode(value)) {
    throw new ContractError("invalid_request", "unknown_permission", `approval must be one of ${APPROVAL_MODES.join(", ")}`);
  }
  return value;
}

export function parseCyclePhase(value: unknown): CyclePhase {
  if (!isCyclePhase(value)) {
    throw new ContractError("invalid_request", "invalid_param", `phase must be one of ${CYCLE_PHASES.join(", ")}`);
  }
  return value;
}

function isPlain(value: unknown): value is Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
}

/** Strict A20 budget: only `seconds` (1..86400) and `steps` (1..10000) integers; tokens are always refused. */
export function parseCycleBudget(value: unknown): CycleBudget {
  if (value === undefined || value === null) return {};
  if (!isPlain(value)) {
    throw new ContractError("invalid_request", "invalid_param", "budget: object {seconds?, steps?} expected");
  }
  const out: CycleBudget = {};
  for (const [key, raw] of Object.entries(value)) {
    if (key !== "seconds" && key !== "steps") {
      throw new ContractError(
        "invalid_request",
        "invalid_param",
        /token/i.test(key)
          ? "budget: token limits are rejected (A20): only seconds and steps"
          : `budget: unknown field ${key}; only seconds and steps`,
      );
    }
    if (raw === undefined) continue;
    const max = key === "seconds" ? MAX_BUDGET_SECONDS : MAX_BUDGET_STEPS;
    if (typeof raw !== "number" || !Number.isSafeInteger(raw) || raw < 1 || raw > max) {
      throw new ContractError("invalid_request", "invalid_param", `budget.${key}: integer 1..${max} expected`);
    }
    out[key] = raw;
  }
  return out;
}

export function parseModelChoice(value: unknown): string | undefined {
  if (value === undefined || value === null || value === MODEL_INHERIT) return undefined;
  if (typeof value !== "string" || !MODEL_ID_RE.test(value)) {
    throw new ContractError("invalid_request", "invalid_param", "model: inherit or a model/profile id expected");
  }
  return value;
}

/** Normalized launch draft: validated and canonical (used for the grant digest and the sidecar start command). */
export interface NormalizedLaunch {
  text: string;
  approval: ApprovalMode;
  phase: CyclePhase;
  budget: CycleBudget;
  model?: string;
}

export function normalizeLaunchParams(params: Record<string, unknown>): NormalizedLaunch {
  const text = params["text"];
  if (typeof text !== "string" || !text.trim() || text.includes("\0") ||
      new TextEncoder().encode(text).length > MAX_LAUNCH_TEXT_BYTES) {
    throw new ContractError("invalid_request", "invalid_param", `text: non-empty text up to ${MAX_LAUNCH_TEXT_BYTES} bytes expected`);
  }
  const model = parseModelChoice(params["model"]);
  return {
    text: text.trim(),
    approval: parseApprovalMode(params["approval"]),
    phase: parseCyclePhase(params["phase"]),
    budget: parseCycleBudget(params["budget"]),
    ...(model ? { model } : {}),
  };
}

/**
 * Sidecar permission derived in main (never sent by the renderer) — the rights of the access mode
 * the owner picked; the phase decides how they are reached:
 * - `ultra` → `full` (the hard safety floor stays in the core);
 * - `careful`, `smart`, `always` → `ask`; the exact mode travels as `engine_approval` (`engineApprovalForLaunch`).
 *
 * `phase=plan` does not lower the permission: the sidecar runs the plan itself read-only and opens the
 * build run only after the owner approves the plan (owner decision 2026-12-19: approve → implementation).
 * With `read_only` here the sidecar had to refuse `plan.approve` and the plan could never be approved.
 */
export function permissionForLaunch(launch: { approval: ApprovalMode; phase: CyclePhase }): PermissionMode {
  return launch.approval === "ultra" ? "full" : "ask";
}

/**
 * Engine approval sent with the sidecar start command (`engine_approval`, like `--approval` in the CLI):
 * the composer mode the owner picked. The phase does not change it — the sidecar runs the plan itself
 * read-only and careful on its own (`read_only_phase`), and after the owner approves the plan the build
 * run continues with this mode. Sending `careful` for a plan launch made every approved plan run careful,
 * whatever access mode the owner had chosen.
 */
export function engineApprovalForLaunch(launch: { approval: ApprovalMode; phase: CyclePhase }): ApprovalMode {
  return launch.approval;
}

/** Sidecar `limits` for the start command: seconds and steps only (A20). */
export function limitsForBudget(budget: CycleBudget): Record<string, number> | undefined {
  const out: Record<string, number> = {};
  if (budget.seconds) out["seconds"] = budget.seconds;
  if (budget.steps) out["steps"] = budget.steps;
  return Object.keys(out).length ? out : undefined;
}
