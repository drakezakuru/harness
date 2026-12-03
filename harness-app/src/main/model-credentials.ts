import { randomUUID } from "node:crypto";
import { chmodSync, closeSync, fchmodSync, lstatSync, mkdirSync, openSync, unlinkSync, writeFileSync } from "node:fs";
import { dirname, isAbsolute, join } from "node:path";
import { bridgeError } from "../shared/ipc";

const KEY_TTL_MS = 5 * 60_000;
const MAX_KEY_BYTES = 8192;
const CREDENTIAL_DIR = "model-credentials";

/** One ephemeral paste per native window. The only value returned to the renderer is an opaque id. */
export class StagedModelKey {
  private value?: { id: string; secret: string; expiresAt: number };
  private timer?: ReturnType<typeof setTimeout>;

  stage(secret: unknown): string {
    // Both the desktop verifier and engine strip quote wrappers from the file format.
    // Reject ambiguous inputs instead of testing one value and saving another.
    if (typeof secret !== "string" || !secret || secret.length > MAX_KEY_BYTES || /[^\x21-\x7e]/.test(secret) ||
        /^['"]|['"]$/.test(secret)) {
      throw bridgeError("invalid_request", "invalid_model_key_input", "Paste the API key by itself, without spaces, wrapping quotes, or line breaks.");
    }
    this.clear();
    const id = randomUUID();
    this.value = { id, secret, expiresAt: Date.now() + KEY_TTL_MS };
    this.timer = setTimeout(() => this.clear(), KEY_TTL_MS);
    this.timer.unref();
    return id;
  }

  get(id: unknown): string | undefined {
    if (this.value && this.value.expiresAt <= Date.now()) this.clear();
    return this.value?.id === id ? this.value?.secret : undefined;
  }

  has(id: unknown): boolean { return this.get(id) !== undefined; }

  clear(): void {
    this.value = undefined;
    clearTimeout(this.timer);
    this.timer = undefined;
  }
}

function requireOwnedDirectory(path: string, exactMode?: number): void {
  const st = lstatSync(path);
  const uid = process.getuid?.();
  if (!st.isDirectory() || uid === undefined || st.uid !== uid || (st.mode & 0o022) !== 0 ||
      (exactMode !== undefined && (st.mode & 0o7777) !== exactMode)) throw new Error();
}

/** Create a new immutable credential file; do not overwrite the currently referenced key on failed saves. */
export function writeManagedModelKey(sessionDir: string, secret: string): { path: string; discard: () => void } {
  let created: string | undefined;
  const discard = () => {
    if (!created) return;
    try { unlinkSync(created); } catch { /* Do not expose filesystem errors or retry deletion. */ }
    created = undefined;
  };
  try {
    if (!isAbsolute(sessionDir)) throw new Error();
    requireOwnedDirectory(sessionDir);
    const dir = join(sessionDir, CREDENTIAL_DIR);
    try {
      mkdirSync(dir, { mode: 0o700 });
      chmodSync(dir, 0o700); // Restore the expected owner access even under a restrictive umask.
    } catch (err) {
      if ((err as NodeJS.ErrnoException).code !== "EEXIST") throw err;
    }
    requireOwnedDirectory(dir, 0o700);
    const path = join(dir, `provider-${randomUUID()}.key`);
    const fd = openSync(path, "wx", 0o600); // Exclusive create also refuses an existing symlink.
    created = path;
    try {
      fchmodSync(fd, 0o600);
      writeFileSync(fd, `HARNESS_API_KEY=${secret}\n`, "utf8");
    } finally {
      closeSync(fd);
    }
    return { path, discard };
  } catch {
    discard();
    throw bridgeError("unavailable", "model_key_storage_unavailable", "Could not create a private API key file. Check the application's data folder permissions and try again.");
  }
}

export function isManagedModelKey(sessionDir: string, path: string): boolean {
  return dirname(path) === join(sessionDir, CREDENTIAL_DIR);
}
