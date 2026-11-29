// Local filesystem and transport guards. The renderer never chooses a path or a host: folder paths come only
// from a native dialog; SSH host keys come only from the pinned known_hosts file of the active profile.
import { existsSync, lstatSync, realpathSync } from "node:fs";
import { isAbsolute, resolve, sep } from "node:path";
import { ContractError } from "../shared/contract";

const MAX_PATH = 4096;

/** A bound folder must be an existing, real directory — never a symlink to somewhere else. */
export function assertBoundFolder(input: unknown): string {
  if (typeof input !== "string" || !input || input.length > MAX_PATH || !isAbsolute(input) || input.includes("\0")) {
    throw new ContractError("forbidden", "folder: absolute path expected");
  }
  const path = resolve(input);
  if (!existsSync(path)) throw new ContractError("forbidden", "folder: does not exist");
  const stat = lstatSync(path);
  if (!stat.isDirectory() || stat.isSymbolicLink()) throw new ContractError("forbidden", "folder: real directory expected");
  return realpathSync(path);
}

const SECRET_NAMES = new Set([".env", ".session", "id_rsa", "id_ed25519", "known_hosts", "credentials.json"]);

/** Exclusion rule the bridge adds to every preview: secrets and editor/build caches are never staged. */
export function isExcluded(relativePath: string): boolean {
  const parts = relativePath.split("/");
  return parts.some((part) => SECRET_NAMES.has(part) || part.startsWith(".harness-") || part === "node_modules" || part === ".git");
}

/** The bind target for rsync is always a literal host from the server profile; the renderer supplies no host. */
export function assertPinnedTarget(host: unknown, expectedFingerprint: unknown): string {
  if (typeof host !== "string" || !/^[A-Za-z0-9._-]{1,253}$/.test(host)) throw new ContractError("forbidden", "server: invalid host");
  if (typeof expectedFingerprint !== "string" || !/^SHA256:[A-Za-z0-9+/]{43}$/.test(expectedFingerprint)) {
    throw new ContractError("forbidden", "server: pinned SHA256 fingerprint expected");
  }
  return host;
}

export function withinRoot(root: string, candidate: string): boolean {
  return candidate === root || candidate.startsWith(root + sep);
}
