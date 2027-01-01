import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { randomUUID } from "node:crypto";
import { bridgeError } from "../../shared/ipc";

export type PermissionDecision = "allow_once" | "allow_session" | "allow_project" | "deny";
export type PermissionRisk = "low" | "medium" | "high";

export const DEFAULT_PERMISSION_TTL_MS = 120_000;
export const PROJECT_GRANT_TTL_MS = 7 * 24 * 60 * 60 * 1000; // 7 days (D22)

export interface PendingPermission {
  permission_id: string;
  cycle: string;
  folderId: string;
  folderToken: string;
  action: string;
  reason: string;
  risk: PermissionRisk;
  files: string[];
  expiresAt: number;
  timer: ReturnType<typeof setTimeout>;
  resolve: (out: { decision: PermissionDecision; by: "owner" | "timeout" | "disconnect"; note?: string }) => void;
}

interface StoredProjectPermission {
  folderToken: string;
  action: string;
  expiresAt: number;
}

/**
 * 4-scope fail-closed PermissionBroker (`allow_once | allow_session | allow_project | deny`):
 * - Timeout (`120s`) and disconnect ALWAYS resolve to `{ decision: "deny", by: "timeout" | "disconnect" }`.
 * - Persistent scopes (`allow_session`, `allow_project`) are disallowed for `risk === "high"`.
 * - `allow_project` persists per `folderToken` in `app-data` with 7-day TTL (`D22`).
 */
export class PermissionBroker {
  private readonly pending = new Map<string, PendingPermission>();
  private readonly sessionAllows = new Map<string, Set<string>>();
  private projectAllows: StoredProjectPermission[] = [];
  private readonly now: () => number;

  constructor(
    private readonly storePath?: string,
    opts?: { now?: () => number },
  ) {
    this.now = opts?.now ?? Date.now;
    this.loadProjectAllows();
  }

  private loadProjectAllows(): void {
    if (!this.storePath || !existsSync(this.storePath)) return;
    try {
      const parsed = JSON.parse(readFileSync(this.storePath, "utf8")) as StoredProjectPermission[];
      if (Array.isArray(parsed)) {
        const t = this.now();
        this.projectAllows = parsed.filter(
          (r) =>
            r &&
            typeof r.folderToken === "string" &&
            typeof r.action === "string" &&
            typeof r.expiresAt === "number" &&
            r.expiresAt > t,
        );
      }
    } catch {
      this.projectAllows = [];
    }
  }

  private saveProjectAllows(): void {
    if (!this.storePath) return;
    const dir = dirname(this.storePath);
    mkdirSync(dir, { recursive: true, mode: 0o700 });
    const tmp = join(dir, `.tmp-${randomUUID()}`);
    writeFileSync(tmp, JSON.stringify(this.projectAllows), { mode: 0o600 });
    renameSync(tmp, this.storePath);
  }

  allowedScopesFor(risk: PermissionRisk): PermissionDecision[] {
    if (risk === "high") {
      return ["allow_once", "deny"];
    }
    return ["allow_once", "allow_session", "allow_project", "deny"];
  }

  isPreApproved(cycle: string, folderToken: string, action: string, risk: PermissionRisk): boolean {
    if (risk === "high") return false;
    if (this.sessionAllows.get(cycle)?.has(action)) return true;
    const t = this.now();
    this.projectAllows = this.projectAllows.filter((r) => r.expiresAt > t);
    return this.projectAllows.some((r) => r.folderToken === folderToken && r.action === action);
  }

  revokeProject(folderToken: string, action?: string): void {
    this.projectAllows = this.projectAllows.filter(
      (r) => !(r.folderToken === folderToken && (!action || r.action === action)),
    );
    this.saveProjectAllows();
  }

  clearCycle(cycle: string, reason: "timeout" | "disconnect" = "disconnect"): void {
    this.sessionAllows.delete(cycle);
    for (const [id, item] of this.pending.entries()) {
      if (item.cycle === cycle) {
        clearTimeout(item.timer);
        this.pending.delete(id);
        item.resolve({ decision: "deny", by: reason });
      }
    }
  }

