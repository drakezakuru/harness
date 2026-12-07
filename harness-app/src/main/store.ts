// Small durable state of the desktop shell. Model settings contain a file reference, never key contents.
import { closeSync, mkdirSync, openSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import { dirname, isAbsolute, join } from "node:path";
import { randomUUID } from "node:crypto";
import { UUID_RE } from "../shared/contract";
import { bridgeError } from "../shared/ipc";

export interface FolderRecord {
  id: string;
  path: string;
  name: string;
}

export interface ModelProfile {
  baseUrl: string;
  model: string;
  keyFile?: string;
  fallbackBaseUrl?: string;
  fallbackModel?: string;
  fallbackKeyFile?: string;
  waitWindowS?: number;
}

// Keep the unconfigured desktop aligned with Python's ModelConfig defaults.
const DEFAULT_MODEL: Readonly<ModelProfile> = {
  baseUrl: "http://127.0.0.1:12040/v1",
  model: "deepseek-v4.1-flash-1017",
};

interface Persisted {
  folders: FolderRecord[];
  tasks: Record<string, string>;
  /** `${folderId}/${stagingId}` -> rollback ids produced by applies of that staging (survives restarts: the CLI keeps the receipts). */
  rollbacks: Record<string, string[]>;
  modelProfile?: ModelProfile;
}

/** Model settings are explicit, credential-free HTTP(S) URLs; allow plaintext only for loopback. */
export function modelTarget(baseUrl: unknown, model: unknown): Omit<ModelProfile, "keyFile"> {
  if (typeof model !== "string" || !model.trim() || model.length > 256 || /[\x00-\x1f\x7f]/.test(model)) {
    throw bridgeError("invalid_request", "invalid_model", "A non-empty model name is required");
  }
  if (typeof baseUrl === "string" && baseUrl.length <= 2048 && /^https?:\/\/[^/]/i.test(baseUrl) && !/[\s\x00-\x1f\x7f\\?#]/.test(baseUrl)) {
    try {
      const url = new URL(baseUrl);
      const loopback = ["127.0.0.1", "[::1]", "localhost"].includes(url.hostname);
      if (!url.username && !url.password && !baseUrl.split("/")[2]?.includes("@") && url.hostname &&
          (url.protocol === "https:" || (url.protocol === "http:" && loopback))) {
        return { baseUrl: url.href.replace(/\/+$/, ""), model: model.trim() };
      }
    } catch {
      // Do not include the rejected URL; it can contain credentials.
    }
  }
  throw bridgeError("invalid_request", "invalid_model_url", "Use an HTTPS provider URL (or loopback HTTP) without credentials, query or fragment");
}

function storedProfile(value: Partial<ModelProfile> | undefined): ModelProfile | undefined {
  if (!value) return undefined;
  try {
    const profile: ModelProfile = modelTarget(value.baseUrl, value.model);
    if (value.keyFile !== undefined) {
      if (typeof value.keyFile !== "string" || !isAbsolute(value.keyFile) || value.keyFile.includes("\0")) return undefined;
      profile.keyFile = value.keyFile;
    }
    if (value.fallbackBaseUrl !== undefined && value.fallbackModel !== undefined) {
      const fb = modelTarget(value.fallbackBaseUrl, value.fallbackModel);
      profile.fallbackBaseUrl = fb.baseUrl;
      profile.fallbackModel = fb.model;
    }
    if (value.fallbackKeyFile !== undefined) {
      if (typeof value.fallbackKeyFile !== "string" || !isAbsolute(value.fallbackKeyFile) || value.fallbackKeyFile.includes("\0")) return undefined;
      profile.fallbackKeyFile = value.fallbackKeyFile;
    }
    if (typeof value.waitWindowS === "number" && Number.isFinite(value.waitWindowS) && value.waitWindowS >= 0 && value.waitWindowS <= 600) {
      profile.waitWindowS = value.waitWindowS;
    }
    return profile;
  } catch {
    return undefined;
  }
}

/** Same-directory exclusive temporary file + rename, so readers see the old or complete new config. */
export function writePrivateFile(file: string, contents: string): void {
  const dir = dirname(file);
  mkdirSync(dir, { recursive: true, mode: 0o700 });
  const temp = join(dir, `.tmp-${randomUUID()}`);
  const fd = openSync(temp, "wx", 0o600);
  try {
    try {
      writeFileSync(fd, contents, "utf8");
    } finally {
      closeSync(fd);
    }
    renameSync(temp, file);
  } catch (err) {
    try { unlinkSync(temp); } catch { /* best-effort cleanup */ }
    throw err;
  }
}

function readJson(path: string): Persisted {
  try {
    const raw = JSON.parse(readFileSync(path, "utf8")) as Partial<Persisted>;
    const folders = (Array.isArray(raw.folders) ? raw.folders : []).filter(
      (f): f is FolderRecord => !!f && typeof f.id === "string" && UUID_RE.test(f.id) && typeof f.path === "string" && typeof f.name === "string",
    );
    const tasks: Record<string, string> = {};
    for (const [k, v] of Object.entries(raw.tasks ?? {})) if (UUID_RE.test(k) && typeof v === "string" && folders.some((f) => f.id === v)) tasks[k] = v;
    const rollbacks: Record<string, string[]> = {};
    for (const [k, v] of Object.entries(raw.rollbacks ?? {})) {
      if (folders.some((f) => k.startsWith(f.id + "/")) && Array.isArray(v)) rollbacks[k] = v.filter((x): x is string => typeof x === "string");
    }
    return { folders, tasks, rollbacks, modelProfile: storedProfile(raw.modelProfile) };
  } catch {
    return { folders: [], tasks: {}, rollbacks: {} };
  }
}

export class ShellStore {
  private data: Persisted;
  constructor(private readonly file: string) {
    this.data = readJson(file);
  }

  private save(): void {
    writePrivateFile(this.file, JSON.stringify(this.data));
  }

  modelProfile(): ModelProfile {
    return { ...(this.data.modelProfile ?? DEFAULT_MODEL) };
  }

  hasSavedModelProfile(): boolean {
    return this.data.modelProfile !== undefined;
  }

  saveModelProfile(profile: ModelProfile): void {
    const next = { ...this.data, modelProfile: { ...profile } };
    writePrivateFile(this.file, JSON.stringify(next));
    this.data = next;
  }

  folders(): FolderRecord[] {
    return [...this.data.folders];
  }

  folder(id: string): FolderRecord | undefined {
    return this.data.folders.find((f) => f.id === id);
  }

  addFolder(path: string, name: string): FolderRecord {
    const existing = this.data.folders.find((f) => f.path === path);
    if (existing) return existing;
    const record = { id: randomUUID(), path, name };
    this.data.folders.push(record);
    this.save();
    return record;
  }

  removeFolder(id: string): boolean {
    const before = this.data.folders.length;
    this.data.folders = this.data.folders.filter((f) => f.id !== id);
    for (const [t, f] of Object.entries(this.data.tasks)) if (f === id) delete this.data.tasks[t];
    for (const k of Object.keys(this.data.rollbacks)) if (k.startsWith(id + "/")) delete this.data.rollbacks[k];
    if (this.data.folders.length === before) return false;
    this.save();
    return true;
  }

  bindTask(taskId: string, folderId: string): void {
    if (this.data.tasks[taskId] === folderId) return;
    this.data.tasks[taskId] = folderId;
    this.save();
  }

  addRollback(folderId: string, stagingId: string, rollbackId: string): void {
    const key = `${folderId}/${stagingId}`;
    const list = this.data.rollbacks[key] ?? [];
    if (list.includes(rollbackId)) return;
    this.data.rollbacks[key] = [...list, rollbackId].slice(-50);
    this.save();
  }

  hasRollback(folderId: string, stagingId: string, rollbackId: string): boolean {
    return (this.data.rollbacks[`${folderId}/${stagingId}`] ?? []).includes(rollbackId);
  }

  folderOfTask(taskId: string): string | undefined {
    return this.data.tasks[taskId];
  }
}

const STATE_NAME = /^[0-9a-f-]{36}$/;

/**
 * The CLI keeps a per-task client state (`<session.dir>/server-tasks/<task uuid>.json`: cursor, command ids, base hashes). Clearing ONLY
 * the cursor is what `harness sessions events --from-start` does; it makes the next `sessions resume` replay the journal from the start.
 * Pinned by harness/tests/test_desktop_bridge_protocol.py. Returns true if a state file was changed.
 */
export function clearTaskCursor(sessionDir: string, taskId: string): boolean {
  if (!STATE_NAME.test(taskId)) return false;
  const file = join(sessionDir, "server-tasks", `${taskId}.json`);
  try {
    const data = JSON.parse(readFileSync(file, "utf8")) as Record<string, unknown>;
    if (data === null || typeof data !== "object" || !("cursor" in data) || data.cursor === null) return false;
    data.cursor = null;
    const tmp = join(dirname(file), `.tmp-${randomUUID()}`);
    writeFileSync(tmp, JSON.stringify(data), { mode: 0o600 });
    renameSync(tmp, file);
    return true;
  } catch {
    return false;
  }
}
