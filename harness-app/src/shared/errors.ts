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
