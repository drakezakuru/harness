import { createHash, randomUUID } from "node:crypto";
import { contract, type GrantKind } from "../../shared/contract";
import { bridgeError } from "../../shared/ipc";

interface CycleGrantRecord {
  id: string;
  folderId: string;
  folderToken: string;
  draftDigest: string;
  expiresAt: number;
  used: boolean;
}

export function computeDraftDigest(draft: {
  goal: string;
  permission: string;
  preset?: string;
  role?: string;
  planBeforeEdit?: boolean;
}): string {
  return createHash("sha256")
    .update(
      JSON.stringify({
        goal: draft.goal,
        permission: draft.permission,
        preset: draft.preset ?? "custom",
        role: draft.role ?? "lead",
        planBeforeEdit: Boolean(draft.planBeforeEdit),
      }),
      "utf8",
    )
    .digest("hex");
}

/**
 * Atomic synchronous GrantLedger (`B3`, `SID-04`, `PLAN.md §bridge-cycle`):
 * - `preview`, `diff`, `apply`, and `cycle` grants are scoped to `folderId` (+ `stagingId` or `folderToken + draft`).
 * - Single-use grants (`preview`, `cycle`) are consumed SYNCHRONOUSLY before any `await` or child spawn.
 */
export class GrantLedger {
  private readonly genericGrants = new Map<string, number>();
  private readonly cycleGrants = new Map<string, CycleGrantRecord>();
  private readonly applying = new Set<string>();
  private readonly now: () => number;

  constructor(opts?: { now?: () => number }) {
    this.now = opts?.now ?? Date.now;
  }

  private key(kind: Exclude<GrantKind, "cycle">, folderId: string, stagingId?: string): string {
    return `${kind}:${folderId}:${stagingId ?? ""}`;
  }

  issue(kind: Exclude<GrantKind, "cycle">, folderId: string, stagingId?: string): void {
    const ttl = contract.grants[kind]?.ttlMs ?? 0;
    if (ttl > 0) {
      this.genericGrants.set(this.key(kind, folderId, stagingId), this.now() + ttl);
    }
  }

  has(kind: Exclude<GrantKind, "cycle">, folderId: string, stagingId?: string): boolean {
    const k = this.key(kind, folderId, stagingId);
    const exp = this.genericGrants.get(k);
    if (exp === undefined) return false;
    if (exp <= this.now()) {
      this.genericGrants.delete(k);
      return false;
    }
    return true;
  }

  /** Consume synchronously; returns false if missing or expired. */
  consume(kind: Exclude<GrantKind, "cycle">, folderId: string, stagingId?: string): boolean {
    const ok = this.has(kind, folderId, stagingId);
    this.genericGrants.delete(this.key(kind, folderId, stagingId));
    return ok;
  }

  acquireApplyLock(folderId: string, stagingId?: string): string {
    const k = `${folderId}:${stagingId ?? ""}`;
    if (this.applying.has(k)) {
      throw bridgeError("conflict", "apply_in_flight", "another apply of this staging is already running");
    }
    this.applying.add(k);
    return k;
  }

  releaseApplyLock(lockKey: string | undefined): void {
    if (lockKey) this.applying.delete(lockKey);
  }

  issueCycleGrant(args: {
    folderId: string;
    folderToken: string;
    goal: string;
    permission: string;
    preset?: string;
    role?: string;
    planBeforeEdit?: boolean;
  }): { grantId: string; folderToken: string; expiresAt: number } {
    const ttl = contract.grants.cycle?.ttlMs ?? 900_000;
    const expiresAt = this.now() + ttl;
    const id = randomUUID();
    const draftDigest = computeDraftDigest({
      goal: args.goal,
      permission: args.permission,
      preset: args.preset,
      role: args.role,
      planBeforeEdit: args.planBeforeEdit,
    });
    this.cycleGrants.set(`${args.folderId}:${args.folderToken}`, {
      id,
      folderId: args.folderId,
      folderToken: args.folderToken,
      draftDigest,
      expiresAt,
      used: false,
    });
    return { grantId: id, folderToken: args.folderToken, expiresAt };
  }

  /**
   * Synchronously verifies and consumes the single-use `cycle` grant BEFORE any `await` or spawn.
   * Two concurrent `cycle.start` calls racing on the same folder+draft cannot both pass.
   */
  consumeCycleGrantSync(args: {
    folderId: string;
    folderToken: string;
    goal: string;
    permission: string;
    preset?: string;
    role?: string;
    planBeforeEdit?: boolean;
  }): void {
    const k = `${args.folderId}:${args.folderToken}`;
    const rec = this.cycleGrants.get(k);
    if (!rec) {
      throw bridgeError("forbidden", "grant_missing", "no cycle grant for this folder; open the start card first");
    }
    if (rec.used) {
      this.cycleGrants.delete(k);
      throw bridgeError("forbidden", "grant_consumed", "cycle grant has already been consumed");
    }
    if (rec.expiresAt <= this.now()) {
      this.cycleGrants.delete(k);
      throw bridgeError("forbidden", "grant_expired", "cycle grant has expired");
    }
    const digest = computeDraftDigest({
      goal: args.goal,
      permission: args.permission,
      preset: args.preset,
      role: args.role,
      planBeforeEdit: args.planBeforeEdit,
    });
    if (rec.draftDigest !== digest) {
      throw bridgeError("forbidden", "grant_stale", "cycle draft changed since launch grant was issued");
    }
    rec.used = true;
    this.cycleGrants.delete(k);
  }

  clearAll(): void {
    this.genericGrants.clear();
    this.cycleGrants.clear();
    this.applying.clear();
  }
}
