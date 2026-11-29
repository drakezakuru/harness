import { describe, expect, it, vi } from "vitest";
import catalogFixture from "./fixtures/parity-catalog.json";
import { Catalog, CatalogError, operationFor, type CatalogFrame, type CatalogAction } from "../src/renderer/api/catalog";
import { DesktopClient, RpcError } from "../src/renderer/api/client";
import { createApis } from "../src/renderer/api";
import type { InvokeResult, RpcRequest, RpcResponse } from "../src/shared/ipc";

const frame = catalogFixture as unknown as CatalogFrame;
const catalog = new Catalog(frame);

function result(frames: InvokeResult["frames"] = []): InvokeResult {
  return { ok: true, op: "x", exitCode: 0, frames, text: "", stderrTail: "" };
}

function fake(handler: (request: RpcRequest) => unknown) {
  const calls: RpcRequest[] = [];
  return {
    calls,
    rpc: vi.fn(async (request: RpcRequest): Promise<RpcResponse> => {
      calls.push(request);
      return { ok: true, data: handler(request) };
    }),
    onEvent: () => () => undefined,
  };
}

const invokeOf = (request: RpcRequest) => request.type === "invoke" ? request : undefined;

describe("parity catalog mapping", () => {
  it("maps every production catalog row to the matching fixed bridge operation", () => {
    const expected: Record<string, string> = {
      "task.list": "parity.read", "budget.view": "parity.read", "chat.send": "parity.plain",
      "task.steer": "parity.plain", "task.cancel": "parity.command", "node.worker": "parity.create",
      "posts.edit": "parity.versioned", "credential.enable": "parity.versioned",
    };
    for (const [id, op] of Object.entries(expected)) expect(operationFor(catalog.get(id))).toBe(op);
    for (const action of frame.actions) expect(operationFor(action)).toMatch(/^parity\./);
  });

  it("refuses unknown and non-desktop actions", () => {
    expect(() => catalog.get("route.not.in.catalog")).toThrow(CatalogError);
    const webOnly: CatalogAction = { ...catalog.get("task.list"), clients: ["web"] };
    expect(() => new Catalog({ ...frame, actions: [webOnly] }).get("task.list")).toThrow(/not available/);
  });
});

describe("typed renderer clients", () => {
  it("routes a read through the catalog without inventing a route or parameter", async () => {
    const api = fake((request) => {
      const invoke = invokeOf(request);
      if (invoke?.op === "parity.catalog") return result([frame]);
      return result([{ type: "parity.result", action: "findings.list", mutation: false, data: [{ id: "f1" }] }]);
    });
    const client = new DesktopClient(api);
    const rows = await client.parityData<Array<{ id: string }>>("findings.list", { limit: 2 });
    expect(rows).toEqual([{ id: "f1" }]);
    const reads = api.calls.filter((c) => invokeOf(c)?.op === "parity.read");
    expect(reads).toHaveLength(1);
    expect(reads[0] as { params?: unknown }).toMatchObject({ params: { parityAction: "findings.list", paramsJson: '{"limit":2}' } });
  });

  it("sends revision and idempotent command_id only for the command style, after confirmation", async () => {
    const api = fake((request) => {
      const invoke = invokeOf(request);
      if (invoke?.op === "parity.catalog") return result([frame]);
      return result([{ type: "parity.result", action: "task.cancel", mutation: true, data: {} }]);
    });
    const client = new DesktopClient(api);
    await expect(client.parity("task.cancel", { task_id: "00000000-0000-4000-8000-000000000103" })).rejects.toThrow(/confirmation_required/);
    await client.parity("task.cancel", { task_id: "00000000-0000-4000-8000-000000000103" }, {
      confirmed: true, revision: "3", commandId: "11111111-1111-4111-8111-111111111111",
    });
    const command = api.calls.find((c) => invokeOf(c)?.op === "parity.command");
    expect(command as { params?: unknown } | undefined).toMatchObject({ params: { revision: "3", commandId: "11111111-1111-4111-8111-111111111111" } });
  });

  it("rejects unknown actions, unknown params, missing required params and missing revisions locally", async () => {
    const api = fake((request) => invokeOf(request)?.op === "parity.catalog" ? result([frame]) : result());
    const client = new DesktopClient(api);
    await expect(client.parity("nope")).rejects.toThrow(/unknown action/);
    await expect(client.parity("findings.list", { bogus: 1 })).rejects.toThrow(/unknown parameter/);
    await expect(client.parity("chat.send", {})).rejects.toThrow(/missing required/);
    await expect(client.parity("task.cancel", { task_id: "00000000-0000-4000-8000-000000000103" }, { confirmed: true }))
      .rejects.toThrow(/revision/);
    expect(api.calls.filter((c) => invokeOf(c)?.op !== "parity.catalog")).toHaveLength(0);
  });

  it("wraps bridge failures into a typed RpcError and keeps the error category", async () => {
    const api = {
      rpc: vi.fn(async () => ({ ok: false as const, error: { category: "forbidden" as const, code: "grant_missing", message: "no grant", exitCode: null } })),
      onEvent: () => () => undefined,
    };
    await expect(new DesktopClient(api).invoke("sync.upload", {}, "f1")).rejects.toMatchObject({
      name: "RpcError", info: { category: "forbidden", code: "grant_missing" },
    });
    expect(new RpcError({ category: "auth", code: "x", message: "m", exitCode: 5 }).info.category).toBe("auth");
  });

  it("exposes the five named clients over the same guarded client", () => {
    const apis = createApis(fake(() => result([frame])));
    for (const name of ["royalApi", "api", "royControl", "findings", "budget"] as const) {
      expect(typeof apis[name]).toBe("object");
    }
    expect(typeof apis.royControl.doctor).toBe("function");
    expect(typeof apis.findings.ownerActions).toBe("function");
    expect(typeof apis.budget.view).toBe("function");
  });
});
