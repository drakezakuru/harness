// @vitest-environment jsdom
// W046-05 / W046-10 (Z3): the renderer store starts cycles over contract 4 and exposes subagent selectors.
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../src/shared/ipc";
import { DesktopClient } from "../src/renderer/api/client";
import { FakeCycleTransport } from "../src/renderer/cycle/fake-core";
import { newRealRun, selectActiveSubagents, selectTaskProgress } from "../src/renderer/cycle/reducer";
import { CycleProvider, launchFromRun, useCycle } from "../src/renderer/cycle/store";

const FOLDER = "a3557a15-d28c-40dc-9cef-0920afc35747";
const frame = (op: string, fields: Record<string, unknown> = {}): RpcResponse =>
  ({ ok: true, data: { ok: true, op, exitCode: 0, frames: [{ type: op, ...fields }], text: "" } });

afterEach(() => {
  cleanup();
  localStorage.clear();
  sessionStorage.clear();
});

describe("CycleProvider.startCycle (contract 4)", () => {
  it("real engine: grant + start carry {text, approval, phase, budget, model} with the project as folderId", async () => {
    const calls: RpcRequest[] = [];
    let listener: ((e: BridgeEvent) => void) | undefined;
    const desktop = {
      rpc: vi.fn(async (r: RpcRequest): Promise<RpcResponse> => {
        calls.push(r);
        if (r.type === "invoke" && r.op === "cycle.status") return frame(r.op, { cycles: [] });
        if (r.type === "invoke" && r.op === "cycle.grant") return frame(r.op, { folderToken: "sha256:0123456789abcdef" });
        if (r.type === "stream.start" && r.op === "cycle.start") return { ok: true, data: { streamId: "s-1" } };
        throw new Error(`unexpected ${r.type}`);
      }),
      onEvent: (l: (e: BridgeEvent) => void) => { listener = l; return () => { listener = undefined; }; },
    };
    const client = new DesktopClient(desktop);
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(CycleProvider, { client, initialEngineMode: "real", folderId: FOLDER, children });
    const { result } = renderHook(() => useCycle(), { wrapper });
    await waitFor(() => expect(result.current.statusLoading).toBe(false));
    let ok = false;
    await act(async () => {
      ok = await result.current.startCycle({
        launch: { text: "Перенеси закладки в пресеты", approval: "smart", phase: "build", budget: { seconds: 1800 }, model: "qwen3-coder", project: FOLDER },
        folderName: "repo",
      });
    });
    expect(ok).toBe(true);
    const grant = calls.find((c) => c.type === "invoke" && c.op === "cycle.grant")!;
    const start = calls.find((c) => c.type === "stream.start")!;
    const launch = { text: "Перенеси закладки в пресеты", approval: "smart", phase: "build", budget: { seconds: 1800 }, model: "qwen3-coder" };
    expect(grant).toEqual({ type: "invoke", op: "cycle.grant", params: launch, folderId: FOLDER });
    expect(start).toMatchObject({ type: "stream.start", op: "cycle.start", folderId: FOLDER, params: { ...launch, cycle: expect.stringMatching(/^c-/) } });
    expect(start).not.toHaveProperty("permission");
    const run = result.current.runs[0]!;
    expect(run).toMatchObject({ goal: "Перенеси закладки в пресеты", approval: "smart", phase: "build", permission: "ask", folderToken: "sha256:0123456789abcdef" });

    const cycle = String((start as { params: Record<string, unknown> }).params["cycle"]);
    act(() => listener?.({ kind: "cycle", cycle, folderId: FOLDER, envelope: { v: 1, event: "child_spawned", seq: 1, cycle, child_id: "root.1", role: "scout", goal: "Разведка", color: "teal", model: "m" } }));
    act(() => listener?.({ kind: "cycle", cycle, folderId: FOLDER, envelope: { v: 1, event: "child_step", seq: 2, cycle, child_id: "root.1", kind: "read", label: "Прочитал", detail: "a.py", ms: 5 } }));
    const live = result.current.runs[0]!;
    expect(selectActiveSubagents(live).map((c) => c.color)).toEqual(["teal"]);
    expect(live.subagents[0]!.steps).toEqual([{ kind: "read", label: "Прочитал", detail: "a.py", ms: 5 }]);
    expect(selectTaskProgress(live)).toMatchObject({ done: 0, total: 1 });
  });

  it("refuses an empty message or a launch without a project on the real engine", async () => {
    const desktop = {
      rpc: vi.fn(async (r: RpcRequest): Promise<RpcResponse> => r.type === "invoke" && r.op === "cycle.status" ? frame(r.op, { cycles: [] }) : frame("x")),
      onEvent: () => () => {},
    };
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(CycleProvider, { client: new DesktopClient(desktop), initialEngineMode: "real", children });
    const { result } = renderHook(() => useCycle(), { wrapper });
    await waitFor(() => expect(result.current.statusLoading).toBe(false));
    for (const launch of [
      { text: "   ", approval: "careful", phase: "build", budget: {}, project: FOLDER },
      { text: "go", approval: "careful", phase: "build", budget: {}, project: null },
    ] as const) {
      let ok = true;
      await act(async () => { ok = await result.current.startCycle({ launch: { ...launch }, folderName: "repo" }); });
      expect(ok).toBe(false);
    }
    expect(desktop.rpc.mock.calls.some(([r]) => r.type === "stream.start")).toBe(false);
  });

  it("fake engine: a mock-up scenario from sessionStorage renders two subagents and the task pill", async () => {
    sessionStorage.setItem("sqwidix:fake_scenario", JSON.stringify({ mockup: "running" }));
    const transport = new FakeCycleTransport();
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(CycleProvider, { initialEngineMode: "fake", fakeTransport: transport, children });
    const { result } = renderHook(() => useCycle(), { wrapper });
    await act(async () => {
      await result.current.startCycle({ launch: { text: "Сделай", approval: "careful", phase: "build", budget: {}, project: null }, folderName: "repo" });
    });
    const run = result.current.activeCycle!;
    expect(run.goal).toBe("Сделай");
    expect(selectActiveSubagents(run).map((c) => c.color)).toEqual(["teal", "violet"]);
    expect(selectTaskProgress(run)).toMatchObject({ done: 3, total: 5, source: "tasks" });
  });

  it("rebuilds a contract-4 launch for a run restored from cycle.status (no form draft any more)", () => {
    const base = newRealRun("c-old", FOLDER, "repo");
    expect(launchFromRun({ ...base, goal: "Fix", permission: "full", phase: "build", budget: { steps: 200 }, model: "qwen3-coder" }))
      .toEqual({ text: "Fix", approval: "ultra", phase: "build", budget: { steps: 200 }, model: "qwen3-coder" });
    expect(launchFromRun({ ...base, goal: "Fix", permission: "ask", budget: { seconds: 1800 } }))
      .toEqual({ text: "Fix", approval: "careful", phase: "build", budget: { seconds: 1800 } });
    // A plan-phase run keeps the rights of its access mode (owner decision 2026-12-19).
    expect(launchFromRun({ ...base, goal: "Fix", permission: "ask", phase: "plan" }))
      .toEqual({ text: "Fix", approval: "careful", phase: "plan", budget: {} });
  });
});
