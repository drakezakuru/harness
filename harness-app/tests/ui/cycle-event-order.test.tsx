// @vitest-environment jsdom
import { act, cleanup, renderHook, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BridgeEvent, RpcRequest, RpcResponse } from "../../src/shared/ipc";
import { DesktopClient } from "../../src/renderer/api/client";
import { CycleProvider, useCycle } from "../../src/renderer/cycle/store";
import QuestionCard from "../../src/renderer/cycle/components/QuestionCard";
import { LanguageProvider } from "../../src/renderer/i18n";

const FOLDER = "a3557a15-d28c-40dc-9cef-0920afc35747";
const OTHER_FOLDER = "4a7c2ce8-64c2-40a1-8516-299d3d67df6d";
const CYCLE = "c-event-order";
const SESSION = "session-plan";
const currentQuestion = { question_id: "current", text: "Current question", options: [] };
const staleQuestion = { question_id: "stale", text: "Stale question", options: [] };
const frame = (cycles: unknown[]): RpcResponse => ({ ok: true, data: {
  ok: true, op: "cycle.status", exitCode: 0, frames: [{ type: "cycle.status", cycles }], text: "",
} });
const failure = (): RpcResponse => ({ ok: false, error: {
  category: "unavailable", code: "engine_unavailable", message: "Status unavailable", exitCode: null,
} });
function snapshot(seq: number, fields: Record<string, unknown> = {}) {
  return { cycle: CYCLE, folderId: FOLDER, folderToken: "sha256:0123456789abcdef", session: SESSION,
    state: "waiting_user", last_seq: seq, step: 1, goal: "Recover event order", permission: "ask",
    pending_questions: [currentQuestion], pending_plan: null, pending_permission: null,
    findings: null, last_checkpoint: null, partial: false, ...fields };
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(r => { resolve = r; });
  return { promise, resolve };
}
function desktopFor(status: (call: number) => RpcResponse | Promise<RpcResponse>) {
  let calls = 0;
  const listeners = new Set<(event: BridgeEvent) => void>();
  const rpc = vi.fn(async (request: RpcRequest): Promise<RpcResponse> => {
    if (request.type === "invoke" && request.op === "cycle.status") return status(++calls);
    if (request.type === "stream.start" && (request.op === "cycle.follow" || request.op === "cycle.start")) {
      return { ok: true, data: { streamId: `${request.op}-${rpc.mock.calls.length}` } };
    }
    if (request.type === "stream.stop") return { ok: true, data: { status: "stopped" } };
    if (request.type === "invoke" && request.op === "cycle.grant") return { ok: true, data: {
      ok: true, op: request.op, exitCode: 0, frames: [{ type: request.op, folderToken: "sha256:0123456789abcdef" }], text: "",
    } };
    throw new Error(`Unexpected recovery request ${request.type}`);
  });
  const emit = (event: BridgeEvent) => act(() => { for (const listener of listeners) listener(event); });
  return { rpc, statusCalls: () => calls, listenerCount: () => listeners.size,
    onEvent(listener: (event: BridgeEvent) => void) { listeners.add(listener); return () => { listeners.delete(listener); }; },
    event(seq: number | undefined, event: string, fields: Record<string, unknown> = {}) {
      emit({ kind: "cycle", cycle: CYCLE, folderId: FOLDER, envelope: {
        cycle: CYCLE, event, ...(seq === undefined ? {} : { seq }), ...fields,
      } });
    },
    protocol() { emit({ kind: "protocol", streamId: "cycle-status", op: "cycle.follow", message: "Cycle status recovery unavailable; retry connection." }); },
    push(row: Record<string, unknown>, wrapper: { cycle?: string; folderId?: string } = {}) {
      // Additive host event; shared/ipc.ts is owned by the main-process zone.
      emit({ kind: "cycleSnapshot", cycle: CYCLE, folderId: FOLDER, snapshot: row, ...wrapper } as unknown as BridgeEvent);
    },
  };
}
function mount(desktop: ReturnType<typeof desktopFor>, autoReconnect = false) {
  const client = new DesktopClient(desktop);
  return renderHook(() => useCycle(), { wrapper: ({ children }: { children: ReactNode }) =>
    <LanguageProvider><CycleProvider client={client} initialEngineMode="real" folderId={FOLDER} autoReconnect={autoReconnect}>
      <QuestionCard />{children}
    </CycleProvider></LanguageProvider> });
}
async function flush(ms = 0) { await act(async () => { await vi.advanceTimersByTimeAsync(ms); }); }
function expectReadOnlyRecovery(desktop: ReturnType<typeof desktopFor>) {
  expect(desktop.rpc.mock.calls.filter(([r]) => "op" in r && (r.op === "cycle.start" || r.op === "cycle.grant"))).toEqual([]);
  expect(desktop.listenerCount()).toBe(1);
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => { cleanup(); vi.useRealTimers(); localStorage.clear(); sessionStorage.clear(); });