  retainPending(cycle: string, permissionId: string | null): void {
    for (const [id, item] of this.pending) {
      if (item.cycle !== cycle || id === permissionId) continue;
      clearTimeout(item.timer);
      this.pending.delete(id);
      item.resolve({ decision: "deny", by: "disconnect" });
    }
  }

  awaitDecision(args: {
    permissionId: string;
    cycle: string;
    folderId: string;
    folderToken: string;
    action: string;
    reason: string;
    risk: PermissionRisk;
    files: string[];
    ttlMs?: number;
    expiresAt?: number;
    requireFreshAnswer?: boolean;
  }): Promise<{ decision: PermissionDecision; by: "owner" | "timeout" | "disconnect"; note?: string }> {
    const existing = this.pending.get(args.permissionId);
    if (existing) {
      throw bridgeError("conflict", "permission_already_resolved", "duplicate permission_id");
    }
    if (!args.requireFreshAnswer && this.isPreApproved(args.cycle, args.folderToken, args.action, args.risk)) {
      return Promise.resolve({ decision: "allow_once", by: "owner" });
    }
    return new Promise((resolve) => {
      const expiresAt = args.expiresAt ?? this.now() + (args.ttlMs ?? DEFAULT_PERMISSION_TTL_MS);
      const ttl = Math.max(0, expiresAt - this.now());
      const timer = setTimeout(() => {
        const entry = this.pending.get(args.permissionId);
        if (!entry) return;
        this.pending.delete(args.permissionId);
        entry.resolve({ decision: "deny", by: "timeout" });
      }, ttl);
      this.pending.set(args.permissionId, {
        permission_id: args.permissionId,
        cycle: args.cycle,
        folderId: args.folderId,
        folderToken: args.folderToken,
        action: args.action,
        reason: args.reason,
        risk: args.risk,
        files: args.files,
        expiresAt,
        timer,
        resolve,
      });
    });
  }

  resolveDecision(args: {
    permissionId: string;
    cycle: string;
    decision: PermissionDecision;
    note?: string;
  }): { decision: PermissionDecision; by: "owner"; note?: string } {
    const entry = this.pending.get(args.permissionId);
    if (!entry) {
      throw bridgeError("invalid_request", "permission_not_found", "permission request not found or already resolved");
    }
    if (entry.cycle !== args.cycle) {
      throw bridgeError("forbidden", "permission_not_found", "permission request does not belong to this cycle");
    }
    if (entry.expiresAt <= this.now()) {
      clearTimeout(entry.timer);
      this.pending.delete(args.permissionId);
      entry.resolve({ decision: "deny", by: "timeout" });
      throw bridgeError("conflict", "permission_expired", "permission request expired");
    }
    if (!this.allowedScopesFor(entry.risk).includes(args.decision)) {
      throw bridgeError(
        "forbidden",
        "invalid_request",
        `${args.decision} is not allowed for risk=${entry.risk}`,
      );
    }
    if (args.note && args.decision !== "deny") {
      throw bridgeError("invalid_request", "invalid_request", "note is allowed only when decision is deny");
    }

    clearTimeout(entry.timer);
    this.pending.delete(args.permissionId);

    if (args.decision === "allow_session") {
      let set = this.sessionAllows.get(entry.cycle);
      if (!set) {
        set = new Set();
        this.sessionAllows.set(entry.cycle, set);
      }
      set.add(entry.action);
    } else if (args.decision === "allow_project") {
      this.revokeProject(entry.folderToken, entry.action);
      this.projectAllows.push({
        folderToken: entry.folderToken,
        action: entry.action,
        expiresAt: this.now() + PROJECT_GRANT_TTL_MS,
      });
      this.saveProjectAllows();
    }

    const res = {
      decision: args.decision,
      by: "owner" as const,
      ...(args.note ? { note: args.note } : {}),
    };
    entry.resolve(res);
    return res;
  }

  listPending(cycle: string): Array<Record<string, unknown>> {
    const out: Array<Record<string, unknown>> = [];
    for (const item of this.pending.values()) {
      if (item.cycle === cycle) {
        out.push({
          permission_id: item.permission_id,
          action: item.action,
          reason: item.reason,
          risk: item.risk,
          files: item.files,
          expires_at: new Date(item.expiresAt).toISOString(),
        });
      }
    }
    return out;
  }
}
