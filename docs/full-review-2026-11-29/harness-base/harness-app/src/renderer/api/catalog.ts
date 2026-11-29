// Typed view of the parity catalog frame emitted by `harness parity list --json`.
// The catalog is the ONE table shared by the panel API clients, this desktop and the CLI. Nothing here addresses a raw route:
// an action id is resolved against the frame, then mapped to one of the five fixed `parity.*` bridge operations.
import { isOperation } from "../../shared/contract";

export interface CatalogParam {
  name: string;
  type: string;
  required?: boolean;
  where?: string;
}

export interface CatalogAction {
  id: string;
  area: string;
  title: string;
  kind: "read" | "mutation";
  method: string;
  path: string;
  style: string;
  needs_revision: boolean;
  confirm: boolean;
  clients: string[];
  params: CatalogParam[];
}

export interface CatalogFrame {
  type: "parity.catalog";
  version: number;
  actions: CatalogAction[];
  [key: string]: unknown;
}

export type ParityOperation = "parity.read" | "parity.plain" | "parity.command" | "parity.create" | "parity.versioned";

export function isParityOperation(value: string): value is ParityOperation {
  return isOperation(value) && (value === "parity.read" || value === "parity.plain" || value === "parity.command" || value === "parity.create" || value === "parity.versioned");
}

/** Mirrors harness/tests/test_desktop_bridge_protocol.py::test_every_catalog_action_has_a_desktop_template_matching_its_style. */
export function operationFor(action: CatalogAction): ParityOperation {
  if (action.kind !== "mutation") return "parity.read";
  if (action.style === "command") return action.needs_revision ? "parity.command" : "parity.create";
  if (action.style === "versioned" || action.style === "plain_revision") return "parity.versioned";
  return "parity.plain";
}

export class CatalogError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "CatalogError";
  }
}

export class Catalog {
  private readonly byId: Map<string, CatalogAction>;

  constructor(frame: CatalogFrame) {
    if (!frame || frame.type !== "parity.catalog" || !Array.isArray(frame.actions)) {
      throw new CatalogError("not a parity.catalog frame");
    }
    this.byId = new Map();
    for (const action of frame.actions) {
      if (!action || typeof action.id !== "string" || typeof action.style !== "string") {
        throw new CatalogError("malformed catalog row");
      }
      this.byId.set(action.id, action);
    }
    if (this.byId.size === 0) throw new CatalogError("empty catalog");
  }

  get(id: string): CatalogAction {
    const action = this.byId.get(id);
    if (!action) throw new CatalogError(`unknown action ${id}`);
    if (!action.clients.includes("desktop")) throw new CatalogError(`action ${id} is not available to the desktop`);
    return action;
  }

  has(id: string): boolean {
    return this.byId.has(id);
  }

  list(area?: string): CatalogAction[] {
    const all = [...this.byId.values()];
    return area ? all.filter((a) => a.area === area) : all;
  }
}
