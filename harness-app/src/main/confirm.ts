import { createHash, randomUUID } from "node:crypto";
import type { OperationName } from "../shared/contract";
import { bridgeError, type ConfirmResult } from "../shared/ipc";

const DEFAULT_TTL_MS = 120_000;

export type NativeConfirmHandler = (details: {
  op: OperationName;
  folderId?: string;
  folderPath?: string;
  summary: string;
}) => Promise<boolean>;

interface ConfirmationRecord {
  id: string;
  op: OperationName;
  folderId?: string;
  paramsSha256: string;
  expiresAt: number;
  used: boolean;
}

function stableJson(value: unknown): string {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return "[" + value.map(stableJson).join(",") + "]";
  }
  const keys = Object.keys(value as Record<string, unknown>).sort();
  return "{" + keys.map((k) => `${JSON.stringify(k)}:${stableJson((value as Record<string, unknown>)[k])}`).join(",") + "}";
}

export function hashConfirmParams(params: Record<string, unknown>): string {
  return createHash("sha256").update(stableJson(params), "utf8").digest("hex");
}

/**
 * Main-process confirmation broker (`N3`):
 * Renderer cannot forge confirmation with `{ confirmed: true }` or `--yes`;
 * only a one-shot token minted after a native owner prompt binds `(op, folderId, paramsSha256)`.
 */
export class ConfirmationBroker {
  private readonly records = new Map<string, ConfirmationRecord>();
  private readonly ttlMs: number;
  private readonly now: () => number;

  constructor(
    private readonly handler?: NativeConfirmHandler,
    opts?: { ttlMs?: number; now?: () => number },
  ) {
    this.ttlMs = opts?.ttlMs ?? DEFAULT_TTL_MS;
    this.now = opts?.now ?? Date.now;
  }

  private prune(): void {
    const t = this.now();
    for (const [id, rec] of this.records.entries()) {
      if (rec.used || rec.expiresAt <= t) {
        this.records.delete(id);
      }
    }
  }

  async requestConfirmation(args: {
    op: OperationName;
    folderId?: string;
    folderPath?: string;
    params: Record<string, unknown>;
    summary: string;
  }): Promise<ConfirmResult> {
    this.prune();
    if (!this.handler) {
      // Fail-closed when no native confirmation handler is attached.
      return { confirmed: false };
    }
    const approved = await this.handler({
      op: args.op,
      folderId: args.folderId,
      folderPath: args.folderPath,
      summary: args.summary,
    });
    if (!approved) {
      return { confirmed: false };
    }
    const id = randomUUID();
    this.records.set(id, {
      id,
      op: args.op,
      folderId: args.folderId,
      paramsSha256: hashConfirmParams(args.params),
      expiresAt: this.now() + this.ttlMs,
      used: false,
    });
    return { confirmed: true, confirmationId: id };
  }

  /** Synchronously validate & consume a one-shot confirmation token BEFORE any `await` or spawn. */
  consume(args: {
    confirmationId?: string;
    op: OperationName;
    folderId?: string;
    params: Record<string, unknown>;
  }): void {
    this.prune();
    if (!args.confirmationId) {
      throw bridgeError(
        "forbidden",
        "confirmation_required",
        `${args.op}: native owner confirmation is required`,
      );
    }
    const rec = this.records.get(args.confirmationId);
    if (!rec || rec.used || rec.expiresAt <= this.now()) {
      this.records.delete(args.confirmationId);
      throw bridgeError("forbidden", "confirmation_invalid", `${args.op}: confirmation missing, used, or expired`);
    }
    if (rec.op !== args.op || rec.folderId !== args.folderId || rec.paramsSha256 !== hashConfirmParams(args.params)) {
      throw bridgeError("forbidden", "confirmation_invalid", `${args.op}: confirmation does not match request`);
    }
    rec.used = true;
    this.records.delete(args.confirmationId);
  }
}
