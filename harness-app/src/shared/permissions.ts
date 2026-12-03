import { ContractError } from "./errors";

export const PERMISSION_MODES = ["read_only", "ask", "full"] as const;
export type PermissionMode = (typeof PERMISSION_MODES)[number];

export const ENGINE_MODE: Record<PermissionMode, "careful" | "ultra"> = {
  read_only: "careful",
  ask: "careful",
  full: "ultra",
};

export const READ_ONLY_TOOLS = [
  "read",
  "search_files",
  "skill_view",
  "code_search",
  "wait_children",
] as const;

export type UiLanguage = "en" | "ru";

export function isPermissionMode(value: unknown): value is PermissionMode {
  return typeof value === "string" && (PERMISSION_MODES as readonly string[]).includes(value);
}

export function parsePermissionMode(value: unknown): PermissionMode {
  if (!isPermissionMode(value)) {
    throw new ContractError(
      "invalid_request",
      "unknown_permission",
      `permission must be one of ${PERMISSION_MODES.join(", ")}`,
    );
  }
  return value;
}

export function permissionLabel(mode: PermissionMode, lang: UiLanguage = "en"): string {
  if (lang === "ru") {
    switch (mode) {
      case "read_only":
        return "только чтение (read-only)";
      case "ask":
        return "спрашивать";
      case "full":
        return "полный доступ";
    }
  }
  switch (mode) {
    case "read_only":
      return "read-only";
    case "ask":
      return "ask";
    case "full":
      return "full";
  }
}
