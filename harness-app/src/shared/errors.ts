export type ErrorCategory =
  | "invalid_request"
  | "forbidden"
  | "conflict"
  | "unavailable"
  | "auth"
  | "usage"
  | "partial"
  | "interrupted"
  | "protocol"
  | "unknown";

export interface BridgeError {
  category: ErrorCategory;
  code: string;
  message: string;
  exitCode?: number | null;
}

export function bridgeError(
  category: ErrorCategory,
  code: string,
  message: string,
  exitCode: number | null = null,
): BridgeError {
  return { category, code, message, exitCode };
}

export function isBridgeError(value: unknown): value is BridgeError {
  return (
    typeof value === "object" &&
    value !== null &&
    "category" in value &&
    "code" in value &&
    "message" in value &&
    typeof (value as BridgeError).category === "string" &&
    typeof (value as BridgeError).code === "string" &&
    typeof (value as BridgeError).message === "string"
  );
}

/** Validating the contract throws an error carrying both `category` and `code` so host RPC never masks it as `bridge_error`. */
export class ContractError extends Error {
  readonly category: ErrorCategory;
  readonly code: string;

  constructor(category: ErrorCategory, code: string, message: string) {
    super(message);
    this.name = "ContractError";
    this.category = category;
    this.code = code;
  }
}

/** Typed failures of the core CLI commands behind `presets.*` / `subagents.*` (0.1.4.6, contract 4). */
export const CORE_CLI_ERROR_CODES = [
  "core_cli_failed",
  "core_cli_usage",
  "core_cli_bad_output",
  "core_cli_timeout",
  "preset_not_found",
  "preset_exists",
  "preset_invalid",
  "preset_untrusted",
  "subagent_not_found",
  "subagent_exists",
  "subagent_invalid",
  "subagent_builtin_readonly",
] as const;
export type CoreCliErrorCode = (typeof CORE_CLI_ERROR_CODES)[number];

const CORE_EXIT_CATEGORY: Record<number, ErrorCategory> = {
  1: "partial", 2: "usage", 3: "conflict", 4: "unavailable", 5: "auth", 6: "unknown", 130: "interrupted",
};

function isCoreCode(value: unknown): value is CoreCliErrorCode {
  return typeof value === "string" && (CORE_CLI_ERROR_CODES as readonly string[]).includes(value);
}

/**
 * Maps a failed core CLI run to a typed bridge error. A known `code` from the CLI `error` frame wins;
 * otherwise the exit code decides (`2` usage, `3` conflict → `*_exists`, `4` → `*_not_found`).
 * The message is a fixed text or the CLI message (callers redact it before it crosses IPC).
 */
export function coreCliError(
  family: "preset" | "subagent",
  exitCode: number | null,
  frame?: { code?: unknown; message?: unknown },
): BridgeError {
  const category = exitCode === null ? "unavailable" : (CORE_EXIT_CATEGORY[exitCode] ?? "unknown");
  const message = typeof frame?.message === "string" && frame.message.trim()
    ? frame.message.slice(0, 500)
    : exitCode === null ? "the core CLI could not be started" : `the core CLI refused the ${family} operation`;
  if (isCoreCode(frame?.code)) return bridgeError(category, frame.code, message, exitCode);
  const code: CoreCliErrorCode =
    exitCode === 2 ? "core_cli_usage"
      : exitCode === 3 ? `${family}_exists`
        : exitCode === 4 ? `${family}_not_found`
          : "core_cli_failed";
  return bridgeError(category, code, message, exitCode);
}