describe("P014 A07 CycleProvider event-order recovery", () => {
  it("coalesces 1 started, 3 current, 3 duplicate, 2 stale into a checked status snapshot, then accepts the next event once", async () => {
    const recovery = deferred<RpcResponse>();
    const desktop = desktopFor(call => call === 1 ? frame([]) : recovery.promise);
    const { result } = mount(desktop);
    await flush();
    desktop.event(1, "cycle.started", { session: SESSION });
    desktop.event(3, "question", currentQuestion);
    desktop.event(3, "question", currentQuestion);
    desktop.event(2, "question", staleQuestion);
    expect(desktop.statusCalls()).toBe(2);
    expect(result.current.activeCycle?.lastSeq).toBe(1);
    expect(screen.queryByText("Stale question")).toBeNull();
    expect(screen.queryByText("Current question")).toBeNull();
    recovery.resolve(frame([snapshot(3)]));
    await flush();
    expect(result.current.activeCycle?.pendingQuestions.map(q => q.question_id)).toEqual(["current"]);
    expect(screen.getAllByText("Current question")).toHaveLength(1);
    expect(screen.queryByText("Stale question")).toBeNull();
    expect(desktop.rpc.mock.calls.filter(([r]) => r.type === "stream.start")).toHaveLength(0);
    desktop.event(4, "question.answered", { question_id: "current" });
    expect(result.current.activeCycle?.lastSeq).toBe(4);
    expect(screen.queryByRole("region", { name: "Owner question" })).toBeNull();
    desktop.event(5, "finished", { partial: false, stop_reason: "finish", summary: "One finish" });
    const finished = result.current.activeCycle;
    desktop.event(5, "finished", { partial: false, stop_reason: "finish", summary: "Duplicate finish" });
    desktop.event(2, "question", staleQuestion);
    expect(result.current.activeCycle).toBe(finished);
    expect(result.current.runs).toHaveLength(1);
    expect(finished).toMatchObject({ state: "completed", lastSeq: 5, summary: "One finish" });
    expectReadOnlyRecovery(desktop);
  });

  it("uses one existing follow tail only when the verified status is behind the observed gap", async () => {
    const recovery = deferred<RpcResponse>();
    const desktop = desktopFor(call => call === 1 ? frame([]) : recovery.promise);
    const { result } = mount(desktop);
    await flush();
    desktop.event(1, "cycle.started", { session: SESSION });
    desktop.event(3, "question", currentQuestion);
    desktop.event(3, "question", currentQuestion);
    recovery.resolve(frame([snapshot(2, { state: "running", pending_questions: [] })]));
    await flush();
    expect(desktop.rpc).toHaveBeenCalledWith({ type: "stream.start", op: "cycle.follow", folderId: FOLDER, params: { cycle: CYCLE, afterSeq: 2 } });
    expect(result.current.activeCycle?.lastSeq).toBe(2);
    desktop.event(3, "question", currentQuestion);
    desktop.event(3, "question", currentQuestion);
    expect(result.current.activeCycle?.pendingQuestions.map(q => q.question_id)).toEqual(["current"]);
    desktop.event(4, "finished", { partial: false, stop_reason: "finish", summary: "Tail finish" });
    desktop.event(4, "finished", { partial: false, stop_reason: "finish" });
    expect(result.current.activeCycle).toMatchObject({ lastSeq: 4, state: "completed", summary: "Tail finish" });
    expect(desktop.rpc.mock.calls.filter(([r]) => r.type === "stream.start")).toHaveLength(1);
    expectReadOnlyRecovery(desktop);
  });

  it("keeps the last snapshot through a failed gap status and the existing backoff retry without polling or relaunch", async () => {
    const retry = deferred<RpcResponse>();
    const desktop = desktopFor(call => call === 1 ? frame([snapshot(5)]) : call === 2 ? failure() : retry.promise);
    const { result } = mount(desktop, true);
    await flush();
    const previous = result.current.activeCycle;
    desktop.event(7, "finished", { partial: false, stop_reason: "finish", summary: "Unverified finish" });
    await flush();
    expect(result.current.statusUnavailable).toBe(true);
    expect(result.current.activeCycle).toBe(previous);
    desktop.event(6, "question", staleQuestion);
    desktop.event(7, "finished", { partial: false, stop_reason: "finish" });
    await flush(999);
    expect(desktop.statusCalls()).toBe(2);
    expect(screen.getAllByText("Current question")).toHaveLength(1);
    expect(screen.queryByText("Stale question")).toBeNull();
    await flush(1);
    expect(desktop.statusCalls()).toBe(3);
    expect(result.current.statusUnavailable).toBe(true);
    expect(result.current.activeCycle).toBe(previous);
    retry.resolve(frame([snapshot(8, { state: "completed", pending_questions: [], summary: "Recovered finish", stop_reason: "finish" })]));
    await flush();
    expect(result.current.statusUnavailable).toBe(false);
    expect(result.current.activeCycle).toMatchObject({ state: "completed", lastSeq: 8, summary: "Recovered finish" });
    await flush(30_000);
    expect(desktop.statusCalls()).toBe(3);
    expectReadOnlyRecovery(desktop);
  });

  it.each([4, 5, 99])("does not reopen a terminal snapshot with a stale running status at seq %s", async seq => {
    const desktop = desktopFor(call => frame([call === 1 ? snapshot(5, { state: "stopped", pending_questions: [], resumable: true,
      last_checkpoint: { step: 1 }, summary: "Stopped truth", partial: true }) : snapshot(seq, { state: "running" })]));
    const { result } = mount(desktop);
    await flush();
    const terminal = result.current.activeCycle;
    act(() => result.current.retryStatus());
    await flush();
    expect(desktop.statusCalls()).toBe(2);
    expect(result.current.activeCycle).toBe(terminal);
    expect(result.current.activeCycle).toMatchObject({ state: "stopped", lastSeq: 5, summary: "Stopped truth", pendingQuestions: [] });
    expect(screen.queryByRole("region", { name: "Owner question" })).toBeNull();
    expectReadOnlyRecovery(desktop);
  });

  it.each([
    ["foreign folder", { folderId: OTHER_FOLDER }],
    ["foreign session", { session: "session-other" }],
    ["missing session", { session: null }],
    ["invalid cursor", { last_seq: "3" }],
    ["foreign cycle", { cycle: "c-other" }],
  ])("keeps recovery closed for a %s status row, then accepts a checked retry and its next event", async (_label, fields) => {
    const recovery = deferred<RpcResponse>();
    const desktop = desktopFor(call => call === 1 ? frame([]) : call === 2 ? recovery.promise : frame([snapshot(3)]));
    const { result } = mount(desktop);
    await flush();
    desktop.event(1, "cycle.started", { session: SESSION });
    desktop.event(3, "question", currentQuestion);
    recovery.resolve(frame([snapshot(3, fields)]));
    await flush();
    expect(result.current.activeCycle).toMatchObject({ cycle: CYCLE, folderId: FOLDER, lastSeq: 1, state: "running" });
    expect(result.current.statusUnavailable).toBe(true);
    expect(screen.queryByText("Current question")).toBeNull();
    expect(desktop.rpc.mock.calls.filter(([r]) => r.type === "stream.start")).toHaveLength(0);
    act(() => result.current.retryStatus());
    await flush();
    expect(result.current.statusUnavailable).toBe(false);
    expect(result.current.activeCycle?.lastSeq).toBe(3);
    desktop.event(4, "finished", { partial: false, stop_reason: "finish", summary: "Checked retry" });
    expect(result.current.activeCycle).toMatchObject({ state: "completed", lastSeq: 4, summary: "Checked retry" });
    expectReadOnlyRecovery(desktop);
  });

  it("accepts an authoritative main snapshot across a missed session switch, anchors its next event and never reopens terminal", async () => {
    const desktop = desktopFor(() => frame([]));
    const { result } = mount(desktop);
    await flush();
    desktop.event(1, "cycle.started", { session: SESSION });
    desktop.push(snapshot(7, { session: "session-exec" }));
    expect(result.current.activeCycle).toMatchObject({ state: "waiting_user", session: "session-exec", lastSeq: 7 });
    expect(screen.getAllByText("Current question")).toHaveLength(1);
    desktop.event(8, "question.answered", { question_id: "current" });
    expect(result.current.activeCycle?.lastSeq).toBe(8);
    desktop.event(9, "finished", { partial: false, stop_reason: "finish", summary: "Main recovered" });
    const terminal = result.current.activeCycle;
    desktop.push(snapshot(99, { session: "session-exec", state: "running" }));
    desktop.push(snapshot(8, { session: "session-exec", state: "running" }));
    desktop.push(snapshot(9, { session: "session-exec", state: "running" }));
    expect(result.current.activeCycle).toBe(terminal);
    expect(result.current.activeCycle).toMatchObject({ state: "completed", lastSeq: 9, summary: "Main recovered" });
    expect(desktop.statusCalls()).toBe(1);
    expect(desktop.rpc.mock.calls.filter(([r]) => r.type === "stream.start")).toHaveLength(0);
    expectReadOnlyRecovery(desktop);
  });

  it.each([
    ["wrapper cycle", {}, { cycle: "c-other" }],
    ["wrapper folder", {}, { folderId: OTHER_FOLDER }],
    ["payload folder", { folderId: OTHER_FOLDER }, {}],
    ["missing session", { session: null }, {}],
  ])("does not anchor an unchecked cycleSnapshot with %s mismatch", async (_label, fields, wrapper) => {
    const desktop = desktopFor(() => frame([]));
    const { result } = mount(desktop);
    await flush();
    desktop.event(1, "cycle.started", { session: SESSION });
    desktop.push(snapshot(50, fields), wrapper);
    expect(result.current.activeCycle).toMatchObject({ state: "running", lastSeq: 1, session: SESSION });
    desktop.event(2, "question", currentQuestion);
    expect(result.current.activeCycle?.lastSeq).toBe(2);
    expect(screen.getAllByText("Current question")).toHaveLength(1);
    expectReadOnlyRecovery(desktop);
  });

  it("keeps absent-seq legacy events working without advancing the numeric recovery cursor", async () => {
    const desktop = desktopFor(() => frame([]));
    const { result } = mount(desktop);
    await flush();
    desktop.event(1, "cycle.started", { session: SESSION });
    desktop.event(undefined, "question", currentQuestion);
    expect(result.current.activeCycle?.lastSeq).toBe(1);
    expect(screen.getAllByText("Current question")).toHaveLength(1);
    desktop.event(2, "question.answered", { question_id: "current" });
    expect(result.current.activeCycle?.lastSeq).toBe(2);
    expect(screen.queryByRole("region", { name: "Owner question" })).toBeNull();
    desktop.event(undefined, "finished", { partial: false, stop_reason: "finish", summary: "Legacy finish" });
    expect(result.current.activeCycle).toMatchObject({ state: "completed", lastSeq: 2, summary: "Legacy finish" });
    expect(desktop.statusCalls()).toBe(1);
    expectReadOnlyRecovery(desktop);
  });

  it.each([false, true])("routes main recovery-unavailable protocol through existing retry with autoReconnect=%s", async autoReconnect => {
    const desktop = desktopFor(() => frame([snapshot(5)]));
    const { result } = mount(desktop, autoReconnect);
    await flush();
    const previous = result.current.activeCycle;
    desktop.protocol();
    desktop.protocol();
    expect(result.current.statusUnavailable).toBe(true);
    expect(result.current.activeCycle).toBe(previous);
    expect(desktop.statusCalls()).toBe(1);
    await flush(1_000);
    if (!autoReconnect) {
      expect(desktop.statusCalls()).toBe(1);
      act(() => result.current.retryStatus());
      await flush();
    }
    expect(desktop.statusCalls()).toBe(2);
    expect(result.current.statusUnavailable).toBe(false);
    expect(result.current.activeCycle).toBe(previous);
    await flush(30_000);
    expect(desktop.statusCalls()).toBe(2);
    expectReadOnlyRecovery(desktop);
  });

  it.each([1, 42])("resets projection and cursor only for explicit resume, accepting its first lifecycle seq %s", async seq => {
    const desktop = desktopFor(() => frame([snapshot(41, { state: "stopped", pending_questions: [], resumable: true,
      last_checkpoint: { step: 1 }, partial: true })]));
    const { result } = mount(desktop);
    await flush();
    let resumed = false;
    await act(async () => { resumed = await result.current.resumeCycle(CYCLE); });
    expect(resumed).toBe(true);
    expect(result.current.activeCycle).toMatchObject({ state: "recovering", lastSeq: 0 });
    desktop.event(seq, "cycle.resumed", { session: SESSION });
    desktop.event(seq + 1, "question", currentQuestion);
    expect(result.current.activeCycle).toMatchObject({ state: "waiting_user", lastSeq: seq + 1 });
    expect(screen.getAllByText("Current question")).toHaveLength(1);
    expect(desktop.rpc.mock.calls.filter(([r]) => r.type === "invoke" && r.op === "cycle.grant")).toHaveLength(1);
    expect(desktop.rpc.mock.calls.filter(([r]) => r.type === "stream.start" && r.op === "cycle.start")).toHaveLength(1);
    expect(desktop.statusCalls()).toBe(1);
  });
});
