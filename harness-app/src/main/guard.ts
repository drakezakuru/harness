// Local filesystem and transport guards. The renderer never chooses a path or a host: folder paths come only
// from a native dialog; SSH host keys come only from the pinned known_hosts file of the active profile.
import { createHash } from "node:crypto";
import { existsSync, lstatSync, realpathSync } from "node:fs";
import { isAbsolute, resolve, sep } from "node:path";
import { ContractError, isVcsOrConfigPath } from "../shared/contract";
import { isSecretPath } from "../shared/secretPaths.generated";

const MAX_PATH = 4096;

/** A bound folder must be an existing, real directory — never a symlink to somewhere else. */
export function assertBoundFolder(input: unknown): string {
  if (typeof input !== "string" || !input || input.length > MAX_PATH || !isAbsolute(input) || input.includes("\0")) {
    throw new ContractError("forbidden", "forbidden", "folder: absolute path expected");
  }
  const path = resolve(input);
  if (!existsSync(path)) throw new ContractError("forbidden", "forbidden", "folder: does not exist");
  const stat = lstatSync(path);
  if (!stat.isDirectory() || stat.isSymbolicLink()) {
    throw new ContractError("forbidden", "forbidden", "folder: real directory expected");
  }
  return realpathSync(path);
}

export function folderTokenFor(realWorkspacePath: string): string {
  const real = assertBoundFolder(realWorkspacePath);
  const hex = createHash("sha256").update(real, "utf8").digest("hex").slice(0, 16);
  return `sha256:${hex}`;
}

/** Verify an SSH keyFile / knownHosts path is a regular non-symlink file; private keys should not be world-readable. */
export function verifiedSupportFile(filePath: string | undefined, requirePrivateMode = false): string | undefined {
  if (!filePath || !existsSync(filePath)) return undefined;
  const st = lstatSync(filePath);
  if (st.isSymbolicLink() || !st.isFile()) return undefined;
  if (requirePrivateMode && process.platform !== "win32" && (st.mode & 0o077) !== 0) {
    throw new ContractError("forbidden", "insecure_key_file", "SSH private key must have 0600 permissions");
  }
  return filePath;
}

/** Exclusion rule the bridge adds to every preview: canonical secrets, VCS internals, CLI configs, and build caches. */
export function isExcluded(relativePath: string): boolean {
  if (isSecretPath(relativePath) || isVcsOrConfigPath(relativePath)) return true;
  const norm = relativePath.normalize("NFKC").replace(/\\/g, "/");
  const parts = norm.split("/").filter(Boolean);
  return parts.some((part) => part.startsWith(".harness-") || part === "node_modules" || part === ".git");
}

/** The bind target for rsync is always a literal host from the server profile; the renderer supplies no host. */
export function assertPinnedTarget(host: unknown, expectedFingerprint: unknown): string {
  if (typeof host !== "string" || !/^[A-Za-z0-9._-]{1,253}$/.test(host)) {
    throw new ContractError("forbidden", "forbidden", "server: invalid host");
  }
  if (typeof expectedFingerprint !== "string" || !/^SHA256:[A-Za-z0-9+/]{43}$/.test(expectedFingerprint)) {
    throw new ContractError("forbidden", "forbidden", "server: pinned SHA256 fingerprint expected");
  }
  return host;
}

export function withinRoot(root: string, candidate: string): boolean {
  return candidate === root || candidate.startsWith(root + sep);
}
