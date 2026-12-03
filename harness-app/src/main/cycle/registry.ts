import { randomUUID } from "node:crypto";
import { lstatSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { contractRules, FOLDER_TOKEN_RE, isPlainObject, UUID_RE } from "../../shared/contract";
import { TERMINAL_CYCLE_STATES, type CycleState } from "./protocol";

const CYCLE_ID_RE = new RegExp(contractRules.patterns.cycleId);

export interface ClosedCycleEntry extends Record<string, unknown> {
  cycle: string;
  folderId: string;
  folderToken: string;
  state: CycleState;
  session: string;
}

/** Host-only activity history. Python alone owns active-cycles.json and its flock. */
export class ClosedCycles {
  private readonly file: string;

  constructor(private readonly sessionDir: string) {
    mkdirSync(sessionDir, { recursive: true, mode: 0o700 });
    this.file = join(sessionDir, "desktop-closed-cycles.json");
  }

  list(): ClosedCycleEntry[] {
    try {
      const st = lstatSync(this.file);
      if (!st.isFile() || st.size > 512 * 1024) return [];
      const data: unknown = JSON.parse(readFileSync(this.file, "utf8"));
      if (!Array.isArray(data)) return [];
      return data.filter((row): row is ClosedCycleEntry => isPlainObject(row) &&
        typeof row.cycle === "string" && CYCLE_ID_RE.test(row.cycle) &&
        typeof row.folderId === "string" && UUID_RE.test(row.folderId) &&
        typeof row.folderToken === "string" && FOLDER_TOKEN_RE.test(row.folderToken) &&
        typeof row.session === "string" && /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}$/.test(row.session) &&
        TERMINAL_CYCLE_STATES.has(row.state as CycleState)).reverse();
    } catch {
      return [];
    }
  }

  save(entry: ClosedCycleEntry): void {
    const entries = this.list().filter((row) => row.cycle !== entry.cycle).reverse();
    const tmp = join(this.sessionDir, `.closed-${randomUUID()}`);
    writeFileSync(tmp, JSON.stringify([...entries.slice(-39), entry]), { mode: 0o600, flag: "wx" });
    renameSync(tmp, this.file);
  }
}
