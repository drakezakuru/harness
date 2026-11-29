// Small durable state of the desktop shell (folder registry, task->folder binding). No credentials, ever.
import { mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { randomUUID } from "node:crypto";
import { UUID_RE } from "../shared/contract";

export interface FolderRecord {
  id: string;
  path: string;
  name: string;
}

interface Persisted {
  folders: FolderRecord[];
  tasks: Record<string, string>;
  /** `${folderId}/${stagingId}` -> rollback ids produced by applies of that staging (survives restarts: the CLI keeps the receipts). */
  rollbacks: Record<string, string[]>;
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
    return { folders, tasks, rollbacks };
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
    mkdirSync(dirname(this.file), { recursive: true, mode: 0o700 });
    const tmp = join(dirname(this.file), `.tmp-${randomUUID()}`);
    writeFileSync(tmp, JSON.stringify(this.data), { mode: 0o600 });
    renameSync(tmp, this.file);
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
