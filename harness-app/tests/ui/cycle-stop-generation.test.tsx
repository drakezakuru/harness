// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { DesktopClient } from "../../src/renderer/api/client";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../../src/shared/ipc";

const FOLDER = "00000000-0000-4000-8000-000000000001";
const CYCLE = "c-renderer-generation";
const G1 = "00000000-0000-4000-8000-000000000011";
const G2 = "00000000-0000-4000-8000-000000000012";
const frame = (op: string, fields: Record<string, unknown> = {}): RpcResponse => ({ ok: true, data: {
  ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "",
} });
const row = (fields: Record<string, unknown> = {}) => ({ cycle: CYCLE, folderId: FOLDER,
  folderToken: "sha256:0123456789abcdef", generation: G1, session: "same-session", state: "running",
  last_seq: 1, goal: "Stop only this attempt", step: 1, permission: "ask", approval: "careful", phase: "build",
  partial: false, pending_questions: [], pending_permission: null, pending_plan: null,
  last_checkpoint: { step: 1, durable: true }, ...fields });

afterEach(() => { cleanup(); localStorage.clear(); sessionStorage.clear(); });

function fixture(initial: unknown[]) {
  const listeners = new Set<(event: BridgeEvent) => void>();
  const stops: Array<Extract<RpcRequest, { type: "invoke" }>> = [];
  let resolveStop!: (response: RpcResponse) => void;
  const pendingStop = new Promise<RpcResponse>(resolve => { resolveStop = resolve; });
  let launchedCycle = CYCLE;
  const emit = (event: BridgeEvent) => { for (const listener of listeners) listener(event); };
  const desktop = {
    async rpc(request: RpcRequest): Promise<RpcResponse> {
      if (request.type === "invoke" && request.op === "cycle.status") return frame(request.op, { cycles: initial });
      if (request.type === "invoke" && request.op === "cycle.grant") return frame(request.op, { folderToken: "sha256:0123456789abcdef" });
      if (request.type === "invoke" && request.op === "cycle.stop") {
        stops.push(request);
        return stops.length === 1 ? pendingStop : frame(request.op, { cycle: launchedCycle, status: "stopping" });
      }
      if (request.type === "stream.start" && request.op === "cycle.start") {
        launchedCycle = String(request.params?.cycle);
        // Main can send the start reply before the startStream promise returns its stream id.
        emit({ kind: "frame", op: "cycle.start", streamId: "new-start", frame: {
          type: "cycle.start", cycle: launchedCycle, generation: G2, session: "same-session",
        } });
        return { ok: true, data: { streamId: "new-start" } };
      }
      if (request.type === "stream.stop") return { ok: true, data: { status: "stopped" } };
      throw new Error(`Unexpected request ${request.type}`);
    },
    onEvent(listener: (event: BridgeEvent) => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
  };
  const client = new DesktopClient(desktop);
  const hook = renderHook(() => useCycle(), { wrapper: ({ children }: { children: ReactNode }) =>
    <CycleProvider client={client} initialEngineMode="real" folderId={FOLDER} autoReconnect={false}>{children}</CycleProvider> });
  return { ...hook, stops, resolveStop,
    event(seq: number, event: string, fields: Record<string, unknown> = {}) {
      act(() => emit({ kind: "cycle", cycle: launchedCycle, folderId: FOLDER, envelope: {
        cycle: launchedCycle, event, seq, ...fields,
      } }));
    },
    snapshot(snapshot: Record<string, unknown>) {
      act(() => emit({ kind: "cycleSnapshot", cycle: CYCLE, folderId: FOLDER, snapshot }));
    },
  };
}

describe("P016 renderer stop attempt binding", () => {
  it("retains G1 in a delayed stop payload and old callback while Resume learns G2 from the start reply", async () => {
    const f = fixture([row()]);
    await waitFor(() => expect(f.result.current.statusLoading).toBe(false));
    const oldStop = f.result.current.stopCycle;
    let pending!: Promise<void>;
    act(() => { pending = oldStop(CYCLE); });
    expect(f.stops[0]?.params).toMatchObject({ cycle: CYCLE, expectedGeneration: G1 });
    expect(f.result.current.activeCycle?.state).toBe("running");
    f.event(2, "stopped", { generation: G1, reason: "user", partial: true, resumable: true });
    await act(async () => { expect(await f.result.current.resumeCycle(CYCLE)).toBe(true); });
    f.event(1, "cycle.resumed", { generation: G2, session: "same-session" });
    expect(f.result.current.activeCycle?.generation).toBe(G2);
    await act(async () => { await oldStop(CYCLE); });
    await act(async () => { await f.result.current.stopCycle(CYCLE, "interrupt"); });
    expect(f.stops.map(request => request.params?.expectedGeneration)).toEqual([G1, G1, G2]);
    await act(async () => { f.resolveStop(frame("cycle.stop", { status: "stopping" })); await pending; });
    expect(f.result.current.activeCycle).toMatchObject({ generation: G2, state: "running" });
  });

  it("binds an early start frame before any lifecycle event and sends it on the first stop", async () => {
    const f = fixture([]);
    await waitFor(() => expect(f.result.current.statusLoading).toBe(false));
    await act(async () => { expect(await f.result.current.startCycle({ folderName: "work", launch: {
      project: FOLDER, text: "First run", approval: "careful", phase: "build", budget: {},
    } })).toBe(true); });
    const cycle = f.result.current.activeCycle!.cycle;
    let pending!: Promise<void>;
    act(() => { pending = f.result.current.stopCycle(cycle); });
    expect(f.stops[0]?.params).toMatchObject({ cycle, expectedGeneration: G2 });
    await act(async () => { f.resolveStop(frame("cycle.stop", { status: "stopping" })); await pending; });
    expect(f.result.current.activeCycle?.state).not.toBe("stopped");
  });

  it("learns generation from a same-cursor host snapshot without accepting another attempt's newer snapshot", async () => {
    const f = fixture([row({ generation: undefined })]);
    await waitFor(() => expect(f.result.current.statusLoading).toBe(false));
    f.snapshot(row());
    let pending!: Promise<void>;
    act(() => { pending = f.result.current.stopCycle(CYCLE); });
    expect(f.stops[0]?.params?.expectedGeneration).toBe(G1);
    f.snapshot(row({ generation: G2, last_seq: 99 }));
    expect(f.result.current.activeCycle).toMatchObject({ generation: G1, lastSeq: 1 });
    await act(async () => { f.resolveStop(frame("cycle.stop", { status: "stopping" })); await pending; });
  });

  it("keeps one host generation across a plan-to-exec session switch", async () => {
    const f = fixture([]);
    await waitFor(() => expect(f.result.current.statusLoading).toBe(false));
    f.event(1, "cycle.started", { generation: G1, session: "plan-session" });
    f.event(2, "cycle.started", { generation: G1, session: "exec-session" });
    let pending!: Promise<void>;
    act(() => { pending = f.result.current.stopCycle(CYCLE); });
    expect(f.stops[0]?.params?.expectedGeneration).toBe(G1);
    expect(f.result.current.activeCycle?.session).toBe("exec-session");
    await act(async () => { f.resolveStop(frame("cycle.stop", { status: "stopping" })); await pending; });
  });
});
